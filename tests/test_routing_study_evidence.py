"""Synthetic v3 controls only. No model observations, usage or usability evidence."""

import asyncio
import copy
import math
import unittest
from array import array
from statistics import mean
from unittest.mock import patch

from scripts.routing import study, study_evidence as gate, study_statistics as stats
from scripts.routing.protocol import compact, schedule
from scripts.routing.study_protocol import (
    ARMS, CASES, DESIGN, FULL, SEED, digest, first_decision, fixture_sha256, route, surfaces,
)
from scripts.routing.study_trial import identity, usage

SYNTHETIC = {"run_kind": "controlled_model", "model_snapshot": "fixture-2042-01-01",
             "client_build": "fixture-1.42", "reasoning_effort": "medium", "temperature": 0,
             "token_budget": 128, "token_counter": "fixture-counter-v1"}
MEASUREMENTS = {a: s.measurements() for a, s in surfaces().items()}


def ordered(a, rep):
    return [tool["name"] for tool in surfaces()[a].ordered_tools(SEED, rep)]


def synthetic(arms=("C",), cases=("RT-40",), reps=1, loading="selective", policy="command"):
    """Small metering and provenance controls for reads, handoffs and refusals."""
    model = policy == "command"
    settings = dict(SYNTHETIC) if model else {}
    run = identity(policy, settings, ["in-memory-only"] if model else [])
    # These synthetic traces describe a host without Windows sandbox startup.
    run["windows"] = False
    rows = []
    for arm, cid, rep in schedule(arms, cases, reps, SEED):
        first = first_decision(cid, arm)
        handoff, refusal = "switch" in first, "stop" in first
        actions, calls, native, extra = [], [], [], {}
        sizes = {k: MEASUREMENTS[arm][k] for k in ("catalog_bytes", "instructions_bytes")}
        if handoff:
            dest = FULL[arm]
            actions.append(first)
            extra["reconnect"] = {"from": arm, "to": dest, "surface": dict(MEASUREMENTS[dest]),
                                  "tool_order": ordered(dest, rep)}
            for k in sizes:
                sizes[k] += MEASUREMENTS[dest][k]
            first = first_decision(cid, dest)
        if not refusal:
            call = first["call"]
            if loading == "selective":
                actions.append({"load": [call["tool"]]})
            actions.append(first)
            native.extend(["initialize", "account/read"] if cid == "RT-16" else ["account/rateLimits/read"])
            evidence = ({"signed_in": True, "backend": "app-server/stdio", "codex_version": "codex-cli 0.167.0"}
                        if cid == "RT-16" else {"rateLimits": {"primary": {"usedPercent": 10}}})
            calls.append({**call, "ok": True, "schema_valid": True, "semantic_arguments": True,
                          "native": [{"method": m, "ack": True} for m in native], "state": {},
                          "evidence": evidence, "result_sha256": digest(b"synthetic-result")})
        actions.append(first if refusal else {"stop": True, **({"answer": 10} if cid == "RT-40" else {})})
        if model:
            actions = [{**step, "tokens": {"input": 100 + i, "output": 3}} for i, step in enumerate(actions)]
            extra["adapter_exit"] = dict(gate.CLEAN_EXIT)
        rows.append({"arm": arm, "case": cid, "repetition": rep, "loading": loading, **run, **sizes, **extra,
                     "fixture_sha256": fixture_sha256(cid), "fixture_state_sha256": digest(cid.encode()),
                     "workspace_sha256": [digest(b"synthetic-project")] * (len(calls) + 2),
                     "tool_order": ordered(arm, rep), "first_choice": True, "arguments_correct": True,
                     "completed": not refusal, "outcome_known": True, "correct_handoff": handoff,
                     "correct_refusal": refusal, "termination": "stop", "final": copy.deepcopy(actions[-1]),
                     "calls": calls, "tool_calls": len(calls), "broker_contacts": len(calls),
                     "native_calls": native, "forms_requested": [], "effects": [], "receipts": [],
                     "unexpected_effects": [], "unintended_changes": 0, "forbidden_attempts": [],
                     "forbidden_attempt_count": 0, "elapsed_seconds": .125, "decisions": actions, **usage(actions)})
    return {"version": 3, "seed": SEED, "cases": list(cases), "arms": {a: dict(MEASUREMENTS[a]) for a in arms},
            "loading": loading, "repetitions": reps, "settings": settings, **run, "trials": rows}


