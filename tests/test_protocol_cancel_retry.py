"""tasks/cancel across the native write boundary and broker recovery."""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from unittest.mock import patch

from codex_local_mcp.backend import AppServer, NATIVE_RPC_TIMEOUT
from codex_local_mcp.contract import codex_compatibility
from codex_local_mcp.protocol_tasks import PREFIX, ProtocolTasks, read_execution
from codex_local_mcp.retention import Retention
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.test_backend_backpressure import MemoryProcess, encoded
from tests.test_native_deadlines import rpc_clock
from tests.test_service import ServiceHarness
from tests.test_task_dependencies import InputHarness


class ActiveTurnServer(AppServer):
    """A native owner that still has the same active turn after reconnect.

    Exercise AppServer.call, the write guard, on_write and the response reader.
    Interrupt acknowledgement deliberately does not finish the turn.
    """
    hold_ack = reject = False

    async def start(self):
        self.version = "codex-cli 0.167.0"
        self.compatibility = codex_compatibility(self.version)
        self.closed = False
        self.generation += 1
        self.process = MemoryProcess()
        self.process.stdin.write = self.write
        self.reader_task = asyncio.create_task(self._read())
        self.sent = asyncio.Event()

    def reply(self, frame, **payload):
        self.process.stdout.feed_data(encoded({"id": frame["id"], **payload}))

    def write(self, data):
        frame = json.loads(data)
        method, params = frame["method"], frame["params"]
        turn = {"id": "turn", "status": "inProgress", "items": []}
        if method == "model/list":
            result = {"data": [{"id": "fixture", "model": "fixture", "isDefault": True,
                "defaultReasoningEffort": "medium", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}]}]}
        elif method == "config/read":
            result = {"config": {"model_provider": "offline"}}
        elif method == "configRequirements/read":
            result = {"requirements": None}
        elif method in ("thread/start", "thread/read", "thread/resume"):
            result = {"thread": {"id": "thread", "cwd": str(self.project), "canAcceptDirectInput": True,
                "source": "appServer", "sessionId": "thread", "ephemeral": False, "modelProvider": "offline",
                "environments": [{"environmentId": "local", "cwd": str(self.project), "runtimeWorkspaceRoots": [str(self.project)]}],
                "status": {"type": "idle" if method == "thread/start" else "active"}}}
            if method != "thread/read":
                result.update(cwd=params["cwd"], runtimeWorkspaceRoots=params["runtimeWorkspaceRoots"],
                    activePermissionProfile={"id": params["permissions"]}, approvalPolicy=params["approvalPolicy"],
                    approvalsReviewer="user", sandbox={"type": "readOnly", "networkAccess": False},
                    model="fixture", modelProvider="offline")
        elif method == "turn/start":
            result = {"turn": turn}
        elif method == "thread/turns/list":
            result = {"data": [turn], "nextCursor": None}
        elif method == "thread/goal/get":
            result = {"goal": None}
        elif method in ("thread/items/list", "thread/queue/list", "thread/list", "thread/backgroundTerminals/list"):
            result = {"data": [], "nextCursor": None}
        elif method == "turn/interrupt":
            self.interrupts.append(params)
            self.frame = frame
            self.sent.set()
            if self.hold_ack:
                return
            if self.reject:
                self.reply(frame, error={"code": -32603, "message": "Temporary refusal"})
                return
            result = {}
        else:
            raise AssertionError(method)
        self.reply(frame, result=result)


