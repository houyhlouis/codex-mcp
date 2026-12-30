"""One delivery decision for direct, broker, CLI and both MCP call paths."""

import asyncio
import json
import os
import signal
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import broker, cli
from codex_local_mcp.backend import OptionalCapabilityUnavailable, RpcError
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.operation_context import Delivery
from codex_local_mcp.platforms import IS_WINDOWS
from codex_local_mcp.security import BridgeError
from codex_local_mcp.service import WorkspaceBusy
from codex_local_mcp.tools import dispatch
from tests.history.transport import execute
from tests.helpers import ControlledService, FaultGate, install_fake_codex, temp_root, write_config
from tests.test_backend_backpressure import MemoryProcess, encoded
from tests.test_mcp_errors import call
from tests.test_service import ServiceHarness


def receipt(store, key):
    row = store.db.execute("""SELECT o.state,o.result,d.data FROM operations o
        JOIN operation_details d ON o.id=d.id WHERE o.id=?""", (key,)).fetchone()
    return row["state"], json.loads(row["result"]), json.loads(row["data"]).get("operation_outcome")


class OperationDeliveryTest(ServiceHarness):
    async def test_unavailable_settings_target_is_a_final_refusal(self):
        task = await self.start_task("hold")
        process = self.service.backend.process
        write, sent, errors = process.stdin.write, [], []
        def unavailable(data):
            request = json.loads(data)
            if request.get("method") != "turn/settings/update":
                return write(data)
            sent.append(request)
            process.stdout.feed_data(encoded({"id": request["id"], "result": {"status": "targetUnavailable"}}))
        args = {"task_id": task["id"], "scope": "current", "expected_turn_id": task["turn_id"],
                "effort": "high", "operation_id": "settings"}
        with patch.object(process.stdin, "write", unavailable):
            for _ in range(2):
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, "codex_settings", args)
                errors.append(caught.exception.as_dict())
        self.assertEqual(len(sent), 1)
        self.assertEqual(errors[0], errors[1])
        self.assertFalse(errors[0]["uncertain"])
        self.assertEqual(self.service.task(task["id"])["effort"], task["effort"])
        self.assertTrue(receipt(self.store, "settings")[1]["operation_refused"])

    async def test_real_execution_refusals_are_final_without_an_uncertain_budget_slot(self):
        cases = (
            ("codex_send", "turn/start", {"prompt": "hold"}),
            ("codex_review", "review/start", {}),
            ("codex_queue", "thread/queue/add", {"action": "add", "prompt": "hold"}),
            ("codex_goal", "thread/goal/set", {"action": "set", "objective": "testing", "user_requested": True}),
        )
        for index, (name, method, args) in enumerate(cases):
            with self.subTest(method=method):
                task = await self.start_task(path=f"project-{index}", key=f"start-{index}")
                await self.until(task["id"], ("completed",))
                key = f"refused-{index}"
                process = self.service.backend.process
                write, sent, errors = process.stdin.write, [], []
                def refuse(frame):
                    request = json.loads(frame)
                    if request.get("method") != method:
                        return write(frame)
                    sent.append(request)
                    process.stdout.feed_data(encoded({"id": request["id"],
                        "error": {"code": -32000, "message": "Refused"}}))
                with patch.object(process.stdin, "write", refuse):
                    for alias in ("request_id", "operation_id"):
                        with self.assertRaises(BridgeError) as caught:
                            await dispatch(self.service, name, {**args, "task_id": task["id"], alias: key})
                        errors.append(caught.exception.as_dict())
                self.assertEqual(len(sent), 1)
                self.assertEqual(errors[0], errors[1])
                self.assertEqual((errors[0]["code"], errors[0]["uncertain"], errors[0]["retryable"]),
                                 ("native_rejected", False, False))
                self.assertEqual(errors[0]["ids"], {"task_id": task["id"], "operation_id": key})
                state, saved, outcome = receipt(self.store, key)
                self.assertEqual(state, "done")
                self.assertIs(saved["operation_refused"], True)
                self.assertNotIn("operation_rejected", saved)
                self.assertEqual(saved["error_data"], {**errors[0], "ids": {}})
                self.assertEqual(outcome, {"acknowledgement": "rejected", "error_code": "native_rejected"})
                self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE id=?", (key,)).fetchone())
                current = self.service.get(task["id"])
                self.assertEqual(current["turn_id"], task["turn_id"])
                self.assertEqual(current["family_usage"]["turns"], 1)

    async def test_conflicting_execution_observation_keeps_the_refusal_uncertain(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        gate = self.gate_call("after-ack", "thread/queue/add", error=RpcError({"code": -32000, "message": "Late error"}))
        args = {"task_id": task["id"], "action": "add", "prompt": "hold", "operation_id": "accepted"}
        job = asyncio.create_task(dispatch(self.service, "codex_queue", args))
        await gate.wait()
        gate.release.set()
        with self.assertRaises(BridgeError) as first:
            await job
        self.assertTrue(first.exception.uncertain)
        with patch.object(self.service.backend, "call") as native, self.assertRaises(BridgeError) as replay:
            await dispatch(self.service, "codex_queue", args)
        native.assert_not_called()
        self.assertTrue(replay.exception.uncertain)
        state, saved, outcome = receipt(self.store, "accepted")
        self.assertEqual(state, "uncertain")
        self.assertIsNone(outcome)
        self.assertNotIn("operation_refused", saved)
        self.assertEqual(self.service.task(task["id"])["queue_reservation"]["outcome"], "accepted")
        self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_nested_rollbacks_never_count_as_committed_effects(self):
        for outer, prior in ((True, False), (False, False), (True, True)):
            with self.subTest(outer=outer, prior=prior):
                key = f"rollback-{outer}-{prior}"
                async def fail():
                    if prior:
                        self.store.event(None, "bridge/retained", {"key": key})
                    with self.store.transaction():
                        try:
                            with self.store.transaction():
                                self.store.event(None, "bridge/rolled_back", {})
                                raise OSError("rollback")
                        except OSError:
                            if outer:
                                raise
                    raise OSError("rollback")
                with self.assertRaises(BridgeError) as first:
                    await self.service.operation(key, "codex_rename", {}, fail)
                self.assertIsInstance(first.exception.__cause__, OSError)
                self.assertEqual((first.exception.code, first.exception.uncertain), ("transport_unavailable", prior))
                with self.assertRaises(BridgeError) as replay:
                    await self.service.operation(key, "codex_rename", {}, fail)
                self.assertEqual(replay.exception.uncertain, prior)
                state, saved, _ = receipt(self.store, key)
                self.assertEqual(state, "uncertain" if prior else "done")
                self.assertEqual(saved["error_data"]["uncertain"], prior)
                self.assertEqual("operation_rejected" in saved, not prior)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM events WHERE kind='bridge/rolled_back'").fetchone())
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM events WHERE kind='bridge/retained'").fetchone()[0], 1)

    async def test_waiters_join_one_deferred_rejection_and_reopen_the_same_receipt(self):
        gate = self.gates["admission"] = FaultGate("admission", OSError("offline password=fixture"))
        async def wait(ids):
            self.assertEqual(ids, ("owner",))
            await gate.hit()

        args = {"prompt": "never sent", "workdir": str(self.root)}
        async def attempt(alias):
            with self.assertRaises(BridgeError) as failure:
                await dispatch(self.service, "codex_start", {**args, alias: "deferred"})
            return failure.exception.as_dict()

        with (patch.object(self.service, "_admit", side_effect=WorkspaceBusy("busy", reconcile_ids=("owner",))) as admit,
              patch.object(self.service, "wait_for_reconciliation", wait),
              patch.object(self.service.backend, "call") as native):
            first = asyncio.create_task(attempt("request_id"))
            await gate.wait()
            second = asyncio.create_task(attempt("operation_id"))
            await asyncio.sleep(0)
            self.assertFalse(second.done())
            self.assertEqual(list(self.service.operation_tasks), ["deferred"])
            gate.release.set()
            errors = await asyncio.gather(first, second)
            admit.assert_called_once()
            native.assert_not_called()
        await self.service.close()
        self.service = self.new_service()
        with patch.object(self.service, "_admit") as replay, patch.object(self.service.backend, "call") as native:
            errors.append(await attempt("request_id"))
            replay.assert_not_called()
            native.assert_not_called()
        self.assertEqual(errors, [errors[0]] * 3)
        error = errors[0]
        self.assertEqual(error["message"], "offline [REDACTED]")
        self.assertEqual((error["code"], error["uncertain"], error["retryable"]),
                         ("transport_unavailable", False, False))
        self.assertEqual(error["ids"], {"operation_id": "deferred"})
        state, saved, outcome = receipt(self.store, "deferred")
        self.assertEqual(state, "done")
        self.assertEqual(saved["error_data"], {**error, "ids": {}})
        self.assertIs(saved["operation_rejected"], True)
        self.assertEqual(outcome, {"acknowledgement": "rejected", "error_code": "transport_unavailable"})

    async def test_prior_local_and_native_changes_override_a_later_certain_error(self):
        task = await self.start_task("hold")
        for kind in ("local", "local-optional", "local-budget", "native", "child", "optional", "partial-refusal"):
            with self.subTest(effect=kind):
                contexts = []
                async def effect():
                    contexts.append(self.service.operation_context.get())
                    if kind.startswith("local"):
                        self.service.lifecycle.metadata(task["id"], {"name": "Committed"})
                    else:
                        change = self.service.backend.call("thread/name/set", {"threadId": task["thread_id"], "name": kind})
                        await (asyncio.create_task(change) if kind == "child" else change)
                    if kind in ("optional", "local-optional"):
                        raise OptionalCapabilityUnavailable("thread/archive", self.service.backend.version, {})
                    if kind == "local-budget":
                        raise BridgeError("Later budget check failed", code="budget_exceeded")
                    if kind == "partial-refusal":
                        raise RpcError({"code": -32000, "message": "Later call refused"})
                    raise BridgeError("Failure after effect", code="state_conflict", uncertain=False)

                errors = []
                for _ in range(2):
                    with self.assertRaises(BridgeError) as caught:
                        await self.service.operation(kind, "codex_rename", {"task_id": task["id"]}, effect)
                    errors.append(caught.exception.as_dict())
                self.assertEqual(len(contexts), 1)
                self.assertIs(contexts[0].delivery, Delivery.PARTIAL)
                state, saved, outcome = receipt(self.store, kind)
                self.assertEqual(state, "uncertain")
                self.assertIsNone(outcome)
                self.assertNotIn("operation_rejected", saved)
                self.assertNotIn("operation_refused", saved)
                for error in [*errors, saved["error_data"]]:
                    self.assertEqual((error["code"], error["uncertain"], error["retryable"]),
                                     (errors[0]["code"], True, False))

    async def test_later_refusal_cannot_prove_an_earlier_write_failed(self):
        task = await self.start_task("hold")
        for method in ("thread/read", "thread/name/set"):
            with self.subTest(method=method):
                async def unknown_then_refused():
                    self.service.native_write("turn/interrupt")
                    self.service.native_write(method)
                    error = RpcError({"code": -32000, "message": "Later refusal"})
                    error.method = method
                    raise error
                with self.assertRaises(BridgeError) as caught:
                    await self.service.operation(method, "codex_rename", {"task_id": task["id"]}, unknown_then_refused)
                self.assertTrue(caught.exception.uncertain)
                self.assertEqual(receipt(self.store, method)[0], "uncertain")

    async def test_receipt_write_failure_after_native_ack_never_records_success(self):
        task = await self.start_task("hold")
        args = {"task_id": task["id"], "name": "applied", "operation_id": "receipt-failure"}
        backend = self.service.backend
        original = self.service.resources.finish
        def fail_once(key, **flags):
            if key == args["operation_id"] and "queued" in flags:
                raise BridgeError("Fault saving acknowledgement", code="state_conflict")
            return original(key, **flags)
        with (patch.object(self.service.resources, "finish", fail_once),
              patch.object(backend, "call", wraps=backend.call) as native):
            for _ in range(2):
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, "codex_rename", args)
                self.assertTrue(caught.exception.uncertain)
        self.assertEqual(sum(c.args[0] == "thread/name/set" for c in native.await_args_list), 1)
        self.assertEqual(self.service.task(task["id"])["name"], "applied")
        state, saved, outcome = receipt(self.store, "receipt-failure")
        self.assertEqual(state, "uncertain")
        self.assertIsNone(outcome)
        self.assertTrue(saved["error_data"]["uncertain"])


