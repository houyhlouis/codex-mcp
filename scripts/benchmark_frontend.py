"""Measure the stdio frontend in isolation with a gated binary output stream.

Run from the repository root with python -m scripts.benchmark_frontend.
No database, broker, native Codex or external network access is involved.
"""

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import platform
import sys
import time
import tracemalloc
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--samples", type=int, default=101)
    options = parser.parse_args()
    if options.samples < 2:
        parser.error("Use at least two latency samples")
    sys.path[:0] = [str(ROOT / "scripts"), str(options.source.resolve())]

from codex_local_mcp import __version__, mcp, mcp_modern, mcp_output
from codex_local_mcp.results import RESULT_BUDGET, tool_result
from tests.test_frontend_limits import call, request, session

if __name__ == "__main__" or not __package__:
    import benchmark_metrics as metrics
else:
    from . import benchmark_metrics as metrics

BODY_BYTES = RESULT_BUDGET // 2 - 2048


def expected_wire(count):
    """Hash both JSON representations and each LF without retaining another burst."""
    digest = hashlib.sha256()
    payload = b"x" * BODY_BYTES
    for i in range(count):
        body = {"id": i, "text": "PAYLOAD"}
        result = {"content": [{"type": "text", "text": json.dumps(body)}],
                  "isError": False, "structuredContent": body}
        frame = json.dumps({"jsonrpc": "2.0", "id": i, "result": result}) + "\n"
        before, between, after = frame.encode().split(b"PAYLOAD")
        for part in (before, payload, between, payload, after):
            digest.update(part)
    return digest.hexdigest()


async def large_replies():
    """Admit every response producer before releasing a burst of large replies."""
    async with asyncio.timeout(20), session() as client:
        entered, producing = asyncio.Queue(), asyncio.Queue()
        release = asyncio.Event()
        live, lengths, wire = {}, [], hashlib.sha256()
        length = 0

        def write(data):
            nonlocal length
            client.stream._check("write")
            chunk = data[:256 * 1024]
            wire.update(chunk)
            length += len(chunk)
            return len(chunk)

        def flush():
            nonlocal length
            lengths.append(length)
            length = 0

        async def reply(message):
            key = message["id"]
            entered.put_nowait(key)
            await release.wait()
            body = {"id": key, "text": "x" * BODY_BYTES}
            result = tool_result(body)
            # Both strings are ASCII in this fixture. Keep only lengths here.
            live[key] = len(body["text"]), len(result["content"][0]["text"])
            producing.put_nowait(key)
            try:
                await client.host.result(key, result)
            finally:
                del live[key]

        client.stream.hold()
        client.stream.write = write
        client.stream.flush = flush
        client.host.handle = reply
        count = mcp.ORDINARY_REQUESTS + mcp.CONTROL_REQUESTS
        for i in range(count):
            if i < mcp.ORDINARY_REQUESTS:
                await client.send(call(i, "codex_get", task_id=str(i)))
            else:
                await client.send(call(i, "codex_respond", pending_request_id=str(i), response={"decision": "decline"}))
            if await entered.get() != i:
                raise AssertionError("Request entered out of order")
        tasks = list(client.host.requests.values())
        if len(tasks) != count:
            raise AssertionError("Incomplete admission")
        release.set()
        for i in range(count):
            if await producing.get() != i:
                raise AssertionError("Unexpected producer")
        await client.stream.entered.wait()
        if not client.output.full or lengths or len(live) + client.output.queued_frames != count:
            raise AssertionError("Expected a full, blocked writer with all producers accounted for")
        blocked = {"producers": len(live), "structured_string_bytes": sum(v[0] for v in live.values()),
                   "fallback_string_bytes": sum(v[1] for v in live.values()), "wire_bytes": client.output.queued_bytes}
        if tracemalloc.is_tracing():
            blocked["python_live_bytes"] = tracemalloc.get_traced_memory()[0]
        client.stream.release.set()
        await asyncio.gather(*tasks)
        if live or length or len(lengths) != count or max(lengths) > RESULT_BUDGET or wire.hexdigest() != expected_wire(count):
            raise AssertionError("Incomplete, reordered or changed text/structured output")
        if client.output.peak_bytes > mcp_output.MAX_BYTES or client.output.peak_frames > mcp_output.MAX_FRAMES:
            raise AssertionError("Output exceeded queue limits")
        return {"active_requests": count, "blocked": blocked, "wire_sha256": wire.hexdigest(),
                "frame_bytes_max": max(lengths), "delivered_bytes": sum(lengths),
                "queued_frames_peak": client.output.peak_frames, "queued_bytes_peak": client.output.peak_bytes,
                "queued_bytes_limit": mcp_output.MAX_BYTES}


