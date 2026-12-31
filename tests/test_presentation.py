"""Pin the presentation bytes and native answers seen by both review adapters."""

import hashlib
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp import approvals, mcp, mcp_modern, mcp_presentation
from codex_local_mcp.contract import native_message_error
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.store import Store


def pending_reviews():
    accept = {"decision": "accept"}
    yield "command", {"kind": "command_approval", "params": {
        "command": "printf café", "availableDecisions": ["accept", "decline"]}}, accept
    for redacted in (False, True):
        diff = "+ [REDACTED]" if redacted else "+ café"
        yield ("redacted file" if redacted else "file"), {"kind": "file_approval", "params": {
            "proposedChanges": [{"path": "café.txt", "kind": {"type": "update"}, "diff": diff}]},
            "content_redacted": redacted, "redaction_count": int(redacted), "proposal_hash": "a" * 64,
            "review_warning": "A person must review the hidden value." if redacted else None}, accept
    yield "permissions", {"kind": "permissions", "params": {
        "permissions": {"network": {"enabled": True}}}}, accept
    yield "user input", {"kind": "user_input", "params": {"questions": [
        {"id": "choice", "header": "Format", "question": "Choose a format.", "options": [
            {"label": "Résumé", "description": "A short answer."}]},
        {"id": "note", "question": "Any details?"}]}}, {"choice": "Résumé", "note": "One page"}
    yield "elicitation", {"kind": "elicitation", "params": {"mode": "form", "requestedSchema": {
        "type": "object", "properties": {"pages": {"type": "integer"}}, "required": ["pages"]}}}, {"pages": 2}
    yield "oversized", {"kind": "command_approval", "params": {"command": "x" * 4096}}, {"decision": "decline"}


def native_parameters(request):
    live = {"threadId": "thread", "turnId": "turn", "itemId": "item", **deepcopy(request["params"])}
    if request["kind"] == "user_input":
        live["isBlocking"] = True
        for question in live["questions"]:
            question.setdefault("header", question["id"])
    elif request["kind"] == "elicitation":
        live.update(serverName="offline", message="Select pages")
    else:
        live.update(startedAtMs=0, cwd="/fixture")
    return live


# SHA-256 of the ordered JSON snapshots below, generated with mcp.py and
# ProtocolTasks from aca66d8, with the form budget set to 2048 bytes.
GOLDENS = {
    "command": "2a422b768d12ac72975636fe9c614b9c2a46242b5ea050dbd9abb12d8f20c325",
    "file": "46f335a1bef1ffdd4be264f7d255284e005110289804c01c635f40d746cd501e",
    "redacted file": "f415cc2f27d5928d0f61fe3a68cfa1480583ba707070a358d3fdc5686091deda",
    "permissions": "bc4c1c8fad83034a6db93367740c2fde04fe68f376717d5c12c3ef178e863650",
    "user input": "fc7a22785b8ba7bdcc2f151ff023c979fea026d8c8748abff2830f8ff89afba7",
    "elicitation": "8fe3ef4900342c549729427e340b8e7c60407f1fddc10b4fcaea02ae2324d1bf",
    "oversized": "068c6741b779172dbf303adbeac4f283bef8802510cfcb0d3056074521a2fec8",
}


class PresentationTest(unittest.IsolatedAsyncioTestCase):
    def test_legacy_import_paths(self):
        for name in ("INSTRUCTIONS", "review_notice", "review_form", "review_schema"):
            self.assertIs(getattr(mcp, name), getattr(mcp_presentation, name))

    async def legacy_review(self, request, content, response):
        adapter = mcp.MCP(None)
        adapter.version, adapter.capabilities = "2025-11-25", {"elicitation": {"form": {}}}

        def answer(message):
            self.assertEqual(message["method"], "elicitation/create")
            adapter.pending_ui[message["id"]].set_result({"result": {"action": "accept", "content": content}})

        adapter.write = AsyncMock(side_effect=answer)
        with patch.object(mcp, "rpc", AsyncMock(side_effect=[request, {}])) as exchange:
            result = await adapter.review(request["id"])
        if not adapter.write.await_count:
            exchange.assert_awaited_once()
            self.assertEqual(result["status"], "pending")
            return None, result["next_step"]
        sent = {"request_id": request["id"], "response": response, "review_source": "host_elicitation",
                "review_revision": request["revision"]}
        if request["kind"] == "file_approval":
            sent["proposal_hash"] = request["proposal_hash"]
        exchange.assert_awaited_with(None, "review", args=sent)
        return adapter.write.await_args.args[0]["params"], None

    async def modern_review(self, store, request, content, response):
        # The broker binds forms to live native parameters, independently
        # of the public proposal whose presentation bytes are pinned here.
        method, = [name for name, kind in approvals.REQUEST_KINDS.items() if kind == request["kind"]]
        live = native_parameters(request)
        self.assertIsNone(native_message_error({"id": 1, "method": method, "params": live}))
        raw = {**request, "generation": 1, "method": method, "params": deepcopy(live)}
        if request["kind"] != "file_approval":
            raw["proposal_hash"] = approvals.proposal_hash(raw["generation"], method, live)
        service = Mock(store=store, raw_requests={raw["id"]: live})
        service.backend.generation = raw["generation"]
        service.review_request.return_value = raw
        service.public_request.return_value = request
        service.is_denial.return_value = content == {"decision": "decline"}
        service.respond = AsyncMock(return_value={})
        tasks = ProtocolTasks(service)

        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "mcp_tasks")
            return await tasks.handle(name, args)

        adapter = mcp_modern.ModernMCP(mcp.MCP(None))
        params = {"name": "codex_prompt_human", "arguments": {"pending_request_id": request["id"]}}
        caps = {"elicitation": {"form": {}}}
        with (patch.object(mcp_modern, "ensure_broker", AsyncMock()), patch.object(mcp_modern, "rpc", exchange),
              patch.object(store, "get", return_value=raw)):
            issued = await adapter.call_tool(params, caps)
            (key, prompt), = issued["inputRequests"].items()
            record = read_execution(store, issued["requestState"])
            await adapter.call_tool({**params, "requestState": issued["requestState"],
                "inputResponses": {key: {"action": "accept", "content": content}}}, caps)
        service.respond.assert_awaited_once()
        sent = service.respond.await_args.kwargs
        self.assertEqual(sent["response"], response)
        self.assertEqual(sent["review_source"], "host_elicitation")
        if request["kind"] == "file_approval":
            self.assertEqual(sent["proposal_hash"], request["proposal_hash"])
        return prompt["params"], record["inputs"][key]["form_hash"]

    async def test_review_bytes_answers_and_bound_hashes(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = Store(Path(directory))
        self.addCleanup(store.close)
        self.enterContext(patch.object(mcp_presentation, "RESULT_BUDGET", 2048))
        for name, fields, content in pending_reviews():
            with self.subTest(name=name):
                request = {"id": "pending", "task_id": "task", "status": "pending", "revision": 1, **fields}
                schema, convert = mcp_presentation.review_schema(request)
                response = convert(content)
                legacy, fallback = await self.legacy_review(request, content, response)
                modern, form_hash = await self.modern_review(store, request, content, response)
                snapshot = [mcp_presentation.review_notice(request), schema, response, legacy, fallback, modern, form_hash]
                wire_bytes = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
                self.assertEqual(hashlib.sha256(wire_bytes).hexdigest(), GOLDENS[name])
