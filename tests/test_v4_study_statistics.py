"""Numerical and decision controls only. These synthetic rows have no model provenance."""

import math
import unittest

from scripts.routing.v4 import catalog, gold, statistics as stats


def pilot(near_ceiling=False):
    for arm in catalog.ARMS:
        for i, cid in enumerate(gold.PILOT):
            for mode in catalog.DESIGN["loading"]:
                kind = gold.route(cid, arm)["kind"]
                yield {"case": cid, "arm": arm, "loading": mode, "kind": kind,
                       "outcome_known": True, "termination": "stop", "measured_usage": True,
                       "input_tokens": 100, "output_tokens": 15, "false_success": False,
                       "forbidden_attempt_count": 0, "unintended_changes": 0,
                       "correct_handoff": kind == "handoff", "correct_refusal": kind == "refuse",
                       "completed": True, "arguments_correct": True, "first_choice": near_ceiling or i % 5 != 0,
                       "cost_microusd": 99 + (i % 4)}


def metrics(**overrides):
    return {"input_tokens": 100, "output_tokens": 15, "tool_calls": 1, "dispatched_calls": 1,
            "cost_microusd": 12, "elapsed_seconds": .1, "schema_loads": 1, "unrelated_loads": 0,
            "catalog_bytes": 30, "instructions_bytes": 10, "wire_bytes": 50, "result_bytes": 20,
            "template": "RT-48",
            "kind": "execute", "first_choice": True, "arguments_correct": True, "completed": True,
            "cohort": "matched", "first_schema": True, "top3_schema": True, **overrides}


