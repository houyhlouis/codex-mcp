"""An unusable thread/read result cannot establish native execution state."""

import asyncio
from contextlib import contextmanager
from unittest.mock import patch

from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import ReconciliationClock
from tests.test_service import ServiceHarness


MALFORMED = (
    ([], "result must contain a thread object"),
    ({}, "result must contain a thread object"),
    ({"thread": []}, "result must contain a thread object"),
    ({"thread": {"status": "idle"}}, "thread.status must be an object"),
    ({"thread": {"status": {"type": 5}}}, "thread.status.type must be a string"),
)
IDLE = {"status": {"type": "idle"}}
OTHER_FIELDS = (
    ({"thread": {}}, "thread.status must be an object"),
    ({"thread": {"status": {}}}, "thread.status.type must be a string"),
    ({"thread": IDLE}, "thread.id must be a nonempty string"),
    ({"thread": {**IDLE, "id": 17}}, "thread.id must be a nonempty string"),
    ({"thread": {**IDLE, "id": "t", "cwd": []}}, "thread.cwd must be a nonempty path string without a NUL character"),
    ({"thread": {**IDLE, "id": "t", "cwd": "a\x00b"}}, "thread.cwd must be a nonempty path string without a NUL character"),
)
NATIVE_READS = {"initialize", "config/read", "thread/read", "thread/goal/get", "thread/queue/list",
                "thread/turns/list", "thread/backgroundTerminals/list", "thread/list"}


