#!/usr/bin/env python3
"""Compare two trusted same-name trees against frozen v0.5 discovery, offline.

Run python scripts/benchmark_catalog.py --baseline /path/to/v0.5.0 --output /new/path
with optional --candidate /path/to/tree and --codex /path/to/codex-0.180.0.
Real stdio latency excludes tracing. A separate process traces the same server
request through writer completion and must reproduce the actual frame bytes.
"""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import statistics
import subprocess
import sys
import tempfile
import time
import tracemalloc
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "tests" / "fixtures" / "audit-v0.5.0"
PROFILES = ("full", "core")
VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
MODERN = VERSIONS[-1]


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def source_digest(tree):
    files = [tree / "server.py", *sorted((tree / "codex_local_mcp").rglob("*.py"))]
    return digest(compact([(f.relative_to(tree).as_posix(), digest(f.read_bytes())) for f in files]))


def verify_release(tree, *, fixtures=()):
    """Verify the supplied baseline code against the pinned commit, even in a dirty checkout."""
    release = json.loads((ARCHIVE / "release.json").read_bytes())
    git = ["git", "--no-replace-objects", "-C", str(ROOT)]
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    revision = release["revision"]
    if subprocess.check_output([*git, "rev-parse", revision + "^{tree}"], env=env).decode().strip() != release["tree"]:
        raise ValueError("Wrong v0.5.0 Git tree")
    archive = subprocess.check_output([*git, "archive", "--format=zip", revision, "server.py", "codex_local_mcp",
                                       *fixtures], env=env)
    with zipfile.ZipFile(io.BytesIO(archive)) as files:
        paths = ["server.py", *sorted(p for p in files.namelist() if p.startswith("codex_local_mcp/") and p.endswith(".py"))]
        if source_digest(tree) != digest(compact([(p, digest(files.read(p))) for p in paths])):
            raise ValueError("Baseline code differs from v0.5.0")
        if any((tree / name).read_bytes() != files.read(name) for name in fixtures):
            raise ValueError("Baseline fixture differs from v0.5.0")
    return revision


def request(version, method, **params):
    if version == MODERN:
        params["_meta"] = {"io.modelcontextprotocol/protocolVersion": version,
                           "io.modelcontextprotocol/clientCapabilities": {}}
    return {"jsonrpc": "2.0", "id": "tools" if method == "tools/list" else method, "method": method, "params": params}


async def traces(samples):
    from codex_local_mcp.mcp import MCP, StdioOutput

    rows = {}
    for profile in PROFILES:
        for version in VERSIONS:
            server, output = MCP(None, profile), io.BytesIO()
            server.output = StdioOutput(output)
            if version != MODERN:
                server.version, server.ready = version, True
            message = request(version, "tools/list")
            try:
                await server._request(message)
                frame = output.getvalue()
                peaks = []
                for _ in range(samples):
                    output.seek(0)
                    output.truncate()
                    tracemalloc.start()
                    try:
                        await server._request(message)
                        peaks.append(tracemalloc.get_traced_memory()[1])
                    finally:
                        tracemalloc.stop()
                    if output.getvalue() != frame:
                        raise ValueError("Unstable traced frame")
                rows[f"{profile}-{version}"] = {"frame_sha256": digest(frame), "peaks": peaks}
            finally:
                await server.output.close()
    return rows


@asynccontextmanager
async def session(tree, profile, version):
    from codex_local_mcp.probe_environment import probe_environment
    from tests.helpers import temp_root, write_config

    with tempfile.TemporaryDirectory(prefix="discovery-", dir=temp_root()) as directory:
        base = Path(directory).resolve()
        state, config = base / "state", base / "config.toml"
        write_config(config, state, base / "absent")
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(tree / "server.py"), "--config", str(config), "serve", "--tool-profile", profile,
            cwd=base, env=probe_environment(base), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)

        async def exchange(message):
            process.stdin.write(message)
            await process.stdin.drain()
            return await process.stdout.readline()

        try:
            if version == MODERN:
                hello = request(version, "server/discover")
            else:
                hello = request(version, "initialize", protocolVersion=version, capabilities={},
                                clientInfo={"name": "snapshot", "version": "1"})
            greeting = await exchange(compact(hello) + b"\n")
            response = json.loads(greeting)
            if response.get("id") != hello["id"] or len(greeting) > 65536:
                raise ValueError("Invalid discovery frame")
            info = response["result"]
            if version != MODERN:
                if info["protocolVersion"] != version:
                    raise ValueError("Unsupported negotiated version")
                process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
            elif MODERN not in info["supportedVersions"]:
                raise ValueError("Modern discovery unavailable")
            listing = compact(request(version, "tools/list")) + b"\n"
            frame = await exchange(listing)
            for probe, code in ((request(version, "tools/list", cursor="invalid"), "invalid_arguments"),
                                (request(version, "tools/call", name="codex_review" if profile == "core"
                                         else "codex_delegate", arguments={}),
                                 "tool_not_in_profile" if profile == "core" else "invalid_arguments")):
                rejected = json.loads(await exchange(compact({**probe, "id": probe["method"]}) + b"\n"))
                if (rejected.get("id") != probe["method"] or "result" in rejected
                        or rejected["error"]["data"]["error"]["code"] != code):
                    raise ValueError(f"Unexpected response to {probe['method']}")
            yield greeting, frame, exchange, listing
            process.stdin.close()
            extra, stderr = await process.communicate()
            if process.returncode or extra or stderr or state.exists():
                raise ValueError("Unexpected startup, extra frame or stdio failure")
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()


