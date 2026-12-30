"""Bounded frontend admission, real adapters and deterministic stalled output."""

import asyncio
from contextlib import asynccontextmanager
import json
import threading
import unittest
import weakref
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from codex_local_mcp import mcp, mcp_modern, mcp_output as output
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION
from codex_local_mcp.results import encoded_size, tool_result
from codex_local_mcp.security import BridgeError
from tests.history import ToolProfile
from tests.history.transport import MCP
from tests.helpers import thread_wakeups

META = {mcp_modern.META_VERSION: MCP_MODERN_VERSION,
        mcp_modern.META_CAPABILITIES: {"extensions": {MCP_TASKS_EXTENSION: {}}}}
ANSWER = {"action": "accept", "content": {"decision": "accept"}}


def request(key, method="tools/call", modern=False, **params):
    if modern:
        params["_meta"] = META
    return {"jsonrpc": "2.0", "id": key, "method": method, "params": params}


def call(key, name, modern=False, **args):
    return request(key, modern=modern, name=name, arguments=args)


class GateStream:
    """A binary stream with explicit write and flush gates and short writes."""

    def __init__(self, chunk=4096):
        self.loop, self.chunk = asyncio.get_running_loop(), chunk
        self.worker_ids = set()
        self.frames, self.current = asyncio.Queue(), bytearray()
        self.entered, self.release = asyncio.Event(), threading.Event()
        self.gate, self.failure = None, None

    def hold(self, gate="write", failure=None):
        self.entered.clear()
        self.release.clear()
        self.gate, self.failure = gate, failure

    def _check(self, stage):
        self.worker_ids.add(threading.get_ident())
        if self.gate == stage:
            self.gate = None
            self.loop.call_soon_threadsafe(self.entered.set)
            if not self.release.wait(15):
                raise AssertionError("Test did not release the writer")
            if self.failure:
                raise self.failure

    def write(self, data):
        self._check("write")
        part = data[:self.chunk]
        self.current.extend(part)
        return len(part)

    def flush(self):
        self._check("flush")
        self.loop.call_soon_threadsafe(self.frames.put_nowait, bytes(self.current))
        self.current.clear()

    async def read(self):
        line = await self.frames.get()
        if not line.endswith(b"\n") or line.count(b"\n") != 1:
            raise AssertionError("Expected a single complete line per flush")
        return json.loads(line)


class Router:
    def __init__(self, config, profile):
        self.host = MCP(config, profile)
        self.host.ready, self.host.version = True, "2025-11-25"
        self.host.capabilities = {"elicitation": {"form": {}}}
        self.stream, self.input = GateStream(), asyncio.Queue()
        self.ready = asyncio.Event()

    async def lines(self, stream):
        self.ready.set()
        while (item := await self.input.get()) is not None:
            frame, routed = item
            try:
                yield frame
            finally:
                routed.set()

    async def send(self, message):
        routed = asyncio.Event()
        self.input.put_nowait((json.dumps(message).encode(), routed))
        await routed.wait()

    async def cancel(self, key):
        await self.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": key}})


@asynccontextmanager
async def session(config=None, *, profile=ToolProfile.FULL):
    client = Router(config, profile)
    stdio = SimpleNamespace(stdin=SimpleNamespace(buffer=None), stdout=SimpleNamespace(buffer=client.stream))
    with (patch.object(mcp, "stdio_lines", client.lines), patch.object(mcp, "sys", stdio), thread_wakeups()):
        client.run = asyncio.create_task(client.host.run())
        try:
            await client.ready.wait()
            client.output = client.host.output
            yield client
        finally:
            client.stream.release.set()
            client.input.put_nowait(None)
            await asyncio.wait_for(client.run, 5)
    if client.host.requests or client.host.pending_ui or client.host.controls or client.host._receipts:
        raise AssertionError("Stale frontend state after shutdown")
    if client.output.queued_bytes or client.output.queued_frames:
        raise AssertionError("Writer did not release its reservations")
    if client.output._thread and client.output._thread.is_alive():
        raise AssertionError("Stdio writer survived shutdown")


class StdioOutputTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(thread_wakeups())
        self.stream = GateStream(chunk=3)
        self.writer = output.StdioOutput(self.stream)
        self.addAsyncCleanup(self.writer.close)
        self.addCleanup(self.stream.release.set)

    async def test_cancel_during_short_writes_cannot_interleave_or_uncharge_a_frame(self):
        self.stream.hold("flush")
        frames = [{"id": i, "result": "写\n" * 30} for i in range(3)]
        tasks = [asyncio.create_task(self.writer.send(f)) for f in frames]
        async with asyncio.timeout(5):
            await self.stream.entered.wait()
            tasks[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await tasks[0]
            self.assertEqual(self.writer.queued_bytes, sum(encoded_size(f) + 1 for f in frames))
            self.assertEqual(self.writer.queued_frames, 3)
            self.stream.release.set()
            await asyncio.gather(*tasks[1:])
            self.assertEqual([await self.stream.read() for _ in frames], frames)
        self.assertEqual(self.writer.queued_bytes, 0)
        self.assertEqual(len(self.stream.worker_ids), 1)
        self.assertNotIn(threading.get_ident(), self.stream.worker_ids)

    async def test_wait_to_encode_until_a_whole_frame_fits_and_preserve_order(self):
        frames = [{"id": i, "result": "x" * 125} for i in range(5)]
        size = encoded_size(frames[0]) + 1
        self.stream.hold()
        with (patch.object(output, "FRAME_LIMIT", size), patch.object(output, "MAX_BYTES", size * 2),
              patch.object(output, "_encode", wraps=output._encode) as encode):
            async with asyncio.timeout(5):
                tasks = [asyncio.create_task(self.writer.send(f)) for f in frames]
                await self.stream.entered.wait()
                self.assertEqual(encode.call_count, 2)
                self.assertTrue(self.writer.full)
                self.assertEqual(self.writer.queued_bytes, size * 2)
                self.stream.release.set()
                await asyncio.gather(*tasks)
                self.assertEqual([await self.stream.read() for _ in frames], frames)
        self.assertEqual(self.writer.peak_bytes, 2 * size)

    async def test_overflow_fails_before_any_write_and_text_only_fallback_still_fits(self):
        body = {"text": '雪\n"\\' * 50}
        text = {"id": 1, "result": tool_result(body, structured=False)}
        with patch.object(output, "FRAME_LIMIT", encoded_size(text) + 1):
            with self.assertRaises(BridgeError) as failure:
                await self.writer.send({"id": 1, "result": tool_result(body)})
            self.assertEqual(failure.exception.code, "result_too_large")
            self.assertEqual(self.writer.queued_bytes, 0)
            self.assertFalse(self.stream.worker_ids)
            await self.writer.send(text)
            self.assertEqual(await self.stream.read(), text)

    async def test_no_progress_or_broken_flush_aborts_without_attempting_second_reply(self):
        for stage in ("write", "flush"):
            with self.subTest(stage=stage):
                stream = GateStream(chunk=0 if stage == "write" else 1)
                stream.hold(stage, failure=BrokenPipeError() if stage == "flush" else None)
                writer = output.StdioOutput(stream)
                async with asyncio.timeout(5):
                    tasks = [asyncio.create_task(writer.send({"id": k})) for k in range(2)]
                    await stream.entered.wait()
                    stream.release.set()
                    await writer.disconnected
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    self.assertTrue(all(isinstance(exc, asyncio.CancelledError) for exc in results))
                    await writer.close()
                    self.assertTrue(stream.frames.empty())
                    self.assertFalse(writer._thread.is_alive())

    async def test_near_limit_reply_leaves_rejection_room_inside_the_hard_ceiling(self):
        self.stream.hold()
        first, second = [{"id": i, "result": "x" * 120} for i in (1, 2)]
        rejection = {"id": 3, "error": "busy"}
        frame, reserve = encoded_size(first) + 1, encoded_size(rejection) + 1
        attempted = asyncio.Event()
        encode = output._encode

        def observe(message):
            if message is second:
                attempted.set()
            return encode(message)

        with (patch.object(output, "FRAME_LIMIT", frame), patch.object(output, "MAX_BYTES", 2 * frame),
              patch.object(output, "ERROR_BYTES", reserve), patch.object(output, "REPLY_BYTES", 2 * frame - reserve),
              patch.object(output, "_encode", observe)):
            async with asyncio.timeout(5):
                sent = await self.writer.enqueue(first)
                await self.stream.entered.wait()
                waiting = asyncio.create_task(self.writer.send(second))
                await attempted.wait()
                self.writer.reject(rejection)
                self.assertEqual(self.writer.queued_bytes, frame + reserve)
                self.assertFalse(self.writer.disconnected.done())
                self.stream.release.set()
                await asyncio.gather(sent, waiting)
                self.assertEqual([await self.stream.read() for _ in range(3)], [first, rejection, second])
                self.assertLessEqual(self.writer.peak_bytes, output.MAX_BYTES)

    async def test_live_producers_exceed_aggregate_limit_without_exceeding_queued_bytes(self):
        from scripts.benchmark_frontend import large_replies
        metrics = await large_replies()
        self.assertEqual(metrics["active_requests"], output.MAX_FRAMES)
        self.assertGreater(metrics["delivered_bytes"], output.MAX_BYTES)
        self.assertGreater(metrics["queued_bytes_peak"], output.MAX_BYTES - output.FRAME_LIMIT)
        self.assertLessEqual(metrics["queued_bytes_peak"], output.MAX_BYTES)
        self.assertEqual(metrics["delivered_bytes"], 100616214)
        blocked = metrics["blocked"]
        self.assertEqual(blocked["producers"], 7)
        self.assertEqual(blocked["wire_bytes"] + blocked["structured_string_bytes"] +
                         blocked["fallback_string_bytes"], 100615153)

    async def test_slow_stream_holds_request_id_and_encoded_frame_only(self):
        class Payload(dict):
            pass
        held = []
        async with asyncio.timeout(5), session() as client:
            async def handle(message):
                value = Payload(result="large")
                held.append(weakref.ref(value))
                await client.host.result(message["id"], value)
            client.host.handle = handle
            client.stream.hold("flush")
            await client.send(request("busy", "ping"))
            await client.stream.entered.wait()
            self.assertIsNone(held[0]())
            await client.cancel("busy")
            self.assertIn("busy", client.host.requests)
            self.assertFalse(client.host.requests["busy"].cancelling())
            await client.send(request("busy", "ping"))
            client.stream.release.set()
            self.assertIn("result", await client.stream.read())
            self.assertEqual((await client.stream.read())["error"]["code"], -32600)
            self.assertEqual(len(held), 1)


class FrontendTest(unittest.IsolatedAsyncioTestCase):
    profile = ToolProfile.FULL
    prompt_tool = "codex_prompt_human"
    pending_field = "pending_request_id"

    def prompt(self, key, identity):
        return call(key, self.prompt_tool, **{self.pending_field: identity})

    def decision(self, key, identity, decision):
        return call(key, "codex_respond", **{self.pending_field: identity}, response={"decision": decision})

    async def asyncSetUp(self):
        self.calls, self.cancelled = asyncio.Queue(), asyncio.Queue()
        for module in (mcp, mcp_modern):
            self.enterContext(patch.object(module, "ensure_broker", AsyncMock()))
            self.enterContext(patch.object(module, "rpc", self.exchange))

    async def exchange(self, config, method, *, name=None, args):
        self.calls.put_nowait((name or method, args))
        if name == "codex_events":
            try:
                await asyncio.Future()
            finally:
                self.cancelled.put_nowait(args["after"])
        if name == "codex_review_request":
            return {"id": args["request_id"], "kind": "command_approval", "revision": 7, "params": {}}
        if method == "mcp_tasks":
            return {"resultType": "complete", "status": "sent"}
        return {"status": "sent"}

    async def polls(self, client, modern):
        for i in range(mcp.ORDINARY_REQUESTS):
            await client.send(call(i, "codex_events", modern, wait_seconds=25, after=i))
            self.assertEqual((await self.calls.get())[0], "codex_events")

    async def overloaded(self, client, modern):
        # A long id must be echoed in full, charged to the rejection budget.
        key = "bulk-" + "字" * 60000
        await client.send(call(key, "codex_start", modern, project_id="P", prompt="hold", operation_id="refused"))
        return key

    def check_refused(self, frame, key):
        self.assertEqual((frame["id"], frame["error"]["code"]), (key, -32050))
        error = frame["error"]["data"]["error"]
        self.assertEqual((error["code"], error["retryable"], error["uncertain"]),
                         ("frontend_overloaded", True, False))
        self.assertIn("retry", error["next_steps"][0])
        self.assertFalse(error["ids"])

    async def test_stalled_flush_allows_legacy_answers_cancel_and_recovery(self):
        async with asyncio.timeout(10), session(profile=self.profile) as client:
            await client.send(self.prompt("form", "R"))
            self.assertEqual((await self.calls.get())[0], "codex_review_request")
            prompt = await client.stream.read()
            await self.polls(client, False)
            client.stream.hold("flush")
            key = await self.overloaded(client, False)
            await client.stream.entered.wait()
            for msg in (self.decision("decision", "R2", "decline"),
                        call("stop", "codex_interrupt", task_id="T", operation_id="I", expected_turn_id="U"),
                        call("recover", "codex_resume", task_id="T2", operation_id="R")):
                await client.send(msg)
                self.assertEqual((await self.calls.get())[0], msg["params"]["name"])
            self.assertEqual(len(client.host.requests), output.MAX_FRAMES)
            await client.send(self.decision("denied", "R3", "accept"))
            await client.cancel(3)
            self.assertEqual(await self.cancelled.get(), 3)
            answer = {"jsonrpc": "2.0", "id": prompt["id"], "result": ANSWER}
            await client.send(answer)
            name, args = await self.calls.get()
            self.assertEqual((name, args["request_id"], args["response"]), ("review", "R", {"decision": "accept"}))
            self.assertEqual((args["review_revision"], args["review_source"]), (7, "host_elicitation"))
            await client.send(answer)
            self.assertTrue(self.calls.empty())
            client.stream.release.set()
            replies = {frame["id"]: frame for frame in [await client.stream.read() for _ in range(6)]}
            self.check_refused(replies.pop(key), key)
            self.check_refused(replies.pop("denied"), "denied")
            self.assertEqual(set(replies), {"form", "stop", "recover", "decision"})
            self.assertTrue(all(not reply["result"]["isError"] for reply in replies.values()))
            self.assertTrue(self.calls.empty())

    async def test_modern_task_controls_and_review_continuation_under_saturation(self):
        async with asyncio.timeout(10), session(profile=self.profile) as client:
            await self.polls(client, True)
            client.stream.hold()
            key = await self.overloaded(client, True)
            await client.stream.entered.wait()
            controls = {
                "update": request("update", "tasks/update", True, taskId="T", inputResponses={"R": ANSWER}),
                "cancel": request("cancel", "tasks/cancel", True, taskId="T2"),
                "review_answer": request("answer", modern=True, name=self.prompt_tool, requestState="state",
                                         inputResponses={"R": ANSWER}, arguments={"pending_request_id": "R"}),
                "codex_interrupt": call("stop", "codex_interrupt", True, task_id="T", operation_id="I", expected_turn_id="U"),
            }
            caps = {**META[mcp_modern.META_CAPABILITIES], "elicitation": {"form": {}}}
            controls["review_answer"]["params"]["_meta"] = {**META, mcp_modern.META_CAPABILITIES: caps}
            for name, message in controls.items():
                await client.send(message)
                routed, args = await self.calls.get()
                self.assertEqual(routed, name)
                if routed == "review_answer":
                    self.assertEqual(args, {"request_id": "R", "requestState": "state", "form": True,
                                            "inputResponses": {"R": ANSWER},
                                            **({} if self.profile.legacy else {"mode": "prompt"})})
            await client.send(request("blocked", "tasks/update", True, taskId="T3", inputResponses={"R": ANSWER}))
            self.assertEqual(len(client.host.requests), output.MAX_FRAMES)
            await client.cancel(1)
            self.assertEqual(await self.cancelled.get(), 1)
            client.stream.release.set()
            replies = {frame["id"]: frame for frame in [await client.stream.read() for _ in range(6)]}
            self.check_refused(replies.pop(key), key)
            self.check_refused(replies.pop("blocked"), "blocked")
            self.assertEqual(set(replies), {v["id"] for v in controls.values()})
            self.assertTrue(all(reply["result"]["resultType"] == "complete" for reply in replies.values()))
            self.assertTrue(self.calls.empty())

    async def test_many_pending_prompts_leave_space_for_actual_controls(self):
        async with asyncio.timeout(10), session(profile=self.profile) as client:
            for i in range(output.MAX_FRAMES - mcp.URGENT_RESERVE):
                await client.send(self.prompt(i, f"R{i}"))
                self.assertEqual((await self.calls.get())[0], "codex_review_request")
                self.assertEqual((await client.stream.read())["method"], "elicitation/create")
            await client.send(call("read", "codex_requests"))
            self.check_refused(await client.stream.read(), "read")
            detail = (call("detail", "codex_review_request", request_id="R0", offset=0) if self.profile.legacy else
                      call("detail", "codex_requests", pending_request_id="R0", view="details"))
            await client.send(detail)
            self.check_refused(await client.stream.read(), "detail")
            await client.send(request("cancel", "tasks/cancel", True, taskId="T"))
            self.assertEqual((await self.calls.get())[0], "cancel")
            await client.send(call("stop", "codex_interrupt", task_id="T", operation_id="I", expected_turn_id="U"))
            self.assertEqual((await self.calls.get())[0], "codex_interrupt")
            for _ in range(2):
                self.assertIn("result", await client.stream.read())
        self.assertTrue(self.calls.empty())

    async def test_prompt_expiry_and_late_answer_never_forward_a_decision(self):
        original = asyncio.timeout
        deadline = original(None)
        def timeout(seconds):
            return deadline if seconds == mcp.PROMPT_TIMEOUT else original(seconds)
        with patch.object(asyncio, "timeout", timeout):
            async with asyncio.timeout(5), session(profile=self.profile) as client:
                await client.send(self.prompt("form", "R"))
                self.assertEqual((await self.calls.get())[0], "codex_review_request")
                prompt = await client.stream.read()
                deadline.reschedule(asyncio.get_running_loop().time())
                reply = await client.stream.read()
                self.assertIn("timed out", reply["result"]["structuredContent"]["next_step"])
                await client.send({"jsonrpc": "2.0", "id": prompt["id"], "result": ANSWER})
                self.assertFalse(client.host.pending_ui)
                self.assertTrue(self.calls.empty())

    async def test_cancel_queued_prompt_before_it_reaches_the_writer(self):
        async with asyncio.timeout(5), session(profile=self.profile) as client:
            client.stream.hold()
            await client.send(request("busy", "ping"))
            await client.stream.entered.wait()
            await client.send(self.prompt("review", "R"))
            self.assertEqual((await self.calls.get())[0], "codex_review_request")
            ui_id, = client.host.pending_ui
            reviewing = client.host.requests["review"]
            self.assertEqual(client.output.queued_frames, 2)
            await client.cancel("review")
            await reviewing
            self.assertEqual(client.output.queued_frames, 1)
            await client.send({"jsonrpc": "2.0", "id": ui_id, "result": ANSWER})
            await client.send(request("next", "ping"))
            client.stream.release.set()
            self.assertEqual([(await client.stream.read())["id"] for _ in range(2)], ["busy", "next"])
            self.assertTrue(self.calls.empty())

    async def test_cancel_and_previous_flush_completion_in_same_loop_turn_skip_stale_prompt(self):
        async with asyncio.timeout(5), session(profile=self.profile) as client:
            client.stream.hold("flush")
            await client.send(request("busy", "ping"))
            await client.stream.entered.wait()
            await client.send(self.prompt("review", "R"))
            self.assertEqual((await self.calls.get())[0], "codex_review_request")
            reviewing = client.host.requests["review"]
            self.assertEqual(client.output.queued_frames, 2)
            finish = client.output._complete
            def cancel_then_complete():
                client.output._complete = finish
                reviewing.cancel()
                # No yield for send()'s cancellation cleanup before handoff.
                finish()
            client.output._complete = cancel_then_complete
            await client.send(request("next", "ping"))
            client.stream.release.set()
            self.assertEqual([(await client.stream.read())["id"] for _ in range(2)], ["busy", "next"])
            await reviewing
            self.assertFalse(client.host.pending_ui)
            self.assertTrue(self.calls.empty())

    async def test_disconnected_prompt_flush_cannot_grant_a_queued_answer(self):
        async with asyncio.timeout(5), session(profile=self.profile) as client:
            client.stream.hold("flush", BrokenPipeError())
            await client.send(self.prompt("form", "R"))
            self.assertEqual((await self.calls.get())[0], "codex_review_request")
            await client.stream.entered.wait()
            ui_id, = client.host.pending_ui
            await client.send({"jsonrpc": "2.0", "id": ui_id, "result": ANSWER})
            self.assertTrue(client.host.pending_ui[ui_id].done())
            client.stream.release.set()
            await client.run
            self.assertTrue(self.calls.empty())

    async def test_exhausted_error_count_or_bytes_stops_before_further_dispatch(self):
        for by_bytes in (True, False):
            with self.subTest(by_bytes=by_bytes):
                async with asyncio.timeout(10), session(profile=self.profile) as client:
                    await self.polls(client, False)
                    client.stream.hold()
                    for i in range(output.ERROR_FRAMES + 1):
                        key = str(i) + ("x" * 800000 if by_bytes else "")
                        await client.send(request(key, "ping"))
                        if i == 0:
                            await client.stream.entered.wait()
                        if client.output.disconnected.done():
                            break
                    self.assertTrue(client.output.disconnected.done())
                    self.assertEqual(client.output.peak_frames, 2 if by_bytes else output.ERROR_FRAMES)
                    self.assertLessEqual(client.output.peak_bytes, output.ERROR_BYTES)
                    self.assertTrue(self.calls.empty())


class CompatibilityFrontendTest(FrontendTest):
    """Run the same blocked-writer cases with v0.4 aliases and omitted mode."""

    profile = ToolProfile.V04_CORE
    prompt_tool = "codex_review_request"
    pending_field = "request_id"
