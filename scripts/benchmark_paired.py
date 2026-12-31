#!/usr/bin/env python3
"""Run offline performance checks against a trusted v0.5.0 archive from a Git checkout.

python -B scripts/benchmark_paired.py --baseline /path/to/v0.5.0 --candidate /path/to/tree --output report.json
"""

import argparse
import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
import json
from pathlib import Path
import platform
import sqlite3
import statistics
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ("tests/test_frontend_limits.py", "tests/test_service.py", "tests/helpers.py", "tests/fake_codex.py",
            "tests/__init__.py")
ORDER = "AB then BA per probe, baseline A, candidate B"


def turns(samples):
    """Only one worker runs at a time. IPC happens outside every timing interval."""
    for i in range(samples):
        print(i, flush=True)
        if input() != "go":
            raise ValueError("Lost paired benchmark coordinator")
        yield i


async def worker(tree, samples):
    sys.path[:0] = [str(ROOT / "scripts"), str(tree)]
    import benchmark_evidence
    import benchmark_frontend
    import benchmark_metrics
    import benchmark_pages
    import codex_local_mcp

    if Path(codex_local_mcp.__file__).resolve().parents[1] != tree:
        raise ValueError("Wrong source tree imported")
    benchmark_metrics.rounds = turns
    next(turns(1))
    report = {"frontend": await benchmark_frontend.measure(samples),
              "evidence": await benchmark_evidence.run(samples),
              "pages": await benchmark_pages.run(samples, pending=True)}
    print("done", flush=True)
    print(json.dumps(report))


@asynccontextmanager
async def isolated(tree, samples):
    from codex_local_mcp.probe_environment import probe_environment

    with tempfile.TemporaryDirectory(prefix="cmcp-perf-") as directory:
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-B", "-u", str(Path(__file__).resolve()), "--worker", str(tree), str(samples),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, cwd=directory,
            env=probe_environment(Path(directory)))
        try:
            yield process
        finally:
            if process.returncode is None:
                process.kill()
                await process.communicate()


async def interleave(trees, samples):
    async with asyncio.timeout(900), AsyncExitStack() as stack:
        workers = [await stack.enter_async_context(isolated(tree, samples)) for tree in trees.values()]
        markers = [await w.stdout.readline() for w in workers]
        while markers != [b"done\n", b"done\n"]:
            if markers[0] != markers[1] or not markers[0].strip().isdigit():
                raise ValueError("Worker exited or benchmark samples diverged")
            for i in ((0, 1) if int(markers[0]) % 2 == 0 else (1, 0)):
                workers[i].stdin.write(b"go\n")
                await workers[i].stdin.drain()
                markers[i] = await workers[i].stdout.readline()
        reports = {}
        for name, process in zip(trees, workers):
            data, _ = await process.communicate()
            if process.returncode:
                raise ValueError(f"{name} benchmark failed")
            reports[name] = json.loads(data)
        return reports


def timings(report):
    for value in report.values():
        if isinstance(value, dict):
            if "elapsed_us" in value:
                yield value
            else:
                yield from timings(value)


def checks(baseline, candidate, samples):
    before, after = baseline["frontend"]["large_replies"], candidate["frontend"]["large_replies"]
    control = candidate["frontend"]["control_to_mock_dispatch"]
    evidence, pages = candidate["evidence"], candidate["pages"]
    return {
        "samples": samples >= 101 and all(row["samples"] == len(row["elapsed_us"]) == samples
                                        for arm in (baseline, candidate) for row in timings(arm)),
        "complete_frames": after["active_requests"] == 12 and before["wire_sha256"] == after["wire_sha256"],
        "queue": after["queued_bytes_peak"] <= after["queued_bytes_limit"] <= 64 * 1024 * 1024,
        "allocation": after["python_peak_bytes"] * 10 <= before["python_peak_bytes"] * 11,
        "dispatch": control["active_polls"] == 8
            and statistics.quantiles(control["elapsed_us"], n=100, method="inclusive")[94] < 1000,
        "pinned": evidence["retained_handles"] == 1024 and evidence["handle_pinned_to_original"]
            and evidence["history_pinned_to_original"],
        "digest": all(evidence[k] == baseline["evidence"][k] for k in ("result_sha256", "first_reply_sha256")),
        "decode": evidence["first"]["largest_decode_bytes"] <= 16384,
        "page_ids": all(pages[k]["ids_sha256"] == baseline["pages"][k]["ids_sha256"]
                        for k in ("codex_list", "codex_events", "codex_subagents_1", "codex_subagents_50")),
        "list": pages["codex_list"]["vm_steps"] <= 200,
        "outcome": pages["codex_events"]["vm_steps"] <= 2500,
        "children": pages["codex_subagents_50"]["sql_statements"] <= 20,
        "inbox": all(row[key] == baseline["pages"][group][scope][key]
                     for group in ("pending_1_projects", "pending_64_projects")
                     for scope, row in pages[group].items() if isinstance(row, dict) for key in ("ids", "total")),
    }


def fingerprints(trees):
    if __package__ in (None, ""):
        from benchmark_catalog import digest, source_digest
    else:
        from .benchmark_catalog import digest, source_digest
    harness = {p.name: digest(p.read_bytes()) for p in sorted((ROOT / "scripts").glob("benchmark_*.py"))}
    for name, tree in trees.items():
        for test in FIXTURES:
            harness[f"{name}/{test}"] = digest((tree / test).read_bytes())
    harness["F19"] = digest((ROOT / "tests/fixtures/audit-v0.4.0/findings-workflows.json").read_bytes())
    return {"source_sha256": {name: source_digest(tree) for name, tree in trees.items()}, "harness_sha256": harness}


async def run(options, *, origin=None):
    if __package__ in (None, ""):
        from benchmark_catalog import verify_release
    else:
        from .benchmark_catalog import verify_release
    trees = {"baseline": options.baseline.resolve(), "candidate": options.candidate.resolve()}
    inputs = fingerprints(trees)
    report = {"python": sys.version, "platform": platform.platform(), "sqlite": sqlite3.sqlite_version,
              "samples": options.samples, "order": ORDER,
              "baseline_revision": verify_release(trees["baseline"]), **inputs}
    if origin is not None:
        report["origin"] = origin
    report.update(await interleave(trees, options.samples))
    if fingerprints(trees) != inputs:
        raise ValueError("A source tree or benchmark changed during the comparison")
    report["checks"] = checks(report["baseline"], report["candidate"], options.samples)
    with options.output.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return report


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        asyncio.run(worker(Path(sys.argv[2]), int(sys.argv[3])))
    else:
        sys.path.insert(0, str(ROOT))
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--baseline", type=Path, required=True)
        parser.add_argument("--candidate", type=Path, default=ROOT)
        parser.add_argument("--samples", type=int, default=101)
        parser.add_argument("--output", type=Path, required=True)
        args = parser.parse_args()
        if args.samples < 101 or args.output.exists():
            parser.error("Use at least 101 paired samples and a new output path")
        report = asyncio.run(run(args))
        if not all(report["checks"].values()):
            raise SystemExit(f"Review failed checks in {args.output}")
        print(f"Measured {args.samples} paired samples per timing probe. Review outliers in {args.output}")
