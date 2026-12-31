"""Real frontend/broker/fake-backend Task handles; bounded, no model calls."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import broker
from codex_local_mcp.config import load_config
from codex_local_mcp.mcp_modern import META_VERSION, META_CAPABILITIES
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION
from codex_local_mcp.security import BridgeError
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_mcp import Client


class ModernIPCTest(unittest.IsolatedAsyncioTestCase):
    async def test_review_refusal_and_lost_reply_use_only_the_pending_identity(self):
        with tempfile.TemporaryDirectory(prefix="mipc-", dir=temp_root()) as directory:
            base = Path(directory).resolve()
            config_path = base / "config.toml"
            write_config(config_path, base / "state", install_fake_codex(base))
            config = load_config(str(config_path))
            client = Client(config_path)
            try:
                await client.start()
                for name, fields, code in (
                    ("review_begin", {}, "not_found"),
                    ("review_answer", {"requestState": "0" * 32, "inputResponses": {}}, "stale_request"),
                ):
                    reply = await client.request("tools/call", {"name": "codex_prompt_human",
                        "arguments": {"pending_request_id": "R"}, **fields, "_meta": {
                        META_VERSION: MCP_MODERN_VERSION, META_CAPABILITIES: {"elicitation": {"form": {}}}}})
                    if name == "review_answer":
                        self.assertEqual(reply["error"]["code"], -32602)
                        refused = reply["error"]["data"]["error"]
                    else:
                        self.assertTrue(reply["result"]["isError"])
                        refused = reply["result"]["structuredContent"]["error"]
                    self.assertEqual(refused["code"], code)
                    self.assertEqual(refused["ids"], {"pending_request_id": "R"})
                    # Lose the reply before the client receives any error_data.
                    args = {"request_id": "R", "mode": "prompt", "form": True, **fields}
                    with (patch.object(broker, "IS_WINDOWS", True),
                          patch("codex_local_mcp.windows.exchange", side_effect=BridgeError("Disconnected")) as exchange,
                          self.assertRaises(BridgeError) as lost):
                        await broker.rpc(config, "mcp_tasks", name=name, args=args)
                    exchange.assert_awaited_once()
                    error = lost.exception
                    self.assertEqual((error.code, error.retryable, error.uncertain), ("transport_unavailable", False, True))
                    self.assertEqual(error.ids, {"pending_request_id": "R"})
            finally:
                if hasattr(client, "process"):
                    await asyncio.wait_for(client.close(), 8)
                await asyncio.wait_for(stop_test_broker(config), 25)

    async def test_execution_handle_and_input_survive_frontend_reconnect(self):
        with tempfile.TemporaryDirectory(prefix="mipc-", dir=temp_root()) as directory:
            base = Path(directory).resolve()
            config_path = base / "config.toml"
            write_config(config_path, base / "state", install_fake_codex(base))
            config = load_config(str(config_path))
            clients = []
            async def call(client, method, params=None):
                return await asyncio.wait_for(client.request(method, {**(params or {}), "_meta": {
                    META_VERSION: MCP_MODERN_VERSION, META_CAPABILITIES: {
                        "extensions": {MCP_TASKS_EXTENSION: {}}, "elicitation": {"form": {}}}}}), 25)
            async def client(profile="full", task_mode=None):
                value = Client(config_path)
                clients.append(value)
                await asyncio.wait_for(value.start(tool_profile=profile, task_mode=task_mode), 25)
                return value
            async def wait_native(value, task_id, status):
                for _ in range(20):
                    current = await value.tool("codex_get", task_id=task_id)
                    if current["status"] == status:
                        return current
                    await value.tool("codex_events", task_id=task_id, after=current["event_cursor"], wait_seconds=1)
                self.fail("Native state did not reach " + status)
            try:
                first = await client()
                project = await first.tool("codex_projects", action="create", path=str(base / "project"))
                created = (await call(first, "tools/call", {"name": "codex_start", "arguments": {
                    "project_id": project["project_id"], "prompt": "approval", "operation_id": "ipc-task"}}))["result"]
                domain = (await first.tool("codex_list"))["tasks"][0]
                waiting = await asyncio.wait_for(wait_native(first, domain["id"], "waiting"), 30)
                request_id = waiting["pending_requests"][0]["id"]
                review = {"name": "codex_prompt_human", "arguments": {"pending_request_id": request_id}}
                form = (await call(first, "tools/call", review))["result"]
                self.assertEqual(form["resultType"], "input_required")
                key, = form["inputRequests"]
                answer = {"requestState": form["requestState"], "inputResponses": {key: {"action": "cancel"}}}
                await asyncio.wait_for(first.close(), 8)
                second = await client("v0.4-core", task_mode="acknowledgment")
                review = {"name": "codex_review_request", "arguments": {"pending_request_id": request_id, "mode": "prompt"}}
                wrong = await call(second, "tools/call", {**review, **answer, "arguments": {"request_id": request_id}})
                self.assertEqual(wrong["error"]["code"], -32602)
                self.assertEqual(wrong["error"]["data"]["error"]["code"], "stale_request")
                self.assertEqual(wrong["error"]["data"]["error"]["ids"], {"pending_request_id": request_id})
                dismissed = await call(second, "tools/call", {**review, **answer})
                self.assertEqual(dismissed["result"]["structuredContent"]["status"], "pending")
                pending = (await call(second, "tasks/get", {"taskId": created["taskId"]}))["result"]
                self.assertEqual(pending["status"], "input_required")
                key = next(iter(pending["inputRequests"]))
                response = await call(second, "tasks/update", {"taskId": created["taskId"], "inputResponses": {
                    key: {"action": "accept", "content": {"decision": "decline"}}}})
                self.assertEqual(response["result"]["resultType"], "complete")
                await asyncio.wait_for(wait_native(second, domain["id"], "completed"), 30)
                completed = (await call(second, "tasks/get", {"taskId": created["taskId"]}))["result"]
                self.assertEqual(completed["status"], "completed")
                # Existing handles and issued reviews survive the mode change.
                # A new interactive turn returns immediately, even with Tasks.
                args = {"task_id": domain["id"], "prompt": "parent", "request_id": "ipc-parent"}
                admission = (await call(second, "tools/call", {"name": "codex_send", "arguments": args}))["result"]
                self.assertEqual(admission["resultType"], "complete")
                self.assertNotIn("taskId", admission)
                task = admission["structuredContent"]
                self.assertEqual(task["id"], domain["id"])
                waiting = await wait_native(second, task["id"], "waiting")
                question, = waiting["pending_requests"]
                self.assertEqual(question["kind"], "parent_question")
                reply = await call(second, "tools/call", {"name": "codex_respond", "arguments": {
                    "pending_request_id": question["id"], "response": {"text": "Use local tests"}}})
                self.assertEqual(reply["result"]["structuredContent"]["receipt"]["decision_source"], "main_agent")
                await wait_native(second, task["id"], "completed")
                self.assertEqual((await call(second, "tasks/get", {"taskId": created["taskId"]}))["result"], completed)
            finally:
                for value in clients:
                    if hasattr(value, "process") and value.process.returncode is None:
                        try:
                            await asyncio.wait_for(value.close(), 8)
                        except (OSError, TimeoutError):
                            value.process.kill()
                            await asyncio.wait_for(value.process.wait(), 5)
                            value.reader.cancel()
                            await asyncio.wait_for(asyncio.gather(value.reader, return_exceptions=True), 5)
                await asyncio.wait_for(stop_test_broker(config), 25)
