"""Regression tests for the execution defects reproduced against v0.5.0."""

import json

from codex_local_mcp.protocol_tasks import read_execution
from codex_local_mcp.retention import Retention, retention_blockers
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_execution_results import ExecutionResultHarness


class AuditExecutionTest(ExecutionResultHarness):
    async def test_r1_parent_question_stays_visible_without_an_input_round(self):
        record = await self.create("parent")
        task = record["bridge_task_id"]
        await self.until(task, ("waiting",))
        request, = self.service.requests(task)
        poll = await self.tasks.get(record["id"], form=True)
        detail, = poll["_meta"]["codex-local-mcp/pendingRequests"]
        self.assertEqual((detail["task_id"], detail["pending_request_id"]), (task, request["id"]))
        self.assertEqual(detail["kind"], "parent_question")
        self.assertIn("codex_respond", detail["next_step"])
        self.assertNotIn("input_key", detail)
        # Codex 0.180.0 requires a nonempty inputRequests map for this status.
        self.assertEqual(poll["status"], "working")
        self.assertNotIn("inputRequests", poll)

    async def test_r1_formless_poll_stays_working_until_an_actionable_round(self):
        record = await self.create("approval")
        await self.until(record["bridge_task_id"], ("waiting",))
        passive = await self.tasks.get(record["id"], form=False)
        detail, = passive["_meta"]["codex-local-mcp/pendingRequests"]
        self.assertEqual(detail["kind"], "command_approval")
        self.assertEqual(passive["status"], "working")
        self.assertNotIn("inputRequests", passive)

        # The same request is actionable when the client supports forms.
        active = await self.tasks.get(record["id"], form=True)
        issued, = active["_meta"]["codex-local-mcp/pendingRequests"]
        self.assertEqual(issued["pending_request_id"], detail["pending_request_id"])
        self.assertEqual(active["status"], "input_required")
        self.assertEqual(active["inputRequests"][issued["input_key"]]["method"], "elicitation/create")

    async def miss_completion(self, record, items, *, later=None, summary=None):
        # Reopen SQLite with the fake app server still offline. Advance only its
        # saved history, leaving the bridge's last observed turn untouched.
        await self.reopen()
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.service.lifecycle.turn(record["bridge_task_id"], record["turn_id"])["status"],
                         "inProgress")
        path = self.state / "fake-history.json"
        history = json.loads(path.read_bytes())
        turns = history[record["thread_id"]]["turns"]
        first, = turns
        self.assertEqual(first["id"], record["turn_id"])
        first.update(status="completed", items=items)
        if summary is not None:
            # The fixture chooses this subset only for itemsView=summary.
            first.update(itemsView="summary", summary=summary)
        if later:
            turns.append(later)
        path.write_text(json.dumps(history), encoding="utf-8")

    async def resume(self, record, key):
        return await dispatch(self.service, "codex_resume",
                              {"task_id": record["bridge_task_id"], "operation_id": key})

    async def test_r2_missed_completion_settles_after_a_later_turn_and_two_resumes(self):
        record = await self.create("hold")
        task, turn = record["bridge_task_id"], record["turn_id"]
        first = {"type": "agentMessage", "id": "answer-a", "phase": "final_answer", "text": "Answer A"}
        second = {**first, "id": "answer-b", "text": "Answer B"}
        later = {"id": "turn-b", "status": "completed", "items": [second]}
        await self.miss_completion(record, [first], later=later)
        for key in ("resume", "resume-again"):
            resumed = await self.resume(record, key)
            self.assertEqual((resumed["turn_id"], resumed["turn_status"], resumed["summary"]),
                             (later["id"], "completed", second["text"]))
            history = await dispatch(self.service, "codex_history", {"task_id": task})
            self.assertEqual([(row["id"], row["status"], row["items"][-1]["text"]) for row in history["data"]],
                             [(turn, "completed", first["text"]), (later["id"], "completed", second["text"])])
            self.assertEqual(self.service.lifecycle.turn(task, turn)["status"], "completed")
            settled = read_execution(self.store, record["id"])
            self.assertEqual(settled["state"], "completed")
            poll = await self.tasks.get(record["id"])
            self.assertEqual(self.content(record, poll)["summary"], first["text"])
            self.assertNotIn(second["text"], json.dumps(poll))
            if key == "resume":
                pinned = poll
                self.assertEqual(resumed["reconciliation"]["execution_recovery"]["unresolved"], 0)
            else:
                self.assertEqual(poll, pinned)

        expiry = settled["terminal_at"] + 86400
        self.assertEqual(read_execution(self.store, record["id"], now=expiry - .001), settled)
        with self.assertRaises(BridgeError) as expired:
            read_execution(self.store, record["id"], now=expiry)
        self.assertEqual(expired.exception.code, "not_found")
        self.assertFalse(self.store.claims(task_id=task))
        self.assertIsNotNone(self.store.db.execute("SELECT 1 FROM turn_results WHERE task_id=? AND turn_id=?",
                                                   (task, later["id"])).fetchone())
        groups = retention_blockers(self.store.db, self.store.directory, now=expiry - .001)
        self.assertEqual(groups["nonterminal_task_families"]["count"], 0)
        self.assertEqual(groups["active_executions"]["count"], 0)
        self.assertEqual(groups["retained_executions"]["count"], 1)
        counts = Retention(self.store, clock=lambda: expiry - .001).plan(1)["counts"]
        self.assertEqual((counts["execution_metadata"], counts["turn_results"]), (0, 0))
        counts = Retention(self.store, clock=lambda: expiry).plan(1)["counts"]
        self.assertEqual((counts["execution_metadata"], counts["turn_results"]), (1, 2))

    async def test_r5_execution_pins_recovered_final_answer_across_restart(self):
        record = await self.create("hold")
        interim = {"type": "agentMessage", "id": "message", "phase": "commentary", "text": "Working on checks"}
        final = {**interim, "id": "final", "phase": "final_answer", "text": "All checks passed"}
        await self.event(record, "item/completed", item=interim, completedAtMs=1)
        await self.miss_completion(record, [interim, final], summary=[])
        resumed = await self.resume(record, "resume")
        self.assertEqual((resumed["turn_id"], resumed["summary"]), (record["turn_id"], final["text"]))
        self.assertEqual(resumed["projection_sources"]["summary"]["source"], "native_history")
        history = await dispatch(self.service, "codex_history", {"task_id": record["bridge_task_id"]})
        header, = history["data"]
        self.assertEqual((header["id"], header["itemsView"], header["items"]), (record["turn_id"], "summary", []))
        items = await dispatch(self.service, "codex_history", header["items_read"])
        self.assertEqual([row["item"] for row in items["data"]], [interim, final])

        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertEqual(result["summary"], final["text"])
        self.assertEqual(result["summary_status"], "final")
        self.assertFalse(result["summary_truncated"])
        self.assertFalse(result["evidence_complete"])
        later = await self.create("hold", task_id=record["bridge_task_id"])
        self.assertNotEqual(later["turn_id"], record["turn_id"])
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        await self.reopen()
        self.assertEqual(await self.tasks.get(record["id"]), poll)