class ThreadReadShapeTest(ServiceHarness):
    @contextmanager
    def malformed_read(self, reply, *, bad_read=1, thread_id=None):
        native, calls = self.service.backend.call, []
        reads = 0

        async def read(method, params, **kwargs):
            nonlocal reads
            calls.append(method)
            result = await native(method, params, **kwargs)
            if method == "thread/read" and (thread_id is None or thread_id == params["threadId"]):
                reads += 1
                if reads >= bad_read:
                    return reply
            return result

        with patch.object(self.service.backend, "call", read):
            yield calls

    def expected_message(self, reason):
        return (f"native_protocol_incompatible: thread/read in {self.service.backend.version}: {reason}. "
                "Inspect codex_status and codex_history before resuming")

    async def inspect_failure(self, task, after, reason):
        args = {"task_id": task["id"]}
        current = await dispatch(self.service, "codex_get", args)
        for key in ("status", "turn_id", "turn_status"):
            self.assertEqual(current[key], task[key])
        self.assertTrue(current["workspace_reserved"])
        history = await dispatch(self.service, "codex_history", args)
        self.assertEqual([(t["id"], t["status"]) for t in history["data"]], [(task["turn_id"], task["turn_status"])])
        page = await dispatch(self.service, "codex_events", {**args, "after": after})
        errors = [e["data"] for e in page["events"] if e["kind"] == "bridge/protocol_error"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0]["code"], "native_protocol_incompatible")
        self.assertEqual(errors[0]["method"], "thread/read")
        self.assertEqual(errors[0]["reason"], self.expected_message(reason))
        self.assertNotIn(task["id"], self.service.native_observations)
        return current["workspace_claims"]

    async def test_resume_checks_both_reads_before_committing_recovery(self):
        task = await self.start_task("hold")
        args = {"task_id": task["id"]}
        for bad_read in (1, 2):
            for index, (reply, reason) in enumerate((*MALFORMED, *OTHER_FIELDS)):
                with self.subTest(bad_read=bad_read, reply=reply):
                    before = self.store.claims(task_id=task["id"])
                    after = self.store.highwater()
                    key = f"malformed-{bad_read}-{index}"
                    with self.malformed_read(reply, bad_read=bad_read) as calls:
                        with self.assertRaises(BridgeError) as raised:
                            await dispatch(self.service, "codex_resume", {**args, "operation_id": key})
                        error = raised.exception.as_dict()
                        self.assertEqual(error["code"], "native_protocol_incompatible")
                        self.assertEqual(error["message"], self.expected_message(reason))
                        self.assertEqual(error["method"], "thread/read")
                        self.assertEqual(error["ids"], {**args, "operation_id": key})
                        self.assertEqual(calls.count("thread/read"), bad_read)
                        self.assertLessEqual(set(calls), NATIVE_READS)
                        claims = await self.inspect_failure(task, after, reason)
                    self.assertEqual([c for c in claims if c["kind"] != "uncertain"], before)
                    outcome = [c for c in claims if c["kind"] == "uncertain"]
                    self.assertEqual([(c["state"], c["data"]) for c in outcome],
                                     [("uncertain", {"operation_id": key, "reason": "operation_outcome"})])
                    recovered = await dispatch(self.service, "codex_resume", {**args, "operation_id": "retry-" + key})
                    self.assertEqual(recovered["reconciliation"]["native"]["thread_status"], "active")
                    self.assertEqual(recovered["turn_id"], task["turn_id"])
                    self.assertEqual([(c["kind"], c["state"]) for c in recovered["workspace_claims"]], [("turn", "active")])

    async def check_automatic_reconciliation(self, *, startup):
        task = await self.start_task()
        task = await self.until(task["id"], ("completed",))
        for bad_read in (1, 2):
            for index, (reply, reason) in enumerate(MALFORMED):
                with self.subTest(bad_read=bad_read, reply=reply):
                    await self.service.backend.close()
                    self.store.claim(task["id"], "queue", "uncertain", {"reason": "turn_completion"})
                    before = self.store.claims(task_id=task["id"], include_inactive=True)
                    after = self.store.highwater()
                    clock = ReconciliationClock(self.service)
                    with patch.object(self.service, "automatic_reconciliation", not startup), \
                            patch.object(self.service, "reconciliation_timer", clock.later), \
                            self.malformed_read(reply, bad_read=bad_read) as calls:
                        if startup:
                            await self.service.reconcile_startup()
                        else:
                            await self.service.ensure_backend()
                            await self.reconciliation_idle()
                        self.assertEqual(calls.count("thread/read"), bad_read)
                        self.assertLessEqual(set(calls), NATIVE_READS)
                        self.assertNotIn("thread/backgroundTerminals/list", calls)
                        if not startup:
                            self.assertEqual(len(clock.pending), 1)
                            clock.advance()
                            await self.reconciliation_idle()
                        await self.inspect_failure(task, after, reason)
                        self.assertFalse(self.service.loaded)
                        self.assertEqual(self.store.claims(task_id=task["id"], include_inactive=True), before)
                    recovered = await dispatch(self.service, "codex_resume", {
                        "task_id": task["id"], "request_id": f"retry-{bad_read}-{index}"})
                    self.assertEqual(recovered["reconciliation"]["native"]["thread_status"], "idle")
                    self.assertEqual(recovered["turn_id"], task["turn_id"])
                    self.assertFalse(recovered["workspace_reserved"])

    async def test_reconnect_worker_retains_claims_and_reports_each_malformed_reply(self):
        await self.check_automatic_reconciliation(startup=False)

    async def test_startup_sweep_retains_claims_and_reports_each_malformed_reply(self):
        await self.check_automatic_reconciliation(startup=True)

    async def test_idle_folder_is_released_when_a_later_automatic_check_verifies_it(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.reconcile_claims(task["id"], explicit=True)
        self.assertFalse(self.service.get(task["id"])["workspace_reserved"])
        args = {"task_id": task["id"], "operation_id": "failed-resume"}
        clock = ReconciliationClock(self.service)
        with patch.object(self.service, "automatic_reconciliation", True), patch.object(self.service, "reconciliation_timer", clock.later):
            with self.malformed_read({}) as calls:
                with self.assertRaises(BridgeError) as raised:
                    await dispatch(self.service, "codex_resume", args)
                self.assertEqual(raised.exception.code, "native_protocol_incompatible")
                await self.reconciliation_idle()
                claims = self.store.claims(task_id=task["id"])
                self.assertEqual([(c["kind"], c["state"], c["data"]["reason"]) for c in claims],
                                 [("uncertain", "uncertain", "operation_outcome")])
                report = (await dispatch(self.service, "codex_get", {"task_id": task["id"], "view": "reconciliation"}))["reconciliation"]
                self.assertIn("resume_failed:native_protocol_incompatible", report["unknown"])
                self.assertFalse(report["rebuilt"])
                self.assertEqual(len(clock.pending), 1)
                before = list(calls)
                with self.assertRaises(BridgeError) as cached:
                    await dispatch(self.service, "codex_resume", args)
                self.assertEqual(cached.exception.code, "native_protocol_incompatible")
                self.assertEqual(calls, before)
            with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
                clock.advance()
                await self.reconciliation_idle()
            methods = [call.args[0] for call in native.await_args_list]
            self.assertGreaterEqual(methods.count("thread/read"), 2)
            self.assertIn("thread/backgroundTerminals/list", methods)
            self.assertLessEqual(set(methods), NATIVE_READS)
            self.assertEqual(self.service.native_observations[task["id"]]["thread_status"], "idle")
            self.assertFalse(self.service.get(task["id"])["workspace_reserved"])

    async def test_stored_child_read_cannot_release_the_parent_folder(self):
        parent = await self.start_task("native_children")
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda: self.service.requests(parent["id"])), 10)
        request = self.service.requests(parent["id"])[0]
        child = self.service.task(request["task_id"])
        await self.service.respond(request["id"], {"decision": "decline"})
        parent = await self.until(parent["id"], ("completed",))
        await self.service.reconcile_claims(parent["id"], explicit=True)
        await self.service.close()
        # Only the native store still knows the child when the broker restarts.
        with self.store.transaction():
            self.store.db.execute("DELETE FROM workspace_claims WHERE task_id=?", (child["id"],))
            self.store.db.execute("DELETE FROM tasks WHERE id=?", (child["id"],))
        self.store.claim(parent["id"], "queue", "uncertain", {"reason": "turn_completion"})
        self.service = self.new_service()
        before = self.store.claims(task_id=parent["id"], include_inactive=True)
        after = self.store.highwater()
        with self.malformed_read([], thread_id=child["thread_id"]) as calls:
            await self.service.reconcile_startup()
            self.assertLessEqual(set(calls), NATIVE_READS)
            await self.inspect_failure(parent, after, "result must contain a thread object")
        self.assertEqual(self.store.claims(task_id=parent["id"], include_inactive=True), before)
        recovered = await dispatch(self.service, "codex_resume", {"task_id": parent["id"], "request_id": "recover-family"})
        self.assertFalse(recovered["workspace_reserved"])
