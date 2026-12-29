"""Stage 1 review delivery at the boundary of the five-minute form lifetime."""

import asyncio
from unittest.mock import patch

from codex_local_mcp import protocol_tasks
from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from tests.audit_v050_native import AuditNativeHarness
from tests.helpers import FaultGate
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS


class AuditReviewTest(AuditNativeHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        task = await self.start_task("approval")
        self.task_id = task["id"]
        request, = (await self.until(self.task_id, ("waiting",)))["pending_requests"]
        self.request_id = request["id"]
        self.denial = {"id": self.request()["rpc_id"], "result": {"decision": "decline"}}
        self.manager = ProtocolTasks(self.service)
        # Advance only the form clock. Transport deadlines stay on real time.
        self.clock = self.enterContext(patch.object(protocol_tasks, "time"))
        self.clock.time.return_value = 0.0
        prompt = (await self.review())["result"]
        self.assertEqual(prompt["resultType"], "input_required")
        (self.key, form), = prompt["inputRequests"].items()
        self.assertEqual(form["method"], "elicitation/create")
        self.state_id = prompt["requestState"]
        saved = read_execution(self.store, self.state_id)
        self.assertEqual((saved["expires_at"], saved["inputs"][self.key]["expires_at"]), (300, 300))
        self.answer = {"requestState": self.state_id, "inputResponses": {
            self.key: {"action": "accept", "content": {"decision": "decline"}}}}
        self.clock.time.return_value = 299.9

    async def review(self, **fields):
        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "mcp_tasks")
            return await self.manager.handle(name, args)

        frame, _, _ = await call(MCP_MODERN_VERSION, {"name": "codex_prompt_human",
            "arguments": {"pending_request_id": self.request_id}, **fields}, caps=FORM_CAPS, exchange=exchange)
        return frame

    def request(self):
        return self.store.get("requests", self.request_id)

    def receipts(self):
        return self.service.get(self.task_id, view="permissions")["decision_receipts"]

    def receipt(self):
        value, = self.receipts()
        self.assertEqual(value["pending_request_id"], self.request_id)
        return value

    def sweep(self):
        self.clock.time.return_value = 300.1
        protocol_tasks._maintain_executions(self.store, self.clock.time())
        self.assertIsNone(self.store.db.execute("SELECT value FROM metadata WHERE key=?",
                                               (protocol_tasks.PREFIX + self.state_id,)).fetchone())

    async def assert_duplicate_refused(self):
        duplicate = await self.review(**self.answer)
        self.assertEqual(duplicate["error"]["data"]["error"]["code"], "stale_request")

    async def test_r6_denial_drains_after_form_expiry(self):
        await self.delayed_drain()

    async def test_r6_expiry_sweep_and_concurrent_duplicate_during_drain(self):
        await self.delayed_drain(sweep=True)

    async def test_r6_failed_drain_after_sweep_preserves_uncertainty(self):
        await self.delayed_drain(sweep=True, fail=True)

    async def test_r6_undurable_confirmation_is_uncertain_and_cannot_repeat_delivery(self):
        # Ignore only the confirmation update. The native write drains but
        # the pre-write receipt must remain uncertain, even on exact retry.
        resolved = self.gate_callback("resolved", "serverRequest/resolved")
        self.store.db.execute("""CREATE TEMP TRIGGER drop_confirmation BEFORE UPDATE ON decision_receipts
            BEGIN SELECT RAISE(IGNORE); END""")
        frame = await self.review(**self.answer)
        error = frame["result"]["structuredContent"]["error"]
        self.assertEqual((error["code"], error["uncertain"], error["retryable"]), ("state_invalid", True, False))
        self.assertEqual(self.receipt()["delivery"], "uncertain")
        await self.assert_duplicate_refused()
        self.assertEqual(self.outbound(None), [self.denial])
        resolved.release.set()
        await self.until(self.task_id, ("completed",))
        self.assertEqual(self.receipt()["delivery"], "uncertain")

    async def test_local_failure_after_write_rolls_back_confirmation_and_expires_the_claim(self):
        resolved = self.gate_callback("resolved", "serverRequest/resolved")
        failure = BridgeError("Injected local failure", code="state_invalid")
        try:
            with patch.object(self.service.lifecycle, "answered", side_effect=failure):
                with self.assertRaises(BridgeError) as failed:
                    await self.service.respond(self.request_id, {"decision": "decline"})
            self.assertTrue(failed.exception.uncertain)
            self.assertFalse(failed.exception.retryable)
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(self.request()["status"], "expired")
            self.assertNotIn(self.request_id, self.service.raw_requests)
            self.assertEqual(self.receipt()["delivery"], "uncertain")
            self.assertFalse(self.store.db.execute("SELECT 1 FROM events WHERE kind='bridge/response_sent'").fetchone())
            with self.assertRaises(BridgeError):
                await self.service.respond(self.request_id, {"decision": "decline"})
            self.assertEqual(self.outbound(None), [self.denial])
        finally:
            resolved.release.set()

    async def test_timeout_after_the_write_guard_cannot_authorize_another_delivery(self):
        # A timeout can only be classified as unsent before the native guard.
        # Preserve the uncertain receipt if a transport mislabels a late failure.
        resolved = self.gate_callback("resolved", "serverRequest/resolved")
        send = self.service.backend.respond

        async def late_timeout(*args, **kwargs):
            await send(*args, **kwargs)
            raise BridgeError("Late timeout", code="native_timeout", retryable=True, uncertain=False)

        try:
            with patch.object(self.service.backend, "respond", late_timeout):
                with self.assertRaises(BridgeError) as failed:
                    await self.service.respond(self.request_id, {"decision": "decline"})
            self.assertTrue(failed.exception.uncertain)
            self.assertFalse(failed.exception.retryable)
            self.assertEqual(self.request()["status"], "expired")
            self.assertEqual(self.receipt()["delivery"], "uncertain")
            with self.assertRaises(BridgeError):
                await self.service.respond(self.request_id, {"decision": "decline"})
            self.assertEqual(self.outbound(None), [self.denial])
        finally:
            resolved.release.set()

    async def delayed_drain(self, *, sweep=False, fail=False):
        # Keep native resolution behind the drain to observe both commits.
        resolved = self.gate_callback("resolved", "serverRequest/resolved")
        writer = self.service.backend.process.stdin
        drain = writer.drain
        gate = FaultGate("denial drain", ConnectionError("lost drain") if fail else None)

        async def delayed():
            await gate.hit()
            await drain()

        with patch.object(writer, "drain", delayed):
            responding = asyncio.create_task(self.review(**self.answer))
            try:
                await gate.wait()
                self.assertFalse(self.store.db.in_transaction)
                self.assertEqual(self.outbound(None), [self.denial])
                self.assertEqual(self.request()["status"], "answering")
                pending = self.receipt()
                self.assertEqual(pending["delivery"], "uncertain")
                await self.assert_duplicate_refused()
                if sweep:
                    self.sweep()
                    await self.assert_duplicate_refused()
                else:
                    self.clock.time.return_value = 300.1
            finally:
                gate.release.set()
                frame = await asyncio.wait_for(responding, 5)

        self.assertFalse(self.store.db.in_transaction)
        await self.assert_duplicate_refused()
        resolved.release.set()
        if fail:
            error = frame["result"]["structuredContent"]["error"]
            self.assertEqual((error["code"], error["uncertain"], error["retryable"]),
                             ("transport_unavailable", True, False))
            self.assertEqual(self.receipt(), pending)
        else:
            self.assertEqual(self.request()["status"], "answered")
            sent = self.receipt()
            self.assertEqual(sent, {**pending, "delivery": "sent"})
            self.assertEqual((sent["decision"], sent["decision_source"]), ("decline", "host_elicitation"))
            result = frame["result"]
            self.assertFalse(result["isError"])
            self.assertEqual(result["resultType"], "complete")
            value = result["structuredContent"]
            self.assertEqual((value["status"], value["receipt"]), ("sent", sent))
            await self.until(self.task_id, ("completed",))
            self.assertEqual(self.receipt(), sent)
        self.assertEqual(self.outbound(None), [self.denial])

    async def test_r6_form_swept_while_waiting_for_writer_sends_nothing(self):
        backend = self.service.backend
        entered, respond = asyncio.Event(), backend.respond

        async def entering(*args, **kwargs):
            entered.set()
            await respond(*args, **kwargs)

        with patch.object(backend, "respond", entering):
            async with backend.write_lock:
                answering = asyncio.create_task(self.review(**self.answer))
                await asyncio.wait_for(entered.wait(), 5)
                self.assertEqual(self.request()["status"], "answering")
                self.sweep()
            frame = await asyncio.wait_for(answering, 5)
        error = frame["error"]["data"]["error"]
        self.assertEqual((error["code"], error["uncertain"]), ("stale_request", False))
        await self.assert_duplicate_refused()
        self.assertEqual(self.request()["status"], "pending")
        self.assertEqual((self.outbound(None), self.receipts()), ([], []))

    async def test_r6_dismissal_spends_only_the_form(self):
        dismissed = await self.review(requestState=self.state_id, inputResponses={self.key: {"action": "cancel"}})
        self.assertEqual(dismissed["result"]["structuredContent"]["status"], "pending")
        await self.assert_duplicate_refused()
        self.sweep()
        await self.assert_duplicate_refused()
        self.assertEqual(self.request()["status"], "pending")
        self.assertEqual((self.outbound(None), self.receipts()), ([], []))
