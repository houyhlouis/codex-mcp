"""Stage 0 reproduction for v0.5.0. Stage 1 should return the sent receipt on the first call."""

import asyncio
from unittest.mock import patch

from codex_local_mcp import protocol_tasks
from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from tests.audit_v050_native import AuditNativeHarness
from tests.helpers import FaultGate
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS


class AuditReviewTest(AuditNativeHarness):
    async def test_r6_denial_drains_after_form_expiry(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        request_id = request["id"]
        rpc_id = self.store.get("requests", request_id)["rpc_id"]
        denial = {"id": rpc_id, "result": {"decision": "decline"}}
        manager = ProtocolTasks(self.service)

        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "mcp_tasks")
            return await manager.handle(name, args)

        async def review(**fields):
            frame, _, _ = await call(MCP_MODERN_VERSION, {"name": "codex_prompt_human",
                "arguments": {"pending_request_id": request_id}, **fields}, caps=FORM_CAPS, exchange=exchange)
            return frame

        def receipt():
            value, = self.service.get(task["id"], view="permissions")["decision_receipts"]
            self.assertEqual(value["pending_request_id"], request_id)
            return value

        # Keep native resolution behind the drain. Advance only the form clock,
        # leaving the transport deadline and event loop on their real clocks.
        resolved = self.gate_callback("resolved", "serverRequest/resolved")
        with patch.object(protocol_tasks, "time") as clock:
            clock.time.return_value = 0.0
            prompt = (await review())["result"]
            self.assertEqual(prompt["resultType"], "input_required")
            (key, form), = prompt["inputRequests"].items()
            self.assertEqual(form["method"], "elicitation/create")
            state = prompt["requestState"]
            saved = read_execution(self.store, state)
            self.assertEqual((saved["expires_at"], saved["inputs"][key]["expires_at"]), (300, 300))
            # Accepting the form submits a denial. Dismissing it would send no decision.
            answer = {"requestState": state, "inputResponses": {
                key: {"action": "accept", "content": {"decision": "decline"}}}}
            writer = self.service.backend.process.stdin
            drain = writer.drain
            gate = FaultGate("denial drain")

            async def delayed_drain():
                await gate.hit()
                await drain()

            clock.time.return_value = 299.9
            with patch.object(writer, "drain", delayed_drain):
                responding = asyncio.create_task(review(**answer))
                try:
                    await gate.wait()
                    self.assertEqual(self.outbound(None), [denial])
                    self.assertEqual(self.store.get("requests", request_id)["status"], "answering")
                    pending = receipt()
                    self.assertEqual(pending["delivery"], "uncertain")
                    clock.time.return_value = 300.1
                finally:
                    gate.release.set()
                    frame = await asyncio.wait_for(responding, 5)

            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(self.store.get("requests", request_id)["status"], "answered")
            sent = receipt()
            self.assertEqual(sent, {**pending, "delivery": "sent"})
            self.assertEqual((sent["decision"], sent["decision_source"]), ("decline", "host_elicitation"))
            # v0.5.0 reports definite failure while finalizing expired form metadata.
            self.assertEqual(frame["error"]["code"], -32602)
            error = frame["error"]["data"]["error"]
            self.assertEqual((error["code"], error["uncertain"], error["ids"]),
                             ("not_found", False, {"mcp_task_id": state}))
            duplicate = await review(**answer)
            self.assertEqual(duplicate["error"]["data"]["error"]["code"], "stale_request")
        resolved.release.set()
        await self.until(task["id"], ("completed",))
        self.assertEqual(receipt(), sent)
        self.assertEqual(self.outbound(None), [denial])
