"""A rejected native observation is insufficient evidence of a missing conversation."""

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable, RpcError
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness


class ConversationRecoveryTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def completed(self, *, restart=False):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.reconcile_claims(task["id"], explicit=True)
        self.assertFalse(self.service.get(task["id"])["workspace_reserved"])
        if restart:
            await self.service.backend.close()
            await self.service.on_exit("fixture restart")
        return task

    @contextmanager
    def fail_once(self, method, *, ordinal=1, error=None):
        original, calls = self.service.backend.call, []

        async def failing(name, params, **kwargs):
            calls.append(name)
            if name == method and calls.count(name) == ordinal:
                raise error or RpcError({"code": -32603, "message": "Temporary failure", "data": {"password": "PRIVATE_NATIVE"}})
            return await original(name, params, **kwargs)

        with patch.object(self.service.backend, "call", failing):
            yield calls
        self.assertNotIn("thread/delete", calls)

    def assert_recovery(self, error, task):
        self.assertEqual((error["code"], error["native_code"]), ("native_rejected", -32603))
        self.assertEqual((error["ids"]["task_id"], error["ids"]["thread_id"]), (task["id"], task["thread_id"]))
        self.assertNotIn("PRIVATE_NATIVE", json.dumps(error))
        self.assertNotIn("codex_delete", json.dumps(error))
        self.assertFalse(error["retryable"])
        steps = " ".join(error["next_steps"])
        for expected in ("codex_get", "codex_history", "codex_resume", "new operation_id"):
            self.assertIn(expected, steps)

    def assert_safe_report(self, task):
        report = self.service.get(task["id"], view="reconciliation")["reconciliation"]
        self.assertFalse(report["automatic_retry"])
        self.assertFalse(report["replay_permitted"])
        self.assertNotIn("codex_delete", json.dumps(report["next_steps"]))
        self.assertNotIn("PRIVATE_NATIVE", json.dumps(report))
        steps = {s.get("tool"): s for s in report["next_steps"] if s.get("arguments", {}).get("task_id") == task["id"]}
        self.assertIn("codex_history", steps)
        self.assertTrue(steps["codex_resume"]["requires_new_operation_id"])
        return report

    async def test_transient_resume_keeps_native_classification_claim_and_receipt_until_explicit_retry(self):
        task = await self.completed(restart=True)
        args = {"task_id": task["id"], "operation_id": "resume-once"}
        with self.fail_once("thread/resume") as calls:
            for _ in range(2):
                with self.assertRaises(BridgeError) as failed:
                    await dispatch(self.service, "codex_resume", args)
                self.assert_recovery(failed.exception.as_dict(), task)
                self.assertEqual(failed.exception.ids["operation_id"], "resume-once")
                self.assertEqual(calls.count("thread/resume"), 1)
                self.assertTrue(self.service.get(task["id"])["workspace_reserved"])
                self.assert_safe_report(task)
            result = await dispatch(self.service, "codex_resume", {**args, "operation_id": "resume-again"})
            self.assertEqual(calls.count("thread/resume"), 2)
            self.assertNotIn("turn/start", calls)
        self.assertEqual((result["thread_id"], result["turn_id"], result["turn_status"]),
                         (task["thread_id"], task["turn_id"], "completed"))
        self.assertFalse(result["workspace_reserved"])
        self.assertFalse(result.get("deleted"))
        self.assertNotIn("PRIVATE_NATIVE", self.store.db.execute("SELECT result FROM operations WHERE id='resume-once'").fetchone()[0])

    async def test_failed_initial_and_final_claim_reads_preserve_ownership_and_safe_steps(self):
        task = await self.start_task("hold")
        for ordinal in (1, 2):
            with self.subTest(ordinal=ordinal), self.fail_once("thread/read", ordinal=ordinal) as calls:
                self.assertIsNone(await self.service.reconcile_claims(task["id"], explicit=True))
                self.assertEqual(calls.count("thread/read"), ordinal)
                self.assertEqual(self.service.claim_snapshot(task["id"], "turn")["state"], "active")
                report = self.assert_safe_report(task)
                failure, = [c["data"] for c in report["workspace_claims"] if c["kind"] == "uncertain"]
                self.assert_recovery(failure["error_data"], task)
                with self.assertRaises(BridgeError) as blocked:
                    self.service.capacity(task["project"])
                self.assertNotIn("codex_delete", json.dumps(blocked.exception.as_dict()))
                self.assertIn("codex_history", str(blocked.exception.next_steps))
                await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": f"recover-{ordinal}"})
                claims = self.store.claims(task_id=task["id"])
                self.assertEqual([(c["kind"], c["state"]) for c in claims], [("turn", "active")])
                self.assertNotIn("turn/start", calls)

    async def test_failed_resume_observation_is_not_retried_or_mistaken_for_a_missing_task(self):
        task = await self.start_task("hold")
        for method in ("thread/read", "thread/turns/list"):
            with self.subTest(method=method), self.fail_once(method) as calls:
                with self.assertRaises(BridgeError) as error:
                    await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": method})
                self.assert_recovery(error.exception.as_dict(), task)
                self.assertEqual(calls.count(method), 1)
                self.assertTrue(self.service.get(task["id"])["workspace_reserved"])
                self.assert_safe_report(task)

    async def test_failed_read_cannot_overwrite_an_observation_that_arrived_while_resuming(self):
        task = await self.start_task("hold")
        gate = self.gate_call("delayed-failure", "thread/read", error=RpcError({"code": -32603, "message": "Temporary"}))
        pending = asyncio.create_task(dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": "older"}))
        await gate.wait()
        self.store.claim(task["id"], "uncertain", "uncertain", {"reason": "native_activity"})
        newer = self.service.claim_snapshot(task["id"], "uncertain")
        gate.release.set()
        with self.assertRaises(BridgeError) as failed:
            await asyncio.wait_for(pending, 5)
        self.assert_recovery(failed.exception.as_dict(), task)
        self.assertEqual(self.service.claim_snapshot(task["id"], "uncertain"), newer)
        self.assertEqual(self.service.claim_snapshot(task["id"], "turn")["state"], "active")

    async def test_parent_report_points_to_the_child_whose_native_state_was_unreadable(self):
        parent = await self.start_task("native_children")
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda: bool(self.service.requests(parent["id"]))), 5)
        child_id = self.service.requests(parent["id"])[0]["task_id"]
        with self.fail_once("thread/read"):
            await self.service.reconcile_claims(child_id, explicit=True)
        report = self.assert_safe_report(parent)
        actions = {s["tool"] for s in report["next_steps"] if s.get("arguments", {}).get("task_id") == child_id}
        self.assertEqual(actions, {"codex_history", "codex_resume"})

    async def test_history_and_archive_checks_do_not_treat_unreadable_history_as_absence(self):
        task = await self.completed()
        for kind in ("items", "turns"):
            with self.subTest(kind=kind), self.fail_once(f"thread/{kind}/list"):
                with self.assertRaises(BridgeError) as failure:
                    await dispatch(self.service, "codex_history", {"task_id": task["id"], "kind": kind})
                self.assert_recovery(failure.exception.as_dict(), task)
        # Archive first reconciles an idle family with two reads, then verifies the cascade.
        with self.fail_once("thread/read", ordinal=3) as calls:
            with self.assertRaises(BridgeError) as failure:
                await self.service.archive(task["id"])
            self.assert_recovery(failure.exception.as_dict(), task)
            self.assertNotIn("thread/archive", calls)
        with self.fail_once("thread/read"):
            await self.service.reconcile_claims(task["id"], explicit=True)
            self.assertFalse(self.service.get(task["id"])["workspace_reserved"])
            self.assert_safe_report(task)

    async def test_capability_failure_and_lost_resume_ack_retain_their_distinct_outcomes(self):
        task = await self.completed(restart=True)
        args = {"task_id": task["id"], "operation_id": "unavailable"}
        unavailable = OptionalCapabilityUnavailable("thread/resume", "fixture", {})
        with self.fail_once("thread/resume", error=unavailable):
            with self.assertRaises(OptionalCapabilityUnavailable) as failure:
                await dispatch(self.service, "codex_resume", args)
            self.assertNotIn("codex_delete", json.dumps(failure.exception.as_dict()))
        native = self.service.backend.call

        async def lost_ack(method, params, **kwargs):
            result = await native(method, params, **kwargs)
            if method == "thread/resume":
                raise BridgeError("Lost resume acknowledgement", code="native_timeout")
            return result

        with patch.object(self.service.backend, "call", lost_ack):
            for _ in range(2):
                with self.assertRaises(BridgeError) as lost:
                    await dispatch(self.service, "codex_resume", {**args, "operation_id": "lost"})
                self.assertEqual(lost.exception.code, "native_timeout")
                self.assertTrue(lost.exception.uncertain)
                self.assertFalse(lost.exception.retryable)
                self.assertTrue(self.service.get(task["id"])["workspace_reserved"])
        report = self.assert_safe_report(task)
        operation, = [op for op in report["operations"] if op["operation_id"] == "lost"]
        self.assertEqual((operation["state"], operation["acknowledgement"]), ("uncertain", "unknown"))
        methods = [frame["message"].get("method") for frame in self.service.backend.frames if frame["direction"] == "outbound"]
        self.assertEqual(methods.count("thread/resume"), 1)
        self.assertEqual(methods.count("turn/start"), 1)
        self.assertNotIn("thread/delete", methods)