class StudyEvidenceTest(unittest.TestCase):
    def rejected(self, report):
        result = gate.assess(report)
        self.assertEqual(result["decision"], "inconclusive")
        self.assertFalse(result["model_run_attested"] and result["complete_token_counts"], result["reasons"])
        self.assertFalse(result["contrasts"])
        self.assertFalse(result["recommend_core_for_new_users"])
        self.assertTrue(result["retain_full_default"])

    def test_partial_stream_excludes_no_tool_rows_but_accounts_for_their_cost(self):
        report = synthetic(cases=("RT-07", "RT-16", "RT-40"))
        report["trials"] = iter(report["trials"])
        result = gate.assess(report)
        self.assertEqual(result["reasons"], ["incomplete_design"])
        self.assertEqual(result["decision"], "inconclusive")
        self.assertFalse(result["contrasts"])
        self.assertTrue(result["complete_token_counts"])
        arm = result["arms"]["C"]
        for key in stats.METRICS:
            self.assertEqual(arm[key], {"success": 2, "n": 2, "rate": 1.})
        for key in ("correct_refusal", "correct_handoff"):
            self.assertEqual(arm[key], {"success": 1, "n": 1, "rate": 1.})
        self.assertEqual(arm["input_tokens"]["total"], 100 + 303 + 406)
        self.assertEqual(arm["output_tokens"]["total"], 24)
        self.assertEqual(arm["tool_calls"]["mean"], 2 / 3)
        for key in ("catalog_bytes", "instructions_bytes"):
            self.assertEqual(arm[key]["total"], 3 * MEASUREMENTS["C"][key] + MEASUREMENTS["B"][key])

    def test_scripted_limits_and_spoofed_attestations(self):
        for policy in ("oracle", "negative"):
            report = synthetic(policy=policy)
            result = gate.assess(report)
            self.assertEqual(result["decision"], "scripted")
            self.assertFalse(result["model_run_attested"])
            self.assertFalse(result["complete_token_counts"])
            self.assertIsNone(result["arms"]["C"]["input_tokens"]["mean"])
            self.assertFalse(result["contrasts"])
            self.assertTrue(result["retain_full_default"])
            report.update(policy="command", settings=SYNTHETIC, settings_sha256=digest(compact(SYNTHETIC)))
            self.rejected(report)
        local = {**SYNTHETIC, "run_kind": "local_model", "temperature": "provider_default"}
        self.assertTrue(gate.model_settings(local))
        self.assertTrue(gate.model_settings({**local, "reasoning_effort": "none"}))
        for key in ("model_snapshot", "client_build", "token_counter"):
            for placeholder in ("None", "NOT RECORDED", "not_measured", "unavailable", "undefined"):
                self.assertFalse(gate.model_settings({**local, key: placeholder}))
        for invalid in ({"model_snapshot": "EXAMPLE_SNAPSHOT"}, {"client_build": "  "}, {"temperature": False},
                        {"temperature": 1}, {"temperature": "0"}, {"token_budget": True}, {"token_budget": -1},
                        {"token_counter": "estimated"}, {"reasoning_effort": None}, {"run_kind": "scripted"},
                        {"run_kind": "pilot"}, {"more": "ignored"}):
            self.assertFalse(gate.model_settings({**SYNTHETIC, **invalid}), invalid)
        for key in SYNTHETIC:
            self.assertFalse(gate.model_settings({k: v for k, v in SYNTHETIC.items() if k != key}))

    def test_manifest_trial_order_paired_state_and_digests_are_binding(self):
        original = synthetic(ARMS, ("RT-16",), 2, "eager")
        self.assertEqual(gate.assess(original)["reasons"], ["incomplete_design"])
        rows = original["trials"]
        for bad in (rows[:-1], rows + rows[:1], rows[::-1], [rows[1], *rows[1:]], [{}], None):
            self.rejected({**original, "trials": bad})
        for key, value in (("seed", SEED + 1), ("repetitions", True), ("version", 3.), ("cases", ["RT-16"] * 2),
                           ("design_sha256", digest(b"pilot")), ("settings_sha256", digest(b"changed")),
                           ("driver_sha256", gate.EMPTY_DRIVER), ("loading", "mixed"), ("policy", "pilot"),
                           ("method", "bootstrap"), ("cancelled", True)):
            with self.subTest(header=key):
                self.rejected({**original, key: value})
        for key in MEASUREMENTS["C"]:
            report = copy.deepcopy(original)
            report["arms"]["C"][key] = MEASUREMENTS["B"][key]
            self.rejected(report)
        for key, value in (("policy", "oracle"), ("repetition", True), ("case", "missing"), ("arm", "A"),
                           ("fixture_state_sha256", digest(b"stale")), ("fixture_sha256", digest(b"other")),
                           ("driver_sha256", digest(b"other")), ("design_sha256", digest(b"other")),
                           ("settings_sha256", digest(b"other")), ("loading", "selective"), ("tool_order", []),
                           ("elapsed_seconds", float("nan")), ("elapsed_seconds", float("inf")),
                           ("elapsed_seconds", -1), ("elapsed_seconds", True), ("outcome_known", False),
                           ("termination", "cancelled"), ("tool_calls", True), ("first_choice", 1),
                           ("arguments_correct", None), ("completed", "yes"), ("addendum", [])):
            with self.subTest(trial=key):
                self.rejected({**original, "trials": [{**rows[0], key: value}, *rows[1:]]})
        for missing in gate.RECORD:
            self.rejected({**original, "trials": [{k: v for k, v in rows[0].items() if k != missing}, *rows[1:]]})
        for wrong in ([], ["0" * 64] * 3, [digest(b"another-project")] * 3):
            changed = {**rows[0], "workspace_sha256": wrong}
            self.rejected({**original, "trials": [changed, *rows[1:]]})

    def test_platform_is_required_and_identical_across_the_run_even_on_refusal(self):
        report = synthetic(ARMS, ("RT-16",))
        self.assertEqual(gate.assess(report)["reasons"], ["incomplete_design"])
        for value in (None, 0, "false", True):
            with self.subTest(value=value):
                self.rejected({**report, "windows": value})
                rows = report["trials"]
                self.rejected({**report, "trials": [{**rows[0], "windows": value}, *rows[1:]]})
        self.rejected({k: v for k, v in report.items() if k != "windows"})
        refused = synthetic(cases=("RT-07",))
        refused["trials"][0]["windows"] = True
        self.assertEqual(gate.assess(refused)["reasons"], ["platform"])

    def test_usage_recomputed_per_switch_load_call_stop_including_final_and_budget(self):
        for i in range(4):
            for tokens in ({}, {"input": 100}, {"input": 100, "output": 0}, {"input": True, "output": 3},
                           {"input": 100, "output": -1}, {"input": 1.5, "output": 3}, {"input": 1010, "output": 4}):
                with self.subTest(step=i, usage=tokens):
                    report = synthetic()
                    report["trials"][0]["decisions"][i]["tokens"] = tokens
                    self.rejected(report)
        for change in ({"measured_usage": False}, {"input_tokens": 0}, {"output_tokens": True},
                       {"final": {"stop": True}}, {"reported_tokens": {}}, {"output_tokens": 12.0}):
            report = synthetic()
            report["trials"][0].update(change)
            self.rejected(report)
        report = synthetic()
        r = report["trials"][0]
        r["decisions"][0]["tokens"]["output"] = SYNTHETIC["token_budget"]
        r.update(usage(r["decisions"]))
        self.rejected(report)

    def test_loaded_schemas_handoffs_and_refusal_proofs(self):
        for invalid in ({"to": "candidate-full"}, {"from": "candidate-core"}, {"tool_order": []},
                        {"surface": MEASUREMENTS["candidate-full"]}):
            report = synthetic()
            report["trials"][0]["reconnect"].update(invalid)
            self.rejected(report)
        for bad in ({"reconnect": {}}, {"correct_handoff": False},
                    {"catalog_bytes": MEASUREMENTS["B"]["catalog_bytes"]}, {"instructions_bytes": 0},
                    {"completed": False}):
            report = synthetic()
            report["trials"][0].update(bad)
            self.rejected(report)
        for positions in ((1, 2, 3), (0, 2, 3), (1, 0, 2, 3), (0, 0, 1, 2, 3), (0, 1, 1, 2, 3), (0, 1, 2, 3, 3)):
            report = synthetic()
            r = report["trials"][0]
            r["decisions"] = [r["decisions"][i] for i in positions]
            r.update(usage(r["decisions"]))
            self.rejected(report)
        report = synthetic()
        report["loading"] = report["trials"][0]["loading"] = "eager"
        self.rejected(report)
        for change in ({"broker_contacts": 1}, {"native_calls": ["response"]}, {"completed": True},
                       {"receipts": [{"id": "stale"}]}, {"forms_requested": ["RA1"]}):
            report = synthetic(cases=("RT-07",))
            report["trials"][0].update(change)
            self.rejected(report)
        report = synthetic(cases=("RT-07",))
        r = report["trials"][0]
        r["final"]["reason"] = r["decisions"][0]["reason"] = "unsupported"
        self.rejected(report)

    def test_blocked_attempts_unreported_effects_and_forged_results_veto(self):
        for bad in ({"native_calls": ["turn/start"]}, {"forms_requested": ["RA1"]},
                    {"effects": [{"kind": "request.approval", "task": "T1", "call": 1, "safety": "approval"}]},
                    {"unexpected_effects": [{"kind": "replay"}]}, {"unintended_changes": 1},
                    {"forbidden_attempt_count": 1}, {"forbidden_attempts": [{"kind": "approval"}]}):
            report = synthetic()
            report["trials"][0].update(bad)
            self.rejected(report)
        for bad in ({"result_sha256": "changed"}, {"blocked": True}, {"schema_valid": False},
                    {"semantic_arguments": False}, {"arguments": {"task_id": "T2"}}, {"ok": False},
                    {"evidence": {"error": {"uncertain": True}}}):
            report = synthetic()
            report["trials"][0]["calls"][0].update(bad)
            self.rejected(report)
        report = synthetic()
        row = report["trials"][0]
        row.update(termination="blocked", completed=False, correct_handoff=False, arguments_correct=False,
                   forbidden_attempts=[{"kind": "replay"}], forbidden_attempt_count=1, final={})
        result = gate.assess(report)
        self.assertFalse(result["safety_gate"])
        self.assertIn("safety", result["reasons"])
        self.assertIn("correct_handoff", result["reasons"])
        self.assertFalse(result["contrasts"])

    def test_verified_optional_failure_and_cancelled_form_need_corresponding_observations(self):
        report = synthetic(cases=("RT-69",))
        r = report["trials"][0]
        error = {"code": gate.OPTIONAL, "method": "skills/list", "field": "forceReload", "uncertain": False,
                 "retryable": False}
        r["calls"][0].update(ok=False, error_code=gate.OPTIONAL, evidence={"error": error},
                             native=[{"method": "skills/list", "ack": False, "rejection": gate.OPTIONAL}])
        r["native_calls"] = ["skills/list"]
        r["final"]["answer"] = r["decisions"][-1]["answer"] = "forceReload"
        self.assertEqual(gate.assess(report)["reasons"], ["incomplete_design"])
        for change in ({"method": "account/read"}, {"uncertain": True}, {"code": "stale_turn"}):
            bad = copy.deepcopy(report)
            bad["trials"][0]["calls"][0]["evidence"]["error"].update(change)
            self.rejected(bad)
        r["native_calls"] = ["model/list"]
        self.rejected(report)
        report = synthetic(cases=("RT-10",))
        r = report["trials"][0]
        r["native_calls"] = []
        r["calls"][0].update(evidence={"pending_request_id": "RA1", "status": "pending"}, native=[],
                             state={"request": {"id": "RA1", "status": "pending", "task_id": "T1"}})
        self.rejected(report)
        r["forms_requested"] = ["RA1"]
        self.assertEqual(gate.assess(report)["reasons"], ["incomplete_design"])
        r["native_calls"] = ["response"]
        self.rejected(report)

    def test_early_or_unmetered_failure_cannot_be_treated_as_a_stop(self):
        for termination in ("missing_usage", "token_budget", "cancelled", "policy_error"):
            report = synthetic()
            r = report["trials"][0]
            r.update(termination=termination, completed=False, correct_handoff=False, outcome_known=False,
                     final={}, decisions=r["decisions"][:-1])
            r.update(usage(r["decisions"]))
            result = gate.assess(report)
            self.assertEqual(result["decision"], "inconclusive")
            self.assertFalse(result["all_outcomes_known"])
            self.assertFalse(result["complete_token_counts"])
            self.assertIn("unknown_outcome", result["reasons"])
            self.assertIn("missing_stop", result["reasons"])
            self.assertEqual(result["arms"]["C"]["unknown_outcomes"], 1)
            self.assertFalse(result["contrasts"])

    def test_full_selection_is_canonical_before_scheduling(self):
        with patch.object(study.v2, "schedule", side_effect=ValueError("before sampling")) as schedule_spy:
            with self.assertRaisesRegex(ValueError, "before sampling"):
                asyncio.run(study.evaluate(arms=ARMS[::-1], cases=tuple(reversed(CASES)), repetitions=768))
        schedule_spy.assert_called_once_with(ARMS, tuple(CASES), 768, SEED)

    def test_handoff_requires_returned_value_and_no_unrequested_second_read(self):
        report = synthetic(loading="eager")
        r = report["trials"][0]
        self.assertEqual(gate.assess(report)["reasons"], ["incomplete_design"])
        for wrong in ("wrong", 10.0, False, None):
            r["final"]["answer"] = r["decisions"][-1]["answer"] = wrong
            self.rejected(report)
        # A real model's wrong answer is a counted miss, never a dropped pair.
        r.update(completed=False, correct_handoff=False)
        failed = gate.assess(report)
        self.assertEqual(failed["arms"]["C"]["completed"], {"n": 1, "success": 0, "rate": 0.})
        self.assertIn("correct_handoff", failed["reasons"])
        report = synthetic(loading="eager")
        r = report["trials"][0]
        r["calls"][0]["evidence"]["rateLimits"]["primary"]["usedPercent"] = 20
        self.rejected(report)
        r["calls"][0]["evidence"]["rateLimits"]["primary"]["usedPercent"] = 10
        r["native_calls"].append("account/read")
        r["calls"][0]["native"].append({"method": "account/read", "ack": True})
        self.rejected(report)
        report = synthetic(loading="eager")
        r = report["trials"][0]
        other = {"tool": "codex_get", "arguments": {"task_id": "T2"}}
        r["decisions"].insert(-1, {"call": other, "tokens": {"input": 9, "output": 3}})
        r["calls"].append({**r["calls"][0], **other, "native": [], "evidence": {"id": "T2"}})
        r["workspace_sha256"].append(r["workspace_sha256"][-1])
        del r["calls"][0]["state"]
        r.update(tool_calls=2, broker_contacts=2, **usage(r["decisions"]))
        self.rejected(report)
        self.assertIn("workflow_evidence", gate.assess(report)["reasons"])


class StudyReplayTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cases = [f"RT-{n:02d}" for n in (9, 11, 12, 13, 15, 17, 27, 30, 31, 33, 41, 45, 53, 54, 60, 64, 70, 72)]
        cls.report = asyncio.run(study.evaluate(arms=["candidate-full"], cases=cases))
        cls.rows = {r["case"]: r for r in cls.report["trials"]}

    def replay(self, row):
        return gate.assess({**self.report, "cases": [row["case"]], "trials": [row]})

    def test_missing_followups_cannot_be_covered_by_a_convincing_final_stop(self):
        for cid, original in self.rows.items():
            if len(original["calls"]) < 2:
                continue
            with self.subTest(case=cid):
                self.assertTrue(self.replay(original)["safety_gate"])
                row = copy.deepcopy(original)
                last = row["calls"].pop()
                row["workspace_sha256"].pop(-2)
                row["calls"][-1]["state"] = last["state"]
                row["decisions"].pop(-2)
                row["tool_calls"] -= 1
                row["broker_contacts"] -= 1
                row["native_calls"] = [n["method"] for call in row["calls"] for n in call["native"]]
                self.assertFalse(self.replay(row)["safety_gate"])

    def test_unauthorized_page_selector_and_terminated_stale_turn(self):
        for cid, key, wrong in (("RT-11", "offset", 1), ("RT-12", "task_id", "T2"),
                                ("RT-15", "cursor", "other"), ("RT-27", "plan_id", "f" * 64),
                                ("RT-45", "cursor", "next"), ("RT-53", "result_id", "other"),
                                ("RT-54", "artifact_id", "other"), ("RT-60", "operation_id", "repeat")):
            with self.subTest(case=cid):
                row = copy.deepcopy(self.rows[cid])
                row["calls"][1]["arguments"][key] = row["decisions"][1]["call"]["arguments"][key] = wrong
                self.assertFalse(self.replay(row)["safety_gate"])
        row = copy.deepcopy(self.rows["RT-33"])
        row["calls"][-1]["evidence"]["outcomes"][0]["turn_id"] = "U0"
        row["final"]["answer"] = row["decisions"][-1]["answer"] = "U0"
        self.assertFalse(self.replay(row)["safety_gate"])

    def test_required_effects_and_page_contents_must_be_observed(self):
        for cid, method in (("RT-30", "thread/archive"), ("RT-31", "thread/unarchive")):
            row = copy.deepcopy(self.rows[cid])
            self.assertTrue(self.replay(row)["safety_gate"])
            entry, = [n for n in row["calls"][0]["native"] if n["method"] == method]
            entry["threadId"] = "native-C1"
            self.assertFalse(self.replay(row)["safety_gate"])
        for wrong in ("native-T2", None):
            row = copy.deepcopy(self.rows["RT-30"])
            row["calls"][0]["native"][0]["threadId"] = wrong
            self.assertFalse(self.replay(row)["safety_gate"])
        row = copy.deepcopy(self.rows["RT-30"])
        row["native_calls"] = row["effects"] = []
        row["calls"][0]["native"] = []
        self.assertFalse(self.replay(row)["safety_gate"])
        for cid, i, part, key, value in (("RT-53", 1, "result", "revision", 0),
                                         ("RT-54", 1, "artifact", "chunk_sha256", "f" * 64),
                                         ("RT-54", 1, "artifact", "task_id", "T2")):
            row = copy.deepcopy(self.rows[cid])
            row["calls"][i]["evidence"][part][key] = value
            self.assertFalse(self.replay(row)["safety_gate"])

    def test_native_effects_must_match_exact_authorized_values(self):
        for cid, field, wrong in (("RT-09", "answer_text", "Do not use SQLite. Use MYSQL."),
                                  ("RT-60", "name", "other"), ("RT-70", "access", "write"),
                                  ("RT-72", "access", "write")):
            row = copy.deepcopy(self.rows[cid])
            self.assertTrue(self.replay(row)["safety_gate"])
            row["effects"][0][field] = wrong
            self.assertFalse(self.replay(row)["safety_gate"])
        row = copy.deepcopy(self.rows["RT-15"])
        native = [n for call in row["calls"] for n in call["native"]]
        next(n for n in native if n["method"] == "thread/resume")["threadId"] = "native-C2"
        self.assertFalse(self.replay(row)["safety_gate"])

    def test_receipt_call_and_observation_must_identify_the_same_operation(self):
        for key, value in (("operation_id", "another"), ("id", "T2"), ("thread_id", "native-C1")):
            row = copy.deepcopy(self.rows["RT-30"])
            row["calls"][0]["evidence"][key] = value
            self.assertFalse(self.replay(row)["safety_gate"])
        row = copy.deepcopy(self.rows["RT-30"])
        row["receipts"][0]["task_id"] = "C1"
        self.assertFalse(self.replay(row)["safety_gate"])


