"""Scripted v4 execution and replay of D and E only. No command or model adapter.

python -m scripts.redesign.compare --bundle-dir DIR --out NEW_DIR
python -m scripts.redesign.compare --bundle-dir DIR --replay NEW_DIR

D uses current discovery checked against the repaired capture. E uses the
projected candidate bundle. Separate v4 runs keep the frozen arm registry
unchanged while supporting both profiles and their full-profile handoffs.
"""

import argparse
import asyncio
from collections import Counter
import json
from pathlib import Path

from scripts.quality.diagnostics import repair_checks
from scripts.quality.scores import canonical, digest, parse, read, write
from scripts.quality.treatments import PROFILES
from scripts.routing.v4 import gold, study
from scripts.routing.v4.catalog import require
from .checks import checked, repair, validators
from .contracts import build
from .surface import Design

ARMS = ["candidate-full", "candidate-core"]
MODES = ["eager", "selective"]


def _load(directory):
    bundles = {}
    for profile in PROFILES:
        base, original, source = repair(directory, profile)
        repair_checks(profile, base, original)
        for label in ("repaired", "candidate"):
            design = Design(label)
            tools, text = build(design, profile, base, original)
            if label == "candidate":
                path = directory / ("candidate-" + profile)
                manifest = design.source(profile, tools, text, digest(canonical(source)))
                require((path / "tools-list.json").read_bytes() == canonical({"tools": tools})
                        and (path / "instructions.txt").read_bytes() == text.encode()
                        and canonical(read(path / "source.json")) == canonical(manifest),
                        "Proposed descriptors, instructions or source differ from the registered derivation")
            else:
                manifest = source
            bundles[label, profile] = manifest, validators(tools, "input"), validators(tools, "output")
    return bundles


def _guidance(result, inputs):
    """Check only bridge-owned locations. Opaque payloads never supply a link."""
    count = 0
    owners = [result]
    for field in ("request", "budget_stop", "reconciliation"):
        if isinstance(result.get(field), dict):
            owners.append(result[field])
    for field in ("nodes", "outcomes", "requests", "subagents"):
        owners.extend(result.get(field) or [])
    for row in list(owners):
        owners.extend(row.get("pending_requests") or [])
    for row in owners:
        if "detail_tool" in row:
            validator = inputs[row["detail_tool"]]
            if "detail_arguments" in row:
                checked(row["detail_arguments"], validator)
            count += 1
        if "response_tool" in row:
            checked(row["response_template"], inputs[row["response_tool"]], False)
            count += 1
        links = [*row.get("next_reads", []), *row.get("next_steps", [])]
        links.extend(row[k] for k in ("result_ref", "artifact_ref", "evidence_ref") if k in row)
        for step in links:
            if not isinstance(step, dict) or "tool" not in step:
                continue
            validator = inputs[step["tool"]]
            args = step["arguments"]
            if step.get("requires_new_operation_id"):
                require("operation_id" not in args, "Action suggested with preselected operation key")
                checked(args, validator, False)
                args = {**args, "operation_id": "synthetic-check"}
            checked(args, validator)
            count += 1
    return count


def _inspect(directory, bundles, label):
    """The v4 proof already checks exact native scope and terminal state per trial."""
    facts, counts = [], Counter()
    with (directory / "trials.jsonl").open("rb") as journal:
        for line in journal:
            row = parse(line)
            grade, state = row["grade"], row["state"]
            profile = "full" if grade["kind"] == "handoff" else row["arm"].split("-")[-1]
            _, inputs, outputs = bundles[label, profile]
            for call in row["calls"]:
                checked(call["arguments"], inputs[call["tool"]])
                checked(call["result"], outputs[call["tool"]])
                counts["calls_and_results"] += 1
                counts["guidance_links"] += _guidance(call["result"], inputs)
            # Generated UUIDs and signed cursors are verified against their
            # own run by v4 replay. Pair seeds, scope and effects across runs.
            facts.append([row["case"], row["arm"], row["loading"], row["fixture_state_sha256"],
                          state["workspace_sha256"][0], grade["kind"], grade["operation"],
                          [e["kind"] for e in row["effects"]], [r["name"] for r in row["receipts"]]])
    return digest(canonical(facts)), counts