async def control_latency(samples):
    """Measure routing to broker dispatch while all poll slots and the writer are blocked."""
    starts = asyncio.Queue()
    async def ensure(config):
        pass
    async def dispatch(config, method, *, name, args):
        starts.put_nowait((name, time.perf_counter_ns()))
        await asyncio.Future()

    with (patch.object(mcp, "rpc", dispatch), patch.object(mcp_modern, "rpc", dispatch),
          patch.object(mcp, "ensure_broker", ensure), patch.object(mcp_modern, "ensure_broker", ensure)):
        async with asyncio.timeout(15), session() as client:
            for i in range(mcp.ORDINARY_REQUESTS):
                await client.send(call(i, "codex_events", wait_seconds=25))
                if (await starts.get())[0] != "codex_events":
                    raise AssertionError("Expected a long poll")
            client.stream.hold("flush")
            await client.send(request("refused", "ping"))
            await client.stream.entered.wait()
            elapsed = []
            for i in metrics.rounds(samples):
                key = f"control-{i}"
                name, frame = (
                    ("codex_interrupt", call(key, "codex_interrupt", task_id="T", operation_id=key, expected_turn_id="U")),
                    ("codex_resume", call(key, "codex_resume", task_id="T", operation_id=key)),
                    ("codex_respond", call(key, "codex_respond", pending_request_id="R", response={"decision": "decline"})),
                    ("update", request(key, "tasks/update", True, taskId="T", inputResponses={})),
                    ("cancel", request(key, "tasks/cancel", True, taskId="T")),
                )[i % 5]
                start = time.perf_counter_ns()
                await client.send(frame)
                received, when = await starts.get()
                if received != name:
                    raise AssertionError("Wrong control dispatch")
                elapsed.append((when - start) / 1000)
                task = client.host.requests[key]
                await client.cancel(key)
                await asyncio.gather(task, return_exceptions=True)
            if client.stream.release.is_set() or client.output.disconnected.done():
                raise AssertionError("Expected a stalled writer during dispatch")
            client.stream.release.set()
            if (await client.stream.read())["error"]["code"] != mcp.OVERLOAD:
                raise AssertionError("Expected pre-dispatch overload")
    return {"active_polls": mcp.ORDINARY_REQUESTS, **metrics.latency(elapsed)}


def serialization(samples):
    """Time isolated CPU work off the dispatch loop, without tracing or a writer."""
    body = {"id": 0, "text": "x" * BODY_BYTES}
    fallback, encoding = [], []
    expected = expected_wire(1)
    for _ in metrics.rounds(samples):
        start = time.perf_counter_ns()
        value = tool_result(body)
        middle = time.perf_counter_ns()
        frame = mcp_output._encode({"jsonrpc": "2.0", "id": 0, "result": value})
        end = time.perf_counter_ns()
        if hashlib.sha256(frame).hexdigest() != expected:
            raise ValueError("Serialization differs from the pressure fixture")
        fallback.append((middle - start) / 1000)
        encoding.append((end - middle) / 1000)
        del value, frame
    return {"text_fallback": metrics.latency(fallback), "frame_encoding": metrics.latency(encoding)}


async def measure(samples=101):
    tracemalloc.start()
    try:
        memory = await large_replies()
        memory["python_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"version": __version__, "python": platform.python_version(), "platform": platform.system(),
            "large_replies": memory, "control_to_mock_dispatch": await control_latency(samples),
            "serialization": await asyncio.to_thread(serialization, samples)}


if __name__ == "__main__":
    if Path(mcp.__file__).resolve().parents[1] != options.source.resolve():
        parser.error("The selected checkout was not imported")
    print(json.dumps(asyncio.run(measure(options.samples)), indent=2))