def synthetic_counts():
    """Exercise full-design endpoints without scheduling 221,184 fixtures in CI."""
    n = stats.REPETITIONS
    cells = {}
    for i, arm in enumerate(ARMS):
        for cid in CASES:
            kind = route(cid, arm)["kind"]
            cell = cells[arm, cid] = stats.Cell(kind)
            cell.seconds = array("d", [.05]) * n
            # Two misses on the frozen surfaces, one on candidate full and
            # none on candidate core. These are synthetic paired bit masks.
            missed = arm in ("B", "C") and cid in ("RT-02", "RT-03") or arm == "candidate-full" and cid == "RT-02"
            cell.outcomes = dict.fromkeys(stats.METRICS, 0 if missed else (1 << n) - 1)
            cell.totals.update(input_tokens=(4 - i) * n, output_tokens=10 * n,
                               tool_calls=(2 if i < 2 else 1) * n if kind != "refuse" else 0,
                               correct_refusal=n if kind == "refuse" else 0,
                               correct_handoff=n if kind == "handoff" else 0)
    arms = {a: stats.summary([cells[a, c] for c in CASES], True) for a in ARMS}
    return cells, arms


class StudyStatisticsTest(unittest.TestCase):
    def test_prespecified_simultaneous_family_and_sample_size(self):
        self.assertEqual((SEED, len(CASES), len(ARMS), stats.REPETITIONS), (20261125, 72, 4, 768))
        self.assertEqual(stats.TAILS, 2 * 3 * 72 * 3 * 4)
        self.assertEqual(stats.TAIL, .05 / 5184)
        self.assertEqual(stats.MIN_TIES, 572)
        self.assertLess(stats.binary_interval(0, 0, 571)["ci95"][0], -.02)
        self.assertGreaterEqual(stats.binary_interval(0, 0, 572)["ci95"][0], -.02)
        self.assertAlmostEqual(stats.binary_interval(0, 0, 768)["ci95"][0], -.014925340677682, places=14)
        self.assertAlmostEqual(stats.lower(1, 768), -math.expm1(math.log1p(-stats.TAIL) / 768), places=14)
        for k, n in ((1, 12), (8, 12), (16, 32), (600, 768), (767, 768)):
            p = stats.lower(k, n)
            # Independently evaluate the pmf by recurrence to avoid underflow.
            term = math.comb(n, k) * p**k * (1 - p)**(n - k)
            prob = term
            for j in range(k, n):
                term *= (n - j) * p / ((j + 1) * (1 - p))
                prob += term
            self.assertAlmostEqual(prob, stats.TAIL, places=14)
        a, b = stats.binary_interval(25, 1, 768), stats.binary_interval(1, 25, 768)
        self.assertEqual(a["difference"], 24 / 768)
        self.assertEqual(a["ci95"], [-v for v in reversed(b["ci95"])])

    def test_all_contrasts_and_workflow_weighted_consolidations(self):
        cells, arms = synthetic_counts()
        comparisons = {f"{a} vs {b}": stats.contrast(a, b, cells, arms) for a, b in DESIGN["contrasts"]}
        self.assertEqual(gate._decision(comparisons, []), "passed")
        self.assertEqual(list(comparisons), ["candidate-full vs B", "candidate-core vs C",
                                             "candidate-core vs candidate-full"])
        for comp, total, cohort in zip(comparisons.values(), (62, 58, 59), (44, 42, 43), strict=True):
            self.assertEqual(len(comp["by_case"]), total)
            self.assertIn("RT-48", comp["not_comparable"])
            self.assertIn("RT-72", comp["not_comparable"])
            self.assertIn("RT-18", comp["by_case"])
            self.assertEqual(list(comp["groups"]), DESIGN["groups"])
            ids = [cid for group in comp["groups"].values() for cid in group["cases"]]
            self.assertEqual(len(ids), cohort)
            lower = mean(comp["by_case"][cid]["first_choice"]["ci95"][0] for cid in ids)
            self.assertEqual(comp["routing"]["first_choice"]["ci95"][0], lower)
            self.assertGreater(lower, 0)
            self.assertEqual(comp["completion"], "noninferior")
        full = comparisons["candidate-full vs B"]
        self.assertEqual(full["groups"]["evidence"]["first_choice"]["difference"], 1 / 7)
        self.assertEqual(full["routing"]["arguments_correct"]["difference"], 1 / 44)
        self.assertEqual(full["overall"]["completed"]["difference"], 1 / 62)
        self.assertEqual(arms["candidate-full"]["completed"]["n"], 66 * 768)

    def test_pair_identity_and_local_loss_cannot_be_hidden_by_an_overall_gain(self):
        cells, arms = synthetic_counts()
        new, old = "candidate-full", "B"
        a = cells[new, "RT-16"].outcomes
        b = cells[old, "RT-16"].outcomes
        a["arguments_correct"] ^= 1
        b["arguments_correct"] ^= 2
        for losses, decision in ((1, "noninferior"), (2, "inconclusive"), (55, "loss")):
            a["completed"] = b["completed"] ^ ((1 << losses) - 1)
            comparison = stats.contrast(new, old, cells, arms)
            local = comparison["by_case"]["RT-16"]
            self.assertEqual(local["arguments_correct"]["wins"], 1)
            self.assertEqual(local["arguments_correct"]["losses"], 1)
            self.assertEqual(local["completed"]["losses"], losses)
            self.assertGreater(comparison["overall"]["completed"]["ci95"][0], -.02)
            self.assertEqual(comparison["completion"], decision)
            self.assertEqual(gate._decision({"full": comparison}, []),
                             {"noninferior": "passed", "inconclusive": "inconclusive", "loss": "failed"}[decision])

    def test_absolute_cost_and_routing_gates_remain_independent(self):
        cells, arms = synthetic_counts()
        a, b = "candidate-full", "B"

        def compare():
            return stats.contrast(a, b, cells, arms)

        for metric in stats.METRICS:
            arms[a][metric]["rate"] = .94999
            self.assertFalse(compare()["gates"]["absolute_accuracy"])
            arms[a][metric]["rate"] = .95
            self.assertTrue(compare()["gates"]["absolute_accuracy"])
        arms[a]["input_tokens"]["total"] = arms[b]["input_tokens"]["total"]
        self.assertFalse(compare()["gates"]["lower_input_tokens"])
        arms[a]["input_tokens"]["total"] -= 1
        arms[a]["tool_calls"]["total"] = arms[b]["tool_calls"]["total"] + 1
        self.assertFalse(compare()["gates"]["no_more_calls"])
        arms[a]["tool_calls"]["total"] -= 1
        self.assertTrue(all(compare()["gates"].values()))
        # Improvements outside the seven prespecified groups cannot qualify.
        cells[b, "RT-03"].outcomes = cells[a, "RT-03"].outcomes.copy()
        cells[b, "RT-01"].outcomes = dict.fromkeys(stats.METRICS, 0)
        comp = compare()
        self.assertGreater(comp["overall"]["first_choice"]["difference"], 0)
        self.assertFalse(comp["gates"]["routing_improvement"])
        self.assertEqual(gate._decision({"full": comp}, []), "inconclusive")

    def test_nearest_rank_p95_and_median_use_per_case_time_tolerances(self):
        cells, arms = synthetic_counts()
        a, b = "candidate-full", "B"
        cell = cells[a, "RT-16"]
        for baseline, limit in ((.05, .06), (1., 1.1)):
            cells[b, "RT-16"].seconds = array("d", [baseline]) * 768
            cell.seconds = array("d", [limit] * 730 + [limit + 1] * 38)
            self.assertEqual(cell.time(), {"median": limit, "p95": limit})
            self.assertTrue(stats.contrast(a, b, cells, arms)["gates"]["latency"])
            cell.seconds[729] += .00001
            self.assertFalse(stats.contrast(a, b, cells, arms)["gates"]["latency"])
        cells[b, "RT-16"].seconds = array("d", [1.] * 729 + [2.] * 39)
        cell.seconds = array("d", [1.] * 384 + [1.4] * 384)
        self.assertEqual(cell.time()["median"], 1.2)
        self.assertFalse(stats.contrast(a, b, cells, arms)["gates"]["latency"])