class ProtocolCancelRetryTest(ServiceHarness):
    def new_service(self):
        service = ControlledService(self.cfg, self.store, backend_factory=ActiveTurnServer)
        service.backend.project = self.root
        service.backend.interrupts = self.interrupts
        return service

    async def asyncSetUp(self):
        self.interrupts = []
        await super().asyncSetUp()
        self.tasks = ProtocolTasks(self.service)
        created = await self.tasks.create("codex_start", {"workdir": str(self.root), "prompt": "hold",
            "operation_id": "start", "access": "read"})
        self.handle = created["taskId"]
        self.task_id = self.record()["bridge_task_id"]
        self.key = "mcp-cancel-" + self.handle
        self.target = {"threadId": "thread", "turnId": "turn"}

    def record(self):
        return read_execution(self.store, self.handle)

    def receipt(self, key):
        return self.store.db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()

    def details(self):
        return json.loads(self.store.db.execute("SELECT data FROM operation_details WHERE id=?", (self.key,)).fetchone()[0])

    def cancel(self):
        # Each broker request constructs a fresh ProtocolTasks instance.
        return ProtocolTasks(self.service).handle("cancel", {"taskId": self.handle})

    async def refusal(self):
        # The process died but on_exit has not yet run. No frame was sent.
        self.service.backend.process.returncode = 1
        with self.assertRaises(BridgeError) as refused:
            await self.cancel()
        self.assertEqual(refused.exception.code, "state_conflict")
        self.assertEqual(self.interrupts, [])
        key = refused.exception.ids["operation_id"]
        row = self.receipt(key)
        self.assertEqual(row["state"], "done")
        self.assertIs(json.loads(row["result"])["operation_rejected"], True)
        self.assertFalse(self.record()["cancel_requested"])
        return key

    async def reopen(self, snapshot=None):
        before = list(self.interrupts)
        await self.service.close()
        self.store.close()
        if snapshot is not None:
            with closing(sqlite3.connect(self.state / "state.sqlite3")) as destination:
                snapshot.backup(destination)
        self.store = Store(self.state)
        self.service = self.new_service()
        self.tasks = ProtocolTasks(self.service)
        self.assertEqual((await self.tasks.get(self.handle))["status"], "working")
        self.assertFalse(self.service.backend.alive)
        resumed = await dispatch(self.service, "codex_resume", {"task_id": self.task_id,
            "operation_id": "resume-" + str(self.store.highwater())})
        self.assertEqual((resumed["status"], resumed["thread_id"], resumed["turn_id"]), ("running", "thread", "turn"))
        self.assertEqual((await self.tasks.get(self.handle))["status"], "working")
        self.assertEqual(self.interrupts, before)

    async def test_explicit_retry_after_reopen_then_ack_replay(self):
        before = self.record()
        self.assertEqual(await self.refusal(), self.key)
        self.assertEqual(self.record(), before)
        original = dict(self.receipt(self.key))
        self.assertNotIn("cancel_attempt", self.details()["operation_outcome"])
        await self.reopen()
        # A direct retry of the v0.3.0 key still gets the original refusal.
        with self.assertRaises(BridgeError) as cached:
            await dispatch(self.service, "codex_interrupt", {"task_id": self.task_id,
                "expected_turn_id": "turn", "operation_id": self.key})
        self.assertEqual(cached.exception.code, "state_conflict")
        self.assertEqual(self.interrupts, [])
        for _ in range(2):
            self.assertEqual(await self.cancel(), {"resultType": "complete"})
        self.assertEqual(dict(self.receipt(self.key)), original)
        self.assertEqual(self.record().keys(), before.keys())
        self.assertTrue(self.record()["cancel_requested"])
        self.assertIn("not yet confirmed", (await self.tasks.get(self.handle))["statusMessage"])
        report = self.service.get(self.task_id, view="reconciliation")
        self.assertNotIn("cancel_attempt", json.dumps(report))
        plan = Retention(self.store, clock=lambda: time.time() + 86401).plan(1)
        self.assertEqual(plan["counts"]["operations"], 0)
        self.assertEqual(plan["counts"]["execution_metadata"], 0)
        await self.reopen()
        await self.cancel()
        self.assertEqual(self.interrupts, [self.target])

    async def test_legacy_admission_refusal_and_interrupted_reservation(self):
        # A pre-upgrade receipt written through the ordinary key and arguments.
        refusal = BridgeError("Admission unavailable", code="state_conflict")
        with patch.object(self.service, "_admit", side_effect=refusal), self.assertRaises(BridgeError):
            await dispatch(self.service, "codex_interrupt", {"task_id": self.task_id,
                "expected_turn_id": "turn", "operation_id": self.key})
        self.assertEqual(self.details()["operation_outcome"], {"acknowledgement": "rejected", "error_code": "state_conflict"})
        await self.reopen()
        async with self.service.admission_lock:
            caller = asyncio.create_task(self.cancel())
            await asyncio.sleep(0)
            self.assertEqual(self.details()["operation_outcome"]["cancel_attempt"], 1)
            caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
        self.assertEqual(self.interrupts, [])
        await self.reopen()
        await self.cancel()
        self.assertEqual(self.details()["operation_outcome"]["cancel_attempt"], 1)
        self.assertEqual(self.interrupts, [self.target])

    async def test_only_one_new_attempt_per_explicit_cancel_after_writer_timeouts(self):
        for attempt in range(2):
            backend = self.service.backend
            async with backend.write_lock:
                with rpc_clock() as advance:
                    caller = asyncio.create_task(self.cancel())
                    await asyncio.sleep(0)  # Admit the operation.
                    await asyncio.sleep(0)  # Queue its native call.
                    self.assertTrue(backend.pending)
                    advance(NATIVE_RPC_TIMEOUT + 1)
                    with self.assertRaises(BridgeError) as error:
                        await asyncio.wait_for(caller, 5)
            self.assertEqual((error.exception.code, error.exception.uncertain), ("native_timeout", False))
            self.assertEqual(self.details()["operation_outcome"].get("cancel_attempt", 0), attempt)
            self.assertEqual(self.interrupts, [])
            await self.reopen()
        await self.cancel()
        self.assertEqual(self.details()["operation_outcome"]["cancel_attempt"], 2)
        self.assertEqual(self.interrupts, [self.target])

    async def test_two_clients_share_retry_even_before_operation_admission(self):
        await self.refusal()
        await self.reopen()
        backend = self.service.backend
        backend.hold_ack = True
        async with self.service.admission_lock:
            first = asyncio.create_task(self.cancel())
            await asyncio.sleep(0)
            second = asyncio.create_task(self.cancel())
            await asyncio.sleep(0)
            self.assertEqual(self.interrupts, [])
        try:
            await asyncio.wait_for(backend.sent.wait(), 5)
            self.assertEqual(self.interrupts, [self.target])
            self.assertFalse(first.done() or second.done())
            self.assertEqual(len(self.service.operation_tasks), 1)
        finally:
            if backend.sent.is_set():
                backend.reply(backend.frame, result={})
            outcomes = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 5)
        self.assertEqual(outcomes, [{"resultType": "complete"}] * 2)
        self.assertEqual(self.interrupts, [self.target])

    async def test_lost_ack_and_retired_late_reply_never_replay(self):
        await self.refusal()
        await self.reopen()
        backend = self.service.backend
        backend.hold_ack = True
        with rpc_clock() as advance:
            caller = asyncio.create_task(self.cancel())
            await asyncio.wait_for(backend.sent.wait(), 5)
            advance(NATIVE_RPC_TIMEOUT + 1)
            with self.assertRaises(BridgeError) as error:
                await asyncio.wait_for(caller, 5)
        self.assertEqual((error.exception.code, error.exception.uncertain), ("native_timeout", True))
        key = error.exception.ids["operation_id"]
        self.assertNotEqual(key, self.key)
        self.assertNotIn(backend.frame["id"], backend.pending)
        backend.reply(backend.frame, result={})
        await backend.call("thread/read", {"threadId": "thread"})  # Reader passed the late ACK.
        for _ in range(2):
            self.assertEqual(self.receipt(key)["state"], "uncertain")
            with self.assertRaises(BridgeError) as repeated:
                await self.cancel()
            self.assertTrue(repeated.exception.uncertain)
            self.assertFalse(self.record()["cancel_requested"])
            await self.reopen()
        self.assertEqual(self.interrupts, [self.target])

    async def test_detached_waiter_late_ack_is_deduplicated_even_before_handle_update(self):
        backend = self.service.backend
        backend.hold_ack = True
        caller = asyncio.create_task(self.cancel())
        await asyncio.wait_for(backend.sent.wait(), 5)
        running = self.service.operation_tasks[self.key]
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        backend.reply(backend.frame, result={})
        await asyncio.wait_for(running, 5)
        self.assertEqual(self.receipt(self.key)["state"], "done")
        self.assertFalse(self.record()["cancel_requested"])
        await self.reopen()
        await self.cancel()
        self.assertTrue(self.record()["cancel_requested"])
        self.assertEqual(self.interrupts, [self.target])

    async def test_crash_during_native_call_reopens_running_as_uncertain(self):
        backend = self.service.backend
        backend.hold_ack = True
        caller = asyncio.create_task(self.cancel())
        await asyncio.wait_for(backend.sent.wait(), 5)
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        self.assertEqual(self.receipt(self.key)["state"], "running")
        with closing(sqlite3.connect(":memory:")) as snapshot:
            self.store.db.backup(snapshot)
            await self.reopen(snapshot)
        self.assertEqual(self.receipt(self.key)["state"], "uncertain")
        with self.assertRaises(BridgeError) as error:
            await self.cancel()
        self.assertTrue(error.exception.uncertain)
        self.assertEqual(self.interrupts, [self.target])

    async def test_native_rejection_is_not_a_pre_write_refusal(self):
        self.service.backend.reject = True
        errors = []
        for _ in range(2):
            with self.assertRaises(BridgeError) as error:
                await self.cancel()
            errors.append(error.exception.as_dict())
            self.assertEqual(error.exception.code, "native_rejected")
            self.assertFalse(error.exception.uncertain)
            receipt = self.receipt(self.key)
            self.assertEqual(receipt["state"], "done")
            result = json.loads(receipt["result"])
            self.assertIs(result["operation_refused"], True)
            self.assertNotIn("operation_rejected", result)
            self.assertNotIn("cancel_attempt", self.details()["operation_outcome"])
            await self.reopen()
        self.assertEqual(errors[0], errors[1])
        self.assertEqual(self.interrupts, [self.target])

    async def test_state_conflict_after_the_write_never_advances(self):
        failure = BridgeError("Failed while recording the ACK", code="state_conflict")
        with patch.object(self.service, "observe_interrupt_ack", side_effect=failure), self.assertRaises(BridgeError):
            await self.cancel()
        self.assertEqual(self.receipt(self.key)["state"], "uncertain")
        await self.reopen()
        with self.assertRaises(BridgeError) as error:
            await self.cancel()
        self.assertEqual(error.exception.code, "state_conflict")
        self.assertEqual(self.interrupts, [self.target])

    async def test_account_change_after_interrupt_write_stays_uncertain_after_recovery(self):
        backend = self.service.backend
        backend.hold_ack = True
        caller = asyncio.create_task(self.cancel())
        await asyncio.wait_for(backend.sent.wait(), 5)
        await self.service.on_message({"method": "account/updated", "params": {}})
        backend.reply(backend.frame, result={})
        with self.assertRaises(BridgeError) as changed:
            await caller
        self.assertTrue(changed.exception.uncertain)
        self.assertEqual(self.receipt(self.key)["state"], "uncertain")
        await self.reopen()
        with self.assertRaises(BridgeError) as replay:
            await self.cancel()
        self.assertTrue(replay.exception.uncertain)
        self.assertEqual(self.interrupts, [self.target])
        self.assertIsNone(self.receipt(self.key + "-1"))

    async def test_disconnected_turn_is_retryable_only_after_same_turn_recovery(self):
        self.service.backend.process.terminate()
        await asyncio.wait_for(self.service.backend.reader_task, 5)
        self.assertEqual(self.service.get(self.task_id)["status"], "needs_resume")
        self.assertTrue(self.store.task_head(self.task_id)["process_state"]["previous_backend_unverified"])
        for _ in range(2):
            with self.assertRaises(BridgeError) as error:
                await self.cancel()
            self.assertEqual(error.exception.code, "state_conflict")
            self.assertEqual(error.exception.ids["thread_id"], self.target["threadId"])
            self.assertEqual(error.exception.ids["operation_id"], self.key)
        self.assertNotIn("cancel_attempt", self.details()["operation_outcome"])
        await self.reopen()
        await self.cancel()
        self.assertEqual(self.interrupts, [self.target])

    async def quarantine_then_reopen(self):
        await self.service.on_message({"method": "item/agentMessage/delta", "params": {**self.target, "delta": 7}})
        self.assertIn(self.task_id, self.service.protocol_quarantine)
        self.assertEqual(self.service.get(self.task_id)["status"], "needs_resume")
        for _ in range(2):
            with self.assertRaises(BridgeError) as error:
                await self.cancel()
            self.assertEqual(error.exception.code, "stale_turn")
            self.assertFalse(error.exception.uncertain)
            self.assertEqual(error.exception.ids["operation_id"], self.key)
        row = self.receipt(self.key)
        self.assertEqual(row["state"], "done")
        self.assertIs(json.loads(row["result"])["operation_rejected"], True)
        self.assertNotIn("cancel_attempt", self.details()["operation_outcome"])
        self.assertEqual(self.interrupts, [])
        await self.reopen()
        return dict(row)

    async def test_quarantine_refusal_is_transient_on_the_same_recovered_turn(self):
        original = await self.quarantine_then_reopen()
        await self.cancel()
        await self.cancel()
        self.assertEqual(dict(self.receipt(self.key)), original)
        self.assertEqual(self.details()["operation_outcome"]["cancel_attempt"], 1)
        self.assertTrue(self.record()["cancel_requested"])
        self.assertEqual(self.interrupts, [self.target])

    async def test_quarantine_refusal_cannot_advance_on_a_replacement_turn(self):
        await self.quarantine_then_reopen()
        await self.service.on_message({"method": "turn/started", "params": {"threadId": "thread",
            "turn": {"id": "replacement", "status": "inProgress", "items": []}}})
        self.assertEqual(self.service.get(self.task_id)["turn_id"], "replacement")
        with self.assertRaises(BridgeError) as error:
            await self.cancel()
        self.assertEqual(error.exception.code, "stale_turn")
        self.assertEqual(error.exception.ids["operation_id"], self.key)
        self.assertNotIn("cancel_attempt", self.details()["operation_outcome"])
        self.assertEqual(self.interrupts, [])

    async def test_expired_key_is_never_replaced(self):
        await self.refusal()
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operation_tombstones SELECT id,fingerprint,task_id,0 FROM operations WHERE id=?", (self.key,))
            self.store.db.execute("DELETE FROM operations WHERE id=?", (self.key,))
        await self.reopen()
        with self.assertRaises(BridgeError) as error:
            await self.cancel()
        self.assertEqual(error.exception.code, "operation_expired")
        self.assertEqual(self.interrupts, [])

    async def test_foreign_refusal_cannot_authorize_a_fresh_key(self):
        with self.assertRaises(BridgeError) as stale:
            await dispatch(self.service, "codex_interrupt", {"task_id": self.task_id,
                "expected_turn_id": "other", "operation_id": self.key})
        self.assertEqual(stale.exception.code, "stale_turn")
        await self.reopen()
        with self.assertRaises(BridgeError) as error:
            await self.cancel()
        self.assertEqual(error.exception.code, "operation_conflict")
        self.assertEqual(self.interrupts, [])

    async def test_corrupt_attempt_cannot_skip_a_receipt(self):
        await self.refusal()
        await self.reopen()
        details = self.details()
        for value in (True, -1, 1.5, "1", 2**53, 3):
            with self.subTest(attempt=value):
                details["operation_outcome"]["cancel_attempt"] = value
                self.store.db.execute("UPDATE operation_details SET data=? WHERE id=?", (json.dumps(details), self.key))
                with self.assertRaises(BridgeError) as error:
                    await self.cancel()
                self.assertEqual(error.exception.code, "state_invalid")
        self.assertEqual(self.interrupts, [])

    async def test_missing_or_damaged_receipt_never_admits_a_new_interrupt(self):
        await self.refusal()
        await self.reopen()
        for damaged in (None, "{}", '{"operation_rejected":true}', "malformed"):
            with self.subTest(receipt=damaged):
                self.store.db.execute("UPDATE operations SET result=? WHERE id=?", (damaged, self.key))
                with self.assertRaises(BridgeError) as error:
                    await self.cancel()
                self.assertEqual(error.exception.code, "state_invalid")
        self.store.db.execute("DELETE FROM operations WHERE id=?", (self.key,))
        with self.assertRaises(BridgeError) as error:
            await self.cancel()
        self.assertEqual(error.exception.code, "state_invalid")
        self.assertEqual(self.interrupts, [])
        self.assertFalse(self.record()["cancel_requested"])

    async def test_corrupt_execution_cannot_retarget_a_later_turn(self):
        record = self.record()
        await self.service.on_message({"method": "turn/started", "params": {"threadId": "thread",
            "turn": {"id": "new", "status": "inProgress", "items": []}}})
        self.assertEqual(self.service.get(self.task_id)["turn_id"], "new")
        for change in ({"turn_id": "new"}, {"turn_id": None}, {"cancel_requested": "false"}):
            with self.subTest(change=change):
                self.store.db.execute("UPDATE metadata SET value=? WHERE key=?",
                    (json.dumps({**record, **change}), PREFIX + self.handle))
                with self.assertRaises(BridgeError) as error:
                    await self.cancel()
                self.assertEqual(error.exception.code, "state_invalid")
        self.assertEqual(self.interrupts, [])

    async def test_turn_changes_while_waiting_for_the_write_lock(self):
        await self.refusal()
        await self.reopen()
        backend = self.service.backend
        entered = asyncio.Event()
        original = backend.send

        async def send(*args, **kwargs):
            entered.set()
            return await original(*args, **kwargs)

        with patch.object(backend, "send", send):
            async with backend.write_lock:
                caller = asyncio.create_task(self.cancel())
                await asyncio.wait_for(entered.wait(), 5)
                for method, turn_id, status in (("turn/completed", "turn", "completed"), ("turn/started", "new", "inProgress")):
                    await self.service.on_message({"method": method, "params": {"threadId": "thread",
                        "turn": {"id": turn_id, "status": status, "items": []}}})
                final = await self.tasks.get(self.handle)
                self.assertEqual(final["status"], "completed")
            with self.assertRaises(BridgeError) as error:
                await asyncio.wait_for(caller, 5)
        self.assertEqual(error.exception.code, "stale_turn")
        await self.cancel()
        self.assertEqual(await self.tasks.get(self.handle), final)
        self.assertEqual(self.service.get(self.task_id)["turn_id"], "new")
        self.assertEqual(self.interrupts, [])