@unittest.skipIf(IS_WINDOWS, "Requires Unix-domain sockets")
class BrokerDeliveryTest(unittest.IsolatedAsyncioTestCase):
    """Exercise the real broker codec with a controlled native pipe and temporary state."""

    async def asyncSetUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="delivery-", dir=temp_root()))).resolve()
        self.config_path, self.project = base / "config.toml", base / "project"
        self.project.mkdir()
        write_config(self.config_path, base / "state", install_fake_codex(base))
        self.config = replace(load_config(str(self.config_path)), codex_home=str(base / "home"))
        self.config.state_dir.mkdir(mode=0o700)
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        def capture(sig, callback):
            if sig == signal.SIGTERM:
                ready.set_result(callback)

        def create(config, store):
            self.service = ControlledService(config, store)
            return self.service

        self.enterContext(patch.object(loop, "add_signal_handler", capture))
        self.enterContext(patch.object(broker, "Service", create))
        job = asyncio.create_task(broker.run_broker(self.config))
        async def stop():
            if ready.done():
                ready.result()()
            else:
                job.cancel()
            await asyncio.wait_for(asyncio.gather(job, return_exceptions=True), 10)
        self.addAsyncCleanup(stop)
        done, _ = await asyncio.wait([ready, job], timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if job in done:
            await job
        self.assertIn(ready, done)
        backend = self.service.backend
        backend.process = MemoryProcess()
        backend.generation = 1
        backend.reader_task = asyncio.create_task(backend._read())

    async def invoke(self, route, args):
        name = "codex_start"
        profile = "v0.4-full" if "request_id" in args else "full"
        if route in ("direct", "broker", "cli"):
            with self.assertRaises(BridgeError) as caught:
                if route == "direct":
                    await dispatch(self.service, name, args)
                elif route == "broker":
                    await broker.rpc(self.config, "tool", name=name, args=args)
                else:
                    command = SimpleNamespace(command="call", tool=name, tool_profile=profile, config=str(self.config_path),
                                              args=json.dumps(args))
                    with patch.object(cli, "ensure_broker"), patch.object(cli, "load_config", return_value=self.config):
                        await execute(command)
            return caught.exception.as_dict()

        async def exchange(config, method, **kwargs):
            self.assertEqual(method, "mcp_tasks" if route == "tasks" else "tool")
            return await broker.rpc(self.config, method, **kwargs)

        version = MCP_MODERN_VERSION if route == "tasks" else route
        caps = {"extensions": {MCP_TASKS_EXTENSION: {}}} if route == "tasks" else {}
        frame, _, calls = await call(version, {"name": name, "arguments": args}, profile=profile, exchange=exchange, caps=caps)
        self.assertEqual(calls, 1)
        result = frame["result"]
        self.assertTrue(result["isError"])
        if version == MCP_MODERN_VERSION:
            self.assertEqual(result["resultType"], "complete")
            self.assertNotIn("taskId", result)
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(body, result["structuredContent"])
        return body["error"]

    async def test_public_routes_and_receipts_agree_at_each_failure_boundary(self):
        # kind, public code, uncertain, retryable, sent native frames
        cases = (
            ("sync", "internal_error", False, False, 0),
            ("deferred", "transport_unavailable", False, False, 0),
            ("recheck", "native_timeout", False, False, 0),
            ("prewrite", "native_timeout", False, True, 0),
            ("unexpected", "internal_error", False, False, 0),
            ("refused", "native_rejected", False, False, 1),
            ("lost", "native_timeout", True, False, 1),
            ("malformed", "native_protocol_incompatible", True, False, 1),
            ("local", "state_conflict", True, False, 0),
            ("after-ack", "state_conflict", True, False, 1),
            ("local-oserror", "transport_unavailable", True, False, 0),
            ("after-ack-timeout", "native_timeout", True, False, 1),
            ("after-ack-transient", "transport_unavailable", True, False, 1),
        )
        for route in ("direct", "broker", "cli", *MCP_VERSIONS, "tasks"):
            for kind, code, uncertain, retryable, count in cases:
                with self.subTest(route=route, kind=kind):
                    key = f"{route}-{kind}"
                    args = {"workdir": str(self.project), "prompt": "never execute"}
                    calls, sent = await self.inject(route, kind, key, args)
                    self.assertEqual(len(sent), count)
                    state, saved, outcome = receipt(self.service.store, key)
                    self.assertEqual(state, "uncertain" if uncertain else "done")
                    if uncertain:
                        self.assertIsNone(outcome)
                        self.assertNotIn("operation_rejected", saved)
                        self.assertNotIn("operation_refused", saved)
                    else:
                        marker = "operation_refused" if kind == "refused" else "operation_rejected"
                        self.assertIs(saved[marker], True)
                        self.assertEqual(outcome, {"acknowledgement": "rejected", "error_code": code})
                        self.assertEqual(calls[0], calls[1])
                    for error in [*calls, saved["error_data"]]:
                        self.assertEqual((error["code"], error["uncertain"], error["retryable"]),
                                         (code, uncertain, retryable))
                    for error in calls:
                        self.assertEqual(error["ids"], {"operation_id": key})
                    self.assertFalse(self.service.store.db.execute("SELECT 1 FROM admissions").fetchone())

    async def inject(self, route, kind, key, args):
        backend, sent = self.service.backend, []
        def write(data):
            request = json.loads(data)
            sent.append(request)
            if kind == "lost":
                backend.pending[request["id"]].set_exception(TimeoutError())
                return
            payload = {"error": {"code": -32000, "message": "Refused"}} if kind == "refused" else (
                {} if kind == "malformed" else {"result": {}})
            backend.process.stdout.feed_data(encoded({"id": request["id"], **payload}))

        async def control(**unused):
            if kind == "unexpected":
                raise RuntimeError("Failure before control")
            if kind == "prewrite":
                raise BridgeError("Writer unavailable", code="native_timeout", uncertain=True, retryable=True)
            if kind in ("local", "local-oserror"):
                self.service.store.event(None, "bridge/local_effect", {"key": key})
                if kind == "local-oserror":
                    raise OSError("Failure after local commit")
            else:
                await backend.call("turn/interrupt", {"threadId": "fixture", "turnId": "turn"})
                if kind == "after-ack-timeout":
                    raise TimeoutError("Failure after native acknowledgement")
                if kind == "after-ack-transient":
                    raise BridgeError("Later transport step", code="transport_unavailable", retryable=True, uncertain=False)
            raise BridgeError("Failure after effect", code="state_conflict", uncertain=False)

        admit = self.service._admit
        def admission(*values):
            if kind == "sync":
                raise OSError("Failure during admission")
            if kind in ("deferred", "recheck"):
                if reserve.call_count == 1:
                    raise WorkspaceBusy("Waiting", reconcile_ids=("owner",))
                raise TimeoutError("Failure rechecking admission")
            return admit(*values)

        wait_error = OSError("Failure waiting for admission") if kind == "deferred" else None
        with (patch.object(self.service, "_admit", side_effect=admission) as reserve,
              patch.object(self.service, "wait_for_reconciliation", side_effect=wait_error) as wait,
              patch.object(self.service, "start", side_effect=control) as start,
              patch.object(backend.process.stdin, "write", write)):
            calls = [await self.invoke(route, {**args, alias: key}) for alias in ("operation_id", "request_id")]
        self.assertEqual(reserve.call_count, 2 if kind == "recheck" else 1)
        self.assertEqual(wait.await_count, int(kind in ("deferred", "recheck")))
        self.assertEqual(start.await_count, int(kind not in ("sync", "deferred", "recheck")))
        return calls, sent
