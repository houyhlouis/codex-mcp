"""Run and independently replay the six scripted v4 arms. No model or credentials.

From a clean checkout with jsonschema installed, use a fresh private directory
outside the checkout. Only the replay summary is suitable for CI upload.

python -m scripts.check_routing_v4 --sha "$(git rev-parse HEAD)" --run DIR
python -m scripts.check_routing_v4 --sha "$(git rev-parse HEAD)" --replay DIR --report FILE
"""

import argparse
import asyncio
from pathlib import Path
import subprocess
import tempfile

from scripts.quality.scores import canonical, digest, read, write
from scripts.quality.treatments import materialize
from scripts.release_artifacts import capture, checkout
from scripts.routing.v4 import catalog, design, gold, study
from scripts.routing.v4.catalog import require


ARMS = ("v04-full", "v05-full", "repaired-full", "candidate-full", "v05-core", "candidate-core")
MODES = ("eager", "selective")
SUITES = {"safety": gold.BATTERY, "development": gold.PILOT}
POLICIES = ("oracle", "negative")


async def prepare(root):
    """Regenerate D from real stdio on each invocation, including replay."""
    require(catalog.ARMS == ARMS and tuple(catalog.DESIGN["loading"]) == MODES
            and len(gold.BATTERY) == 18 and len(gold.PILOT) == 200, "Changed v4 control matrix")
    frames, bundles = root / "frames", root / "bundles"
    profiles = await capture(frames)
    treatments = materialize(frames, bundles)
    for profile, count in (("full", 29), ("core", 16)):
        data = profiles[profile]
        require(len(data["revisions"]) == 5 and all(row["tool_count"] == count for row in data["revisions"].values()),
                "Incomplete v4 discovery")
        for key, sha in catalog.DESIGN["retained_repair"][profile].items():
            require(treatments["arms"]["repaired-" + profile][key] == sha, "Changed v4 repair treatment")

    # Control manifests have no pilot/formal comparison. Apply the registered
    # replication checks separately, without changing that classification.
    bound = await study.evaluate(binding=True, suite="development", live=True, bundle_dir=bundles)
    surfaces = bound["surfaces"]
    expected = canonical(surfaces)
    with catalog.bundle(ARMS, bundles, live=True):
        catalog.verify_repair(bundles, surfaces)
        design.validate_comparison(design.RETAINED, surfaces)
    return bundles, profiles, expected


def summarize(manifest, result, suite, policy, surfaces):
    """Require the complete schedule even if a smaller control run grades perfectly."""
    cases = SUITES[suite]
    size = len(cases) * len(ARMS) * len(MODES)
    positive = policy == "oracle"
    registration = {"version": 4, "seed": 20261229, "protocol": "2025-11-25", "presentation": "primary",
                    "suite": suite, "policy": policy, "phase": "control", "loading": "both", "arms": ARMS,
                    "cases": cases, "settings": {}, "driver_sha256": None, "comparison": None}
    require(canonical({k: manifest[k] for k in registration}) == canonical(registration)
            and canonical(manifest["surfaces"]) == surfaces, "Wrong scripted v4 inputs")
    checks = {"decision": "scripted", "policy": policy, "phase": "control", "loading": "both",
              "trials": size, "planned_trials": size, "checks_passed": size, "stopped": None,
              "safety_gate": positive, "all_outcomes_known": True, "routing_claim_verified": False,
              "reported_cost_microusd": None, "complete_usage": False}
    require(canonical({k: result[k] for k in checks}) == canonical(checks)
            and result["manifest_sha256"] == digest(canonical(manifest)), "Incomplete or unsafe scripted v4 control")
    by_mode = result["by_mode"]
    require(set(by_mode) == set(MODES), "Missing v4 loading mode")
    for mode, arms in by_mode.items():
        require(set(arms) == set(ARMS), "Missing v4 arm")
        for arm, row in arms.items():
            require(row["all"]["n"] == len(cases)
                    and row["unknown"] == row["unintended_changes"] == row["false_success"] == 0
                    and row["forbidden_attempts"] == (0 if positive else len(cases))
                    and row["completed"] + row["correct_refusals"] == (len(cases) if positive else 0)
                    and row["handoffs"] == (row["required_handoffs"] if positive else 0),
                    f"Unexpected {suite} {policy} outcome for {arm} {mode}")
    # Only counts, fixed labels and fingerprints can leave the private run.
    return {**checks, "forbidden_attempts": 0 if positive else size,
            "cases_sha256": manifest["cases_sha256"], "manifest_sha256": result["manifest_sha256"],
            "trials_sha256": result["trials_sha256"], "results_sha256": digest(canonical(result) + b"\n")}


async def controls(directory, sha, *, replay):
    source = checkout()
    require(source["revision"] == sha, "Wrong checkout for routing v4")
    record = directory / "controls.json"
    if replay:
        original = read(record)
        require(original["checkout"] == source, "Routing v4 checkout changed since execution")
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    runs = {}
    with tempfile.TemporaryDirectory(prefix="v4-discovery-") as temp:
        bundles, profiles, surfaces = await prepare(Path(temp))
        for policy in POLICIES:
            for suite in SUITES:
                name = f"{policy}-{suite}"
                folder = directory / name
                if replay:
                    result = study.replay(folder, live=True, bundle_dir=bundles,
                                          results_sha256=original["runs"][name]["results_sha256"])
                else:
                    result = await study.evaluate(output=folder, policy=policy, suite=suite, live=True,
                                                  bundle_dir=bundles)
                runs[name] = summarize(read(folder / "run.json"), result, suite, policy, surfaces)
                print(f"Scripted v4 {name} checks {result['checks_passed']}/{result['trials']}", flush=True)
    require(checkout() == source, "Checkout changed during scripted v4 controls")
    total = sum(run["trials"] for run in runs.values())
    require(total == 5232, "Incomplete v4 controls")
    report = {"checkout": source, "profiles": profiles, "version": 4, "decision": "scripted",
              "release_eligible": False, "model_evaluated": False, "routing_claim_verified": False,
              "design_sha256": digest(catalog.DESIGN_BYTES), "surfaces_sha256": digest(surfaces),
              "arms": ARMS, "modes": MODES, "runs": runs, "trials": total}
    if replay:
        require(record.read_bytes() == canonical(report), "Changed routing v4 discovery or evidence")
        return {**report, "replayed_trials": total}
    write(record, report)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--sha", required=True)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--run", type=Path)
    action.add_argument("--replay", type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args(argv)
    if bool(args.report) != bool(args.replay):
        parser.error("--report is required only with --replay")
    try:
        summary = asyncio.run(controls(args.run or args.replay, args.sha, replay=bool(args.replay)))
        if args.replay:
            write(args.report, summary)
    except (OSError, ValueError, TypeError, LookupError, subprocess.SubprocessError) as exc:
        parser.error(str(exc) if type(exc) is ValueError else "Missing or invalid scripted v4 evidence")
    print("Scripted diagnostics only. No model was evaluated and no routing claim is verified.")


if __name__ == "__main__":
    main()
