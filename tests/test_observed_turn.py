"""Only a new turn identity may reset the task while native progress streams."""

import json
from unittest.mock import patch

from tests.test_service import ServiceHarness


class ObservedTurnTest(ServiceHarness):
    def create_task(self, **fields):
        project = self.service.select_project(str(self.root / "project"), create=True)
        return self.service.lifecycle.create({"id": "task", "thread_id": "thread", "status": "idle",
            "project": project["path"], "project_id": project["id"], **fields})

    async def notify(self, method, **params):
        await self.service.on_message({"method": method, "params": {"threadId": "thread", **params}})

    async def test_known_progress_uses_no_full_task_decodes_and_preserves_the_journal(self):
        self.create_task()
        self.service.begin_turn("task", "turn")
        self.service.lifecycle.project("task", "turn", {"diff": "D" * (256 * 1024),
            "diff_turn_id": "turn", "summary": "S" * 135})
        task = self.store.get("tasks", "task")
        claims = self.store.claims(task_id="task")
        before = self.service.resources.usage("task")
        after = self.store.highwater()
        expected = [("item/agentMessage/delta", {"threadId": "thread", "turnId": "turn",
                    "itemId": "message", "delta": str(i)}) for i in range(10)]
        with patch.object(self.store, "_decode", wraps=self.store._decode) as decode:
            for method, params in expected:
                await self.notify(method, **params)
        journal = [(method, json.loads(data)) for method, data in self.store.db.execute(
            "SELECT kind,data FROM events WHERE task_id='task' AND seq>? ORDER BY seq", (after,))]
        self.assertEqual(journal, expected)
        self.assertEqual(self.store.get("tasks", "task"), task)
        self.assertEqual(self.store.claims(task_id="task"), claims)
        usage = self.service.resources.usage("task")
        self.assertEqual(usage["native_turns"], before["native_turns"])
        self.assertEqual(usage["output_bytes"]["journal"] - before["output_bytes"]["journal"],
                         sum(len(json.dumps(params).encode()) for _, params in expected))
        self.assertEqual(sum(call.args[0] == "tasks" for call in decode.call_args_list), 0)

    async def test_first_delta_adopts_turn_and_late_deltas_cannot_reopen_or_erase_gaps(self):
        self.create_task()
        for turn_id in ("first", "second"):
            await self.notify("item/agentMessage/delta", turnId=turn_id, itemId="message", delta="start")
            task = self.store.task_head("task")
            self.assertEqual((task["turn_id"], task["status"]), (turn_id, "running"))
            self.assertEqual(task["evidence_gaps"], ["missing_turn_started"])
            await self.notify("bridge/event_gap", turnId=turn_id, dropped_events=1)
            await self.notify("item/commandExecution/outputDelta", turnId=turn_id, itemId="cmd", delta="out")
            await self.notify("turn/completed", turn={"id": turn_id, "status": "completed"})
        done = self.store.task_head("task")
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["evidence_gaps"], ["missing_turn_started", "event_ingress_budget"])
        for turn_id in ("first", "second"):
            await self.notify("item/agentMessage/delta", turnId=turn_id, itemId="late", delta="late")
            await self.notify("turn/completed", turn={"id": turn_id, "status": "failed"})
            self.assertEqual(self.service.lifecycle.turn("task", turn_id)["status"], "completed")
        self.assertEqual(self.store.task_head("task"), done)
        self.assertEqual(self.service.resources.usage("task")["native_turns"], 2)

    async def test_existing_projection_alone_does_not_prove_a_tracked_turn(self):
        self.create_task(turn_id="turn", status="running", turn_status="inProgress")
        self.assertIsNone(self.service.lifecycle.turn("task", "turn"))
        await self.notify("item/agentMessage/delta", turnId="turn", itemId="message", delta="Working")
        self.assertEqual(self.service.lifecycle.turn("task", "turn")["thread_id"], "thread")
        self.assertEqual(self.service.resources.usage("task")["native_turns"], 1)
        self.assertEqual(self.service.claim_snapshot("task", "turn")["state"], "active")

    async def test_waiting_progress_still_redacts_output_and_keeps_the_question(self):
        self.create_task()
        self.service.begin_turn("task", "turn")
        await self.service.on_message({"id": 1, "method": "mcpServer/elicitation/request",
            "params": {"threadId": "thread", "mode": "form", "requestedSchema": {"type": "object"}}})
        request, = self.service.requests("task")
        before = self.store.task_head("task")
        with patch.object(self.service.lifecycle, "begin", side_effect=AssertionError("Unexpected transition")):
            await self.notify("item/commandExecution/outputDelta", turnId="turn", itemId="cmd",
                              delta="output", access_token="PRIVATE_OUTPUT")
        row = self.store.db.execute("SELECT data FROM events WHERE kind='item/commandExecution/outputDelta'").fetchone()
        self.assertEqual(json.loads(row[0])["access_token"], "[REDACTED]")
        self.assertEqual(self.store.task_head("task"), before)
        self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")
        self.assertIn(request["id"], self.service.raw_requests)

    async def test_first_delta_and_request_expiry_roll_back_with_the_journal(self):
        self.create_task()
        self.service.begin_turn("task", "first")
        await self.service.on_message({"id": 1, "method": "mcpServer/elicitation/request",
            "params": {"threadId": "thread", "mode": "form", "requestedSchema": {"type": "object"}}})
        request, = self.service.requests("task")
        before = self.store.task_head("task")
        with patch.object(self.store, "event", side_effect=RuntimeError("journal failed")):
            with self.assertRaisesRegex(RuntimeError, "journal failed"):
                await self.notify("item/agentMessage/delta", turnId="next", itemId="message", delta="start")
        self.assertEqual(self.store.task_head("task"), before)
        self.assertIsNone(self.service.lifecycle.turn("task", "next"))
        self.assertIn(request["id"], self.service.raw_requests)
        self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")
        await self.notify("item/agentMessage/delta", turnId="next", itemId="message", delta="start")
        self.assertEqual(self.store.get("requests", request["id"])["status"], "expired")
        self.assertNotIn(request["id"], self.service.raw_requests)