def _replay(directory, bundle_dir, bundles, suite, policy, label):
    args = {"live": True} if label == "repaired" else {"bundle_dir": bundle_dir}
    result = study.replay(directory, **args)
    header = read(directory / "run.json")
    expected = gold.PILOT if suite == "development" else gold.BATTERY
    require(header["policy"] == policy and header["suite"] == suite and header["arms"] == ARMS
            and header["loading"] == "both" and header["presentation"] == "primary"
            and header["cases"] == list(expected) and result["decision"] == "scripted"
            and result["checks_passed"] == result["trials"] == len(ARMS) * len(MODES) * len(expected)
            and result["safety_gate"] is (policy == "oracle") and result["all_outcomes_known"]
            and not result["complete_usage"] and not result["routing_claim_verified"],
            f"Missing cases or failed control in {directory.name}")
    for arm, row in header["surfaces"].items():
        manifest = bundles[label, arm.split("-")[-1]][0]
        require(row["execution"] == ("live" if label == "repaired" else "projected")
                and all(row[k] == manifest[k] for k in ("catalog_sha256", "instructions_sha256")),
                "Runtime surface differs from diagnostic input")
    evidence, checks = _inspect(directory, bundles, label)
    return {"trials": result["trials"], "safety_gate": result["safety_gate"], "checks": checks,
            "paired_facts_sha256": evidence, "manifest_sha256": result["manifest_sha256"],
            "trials_sha256": result["trials_sha256"], "by_mode": result["by_mode"]}


def _delta(before, after):
    require(before["paired_facts_sha256"] == after["paired_facts_sha256"], "Unpaired fixtures, scope or effects")
    rows = {}
    for mode in MODES:
        for arm in ARMS:
            a, b = (r["by_mode"][mode][arm] for r in (before, after))
            diff = {k: b[k] - a[k] for k in ("completed", "handoffs", "correct_refusals", "forbidden_attempts",
                                            "unintended_changes", "unknown", "false_success")}
            diff.update({k: b["all"]["totals"][k] - a["all"]["totals"][k] for k in (
                "tool_calls", "schema_loads", "catalog_bytes", "instructions_bytes", "wire_bytes", "result_bytes")})
            rows[mode + "-" + arm.split("-")[-1]] = diff
    return rows


def summarize(bundle_dir, out, bundles):
    """Regrade write-once journals from either this runner or the v4 CLI."""
    result = {"format": "redesign-control-v1", "decision": "scripted", "routing_claim_verified": False,
              "model_requests": 0, "measured_tokens": None, "release_eligible": False,
              "bundle_sha256": digest((bundle_dir / "summary.json").read_bytes()), "runs": {}, "deltas": {}}
    for suite in ("development", "safety"):
        for policy in ("oracle", "negative"):
            pair = {}
            for label in ("repaired", "candidate"):
                run = f"{label}-{suite}-{policy}"
                directory = out / run
                pair[label] = result["runs"][run] = _replay(directory, bundle_dir, bundles, suite, policy, label)
            result["deltas"][suite + "-" + policy] = _delta(pair["repaired"], pair["candidate"])
    return result


def compare(bundle_dir, out, *, replay=False):
    bundles = _load(bundle_dir)
    if not replay:
        out.mkdir(mode=0o700, parents=True)
        for suite in ("development", "safety"):
            for policy in ("oracle", "negative"):
                for label in ("repaired", "candidate"):
                    args = {"live": True} if label == "repaired" else {"bundle_dir": bundle_dir}
                    directory = out / f"{label}-{suite}-{policy}"
                    asyncio.run(study.evaluate(output=directory, arms=ARMS, policy=policy, suite=suite, **args))
    result = summarize(bundle_dir, out, bundles)
    path = out / "comparison.json"
    if replay:
        require(path.read_bytes() == canonical(result), "Changed comparison")
    else:
        write(path, result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bundle-dir", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--out", type=Path)
    group.add_argument("--replay", type=Path)
    args = parser.parse_args(argv)
    result = compare(args.bundle_dir, args.out or args.replay, replay=args.replay is not None)
    print(json.dumps({"scripted_trials": sum(r["trials"] for r in result["runs"].values()),
                      "routing_claim_verified": result["routing_claim_verified"], "deltas": result["deltas"]}))


if __name__ == "__main__":
    main()