def check_frame(frame, profile, version, *, baseline):
    wire = json.loads(frame)
    result = wire["result"]
    if wire != {"jsonrpc": "2.0", "id": "tools", "result": result} or frame != compact(wire) + b"\n":
        raise ValueError("Unexpected JSON-RPC envelope or encoding")
    tools = result["tools"]
    frozen = json.loads((ARCHIVE / f"tools-list-{profile}.json").read_bytes())["tools"]
    if [t["name"] for t in tools] != [t["name"] for t in frozen] or "nextCursor" in result:
        raise ValueError("Changed inventory, order or pagination")
    structured = version >= "2025-06-18"
    if any(("outputSchema" in t) != structured for t in tools):
        raise ValueError("Wrong output schema availability")
    if version == MODERN and (result["resultType"], result["cacheScope"], result["ttlMs"]) != ("complete", "private", 0):
        raise ValueError("Unexpected modern discovery metadata")
    cap = ((40000, 54000) if baseline else (45056, 61440))[structured]
    size = len(compact(result))
    if len(frame) > 65536 or size + (400 if version == MODERN else 0) > cap:
        raise ValueError("Delivery budget exceeded")
    if baseline:
        archived = json.loads((ARCHIVE / "measurements.json").read_bytes())[profile]["revisions"][version]
        if digest(frame) != archived["stdio_frame_sha256"]:
            raise ValueError("Baseline differs from frozen release")
    return {"frame_sha256": digest(frame), "frame_bytes": len(frame), "result_bytes": size,
            "result_sha256": digest(compact(result)),
            "headroom_bytes": cap - size, "tool_count": len(tools)}


def statistics_for(times, peaks):
    return {"p50_ms": statistics.median(times) / 1e6,
            "p95_ms": statistics.quantiles(times, n=100, method="inclusive")[94] / 1e6,
            "python_peak_bytes": max(peaks)}


def margins(rows):
    a, b = rows["baseline"], rows["candidate"]
    return {"memory_within_10_percent": b["python_peak_bytes"] * 10 <= a["python_peak_bytes"] * 11,
            "latency_within_margin": all(b[k] <= a[k] + max(10, 0.1 * a[k]) for k in ("p50_ms", "p95_ms"))}


async def pair(trees, profile, version, output, samples, traced):
    key = f"{profile}-{version}"
    rows, sessions = {}, {}
    async with asyncio.timeout(90), AsyncExitStack() as stack:
        for arm, tree in trees.items():
            hello, frame, exchange, listing = await stack.enter_async_context(session(tree, profile, version))
            sessions[arm] = (frame, exchange, listing)
            row = rows[arm] = check_frame(frame, profile, version, baseline=arm == "baseline")
            if arm == "baseline":
                frozen = json.loads((ARCHIVE / "measurements.json").read_bytes())[profile]["revisions"][version]
                if digest(hello) != frozen["hello_frame_sha256"]:
                    raise ValueError("Baseline handshake differs from the archive")
            allocation = traced[arm][key]
            if allocation["frame_sha256"] != row["frame_sha256"]:
                raise ValueError("Trace does not match real stdio")
            instructions = json.loads(hello)["result"]["instructions"].encode()
            if arm == "candidate" and len(instructions) > {"full": 3000, "core": 2200}[profile]:
                raise ValueError("Instruction budget exceeded")
            row.update(hello_sha256=digest(hello), hello_bytes=len(hello), instructions_sha256=digest(instructions),
                       instructions_bytes=len(instructions), elapsed_ns=[], traced_bytes=allocation["peaks"])
            for label, raw in (("hello", hello), ("wire", frame)):
                (output / arm / f"{label}-{key}.json").write_bytes(raw)
            if version == MODERN:
                (output / arm / f"instructions-{profile}.txt").write_bytes(instructions)
        for index in range(samples):
            for arm in (reversed(trees) if index % 2 else trees):
                frame, exchange, listing = sessions[arm]
                # A response may be readable before the server's writer
                # callback retires its ID. Never reuse it for another call.
                serial = f'"id":"{index:05d}"'.encode()
                query = listing.replace(b'"id":"tools"', serial, 1)
                expected = frame.replace(b'"id":"tools"', serial, 1)
                start = time.perf_counter_ns()
                raw = await exchange(query)
                elapsed = time.perf_counter_ns() - start
                if raw != expected:
                    raise ValueError(f"Incomplete or unstable frame for {arm} {key} sample {index}")
                rows[arm]["elapsed_ns"].append(elapsed)
    for row in rows.values():
        row.update(statistics_for(row["elapsed_ns"], row["traced_bytes"]))
    rows.update(margins(rows))
    return rows


