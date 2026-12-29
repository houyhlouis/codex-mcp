"""Queue reservations and operation receipts can have different outcomes."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable, RpcError
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.test_service import ServiceHarness


class OperationQueueTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.task_id = (await self.start_task())["id"]
        await self.until(self.task_id, ("completed",))
        await self.service.reconcile_claims(self.task_id)

    def add(self, key):
        return dispatch(self.service, "codex_queue", {"task_id": self.task_id, "action": "add",
            "prompt": "hold", "operation_id": key})

    def slot(self, key):
        return self.store.db.execute("SELECT state,turns,native_key,queue_id FROM resource_reservations WHERE id=?",
                                     (key,)).fetchone()

    def assert_receipt(self, key, state, outcome=None):
        row = self.store.db.execute("""SELECT o.state,o.result,d.data FROM operations o
            JOIN operation_details d ON d.id=o.id WHERE o.id=?""", (key,)).fetchone()
        self.assertEqual(row["state"], state)
        self.assertEqual(json.loads(row["data"]).get("operation_outcome"), outcome)
        self.assertEqual(json.loads(row["result"]).get("operation_rejected"),
                         True if outcome and outcome["acknowledgement"] == "rejected" else None)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM admissions WHERE operation_id=?", (key,)).fetchone())
        self.assertNotIn((self.task_id, "queue"), self.service.intent_inflight)

    async def reopen(self):
        await self.service.close()
        self.store.close()
        self.store = Store(self.state)
        self.service = self.new_service()

    async def test_only_the_guarded_queue_write_reports_execution_before_operation_ack(self):
        args = {"task_id": self.task_id, "action": "add", "prompt": "hold"}
        context = None

        async def add():
            nonlocal context
            context = self.service.operation_context.get()
            self.assertEqual(context.write_state, "before_write")
            result = await self.service.queue(**args, operation_id="guarded")
            self.assertEqual(context.write_state, "write_attempted")
            self.assertTrue(context.execution_write)
            return result

        scheduler = self.service.scheduler
        with patch.object(scheduler, "execution_sent", wraps=scheduler.execution_sent) as sent:
            await self.service.operation("guarded", "codex_queue", args, add)
        sent.assert_called_once_with("guarded")
        self.assertEqual(context.write_state, "acknowledged")
        self.assertIsNone(self.service.operation_context.get())

    async def test_rejected_parent_fences_a_late_native_write_in_a_child(self):
        release = asyncio.Event()
        workers = []

        async def child():
            await release.wait()
            await self.service.backend.call("model/list", {})

        async def refused():
            workers.append(asyncio.create_task(child()))
            raise BridgeError("Preflight refusal", code="state_conflict")

        with self.assertRaisesRegex(BridgeError, "Preflight refusal"):
            await self.service.operation("refused", "codex_rename", {"task_id": self.task_id}, refused)
        writer = self.service.backend.process.stdin
        with patch.object(writer, "write", wraps=writer.write) as written:
            release.set()
            with self.assertRaisesRegex(BridgeError, "rejected before native execution"):
                await workers[0]
            written.assert_not_called()
        self.assert_receipt("refused", "done", {"acknowledgement": "rejected", "error_code": "state_conflict"})

    async def test_unsent_queue_adds_restore_state_and_record_rejection(self):
        backend = self.service.backend
        writer = backend.process.stdin
        before = self.service.task(self.task_id)
        with patch.object(writer, "write", wraps=writer.write) as written:
            error = BridgeError("Budget reached before sending", code="budget_exceeded")
            with patch.object(self.service, "input_guard", side_effect=error), self.assertRaises(BridgeError) as budget:
                await self.add("budget")
            self.assert_receipt("budget", "done", {"acknowledgement": "rejected", "error_code": "budget_exceeded"})
            backend.unavailable_methods.add("thread/queue/add")
            with self.assertRaises(OptionalCapabilityUnavailable) as unsupported:
                await self.add("unsupported")
            self.assert_receipt("unsupported", "done", {"acknowledgement": "rejected",
                                                       "error_code": OptionalCapabilityUnavailable.code})
            self.assertFalse(unsupported.exception.uncertain)
        methods = [json.loads(call.args[0])["method"] for call in written.call_args_list]
        self.assertIn("thread/turns/list", methods)
        self.assertNotIn("thread/queue/add", methods)
        self.assertEqual(self.service.claim_snapshot(self.task_id, "queue")["state"], "inactive")
        after = self.service.task(self.task_id)
        for field in ("status", "queue_reservation", "queue_uncertain", "queued_after_turn_id"):
            self.assertEqual(after.get(field), before.get(field))
        await self.reopen()
        with patch.object(self.service.backend, "call") as native:
            for key, original in (("budget", budget.exception), ("unsupported", unsupported.exception)):
                self.assertIsNone(self.slot(key))
                with self.assertRaises(BridgeError) as replay:
                    await self.add(key)
                self.assertEqual(replay.exception.as_dict(), original.as_dict())
            native.assert_not_awaited()

    async def test_unsupported_add_cannot_restore_over_a_newer_reservation_or_claim(self):
        method = "thread/queue/add"
        gate = self.gate_call("add", method, before=True, error=OptionalCapabilityUnavailable(method, "fixture", {}))
        caller = asyncio.create_task(self.add("old"))
        await gate.wait()
        pending = self.store.task_head(self.task_id)["queue_reservation"]
        self.assertEqual(pending["id"], "old")
        newer = {**pending, "id": "newer", "outcome": "accepted"}
        self.service.lifecycle.queued(self.task_id, {"queue_reservation": newer})
        self.store.claim(self.task_id, "queue", "active", {"operation_id": "newer"})
        claim = self.service.claim_snapshot(self.task_id, "queue")
        gate.release.set()
        with self.assertRaises(OptionalCapabilityUnavailable):
            await caller
        self.assertEqual(self.service.claim_snapshot(self.task_id, "queue"), claim)
        self.assertEqual(self.store.task_head(self.task_id)["queue_reservation"], newer)
        self.assertIsNone(self.slot("old"))
        self.assert_receipt("old", "done", {"acknowledgement": "rejected",
                                            "error_code": OptionalCapabilityUnavailable.code})

    async def test_failed_history_lookup_restores_intent_before_reserving_a_submission(self):
        self.store.claim(self.task_id, "queue", "active", {"source": "observed"})
        with (patch.object(self.service, "latest_turn", side_effect=TimeoutError) as history,
              patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native):
            for _ in range(2):
                with self.assertRaises(BridgeError) as error:
                    await self.add("history")
                self.assertEqual((error.exception.code, error.exception.uncertain), ("native_timeout", False))
            history.assert_awaited_once()
        self.assertEqual([c.args[0] for c in native.await_args_list],
                         ["config/read", "config/read", "configRequirements/read", "model/list"])
        claim = self.service.claim_snapshot(self.task_id, "queue")
        self.assertEqual((claim["state"], claim["data"]), ("active", {"source": "observed"}))
        self.assertIsNone(self.service.task(self.task_id).get("queue_reservation"))
        self.assertIsNone(self.slot("history"))
        self.assert_receipt("history", "done", {"acknowledgement": "rejected", "error_code": "native_timeout"})

    async def test_worker_cancelled_after_dispatch_keeps_the_slot_and_never_replays(self):
        gate = self.gate_call("sent", "thread/queue/add")
        caller = asyncio.create_task(self.add("sent"))
        await gate.wait()
        self.service.operation_tasks["sent"].cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        task = self.service.task(self.task_id)
        self.assertTrue(task["queue_uncertain"])
        self.assertEqual(task["queue_reservation"]["outcome"], "uncertain")
        self.assert_receipt("sent", "uncertain")
        await self.reopen()
        with patch.object(self.service.backend, "call") as native, self.assertRaises(BridgeError):
            await self.add("sent")
        native.assert_not_awaited()
        self.assertEqual(tuple(self.slot("sent")), ("uncertain", 1, "sent", None))
        self.assert_receipt("sent", "uncertain")

    async def test_budget_failure_after_native_ack_preserves_acceptance_and_uncertain_receipt(self):
        error = BridgeError("Budget reached during refresh", code="budget_exceeded")
        with patch.object(self.service, "sync_queue", side_effect=error), self.assertRaises(BridgeError):
            await self.add("accepted")
        task = self.service.task(self.task_id)
        self.assertEqual(task["queue_reservation"]["outcome"], "accepted")
        self.assertFalse(task["queue_uncertain"])
        queue = await self.service.backend.call("thread/queue/list", {"threadId": task["thread_id"]})
        self.assertEqual(tuple(self.slot("accepted")), ("uncertain", 1, "accepted", queue["data"][0]["id"]))
        self.assert_receipt("accepted", "uncertain")

    async def test_missing_submission_refreshes_the_queue_and_keeps_other_slots(self):
        queued = await self.add("pending")
        original = self.service.backend.call

        async def missing(method, params, **kwargs):
            if method == "thread/queue/delete":
                raise RpcError({"code": -32602, "message": "queued submission not found"})
            return await original(method, params, **kwargs)

        with (patch.object(self.service.backend, "call", missing),
              patch.object(self.service, "sync_queue", wraps=self.service.sync_queue) as refresh,
              self.assertRaisesRegex(BridgeError, "may already be running") as failure):
            await self.service.queue(self.task_id, "delete", queued_id="missing")
        self.assertEqual(failure.exception.code, "invalid_arguments")
        refresh.assert_awaited_once_with(self.task_id)
        self.assertEqual(tuple(self.slot("pending")), ("queued", 1, "pending", queued["queuedSubmission"]["id"]))

    async def test_second_add_keeps_first_reservation_and_replays_its_own_ack_after_restart(self):
        first = await self.add("first")
        second = await self.add("second")
        self.assertNotEqual(first["queuedSubmission"]["id"], second["queuedSubmission"]["id"])
        self.assertEqual(self.service.task(self.task_id)["queue_reservation"]["id"], "first")
        await self.reopen()
        with patch.object(self.service.backend, "call") as native:
            for key, response in (("first", first), ("second", second)):
                self.assertEqual(await self.add(key), response)
                self.assert_receipt(key, "done", {"acknowledgement": "acknowledged", "error_code": None})
                self.assertEqual(tuple(self.slot(key)), ("queued", 1, key, response["queuedSubmission"]["id"]))
            native.assert_not_awaited()
