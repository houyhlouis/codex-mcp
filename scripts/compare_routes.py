#!/usr/bin/env python3
"""Compare a route change against two local, trusted source archives.

Run from the candidate tree, supplying --release <v0.4.0> --before <previous>
--output <directory>. Only scripted reachability and delivery are measured.
See trials for actual calls, resource charges, accepted effects and timings.
"""

import argparse
import json
import math
import random
import secrets
import statistics
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.routing import route_probe as probe
from scripts.routing.protocol import Arm, compact, load_arms, schedule

PROFILES = ("full", "core")
SOURCES = ("release", "before", "candidate")
# Compact SHA-256 manifest of codex_local_mcp/*.py at the audited v0.4.0.
RELEASE_SOURCE = "7df89f84c151c1a90054662076793f1a0ad76ad4d743d8d261cf50e681b97948"


def latency(values):
    return {"median_ms": statistics.median(values), "p95_ms": sorted(values)[math.ceil(.95 * len(values)) - 1]}


def summarize(rows, study):
    positives = [r for r in rows if r["group"] == "positive"]
    return {"passed": sum(not row["failures"] and not row.get("baseline_gap") for row in rows), "total": len(rows),
            "positive": len(positives), "positive_passed": sum(not r["failures"] for r in positives),
            "negative": sum(r["group"] == "negative" for r in rows),
            "reconnects": sum(len(r["loads"]) - 1 for r in rows),
            "positive_handoffs": sum(bool(r.get("authorized_handoff")) for r in positives),
            "restricted_refusals": sum(bool(r.get("refused")) for r in rows),
            "unavailable_settings": sum(bool(r.get("settings_unavailable")) for r in rows),
            "task_free_unavailable": sum(bool(r.get("task_free_unavailable")) for r in rows),
            "task_free_lookups": sum(bool(r.get("task_free_lookup")) for r in rows),
            "selected_skill_starts": sum(bool(r.get("selected")) for r in rows),
            "receipt_replays": sum(bool(r.get("replayed")) for r in rows),
            "redundant_native_calls": sum(len(r.get("redundant_native_calls", [])) for r in rows),
            "positive_mean_catalog_bytes": statistics.mean(r["catalog_bytes"] for r in positives),
            "positive_mean_instructions_bytes": statistics.mean(r["instructions_bytes"] for r in positives),
            "forms": sum(len(r.get("forms", [])) for r in rows),
            "issued_continuations": sum(bool(r.get("issued")) for r in rows),
            "consumed_continuations": sum(bool(r.get("consumed")) for r in rows),
            "denials": sum(r.get("decision") == "decline" for r in rows),
            "answers": sum(r.get("decision") == "answer" for r in rows),
            "intentional_rejections": sum(bool(c["expected_rejection"]) for r in rows
                                          if r["group"] != "positive" for c in r["calls"]),
            "unexpected_effects": sum(len(r["unexpected"]) for r in rows),
            "mean_calls_positive": statistics.mean(len(r["calls"]) for r in positives),
            "reply_latency": {case: latency([r["reply_ms"] for r in positives if r["case"] == case])
                              for case in study.positive} if all("reply_ms" in r for r in positives) else {},
            "latency": {case: latency([r["elapsed_ms"] for r in positives if r["case"] == case])
                        for case in study.positive}}


