"""Measure a clean candidate offline or replay a separately pinned local summary.

python -m scripts.check_measurements run ARTIFACTS NEW_DIR --baseline V050 --codex CODEX
python -m scripts.check_measurements verify ARTIFACTS DIR --baseline V050 --codex CODEX --sha256 SUMMARY_SHA256

Use trusted v0.5.0 sources, the archived Codex 0.180.0 binary, jsonschema
and the locked release tools. Both commands accept --counter PYTHON with
tiktoken 0.12.0 and a populated TIKTOKEN_CACHE_DIR.
Retain summary.json's digest separately. It binds the raw local observations,
but cannot authenticate their origin or establish model performance or cost.
"""

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import subprocess
import sys
from types import SimpleNamespace

from scripts import benchmark_catalog as catalog, benchmark_metrics, benchmark_paired as paired, release_artifacts
from scripts.quality.scores import ARCHIVE, ROOT, canonical, digest, parse, read, write
from scripts.routing.v4.design import positive, sha

ARMS = ("baseline", "candidate")
RELEASE = read(ARCHIVE / "release.json")
COUNTS = RELEASE["toolchain"]["historical_projection_counts"]
CACHE_KEY = "fb374d419588a4632f3f557e76b4b70aebbca790"
BPE_SHA256 = "446a9538cb6c348e3516120d7c08b09f57c36495e2acfffe59a5bf8b0cfb1a2d"
FIRST_REPLY = "5b70452053c6914bd394eb5aae7b36c89d4ac74a85025a82b77d615997e73a12"
F19 = read(ROOT / "tests/fixtures/audit-v0.4.0/findings-workflows.json")["F19"]["observed"]
SCOPE = {"scope": "local-synthetic", "model_evaluation": "unrun", "provider_usage": None,
         "formal_cost_gate": "open", "release_objective": "unverified"}


class InvalidMeasurement(ValueError):
    """Only fixed local descriptions may appear in the public diagnostic."""


def require(condition, reason):
    if not condition:
        raise InvalidMeasurement(reason)


def _encode():
    """Run only in the explicitly selected isolated counter interpreter."""
    import tiktoken
    import tiktoken.load
    from tiktoken_ext.openai_public import o200k_base
    from unittest.mock import patch

    require(tiktoken.__version__ == "0.12.0", "Unexpected counter version")
    cache = os.environ["TIKTOKEN_CACHE_DIR"]
    data = (Path(cache) / CACHE_KEY).read_bytes()
    require(cache and digest(data) == BPE_SHA256, "Missing or changed o200k_base vocabulary")
    # Bypass the cache loader entirely. Its ordinary miss/corruption path downloads data.
    with patch.object(tiktoken.load, "read_file_cached", return_value=data):
        encoder = tiktoken.Encoding(**o200k_base())
    print(json.dumps([len(encoder.encode(text)) for text in parse(sys.stdin.buffer.read())]))


def _count(counter, texts):
    worker = "import sys; sys.path.insert(0, sys.argv[1]); from scripts.check_measurements import _encode; _encode()"
    try:
        raw = subprocess.check_output([str(counter.absolute()), "-I", "-B", "-c", worker, str(ROOT)],
                                      input=canonical(texts), stderr=subprocess.DEVNULL, timeout=30,
                                      env={"TIKTOKEN_CACHE_DIR": os.environ["TIKTOKEN_CACHE_DIR"]})
    except (KeyError, OSError, subprocess.SubprocessError):
        raise InvalidMeasurement("Use tiktoken 0.12.0 and a populated o200k_base TIKTOKEN_CACHE_DIR") from None
    counts = parse(raw)
    require(type(counts) is list and len(counts) == len(texts) and all(map(positive, counts)),
            "Incomplete local counts")
    return counts


def _tokens(counter, texts):
    if counter is None:
        return None
    counts = _count(counter, texts)
    result = {"tiktoken": "0.12.0", "encoding": "o200k_base", "vocabulary_sha256": BPE_SHA256}
    for index, profile in enumerate(catalog.PROFILES):
        tools, instructions, new_tools, new_instructions = counts[index * 4:index * 4 + 4]
        require([tools, instructions] == COUNTS["0.5.0"][profile], "Historical counts differ")
        result[profile] = {"baseline": {"tools": tools, "instructions": instructions, "total": tools + instructions},
                           "candidate": {"tools": new_tools, "instructions": new_instructions,
                                         "total": new_tools + new_instructions},
                           "delta": new_tools + new_instructions - tools - instructions}
    return result


