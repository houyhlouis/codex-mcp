"""Verified saved history settles each interrupted observation at most once."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp import execution_recovery
from codex_local_mcp.protocol_tasks import read_execution
from codex_local_mcp.retention import Retention
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_execution_results import ExecutionResultHarness


def message(text, phase="final_answer"):
    return {"id": phase, "type": "agentMessage", "phase": phase, "text": text}


def turn(key, text, status="completed", **fields):
    return {"id": key, "status": status, "items": [message(text)], **fields}


class RecoveryHarness(ExecutionResultHarness):
    async def resume(self, record, key="resume"):
        return await dispatch(self.service, "codex_resume", {"task_id": record["bridge_task_id"], "operation_id": key})

    def saved(self, record, *turns):
        (self.state / "fixture-history.json").write_text(
            json.dumps({record["thread_id"]: {"turns": turns}}), encoding="utf-8")

    async def missed(self):
        record = await self.create("hold")
        await self.reopen()
        return record

    def assert_unresolved(self, record, poll, reason):
        self.assertEqual((poll["status"], poll["ttlMs"]), ("working", None))
        self.assertNotIn("result", poll)
        self.assertNotIn("inputRequests", poll)
        hint = poll["_meta"]["codex-local-mcp/recovery"]
        self.assertEqual(hint["next_step"], poll["statusMessage"])
        self.assertEqual((hint["status"], hint["source"], hint["reason"]), ("unresolved", "native_history", reason))
        self.assertEqual(hint["task_id"], record["bridge_task_id"])
        for key in ("turn_id", "thread_id", "generation"):
            self.assertEqual(hint[key], record[key])
        self.assertFalse(hint["automatic_retry"])
        first, second = hint["next_steps"]
        self.assertEqual(first["tool"], "codex_history")
        self.assertEqual(first["turn_id"], record["turn_id"])
        self.assertEqual(first["arguments"]["task_id"], record["bridge_task_id"])
        self.assertEqual(second["tool"], "codex_resume")
        self.assertTrue(second["requires_new_operation_id"])
        return hint


class BoundTurnTest(RecoveryHarness):
    async def test_duplicate_across_a_full_history_window_never_settles_or_reads_the_ambiguous_answer(self):
        record = await self.missed()
        key = record["turn_id"]
        self.saved(record, turn(key, "", "interrupted", items=[]), turn(key, "Good"),
                   *(turn(f"b-{i}", str(i)) for i in range(499)))
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
            for operation, reason in (("one", "history_window_incomplete"), ("two", "ambiguous_turn")):
                result = await self.resume(record, operation)
                recovery = result["reconciliation"]["execution_recovery"]
                self.assertEqual((recovery["unresolved"], recovery["history_has_more"]), (1, operation == "one"))
                self.assertNotIn("checkpoint", json.dumps(result))
                self.assert_unresolved(record, await self.tasks.get(record["id"]), reason)
                self.assertEqual(self.service.lifecycle.turn(record["bridge_task_id"], key)["status"], "inProgress")
                self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results WHERE turn_id=?", (key,)).fetchone())
            self.assertFalse(any(c.args[0] == "thread/items/list" and c.args[1].get("turnId") == key
                                 for c in calls.await_args_list))
        await self.reopen()
        self.assert_unresolved(record, await self.tasks.get(record["id"]), "ambiguous_turn")

    async def test_early_unique_failure_keeps_its_own_error_timing_and_answer_across_three_windows(self):
        record = await self.missed()
        key = record["turn_id"]
        failed = turn(key, "Failed here", "failed", durationMs=3210,
                      error={"message": "Exact failure password=secret " + "x" * 5000})
        self.saved(record, *(turn(f"past-{i}", "") for i in range(1000)), failed, turn("b", "Other"))
        for operation, more in (("one", True), ("two", True), ("three", False)):
            with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
                result = await self.resume(record, operation)
            reads = [c for c in calls.await_args_list
                     if c.args[0] == "thread/turns/list" and c.args[1].get("itemsView") == "notLoaded"]
            self.assertLessEqual(len(reads), execution_recovery.TURN_PAGES)
            recovery = result["reconciliation"]["execution_recovery"]
            self.assertEqual(recovery["history_has_more"], more)
            if more:
                self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
                report, = self.store.db.execute("SELECT data FROM reconciliation_reports")
                for value in ("Failed here", "Exact failure", "secret", "past-"):
                    self.assertNotIn(value, report[0])
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll, "failed")
        self.assertEqual(result["summary"], "Failed here")
        self.assertIn("Exact failure", result["native_error"]["message"])
        self.assertTrue(result["native_error"]["truncated"])
        self.assertNotIn("secret", json.dumps(poll))
        seconds, = self.store.db.execute("SELECT seconds FROM resource_turns WHERE turn_id=?", (key,)).fetchone()
        self.assertEqual(seconds, 3.21)

    async def test_bound_head_is_not_completed_by_lifecycle_before_its_continuation(self):
        record = await self.missed()
        key = record["turn_id"]
        self.saved(record, *(turn(f"old-{i}", "") for i in range(500)), turn(key, "verified head"))
        with self.assertRaises(BridgeError) as error:
            await self.resume(record, "one")
        self.assertEqual(error.exception.code, "state_conflict")
        self.assertNotIn("checkpoint", json.dumps(error.exception.details))
        self.assertTrue(self.store.claims(task_id=record["bridge_task_id"]))
        self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())
        await self.resume(record, "two")
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "verified head")

    async def test_same_active_head_can_age_while_earlier_history_is_verified(self):
        record = await self.missed()
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            for duration in (1, 2):
                self.saved(record, turn("old", ""), turn(record["turn_id"], "A"),
                           turn("b", "", "inProgress", durationMs=duration, items=[]))
                resumed = await self.resume(record, f"elapsed-{duration}")
                self.assertEqual((resumed["turn_id"], resumed["status"], resumed["workspace_reserved"]),
                                 ("b", "running", True))
                if duration == 1:
                    self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "A")

    async def test_changed_scope_or_damaged_checkpoint_restarts_the_window_without_reusing_an_old_match(self):
        record = await self.missed()
        key = record["turn_id"]
        self.saved(record, turn("old", ""), turn(key, "obsolete"), turn("b", "B"))
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            for step in ("first", "connection", "retention", "checkpoint", "head"):
                if step == "connection":
                    await self.reopen()
                    self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
                elif step == "retention":
                    self.store.db.execute("UPDATE supervision_state SET retention_epoch=retention_epoch+1")
                elif step == "checkpoint":
                    self.store.db.execute("""UPDATE reconciliation_reports SET data=json_set(data,
                        '$.execution_recovery.checkpoint.headers',json('{}'))""")
                elif step == "head":
                    self.saved(record, turn("old", ""), turn("b", "B"), turn("c", "C"))
                with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
                    await self.resume(record, step)
                self.assertEqual([c.args[1]["cursor"] for c in calls.await_args_list if c.args[0] == "thread/turns/list"
                                  and c.args[1].get("itemsView") == "notLoaded"], [None])
                self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
            await self.resume(record, "complete")
        self.assert_unresolved(record, await self.tasks.get(record["id"]), "turn_missing")

    async def test_hidden_and_duplicate_physical_lineage_cannot_verify_a_logical_turn(self):
        record = await self.missed()
        key = record["turn_id"]
        self.store.db.execute("""UPDATE operation_details SET data=json_set(data,
            '$.acknowledged_turn.native_turn_id','nested') WHERE id=?""", (record["operation_id"],))
        root, physical = turn(key, "root"), turn("nested", "nested", rootTurnId=key)
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            for name, prior, recent in (("duplicate", physical, physical),
                                       ("hidden", physical, {**physical, "hidden": True}),
                                       ("other", turn("past", ""), {**physical, "rootTurnId": "different"})):
                self.saved(record, prior, root, recent, turn("b", "B"))
                await self.resume(record, name + "-one")
                await self.resume(record, name + "-two")
                self.assert_unresolved(record, await self.tasks.get(record["id"]), "ambiguous_turn")
            self.saved(record, root, physical, turn("b", "B"))
            await self.resume(record, "good-one")
            await self.resume(record, "good-two")
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "root")

    async def test_distinct_bindings_eventually_settle_with_a_single_item_read_per_resume(self):
        first = await self.missed()
        b = turn("between", "B")
        self.saved(first, b)
        await self.resume(first)
        second = await self.create("hold", task_id=first["bridge_task_id"])
        await self.reopen()
        self.saved(first, turn(first["turn_id"], "A"), b, turn(second["turn_id"], "C"), turn("later", "D"))
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1, ITEM_READ_LIMIT=1):
            for index in range(4):
                result = await self.resume(first, f"pass-{index}")
                report = result["reconciliation"]["execution_recovery"]
                if index == 1:
                    self.assertEqual(report["turns"][0]["reason"], "item_read_budget")
                self.assertEqual(report["unresolved"], (2, 1, 1, 0)[index])
        for record, expected in ((first, "A"), (second, "C")):
            self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], expected)

    async def test_ambiguous_turn_does_not_prevent_a_separate_exact_binding_from_settling(self):
        first = await self.missed()
        self.saved(first, turn("between", "B"))
        await self.resume(first)
        second = await self.create("hold", task_id=first["bridge_task_id"])
        await self.reopen()
        self.saved(first, turn(first["turn_id"], "", "interrupted"), turn(second["turn_id"], "C"),
                   turn(first["turn_id"], "wrong"), turn("d", "D"))
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            await self.resume(first, "one")
            for record in (first, second):
                self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
            result = await self.resume(first, "two")
        self.assertEqual(result["reconciliation"]["execution_recovery"]["unresolved"], 1)
        self.assert_unresolved(first, await self.tasks.get(first["id"]), "ambiguous_turn")
        self.assertEqual(self.content(second, await self.tasks.get(second["id"]))["summary"], "C")

    async def test_ambiguous_bound_head_keeps_its_claim_and_still_publishes_an_older_verified_row(self):
        first = await self.missed()
        self.saved(first, turn("between", "B"))
        await self.resume(first)
        second = await self.create("hold", task_id=first["bridge_task_id"])
        await self.reopen()
        self.saved(first, turn(second["turn_id"], "", "interrupted"), turn(first["turn_id"], "A"),
                   turn(second["turn_id"], "wrong"))
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            for step in ("one", "two"):
                with self.assertRaises(BridgeError) as conflict:
                    await self.resume(first, step)
                self.assertEqual(conflict.exception.code, "state_conflict")
                self.assertTrue(self.store.claims(task_id=first["bridge_task_id"]))
                if step == "one":
                    self.assert_unresolved(first, await self.tasks.get(first["id"]), "history_window_incomplete")
        self.assert_unresolved(second, await self.tasks.get(second["id"]), "ambiguous_turn")
        self.assertEqual(self.content(first, await self.tasks.get(first["id"]))["summary"], "A")

    async def test_error_page_recheck_respects_the_cap_and_rejects_changed_failure_evidence(self):
        record = await self.missed()
        key = record["turn_id"]

        def save(error):
            self.saved(record, turn("before", ""), turn(key, "A", "failed", error={"message": error}), turn("b", "B"))

        save("first error")
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            for operation in ("start-scan", "finish-scan", "check-error"):
                if operation == "check-error":
                    save("different error")
                with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
                    await self.resume(record, operation)
                reads = [c for c in calls.await_args_list if c.args[0] == "thread/turns/list"
                         and c.args[1].get("itemsView") == "notLoaded"]
                self.assertEqual(len(reads), 1)
                self.assert_unresolved(record, await self.tasks.get(record["id"]),
                    "history_unavailable:scope_unverified" if operation == "check-error" else "history_window_incomplete")
        await self.resume(record, "fresh-history")
        result = self.content(record, await self.tasks.get(record["id"]), "failed")
        self.assertEqual(result["native_error"]["message"], "different error")

    async def test_answer_too_large_for_any_pass_pins_an_unavailable_preview(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "12345"), turn("b", "B"))
        with patch.object(execution_recovery, "SUMMARY_BYTES", 4):
            await self.resume(record)
        result = self.content(record, await self.tasks.get(record["id"]))
        self.assertEqual((result["summary_status"], result["summary"]), ("unavailable", ""))
        self.assertEqual(result["next_steps"][0]["arguments"]["turn_id"], record["turn_id"])

    async def test_failed_turn_has_own_error_duration_and_summary_after_an_unrelated_success(self):
        record = await self.missed()
        task, key = record["bridge_task_id"], record["turn_id"]
        a = turn(key, "A failed", "failed", error={"message": "Failed A password=hidden"}, durationMs=3421)
        b = turn("new", "B succeeded", durationMs=51)
        self.saved(record, a, b)
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
            for operation in ("resume", "resume-again"):
                result = await self.resume(record, operation)
                self.assertEqual((result["turn_id"], result["turn_status"], result["summary"]),
                                 ("new", "completed", "B succeeded"))
        self.assertFalse({"turn/start", "turn/interrupt", "turn/steer"} & {call.args[0] for call in calls.await_args_list})
        timing = self.store.db.execute("SELECT seconds,seconds_source FROM resource_turns WHERE task_id=? AND turn_id=?",
                                       (task, key)).fetchone()
        self.assertEqual(tuple(timing), (3.421, "native"))
        self.assertEqual(read_execution(self.store, record["id"])["native_status"], "failed")
        await self.reopen()
        poll = await self.tasks.get(record["id"])
        output = self.content(record, poll, "failed")
        self.assertEqual(output["summary"], "A failed")
        self.assertIn("Failed A", output["native_error"]["message"])
        self.assertNotIn("hidden", json.dumps(poll))
        self.assertNotIn("B succeeded", json.dumps(poll))
        self.assertFalse(self.service.backend.alive)

    async def test_interrupted_turn_is_cancelled_and_cannot_interrupt_live_b(self):
        record = await self.missed()
        path = self.state / "fake-history.json"
        history = json.loads(path.read_bytes())
        thread = history[record["thread_id"]]
        thread.update(fixture_stale_in_progress=True, fixture_drive_on_read="hold", turns=[
            turn(record["turn_id"], "A stopped", "interrupted"), {"id": "live-b", "status": "inProgress", "items": []}])
        path.write_text(json.dumps(history), encoding="utf-8")
        result = await self.resume(record)
        self.assertEqual((result["turn_id"], result["status"]), ("live-b", "running"))
        self.assertTrue(result["workspace_reserved"])
        poll = await self.tasks.get(record["id"])
        self.assertEqual(poll["status"], "cancelled")
        self.assertGreaterEqual(poll["ttlMs"], 86400000)
        self.assertNotIn("result", poll)
        with patch.object(self.service, "send_interrupt", wraps=self.service.send_interrupt) as interrupt:
            await self.tasks.cancel(record["id"])
            interrupt.assert_not_called()
        self.assertEqual(self.service.get(record["bridge_task_id"])["status"], "running")
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        expiry = read_execution(self.store, record["id"])["terminal_at"] + 86400
        self.assertEqual(Retention(self.store, clock=lambda: expiry).plan(1)["counts"]["turn_results"], 0)

    async def test_missing_then_ambiguous_then_unique_never_substitutes_the_head(self):
        record = await self.missed()
        task, key = record["bridge_task_id"], record["turn_id"]
        a, b = turn(key, "A"), turn("b", "B only")
        for operation, rows, reason in (
                ("absent", [b], "turn_missing"),
                ("duplicate", [a, {**a, "status": "interrupted"}, b], "ambiguous_turn"),
                ("nested", [{**a, "rootTurnId": b["id"]}, b], "ambiguous_turn")):
            self.saved(record, *rows)
            result = await self.resume(record, operation)
            self.assertEqual(result["turn_id"], "b")
            report = result["reconciliation"]
            self.assertIn("bound_turn_unresolved", report["unknown"])
            self.assertEqual(report["execution_recovery"]["unresolved"], 1)
            hint = self.assert_unresolved(record, await self.tasks.get(record["id"], form=True), reason)
            self.assertEqual(report["execution_recovery"]["turns"], [hint])
            self.assertEqual(self.service.lifecycle.turn(task, key)["status"], "inProgress")
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results WHERE turn_id=?", (key,)).fetchone())
            if operation == "absent":
                read = hint["next_steps"][0]
                page = await dispatch(self.service, read["tool"], read["arguments"])
                self.assertEqual([item["id"] for item in page["data"]], ["b"])
            await self.reopen()
            self.assert_unresolved(record, await self.tasks.get(record["id"]), reason)
            future = record["created_at"] + 10 * 365 * 86400
            counts = Retention(self.store, clock=lambda: future).plan(1)["counts"]
            self.assertEqual((counts["execution_metadata"], counts["turn_results"]), (0, 0))
        self.saved(record, a, b)
        await self.resume(record, "verified")
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "A")

    async def test_unresolved_history_advances_on_fresh_resume_with_bounded_native_reads(self):
        record = await self.missed()
        a = turn(record["turn_id"], "A")
        self.saved(record, a, *(turn(f"b-{i}", str(i)) for i in range(501)))
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
            first = await self.resume(record, "one")
            reads = [call.args[1] for call in calls.await_args_list if call.args[0] == "thread/turns/list"
                     and call.args[1].get("itemsView") == "notLoaded"]
            self.assertEqual(len(reads), execution_recovery.TURN_PAGES)
            self.assertTrue(first["reconciliation"]["execution_recovery"]["history_has_more"])
            hint = self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
            self.assertNotIn("checkpoint", json.dumps(first))
            self.assertNotIn("checkpoint", json.dumps(hint))
            calls.reset_mock()
            await self.resume(record, "two")
            self.assertIn("500", [call.args[1].get("cursor") for call in calls.await_args_list
                                  if call.args[0] == "thread/turns/list"])
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "A")

    async def test_new_head_and_approval_during_read_do_not_inherit_or_lose_authority(self):
        record = await self.missed()
        task, key, thread = record["bridge_task_id"], record["turn_id"], record["thread_id"]
        a = turn(key, "A complete", durationMs=38)
        b = {"id": "b", "status": "inProgress", "items": []}
        self.saved(record, a)
        gate = self.gate_call("items", "thread/items/list")
        waiting = asyncio.create_task(self.resume(record))
        try:
            await gate.wait()
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual((await self.tasks.get(record["id"]))["status"], "working")
            self.saved(record, a, b)
            await self.service.on_message({"method": "turn/started", "params": {"threadId": thread, "turn": b}})
            await self.service.on_message({"id": 899, "method": "item/commandExecution/requestApproval", "params": {
                "threadId": thread, "turnId": "b", "itemId": "request", "command": "private B", "cwd": str(self.root),
                "availableDecisions": ["accept", "decline", "cancel"]}})
        finally:
            gate.release.set()
        result = await waiting
        self.assertEqual((result["turn_id"], result["status"]), ("b", "waiting"))
        self.assertTrue(result["workspace_reserved"])
        request, = self.service.requests(task)
        self.assertEqual((request["params"]["turnId"], request["status"]), ("b", "pending"))
        poll = await self.tasks.get(record["id"], form=True)
        self.assertEqual(self.content(record, poll)["summary"], "A complete")
        self.assertNotIn("private B", json.dumps(poll))
        self.assertEqual(self.service.lifecycle.turn(task, "b")["status"], "inProgress")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM resource_turns WHERE task_id=?", (task,)).fetchone()[0], 2)

    async def test_account_change_during_item_read_cannot_publish_the_observation(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "do not publish"), turn("b", "other"))
        gate = self.gate_call("items", "thread/items/list")
        waiting = asyncio.create_task(self.resume(record))
        try:
            await gate.wait()
            self.service.trust.account_epoch += 1
        finally:
            gate.release.set()
        with self.assertRaises(BridgeError):
            await waiting
        self.assertEqual(read_execution(self.store, record["id"])["state"], "working")
        self.assertEqual(self.service.lifecycle.turn(record["bridge_task_id"], record["turn_id"])["status"], "inProgress")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())

    async def test_two_bound_turns_settle_independently_and_restart_preserves_both(self):
        first = await self.missed()
        b = turn("between", "unrelated")
        self.saved(first, b)
        await self.resume(first)
        second = await self.create("hold", task_id=first["bridge_task_id"])
        await self.reopen()
        self.saved(first, turn(first["turn_id"], "answer A"), b,
                   turn(second["turn_id"], "answer C", "failed", error={"message": "C failed"}), turn("d", "later"))
        await self.resume(first, "both")
        for record in (first, second):
            self.assertEqual(read_execution(self.store, record["id"])["state"], "completed")
        await self.reopen()
        for record, expected, status in ((first, "answer A", "completed"), (second, "answer C", "failed")):
            self.assertEqual(self.content(record, await self.tasks.get(record["id"]), status)["summary"], expected)


class SummaryTest(RecoveryHarness):
    async def live_record(self, number):
        path = str(self.root / str(number))
        self.service.projects("create", path)
        self.start.update(operation_id=f"start-{number}", workdir=path)
        return await self.create("hold")

    async def test_live_progress_before_an_empty_completion_never_becomes_the_pinned_answer(self):
        record = await self.create("hold")
        key = record["turn_id"]
        await self.event(record, "item/completed", item=message("Progress only", "commentary"), completedAtMs=10)
        await self.finish(record, items=[])
        pinned = self.store.db.execute("SELECT id,revision FROM turn_results WHERE turn_id=?", (key,)).fetchone()
        await self.reopen()
        answer = turn(key, "Final answer", summary=[])
        self.saved(record, answer)
        self.assertEqual((await self.resume(record))["summary"], "Final answer")
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertEqual((result["result_id"], result["result_revision"]), tuple(pinned))
        self.assertEqual((result["summary_status"], result["summary"]), ("unavailable", ""))
        self.assertNotIn("Progress only", json.dumps(poll))
        self.assertFalse(result["evidence_complete"])
        self.assertIn("summary_may_be_stale", result["evidence_gaps"])
        read, = result["next_steps"]
        self.assertEqual((read["tool"], read["arguments"]), ("codex_history", {
            "task_id": record["bridge_task_id"], "kind": "items", "turn_id": key}))
        page = await dispatch(self.service, read["tool"], read["arguments"])
        self.assertEqual(page["data"][0]["item"]["text"], "Final answer")
        self.saved(record, answer, turn("b", "Unrelated"))
        await self.resume(record, "again")
        await self.reopen()
        self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_legacy_answer_reusing_a_live_progress_id_repairs_only_the_projection(self):
        record = await self.create("hold")
        interim = message("Progress only", "partial_answer")
        await self.event(record, "item/completed", item=interim)
        await self.finish(record, items=[])
        poll = await self.tasks.get(record["id"])
        self.assertEqual(self.content(record, poll)["summary_status"], "unavailable")
        await self.reopen()
        final = {"type": "agentMessage", "id": interim["id"], "text": "Legacy answer"}
        self.saved(record, turn(record["turn_id"], "", items=[final], summary=[]))
        for key in ("one", "two"):
            resumed = await self.resume(record, key)
            self.assertEqual(resumed["summary"], "Legacy answer")
            self.assertNotIn("summary_may_be_stale", resumed["reconciliation"]["unknown"])
            self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_live_completion_reusing_progress_id_retains_the_final_claim(self):
        record = await self.create("hold")
        interim = message("Progress" * 2500, "commentary")
        await self.event(record, "item/completed", item=interim)
        await self.finish(record, items=[{**message("Done"), "id": interim["id"]}])
        output = self.content(record, await self.tasks.get(record["id"]))
        self.assertEqual(output["summary"], "Done")
        pinned = self.store.evidence.result(record["bridge_task_id"], record["turn_id"], result_id=output["result_id"])
        self.assertEqual(pinned["agent_claims"][-1]["reported"]["text"], "Done")

    async def test_live_partial_and_unknown_messages_cannot_override_failure_or_become_answers(self):
        for number, item in enumerate((message("Almost done", "partial_answer"), message("unknown", "other"),
                                       message("large" * 4000, "commentary"))):
            with self.subTest(phase=item["phase"]):
                record = await self.live_record(number)
                await self.event(record, "item/completed", item=item)
                await self.finish(record, "failed", error={"message": "native failure"}, items=[item] if not number else [])
                poll = await self.tasks.get(record["id"])
                result = self.content(record, poll, "failed")
                self.assertEqual(result["native_error"]["message"], "native failure")
                self.assertEqual((result["summary_status"], result["summary"]), ("unavailable", ""))
                self.assertFalse(result["evidence_complete"])
                self.assertIn("summary_may_be_stale", result["evidence_gaps"])
                await self.finish(record, items=[message("late answer")])
                self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_live_completed_item_needs_its_own_final_or_unphased_evidence(self):
        for number, item in enumerate((message("Final"), {"id": "legacy", "type": "agentMessage", "text": "Older answer"})):
            with self.subTest(item=item["id"]):
                record = await self.live_record(number)
                await self.event(record, "item/completed", item=item)
                await self.finish(record, items=[])
                result = self.content(record, await self.tasks.get(record["id"]))
                self.assertEqual(result["summary"], item["text"])
                self.assertTrue(result["evidence_complete"])
                self.assertNotIn("summary_may_be_stale", result["evidence_gaps"])

    async def test_conflicting_or_hidden_live_items_do_not_promote_a_prior_projection(self):
        for number, items in enumerate(([message("first"), message("second")], [{**message("hidden"), "hidden": True}],
                                        [{**message("other"), "turnId": "foreign"}], [])):
            with self.subTest(case=number):
                record = await self.live_record(number)
                self.service.lifecycle.project(record["bridge_task_id"], record["turn_id"], {"summary": "unverified"})
                await self.finish(record, items=items)
                result = self.content(record, await self.tasks.get(record["id"]))
                self.assertEqual((result["summary_status"], result["summary"]), ("unavailable", ""))
                self.assertFalse(result["evidence_complete"])


    async def test_absent_final_never_publishes_progress_and_keeps_exact_continuation_after_later_recovery(self):
        record = await self.create("hold")
        partial = message("Busy", "commentary")
        await self.event(record, "item/completed", item=partial, completedAtMs=10)
        await self.reopen()
        native = turn(record["turn_id"], "finished", itemsView="summary", summary=[])
        self.saved(record, native)
        original = self.service.backend.call

        async def unavailable(method, params, **options):
            if method == "thread/items/list":
                raise BridgeError("History unavailable", code="native_rejected")
            return await original(method, params, **options)

        with patch.object(self.service.backend, "call", unavailable):
            await self.resume(record)
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertEqual((result["summary"], result["summary_status"]), ("", "unavailable"))
        self.assertNotIn("Busy", json.dumps(poll))
        self.assertIn("summary_may_be_stale", result["evidence_gaps"])
        self.assertFalse(result["evidence_complete"])
        read, = result["next_steps"]
        self.assertEqual(read["arguments"], {"task_id": record["bridge_task_id"], "kind": "items", "turn_id": record["turn_id"]})
        items = await dispatch(self.service, read["tool"], read["arguments"])
        self.assertEqual(items["data"][-1]["item"]["text"], "finished")
        resumed = await self.resume(record, "again")
        self.assertEqual(resumed["summary"], "finished")
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        await self.reopen()
        self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_commentary_alone_is_not_a_final_answer(self):
        record = await self.missed()
        partial = message("still working", "commentary")
        self.saved(record, turn(record["turn_id"], "", items=[partial]))
        first = await self.resume(record)
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertEqual((result["summary_status"], result["summary"]), ("unavailable", ""))
        for resumed in (first, await self.resume(record, "again")):
            self.assertEqual(resumed["summary"], partial["text"])
            self.assertIn("summary_may_be_stale", resumed["reconciliation"]["unknown"])
        await self.reopen()
        trailing = [{"type": "reasoning", "id": f"entry-{i}", "summary": []} for i in range(120)]
        self.saved(record, turn(record["turn_id"], "", items=[partial, message("incomplete", "partial_answer"), *trailing]))
        after_restart = await self.resume(record, "partial")
        self.assertEqual(after_restart["summary"], "incomplete")
        self.assertIn("summary_may_be_stale", after_restart["reconciliation"]["unknown"])
        self.saved(record, turn(record["turn_id"], "finished"))
        final = await self.resume(record, "final")
        self.assertEqual(final["summary"], "finished")
        self.assertNotIn("summary_may_be_stale", final["reconciliation"]["unknown"])
        self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_later_final_phase_can_supersede_journal_commentary_with_the_same_item_id(self):
        record = await self.create("hold")
        interim = message("in progress", "commentary")
        await self.event(record, "item/completed", item=interim, completedAtMs=1)
        await self.reopen()
        self.saved(record, turn(record["turn_id"], "", items=[interim]))
        await self.resume(record)
        poll = await self.tasks.get(record["id"])
        self.assertEqual(self.content(record, poll)["summary_status"], "unavailable")
        self.saved(record, turn(record["turn_id"], "", items=[{**message("verified"), "id": interim["id"]}]))
        for key in ("fresh", "rechecked"):
            current = await self.resume(record, key)
            self.assertEqual(current["summary"], "verified")
            self.assertNotIn("summary_may_be_stale", current["reconciliation"]["unknown"])
            self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_final_before_two_pages_of_trailing_items_is_pinned_before_first_poll(self):
        record = await self.missed()
        trailing = [{"type": "reasoning", "id": f"item-{i}", "summary": []} for i in range(220)]
        a = turn(record["turn_id"], "", items=[message("verified"), *trailing], itemsView="summary", summary=[])
        self.saved(record, a)
        await self.resume(record)
        pinned = self.store.db.execute("SELECT id,revision FROM turn_results ORDER BY revision").fetchone()
        poll = await self.tasks.get(record["id"])
        answer = self.content(record, poll)
        self.assertEqual((answer["summary"], answer["summary_status"]), ("verified", "final"))
        self.assertEqual((answer["result_id"], answer["result_revision"]), tuple(pinned))
        self.saved(record, a, turn("b", "later"))
        await self.resume(record, "again")
        self.assertEqual(await self.tasks.get(record["id"]), poll)


class DependentRecoveryTest(RecoveryHarness):
    async def plan(self, prompt="hold"):
        nodes = []
        for name in ("first", "second"):
            project = self.service.projects("create", str(self.root / name))
            nodes.append({"id": name, "action": "start", "target": {"project_id": project["id"]},
                "prompt": prompt if not nodes else "next task", "after": ["first"] if nodes else []})
        result = await dispatch(self.service, "codex_plans", {"action": "submit", "operation_id": "submit",
                                "spec": {"version": 1, "name": "Recovery plan", "nodes": nodes}})
        self.plan_id = result["plan_id"]
        await asyncio.wait_for(self.service.scheduler.idle(), 10)
        node = self.service.scheduler.inspect(self.plan_id)["nodes"][0]
        self.assertEqual(node["status"], "running")
        task = self.service.get(node["task_id"])
        return {"bridge_task_id": node["task_id"], "turn_id": node["turn_id"], "thread_id": task["thread_id"]}

    async def wait_done(self):
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(
                lambda: self.service.scheduler.inspect(self.plan_id)["done"]), 10)
        return self.service.scheduler.inspect(self.plan_id)["nodes"]

    async def test_plan_dependency_waits_for_a_and_runs_once_after_recovery(self):
        record = await self.plan()
        await self.reopen()
        a, b = turn(record["turn_id"], "answer A"), turn("b", "not A")
        self.saved(record, b)
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
            result = await self.resume(record, "missing")
            self.assertEqual(result["reconciliation"]["execution_recovery"]["unresolved"], 1)
            await asyncio.wait_for(self.service.scheduler.idle(), 10)
            first, second = self.service.scheduler.inspect(self.plan_id)["nodes"]
            self.assertEqual((first["status"], first["turn_id"], second["status"]),
                             ("uncertain", a["id"], "pending"))
            self.assertIsNone(first["result_ref"])
            self.assertEqual(first["next_steps"][0]["turn_id"], a["id"])
            self.assertFalse(any(call.args[0] == "turn/start" for call in calls.await_args_list))
            self.saved(record, a, b)
            await self.resume(record, "found")
            first, second = await self.wait_done()
            await self.resume(record, "recheck")
            await asyncio.wait_for(self.service.scheduler.idle(), 10)
        self.assertEqual([call.args[1]["threadId"] for call in calls.await_args_list if call.args[0] == "turn/start"],
                         [self.service.get(second["task_id"])["thread_id"]])
        self.assertEqual((first["status"], second["status"]), ("succeeded", "succeeded"))
        reference = first["result_ref"]
        self.assertEqual(reference["turn_id"], record["turn_id"])
        evidence = (await dispatch(self.service, reference["tool"], reference["arguments"]))["result"]
        self.assertEqual(evidence["agent_claims"][-1]["reported"]["text"], "answer A")
        await self.reopen()
        self.assertEqual(self.service.scheduler.inspect(self.plan_id)["nodes"][0]["result_ref"], reference)

    async def test_interrupted_a_blocks_successful_b_from_starting_a_dependent(self):
        record = await self.plan()
        await self.reopen()
        self.saved(record, turn(record["turn_id"], "stop", "interrupted"), turn("b", "newer"))
        await self.resume(record)
        first, second = await self.wait_done()
        self.assertEqual((first["status"], first["reason"], second["status"]), ("failed", "interrupted", "skipped"))
        self.assertEqual(first["result_ref"]["turn_id"], record["turn_id"])
        self.assertIsNone(second["task_id"])

    async def test_dependency_waits_across_split_duplicates_and_only_advances_after_a_unique_match(self):
        record = await self.plan()
        await self.reopen()
        key = record["turn_id"]
        rows = [turn(key, "A"), turn("b", "B")]
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            self.saved(record, turn(key, "", "interrupted"), *rows)
            for step in ("first", "duplicate", "restart"):
                if step == "restart":
                    await self.reopen()
                    self.saved(record, turn("past", ""), *rows)
                result = await self.resume(record, step)
                self.assertEqual(result["reconciliation"]["execution_recovery"]["unresolved"], 1)
                await asyncio.wait_for(self.service.scheduler.idle(), 10)
                first, second = self.service.scheduler.inspect(self.plan_id)["nodes"]
                self.assertEqual((first["status"], second["status"], second["task_id"]), ("uncertain", "pending", None))
            await self.resume(record, "resolved")
        first, second = await self.wait_done()
        self.assertEqual((first["status"], second["status"]), ("succeeded", "succeeded"))
        self.assertEqual(first["result_ref"]["turn_id"], key)

    async def test_plan_parent_waits_for_separate_child_recovery_before_unlocking_dependents(self):
        record = await self.plan("native_children")
        owner = record["bridge_task_id"]
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda: bool(self.service.requests(owner))), 10)
        pending, = self.service.requests(owner)
        child = self.service.get(pending["task_id"])
        self.assertNotEqual(child["id"], owner)
        await self.reopen()
        path = self.state / "fake-history.json"
        saved = json.loads(path.read_bytes())
        saved[record["thread_id"]]["turns"] = [turn(record["turn_id"], "done"), turn("b", "newer")]
        saved[child["thread_id"]]["turns"] = [turn(child["turn_id"], "child done", rootTurnId=record["turn_id"])]
        path.write_text(json.dumps(saved), encoding="utf-8")
        await self.resume(record)
        await asyncio.wait_for(self.service.scheduler.idle(), 10)
        first, second = self.service.scheduler.inspect(self.plan_id)["nodes"]
        self.assertEqual((first["status"], second["status"]), ("uncertain", "pending"))
        await dispatch(self.service, "codex_resume", {"task_id": child["id"], "operation_id": "resume-child"})
        first, second = await self.wait_done()
        self.assertEqual((first["status"], second["status"]), ("succeeded", "succeeded"))
        self.assertEqual(first["result_ref"]["turn_id"], record["turn_id"])
        self.assertEqual(self.service.get(child["id"])["parent_task_id"], owner)

    async def missed_child(self):
        parent = await self.start_task("native_children")
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda: bool(self.service.requests(parent["id"]))), 10)
        request, = self.service.requests(parent["id"])
        child_id = request["task_id"]
        await self.service.respond(request["id"], {"decision": "decline"})
        await self.until(parent["id"], ("completed",))
        await self.service.reconcile_claims(parent["id"], explicit=True)
        record = await self.create("hold", task_id=child_id)
        await self.reopen()
        return parent, child_id, record

    async def test_native_child_handle_never_replaces_its_parent_or_inherits_a_parent_turn(self):
        parent, child_id, record = await self.missed_child()
        a = turn(record["turn_id"], "child A", rootTurnId=parent["turn_id"])
        b = turn("b", "child B", rootTurnId=parent["turn_id"])
        self.saved(record, a, b)
        result = await self.resume(record)
        self.assertEqual((result["parent_task_id"], result["turn_id"]), (parent["id"], "b"))
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "child A")
        self.assertEqual(self.service.get(parent["id"])["turn_id"], parent["turn_id"])
        self.assertIsNone(self.service.lifecycle.turn(child_id, parent["turn_id"]))
        self.assertIsNone(self.service.lifecycle.turn(parent["id"], record["turn_id"]))

    async def test_child_history_window_preserves_foreign_parent_lineage_and_rejects_hidden_duplicate(self):
        parent, child_id, record = await self.missed_child()
        a = turn(record["turn_id"], "child A", rootTurnId=parent["turn_id"])
        b = turn("b", "child B", rootTurnId=parent["turn_id"])
        with patch.multiple(execution_recovery, PAGE_SIZE=2, TURN_PAGES=1):
            self.saved(record, {**a, "hidden": True}, a, b)
            await self.resume(record, "one")
            await self.resume(record, "two")
            self.assert_unresolved(record, await self.tasks.get(record["id"]), "ambiguous_turn")
            self.saved(record, turn("past", ""), a, b)
            await self.resume(record, "fresh")
            self.assert_unresolved(record, await self.tasks.get(record["id"]), "history_window_incomplete")
            await self.resume(record, "finished")
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "child A")
        self.assertEqual(self.service.get(parent["id"])["turn_id"], parent["turn_id"])
        self.assertIsNone(self.service.lifecycle.turn(child_id, parent["turn_id"]))


class IdleRetentionTest(RecoveryHarness):
    async def test_recovered_idle_with_contradictory_evidence_or_family_protection_stays_retained(self):
        record = await self.missed()
        task = record["bridge_task_id"]
        self.saved(record, turn(record["turn_id"], "A"), turn("b", "B"))
        await self.resume(record)
        expiry = read_execution(self.store, record["id"])["terminal_at"] + 86400
        retention = Retention(self.store, clock=lambda: expiry)
        self.assertEqual(self.service.get(task)["status"], "idle")
        self.assertEqual(retention.plan(1)["counts"]["turn_results"], 2)
        mutations = (
            ("UPDATE tasks SET data=json_remove(data,'$.recovered_turn_status')", ()),
            ("UPDATE reconciliation_reports SET data=json_set(data,'$.native.latest_turn.id','unrelated')", ()),
            ("UPDATE reconciliation_reports SET data=json_set(data,'$.native.generation',888)", ()),
            ("UPDATE reconciliation_reports SET data=json_set(data,'$.native.goal_status','active')", ()),
            ("UPDATE reconciliation_reports SET data=json_set(data,'$.native.queue_total',1)", ()),
            ("UPDATE reconciliation_reports SET data=json_set(data,'$.native.thread_status','active')", ()),
            ("UPDATE turns SET status='inProgress' WHERE turn_id=?", (record["turn_id"],)),
            ("UPDATE turns SET status='failed' WHERE turn_id='b'", ()),
            ("UPDATE operations SET state='uncertain' WHERE id='start'", ()),
            ("UPDATE workspace_claims SET state='active' WHERE kind='turn'", ()))
        for statement, params in mutations:
            with self.subTest(statement=statement), self.assertRaisesRegex(RuntimeError, "rollback"), self.store.transaction():
                self.assertGreater(self.store.db.execute(statement, params).rowcount, 0)
                self.assertEqual(retention.plan(1)["counts"]["turn_results"], 0)
                raise RuntimeError("rollback")
        with self.assertRaisesRegex(RuntimeError, "rollback"), self.store.transaction():
            self.service.lifecycle.create({"id": "child", "project": str(self.root), "project_id": self.service.get(task)["project_id"],
                "thread_id": "child-thread", "root_task_id": task, "parent_task_id": task, "status": "idle"})
            self.assertEqual(retention.plan(1)["counts"]["turn_results"], 0)
            raise RuntimeError("rollback")
        proposed = retention.plan(1)
        self.assertEqual(proposed["counts"]["turn_results"], 2)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM turn_results").fetchone()[0], 2)
        retention.commit(proposed["plan_id"])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM turn_results").fetchone()[0], 0)


class RecoverySafetyTest(RecoveryHarness):
    async def test_missing_or_ambiguous_head_retains_owner_and_reports_exact_unresolved_turn(self):
        await self.check_unresolved_head(await self.missed())

    async def test_missing_or_ambiguous_live_head_overrides_progress_only_until_reverified(self):
        from tests.test_tool_progress import frame
        record = await self.create("hold")
        await self.service.on_message(frame(record, "item/started"))
        await self.service.on_message(frame(record, message="20%"))
        self.assertEqual((await self.tasks.get(record["id"]))["statusMessage"], "MCP tool reports 20%")
        await self.check_unresolved_head(record)
        self.saved(record, turn(record["turn_id"], "", "inProgress", items=[]))
        resolved = await self.resume(record, "confirmed-active")
        self.assertNotIn("bound_turn_unresolved", resolved["reconciliation"]["unknown"])
        await self.service.on_message(frame(record, message="70%"))
        current = await self.tasks.get(record["id"])
        self.assertEqual(current["statusMessage"], "MCP tool reports 70%")
        self.assertNotIn("_meta", current)
        await self.finish(record, items=[message("complete")])
        final = await self.tasks.get(record["id"])
        self.assertNotIn("_meta", final)
        self.assertEqual(self.content(record, final)["summary"], "complete")

    async def check_unresolved_head(self, record):
        key, owner = record["turn_id"], record["bridge_task_id"]
        a = turn(key, "A")
        for reason, turns in (("turn_missing", []), ("ambiguous_turn", [a, {**a, "status": "failed"}])):
            with self.subTest(reason=reason):
                self.saved(record, *turns)
                with self.assertRaises(BridgeError) as refused:
                    await self.resume(record, reason)
                self.assertEqual(refused.exception.code, "state_conflict")
                self.assertTrue(self.store.claims(task_id=owner))
                self.assertEqual(self.service.lifecycle.turn(owner, key)["status"], "inProgress")
                self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())
                hint = self.assert_unresolved(record, await self.tasks.get(record["id"]), reason)
                report = self.service.get(owner, view="reconciliation")["reconciliation"]
                self.assertEqual(report["execution_recovery"]["turns"], [hint])

    async def test_stale_or_foreign_report_cannot_supply_a_live_recovery_hint(self):
        record = await self.create("hold")
        self.saved(record)
        with self.assertRaises(BridgeError):
            await self.resume(record)
        self.assert_unresolved(record, await self.tasks.get(record["id"]), "turn_missing")
        for field in ("observed_generation", "turns[0].task_id", "turns[0].thread_id",
                      "turns[0].turn_id", "turns[0].generation"):
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, "rollback"), self.store.transaction():
                self.store.db.execute("""UPDATE reconciliation_reports SET data=json_set(data,?,'foreign')
                    WHERE task_id=?""", ("$.execution_recovery." + field, record["bridge_task_id"]))
                self.assertNotIn("_meta", await self.tasks.get(record["id"]))
                raise RuntimeError("rollback")
        await self.event(record, "turn/plan/updated", plan=[{"step": "new progress", "status": "inProgress"}])
        self.assertNotIn("_meta", await self.tasks.get(record["id"]))

    async def test_newer_live_turn_outruns_saved_history_but_older_result_is_still_verifiable(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "A complete"))
        gate = self.gate_call("items", "thread/items/list")
        waiting = asyncio.create_task(self.resume(record))
        try:
            await gate.wait()
            await self.service.on_message({"method": "turn/started", "params": {"threadId": record["thread_id"],
                "turn": {"id": "newer", "status": "inProgress", "items": []}}})
        finally:
            gate.release.set()
        # Resume still cannot clear the workspace or acknowledge the new turn.
        with self.assertRaises(BridgeError) as conflict:
            await waiting
        self.assertEqual(conflict.exception.code, "state_conflict")
        live = self.service.get(record["bridge_task_id"])
        self.assertEqual((live["turn_id"], live["turn_status"]), ("newer", "inProgress"))
        self.assertTrue(live["workspace_reserved"])
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "A complete")

    async def test_rolled_back_claim_release_cannot_publish_a_turn_or_start_its_expiry(self):
        record = await self.missed()
        owner = record["bridge_task_id"]
        self.saved(record, turn(record["turn_id"], "A"), turn("b", "B"))
        with patch.object(self.service.resources, "reconcile", side_effect=RuntimeError("rollback")):
            with self.assertRaisesRegex(RuntimeError, "rollback"):
                await self.service.resume(owner)
        self.assertEqual(read_execution(self.store, record["id"]), record)
        self.assertEqual(self.service.lifecycle.turn(owner, record["turn_id"])["status"], "inProgress")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM events WHERE kind='bridge/recovered_item'").fetchone())
        await self.resume(record)
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "A")

    async def test_generation_changed_on_the_stored_handle_never_authorizes_a_result(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "A"), turn("b", "B"))
        self.store.db.execute("UPDATE metadata SET value=json_set(value,'$.generation',999) WHERE key GLOB 'mcp_execution:*'")
        with self.assertRaises(BridgeError) as refusal:
            await self.tasks.get(record["id"])
        self.assertEqual(refusal.exception.code, "state_invalid")
        with self.assertRaises(BridgeError):
            await self.resume(record)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())

    async def test_hidden_or_foreign_items_do_not_enter_a_terminal_result_or_projection(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "hidden data", itemsView="summary", summary=[]))
        call = self.service.backend.call

        async def mixed(method, params, **options):
            reply = await call(method, params, **options)
            if method == "thread/items/list":
                reply["data"][0]["item"]["hidden"] = True
                reply["data"].append({"turnId": record["turn_id"], "item": {
                    "id": "foreign", "threadId": "wrong", "type": "agentMessage", "text": "foreign data"}})
            return reply

        with patch.object(self.service.backend, "call", mixed):
            result = await self.resume(record)
        poll = await self.tasks.get(record["id"])
        self.assertEqual(self.content(record, poll)["summary_status"], "unavailable")
        self.assertIn("summary_may_be_stale", result["reconciliation"]["unknown"])
        for text in ("hidden data", "foreign data"):
            self.assertNotIn(text, json.dumps([poll, result]))
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM recovered_items").fetchone())


class PublicationTest(RecoveryHarness):
    async def test_progress_item_id_reused_for_answer_is_pinned_before_projection_read(self):
        record = await self.create("hold")
        interim = message("checking", "commentary")
        final = {**message("verified"), "id": interim["id"]}
        await self.event(record, "item/completed", item=interim, completedAtMs=10)
        await self.reopen()
        self.saved(record, turn(record["turn_id"], "", items=[final], itemsView="summary", summary=[]))
        from tests.helpers import FaultGate
        gate = self.gates["projection"] = FaultGate("projection")
        original = self.service.backend.call

        async def during_projection(method, params, **options):
            if method == "thread/items/list" and params["sortDirection"] == "asc":
                await gate.hit()
            return await original(method, params, **options)

        with patch.object(self.service.backend, "call", during_projection):
            waiting = asyncio.create_task(self.resume(record))
            try:
                await gate.wait()
                self.assertFalse(self.store.db.in_transaction)
                poll = await self.tasks.get(record["id"])
                output = self.content(record, poll)
                self.assertEqual(output["summary"], "verified")
                pinned = self.store.evidence.result(record["bridge_task_id"], record["turn_id"], result_id=output["result_id"])
                self.assertEqual(pinned["agent_claims"][-1]["reported"]["text"], "verified")
            finally:
                gate.release.set()
            result = await waiting
        self.assertEqual(result["summary"], "verified")
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM events WHERE kind='bridge/recovered_item'").fetchone()[0], 1)

    async def test_new_native_head_between_two_history_reads_restarts_observation(self):
        record = await self.missed()
        a, b = turn(record["turn_id"], "A"), turn("newer", "B")
        self.saved(record, a)
        gate = self.gate_call("history", "thread/turns/list")
        waiting = asyncio.create_task(self.resume(record))
        try:
            await gate.wait()
            self.saved(record, a, b)
        finally:
            gate.release.set()
        result = await waiting
        self.assertEqual((result["turn_id"], result["summary"]), ("newer", "B"))
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "A")

    async def test_old_backend_replies_are_discarded_after_a_generation_change(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "old generation"), turn("newer", "B"))
        gate = self.gate_call("items", "thread/items/list")
        waiting = asyncio.create_task(self.resume(record))
        try:
            await gate.wait()
            self.service.backend.generation += 1
        finally:
            gate.release.set()
        with self.assertRaises(BridgeError):
            await waiting
        self.assertEqual(read_execution(self.store, record["id"])["state"], "working")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())


class ScheduledRecoveryTest(RecoveryHarness):
    automatic_reconciliation = True

    async def test_unsolicited_claim_checks_leave_explicit_turn_recovery_intact(self):
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "old answer"), turn("b", "new answer"))
        resumed = await self.resume(record)
        await self.reconciliation_idle()
        self.assertEqual(resumed["turn_id"], "b")
        self.assertEqual(resumed["reconciliation"]["execution_recovery"]["unresolved"], 0)
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "old answer")
        self.assertFalse(self.store.claims(task_id=record["bridge_task_id"]))


class HandleRecoveryTest(RecoveryHarness):
    async def test_full_handle_namespace_shares_one_read_and_one_settlement_clock(self):
        from codex_local_mcp.protocol_tasks import EXECUTION_LIMIT, PREFIX
        record = await self.missed()
        self.saved(record, turn(record["turn_id"], "shared A"), turn("b", "later B"))
        with self.store.transaction():
            self.store.db.executemany("INSERT INTO metadata VALUES (?,?)",
                ((PREFIX + f"{i:032x}", json.dumps({**record, "id": f"{i:032x}"}))
                 for i in range(EXECUTION_LIMIT - 1)))
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as calls:
            result = await self.resume(record)
        self.assertEqual(result["reconciliation"]["execution_recovery"]["checked"], 1)
        reads = [call for call in calls.await_args_list
                 if call.args[0] == "thread/items/list" and call.args[1].get("turnId") == record["turn_id"]]
        self.assertEqual(len(reads), 1)
        state, = self.store.db.execute("""SELECT COUNT(*),json_extract(value,'$.state'),
            json_extract(value,'$.native_status'),COUNT(DISTINCT json_extract(value,'$.terminal_at'))
            FROM metadata WHERE key GLOB 'mcp_execution:*' GROUP BY 2,3""")
        self.assertEqual(tuple(state), (EXECUTION_LIMIT, "completed", "completed", 1))
        self.assertEqual(self.content(record, await self.tasks.get(record["id"]))["summary"], "shared A")