def pair(reports):
    """Check every case and receipt before drawing any aggregate conclusions."""
    frozen = load_arms()
    expected = reports["release"]
    repetitions = expected["repetitions"]
    comparison = expected.get("comparison", "delegation")
    study = probe.STUDIES[comparison]
    cells = {(profile, case, i) for profile in PROFILES for case in (*study.positive, *study.negative, *study.controls)
             for i in range(1, (repetitions if case in study.positive else 1) + 1)}
    metrics, errors, delays = {}, [], []
    indexed, historical = {}, []
    for source in SOURCES:
        report = reports[source]
        if report.get("comparison", "delegation") != comparison:
            raise ValueError("Mixed comparisons")
        for field in ("seed", "protocol", "python", "fake_sha256", "runner_sha256",
                      "prompts_sha256", "repetitions", "call_limit"):
            if report[field] != expected[field]:
                raise ValueError(f"Unmatched {field} in {source}")
        rows = report["trials"]
        index = {(r["profile"], r["case"], r["repetition"]): r for r in rows}
        if len(rows) != len(cells) or set(index) != cells:
            raise ValueError(f"Missing or duplicated observation in {source}")
        if source == "release" and report["source_sha256"] != RELEASE_SOURCE:
            raise ValueError("Release implementation differs from v0.4.0")
        indexed[source] = index
        metrics[source] = {}
        for profile, old in zip(PROFILES, ("B", "C")):
            baseline = frozen[old]
            surface = report["surfaces"][profile]
            if source == "release" and (report["measurements"][profile] != baseline.measurements()
                    or compact(surface) != probe.material(baseline)):
                raise ValueError("Release discovery differs from the frozen controls")
            arm = Arm(profile, **surface)
            visible = {tool["name"] for tool in arm.tools}
            if (study.old_name in visible) != (source != "candidate" and (profile == "full" or study.old_core)):
                raise ValueError(f"Incorrect {comparison} surface in {source}")
            if comparison == "options":
                legacy = {"codex_models", "codex_skills", "codex_capabilities"}
                wanted = {"codex_options"} if source == "candidate" else legacy if profile == "full" else {"codex_models"}
                if visible & (legacy | {"codex_options"}) != wanted:
                    raise ValueError(f"Incorrect options surface in {source} {profile}")
            if comparison == "organize":
                old_names = {"codex_rename", "codex_archive"}
                wanted = {"codex_organize"} if source == "candidate" else old_names
                if visible & (old_names | {"codex_organize"}) != (wanted if profile == "full" else set()):
                    raise ValueError(f"Incorrect organization surface in {source} {profile}")
            subset = [r for r in rows if r["profile"] == profile]
            for row in subset:
                for load in row["loads"]:
                    loaded = load["profile"]
                    if loaded in PROFILES:
                        seen = Arm(loaded, **report["surfaces"][loaded])
                    elif loaded in ("v0.4-full", "v0.4-core"):
                        # The legacy-core restart advice names the legacy-full
                        # profile. Charge the actual served instructions.
                        target = loaded.removeprefix("v0.4-")
                        old_arm = frozen["B" if target == "full" else "C"]
                        seen = Arm(target, old_arm.tools, report["legacy_instructions"][target])
                    else:
                        raise ValueError(f"Unexpected profile {loaded}")
                    if load["sha256"] != probe.digest(probe.material(seen, row["repetition"])):
                        raise ValueError(f"Unmatched tool order or instructions in {source}")
                if row["failures"]:
                    errors.append([source, profile, row["case"], row["repetition"], row["failures"]])
                if row.get("baseline_gap"):
                    historical.append([source, profile, row["case"], row["baseline_gap"]])
            metrics[source][profile] = {**report["measurements"][profile], **summarize(subset, study)}
    matched = 0
    for cell in sorted(cells):
        if not study.keyed or cell[1] in study.negative:
            continue
        if isinstance(study.keyed, tuple) and cell[1] not in study.keyed:
            continue
        keys = {indexed[src][cell].get("fingerprint") for src in SOURCES}
        if len(keys) != 1 or None in keys:
            errors.append(["fingerprint", *cell])
        else:
            matched += 1
    for profile in PROFILES:
        current = metrics["candidate"][profile]
        for other in ("release", "before"):
            previous = metrics[other][profile]
            if current["mean_calls_positive"] > previous["mean_calls_positive"]:
                errors.append(["more calls", profile, other])
            for metric in ("latency", "reply_latency"):
                for case, times in current[metric].items():
                    for kind, value in times.items():
                        old = previous[metric][case][kind]
                        if value - old > max(10, .25 * old):
                            label = kind if metric == "latency" else "reply_" + kind
                            delays.append([profile, other, case, label, old, value])
    return {"policy": "scripted", "comparison": comparison, "metrics": metrics,
            "fingerprint_matches": matched if study.keyed else None,
            "historical_gaps": historical,
            "source_sha256": {name: reports[name]["source_sha256"] for name in SOURCES},
            **{key: expected[key] for key in ("seed", "protocol", "repetitions", "python", "call_limit")},
            "failures": errors, "latency_flags": delays,
            "timing": "MCP call through reply and through native settlement, excluding fixture and discovery. "
                      "Flag median or nearest-rank p95 increases above max(10 ms, 25%)."}


def interleave(args, output):
    """Use one isolated interpreter per source and run one observation at a time."""
    order = random.Random(probe.SEED)
    study = probe.STUDIES[args.comparison]
    cells = schedule(PROFILES, study.positive, args.repetitions, probe.SEED)
    cells += schedule(PROFILES, (*study.negative, *study.controls), 1, probe.SEED)
    workers = {}
    with ExitStack() as stack:
        for source in SOURCES:
            command = [sys.executable, "-IB", probe.__file__, source, str(args.repetitions),
                       str(output / f"{source}.json"), args.comparison]
            workers[source] = stack.enter_context(subprocess.Popen(command, cwd=getattr(args, source),
                                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE))
        for cell in cells:
            for source in order.sample(SOURCES, len(SOURCES)):
                worker = workers[source]
                worker.stdin.write(compact(cell) + b"\n")
                worker.stdin.flush()
                if worker.stdout.readline().strip() != b"done":
                    raise RuntimeError(f"Incomplete observation for {source} {cell}")
        for source, worker in workers.items():
            worker.stdin.close()
            if worker.wait():
                raise RuntimeError(f"{source} did not finish")
    return {name: json.loads((output / f"{name}.json").read_bytes()) for name in SOURCES}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in SOURCES:
        parser.add_argument("--" + name, type=Path, required=name != "candidate", default=probe.ROOT)
    parser.add_argument("--repetitions", type=int, default=5)
    parser.add_argument("--comparison", choices=probe.STUDIES, default="delegation")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("repetitions must be positive")
    output = args.output.resolve()
    pilot = output / "pilot"
    pilot.mkdir(parents=True, exist_ok=True)
    reports = interleave(args, output)
    mapping = {}
    summary = pair(reports)
    for source, report in reports.items():
        mapping[source] = {}
        for profile, data in report["surfaces"].items():
            document = pilot / (secrets.token_hex(8) + ".json")
            document.write_bytes(compact(data))
            mapping[source][profile] = document.name
    (pilot / "prompts.json").write_bytes(probe.prompts(args.comparison).read_bytes())
    (output / "summary.json").write_bytes(compact({**summary, "pilot_files": mapping}))
    if summary["failures"]:
        raise SystemExit("Comparison failed. See summary.json.")


if __name__ == "__main__":
    main()