def _inputs(identity, trees, binary):
    with binary.open("rb") as stream:
        client = hashlib.file_digest(stream, "sha256").hexdigest()
    require(client == RELEASE["capture"]["client_binary_sha256"], "Wrong Codex binary")
    revision = catalog.verify_release(trees["baseline"], fixtures=paired.FIXTURES)
    inputs = paired.fingerprints(trees)
    require(revision == RELEASE["revision"] and inputs["source_sha256"]["candidate"] == identity["source_sha256"],
            "Wrong benchmark sources")
    probes = {name: digest((ROOT / "tests" / name).read_bytes())
              for name in ("catalog_client_probe.py", "mcp_client_probe.py", "test_input_guidance.py")}
    harness = {**inputs["harness_sha256"], **probes, "check_measurements.py": digest(Path(__file__).read_bytes())}
    origin = {"revision": identity["revision"], "tree": identity["tree"],
              "artifacts_sha256": digest(canonical(identity)), "client_version": COUNTS["client"],
              "baseline_revision": revision, "baseline_tree": RELEASE["tree"], "client_sha256": client,
              "source_sha256": inputs["source_sha256"], "harness_sha256": digest(canonical(harness))}
    common = {"origin": origin, "baseline_revision": revision, "source_sha256": inputs["source_sha256"],
              "python": sys.version, "platform": platform.platform()}
    return ({**common, "client_sha256": client, "client_matches_archive": True,
             "benchmark_sha256": inputs["harness_sha256"]["benchmark_catalog.py"],
             "probe_sha256": probes["catalog_client_probe.py"]},
            {**common, "harness_sha256": inputs["harness_sha256"], "order": paired.ORDER,
             "sqlite": sqlite3.sqlite_version})


def _expect(record, expected):
    require(canonical({key: record[key] for key in expected}) == canonical(expected), "Measurement mismatch")


def _projection(directory, profile, baseline, instructions):
    from tests.catalog_client_probe import check_projection

    raw = (directory / f"client-{profile}.json").read_bytes()
    tools = parse(raw)
    require(raw == catalog.compact(tools), "Changed projection encoding")
    if baseline:
        require(raw == (ARCHIVE / f"client-{profile}.json").read_bytes(), "Wrong archived client projection")
    source = read(directory / f"wire-{profile}-{catalog.MODERN}.json")
    check_projection(source["result"]["tools"], tools, profile)
    return ({"tools": len(tools), "bytes": len(raw), "sha256": digest(raw), "instructions_present": [True, True]},
            [raw.decode(), instructions.decode()])


def _discovery(directory, report, identity, samples):
    archive = read(ARCHIVE / "measurements.json")
    projections, texts, failures, outside = {}, [], [], []
    require(report["pairs"].keys() == {f"{p}-{v}" for p in catalog.PROFILES for v in catalog.VERSIONS},
            "Incomplete catalog coverage")
    for profile in catalog.PROFILES:
        for arm in ARMS:
            base = arm == "baseline"
            folder = directory / arm
            instructions = (folder / f"instructions-{profile}.txt").read_bytes()
            pins = (archive if base else identity["profiles"])[profile]
            require(digest(instructions) == pins["instructions_sha256"], "Changed instructions")
            for version in catalog.VERSIONS:
                key = f"{profile}-{version}"
                row = report["pairs"][key][arm]
                hello, wire = ((folder / f"{kind}-{key}.json").read_bytes() for kind in ("hello", "wire"))
                pin = pins["revisions"][version]
                require(digest(hello) == pin["hello_frame_sha256" if base else "hello_sha256"]
                        and digest(wire) == pin["stdio_frame_sha256" if base else "frame_sha256"]
                        and parse(hello)["result"]["instructions"].encode() == instructions, "Discovery bytes changed")
                times, peaks = row["elapsed_ns"], row["traced_bytes"]
                require(len(times) == len(peaks) == samples and all(map(positive, times + peaks))
                        and min(peaks) >= len(wire), "Missing catalog timing or allocation samples")
                _expect(row, {**catalog.check_frame(wire, profile, version, baseline=base),
                              "hello_sha256": digest(hello), "hello_bytes": len(hello),
                              "instructions_sha256": digest(instructions), "instructions_bytes": len(instructions),
                              **catalog.statistics_for(times, peaks)})
            projection, strings = _projection(folder, profile, base, instructions)
            projections[f"{arm}-{profile}"] = projection
            texts.extend(strings)
        for version in catalog.VERSIONS:
            key = f"{profile}-{version}"
            rows = report["pairs"][key]
            margins = catalog.margins(rows)
            _expect(rows, margins)
            if not all(margins.values()):
                outside.append(key)
                failures.extend(f"{key}/{name}" for name, ok in margins.items() if not ok)
    _expect(report, {"projections": projections, "outside_margins": outside})
    fields = ("frame_bytes", "frame_sha256", "instructions_bytes", "instructions_sha256", "p50_ms", "p95_ms",
              "python_peak_bytes")
    for profile in catalog.PROFILES:
        for arm in ARMS:
            row = report["pairs"][f"{profile}-{catalog.MODERN}"][arm]
            projections[f"{arm}-{profile}"]["discovery"] = {"protocol": catalog.MODERN, **{k: row[k] for k in fields}}
    return projections, texts, failures