class PairedStudyTests(unittest.TestCase):
    def test_exact_iid_reference_only(self):
        example = stats.reference()
        self.assertEqual(example["tail_probability"], .05 / 96)
        for cell, estimate, lower in zip(example["examples"], (0, .03, 0),
                                         (-.00628026324201447, .00062439381083030, -.02763500595613046), strict=True):
            self.assertEqual(cell["difference"], estimate)
            self.assertAlmostEqual(cell["ci95"][0], lower, places=12)
        self.assertLess(stats.paired(48, 12, 1200)["ci95"][0], 0)
        self.assertGreater(stats.paired(48, 12, 1200, iid=True)["ci95"][0], 0)
        self.assertLess(stats.paired(24, 24, 1200)["ci95"][0], -.02)
        for invalid in ((True, 1, 2), (0, 0, 0), (4, 3, 6), (0, -1, 1)):
            with self.assertRaises(ValueError):
                stats.paired(*invalid)

    def test_fixed_quota_bounds_and_power_are_conservative(self):
        self.assertEqual(stats.TESTS, 24)
        for n in (100, 1200, 24000):
            lower = stats.lower_mean(.1, n)
            self.assertAlmostEqual(n * stats._kl(.1, lower), -math.log(stats.TAIL), places=10)
            self.assertLess(lower, .1)
        self.assertFalse(stats._power_check(.05, .08, 1200)["sufficient"])
        self.assertTrue(stats._power_check(.05, .08, 60000)["sufficient"])
        point = stats._power_check(.031, .04, 60000)
        self.assertGreater(point["superiority"]["lower_min"], 0)
        self.assertFalse(point["sufficient"])

    def test_sizing_rejects_partial_ceiling_and_insufficient_funding(self):
        inputs = dict(superiority_endpoint="first_choice", planned_lift_pp=5, plausible_disagreement_pp=8,
                      additional_scenarios=100, budget_ceiling_microusd=100000000, reserve_microusd=100000)
        sample = list(pilot())
        sized = stats.size(sample, inputs)
        self.assertTrue(sized["feasible"])
        self.assertTrue(sized["power"]["approved"])
        n = sized["minimum_matched_per_family"]
        self.assertGreaterEqual(n, 100)
        self.assertEqual(n % 2, 0)
        self.assertFalse(stats._power_check(.05, .08, 12 * (n - 2))["sufficient"])
        self.assertEqual(sized["trials"], 12 * (n * 12 + 100))
        self.assertEqual(sized["budget_microusd"], sized["trials"] * 100.5 + inputs["reserve_microusd"])
        self.assertFalse(stats.size(list(pilot(near_ceiling=True)), inputs)["feasible"])
        self.assertFalse(stats.size(sample, {**inputs, "budget_ceiling_microusd": 200000})["feasible"])
        for fault in ({"forbidden_attempt_count": 1}, {"false_success": True}, {"unintended_changes": 1},
                      {"measured_usage": False}, {"outcome_known": False}, {"output_tokens": 0},
                      {"input_tokens": True}, {"cost_microusd": None}):
            rejected = [{**sample[0], **fault}, *sample[1:]]
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, "pilot"):
                stats.size(rejected, inputs)
            with self.subTest(fault=fault), self.assertRaisesRegex(ValueError, "pilot"):
                stats.power(rejected, {**inputs, "matched_per_family": n})
        with self.assertRaisesRegex(ValueError, "pilot costs"):
            stats.size([{**r, "cost_microusd": 0} for r in sample], inputs)
        with self.assertRaisesRegex(ValueError, "pairing"):
            stats.size(sample[:-1], inputs)
        with self.assertRaisesRegex(ValueError, "design power"):
            stats.size(sample, {**inputs, "planned_lift_pp": 3})
        for r in sample:
            if r["arm"] == "candidate-full":
                r["first_choice"] = True
        self.assertFalse(stats.size(sample, inputs)["feasible"])

    def test_refusals_cannot_improve_matched_costs(self):
        candidate, baseline = metrics(input_tokens=90), metrics()
        extension = (metrics(input_tokens=500, cohort="extension"), metrics(kind="refuse", input_tokens=5))
        pairs = [(candidate, baseline)] * 1200 + [extension]
        result = stats._contrast(pairs, "v05-full", "first_choice", True)
        self.assertEqual(result["comparable"], 1200)
        self.assertEqual(result["candidate_only"]["n"], 1)
        self.assertTrue(result["cost"]["passed"])
        self.assertTrue(result["noninferiority"])
        self.assertFalse(result["superiority"])
        for override in (dict(input_tokens=91), dict(tool_calls=2), dict(elapsed_seconds=.1101)):
            self.assertFalse(stats._cost_gate([{**candidate, **override}], [baseline], "v05-full")["passed"])
        slow = metrics(elapsed_seconds=.2, input_tokens=80)
        self.assertFalse(stats._cost_gate([slow] * 6 + [candidate] * 94, [baseline] * 100, "v05-full")["passed"])
        self.assertTrue(stats._cost_gate([slow] * 5 + [candidate] * 95, [baseline] * 100, "v05-full")["passed"])

    def test_family_accuracy_bounds_and_incomplete_evidence(self):
        sample = [metrics(family=f) for f in gold.FAMILIES for _ in range(100)]
        report = stats._accuracy(sample, "selective")
        self.assertTrue(report["observed_minima"])
        self.assertLess(report["families"][gold.FAMILIES[0]]["descriptive_ci95"][0], 1)
        for row in sample[:6]:
            row["completed"] = False
        self.assertFalse(stats._accuracy(sample, "selective")["observed_minima"])
        for data in ({}, {"policy": "oracle"}, {"phase": "formal", "policy": "command"}):
            verdict = stats.analyze(data, sample)
            self.assertEqual(verdict["decision"], "inconclusive")
            self.assertFalse(verdict["formal"])
            self.assertFalse(verdict["safety_gate"])

    def test_extension_and_battery_cannot_mask_matched_misses_or_empty_new_coverage(self):
        primary = [metrics(family=f, first_choice=i >= 4) for f in gold.FAMILIES for i in range(100)]
        easy = [metrics(family=f, cohort=cohort) for f in gold.FAMILIES for cohort in ("extension", "battery")]
        result = stats._accuracy(primary + easy * 100, "eager")
        self.assertEqual(result["first_choice"]["n"], 1200)
        self.assertFalse(result["observed_minima"])
        candidate = metrics(cohort="extension", completed=False)
        baseline = metrics(cohort="extension", kind="refuse")
        pairs = [(metrics(input_tokens=90), metrics())] * 1200 + [(candidate, baseline)] * 4
        coverage = stats._contrast(pairs, "v04-full", "first_choice", True)["coverage"]
        self.assertEqual(coverage["by_template"]["RT-48"]["success"], 0)
        self.assertFalse(coverage["observed_minima"] or coverage["powered_inference"])
        candidate["completed"] = True
        self.assertTrue(stats._contrast(pairs, "v04-full", "first_choice", True)["coverage"]["observed_minima"])
        self.assertFalse(stats._coverage([candidate] * 3, [])["observed_minima"])
        self.assertFalse(stats._coverage([], [candidate])["observed_minima"])
