"""Queue and goal reservation regressions from the v0.5.0 audit."""

import asyncio
import json
import sqlite3
from contextlib import closing
from unittest.mock import patch

from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.audit_v050_native import AuditNativeHarness


class AuditReservationTest(AuditNativeHarness):
    async def idle_task(self, limit):
        task_id = (await self.start_task())["id"]
        await self.until(task_id, ("completed",))
        await dispatch(self.service, "codex_settings", {"task_id": task_id, "scope": "next",
            "budget": {"max_turns": limit}, "operation_id": "set-limit"})
        self.assert_usage(task_id, 1, 0)
        return task_id

    def assert_usage(self, task_id, turns, reserved):
        usage = self.service.get(task_id)["family_usage"]
        self.assertEqual((usage["turns"], usage["reserved_turns"]), (turns, reserved))
        if not reserved:
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE task_id=?",
                                                    (task_id,)).fetchone())

    def assert_queue_attribution(self, task_id, *, inferred):
        marker = "queued_turn_attribution_inferred"
        usage = self.service.get(task_id)["family_usage"]
        self.assertEqual(usage["gaps"].count(marker), int(inferred))
        saved = self.store.db.execute("SELECT gaps FROM resource_threads WHERE task_id=?", (task_id,)).fetchone()[0]
        self.assertEqual(json.loads(saved).count(marker), int(inferred))
        if inferred:
            self.assertFalse(usage["complete"])

    def reservations(self, task_id):
        return [tuple(row) for row in self.store.db.execute("""
            SELECT id,state,turns,queue_id FROM resource_reservations
            WHERE task_id=? AND turns>0 ORDER BY rowid""", (task_id,))]

    async def reopen(self, snapshot=None):
        await self.service.close()
        self.store.close()
        if snapshot is not None:
            # Restore only the committed crash image. Discard worker cleanup.
            with closing(sqlite3.connect(self.state / "state.sqlite3")) as destination:
                snapshot.backup(destination)
        self.store = Store(self.state)
        self.service = self.new_service()

    async def resume(self, task_id, key):
        await dispatch(self.service, "codex_resume", {"task_id": task_id, "operation_id": key})

    async def follow_up(self, task_id):
        return await dispatch(self.service, "codex_send", {"task_id": task_id,
            "prompt": "fresh work", "operation_id": "fresh"})

    async def assert_follow_up_blocked(self, task_id, limit):
        before = self.outbound("turn/start")
        with self.assertRaises(BridgeError) as blocked:
            await self.follow_up(task_id)
        error = blocked.exception
        self.assertEqual((error.code, error.uncertain), ("budget_exceeded", False))
        self.assertEqual((error.details["what"], error.details["observed"], error.details["limit"]),
                         ("max_turns", limit, limit))
        self.assertEqual(self.outbound("turn/start"), before)

    async def queue(self, task_id, action, key, **args):
        return await dispatch(self.service, "codex_queue", {"task_id": task_id,
            "action": action, "operation_id": key, **args})

    async def reordered_queue(self):
        task_id = await self.idle_task(3)
        a, b = [(await self.queue(task_id, "add", key, prompt=key))["queuedSubmission"]["id"] for key in ("A", "B")]
        await self.queue(task_id, "reorder", "reorder", ordered_ids=[b, a])
        self.assertEqual([row["id"] for row in (await self.service.queue(task_id))["data"]], [b, a])
        self.assert_usage(task_id, 1, 2)
        return task_id, a, b

    async def test_r3_reordered_queue_implicit_start(self):
        await self.check_delete_and_follow_up(explicit=False)

    async def test_r3_reordered_queue_explicit_start(self):
        await self.check_delete_and_follow_up(explicit=True)

    async def check_delete_and_follow_up(self, *, explicit):
        task_id, a, b = await self.reordered_queue()
        args = {"queued_id": b} if explicit else {}
        # Observe the borrowed slot before the start acknowledgement clears queue_owner.
        gate = self.gate_call("start", "thread/queue/start", before=True)
        start = asyncio.create_task(self.queue(task_id, "start", "consume", **args))
        try:
            await gate.wait()
            borrowed, = self.store.db.execute("""SELECT queue_id FROM resource_reservations
                WHERE task_id=? AND queue_owner='consume' AND turns=1""", (task_id,))
            self.assertEqual(borrowed["queue_id"], b)
            self.assertFalse(self.store.db.in_transaction)
            self.assertFalse(self.service.admission_lock.locked())
            self.assertTrue(self.service.family_locks[task_id].locked())
        finally:
            gate.release.set()
            started = await asyncio.wait_for(start, 5)

        frame, = self.outbound("thread/queue/start")
        expected = {"threadId": started["thread_id"], "queuedSubmissionId": b}
        self.assertEqual(frame["params"], expected)
        done = await self.until(task_id, ("completed",))
        self.assertEqual((done["turn_id"], done["summary"]), (started["turn_id"], "Fixture summary: B"))
        self.assertEqual([row["id"] for row in (await self.service.queue(task_id))["data"]], [a])
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)
        self.assert_queue_attribution(task_id, inferred=False)
        self.assertTrue((await self.queue(task_id, "delete", "delete-A", queued_id=a))["deleted"])
        await self.resume(task_id, "resume")
        self.assertEqual((await self.service.queue(task_id))["data"], [])
        self.assertEqual(self.reservations(task_id), [])
        self.assert_usage(task_id, 2, 0)
        self.assert_queue_attribution(task_id, inferred=False)
        self.assertEqual(await self.queue(task_id, "start", "consume", **args), started)
        with self.assertRaises(BridgeError) as conflict:
            await self.queue(task_id, "start", "consume", **({} if explicit else {"queued_id": b}))
        self.assertEqual(conflict.exception.code, "operation_conflict")
        self.assertEqual(self.outbound("thread/queue/start"), [frame])
        next_turn = await self.follow_up(task_id)
        done = await self.until(task_id, ("completed",))
        self.assertEqual((done["turn_id"], done["summary"]), (next_turn["turn_id"], "Fixture summary: fresh work"))
        self.assert_usage(task_id, 3, 0)

    async def test_r3_simultaneous_starts_and_exact_retries_across_restart(self):
        task_id, a, b = await self.reordered_queue()
        await self.reopen()
        await self.resume(task_id, "restore-queue")
        gate = self.gate_call("head", "thread/queue/list", before=True)
        first = asyncio.create_task(self.queue(task_id, "start", "first"))
        try:
            await gate.wait()
            duplicate = asyncio.create_task(self.queue(task_id, "start", "first"))
            with self.assertRaises(BridgeError) as second:
                await asyncio.wait_for(self.queue(task_id, "start", "second"), 5)
            self.assertEqual(second.exception.code, "state_conflict")
            self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE queue_owner IS NOT NULL").fetchone())
        finally:
            gate.release.set()
            started = await asyncio.wait_for(first, 5)
        self.assertEqual(await duplicate, started)
        await self.until(task_id, ("completed",))
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [b])
        self.assert_usage(task_id, 2, 1)
        await self.reopen()
        self.assertEqual(await self.queue(task_id, "start", "first"), started)
        with self.assertRaises(BridgeError) as replay:
            await self.queue(task_id, "start", "second")
        self.assertEqual(replay.exception.as_dict(), second.exception.as_dict())
        self.assertEqual(self.service.backend.frames, [])
        await self.queue(task_id, "start", "explicit-A", queued_id=a)
        done = await self.until(task_id, ("completed",))
        self.assertEqual(done["summary"], "Fixture summary: A")
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [a])
        self.assert_usage(task_id, 3, 0)
        self.assert_queue_attribution(task_id, inferred=False)
        self.assertEqual(self.reservations(task_id), [])
        await self.assert_follow_up_blocked(task_id, 3)

    async def test_r3_native_consumption_during_head_lookup_does_not_start_the_next_entry(self):
        task_id, a, _ = await self.reordered_queue()
        gate = self.gate_call("old-head", "thread/queue/list")
        starting = asyncio.create_task(self.queue(task_id, "start", "raced"))
        try:
            await gate.wait()
            # A separate native consumer takes B after the bridge read its ID.
            await self.service.backend.call("thread/queue/start", {"threadId": self.service.task(task_id)["thread_id"]})
            done = await self.until(task_id, ("completed",))
            self.assertEqual(done["summary"], "Fixture summary: B")
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", False))
        self.assertEqual(len(self.outbound("thread/queue/start")), 1)
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)
        await self.queue(task_id, "start", "fresh-A", queued_id=a)
        await self.until(task_id, ("completed",))
        self.assert_usage(task_id, 3, 0)

    async def native_turn(self, task_id, queue_id=None):
        method, params = ("thread/queue/start", {"queuedSubmissionId": queue_id}) if queue_id else (
            "turn/start", {"input": [{"type": "text", "text": "independent", "text_elements": []}]})
        result = await self.service.backend.call(method, {"threadId": self.service.task(task_id)["thread_id"], **params})
        turn_id = result["turn"]["id"]
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda:
                self.store.task_head(task_id)["turn_id"] == turn_id
                and self.store.task_head(task_id)["status"] == "completed"), 5)
        return turn_id

    async def test_r3_first_verified_head_survives_recovery_without_queue_notice(self):
        await self.check_start_during_recovery("thread/queue/list", notify=False)

    async def test_r3_auto_start_during_recovered_history_lookup_cannot_advance_the_head(self):
        await self.check_start_during_recovery("thread/turns/list", notify=True)

    async def test_r3_verified_uncertain_owner_pins_before_rechecking_its_model(self):
        await self.check_start_during_recovery("model/list", notify=False, loaded=True)

    async def test_r3_verified_uncertain_owner_can_start_an_unchanged_head(self):
        task_id, a, b = await self.reordered_queue()
        self.service.lifecycle.uncertain(task_id)
        await self.queue(task_id, "start", "unchanged")
        await self.until(task_id, ("completed",))
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [b])
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)

    async def check_start_during_recovery(self, method, *, notify, loaded=False):
        task_id, a, b = await self.reordered_queue()
        if loaded:
            self.service.lifecycle.uncertain(task_id)
        else:
            await self.reopen()
        gate = self.gate_call("recovery-head", method)
        starting = asyncio.create_task(self.queue(task_id, "start", "raced"))
        try:
            await gate.wait()
            self.assertTrue(self.service.trust.verified(self.service.task(task_id)))
            await self.native_turn(task_id, b)
            if notify:
                await self.service.on_message({"method": "thread/queue/changed",
                    "params": {"threadId": self.service.task(task_id)["thread_id"]}})
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        # Recovery did send a thread/resume, but no second start may be attempted.
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", True))
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [b])
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)
        await self.reopen()
        with self.assertRaisesRegex(BridgeError, "queued_id") as replay:
            await self.queue(task_id, "start", "raced")
        self.assertEqual((replay.exception.code, replay.exception.uncertain), ("state_conflict", True))
        self.assertEqual(self.service.backend.frames, [])
        await self.queue(task_id, "start", "fresh-A", queued_id=a)
        await self.until(task_id, ("completed",))
        self.assert_usage(task_id, 3, 0)

    async def test_r3_consumption_during_model_selection_settles_the_missing_entry(self):
        await self.check_consumed_entry("model/list", before=False)

    async def test_r3_consumption_before_explicit_selection_settles_the_missing_entry(self):
        await self.check_consumed_entry("thread/queue/list", before=True)

    async def check_consumed_entry(self, method, *, before):
        task_id, a, b = await self.reordered_queue()
        gate = self.gate_call("consumed", method, before=before)
        starting = asyncio.create_task(self.queue(task_id, "start", "raced", queued_id=b))
        try:
            await gate.wait()
            await self.native_turn(task_id, b)
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", False))
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [b])
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)

    async def test_r3_reorder_during_model_selection_cannot_start_the_old_head(self):
        task_id, a, b = await self.reordered_queue()
        thread = self.service.task(task_id)["thread_id"]
        gate = self.gate_call("model", "model/list")
        starting = asyncio.create_task(self.queue(task_id, "start", "raced"))
        try:
            await gate.wait()
            await self.service.backend.call("thread/queue/reorder", {"threadId": thread, "queuedSubmissionIds": [a, b]})
            await self.service.on_message({"method": "thread/queue/changed", "params": {"threadId": thread}})
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", False))
        self.assertEqual(self.outbound("thread/queue/start"), [])
        self.assert_usage(task_id, 1, 2)
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a), ("B", "queued", 1, b)])
        await self.queue(task_id, "start", "fresh-B", queued_id=b)
        await self.until(task_id, ("completed",))
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)

    async def test_r3_queue_notice_while_waiting_for_writer_returns_the_exact_loan(self):
        await self.check_waiting_writer(regrant=False)

    async def test_r3_replacing_the_grant_cannot_reset_the_writers_queue_revision(self):
        await self.check_waiting_writer(regrant=True)

    async def check_waiting_writer(self, *, regrant):
        task_id, a, b = await self.reordered_queue()
        thread = self.service.task(task_id)["thread_id"]
        backend = self.service.backend
        capture, waiting = backend.write_guard, asyncio.Event()
        def write_guard(message):
            guard = capture(message)
            if message.get("method") == "thread/queue/start":
                waiting.set()
            return guard
        gate = self.gate_call("before-write", "thread/queue/start", before=True)
        starting = asyncio.create_task(self.queue(task_id, "start", "raced", queued_id=b))
        await gate.wait()
        with patch.object(backend, "write_guard", write_guard):
            async with backend.write_lock:
                gate.release.set()
                await asyncio.wait_for(waiting.wait(), 5)
                # Ingress invalidates the selection even before the event worker can update the task.
                notice = {"method": "thread/queue/changed", "params": {"threadId": thread}}
                self.service.trust.on_ingress(notice)
                self.service.trust.discard(notice)
                if regrant:
                    self.service.trust.grant(self.service.task(task_id))
                    self.assertEqual(self.service.trust.live[thread].queue_revision, 0)
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", False))
        with self.assertRaises(BridgeError) as replay:
            await self.queue(task_id, "start", "raced", queued_id=b)
        self.assertEqual(replay.exception.as_dict(), refusal.exception.as_dict())
        self.assertEqual(self.outbound("thread/queue/start"), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE queue_owner IS NOT NULL").fetchone())
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a), ("B", "queued", 1, b)])
        self.assert_usage(task_id, 1, 2)
        await self.queue(task_id, "start", "fresh-B", queued_id=b)
        await self.until(task_id, ("completed",))
        self.assert_usage(task_id, 2, 1)

    async def test_r3_same_id_text_edit_without_notice_cannot_reuse_a_selection(self):
        task_id, a, b = await self.reordered_queue()
        thread = self.service.task(task_id)["thread_id"]
        gate = self.gate_call("model", "model/list")
        starting = asyncio.create_task(self.queue(task_id, "start", "raced", queued_id=b))
        try:
            await gate.wait()
            await self.service.backend.call("thread/queue/update", {"threadId": thread, "queuedSubmissionId": b,
                "input": [{"type": "text", "text": "different text", "text_elements": []}]})
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertFalse(refusal.exception.uncertain)
        self.assertEqual(self.outbound("thread/queue/start"), [])
        self.assert_usage(task_id, 1, 2)
        await self.queue(task_id, "start", "fresh-B", queued_id=b)
        done = await self.until(task_id, ("completed",))
        self.assertEqual(done["summary"], "Fixture summary: different text")
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)

    async def test_r3_account_change_at_writer_releases_only_the_unsent_control(self):
        task_id, a, b = await self.reordered_queue()
        gate = self.gate_call("writer", "thread/queue/start", before=True)
        starting = asyncio.create_task(self.queue(task_id, "start", "raced"))
        try:
            await gate.wait()
            self.assertTrue(self.service.task(task_id)["turn_start"])
            await self.service.on_message({"method": "account/updated", "params": {}})
        finally:
            gate.release.set()
        with self.assertRaises(BridgeError) as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("scope_unverified", False))
        task = self.service.task(task_id)
        self.assertEqual(task["status"], "needs_resume")
        self.assertIsNone(task["turn_start"])
        self.assertFalse(self.service.trust.verified(task))
        self.assertNotIn("turn", [c["kind"] for c in self.store.claims(task_id=task_id)])
        self.assertEqual(self.outbound("thread/queue/start"), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE queue_owner IS NOT NULL").fetchone())
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a), ("B", "queued", 1, b)])
        self.assert_usage(task_id, 1, 2)
        with self.assertRaises(BridgeError) as replay:
            await self.queue(task_id, "start", "raced")
        self.assertEqual(replay.exception.as_dict(), refusal.exception.as_dict())

    async def test_r3_coalesced_auto_starts_charge_distinct_turns_after_restart(self):
        task_id, a, b = await self.reordered_queue()
        # Both starts and completions overtake the next queue observation.
        turns = [await self.native_turn(task_id, entry) for entry in (b, a)]
        self.assertNotEqual(*turns)
        await self.reopen()
        for key in ("resume", "resume-again"):
            await self.resume(task_id, key)
            self.assert_usage(task_id, 3, 0)
            self.assertEqual(self.service.get(task_id)["family_usage"]["native_turns"], 0)
            self.assert_queue_attribution(task_id, inferred=True)
            self.assertEqual(self.reservations(task_id), [])
        self.assertEqual(self.outbound("thread/queue/start"), [])
        await self.assert_follow_up_blocked(task_id, 3)

    async def test_r3_one_auto_start_and_external_deletion_cannot_charge_two_turns(self):
        await self.check_missing_start(unrelated=False)

    async def test_r3_turn_observed_while_both_entries_pending_is_not_a_successor(self):
        await self.check_missing_start(unrelated=True)

    async def test_r3_unobserved_external_deletion_marks_ambiguous_attribution_across_restarts(self):
        task_id, a, b = await self.reordered_queue()
        await self.native_turn(task_id)
        # No intervening queue list can distinguish this independent turn
        # plus a deletion from the two auto-starts in the previous case.
        await self.native_turn(task_id, b)
        await self.service.backend.call("thread/queue/delete", {
            "threadId": self.service.task(task_id)["thread_id"], "queuedSubmissionId": a})
        await self.reopen()
        for key in ("resume", "resume-again"):
            await self.resume(task_id, key)
            self.assert_usage(task_id, 3, 0)
            self.assert_queue_attribution(task_id, inferred=True)
        self.assertEqual(self.outbound("thread/queue/start"), [])
        await self.reopen()
        self.assert_usage(task_id, 3, 0)
        self.assert_queue_attribution(task_id, inferred=True)
        await self.assert_follow_up_blocked(task_id, 3)
        # This gap concerns the source of a turn, independent of its tokens.
        task = self.service.task(task_id)
        self.service.resources.tokens(task, {"turnId": task["turn_id"],
            "tokenUsage": {"total": {"totalTokens": 15, "inputTokens": 10, "outputTokens": 5}}})
        self.assertEqual(self.service.resources.fork_baseline(task), {"input": 10, "output": 5, "total": 15})
        self.assert_queue_attribution(task_id, inferred=True)

    async def check_missing_start(self, *, unrelated):
        task_id, a, b = await self.reordered_queue()
        if unrelated:
            await self.native_turn(task_id)
            self.assertEqual([q["id"] for q in (await self.service.queue(task_id))["data"]], [b, a])
        await self.native_turn(task_id, b)
        await self.service.backend.call("thread/queue/delete", {
            "threadId": self.service.task(task_id)["thread_id"], "queuedSubmissionId": a})
        await self.reopen()
        for key in ("resume", "resume-again"):
            await self.resume(task_id, key)
            # A missing entry is not a second observed execution. Keep one
            # unresolved slot until there is separate evidence to settle it.
            self.assert_usage(task_id, 2, 1)
            self.assertEqual(self.service.get(task_id)["family_usage"]["native_turns"], int(unrelated))
        self.assertEqual(self.outbound("thread/queue/start"), [])
        await self.assert_follow_up_blocked(task_id, 3)

    async def test_r3_bounded_history_cannot_charge_an_interleaved_thread(self):
        task_id, a, b = await self.reordered_queue()
        other = (await self.start_task(path="other", key="other"))["id"]
        await self.until(other, ("completed",))
        await self.native_turn(task_id, b)
        await self.native_turn(other)
        await self.native_turn(task_id, a)
        await self.reopen()
        # The only prior ordinal inside this window belongs to another thread.
        with patch("codex_local_mcp.resources.QUEUE_TURN_WINDOW", 1):
            await self.resume(task_id, "short-window")
            self.assert_usage(task_id, 2, 1)
        await self.resume(task_id, "full-window")
        self.assert_usage(task_id, 3, 0)
        self.assert_usage(other, 1, 0)
        self.assertEqual(self.service.get(other)["family_usage"]["native_turns"], 1)

    async def test_r3_auto_start_before_writer_charges_only_the_absent_entry(self):
        task_id, a, b = await self.reordered_queue()
        gate = self.gate_call("before-write", "thread/queue/start", before=True)
        starting = asyncio.create_task(self.queue(task_id, "start", "raced"))
        try:
            await gate.wait()
            # Native A overtakes the bridge while it owns B's provisional loan.
            await self.service.backend.call("thread/queue/start", {
                "threadId": self.service.task(task_id)["thread_id"], "queuedSubmissionId": a})
            done = await self.until(task_id, ("completed",))
            self.assertEqual(done["summary"], "Fixture summary: A")
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertFalse(refusal.exception.uncertain)
        with self.assertRaises(BridgeError) as replay:
            await self.queue(task_id, "start", "raced")
        self.assertEqual(replay.exception.as_dict(), refusal.exception.as_dict())
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [a])
        self.assertEqual(self.reservations(task_id), [("B", "queued", 1, b)])
        self.assert_usage(task_id, 2, 1)
        await self.queue(task_id, "start", "fresh-B", queued_id=b)
        await self.until(task_id, ("completed",))
        self.assert_usage(task_id, 3, 0)

    async def test_r3_conflicting_native_identity_never_retargets_an_accepted_slot(self):
        task_id, a, b = await self.reordered_queue()
        thread = self.service.task(task_id)["thread_id"]
        duplicate = await self.service.backend.call("thread/queue/add", {"threadId": thread,
            "clientUserMessageId": "B", "input": [{"type": "text", "text": "different", "text_elements": []}]})
        await self.service.queue(task_id)
        for key, args in (("unverified", {}), ("ambiguous", {"queued_id": b})):
            with self.assertRaisesRegex(BridgeError, "queued_id") as caught:
                await self.queue(task_id, "start", key, **args)
            self.assertEqual(caught.exception.code, "state_conflict")
        self.assertEqual(self.outbound("thread/queue/start"), [])
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a), ("B", "queued", 1, b)])
        await self.service.backend.call("thread/queue/delete", {"threadId": thread,
            "queuedSubmissionId": duplicate["queuedSubmission"]["id"]})
        await self.queue(task_id, "start", "verified", queued_id=b)
        await self.until(task_id, ("completed",))
        self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
        self.assert_usage(task_id, 2, 1)

    async def test_r3_native_head_without_a_local_slot_needs_its_own_budget(self):
        task_id = await self.idle_task(2)
        external = await self.service.backend.call("thread/queue/add", {
            "threadId": self.service.task(task_id)["thread_id"], "clientUserMessageId": "external",
            "input": [{"type": "text", "text": "external", "text_elements": []}]})
        local = await self.queue(task_id, "add", "local", prompt="local")
        with self.assertRaises(BridgeError) as caught:
            await self.queue(task_id, "start", "at-cap")
        self.assertEqual((caught.exception.code, caught.exception.uncertain), ("budget_exceeded", False))
        self.assertEqual(self.outbound("thread/queue/start"), [])
        await dispatch(self.service, "codex_settings", {"task_id": task_id, "scope": "next",
            "budget": {"max_turns": 3}, "operation_id": "raise-limit"})
        await self.queue(task_id, "start", "allowed")
        await self.until(task_id, ("completed",))
        frame, = self.outbound("thread/queue/start")
        self.assertEqual(frame["params"]["queuedSubmissionId"], external["queuedSubmission"]["id"])
        self.assert_usage(task_id, 2, 1)
        self.assertEqual(self.reservations(task_id), [("local", "queued", 1, local["queuedSubmission"]["id"])])

    async def test_r3_interrupted_start_recovers_consumed_entry_without_replay(self):
        task_id, a, b = await self.reordered_queue()
        gate = self.gate_call("lost", "thread/queue/start", error=TimeoutError("Lost start acknowledgement"))
        starting = asyncio.create_task(self.queue(task_id, "start", "lost-start"))
        with closing(sqlite3.connect(":memory:")) as snapshot:
            try:
                await gate.wait()
                done = await self.until(task_id, ("completed",))
                self.assertEqual(done["summary"], "Fixture summary: B")
                self.store.db.backup(snapshot)
            finally:
                gate.release.set()
                with self.assert_operation_timeout():
                    await asyncio.wait_for(starting, 5)
            frame, = self.outbound("thread/queue/start")
            self.assertEqual(frame["params"]["queuedSubmissionId"], b)
            await self.reopen(snapshot)
        for key in ("resume", "resume-again"):
            await self.resume(task_id, key)
            self.assertEqual(self.reservations(task_id), [("A", "queued", 1, a)])
            self.assert_usage(task_id, 2, 1)
        with self.assertRaises(BridgeError) as replay:
            await self.queue(task_id, "start", "lost-start")
        self.assertEqual((replay.exception.code, replay.exception.uncertain), ("operation_uncertain", True))
        self.assertEqual(self.outbound("thread/queue/start"), [])
        await self.queue(task_id, "start", "remaining", queued_id=a)
        await self.until(task_id, ("completed",))
        self.assert_usage(task_id, 3, 0)

    async def test_r3_child_crash_before_writer_returns_only_its_own_loan(self):
        parent = (await self.start_task("native_children"))["id"]
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda: bool(self.service.requests(parent))), 5)
        request = self.service.requests(parent)[0]
        child = request["task_id"]
        await self.service.respond(request["id"], {"decision": "decline"})
        await self.until(parent, ("completed",))
        self.service.resources.set_budget(parent, {"max_turns": 3})
        p, c = [(await self.queue(task, "add", key, prompt=key))["queuedSubmission"]["id"]
                for task, key in ((parent, "parent-entry"), (child, "child-entry"))]
        gate = self.gate_call("child", "thread/queue/start", before=True,
                              error=BridgeError("Stopped before write", code="state_conflict"))
        starting = asyncio.create_task(self.queue(child, "start", "child-start"))
        with closing(sqlite3.connect(":memory:")) as snapshot:
            try:
                await gate.wait()
                self.assertTrue(self.service.family_locks[parent].locked())
                self.assertEqual(self.store.db.execute("""SELECT queue_id FROM resource_reservations
                    WHERE queue_owner='child-start'""").fetchone()[0], c)
                self.store.db.backup(snapshot)
            finally:
                gate.release.set()
                with self.assertRaisesRegex(BridgeError, "Stopped before write"):
                    await asyncio.wait_for(starting, 5)
            await self.reopen(snapshot)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE queue_owner IS NOT NULL").fetchone())
        self.assert_usage(child, 1, 2)
        with self.assertRaises(BridgeError) as replay:
            await self.queue(child, "start", "child-start")
        self.assertEqual(replay.exception.code, "operation_uncertain")
        await self.resume(child, "resume-child")
        await self.queue(child, "start", "child-new", queued_id=c)
        await self.until(child, ("completed",))
        self.assertEqual(self.reservations(parent), [("parent-entry", "queued", 1, p)])
        self.assertEqual(self.reservations(child), [])
        self.assert_usage(parent, 2, 1)
        self.assertEqual([m["params"]["queuedSubmissionId"] for m in self.outbound("thread/queue/start")], [c])

    async def goal_args(self):
        return {"task_id": await self.idle_task(2), "action": "set", "objective": "Check the fixture",
                "status": "active", "user_requested": True, "operation_id": "goal"}

    async def recover_goal(self, args, snapshot, *, armed, written):
        task_id = args["task_id"]
        evidence = """SELECT o.state,o.fingerprint,o.result,d.data FROM operations o
            JOIN operation_details d ON d.id=o.id WHERE o.id='goal'"""
        original = snapshot.execute(evidence).fetchone()
        self.assertEqual(original[0], "running")
        state = "goal_enabling" if armed else "goal_admitted"
        self.assertEqual(snapshot.execute("SELECT state,turns FROM resource_reservations WHERE id='goal'").fetchone(),
                         (state, 1))
        await self.reopen(snapshot)
        self.assertEqual(tuple(self.store.db.execute(evidence).fetchone()), ("uncertain", *original[1:]))
        self.assert_usage(task_id, 1, int(armed))
        with self.assertRaises(BridgeError) as replay:
            await dispatch(self.service, "codex_goal", args)
        self.assertEqual((replay.exception.code, replay.exception.uncertain), ("operation_uncertain", True))
        with self.assertRaises(BridgeError) as changed:
            await dispatch(self.service, "codex_goal", {**args, "objective": "Different"})
        self.assertEqual(changed.exception.code, "operation_conflict")
        self.assertEqual(self.service.backend.frames, [])
        for key in ("resume", "resume-again"):
            await self.resume(task_id, key)
            goal = (await self.service.goal(task_id))["goal"]
            self.assertEqual((goal or {}).get("status"), "active" if written else None)
            self.assert_usage(task_id, 1, int(written))
        self.assertEqual(self.outbound("thread/goal/set"), [])

    async def test_r4_goal_admitted_before_writer_restart(self):
        args = await self.goal_args()
        gate = self.gate_call("before-arm", "thread/goal/set", before=True,
                              error=BridgeError("Stopped before goal write", code="state_conflict"))
        enabling = asyncio.create_task(dispatch(self.service, "codex_goal", args))
        with closing(sqlite3.connect(":memory:")) as snapshot:
            try:
                await gate.wait()
                self.assertFalse(self.store.db.in_transaction)
                self.store.db.backup(snapshot)
            finally:
                gate.release.set()
                with self.assertRaisesRegex(BridgeError, "Stopped before goal write"):
                    await asyncio.wait_for(enabling, 5)
            self.assertEqual(self.outbound("thread/goal/set"), [])
            await self.recover_goal(args, snapshot, armed=False, written=False)
        await self.follow_up(args["task_id"])
        await self.until(args["task_id"], ("completed",))
        self.assert_usage(args["task_id"], 2, 0)

    async def test_r4_armed_goal_needs_native_evidence_before_releasing(self):
        args = await self.goal_args()
        arm = self.service.resources.arm_goal
        with closing(sqlite3.connect(":memory:")) as snapshot:
            def stop_after_arm(*values):
                arm(*values)
                self.assertFalse(self.store.db.in_transaction)
                self.store.db.backup(snapshot)
                raise BridgeError("Stopped after arm", code="state_conflict")

            with (patch.object(self.service.resources, "arm_goal", stop_after_arm),
                  self.assertRaisesRegex(BridgeError, "Stopped after arm")):
                await dispatch(self.service, "codex_goal", args)
            self.assertEqual(self.outbound("thread/goal/set"), [])
            await self.recover_goal(args, snapshot, armed=True, written=False)
        await self.follow_up(args["task_id"])
        await self.until(args["task_id"], ("completed",))
        self.assert_usage(args["task_id"], 2, 0)

    async def test_r4_goal_after_write_ack_and_interrupted_local_commit(self):
        args = await self.goal_args()
        task_id = args["task_id"]
        backend = self.service.backend
        writer = backend.process.stdin
        write, acknowledge, finish = writer.write, backend.on_ack, self.service.resources.finish
        with (closing(sqlite3.connect(":memory:")) as written, closing(sqlite3.connect(":memory:")) as acked,
              closing(sqlite3.connect(":memory:")) as interrupted):
            def after_write(data):
                write(data)
                if json.loads(data).get("method") == "thread/goal/set":
                    self.assertFalse(self.store.db.in_transaction)
                    self.store.db.backup(written)

            def after_ack(method, result):
                acknowledge(method, result)
                if method == "thread/goal/set":
                    self.assertFalse(self.store.db.in_transaction)
                    self.store.db.backup(acked)

            def during_commit(key, **kwargs):
                finish(key, **kwargs)
                if key == "goal" and "queued" in kwargs:
                    self.assertTrue(self.store.db.in_transaction)
                    self.assertEqual(self.reservations(task_id), [("goal", "goal_active", 1, None)])
                    # An independent reader sees only committed WAL frames.
                    with closing(sqlite3.connect(self.state / "state.sqlite3")) as source:
                        source.backup(interrupted)
                    raise BridgeError("Interrupted receipt commit", code="state_conflict")

            with (patch.object(writer, "write", after_write), patch.object(backend, "on_ack", after_ack),
                  patch.object(self.service.resources, "finish", during_commit),
                  self.assertRaisesRegex(BridgeError, "Interrupted receipt commit")):
                await dispatch(self.service, "codex_goal", args)
            self.assertEqual(len(self.outbound("thread/goal/set")), 1)
            for phase, snapshot in (("written", written), ("acknowledged", acked), ("committing", interrupted)):
                with self.subTest(phase=phase):
                    await self.recover_goal(args, snapshot, armed=True, written=True)
                    await self.assert_follow_up_blocked(task_id, 2)

        # The fake has no autonomous goal runner. Start its successor on the
        # native side, without another bridge operation or budget reservation.
        await self.service.backend.call("turn/start", {"threadId": self.service.task(task_id)["thread_id"],
            "input": [{"type": "text", "text": "goal successor", "text_elements": []}]})
        await self.until(task_id, ("completed",))
        for key in ("charged", "charged-again"):
            await self.resume(task_id, key)
            self.assert_usage(task_id, 2, 0)
            self.assertEqual(self.reservations(task_id), [])
