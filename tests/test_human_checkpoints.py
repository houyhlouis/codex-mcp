"""An ordinary approval route must never answer a managed checkpoint."""

import asyncio
from dataclasses import replace
from unittest.mock import patch

from codex_local_mcp.cli import review as terminal_review
from codex_local_mcp.mcp import MCP
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness


class HumanCheckpointTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def callback(self, task, rpc_id, **extra):
        await self.service.on_message({"id": rpc_id, "method": "item/commandExecution/requestApproval",
            "params": {"threadId": task["thread_id"], "turnId": task["turn_id"], "itemId": "same-item",
                       "command": "printf fixture", "startedAtMs": 1, **extra}})

    def replies(self):
        return [frame["message"] for frame in self.service.backend.frames
                if frame["direction"] == "outbound" and "method" not in frame["message"]]

    async def test_checkpoints_are_disabled_on_both_pins_and_after_reconnect(self):
        self.service.config = replace(self.cfg, approval_relay=True)
        backend = self.service.backend
        task = await self.start_task("hold")
        for pin in ("0.167.0", "0.180.0"):
            if pin == "0.180.0":
                await backend.close()
                backend.reported_version = "codex-cli " + pin
                await self.service.resume(task["id"])
            for status in (await self.service.status(), await self.service.capabilities(task["id"])):
                self.assertEqual(status["compatibility"]["required_human_approval"], "disabled")
                self.assertEqual(status["compatibility"]["version"], "codex-cli " + pin)
            for i, extra in enumerate(({"approvalId": "first"}, {"approvalId": "second"}, {})):
                await self.callback(task, 900 + i, kind="humanCommand", **extra)
                self.assertEqual(self.replies()[-1]["id"], 900 + i)
                self.assertEqual(self.replies()[-1]["error"]["code"], -32601)
                self.assertIn("requiredHumanApproval", self.replies()[-1]["error"]["message"])
        initializations = [frame["message"]["params"]["capabilities"] for frame in backend.frames
                           if frame["message"].get("method") == "initialize"]
        self.assertEqual(len(initializations), 2)
        for capabilities in initializations:
            self.assertNotIn("requiredHumanApproval", capabilities)
        rejected = [e["data"] for e in self.store.events(0, 100)["events"] if e["kind"] == "bridge/request_rejected"]
        self.assertEqual(len({event["request_id"] for event in rejected}), 6)
        self.assertTrue(all("interactive Codex" in event["reason"] for event in rejected))
        self.assertNotIn("printf fixture", str(rejected))
        self.assertEqual(self.service.raw_requests, {})
        self.assertEqual(self.store.all("requests"), [])
        self.assertEqual(len(self.replies()), 6)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())

    async def test_unknown_or_malformed_callbacks_cannot_become_consent(self):
        task = await self.start_task("hold")
        cases = ({"kind": "unknown"}, {"kind": "writeStdin"}, {"approvalId": ""},
                 {"requiredHumanApproval": True}, {"kind": "humanCommand", "approvalId": 7})
        for i, fields in enumerate(cases):
            await self.callback(task, i, **fields)
            self.assertEqual(self.replies()[-1]["id"], i)
            self.assertIn(self.replies()[-1]["error"]["code"], (-32601, -32602))
        self.assertEqual(len(self.replies()), len(cases))
        self.assertEqual(self.store.all("requests"), [])

    async def test_shared_item_routes_ordinary_callbacks_independently(self):
        task = await self.start_task("hold")
        await self.callback(task, 170, kind="command", approvalId="retry")
        await self.callback(task, 171, kind="humanCommand", approvalId="checkpoint")
        await self.callback(task, 172, kind="writeStdin", approvalId="stdin")
        await self.callback(task, 173, approvalId="legacy")
        requests = {req["params"]["approvalId"]: req for req in self.service.requests(task["id"])}
        self.assertEqual(set(requests), {"retry", "stdin", "legacy"})
        self.assertEqual(len({req["proposal_hash"] for req in requests.values()}), 3)
        self.assertEqual(self.replies()[0]["id"], 171)
        self.assertIn("error", self.replies()[0])
        for key, rpc_id, decision in (("stdin", 172, "decline"), ("legacy", 173, "cancel"), ("retry", 170, "accept")):
            reply = await self.service.respond(requests[key]["id"], {"decision": decision}, human=decision == "accept")
            self.assertEqual(reply["receipt"]["proposal_hash"], requests[key]["proposal_hash"])
            self.assertEqual(self.replies()[-1], {"id": rpc_id, "result": {"decision": decision}})
        self.assertEqual(len(self.replies()), 4)
        self.assertEqual(self.service.requests(task["id"]), [])

    async def test_replayed_checkpoint_cannot_use_a_previous_ordinary_form_or_relay(self):
        # Simulate a pending record from a pre-guard process. New checkpoints
        # are refused before a request row or an input key can exist.
        self.service.config = replace(self.cfg, approval_relay=True)
        project = self.service.select_project(str(self.root / "a"), create=True)
        manager = ProtocolTasks(self.service)
        created = await manager.create("codex_start", {"project_id": project["id"], "prompt": "approval",
                                                      "operation_id": "checkpoint-test"})
        handle = created["taskId"]
        execution = read_execution(self.store, handle)
        task = await self.until(execution["bridge_task_id"], ("waiting",))
        request_id = task["pending_requests"][0]["id"]
        state = await manager.review_begin(request_id, form=True)
        form = await manager.get(handle, form=True)
        self.service.raw_requests[request_id].update(kind="humanCommand", approvalId="blocked")
        answer = {"decision": "accept"}

        async def exchange(config, method, **kw):
            self.assertEqual(method, "tool")
            return await dispatch(self.service, kw["name"], kw["args"])

        def responses(issued):
            key, = issued["inputRequests"]
            return {key: {"action": "accept", "content": answer}}

        def denial_only(params):
            self.assertIn("requiredHumanApproval", params["message"])
            self.assertEqual(params["requestedSchema"]["properties"]["decision"]["enum"], ["decline", "cancel"])

        async def inject_positive(message):
            denial_only(message["params"])
            legacy.pending_ui[message["id"]].set_result({"result": {"action": "accept", "content": answer}})

        legacy = MCP(self.cfg)
        legacy.version, legacy.capabilities = "2025-11-25", {"elicitation": {"form": {}}}
        legacy.write = inject_positive
        with (patch("codex_local_mcp.cli.rpc", exchange), patch("codex_local_mcp.mcp.rpc", exchange),
              patch("codex_local_mcp.cli.sys.stdin.isatty", return_value=True), patch("builtins.print"),
              patch("builtins.input", return_value="accept") as prompt):
            for attempt in (
                lambda: terminal_review(self.cfg, request_id),
                lambda: legacy.review(request_id),
                lambda: manager.review_answer(state["requestState"], request_id, responses(state), form=True),
                lambda: manager.update(handle, responses(form), form=True),
            ):
                with self.assertRaises(BridgeError):
                    await attempt()
            self.assertNotIn("accept", prompt.call_args.args[0])
        for issued in (await manager.review_begin(request_id, form=True), await manager.get(handle, form=True)):
            value, = issued["inputRequests"].values()
            denial_only(value["params"])
        with self.assertRaisesRegex(BridgeError, "requiredHumanApproval"):
            await dispatch(self.service, "codex_respond", {"request_id": request_id, "response": answer})
        with self.assertRaisesRegex(BridgeError, "requiredHumanApproval"):
            await self.service.respond(request_id, answer, human=True, review_source="local_terminal")
        for decision in ("acceptForSession", {"acceptWithExecpolicyAmendment": {}}):
            with self.assertRaises(BridgeError):
                await self.service.respond(request_id, {"decision": decision}, human=True)
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        await self.service.backend.close()
        self.assertEqual(self.store.get("requests", request_id)["status"], "expired")
        with self.assertRaises(BridgeError):
            await self.service.respond(request_id, answer, human=True)

    async def test_old_unsupported_row_can_be_denied_without_blocking_other_requests(self):
        task = await self.start_task("hold")
        await self.callback(task, 81)
        await self.callback(task, 82)
        first, second = self.service.requests(task["id"])
        with self.store.transaction():
            self.store.update("requests", first["id"], {"params": {**first["params"], "kind": "humanCommand"}})
        both = self.service.requests(task["id"])
        self.assertEqual([r["id"] for r in both], [first["id"], second["id"]])
        self.assertEqual(both[0]["params"]["availableDecisions"], ["decline", "cancel"])
        with self.assertRaisesRegex(BridgeError, "requiredHumanApproval"):
            await self.service.respond(first["id"], {"decision": "accept"}, human=True)
        await self.service.respond(first["id"], {"decision": "decline"})
        await self.service.respond(second["id"], {"decision": "accept"}, human=True)
        self.assertEqual(self.replies(), [{"id": 81, "result": {"decision": "decline"}},
                                          {"id": 82, "result": {"decision": "accept"}}])

    async def test_kind_and_callback_are_rechecked_immediately_before_positive_write(self):
        task = await self.start_task("hold")
        backend = self.service.backend
        for rpc_id, kind, error in ((123, "humanCommand", "requiredHumanApproval"), (124, "command", "callback changed")):
            await self.callback(task, rpc_id, kind="command", approvalId=f"initial-{rpc_id}")
            request_id = self.service.requests(task["id"])[-1]["id"]
            async with backend.write_lock:
                pending = asyncio.create_task(self.service.respond(request_id, {"decision": "accept"}, human=True))
                async with asyncio.timeout(5):
                    while self.store.get("requests", request_id)["status"] != "answering":
                        await asyncio.sleep(0)
                self.service.raw_requests[request_id].update(kind=kind, approvalId=f"changed-{rpc_id}")
            with self.assertRaisesRegex(BridgeError, error):
                await pending
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())

    async def test_old_review_cannot_follow_a_reused_callback_across_reconnect(self):
        self.service.config = replace(self.cfg, approval_relay=True)
        manager = ProtocolTasks(self.service)
        task = await self.start_task("hold")
        await self.callback(task, 790, kind="command", approvalId="initial")
        old, = self.service.requests(task["id"])
        issued = await manager.review_begin(old["id"], form=True)
        key, = issued["inputRequests"]
        accept = {"decision": "accept"}
        answer = {key: {"action": "accept", "content": accept}}

        await self.service.backend.close()
        await self.service.resume(task["id"])
        self.assertEqual(self.store.get("requests", old["id"])["status"], "expired")
        task = await self.service.send(task["id"], "hold")
        await self.callback(task, 790, kind="humanCommand", approvalId="checkpoint")
        await self.callback(task, 791, kind="humanCommand", approvalId="another")
        await self.callback(task, 792, kind="command", approvalId="fresh")
        fresh, = self.service.requests(task["id"])
        self.assertNotEqual(old["id"], fresh["id"])
        for request_id in (old["id"], fresh["id"]):
            with self.assertRaises(BridgeError):
                await manager.review_answer(issued["requestState"], request_id, answer, form=True)
        with self.assertRaises(BridgeError):
            await self.service.respond(old["id"], accept)
        self.assertEqual([(reply["id"], reply["error"]["code"]) for reply in self.replies()],
                         [(790, -32601), (791, -32601)])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        result = await self.service.respond(fresh["id"], {"decision": "cancel"})
        self.assertEqual(result["receipt"]["decision_source"], "main_agent_denial")
        self.assertEqual(self.replies()[-1], {"id": 792, "result": {"decision": "cancel"}})