async def benchmark(args, *, origin=None):
    trees = {"baseline": args.baseline.resolve(), "candidate": args.candidate.resolve()}
    output = args.output
    output.mkdir(parents=True, exist_ok=False)
    report = {"python": sys.version, "platform": platform.platform(), "samples": args.samples,
              "baseline_revision": verify_release(trees["baseline"]),
              "benchmark_sha256": digest(Path(__file__).read_bytes()), "source_sha256": {}, "pairs": {}}
    if origin is not None:
        report["origin"] = origin
    if args.codex:
        report["probe_sha256"] = digest((ROOT / "tests" / "catalog_client_probe.py").read_bytes())
        with args.codex.open("rb") as binary:
            report["client_sha256"] = hashlib.file_digest(binary, "sha256").hexdigest()
        release = json.loads((ARCHIVE / "release.json").read_bytes())
        report["client_matches_archive"] = report["client_sha256"] == release["capture"]["client_binary_sha256"]
        report["projections"] = {}
    traced = {}
    for arm, tree in trees.items():
        (output / arm).mkdir()
        report["source_sha256"][arm] = source_digest(tree)
        traced[arm] = json.loads(subprocess.check_output(
            [sys.executable, "-I", str(Path(__file__).resolve()), "--trace", str(tree), str(args.samples)], timeout=240))
    for profile in PROFILES:
        for version in VERSIONS:
            key = f"{profile}-{version}"
            report["pairs"][key] = await pair(trees, profile, version, output, args.samples, traced)
        if args.codex:
            from tests.catalog_client_probe import capture
            for arm, tree in trees.items():
                projection = await capture(args.codex, tree, profile, output / arm)
                raw = (output / arm / f"client-{profile}.json").read_bytes()
                if arm == "baseline" and raw != (ARCHIVE / f"client-{profile}.json").read_bytes():
                    raise ValueError("Client differs from archived projection")
                report["projections"][f"{arm}-{profile}"] = {**projection, "sha256": digest(raw)}
    if report["source_sha256"] != {arm: source_digest(tree) for arm, tree in trees.items()}:
        raise ValueError("Implementation changed during comparison")
    failures = [key for key, row in report["pairs"].items()
                if not (row["memory_within_10_percent"] and row["latency_within_margin"])]
    report["outside_margins"] = failures
    (output / "report.json").write_bytes(compact(report) + b"\n")
    return report


if __name__ == "__main__":
    if sys.argv[1:2] == ["--trace"]:
        sys.path.insert(0, sys.argv[2])
        print(json.dumps(asyncio.run(traces(int(sys.argv[3])))))
    else:
        sys.path.insert(0, str(ROOT))
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--baseline", type=Path, required=True)
        parser.add_argument("--candidate", type=Path, default=ROOT)
        parser.add_argument("--samples", type=int, default=101)
        parser.add_argument("--output", type=Path, required=True)
        parser.add_argument("--codex", type=Path)
        options = parser.parse_args()
        if options.samples < 101:
            parser.error("Use at least 101 paired samples")
        report = asyncio.run(benchmark(options))
        path = options.output / "report.json"
        if failures := report["outside_margins"]:
            raise SystemExit(f"Review out-of-margin pairs in {path}: {', '.join(failures)}")
        print(f"Verified {len(report['pairs'])} comparisons at {options.samples} samples each in {path}")