def _timings(arm, samples):
    """Require every probe by name. A recursive search alone misses deleted observations."""
    frontend, evidence, pages = arm["frontend"], arm["evidence"], arm["pages"]
    rows = {"dispatch": frontend["control_to_mock_dispatch"],
            **{k: frontend["serialization"][k] for k in ("text_fallback", "frame_encoding")},
            **{k: evidence["rebuild_cpu"][k] for k in ("range_scan", "digest_check")}}
    measured = {k: evidence[k] for k in ("first", "late", "first_after_reopen", "rebuild", "terminal_poll",
                                         "poll_after_1024_active_revisions")}
    measured.update({k: pages[k] for k in ("codex_list", "codex_events", "codex_subagents_1", "codex_subagents_50")})
    for projects in (1, 64):
        group = pages[f"pending_{projects}_projects"]
        _expect(group, {"pending": 4096, "projects": projects, "tasks": 256, "requests_limit": 5})
        for scope in ("global", "global_exact", "exact", "exact_batch", "root", "subtree", "overlapping_batch",
                      "after_write", "inaccessible"):
            if projects == 64 or scope != "inaccessible":
                measured[f"{projects}/{scope}"] = group[scope]
    fields = ("largest_decode_bytes", "python_peak_bytes", "response_bytes",
              "total_decoded_bytes", "sql_statements", "vm_steps")
    for row in measured.values():
        require(all(positive(row[k]) for k in fields), "Missing work data")
    rows.update(measured)
    require(len(list(paired.timings(arm))) == len(rows), "Unexpected timing inventory")
    result = {}
    for name, row in rows.items():
        elapsed = row["elapsed_us"]
        require(isinstance(elapsed, list) and len(elapsed) == samples
                and all(type(t) in (int, float) and t > 0 for t in elapsed), "Incomplete elapsed times")
        _expect(row, benchmark_metrics.latency(elapsed))
        result[name] = (statistics.median(elapsed), statistics.quantiles(elapsed, n=100, method="inclusive")[94])
    return result


def _performance(trees, report, samples):
    results, timings = {}, {}
    for name, tree in trees.items():
        arm = report[name]
        frontend, evidence, pages = arm["frontend"], arm["evidence"], arm["pages"]
        version = RELEASE["tag"][1:] if name == "baseline" else release_artifacts.RELEASE
        for section in (frontend, evidence, pages):
            _expect(section, {"version": version, "python": platform.python_version()})
        for section in (evidence, pages):
            _expect(section, {"sqlite": sqlite3.sqlite_version, "samples": samples})
        _expect(frontend, {"platform": platform.system()})
        files = (tree / "codex_local_mcp").glob("*.py")
        _expect(pages, {"source_sha256": {p.name: digest(p.read_bytes()) for p in files},
                        "historical_tasks": 10000, "retained_handles": 1024, "start_position": 9500})
        burst = frontend["large_replies"]
        require(all(positive(burst[k]) for k in ("queued_bytes_peak", "queued_bytes_limit", "python_peak_bytes"))
                and sha(burst["wire_sha256"]) and sha(evidence["result_sha256"])
                and all(type(evidence[k]) is bool for k in ("handle_pinned_to_original", "history_pinned_to_original"))
                and all(sha(pages[k]["ids_sha256"]) for k in ("codex_list", "codex_events",
                                                               "codex_subagents_1", "codex_subagents_50")),
                "Missing release measurements")
        timings[name] = _timings(arm, samples)
        p50, p95 = timings[name]["dispatch"]
        results[name] = {"queued_bytes_peak": burst["queued_bytes_peak"],
                         "python_peak_bytes": burst["python_peak_bytes"],
                         "dispatch_p50_us": round(p50, 3), "dispatch_p95_us": round(p95, 3),
                         "largest_decode_bytes": evidence["first"]["largest_decode_bytes"],
                         "list_vm_steps": pages["codex_list"]["vm_steps"],
                         "outcome_vm_steps": pages["codex_events"]["vm_steps"],
                         "children_sql": pages["codex_subagents_50"]["sql_statements"]}
    checks = paired.checks(report["baseline"], report["candidate"], samples)
    _expect(report, {"checks": checks})
    failures = [name for name, ok in checks.items() if ok is not True]
    for key, pin in (("first_reply_sha256", FIRST_REPLY), ("result_sha256", F19["result_sha256"])):
        if report["candidate"]["evidence"][key] != pin:
            failures.append(key)
    for probe, before in timings["baseline"].items():
        for label, a, b in zip(("p50", "p95"), before, timings["candidate"][probe], strict=True):
            if b > a + max(10000, a * 0.1):
                failures.append(f"{probe}/{label}")
    return results, failures


