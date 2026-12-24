"""Native request replies, durable decisions, and their order in the event journal."""

import hashlib
import json
from unittest.mock import ANY, patch

from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness


UNSUPPORTED = {"error": {"code": -32601, "message": "Unsupported or unowned request; no permission granted"}}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class NativeRequestIntakeTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def start_request(self, prompt, **params):
        backend = self.service.backend
        receive = backend.on_message

        async def receive_fixture(message):
            if "id" in message:
                message = {**message, "params": {**message["params"], **params}}
                self.native_request = message
            await receive(message)

        with patch.object(backend, "on_message", receive_fixture):
            task = await self.start_task(prompt)
            return await self.until(task["id"], ("waiting", "completed"))

    async def finish(self, task, reply, *intake_events, receipt=None):
        await self.until(task["id"], ("completed",))
        rpc_id = self.native_request["id"]
        replies = [f["message"] for f in self.service.backend.frames
                   if f["direction"] == "outbound" and "method" not in f["message"]]
        self.assertEqual(replies, [{"id": rpc_id, **reply}])
        self.assertEqual(self.service.raw_requests, {})
        permissions = await dispatch(self.service, "codex_get", {"task_id": task["id"], "view": "permissions"})
        self.assertEqual(permissions["decision_receipts"], [receipt] if receipt else [])
        if receipt is None:
            self.assertEqual(self.store.all("requests"), [])

        # The fixture emits this delta just before asking and completes its first item after resolution.
        events = (await dispatch(self.service, "codex_events", {}))["events"]
        kinds = [e["kind"] for e in events]
        intake = events[kinds.index("item/agentMessage/delta") + 1:kinds.index("item/completed")]
        self.assertEqual([e["kind"] for e in intake], [*intake_events, "serverRequest/resolved"])
        self.assertEqual(intake[-1]["data"], {"threadId": task["thread_id"], "requestId": rpc_id})
        return {e["kind"]: e for e in intake}

    def pending_row(self, task, kind, params, proposal_hash, **extra):
        row, = self.store.all("requests")
        request_id = task["pending_requests"][0]["id"]
        self.assertEqual(row, {
            "id": request_id, "task_id": task["id"], "root_task_id": task["id"], "parent_task_id": None,
            "method": self.native_request["method"], "kind": kind, "params": params, "rpc_id": self.native_request["id"],
            "generation": self.service.backend.generation, "session_revision": 0,
            "status": "pending", "created_at": ANY, "revision": 1,
            "blocking": True, "requires_human": kind == "file_approval", "proposal_revision": 1, "proposal_hash": proposal_hash,
            "content_redacted": False, "redaction_count": 0, "person_review_required": False, "review_warning": None, **extra,
        })
        self.assertEqual(self.service.raw_requests, {request_id: params})
        return row

    async def answer(self, task, row, response, native_result, *preceding_events, human=False):
        args = {"request_id": row["id"], "response": response}
        if row["kind"] == "file_approval":
            args["proposal_hash"] = row["proposal_hash"]
        sent = await dispatch(self.service, "codex_respond", args, human=human)
        receipt = sent["receipt"]
        self.assertEqual(receipt, {
            "request_id": row["id"], "pending_request_id": row["id"], "request_id_kind": "pending_request",
            "task_id": task["id"], "kind": row["kind"], "generation": row["generation"], "thread_id": task["thread_id"],
            "turn_id": task["turn_id"], "item_id": row["params"].get("itemId"), "proposal_revision": 1,
            "proposal_hash": row["proposal_hash"], "proposal_known": True, "decision": response.get("decision", "answer"),
            "decision_source": "human" if human else "main_agent", "delivery": "sent", "authorization_scope": "request",
            "content_redacted": False, "redaction_count": 0, "receipt_id": ANY, "decided_at": ANY,
            "one_shot": True, "reusable": False,
        })
        events = await self.finish(task, {"result": native_result}, *preceding_events, "bridge/request",
                                   "bridge/response_sent", receipt=receipt)
        self.assertEqual(events["bridge/request"]["data"]["id"], row["id"])
        self.assertEqual(events["bridge/response_sent"]["data"]["receipt_id"], receipt["receipt_id"])
        self.assertEqual(self.store.all("requests"), [{**row, "status": "answered", "revision": 3}])

    async def test_unowned_request(self):
        task = await self.start_request("parent", threadId="unowned-thread")
        events = await self.finish(task, UNSUPPORTED, "bridge/child_not_adopted", "bridge/request_rejected")
        rejected = events["bridge/request_rejected"]
        self.assertEqual((rejected["task_id"], rejected["data"]), (None, {"method": "item/tool/call"}))

    async def test_unsupported_method(self):
        task = await self.start_request("unknown")
        events = await self.finish(task, UNSUPPORTED, "bridge/request_rejected")
        rejected = events["bridge/request_rejected"]
        self.assertEqual((rejected["task_id"], rejected["data"]), (task["id"], {"method": "future/unknownApproval"}))

    async def test_file_approval_binds_the_native_item(self):
        task = await self.start_request("file_approval", proposedChanges=[
            {"path": "different.txt", "kind": {"type": "add"}, "diff": "+ supplied with request"}])
        changes = [{"path": "source.txt", "kind": {"type": "update", "move_path": "destination.txt"}, "diff": "+ fixture"}]
        proposal_hash = digest({"generation": self.service.backend.generation, "thread_id": task["thread_id"],
            "turn_id": task["turn_id"], "item_id": "patch", "cwd": task["project"], "changes": changes})
        row = self.pending_row(task, "file_approval", {**self.native_request["params"], "proposedChanges": changes}, proposal_hash,
            permission_summary={"scope": "request", "scope_verified": True, "sources": 1, "destinations": 1,
                                "filesystem": 0, "network_requested": False, "session_grant": False})
        await self.answer(task, row, {"decision": "accept"}, {"decision": "accept"}, "item/started", human=True)

    async def test_ask_parent(self):
        task = await self.start_request("parent")
        params = self.native_request["params"]
        row = self.pending_row(task, "parent_question", params, digest([self.service.backend.generation, "item/tool/call", params]))
        await self.answer(task, row, {"text": "Run the unit tests"},
                          {"success": True, "contentItems": [{"type": "inputText", "text": "Run the unit tests"}]})

    async def test_unknown_bridge_tool(self):
        task = await self.start_request("parent", tool="unknown_tool")
        await self.finish(task, {"result": {"success": False, "contentItems": [{"type": "inputText", "text": "Unknown bridge tool"}]}})

    async def test_rejected_typed_question(self):
        task = await self.start_request("parent", arguments={"question": "Which test?", "envelope": {
            "version": 1, "id": "choose-test", "options": [{"id": "a", "label": "First"}, {"id": "a", "label": "Second"}]}})
        error = {"code": "invalid_arguments", "message": "Decision option ids must be unique", "retryable": False,
                 "uncertain": False, "next_steps": ["Correct the arguments before calling again"], "ids": {}}
        events = await self.finish(task, {"result": {"success": False, "contentItems": [{"type": "inputText", "text": json.dumps(error)}]}},
                                   "bridge/decision_rejected")
        rejected = events["bridge/decision_rejected"]
        self.assertEqual((rejected["task_id"], rejected["data"]), (task["id"], {"code": "invalid_arguments", "turnId": task["turn_id"]}))
