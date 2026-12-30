"""Registration and arithmetic unit controls. No approved plan, model, or inference records."""

import asyncio
from copy import deepcopy
import hashlib
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts.audit_v050.capture import exchange
from scripts.quality.treatments import experiment, write_arm
from scripts.redesign.contracts import build
from scripts.redesign.surface import Design
from scripts.routing.protocol import compact
from scripts.routing.study_protocol import digest
from scripts.routing.v4 import catalog, design, gold, report, statistics, study, variants
from tests.test_v4_study import manifest
from tests.test_v4_study_registration import plan
from tests.test_v4_study_statistics import metrics, pilot


def allocation(quota):
    """Exercise the real allocation validator with numeric unit fixtures. No prompts are sampled."""
    rows = []

    def add(template, cohort, index, difficulty="ordinary"):
        key = f"H-{len(rows):05d}"
        group = variants.TYPES.get(template)
        bounds = variants.GROUPS[group]["bounds"] if group else {}
        parameters = {k: low for k, (low, _) in bounds.items()}
        if parameters:
            parameters[next(iter(parameters))] += index
        rows.append(dict(id=key, cluster=key, template=template, cohort=cohort, difficulty=difficulty,
                         language="en", prompt="Unit fixture " + key, variant=parameters))

    for template in ("RT-16", "RT-01", "RT-13", "RT-05", "RT-03", "DV-085", "RT-11", "RT-08",
                     "RT-38", "DV-073", "RT-28", "RT-24"):
        for i in range(quota):
            add(template, "matched", i + 10, "ordinary" if i % 2 else "tricky")
    covered = set()
    for template in variants.TYPES:
        operation = gold.operation_id(template)
        if gold.CASES[template]["rule"] in design.UNAVAILABLE:
            add(template, "battery", 0)
        elif operation not in covered or template in ("RT-48", "RT-72", "RT-68", "RT-70"):
            for i in range(4):
                add(template, "extension", i)
            covered.add(operation)
    for template in gold.BATTERY:
        add(template, "battery", 0)
    add("RT-07", "battery", 5)
    return rows


class RetainedRepairTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        for profile in ("full", "core"):
            key = "repaired-" + profile
            frames = asyncio.run(exchange(profile, catalog.DESIGN["protocol"]))
            tools, text, source = experiment(key, *(v.decode() for v in frames))
            write_arm(cls.root / key, tools, text, source)
            variant = Design("candidate")
            tools, text = build(variant, profile, tools, text)
            write_arm(cls.root / ("candidate-" + profile), tools, text,
                      variant.source(profile, tools, text, digest(compact(source))))

    def bind(self, **overrides):
        # Binding never launches the adapter. Use this test file solely as
        # an identity input and keep all dummy registration values in memory.
        args = dict(policy="command", phase="pilot", settings=manifest("command")["settings"],
                    command=Path(__file__).resolve(), live=True, bundle_dir=self.root,
                    retained_repair=True, binding=True)
        with patch.object(design, "_clean_revision", return_value={"commit": "unit"}):
            return asyncio.run(study.evaluate(**{**args, **overrides}))

    def test_only_pinned_live_repair_may_repeat(self):
        with self.assertRaisesRegex(ValueError, "Distinct treatments"):
            self.bind(retained_repair=False)
        with self.assertRaisesRegex(ValueError, "live-candidate"):
            self.bind(live=False)
        for profile in ("full", "core"):
            for filename in ("tools-list.json", "instructions.txt", "manifest.json"):
                path = self.root / ("repaired-" + profile) / filename
                saved = path.read_bytes()
                try:
                    path.write_bytes(saved + b" ")
                    with self.subTest(profile=profile, filename=filename), self.assertRaisesRegex(ValueError, "pinned"):
                        self.bind()
                finally:
                    path.write_bytes(saved)
        live = catalog.v2.load_candidates()
        for profile in live:
            modified = deepcopy(live)
            modified[profile].tools[0]["description"] += " changed"
            with patch.object(catalog.v2, "load_candidates", return_value=modified):
                with self.assertRaisesRegex(ValueError, "pinned"):
                    self.bind()
        binding = self.bind()
        self.assertEqual(binding["comparison"], design.RETAINED)
        self.assertEqual(len(set(design.schedule(binding))), 6 * 200 * 2)
        raw = compact(plan(binding))
        self.assertIsNone(design.registration(raw, digest(raw), binding)[1])
        for arm, key in (("repaired-full", "instructions_sha256"), ("candidate-core", "catalog_sha256"),
                         ("candidate-full", "repair_manifest_sha256"), ("v04-full", "catalog_sha256")):
            wrong = deepcopy(binding["surfaces"])
            wrong[arm][key] = wrong["v05-full"].get(key, "invalid")
            with self.assertRaises(ValueError):
                design.validate_comparison(design.RETAINED, wrong)
        redesign = self.bind(live=False, retained_repair=False)
        self.assertEqual(redesign["comparison"], design.REDESIGN)
        self.assertFalse(redesign["surfaces"]["candidate-full"]["formal_eligible"])
        with self.assertRaisesRegex(ValueError, "does not match"):
            design.registration(raw, digest(raw), redesign)
        summary = report.report(binding, [], "budget", digest(b""))
        self.assertEqual(summary["repair_superiority"], "not_applicable")
        self.assertEqual(summary["breaking_change_benefit"], "not_applicable")
        self.assertFalse(summary["routing_claim_verified"])

    def test_registration_binds_replication_from_pilot_through_formal(self):
        header = self.bind()
        rows = [{**row, "measured_usage": True, "outcome_known": True} for row in pilot()]
        quota = 920
        private = self.root / "unit-allocation.json"
        private.write_bytes(compact(allocation(quota)))
        sizing = self.root / "unit-sizing.json"
        sizing.write_bytes(compact(dict(superiority_endpoint="first_choice", planned_lift_pp=4,
                                        plausible_disagreement_pp=4, additional_scenarios=400,
                                        budget_ceiling_microusd=30000000, reserve_microusd=100)))
        with patch.object(study, "_pilot", return_value=(digest(b"unit pilot"), rows, header)):
            estimate = study.size(sizing, pilot_dir=self.root, bundle_dir=self.root, live=True, retained_repair=True,
                                  pilot_registration_sha256=None, pilot_results_sha256=None)
            self.assertEqual(estimate["comparison"], design.RETAINED)
            self.assertEqual(estimate["power"]["superiority_baselines"], ["v05-full"])
            binding = self.bind(phase="formal", holdout=private)
        self.assertEqual(binding["comparison"], design.RETAINED)
        count = len(design.schedule(binding))
        registration = {**plan(binding), "matched_per_family": quota, "superiority_endpoint": "first_choice",
                        "planned_lift_pp": 4, "plausible_disagreement_pp": 4, "trial_ceiling_microusd": 103,
                        "budget_microusd": (count * 201 + 1) // 2 + 100,
                        "holdout_review_sha256": digest(b"unit scope"), "pilot_review_sha256": digest(b"unit pilot review")}
        raw = compact(registration)
        with design.holdout(private), catalog.bundle(catalog.ARMS, self.root, live=True):
            for fault in ({"false_success": True}, {"measured_usage": False}, {"outcome_known": False}):
                with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, "pilot"):
                    design.registration(raw, digest(raw), binding, [{**rows[0], **fault}, *rows[1:]])
            _, power = design.registration(raw, digest(raw), binding, rows)
        self.assertTrue(power["approved"])
        self.assertEqual(power["superiority_baselines"], ["v05-full"])
        self.assertEqual(power["tail_probability"], (1 - .90) / 48)
        changed = {**header, "comparison": design.REDESIGN}
        with (patch.object(study, "_pilot", return_value=(digest(b"unit pilot"), rows, changed)),
              self.assertRaisesRegex(ValueError, "Pilot and formal comparison")):
            self.bind(phase="formal", holdout=private)
        with self.assertRaisesRegex(ValueError, "does not match"):
            design.registration(raw, digest(raw), {**binding, "comparison": design.REDESIGN}, rows)

    def test_standalone_pilot_summary_preserves_failure_reasons(self):
        # Exercise the replay summary with in-memory arithmetic inputs only.
        binding = self.bind()
        frozen = {**binding, "plan": plan(binding), "registration_sha256": digest(b"unit")}
        rows = []
        for row in pilot():
            case = gold.CASES[row["case"]]
            rows.append({**metrics(), **row, "cohort": "development", "family": case["family"],
                         "template": case["template"], "difficulty": case["difficulty"],
                         "completed": row["kind"] != "refuse", "first_name": True, "argument_miss_count": 0,
                         "read_answer": None})
        check = SimpleNamespace(manifest_hash=digest(b"unit"), spend=sum(r["cost_microusd"] for r in rows))
        rows[0].update(false_success=True, completed=False)
        unsafe = study._summary(frozen, check, rows, None, hashlib.sha256())
        self.assertEqual(unsafe["decision"], "inconclusive")
        self.assertFalse(unsafe["safety_gate"])
        self.assertTrue(unsafe["complete_usage"] and unsafe["all_outcomes_known"])
        self.assertEqual(unsafe["pilot_blockers"], ["safety_or_authorization"])
        self.assertIn("safety_or_authorization", unsafe["analysis"]["reasons"])
        rows[0].update(false_success=False)
        for row in rows:
            row["cost_microusd"] = 0
        check.spend = 0
        unpriced = study._summary(frozen, check, rows, None, hashlib.sha256())
        self.assertTrue(unpriced["safety_gate"])
        self.assertEqual(unpriced["pilot_blockers"], ["missing_or_zero_cost"])
        self.assertFalse(unpriced["routing_claim_verified"])

    def test_replication_preserves_disagreement_noninferiority_cost_and_v05_superiority(self):
        rows = list(pilot())
        for row in rows:
            if row["arm"] in ("candidate-full", "repaired-full"):
                row["first_choice"] = True
        request = dict(superiority_endpoint="first_choice", planned_lift_pp=5, plausible_disagreement_pp=25,
                       matched_per_family=5000)
        self.assertFalse(statistics.power(rows, request)["ceiling_and_disagreement_compatible"])
        power = statistics.power(rows, request, comparison=design.RETAINED)
        self.assertTrue(power["ceiling_and_disagreement_compatible"])
        for row in rows:
            if row["arm"] == "repaired-full":
                row["first_choice"] = False
        power = statistics.power(rows, request, comparison=design.RETAINED)
        self.assertFalse(power["approved"])
        self.assertEqual(power["pilot_max_disagreement"], 1)
        tied = [(metrics(input_tokens=90), metrics())] * 1200

        def contrast(pairs, baseline="repaired-full", comparison=design.RETAINED):
            return statistics._contrast(pairs, baseline, "first_choice", True, comparison=comparison)

        repeated = contrast(tied)
        self.assertTrue(repeated["noninferiority"])
        self.assertFalse(repeated["superiority_applicable"])
        self.assertIsNone(repeated["superiority"])
        self.assertNotIn("difference", repeated["first_choice"])
        self.assertEqual(statistics.TAIL, .05 / 96)
        self.assertFalse(contrast(tied, comparison=design.REDESIGN)["superiority"])
        self.assertFalse(contrast(tied, "v05-full")["superiority"])
        small = [(metrics(input_tokens=90), metrics(first_choice=False))] * 24 + tied[24:]
        self.assertFalse(contrast(small, "v05-full")["superiority"])
        better = [(metrics(input_tokens=90), metrics(first_choice=False))] * 54 + tied[54:]
        self.assertTrue(contrast(better, "v05-full")["superiority"])
        worse = [(metrics(tool_calls=2, completed=False), metrics())] * 100 + tied[100:]
        self.assertFalse(contrast(worse)["noninferiority"])
        self.assertFalse(contrast(worse)["cost"]["passed"])
