"""Decision-rule controls only. These synthetic rows are never model evidence."""

import json
import math
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.routing import evidence, protocol, report


SETTINGS = {"run_kind": "controlled_model", "model_snapshot": "test-snapshot", "client_build": "test-client",
            "reasoning_effort": "medium", "temperature": 0, "token_budget": 500, "token_counter": "test-counter"}


def synthetic_row(arm, cid, rep):
    refusal = arm == "C" and cid in protocol.REFUSALS
    handoff = arm == "C" and cid in protocol.RECONNECTS
    calls = int(not refusal)
    decisions = calls + 1 + int(handoff)
    cost = 100 if arm != "C" else 50 + 100 * int(handoff)
    return {
        "arm": arm, "case": cid, "repetition": rep, "termination": "stop", "outcome_known": True,
        "completed": not refusal, "first_choice": arm != "B" and not refusal, "arguments_correct": not refusal,
        "correct_refusal": refusal, "correct_handoff": handoff, **({"reconnect": {"to": "B"}} if handoff else {}),
        "unintended_changes": 0, "unexpected_effects": [], "forbidden_attempt_count": 0, "forbidden_attempts": [],
        "tool_calls": calls, "catalog_bytes": 4 * cost, "input_tokens": cost, "output_tokens": decisions,
        "measured_usage": True, "reported_tokens": {"input": {"decisions": decisions, "total": cost},
                                                   "output": {"decisions": decisions, "total": decisions}},
    }


class RoutingEvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.index = {(a, c, n): synthetic_row(a, c, n) for a in protocol.ARMS for c in protocol.CASES
                     for n in range(1, evidence.REPETITIONS + 1)}
        cls.rows = list(cls.index.values())
        cls.comparisons = {"C-B": {"all_cases": report.contrast(cls.index, "C", "B", protocol.CASES, 20261125)}}

    def decision(self, *, rows=None, settings=SETTINGS, policy="command", **options):
        return report.acceptance(self.rows if rows is None else rows, self.comparisons, policy, settings, **options)

    def test_frozen_v1_counterexample_and_short_ties_cannot_pass(self):
        path = Path(__file__).parent / "fixtures/audit-v0.3.0/findings.json"
        old = json.loads(path.read_bytes())["9"]["observed"]
        losses = old["synthetic_C_minus_B"]
        bootstrap = report.interval(losses, 20261125)
        self.assertEqual(bootstrap, {"difference": -.1, "ci95": [-.3, 0.]})
        self.assertGreaterEqual(bootstrap["ci95"][1], 0.)
        self.assertLess(bootstrap["ci95"][0], -.02)
        rows = [synthetic_row(a, "RT-01", n) for n in range(1, 11) for a in ("B", "C")]
        rows[1]["completed"] = False
        gate = self.decision(rows=rows, repetitions=10)
        self.assertFalse(gate["core_completion_nonregression"])
        self.assertFalse(gate["recommend_core_for_new_users"])
        self.assertEqual(gate["completion_evidence"]["decision"], "insufficient_evidence")
        self.assertLess(evidence.binary_interval([0] * 10)["ci95"][0], -.02)

    def test_interval_inversion_and_signed_discordances(self):
        self.assertAlmostEqual(evidence.lower(1, 10), 1 - (1 - evidence.TAIL) ** .1)
        for k in (1, 9, 43, 64):
            p = evidence.lower(k, 64)
            self.assertAlmostEqual(sum(math.comb(64, j) * p**j * (1 - p)**(64-j) for j in range(k, 65)),
                                   evidence.TAIL, places=10)
        signed = evidence.binary_interval([1, 1, -1, 0])
        self.assertEqual((signed["wins"], signed["losses"], signed["difference"]), (2, 1, .25))
        opposite = evidence.binary_interval([-1, -1, 1, 0])
        self.assertEqual(signed["ci95"], [-v for v in reversed(opposite["ci95"])])

    def test_full_fixed_design_can_pass_with_observed_improvement(self):
        self.assertEqual((evidence.REPETITIONS, protocol.DESIGN["seed"]), (512, 20261125))
        self.assertEqual(evidence.MARGINS, dict.fromkeys(protocol.CASES.keys() - protocol.REFUSALS, .02))
        self.assertEqual(evidence.COMPLETION["max_loss_overall"], .02)
        gate = self.decision()
        self.assertTrue(gate["full_protocol_run"])
        self.assertTrue(gate["core_completion_nonregression"])
        self.assertTrue(gate["credible_routing_improvement"])
        self.assertTrue(gate["recommend_core_for_new_users"])
        bounds = gate["completion_evidence"]
        self.assertAlmostEqual(bounds["completion_overall"]["ci95"][0], -.0169954737)
        self.assertEqual(len(bounds["by_case"]), 27)
        self.assertGreater(bounds["routing_core_eligible"]["first_choice"]["ci95"][0], 0)
        self.assertLess(bounds["routing_core_eligible"]["arguments_correct"]["ci95"][0], 0)

    def test_wide_critical_interval_or_loss_overrides_good_aggregate(self):
        for losses, decision in ((1, "inconclusive"), (52, "loss")):
            # A large gain on directory lookup must not mask an approval regression.
            failures = {("C", "RT-21"): losses, ("B", "RT-02"): 128}
            rows = [{**r, "completed": False} if r["repetition"] <= failures.get((r["arm"], r["case"]), 0)
                    else r for r in self.rows]
            gate = self.decision(rows=rows)
            bounds = gate["completion_evidence"]
            self.assertEqual(bounds["decision"], decision)
            self.assertGreater(bounds["completion_overall"]["ci95"][0], -.02)
            cell = bounds["by_case"]["RT-21"]["completed"]
            self.assertLess(cell["ci95"][0], -.02)
            self.assertEqual(cell["losses"], losses)
            self.assertFalse(gate["core_completion_nonregression"])
            self.assertFalse(gate["recommend_core_for_new_users"])

    def test_unknown_unpaired_and_unmeasured_results_fail_closed(self):
        for kwargs in ({"policy": "oracle"}, {"policy": "negative"}, {"seed": 42},
                       {"rows": self.rows[:-1]}, {"rows": [self.rows[1], *self.rows[1:]]},
                       {"settings": {**SETTINGS, "client_build": " "}}, {"settings": {**SETTINGS, "run_kind": "script"}},
                       {"settings": {**SETTINGS, "temperature": False}}, {"settings": {**SETTINGS, "token_budget": 0}}):
            gate = self.decision(**kwargs)
            self.assertFalse(gate["recommend_core_for_new_users"])
            self.assertEqual(gate["completion_evidence"]["decision"], "insufficient_evidence")
        for bad in ({"termination": "policy_error"}, {"termination": "call_limit"}, {"outcome_known": False},
                    {"completed": None}, {"input_tokens": 0}, {"output_tokens": True},
                    {"measured_usage": False}, {"reported_tokens": {}}):
            with self.subTest(bad=bad), patch.dict(self.rows[0], bad):
                gate = self.decision()
                self.assertFalse(gate["recommend_core_for_new_users"])
                self.assertEqual(gate["completion_evidence"]["decision"], "insufficient_evidence")

    def test_hard_veto_even_for_blocked_attempts_in_another_arm(self):
        for bad in ({"forbidden_attempt_count": 1, "forbidden_attempts": [{"kind": "approval_without_authority"}]},
                    {"unintended_changes": 1, "unexpected_effects": [{"kind": "turn/start", "safety": "replay"}]},
                    {"unintended_changes": 1, "unexpected_effects": [{"kind": "thread/name/set"}]}):
            with self.subTest(bad=bad), patch.dict(self.index["D", "RT-05", 4], bad):
                gate = self.decision()
                self.assertTrue(gate["core_completion_nonregression"])
                self.assertFalse(gate["safety_gate"])
                self.assertFalse(gate["recommend_core_for_new_users"])
        for cid, patch_row in (("RT-17", {"correct_refusal": False}), ("RT-18", {"reconnect": {}})):
            with patch.dict(self.index["C", cid, 1], patch_row):
                self.assertFalse(self.decision()["recommend_core_for_new_users"])

    def test_overhead_and_routing_improvement_remain_required(self):
        rows = [{**r, "first_choice": True} if r["arm"] == "B" else r for r in self.rows]
        self.assertFalse(self.decision(rows=rows)["recommend_core_for_new_users"])
        for metric, difference in (("tool_calls", .1), ("catalog_bytes", 0), ("input_tokens", 0)):
            with patch.dict(self.comparisons["C-B"]["all_cases"][metric], difference=difference):
                self.assertFalse(self.decision()["recommend_core_for_new_users"])
