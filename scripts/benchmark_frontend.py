"""Measure the stdio frontend in isolation with a gated binary output stream.

Run from the repository root with python -m scripts.benchmark_frontend.
No database, broker, native Codex or external network access is involved.
"""

import asyncio
import json
from pathlib import Path
import platform
import statistics
import sys
import time
import tracemalloc
from unittest.mock import patch

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from codex_local_mcp import mcp, mcp_modern, mcp_output
from codex_local_mcp.results import RESULT_BUDGET, tool_result
from tests.test_frontend_limits import call, request, session


async def large_replies():
    """Admit every response producer before releasing a burst of large replies."""
    async with asyncio.timeout(20), session() as client:
        entered, producing = asyncio.Queue(), asyncio.Queue()
        release = asyncio.Event()
        lengths = []
        def write(data):
            client.stream._check("write")
            lengths.append(len(data))
            return len(data)
        async def reply(message):
            entered.put_nowait(message["id"])
            await release.wait()
            body = {"id": message["id"], "text": "x" * (RESULT_BUDGET // 2 - 2048)}
            producing.put_nowait(message["id"])
            await client.host.result(message["id"], tool_result(body))
        client.stream.hold()
        client.stream.write = write
        client.stream.flush = lambda: None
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
        assert len(tasks) == count
        release.set()
        for i in range(count):
            if await producing.get() != i:
                raise AssertionError("Unexpected producer")
        await client.stream.entered.wait()
        assert client.output.full
        assert not lengths
        client.stream.release.set()
        await asyncio.gather(*tasks)
        assert len(lengths) == count and max(lengths) <= RESULT_BUDGET
        assert client.output.peak_bytes <= mcp_output.MAX_BYTES
        assert client.output.peak_frames <= mcp_output.MAX_FRAMES
        return {"active_requests": count, "frame_bytes_max": max(lengths), "delivered_bytes": sum(lengths),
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
            for i in range(samples):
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
                assert received == name
                elapsed.append((when - start) / 1000)
                task = client.host.requests[key]
                await client.cancel(key)
                await asyncio.gather(task, return_exceptions=True)
            assert not client.stream.release.is_set()
            assert not client.output.disconnected.done()
            client.stream.release.set()
            if (await client.stream.read())["error"]["code"] != mcp.OVERLOAD:
                raise AssertionError("Expected pre-dispatch overload")
    quantiles = statistics.quantiles(elapsed, n=100, method="inclusive")
    return {"samples": samples, "active_polls": mcp.ORDINARY_REQUESTS, "p50_us": round(statistics.median(elapsed), 1),
            "p95_us": round(quantiles[94], 1), "p99_us": round(quantiles[98], 1), "max_us": round(max(elapsed), 1)}


async def measure(samples=101):
    tracemalloc.start()
    try:
        memory = await large_replies()
        memory["python_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"python": platform.python_version(), "platform": platform.system(), "large_replies": memory,
            "control_to_mock_dispatch": await control_latency(samples)}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(measure()), indent=2))
