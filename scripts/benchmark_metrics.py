"""Measure one operation at a time, keeping instrumentation out of latency samples."""

import json
import statistics
import time
import tracemalloc
from unittest.mock import patch

from codex_local_mcp.results import encoded_size


def rounds(samples):
    """The paired runner replaces this iterator in its two isolated workers."""
    return range(samples)


def latency(elapsed):
    percentiles = statistics.quantiles(elapsed, n=100, method="inclusive")
    return {"samples": len(elapsed), "p50_us": round(statistics.median(elapsed), 1),
            "p95_us": round(percentiles[94], 1), "p99_us": round(percentiles[98], 1),
            "max_us": round(max(elapsed), 1), "elapsed_us": elapsed}


async def measure(harness, operation, samples, *, prepare=None, verify=None):
    """The optional async setup runs before each independently instrumented request."""
    if prepare is None:
        async def prepare():
            pass

    def check(reply):
        if verify is not None:
            verify(reply)

    await prepare()
    raw_decode = json.JSONDecoder.raw_decode
    sizes = []

    def decode(decoder, data, idx=0):
        value, end = raw_decode(decoder, data, idx)
        sizes.append(len(data[idx:end].encode()))
        return value, end

    # Include direct raw_decode calls during an old revision's one-time rebuild.
    with patch.object(json.JSONDecoder, "raw_decode", decode):
        reply = await operation()
    check(reply)
    metrics = {"largest_decode_bytes": max(sizes, default=0), "total_decoded_bytes": sum(sizes),
               "response_bytes": encoded_size(reply)}
    await prepare()
    tracemalloc.start()
    try:
        reply = await operation()
        metrics["python_peak_bytes"] = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    check(reply)

    await prepare()
    db = harness.store.db
    steps = statements = 0

    def trace(statement):
        nonlocal statements
        statements += 1

    def step():
        nonlocal steps
        steps += 1
        return 0

    db.set_trace_callback(trace)
    db.set_progress_handler(step, 1)
    try:
        reply = await operation()
    finally:
        db.set_trace_callback(None)
        db.set_progress_handler(None, 0)
    check(reply)
    metrics.update(sql_statements=statements, vm_steps=steps)

    elapsed = []
    for _ in rounds(samples):
        await prepare()
        start = time.perf_counter_ns()
        reply = await operation()
        elapsed.append((time.perf_counter_ns() - start) / 1000)
        check(reply)
    metrics.update(latency(elapsed))
    return metrics
