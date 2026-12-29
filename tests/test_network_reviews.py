"""Destination disclosure is shared by passive reads, the terminal and issued forms."""

import asyncio
import io
import json
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from codex_local_mcp import cli, mcp_presentation, protocol_tasks, tools
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness


class NetworkReviewTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def callback(self, task, rpc_id, *, host="Docs.Example.ORG.", protocol="https", **extra):
        params = {"threadId": task["thread_id"], "turnId": task["turn_id"], "itemId": "same-item",
                  "startedAtMs": 1, "networkApprovalContext": {"host": host, "protocol": protocol}, **extra}
        await self.service.on_message({"id": rpc_id, "method": "item/commandExecution/requestApproval", "params": params})
        return self.service.requests(task["id"])[-1]

    def replies(self):
        return [frame["message"] for frame in self.service.backend.frames
                if frame["direction"] == "outbound" and "method" not in frame["message"]]

    def check_notice(self, message, host="Docs.Example.ORG.", protocol="https"):
        self.assertIn(host, message)
        self.assertIn(protocol, message)
        self.assertIn("multiple queued connections", message)
        self.assertIn("destination", message)
        self.assertNotIn("grants this request once", message)
        self.assertNotIn("443", message)
        self.assertNotIn(":80", message)

    async def test_single_destination_without_a_command_on_every_review_surface(self):
        task = await self.start_task("hold")
        request = await self.callback(task, 9201)
        identity = request["id"]
        self.assertNotIn("command", request["params"])
        self.check_notice(request["review_warning"])
        self.assertIn("No command", request["review_warning"])
        summary, = self.service.request_page()["requests"]
        page = await tools.dispatch(self.service, "codex_review_request", {"request_id": identity, "mode": "details"})
        for shown in (summary, page, json.loads(page["detail"]), tools.pending_review(request)["request"]):
            self.assertEqual(shown["review_warning"], request["review_warning"])
        legacy, _, _ = mcp_presentation.review_form(request)
        manager = ProtocolTasks(self.service)
        issued = await manager.review_begin(identity, form=True)
        form, = issued["inputRequests"].values()
        self.assertEqual(form["params"], legacy)
        self.check_notice(legacy["message"].splitlines()[-2])
        self.check_notice(legacy["requestedSchema"]["properties"]["decision"]["description"])
        self.check_notice(manager.plan(self.service.review_request(identity), deny_only=True)[0]["message"])

        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "tool")
            return await tools.dispatch(self.service, name, args)

        output = io.StringIO()
        with (patch.object(cli, "rpc", exchange), patch.object(cli.sys.stdin, "isatty", return_value=True),
              patch("builtins.input", return_value=""), redirect_stdout(output)):
            self.assertEqual((await cli.review(self.cfg, identity))["status"], "pending")
        self.check_notice(output.getvalue().splitlines()[-1])
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.store.get("requests", identity)["status"], "pending")

    async def test_repeated_destination_keeps_distinct_bound_forms_and_denials(self):
        manager = ProtocolTasks(self.service)
        project = self.service.select_project(str(self.root / "a"), create=True)
        handle = (await manager.create("codex_start", {"project_id": project["id"], "prompt": "hold",
                                                        "operation_id": "destinations"}))["taskId"]
        task = self.service.task(read_execution(self.store, handle)["bridge_task_id"])
        first = await self.callback(task, 9211, protocol="socks5Tcp", command="x" * 8192)
        second = await self.callback(task, 9212, protocol="socks5Tcp", availableDecisions=["decline", "acceptForSession"])
        self.assertNotEqual(first["id"], second["id"])
        summary, _ = self.service.request_page()["requests"]
        self.assertTrue(summary["details_truncated"])
        self.check_notice(summary["review_warning"], protocol="socks5Tcp")
        result = await manager.get(handle, form=True)
        forms = result["inputRequests"]
        self.assertEqual(len(forms), 2)
        details = result["_meta"]["codex-local-mcp/pendingRequests"]
        keys = {entry["id"]: entry["input_key"] for entry in details}
        for form in forms.values():
            self.check_notice(form["params"]["message"].splitlines()[-2], protocol="socks5Tcp")
        key = keys[second["id"]]
        self.assertEqual(forms[key]["params"]["requestedSchema"]["properties"]["decision"]["enum"], ["decline"])
        with self.assertRaises(BridgeError):
            await manager.update(handle, {key: {"action": "accept", "content": {"decision": "accept"}}}, form=True)
        for decision in ("accept", "acceptForSession", {"applyNetworkPolicyAmendment": {}}):
            with self.assertRaises(BridgeError):
                await self.service.respond(first["id"], {"decision": decision})
        self.assertEqual(self.replies(), [])
        await manager.update(handle, {key: {"action": "accept", "content": {"decision": "decline"}}}, form=True)
        self.assertEqual(self.replies(), [{"id": 9212, "result": {"decision": "decline"}}])
        self.assertEqual(self.store.get("requests", first["id"])["status"], "pending")
        result = await self.service.respond(first["id"], {"decision": "accept"}, human=True)
        self.assertEqual(self.replies()[-1], {"id": 9211, "result": {"decision": "accept"}})
        self.assertTrue(result["receipt"]["one_shot"])
        self.assertFalse(result["receipt"]["reusable"])
        self.assertEqual(result["receipt"]["authorization_scope"], "request")
        self.assertNotIn("Docs.Example.ORG.", json.dumps(result["receipt"]))

    async def test_destination_changes_at_write_cannot_use_relay_consent(self):
        task = await self.start_task("hold")
        self.service.config = replace(self.cfg, approval_relay=True)
        backend = self.service.backend
        original = backend.respond
        for index, changed in enumerate(({"protocol": "http"}, {"host": "docs.example.org"}, None)):
            request = await self.callback(task, 9230 + index)
            identity = request["id"]
            entered = asyncio.Event()

            async def entering(*args, **kwargs):
                entered.set()
                await original(*args, **kwargs)

            with patch.object(backend, "respond", entering):
                async with backend.write_lock:
                    attempt = asyncio.create_task(self.service.respond(identity, {"decision": "accept"}))
                    await asyncio.wait_for(entered.wait(), 5)
                    self.assertFalse(self.store.db.in_transaction)
                    native = self.service.raw_requests[identity]
                    if changed:
                        native["networkApprovalContext"].update(changed)
                    else:
                        native["availableDecisions"] = ["decline"]
                with self.assertRaises(BridgeError):
                    await asyncio.wait_for(attempt, 5)
            self.assertEqual(self.store.get("requests", identity)["status"], "pending")
            self.assertEqual(len(self.replies()), index)
            await self.service.respond(identity, {"decision": "decline"})
        self.assertEqual([reply["result"] for reply in self.replies()], [{"decision": "decline"}] * 3)

    async def test_hidden_destination_is_never_accepted_or_copied_into_the_notice(self):
        task = await self.start_task("hold")
        marker = "sk-syntheticSecret123"
        request = await self.callback(task, 9240, host=marker + ".example.org")
        summary, = self.service.request_page()["requests"]
        self.assertFalse(summary["permission_summary"]["scope_verified"])
        self.assertFalse(request["permission_view"]["scope_verified"])
        form, _, _ = mcp_presentation.review_form(request)
        self.assertEqual(form["requestedSchema"]["properties"]["decision"]["enum"], ["decline", "cancel"])
        for data in (request, summary, form):
            self.assertNotIn(marker, json.dumps(data))
            self.assertIn("[REDACTED]", json.dumps(data))
        self.service.config = replace(self.cfg, approval_relay=True)
        for human in (False, True):
            with self.assertRaises(BridgeError):
                await self.service.respond(request["id"], {"decision": "accept"}, human=human)
        self.assertFalse(self.replies())
        await self.service.respond(request["id"], {"decision": "decline"})
        self.assertEqual(self.replies(), [{"id": 9240, "result": {"decision": "decline"}}])

    async def test_an_older_form_missing_the_destination_disclosure_needs_fresh_review(self):
        task = await self.start_task("hold")
        request = await self.callback(task, 9250)
        manager = ProtocolTasks(self.service)
        # Simulate the pre-disclosure form while keeping the original proposal
        # hash, generation, request ID and private operation binding unchanged.
        with patch.object(mcp_presentation, "destination_notice", return_value=None):
            previous = mcp_presentation.review_form({**request, "review_warning": None})
        with patch.object(protocol_tasks, "review_form", return_value=previous):
            issued = await manager.review_begin(request["id"], form=True, mode="prompt")
        state = issued["requestState"]
        self.assertEqual(read_execution(self.store, state)["tool_name"], "codex_review_request")
        key, = issued["inputRequests"]
        with self.assertRaises(BridgeError) as stale:
            await manager.review_answer(state, request["id"],
                {key: {"action": "accept", "content": {"decision": "accept"}}}, form=True, mode="prompt")
        self.assertEqual(stale.exception.code, "stale_request")
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")
        fresh = await manager.review_begin(request["id"], form=True, mode="prompt")
        (new_key, form), = fresh["inputRequests"].items()
        self.assertNotEqual(key, new_key)
        self.check_notice(form["params"]["message"].splitlines()[-2])