def _summary(directory, trees, identity, inputs, samples, counter):
    raw = [(directory / path).read_bytes() for path in ("catalog/report.json", "paired.json")]
    delivery, performance = map(parse, raw)
    for report, expected in zip((delivery, performance), inputs, strict=True):
        _expect(report, {**expected, "samples": samples})
    projections, texts, failures = _discovery(directory / "catalog", delivery, identity, samples)
    results, budgets = _performance(trees, performance, samples)
    failures.extend(budgets)
    return {"format": 1, **SCOPE, **inputs[0]["origin"], "samples": samples,
            "status": "outside_margins" if failures else "passed", "failures": sorted(failures),
            "python": platform.python_version(), "sqlite": sqlite3.sqlite_version, "platform": platform.system(),
            "catalog_report_sha256": digest(raw[0]), "paired_report_sha256": digest(raw[1]),
            "projections": projections, "projected_tokens": _tokens(counter, texts), "performance": results}


def execute(args):
    directory, binary = args.directory, args.codex.resolve()
    trees = {"baseline": args.baseline.resolve(), "candidate": ROOT}
    target = directory / "summary.json"
    run = args.command == "run"
    if run:
        samples = args.samples
    else:
        require(sha(args.sha256), "Supply the separately retained digest")
        samples = read(target, args.sha256)["samples"]
    require(positive(samples) and samples >= 101, "Need at least 101 samples")
    if run and args.counter:
        _count(args.counter, [])  # Check the offline dependency and vocabulary before a lengthy run.
    identity = release_artifacts.verify(args.artifacts)
    inputs = _inputs(identity, trees, binary)
    if run:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        options = SimpleNamespace(**trees, codex=binary, samples=samples, output=directory / "catalog")
        asyncio.run(catalog.benchmark(options, origin=inputs[0]["origin"]))
        options.output = directory / "paired.json"
        asyncio.run(paired.run(options, origin=inputs[0]["origin"]))
    summary = _summary(directory, trees, identity, inputs, samples, args.counter)
    _expect(identity, release_artifacts.checkout())
    require(_inputs(identity, trees, binary) == inputs, "Changed inputs during the run")
    if run:
        pin = write(target, summary)
    else:
        pin = digest(canonical(summary))
        require(pin == args.sha256 and target.read_bytes() == canonical(summary), "Changed observations")
    return {**summary, "summary_sha256": pin}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("run", "verify"):
        sub = commands.add_parser(command)
        sub.add_argument("artifacts", type=Path)
        sub.add_argument("directory", type=Path)
        sub.add_argument("--baseline", type=Path, required=True)
        sub.add_argument("--codex", type=Path, required=True)
        sub.add_argument("--counter", type=Path)
        if command == "run":
            sub.add_argument("--samples", type=int, default=101)
        else:
            sub.add_argument("--sha256", required=True)
    args = parser.parse_args(argv)
    try:
        result = execute(args)
    except Exception as exc:
        # Never echo a file path, CLI response or supplied report fragment.
        reason = str(exc) if isinstance(exc, InvalidMeasurement) else "measurement_or_input_mismatch"
        result = {**SCOPE, "status": "invalid", "reason": reason}
    print(canonical(result).decode())
    return 0 if result["status"] == "passed" else 2


if __name__ == "__main__":
    raise SystemExit(main())