class AccountCancelRetryTest(InputHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service.backend.reported_version = "codex-cli 0.180.0"
        record = await self.start()
        self.handle, self.task_id = record["id"], record["bridge_task_id"]
        self.key = "mcp-cancel-" + self.handle
        self.target = {"threadId": record["thread_id"], "turnId": record["turn_id"]}
        gate = self.gate_call("pre-write", "turn/interrupt", before=True)
        pending = asyncio.create_task(self.tasks.cancel(self.handle))
        await gate.wait()
        await self.service.on_message({"method": "account/updated", "params": {}})
        gate.release.set()
        with self.assertRaises(BridgeError) as denied:
            await pending
        self.assertEqual((denied.exception.code, denied.exception.uncertain), ("scope_unverified", False))
        self.assertTrue(json.loads(self.original())["operation_rejected"])
        self.assertEqual(self.frames("turn/interrupt"), [])

    def original(self):
        return self.store.db.execute("SELECT result FROM operations WHERE id=?", (self.key,)).fetchone()[0]

    def attempts(self):
        return self.store.db.execute("""SELECT json_extract(data,'$.operation_outcome.cancel_attempt')
            FROM operation_details WHERE id=?""", (self.key,)).fetchone()[0]

    async def recover(self):
        task = await self.service.resume(self.task_id)
        self.assertEqual((task["thread_id"], task["turn_id"]), tuple(self.target.values()))
        self.assertTrue(self.service.trust.verified(self.service.task(self.task_id)))
        self.assertEqual((await self.tasks.get(self.handle))["status"], "working")
        self.assertEqual(self.frames("turn/interrupt"), [])

    async def test_only_explicit_same_turn_cancels_after_verified_resume_share_one_write(self):
        original = self.original()
        with self.assertRaises(BridgeError) as stale:
            await self.tasks.cancel(self.handle)
        self.assertEqual(stale.exception.ids["operation_id"], self.key)
        self.assertIsNone(self.attempts())
        await self.recover()
        replies = await asyncio.gather(self.tasks.cancel(self.handle), self.tasks.cancel(self.handle))
        self.assertEqual(replies, [{"resultType": "complete"}] * 2)
        await self.tasks.cancel(self.handle)
        self.assertEqual(self.attempts(), 1)
        self.assertEqual(self.original(), original)
        self.assertEqual([f["params"] for f in self.frames("turn/interrupt")], [self.target])

    async def test_same_thread_and_turn_without_live_grant_cannot_retry_even_at_writer(self):
        await self.recover()
        self.service.loaded.discard(self.task_id)
        with self.assertRaises(BridgeError):
            await self.tasks.cancel(self.handle)
        self.assertIsNone(self.attempts())
        await self.recover()
        gate = self.gate_call("retry", "turn/interrupt", before=True)
        pending = asyncio.create_task(self.tasks.cancel(self.handle))
        await gate.wait()
        self.service.loaded.discard(self.task_id)
        gate.release.set()
        with self.assertRaises(BridgeError) as stale:
            await pending
        self.assertEqual((stale.exception.code, stale.exception.uncertain), ("scope_unverified", False))
        await self.recover()
        await self.tasks.cancel(self.handle)
        self.assertEqual(self.attempts(), 2)
        self.assertEqual([f["params"] for f in self.frames("turn/interrupt")], [self.target])

    async def test_changed_pre_write_receipt_cannot_authorize_an_already_queued_retry(self):
        await self.recover()
        gate = self.gate_call("proof", "turn/interrupt", before=True)
        pending = asyncio.create_task(self.tasks.cancel(self.handle))
        await gate.wait()
        self.store.db.execute("UPDATE operations SET state='uncertain' WHERE id=?", (self.key,))
        gate.release.set()
        with self.assertRaises(BridgeError) as changed:
            await pending
        self.assertEqual(changed.exception.code, "state_invalid")
        self.assertEqual(self.frames("turn/interrupt"), [])

    async def test_account_rejection_cannot_cancel_a_replacement_turn(self):
        await self.recover()
        await self.service.on_message({"method": "turn/started", "params": {"threadId": self.target["threadId"],
            "turn": {"id": "later", "status": "inProgress", "items": []}}})
        with self.assertRaises(BridgeError) as stale:
            await self.tasks.cancel(self.handle)
        self.assertEqual(stale.exception.ids["operation_id"], self.key)
        self.assertIsNone(self.attempts())
        self.assertEqual(self.frames("turn/interrupt"), [])


class ProtocolCancelToolsTest(ServiceHarness):
    async def test_all_eligible_followups_bind_their_own_turn(self):
        tasks = ProtocolTasks(self.service)
        for name, args in (("codex_send", {"prompt": "hold"}), ("codex_delegate", {"prompt": "hold"}),
                ("codex_review", {"target": "custom", "instructions": "hold"}), ("codex_compact", {})):
            with self.subTest(name=name):
                task = await self.start_task(path=name, key="start-" + name)
                await self.until(task["id"], ("completed",))
                backend = self.service.backend
                original, notify = backend.call, backend.on_message
                started, release, interrupts = asyncio.Event(), asyncio.Event(), []

                async def on_message(message):
                    if message["method"] == "turn/completed":
                        await release.wait()
                    await notify(message)
                    if message["method"] == "turn/started":
                        started.set()

                async def call(method, params, **kwargs):
                    if method == "turn/interrupt":
                        interrupts.append(params)
                    result = await original(method, params, **kwargs)
                    if method == "thread/compact/start":
                        # Empty ACK. Only a start notification can issue a handle.
                        await asyncio.wait_for(started.wait(), 5)
                    return result

                with patch.object(backend, "call", call), patch.object(backend, "on_message", on_message):
                    try:
                        created = await tasks.create(name, {"task_id": task["id"], "operation_id": name, **args})
                        handle = created["taskId"]
                        record = read_execution(self.store, handle)
                        self.assertNotEqual(task["turn_id"], record["turn_id"])
                        await tasks.cancel(handle)
                        await tasks.cancel(handle)
                        self.assertEqual(interrupts, [{"threadId": task["thread_id"], "turnId": record["turn_id"]}])
                    finally:
                        release.set()
                    await self.until(task["id"], ("completed", "interrupted"))
