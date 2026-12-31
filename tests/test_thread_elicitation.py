"""Thread-scoped forms follow the observed turn without gaining turn authority."""

import asyncio
from unittest.mock import patch

from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness


ACCEPT = {"action": "accept", "content": {"answer": "Reviewed by a person"}}


class ThreadElicitationTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def start_handle(self, previous=None):
        self.manager = ProtocolTasks(self.service)
        if previous:
            tool, target = "codex_send", {"task_id": previous["id"]}
        else:
            self.service.projects("create", str(self.root / "a"))
            tool, target = "codex_start", {"workdir": str(self.root / "a")}
        result = await self.manager.create(tool, {**target, "operation_id": "hold", "prompt": "hold"})
        self.handle = result["taskId"]
        record = read_execution(self.store, self.handle)
        self.task_id, self.thread_id, self.turn_id = record["bridge_task_id"], record["thread_id"], record["turn_id"]

    async def notify(self, method, **fields):
        await self.service.on_message({"method": method, "params": {"threadId": self.thread_id, **fields}})

    async def ask(self, **extra):
        await self.service.on_message({"id": 77, "method": "mcpServer/elicitation/request", "params": {
            "threadId": self.thread_id, "serverName": "fixture", "mode": "form", "message": "Offline form",
            "requestedSchema": {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]},
            **extra}})
        request, = self.service.requests(self.task_id)
        return request["id"]

    def replies(self):
        return [f["message"] for f in self.service.backend.frames
                if f["direction"] == "outbound" and "method" not in f["message"]]

    async def assert_pending(self, request_id):
        task = self.service.get(self.task_id)
        self.assertEqual((task["turn_id"], task["status"], task["pending_requests_total"]), (self.turn_id, "waiting", 1))
        pending = await self.manager.get(self.handle, form=True)
        self.assertEqual(pending["status"], "working")
        self.assertNotIn("inputRequests", pending)
        detail, = pending["_meta"]["codex-local-mcp/pendingRequests"]
        self.assertEqual(detail["id"], request_id)
        return detail["input_key"]

    async def assert_closed(self, request_id, status="expired"):
        self.assertEqual(self.store.get("requests", request_id)["status"], status)
        self.assertNotIn(request_id, self.service.raw_requests)
        self.assertEqual(self.service.get(self.task_id)["pending_requests_total"], 0)
        with self.assertRaises(BridgeError) as stale:
            await self.service.respond(request_id, ACCEPT, human=True)
        self.assertEqual(stale.exception.code, "stale_request")

    async def test_same_turn_and_duplicate_progress_keep_the_original_input_for_denial(self):
        await self.start_handle()
        request_id = await self.ask()
        key = await self.assert_pending(request_id)
        with self.assertRaises(BridgeError) as blocked:
            await self.manager.update(self.handle, {key: ACCEPT}, form=True)
        self.assertEqual(blocked.exception.code, "human_review_required")
        for _ in range(2):
            await self.notify("item/agentMessage/delta", turnId=self.turn_id, itemId="message", delta="Working")
            self.assertEqual(await self.assert_pending(request_id), key)
        await self.notify("turn/started", turn={"id": self.turn_id, "status": "inProgress"})
        await self.service.ack_turn(self.task_id, {"turn": {"id": self.turn_id, "status": "inProgress"}})
        self.assertEqual(await self.assert_pending(request_id), key)
        self.assertEqual(self.replies(), [])
        row = self.store.get("requests", request_id)
        self.assertEqual((row["protocol_scope"], row["observed_turn_id"], row["revision"]), ("thread", self.turn_id, 1))
        self.assertNotIn("turnId", row["params"])
        self.assertNotIn("turnId", self.service.raw_requests[request_id])
        denial = {key: {"action": "accept", "content": {"decision": "decline"}}}
        await self.manager.update(self.handle, denial, form=True)
        with self.assertRaises(BridgeError):
            await self.manager.update(self.handle, denial, form=True)
        await self.assert_closed(request_id, "answered")
        self.assertEqual(self.service.get(self.task_id)["status"], "running")
        self.assertEqual((await self.manager.get(self.handle))["status"], "working")
        self.assertEqual(self.replies(), [{"id": 77, "result": {"action": "decline", "content": None}}])

    async def test_late_progress_and_completion_do_not_consume_a_newer_human_form(self):
        previous = await self.start_task()
        await self.until(previous["id"], ("completed",))
        await self.start_handle(previous)
        request_id = await self.ask(turnId=None)
        key = await self.assert_pending(request_id)
        await self.notify("item/agentMessage/delta", turnId=previous["turn_id"], itemId="late", delta="Old")
        await self.notify("turn/completed", turn={"id": previous["turn_id"], "status": "completed"})
        self.assertEqual(await self.assert_pending(request_id), key)
        args = {"pending_request_id": request_id, "response": ACCEPT}
        with self.assertRaises(BridgeError) as blocked:
            await dispatch(self.service, "codex_respond", args)
        self.assertEqual(blocked.exception.code, "human_review_required")
        self.assertEqual(self.replies(), [])
        result = await dispatch(self.service, "codex_respond", {**args, "review_source": "host_elicitation"}, human=True)
        receipt = result["receipt"]
        self.assertEqual((receipt["decision_source"], receipt["authorization_scope"]), ("host_elicitation", "request"))
        self.assertIsNone(receipt["turn_id"])
        self.assertFalse(receipt["reusable"])
        await self.assert_closed(request_id, "answered")
        self.assertEqual(self.replies(), [{"id": 77, "result": ACCEPT}])

    async def test_late_approval_cannot_block_the_current_form_or_its_answer(self):
        previous = await self.start_task()
        await self.until(previous["id"], ("completed",))
        await self.start_handle(previous)
        request_id = await self.ask()
        key = await self.assert_pending(request_id)
        await self.service.on_message({"id": 78, "method": "item/commandExecution/requestApproval", "params": {
            "threadId": self.thread_id, "turnId": previous["turn_id"], "itemId": "late", "command": "fixture"}})
        late, = [r for r in self.store.all("requests") if r["rpc_id"] == 78]
        await self.notify("item/agentMessage/delta", turnId=self.turn_id, itemId="current", delta="Working")
        await self.notify("turn/completed", turn={"id": previous["turn_id"], "status": "completed"})
        pending = await self.manager.get(self.handle, form=True)
        detail, = pending["_meta"]["codex-local-mcp/pendingRequests"]
        self.assertEqual(detail["input_key"], key)
        await self.service.respond(request_id, ACCEPT, human=True)
        self.assertEqual(self.replies(), [{"id": 77, "result": ACCEPT}])
        self.assertEqual((await self.manager.get(self.handle))["status"], "working")
        self.assertEqual(self.service.get(self.task_id)["status"], "running")
        self.assertEqual(late["status"], "expired")
        self.assertNotIn(late["id"], self.service.raw_requests)
        with self.assertRaises(BridgeError) as stale:
            await self.service.respond(late["id"], {"decision": "accept"}, human=True)
        self.assertEqual(stale.exception.code, "stale_request")
        await self.assert_closed(request_id, "answered")
        self.assertEqual(self.replies(), [{"id": 77, "result": ACCEPT}])

    async def test_terminal_turn_rejects_late_input_but_a_request_can_first_observe_a_new_turn(self):
        previous = await self.start_task()
        await self.until(previous["id"], ("completed",))
        params = {"threadId": previous["thread_id"], "itemId": "cmd", "command": "fixture"}
        for rpc_id, turn_id in ((78, previous["turn_id"]), (79, "new-turn")):
            await self.service.on_message({"id": rpc_id, "method": "item/commandExecution/requestApproval",
                                           "params": {**params, "turnId": turn_id}})
            if rpc_id == 78:
                self.assertEqual(self.service.get(previous["id"])["pending_requests_total"], 0)
                self.assertEqual(self.service.get(previous["id"])["status"], "completed")
        new, = self.service.requests(previous["id"])
        self.assertEqual(new["params"]["turnId"], "new-turn")
        self.assertEqual(self.service.get(previous["id"])["status"], "waiting")
        await self.service.respond(new["id"], {"decision": "decline"})
        self.assertEqual(self.replies(), [{"id": 79, "result": {"decision": "decline"}}])

    async def test_turn_change_while_answer_waits_for_write_expires_form_and_approval(self):
        await self.start_handle()
        request_id = await self.ask()
        key = await self.assert_pending(request_id)
        await self.service.on_message({"id": 78, "method": "item/commandExecution/requestApproval", "params": {
            "threadId": self.thread_id, "turnId": self.turn_id, "itemId": "cmd", "command": "fixture"}})
        approval_id, = [r["id"] for r in self.service.requests(self.task_id) if r["kind"] == "command_approval"]
        self.assertEqual(self.store.get("requests", request_id)["status"], "pending")
        backend = self.service.backend
        entered, respond = asyncio.Event(), backend.respond

        async def entering(*args, **kwargs):
            entered.set()
            await respond(*args, **kwargs)

        with patch.object(backend, "respond", entering):
            async with backend.write_lock:
                answer = asyncio.create_task(self.service.respond(request_id, ACCEPT, human=True))
                await asyncio.wait_for(entered.wait(), 5)
                await self.notify("item/agentMessage/delta", turnId=self.turn_id, itemId="in-flight", delta="Working")
                self.assertEqual(self.store.get("requests", request_id)["status"], "answering")
                await self.notify("turn/started", turn={"id": "next", "status": "inProgress"})
            with self.assertRaises(BridgeError):
                await answer
        self.assertEqual(self.service.get(self.task_id)["turn_id"], "next")
        await self.assert_closed(request_id)
        await self.assert_closed(approval_id)
        with self.assertRaises(BridgeError):
            await self.manager.update(self.handle, {key: {"action": "accept", "content": {"decision": "decline"}}}, form=True)
        self.assertEqual(self.replies(), [])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM decision_receipts").fetchone()[0], 0)

    async def test_completion_disconnect_and_resolution_close_only_live_requests(self):
        await self.start_handle()
        resolved = await self.ask()
        await self.notify("serverRequest/resolved", requestId=77)
        await self.assert_closed(resolved, "resolved")
        self.assertEqual(self.service.get(self.task_id)["status"], "running")
        completed = await self.ask()
        await self.notify("turn/completed", turn={"id": self.turn_id, "status": "completed"})
        await self.assert_closed(completed)
        self.assertEqual((await self.manager.get(self.handle))["status"], "completed")
        await self.notify("turn/started", turn={"id": "next", "status": "inProgress"})
        disconnected = await self.ask()
        await self.service.backend.close()
        await self.service.on_exit("offline disconnect")
        await self.assert_closed(disconnected)
        self.assertEqual(self.service.get(self.task_id)["status"], "needs_resume")
        self.assertEqual(self.replies(), [])

    async def test_recovered_change_expires_only_after_a_committed_transition(self):
        await self.start_handle()
        request_id = await self.ask()
        revision = self.store.task_head(self.task_id)["revision"]
        turn = {"id": "restored", "status": "inProgress"}
        with self.assertRaisesRegex(RuntimeError, "roll back"), self.store.transaction():
            self.service.lifecycle.recover(self.task_id, turn, True, expected_revision=revision)
            raise RuntimeError("roll back")
        await self.assert_pending(request_id)
        self.assertIn(request_id, self.service.raw_requests)
        self.service.lifecycle.recover(self.task_id, turn, True, expected_revision=revision)
        await self.assert_closed(request_id)
        self.assertEqual(self.replies(), [])
