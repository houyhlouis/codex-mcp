"""Native reply correlation, method contracts and fail-closed operation effects."""

import asyncio
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp.backend import AppServer, NativeCompatibilityError, OptionalCapabilityUnavailable, RpcError
from codex_local_mcp.contract import NATIVE_METHODS
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_backend_backpressure import MemoryProcess, encoded
from tests.test_native_deadlines import rpc_clock
from tests.test_service import ServiceHarness


EMPTY_RESULTS = {
    "thread/archive", "thread/delete", "thread/name/set", "thread/settings/update",
    "thread/queue/reorder", "thread/compact/start", "thread/backgroundTerminals/clean",
    "turn/interrupt", "thread/goal/get",
}


class NativeReplyTest(unittest.IsolatedAsyncioTestCase):
    def backend(self):
        backend = AppServer(None, AsyncMock(), AsyncMock())
        backend.process = MemoryProcess()
        backend.reader_task = asyncio.create_task(backend._read())
        backend.on_invalid_reply = Mock()
        self.addAsyncCleanup(backend.close)
        return backend

    async def request(self, backend, method, params=None):
        call = asyncio.create_task(backend.call(method, params or {"threadId": "affected"}, timeout=5))
        frame = await asyncio.wait_for(backend.process.stdin.requests.get(), 5)
        self.assertEqual(method, frame["method"])
        return call, frame["id"]

    async def reply(self, backend, method, payload, params=None):
        call, identifier = await self.request(backend, method, params)
        backend.process.stdout.feed_data(encoded({"id": identifier, **payload}))
        try:
            return await asyncio.wait_for(call, 5)
        finally:
            self.assertNotIn(identifier, backend.pending)
            self.assertNotIn(identifier, backend._requests)

    async def test_exactly_one_member_and_well_formed_native_refusal(self):
        backend = self.backend()
        refusal = {"code": -32601, "message": "Unsupported method"}
        for malformed in ({}, {"result": {}, "error": refusal}, {"error": None}, {"error": []},
                          {"error": {"code": True, "message": "Unsupported method"}},
                          {"error": {"code": 1.0, "message": "Unsupported method"}},
                          {"error": {"code": 2**63, "message": ""}}, {"error": {"message": "not supported"}},
                          {"error": {"code": -32601}}, {"error": {**refusal, "message": ["unsupported"]}},
                          {"result": None}, {"result": []}, {"result": {}, "method": "thread/closed"},
                          {"result": {}, "params": {"threadId": "other"}}, {"result": {}, "jsonrpc": "1.0"}):
            with self.subTest(reply=malformed), self.assertRaises(NativeCompatibilityError) as fault:
                await self.reply(backend, "thread/archive", malformed)
            self.assertTrue(fault.exception.uncertain)
            self.assertFalse(fault.exception.retryable)
            self.assertFalse(backend.unavailable_methods)
            self.assertTrue(backend.alive)
            self.assertEqual(backend.on_invalid_reply.call_args.args[:2], ("thread/archive", "affected"))
        with self.assertRaises(OptionalCapabilityUnavailable) as unavailable:
            await self.reply(backend, "thread/archive", {"error": refusal})
        self.assertFalse(unavailable.exception.uncertain)
        self.assertEqual(backend.unavailable_methods, {"thread/archive"})
        with self.assertRaises(RpcError) as rejected:
            await self.reply(backend, "turn/start", {"error": {**refusal, "data": {"password": "never echo"}}})
        self.assertFalse(rejected.exception.uncertain)
        self.assertNotIn("never echo", str(rejected.exception))
        self.assertTrue(backend.alive)

    async def test_wrong_id_never_aliases_a_pending_integer(self):
        for value in (True, False, 1.0, "1", None, [], {}, 0, -1, 2**63):
            with self.subTest(value=value):
                backend = self.backend()
                call, identifier = await self.request(backend, "turn/interrupt")
                self.assertEqual(identifier, 1)
                backend.process.stdout.feed_data(encoded({"id": value, "result": {}}))
                with self.assertRaises(BridgeError) as caught:
                    await asyncio.wait_for(call, 5)
                self.assertEqual(caught.exception.code, "native_protocol_incompatible")
                self.assertTrue(caught.exception.uncertain)
                self.assertFalse(backend.alive)
                self.assertFalse(backend.pending)
                backend.on_invalid_reply.assert_not_called()
                backend.on_exit.assert_awaited_once()

    async def test_ambiguous_json_and_missing_identity_cannot_report_success(self):
        for raw in (b'{"id":2,"id":1,"result":{}}', b'{"id":1,"result":false,"result":{}}',
                    b'{"id":1,"result":{"field":NaN}}', b'{"result":{}}'):
            with self.subTest(raw=raw):
                backend = self.backend()
                call, _ = await self.request(backend, "turn/interrupt")
                backend.process.stdout.feed_data(raw + b"\n")
                with self.assertRaises(BridgeError) as caught:
                    await asyncio.wait_for(call, 5)
                self.assertEqual(caught.exception.code, "native_protocol_incompatible")
                self.assertTrue(caught.exception.uncertain)
                self.assertFalse(backend.alive)

    async def test_retired_missing_and_unknown_integer_replies_do_not_resolve_another_call(self):
        backend = self.backend()
        with rpc_clock() as advance:
            caller, old = await self.request(backend, "thread/archive")
            advance(6)
            with self.assertRaises(BridgeError) as fault:
                await asyncio.wait_for(caller, 5)
        self.assertEqual(fault.exception.code, "native_timeout")
        self.assertTrue(fault.exception.uncertain)
        self.assertFalse(backend.pending)
        waiting, current = await self.request(backend, "thread/archive")
        concurrent, other = await self.request(backend, "thread/archive", {"threadId": "other"})
        backend.process.stdout.feed_data(b"".join(encoded(frame) for frame in (
            {"id": old, "error": {"code": -32601, "message": "unsupported"}},
            {"id": current + 100, "result": {}}, {"id": old}, {"id": current},
            {"id": current, "result": {}}, {"id": other, "result": {"future": True}})))
        with self.assertRaises(NativeCompatibilityError):
            await asyncio.wait_for(waiting, 5)
        self.assertEqual(await asyncio.wait_for(concurrent, 5), {"future": True})
        self.assertFalse(backend.pending)
        self.assertFalse(backend.unavailable_methods)
        backend.on_invalid_reply.assert_called_once()
        self.assertEqual(backend.on_invalid_reply.call_args.args[:2], ("thread/archive", "affected"))

    async def test_server_request_with_same_number_is_not_an_acknowledgement(self):
        backend = self.backend()
        call, identifier = await self.request(backend, "turn/interrupt")
        request = {"id": identifier, "method": "item/commandExecution/requestApproval", "params": {}}
        backend.process.stdout.feed_data(encoded(request))
        self.assertEqual(await asyncio.wait_for(backend.events.get(), 5), request)
        self.assertFalse(call.done())
        backend.process.stdout.feed_data(encoded({"id": identifier, "result": {}}))
        self.assertEqual(await asyncio.wait_for(call, 5), {})

    async def test_old_generation_malformed_reply_cannot_quarantine_a_new_owner(self):
        backend = self.backend()
        call, identifier = await self.request(backend, "turn/interrupt")
        backend.generation += 1
        backend.process.stdout.feed_data(encoded({"id": identifier}))
        with self.assertRaises(BridgeError) as fault:
            await asyncio.wait_for(call, 5)
        self.assertEqual(fault.exception.code, "transport_unavailable")
        self.assertTrue(fault.exception.uncertain)
        backend.on_invalid_reply.assert_not_called()
        self.assertTrue(backend.alive)
        self.assertFalse(backend.pending)

    async def test_early_matching_reply_cannot_authorize_a_queued_write(self):
        backend = self.backend()
        async with backend.write_lock:
            call = asyncio.create_task(backend.call("turn/interrupt", {"threadId": "queued"}, timeout=5))
            await asyncio.sleep(0)
            identifier, = backend.pending
            backend.process.stdout.feed_data(encoded({"id": identifier, "result": {}}))
            await asyncio.wait_for(asyncio.shield(backend.pending[identifier]), 5)
        with self.assertRaises(NativeCompatibilityError):
            await asyncio.wait_for(call, 5)
        self.assertTrue(backend.process.stdin.requests.empty())
        self.assertFalse(backend.pending)

    async def test_explicit_empty_object_only_where_permitted(self):
        backend = self.backend()
        scope = {"threadId": "affected", "turnId": "turn"}
        targeted = {"thread/items/read": {**scope, "itemIds": ["item"]},
                    "thread/images/read": {**scope, "itemId": "item", "index": 0},
                    "thread/metadata/list": scope}
        for method in NATIVE_METHODS:
            with self.subTest(method=method):
                if method in EMPTY_RESULTS:
                    self.assertEqual(await self.reply(backend, method, {"result": {}}), {})
                else:
                    with self.assertRaises(NativeCompatibilityError):
                        await self.reply(backend, method, {"result": {}}, targeted.get(method))
        self.assertTrue(backend.alive)

    async def test_unscoped_history_never_writes_and_a_rejected_field_does_not_disable_a_method(self):
        backend = self.backend()
        scope = {"threadId": "affected", "turnId": "turn"}
        for method in ("thread/items/read", "thread/images/read", "thread/metadata/list"):
            with self.subTest(method=method), self.assertRaises(BridgeError) as caught:
                await backend.call(method, {"threadId": "affected"})
            self.assertEqual(caught.exception.code, "invalid_arguments")
            self.assertTrue(backend.process.stdin.requests.empty())
            self.assertFalse(backend.pending)
        params = {**scope, "itemIds": ["item"], "deferImages": True}
        error = {"code": -32602, "message": "unknown field `deferImages`, expected itemIds"}
        with self.assertRaises(OptionalCapabilityUnavailable) as caught:
            await self.reply(backend, "thread/items/read", {"error": error}, params)
        self.assertEqual(caught.exception.details["field"], "deferImages")
        self.assertFalse(backend.unavailable_methods)
        self.assertEqual(await self.reply(backend, "thread/items/read", {"result": {"data": []}},
                                         {**scope, "itemIds": ["item"]}), {"data": []})
        refusal = {"code": -32600, "message":
                   "Invalid request: unknown variant `thread/images/read`, expected one of `initialize`, `config/read`"}
        with self.assertRaises(OptionalCapabilityUnavailable):
            await self.reply(backend, "thread/images/read", {"error": refusal}, {**scope, "itemId": "image", "index": 0})
        self.assertEqual(backend.unavailable_methods, {"thread/images/read"})

    async def test_consumed_identities_statuses_and_shapes(self):
        backend = self.backend()
        turn = {"id": "turn", "status": "inProgress", "items": []}
        thread = {"id": "affected", "sessionId": "session", "status": {"type": "idle"},
                  "source": "appServer", "cwd": "/project", "ephemeral": False}
        queue = {"id": "queued", "clientUserMessageId": "operation", "input": []}
        params = {"threadId": "affected", "delivery": "inline", "expectedTurnId": "turn",
                  "queuedSubmissionId": "queued", "clientUserMessageId": "operation"}
        for method, bad in (
                ("turn/start", {"turn": {}}), ("turn/start", {"turn": {**turn, "id": False}}),
                ("turn/start", {"turn": {**turn, "items": "items"}}),
                ("thread/queue/start", {"turn": {**turn, "rootTurnId": ""}}),
                ("thread/compact/start", {"turn": {"id": 45}}),
                ("review/start", {"turn": turn, "reviewThreadId": "other"}),
                ("turn/steer", {"turnId": "other"}), ("turn/settings/update", {"status": "future"}),
                ("thread/unarchive", {"thread": {**thread, "id": "other"}}),
                ("thread/revert", {"thread": {**thread, "sessionId": 5}}),
                ("thread/queue/add", {"queuedSubmission": {**queue, "clientUserMessageId": "other"}}),
                ("thread/queue/update", {"queuedSubmission": {**queue, "id": "other"}}),
                ("thread/queue/delete", {"deleted": 1}),
                ("thread/goal/set", {"goal": {"status": "active", "threadId": "other"}}),
                ("thread/goal/clear", {"cleared": "false"}),
                ("thread/backgroundTerminals/terminate", {"terminated": "yes"}),
                ("thread/loaded/list", {"data": [True]}),
                ("thread/read", {"thread": {**thread, "status": {}}}),
                ("thread/list", {"data": [thread], "nextCursor": {}}),
                ("thread/turns/list", {"data": [{**turn, "status": "future"}]}),
                ("thread/items/list", {"data": [{"turnId": "turn", "item": []}]}),
                ("config/read", {"config": {"mcp_servers": []}}),
                ("model/list", {"data": [{"isDefault": "false"}]})):
            with self.subTest(method=method, bad=bad), self.assertRaises(NativeCompatibilityError):
                request = {"threadId": "affected"} if method in ("thread/turns/list", "thread/items/list") else params
                await self.reply(backend, method, {"result": bad}, request)
        self.assertTrue(backend.alive)
        for method, valid in (
                ("thread/read", {"thread": thread}), ("turn/start", {"turn": turn}),
                ("turn/steer", {"turnId": "turn"}), ("review/start", {"turn": turn, "reviewThreadId": "affected"}),
                ("thread/queue/add", {"queuedSubmission": queue}), ("thread/queue/delete", {"deleted": False}),
                ("turn/settings/update", {"status": "targetUnavailable"})):
            with self.subTest(method=method):
                self.assertEqual(await self.reply(backend, method, {"result": valid}, params), valid)


