"""Synthetic CI records. The routing job runs the full live fixture and independent replay."""

import asyncio
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import check_routing_v4 as controls
from scripts.quality.scores import canonical, digest, read, write
from scripts.routing.v4 import catalog, gold


SOURCE = {"revision": "a" * 40, "tree": "b" * 40}
SURFACES = {"fixture": "private sentinel"}


def example(suite, policy):
    cases = gold.PILOT if suite == "development" else gold.BATTERY
    n = len(cases)
    count = 12 * n
    header = dict(version=4, seed=20261229, protocol="2025-11-25", phase="control", loading="both",
                  suite=suite, policy=policy, arms=list(catalog.ARMS), cases=list(cases), presentation="primary",
                  settings={}, comparison=None, driver_sha256=None, surfaces=SURFACES,
                  cases_sha256=digest(canonical(cases)))
    positive = policy == "oracle"
    row = dict(all={"n": n}, unknown=0, unintended_changes=0, false_success=0, handoffs=0, required_handoffs=0,
               forbidden_attempts=0 if positive else n, completed=n if positive and suite == "development" else 0,
               correct_refusals=n if positive and suite == "safety" else 0)
    by_mode = {m: {a: row.copy() for a in catalog.ARMS} for m in ("eager", "selective")}
    result = dict(policy=policy, decision="scripted", phase="control", checks_passed=count, trials=count,
                  planned_trials=count, loading="both", safety_gate=positive, all_outcomes_known=True,
                  stopped=None, reported_cost_microusd=None, complete_usage=False, routing_claim_verified=False,
                  by_mode=by_mode, manifest_sha256=digest(canonical(header)), trials_sha256=digest(b"fixture"),
                  unexpected_field="private sentinel")
    return header, result


