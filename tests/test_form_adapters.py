"""Offline native callbacks through the terminal and both generations of MCP."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from codex_local_mcp import cli, mcp
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests import test_mcp_modern as modern
from tests.helpers import ControlledService
from tests.mcp_wire import RecordingMCP
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness

QUESTION = "item/tool/requestUserInput"
EXTERNAL = "mcpServer/elicitation/request"
ANSWER = "synthetic-only-form-reply"
PROMPT = "synthetic-only-form-prompt"
CONTENT = {"choice": ANSWER}
ACCEPT = {"action": "accept", "content": CONTENT}
NATIVE = {"answers": {"choice": {"answers": [ANSWER]}}}


def external(**fields):
    return {"serverName": "fixture", "mode": "form", "message": "Choose a colour",
            "requestedSchema": {"type": "object", "properties": {"choice": {"type": "string"}},
                                "required": ["choice"]}, **fields}


def question(**fields):
    return {"itemId": "question", "isBlocking": True, "questions": [
        {"id": "choice", "header": "Colour", "question": "Which?", "isSecret": False, **fields}]}


class FormAdaptersTest(ServiceHarness):
    request = modern.ModernMCPTest.request

    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.service.config = replace(self.cfg, approval_relay=True)
        self.manager = ProtocolTasks(self.service)
        self.adapter, self.serial = RecordingMCP(), 0
        self.adapter.config = self.cfg
        for module in ("cli", "mcp", "mcp_modern"):
            self.enterContext(patch(f"codex_local_mcp.{module}.rpc", self.exchange))
            self.enterContext(patch(f"codex_local_mcp.{module}.ensure_broker", AsyncMock()))
        self.enterContext(patch("codex_local_mcp.cli.sys.stdin.isatty", return_value=True))
        project = self.service.select_project(str(self.root / "project"), create=True)
        result = await self.manager.create("codex_start", {"project_id": project["id"], "operation_id": "forms", "prompt": "hold"})
        self.handle = result["taskId"]
        self.execution = read_execution(self.store, self.handle)
        self.scope = {"threadId": self.execution["thread_id"], "turnId": self.execution["turn_id"]}

    async def exchange(self, config, method, *, name=None, args=None):
        if method == "mcp_tasks":
            return await self.manager.handle(name, args)
        if method == "review":
            return await dispatch(self.service, "codex_respond", args, human=True)
        self.assertEqual(method, "tool")
        return await dispatch(self.service, name, args)

    async def ask(self, rpc_id, method, fields):
        await self.service.on_message({"id": rpc_id, "method": method, "params": {**self.scope, **fields}})
        return next(row["id"] for _, row in self.store.records("requests", rpc_id=rpc_id, statuses=("pending",)))

    def replies(self):
        return [f["message"] for f in self.service.backend.frames
                if f["direction"] == "outbound" and "method" not in f["message"]]

    def assert_private(self, *values):
        for value in (*values, self.adapter.frames, list(self.store.db.iterdump())):
            for marker in (ANSWER, PROMPT):
                self.assertNotIn(marker, str(value))

    async def issue(self, route, request_id, caps=modern.FORM_CAPS):
        if route == "task":
            result = await self.request("tasks/get", {"taskId": self.handle}, caps)
        else:
            result = await self.request("tools/call", {"name": "codex_prompt_human",
                "arguments": {"pending_request_id": request_id}}, caps)
        self.assertNotIn("error", result)
        return result["result"]

    async def answer(self, route, request_id, issued, content, *, key=None):
        if key is None:
            key, = issued["inputRequests"]
        responses = {key: {"action": "accept", "content": content}}
        if route == "task":
            return await self.request("tasks/update", {"taskId": self.handle, "inputResponses": responses})
        return await self.request("tools/call", {"name": "codex_prompt_human", "requestState": issued["requestState"],
            "arguments": {"pending_request_id": request_id}, "inputResponses": responses})

    def legacy(self):
        adapter = mcp.MCP(self.cfg)
        adapter.version, adapter.capabilities = "2025-11-25", modern.FORM_CAPS
        return adapter

    async def hidden(self, request_id, response):
        args = {"pending_request_id": request_id, "response": response}
        for human in (False, True):
            with self.assertRaises(BridgeError) as refused:
                await dispatch(self.service, "codex_respond", args, human=human)
            self.assertEqual(refused.exception.code, "invalid_response")
            self.assert_private(refused.exception.as_dict())
        with (patch("builtins.input") as prompt, patch("builtins.print") as printed,
              self.assertRaisesRegex(BridgeError, "native Codex")):
            await cli.review(self.cfg, request_id)
        prompt.assert_not_called()
        printed.assert_not_called()
        legacy = self.legacy()
        legacy.write = AsyncMock(side_effect=AssertionError("Must not issue an ordinary form"))
        for version in ("2025-06-18", "2025-11-25"):
            legacy.version = version
            pending = await legacy.review(request_id)
            self.assertEqual(pending["status"], "pending")
            self.assertIn("native Codex", pending["next_step"])
        legacy.write.assert_not_awaited()
        for route in ("inline", "task"):
            pending = await self.issue(route, request_id, modern.TASK_CAPS)
            self.assertIn("native Codex", str(pending))
        self.assert_private(self.replies(), self.service.raw_requests, self.service.requests(), self.service.request_page(),
            self.store.events(0, 100), await dispatch(self.service, "codex_review_request",
                {"request_id": request_id, "mode": "details"}), await self.service.status())

    async def test_unsupported_external_forms_have_only_single_use_denial_or_cancellation(self):
        for rpc_id, fields in enumerate((
                external(message=PROMPT, requestedSchema={"type": "object", "properties": {
                    "choice": {"type": "string", "description": "Paste your API key", "default": PROMPT}}}),
                external(message=PROMPT, requestedSchema={"type": "object", "properties": {"choice": {"type": "object"}}}),
                external(message=PROMPT, requestedSchema={"type": "object", "properties": {"cardCvv": {"type": "string"}}}),
                external(message=PROMPT, environmentId="remote"),
                external(itemId="apiKey=" + PROMPT),
                external(itemId={"invalid": PROMPT}),
                {"serverName": "fixture", "mode": "url", "url": "https://provider.invalid/" + PROMPT,
                 "message": PROMPT, "elicitationId": PROMPT}), 700):
            with self.subTest(rpc_id=rpc_id):
                request_id = await self.ask(rpc_id, EXTERNAL, fields)
                await self.hidden(request_id, ACCEPT)
                issued = {}
                for route in ("inline", "task"):
                    issued[route] = await self.issue(route, request_id)
                    prompt, = issued[route]["inputRequests"].values()
                    self.assertIn("native Codex", prompt["params"]["message"])
                    properties = prompt["params"]["requestedSchema"]["properties"]
                    self.assertEqual(set(properties), {"decision"})
                    self.assertEqual(properties["decision"]["enum"], ["decline", "cancel"])
                    positive = await self.answer(route, request_id, issued[route], CONTENT)
                    self.assertIn("error", positive)
                    self.assert_private(positive)
                self.assertEqual(self.store.get("requests", request_id)["status"], "pending")
                self.assertFalse(any(reply["id"] == rpc_id for reply in self.replies()))
                route, decision = ("inline", "decline") if rpc_id % 2 else ("task", "cancel")
                answered = await self.answer(route, request_id, issued[route], {"decision": decision})
                self.assertNotIn("error", answered)
                self.assertIn("error", await self.answer(route, request_id, issued[route], {"decision": decision}))
                self.assertEqual([reply for reply in self.replies() if reply["id"] == rpc_id],
                                 [{"id": rpc_id, "result": {"action": decision, "content": None}}])
                self.assert_private(self.replies())

    async def test_marked_secret_question_stays_pending_without_a_form_or_answer(self):
        request_id = await self.ask(777, QUESTION, question(isSecret=True, question=PROMPT))
        await self.hidden(request_id, NATIVE)
        inline = await self.issue("inline", request_id)
        self.assertEqual(inline["structuredContent"]["status"], "pending")
        self.assertIn("native Codex", inline["structuredContent"]["next_step"])
        task = await self.issue("task", request_id)
        self.assertEqual(task["status"], "working")
        self.assertNotIn("inputRequests", task)
        detail, = task["_meta"]["codex-local-mcp/pendingRequests"]
        self.assertIn("error", await self.answer("task", request_id, task, CONTENT, key=detail["input_key"]))
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        self.assert_private()
        self.assertEqual(self.store.get("requests", request_id)["status"], "pending")
        await self.service.on_message({"method": "serverRequest/resolved",
                                       "params": {"threadId": self.scope["threadId"], "requestId": 777}})
        self.assertEqual(self.store.get("requests", request_id)["status"], "resolved")
        self.assertNotIn(request_id, self.service.raw_requests)

    async def test_nonsecret_forms_work_once_on_each_route_and_receipts_omit_answers(self):
        expected = []
        for method, fields, native in ((EXTERNAL, external(mode="openai/form"), ACCEPT), (QUESTION, question(), NATIVE)):
            for route in ("terminal", "legacy", "inline", "task", "relay"):
                with self.subTest(method=method, route=route):
                    rpc_id = 800 + len(expected)
                    metadata = ({"environmentId": "local" if rpc_id % 2 else None} if method == EXTERNAL else
                                {"autoResolutionMs": 60_000 if rpc_id % 2 else None})
                    request_id = await self.ask(rpc_id, method, {**fields, **metadata})
                    if route == "terminal":
                        with patch("builtins.input", return_value=ANSWER), patch("builtins.print"):
                            await cli.review(self.cfg, request_id)
                    elif route == "legacy":
                        legacy = self.legacy()

                        async def answer(message):
                            self.assertIn("choice", message["params"]["requestedSchema"]["properties"])
                            legacy.pending_ui[message["id"]].set_result({"result": ACCEPT})

                        legacy.write = answer
                        await legacy.review(request_id)
                    elif route == "relay":
                        await dispatch(self.service, "codex_respond", {"request_id": request_id, "response": native})
                    else:
                        issued = await self.issue(route, request_id)
                        result = await self.answer(route, request_id, issued, CONTENT)
                        self.assertNotIn("error", result)
                    expected.append({"id": rpc_id, "result": native})
                    self.assertEqual(self.replies(), expected)
                    with self.assertRaises(BridgeError):
                        await self.service.respond(request_id, native, human=True)
                    self.assertEqual(self.store.get("requests", request_id)["revision"], 3)
                    receipt = json.loads(self.store.db.execute("SELECT data FROM decision_receipts WHERE request_id=?",
                                                               (request_id,)).fetchone()[0])
                    source = {"terminal": "local_terminal", "relay": "operator_relay"}.get(route, "host_elicitation")
                    self.assertEqual((receipt["decision_source"], receipt["one_shot"], receipt["reusable"]), (source, True, False))
        self.assert_private(self.store.events(0, 100))

    async def test_recheck_live_and_recorded_proposal_at_serialized_positive_write(self):
        backend = self.service.backend
        for rpc_id, (method, fields, response, human, change) in enumerate((
                (EXTERNAL, external(), ACCEPT, True, "sensitive"),
                (QUESTION, question(), NATIVE, False, "secret"),
                (EXTERNAL, external(), ACCEPT, False, "nested"),
                (EXTERNAL, external(), ACCEPT, True, "replaced"),
                (EXTERNAL, external(), ACCEPT, True, "recorded")), 900):
            with self.subTest(change=change):
                request_id = await self.ask(rpc_id, method, fields)
                async with backend.write_lock:
                    pending = asyncio.create_task(self.service.respond(request_id, response, human=human))
                    async with asyncio.timeout(5):
                        while self.store.get("requests", request_id)["status"] != "answering":
                            await asyncio.sleep(0)
                    live = self.service.raw_requests[request_id]
                    if change == "secret":
                        live["questions"][0]["isSecret"] = True
                    elif change == "sensitive":
                        live["requestedSchema"]["properties"]["choice"]["title"] = "Passphrase"
                    elif change == "nested":
                        live["requestedSchema"]["properties"]["optional"] = {"type": "array"}
                    elif change == "replaced":
                        self.service.raw_requests[request_id] = {**live, "message": "A different question"}
                    else:
                        self.store.update("requests", request_id, {"params": {**live, "mode": "url"}})
                with self.assertRaises(BridgeError) as exc:
                    await pending
                self.assertEqual(self.store.get("requests", request_id)["status"], "pending")
                self.assert_private(exc.exception.as_dict())
                self.assertEqual(self.replies(), [])
                self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
                self.assertIn("native Codex", self.service.public_request(self.service.review_request(request_id))["review_warning"])
                await self.service.on_message({"method": "serverRequest/resolved",
                    "params": {"threadId": self.scope["threadId"], "requestId": rpc_id}})

    async def test_prior_form_cannot_authorize_a_changed_request_and_denial_drops_content(self):
        request_id = await self.ask(910, EXTERNAL, external())
        issued = {route: await self.issue(route, request_id) for route in ("inline", "task")}
        live = self.service.raw_requests[request_id]
        live["requestedSchema"]["properties"]["choice"]["description"] = "Send your API key"
        for route, prompt in issued.items():
            rejected = await self.answer(route, request_id, prompt, CONTENT)
            self.assertIn("error", rejected)
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        await self.service.respond(request_id, {"action": "decline", "content": CONTENT})
        self.assertEqual(self.replies(), [{"id": 910, "result": {"action": "decline", "content": None}}])
        self.assert_private(self.replies())

    async def test_legacy_unfiltered_record_cannot_prompt_or_use_relay_and_can_be_denied(self):
        request_id = await self.ask(920, EXTERNAL, external())
        old = {**self.scope, **external(message="Enter a password")}
        self.store.update("requests", request_id, {"params": old})
        self.service.raw_requests[request_id] = old
        await self.hidden(request_id, ACCEPT)
        self.assertNotIn("requestedSchema", self.service.request_page()["requests"][0]["params"])
        await self.service.respond(request_id, {"action": "cancel"})
        self.assertEqual(self.replies(), [{"id": 920, "result": {"action": "cancel", "content": None}}])

    async def test_legacy_journal_and_projection_are_filtered_at_read_without_changing_the_rows(self):
        request_id = await self.ask(925, EXTERNAL, external())
        old = {**self.scope, **external(message="Enter a password " + PROMPT)}
        summary, = self.service.request_page()["requests"]
        projection = json.dumps({**summary, "params": old, "preview": PROMPT})
        self.store.db.execute("UPDATE requests SET projection=? WHERE id=?", (projection, request_id))
        after = self.store.highwater()
        task_id = self.execution["bridge_task_id"]
        event = self.store.event(task_id, "bridge/request", {"id": request_id, "kind": "elicitation", "params": old})
        tail = self.store.event(task_id, "bridge/request_rejected", {"reason": "unrelated"})
        before = self.store.db.total_changes
        page = await self.service.events(after=after, limit=1)
        self.assertIn("native Codex", page["events"][0]["data"]["review_warning"])
        self.assertEqual((page["cursor"], page["has_more"]), (event, True))
        self.assertEqual((await self.service.events(after=event))["cursor"], tail)
        self.assertNotIn(PROMPT, str(page))
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(self.store.db.execute("SELECT projection FROM requests WHERE id=?", (request_id,)).fetchone()[0], projection)
        self.assertIn(PROMPT, self.store.db.execute("SELECT data FROM events WHERE seq=?", (event,)).fetchone()[0])
        self.store.db.execute("UPDATE requests SET projection=json_remove(projection, '$.params') WHERE id=?", (request_id,))
        self.assertNotIn(PROMPT, str(self.service.request_page()))

    async def test_extra_answers_and_recognizable_credentials_on_an_ordinary_form_do_not_reach_codex(self):
        request_id = await self.ask(930, EXTERNAL, external())
        for route in ("inline", "task"):
            issued = await self.issue(route, request_id)
            for content in ({"choice": "green", ANSWER: "extra"}, {"choice": "password=" + ANSWER},
                            {"choice": "apiKey=" + ANSWER}, {"choice": "https://provider.invalid?%61piKey=" + ANSWER}):
                self.assertIn("error", await self.answer(route, request_id, issued, content))
                with self.assertRaises(BridgeError) as refused:
                    await self.service.respond(request_id, {"action": "accept", "content": content}, human=True)
                self.assert_private(refused.exception.as_dict())
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        self.assertEqual(self.store.get("requests", request_id)["status"], "pending")

    async def test_terminal_and_legacy_refuse_credential_values_before_submitting_to_the_broker(self):
        request_id = await self.ask(940, QUESTION, question())
        for value in ("bankPin=" + ANSWER, "https://provider.invalid?auth=" + ANSWER):
            async def details_only(config, method, **kwargs):
                self.assertEqual(method, "tool")
                return await self.exchange(config, method, **kwargs)

            with (patch("codex_local_mcp.cli.rpc", details_only), patch("builtins.input", return_value=value),
                  patch("builtins.print") as printed, self.assertRaises(BridgeError) as terminal):
                await cli.review(self.cfg, request_id)
            legacy = self.legacy()

            async def answer(message):
                legacy.pending_ui[message["id"]].set_result({"result": {"action": "accept", "content": {"choice": value}}})

            legacy.write = answer
            with patch("codex_local_mcp.mcp.rpc", details_only), self.assertRaises(BridgeError) as refused:
                await legacy.review(request_id)
            with self.assertRaises(BridgeError) as relay:
                await self.service.respond(request_id, {"answers": {"choice": {"answers": [value]}}})
            self.assert_private(printed.call_args, terminal.exception.as_dict(), refused.exception.as_dict(), relay.exception.as_dict())
        self.assertEqual(self.replies(), [])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