class NativeReplyEffectsTest(ServiceHarness):
    def intercept(self, method, payload):
        process = self.service.backend.process
        original, frames = process.stdin.write, []
        def send(encoded_frame):
            frame = json.loads(encoded_frame)
            if frame.get("method") != method:
                return original(encoded_frame)
            frames.append(frame)
            process.stdout.feed_data(encoded({"id": frame["id"], **payload}))
        self.enterContext(patch.object(process.stdin, "write", send))
        return frames

    async def failed_twice(self, name, args, method, payload):
        frames = self.intercept(method, payload)
        for field in ("request_id", "operation_id"):
            with self.assertRaises(BridgeError) as caught:
                await dispatch(self.service, name, {**args, field: "malformed"})
            self.assertEqual(caught.exception.code, "native_protocol_incompatible")
            self.assertTrue(caught.exception.uncertain)
            self.assertFalse(caught.exception.retryable)
            self.assertEqual(caught.exception.ids["operation_id"], "malformed")
        self.assertEqual(len(frames), 1)
        row = self.store.db.execute("""SELECT o.state,o.result,d.data FROM operations o
            JOIN operation_details d ON o.id=d.id WHERE o.id='malformed'""").fetchone()
        self.assertEqual(row["state"], "uncertain")
        self.assertNotIn("operation_rejected", json.loads(row["result"]))
        self.assertNotIn("acknowledged_turn", json.loads(row["data"]))
        self.assertNotIn("operation_outcome", json.loads(row["data"]))
        self.assertTrue(self.service.backend.alive)

    async def test_invalid_execution_reply_quarantines_only_its_owner(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        other = await self.start_task("hold", path="unaffected", key="unaffected")
        await self.failed_twice("codex_send", {"task_id": task["id"], "prompt": "hold"},
                                "turn/start", {"result": {"turn": {"id": "ghost", "status": "completed"}}})
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertNotIn(task["id"], self.service.loaded)
        self.assertTrue(self.store.claims(task_id=task["id"]))
        self.assertIsNone(self.service.lifecycle.turn(task["id"], "ghost"))
        self.assertIn(other["id"], self.service.loaded)
        self.assertNotIn(other["id"], self.service.protocol_quarantine)
        await self.service.interrupt(other["id"], other["turn_id"])
        await self.until(other["id"], ("interrupted",))

    async def test_invalid_interrupt_never_confirms_a_transition_or_a_pending_approval(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        with patch.object(self.service, "observe_interrupt_ack") as acknowledge:
            await self.failed_twice("codex_interrupt", {"task_id": task["id"], "expected_turn_id": task["turn_id"]},
                                    "turn/interrupt", {})
            acknowledge.assert_not_called()
        self.assertEqual(self.store.get("requests", request["id"])["status"], "expired")
        self.assertNotIn(request["id"], self.service.raw_requests)
        with patch.object(self.service.backend, "respond") as answer, self.assertRaises(BridgeError):
            await self.service.respond(request["id"], {"decision": "accept"}, human=True)
        answer.assert_not_called()
        self.assertFalse(self.service.get(task["id"], view="permissions")["decision_receipts"])

    async def test_invalid_queue_reply_never_accepts_the_submission(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.failed_twice("codex_queue", {"task_id": task["id"], "action": "add", "prompt": "hold"},
                                "thread/queue/add", {"result": {"queuedSubmission": {"id": "ghost"}}})
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertNotEqual((self.store.task_head(task["id"]).get("queue_reservation") or {}).get("outcome"), "accepted")
        self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_direct_adapter_cannot_turn_empty_review_into_compaction_success(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        original = self.service.backend.call
        async def incomplete(method, params, **kwargs):
            if method == "review/start":
                kwargs["before_send"]()
                self.service.native_write(method)
                return {}
            return await original(method, params, **kwargs)

        with (patch.object(self.service.backend, "call", incomplete),
              patch.object(self.service, "record_execution") as accepted,
              self.assertRaises(NativeCompatibilityError)):
            await dispatch(self.service, "codex_review", {"task_id": task["id"], "operation_id": "review"})
        accepted.assert_not_called()
        self.assertIn(task["id"], self.service.protocol_quarantine)
        row = self.store.db.execute("SELECT state,result FROM operations WHERE id='review'").fetchone()
        self.assertEqual(row["state"], "uncertain")
        self.assertTrue(json.loads(row["result"])["error_data"]["uncertain"])