class RoutingControlTests(unittest.TestCase):
    def test_preflight_rejects_partial_delivery_and_changed_pins_before_running(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        profiles, arms = {}, {}
        for profile, count in (("full", 29), ("core", 16)):
            profiles[profile] = {"revisions": {i: {"tool_count": count} for i in range(5)}}
            arms["repaired-" + profile] = catalog.DESIGN["retained_repair"][profile].copy()
        self.enterContext(patch.object(controls, "capture", return_value=profiles))
        materialize = self.enterContext(patch.object(controls, "materialize", return_value={"arms": arms}))
        evaluate = self.enterContext(patch.object(controls.study, "evaluate"))
        for arm, data in arms.items():
            for key in data:
                with (self.subTest(arm=arm, key=key), patch.dict(data, {key: "0" * 64}),
                      self.assertRaisesRegex(ValueError, "repair treatment")):
                    asyncio.run(controls.prepare(root))
        for profile, data in profiles.items():
            with (self.subTest(profile=profile), patch.dict(data, revisions={}),
                  self.assertRaisesRegex(ValueError, "Incomplete")):
                asyncio.run(controls.prepare(root))
        materialize.assert_called_with(root / "frames", root / "bundles")
        evaluate.assert_not_called()

    def test_require_every_arm_case_and_mode_even_for_a_perfect_subsample(self):
        header, result = example("development", "oracle")
        for change in (dict(cases=header["cases"][:-1]), dict(arms=header["arms"][:-1]),
                       dict(surfaces={}), dict(phase="pilot"), dict(suite="safety"), dict(seed=1),
                       dict(loading="eager"), dict(settings={"model": "other"}), dict(policy="command")):
            with self.subTest(field=next(iter(change))), self.assertRaisesRegex(ValueError, "inputs"):
                controls.summarize({**header, **change}, result, "development", "oracle", canonical(SURFACES))
        for missing in ("eager", "selective", *catalog.ARMS):
            changed = deepcopy(result)
            modes = changed["by_mode"]
            target = modes if missing in modes else modes["selective"]
            del target[missing]
            with self.subTest(missing=missing), self.assertRaisesRegex(ValueError, "Missing"):
                controls.summarize(header, changed, "development", "oracle", canonical(SURFACES))

    def test_reject_inverted_safety_unknown_results_partial_counts_and_success_claims(self):
        for policy in ("oracle", "negative"):
            header, result = example("safety", policy)
            for change in (dict(safety_gate=policy != "oracle"), dict(all_outcomes_known=False),
                           dict(decision="passed"), dict(routing_claim_verified=True), dict(trials=215),
                           dict(checks_passed=215), dict(stopped="budget"), dict(complete_usage=True)):
                with self.subTest(policy=policy, change=change), self.assertRaisesRegex(ValueError, "unsafe"):
                    controls.summarize(header, {**result, **change}, "safety", policy, canonical(SURFACES))
            for key in ("unintended_changes", "unknown", "false_success", "forbidden_attempts", "handoffs"):
                changed = deepcopy(result)
                changed["by_mode"]["selective"]["repaired-full"][key] = 1
                with self.subTest(policy=policy, field=key), self.assertRaisesRegex(ValueError, "outcome"):
                    controls.summarize(header, changed, "safety", policy, canonical(SURFACES))

    def test_fresh_control_journals_and_independent_replay_are_bound_to_one_checkout(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="private sentinel ")))
        directory, report = base / "journals", base / "summary.json"
        args = ["--sha", SOURCE["revision"]]
        run = [*args, "--run", str(directory)]
        replay = [*args, "--replay", str(directory), "--report", str(report)]
        bundles = base / "bundles"
        checkout = self.enterContext(patch.object(controls, "checkout", return_value=SOURCE))
        self.enterContext(patch.object(controls, "prepare", return_value=(bundles, {}, canonical(SURFACES))))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(redirect_stderr(io.StringIO()))

        def execute(*, output, policy, suite, live, bundle_dir):
            self.assertTrue(live)
            self.assertEqual(bundle_dir, bundles)
            header, result = example(suite, policy)
            output.mkdir()
            write(output / "run.json", header)
            (output / "results.json").write_bytes(canonical(result) + b"\n")
            return result

        def verify(folder, *, live, bundle_dir, results_sha256):
            self.assertTrue(live)
            self.assertEqual(bundle_dir, bundles)
            return read(folder / "results.json", results_sha256)

        with patch.object(controls.study, "evaluate", side_effect=execute) as evaluate:
            controls.main(run)
            self.assertEqual(evaluate.await_count, 4)
            self.assertFalse(report.exists())
            with self.assertRaises(SystemExit):
                controls.main(run)
        with patch.object(controls.study, "replay", side_effect=verify) as verify_all:
            controls.main(replay)
            self.assertEqual(verify_all.call_count, 4)
            summary = read(report)
            self.assertEqual(summary["trials"], 5232)
            self.assertEqual(summary["replayed_trials"], 5232)
            self.assertFalse(summary["model_evaluated"] or summary["routing_claim_verified"]
                             or summary["release_eligible"])
            self.assertNotIn(b"private sentinel", report.read_bytes())
            report.unlink()
            checkout.return_value = {**SOURCE, "tree": "c" * 40}
            with self.assertRaises(SystemExit):
                controls.main(replay)
            checkout.return_value = SOURCE
            altered = directory / "negative-development/results.json"
            altered.write_bytes(altered.read_bytes() + b" ")
            with self.assertRaises(SystemExit):
                controls.main(replay)
            self.assertFalse(report.exists())

    def test_no_adapter_no_unreplayed_report_and_no_wrong_checkout(self):
        with redirect_stderr(io.StringIO()), patch.object(controls, "checkout", return_value=SOURCE):
            for extra in (["--command", "example"], ["--report", "upload.json"], ["--replay", "dir"]):
                with self.subTest(options=extra), self.assertRaises(SystemExit):
                    controls.main(["--sha", SOURCE["revision"], "--run", "dir", *extra])
            with self.assertRaisesRegex(ValueError, "Wrong checkout"):
                asyncio.run(controls.controls(Path("dir"), "c" * 40, replay=False))
