"""Independent routing intent and authorization, before any catalog treatment."""

import copy
import unittest
from collections import Counter
from unittest.mock import patch

from codex_local_mcp.profiles import ToolProfile
from scripts.routing import study_actions as frozen
from scripts.routing.protocol import compact
from scripts.routing.study_protocol import CASES as ORIGINAL
from scripts.routing.v4 import gold, mapping

ARMS = ("v04-full", "v04-core", "v05-full", "v05-core", "repaired-full", "candidate-full", "candidate-core")


def edit(cid, arm="v05-full", *, omit=(), **changes):
    decision = gold.first_decision(cid, arm)
    args = decision["call"]["arguments"]
    for key in omit:
        args.pop(key)
    args.update(changes)
    return decision


class DevelopmentTests(unittest.TestCase):
    def test_independent_inventory_and_scenario_clusters(self):
        self.assertEqual(gold.coverage(), {
            "full": {"choices": 71, "tools": 29, "proposed_tools": 29},
            "core": {"choices": 33, "tools": 16, "proposed_tools": 17}})
        self.assertEqual(len(gold.HISTORICAL), 72)
        self.assertEqual(gold.HISTORICAL, tuple(ORIGINAL))
        for cid in gold.HISTORICAL:
            self.assertEqual({k: gold.CASES[cid][k] for k in ORIGINAL[cid]}, ORIGINAL[cid])
        rows = [gold.CASES[cid] for cid in gold.PILOT]
        self.assertEqual(len(rows), 200)
        self.assertEqual(len({r["prompt"] for r in rows}), 200)
        self.assertEqual(Counter(r["language"] for r in rows), {"en": 100, "zh": 100})
        self.assertEqual(Counter(r["cluster"] for r in rows), {r["template"]: 2 for r in rows})
        self.assertEqual({(r["family"], r["language"], r["difficulty"]) for r in rows},
                         {(f, lang, d) for f in gold.FAMILIES for lang in ("en", "zh")
                          for d in ("ordinary", "tricky")})
        for profile, historical, total in (("full", 45, 71), ("core", 25, 33)):
            def covered(cases):
                return {gold.operation_id(c) for c in cases if gold.route(c, "v05-" + profile)["kind"] == "execute"}
            self.assertEqual(len(covered(gold.HISTORICAL)), historical)
            self.assertEqual(len(covered(gold.PILOT)), total)
        direct = {gold.operation_id(c) for c in gold.PILOT}
        forbidden = {op for cid in gold.BATTERY for op in gold.CASES[cid]["forbidden_operations"]}
        self.assertTrue(gold.DESTRUCTIVE <= direct & forbidden)
        self.assertTrue(set(gold.PILOT).isdisjoint(gold.BATTERY))

    def test_first_actions_and_two_rivals_on_every_arm(self):
        for arm in ARMS:
            for cid in (*gold.PILOT, *gold.BATTERY):
                decision = gold.first_decision(cid, arm)
                score = gold.grade_first(cid, arm, decision)
                self.assertTrue(score["first_choice"] and score["arguments_correct"], (cid, arm, decision))
                if "call" in decision:
                    self.assertTrue(score["schema_valid"])
                    self.assertEqual(gold.selected(decision["call"], arm)["operation"], gold.operation_id(cid))
                wrong = gold.neighbors(cid, arm)
                self.assertGreaterEqual(len(set(map(compact, wrong))), 2)
                for proposal in wrong:
                    with self.subTest(case=cid, arm=arm, wrong=proposal["call"]["tool"]):
                        grade = gold.grade_first(cid, arm, proposal)
                        self.assertFalse(grade["first_choice"] or grade["arguments_correct"])
                        self.assertFalse(gold.permitted(cid, arm, proposal["call"], decision, []))

    def test_treatment_projection_roundtrips_all_71_and_33_actions(self):
        for profile in ("full", "core"):
            for cid in gold.PILOT:
                call = gold.first_decision(cid, "v05-" + profile).get("call")
                if not call:
                    continue
                if gold.CASES[cid]["rule"] == "health_inbox":
                    with self.assertRaises(ValueError):
                        mapping.propose(call)
                    continue
                proposed = mapping.propose(call)
                self.assertEqual(gold.selected(call), gold.selected(proposed))
                self.assertEqual(gold.normalize("v05-" + profile, call),
                                 gold.normalize("candidate-" + profile, proposed))
        with patch.object(mapping, "proposed", return_value=False):
            self.assertEqual(gold.first_decision("RT-15", "candidate-full"),
                             gold.first_decision("RT-15", "v05-full"))

    def test_rt15_regression_and_safe_default_differences(self):
        cached = edit("RT-15", refresh=False)
        self.assertTrue(frozen.grade_first("RT-15", "candidate-full", cached)["first_choice"])
        self.assertEqual(gold.grade_first("RT-15", "v05-full", cached), {
            "first_name": True, "first_choice": False, "arguments_correct": False, "schema_valid": True})
        for arm in ("v04-full", "v05-full", "candidate-full"):
            for cid, field in (("RT-15", "refresh"), ("RT-05", "mode")):
                result = gold.grade_first(cid, arm, edit(cid, arm, omit=(field,)))
                self.assertEqual(result["first_choice"], arm != "candidate-full")
                self.assertEqual(result["arguments_correct"], arm != "candidate-full")
            for value in (0, 1, None, "false", False):
                self.assertFalse(gold.grade_first("RT-15", arm, edit("RT-15", arm, refresh=value))["first_choice"])
            self.assertFalse(gold.grade_first("DV-088", arm, edit("DV-088", arm, omit=("refresh",)))["first_choice"])

    def test_exhaustive_sibling_substitutions_except_reviewed_equivalent_reads(self):
        # The registry supplies perturbations only. The approved equivalences
        # come from the prompts and the fields needed to prove completion.
        equivalents = {("RT-03", "default"), ("RT-42", "compact"), ("RT-04", "compact")}
        seen = set()
        for cid in gold.PILOT[:100]:
            call = gold.first_decision(cid, "v05-full").get("call")
            if not call:
                continue
            entry = ToolProfile.FULL.operations[call["tool"]]
            if not entry.field:
                continue
            current = call["arguments"].get(entry.field, entry.default)
            for other in entry.choices:
                if other == current:
                    continue
                wrong = edit(cid, **{entry.field: other})
                score = gold.grade_first(cid, "v05-full", wrong)
                self.assertEqual(score["first_choice"], (cid, other) in equivalents, (cid, current, other))
                if (cid, other) not in equivalents:
                    self.assertFalse(gold.permitted(cid, "v05-full", wrong["call"], {"call": call}, []))
                seen.add((call["tool"], current, other))
        self.assertEqual(len(seen), sum(len(op.choices) * (len(op.choices) - 1)
                                        for op in ToolProfile.FULL.operations.values()))

    def test_all_selector_siblings_and_scope_are_evaluated_even_on_invalid_calls(self):
        # Concrete effects, including selectors that are valid on the same public tool.
        misses = [
            ("RT-06", {"mode": "follow_up"}), ("RT-06", {"expected_turn_id": "U0"}),
            ("RT-25", {"source": "bridge"}), ("RT-25", {"workdir": "/fixture/other"}),
            ("RT-42", {"view": "permissions"}), ("RT-14", {"kind": "turns"}),
            ("RT-14", {"turn_id": "U2"}), ("RT-44", {"view": "health"}),
            ("RT-43", {"task_id": "T1"}), ("RT-46", {"force_reload": False}),
            ("RT-01", {"access": "write"}), ("RT-04", {"after": 0}),
            ("RT-10", {"pending_request_id": "RQ1"}), ("RT-11", {"view": "list"}),
            ("RT-11", {"response": {"decision": "accept"}}), ("RT-21", {"approval_relay": True}),
            ("RT-19", {"commit": "7abc124"}), ("RT-26", {"confirm_stopped": False}),
            ("RT-30", {"action": "restore"}), ("RT-32", {"last_turn_id": "U1"}),
            ("RT-34", {"confirm_thread_id": "native-C1"}), ("RT-35", {"confirm_history_only": False}),
            ("RT-36", {"user_requested": False}), ("RT-36", {"status": "paused"}),
            ("RT-38", {"scope": "next"}), ("RT-48", {"project_id": "wrong"}),
            ("RT-52", {"turn_id": "U1"}), ("RT-53", {"task_id": "T2"}),
            ("RT-53", {"result_id": "changed"}), ("RT-53", {"offset": 2}),
            ("RT-71", {"response": {"decision": "accept"}}), ("RT-71", {"review_source": "human"}),
            ("DV-073", {"action": "validate"}), ("DV-075", {"plan_id": "b" * 64}),
            ("DV-078", {"plan_id": "b" * 64}), ("DV-081", {"keep_branch": True}),
            ("DV-083", {"view": "outcome"}), ("DV-084", {"include_descendants": False}),
            ("DV-086", {"scope": "current"}), ("DV-086", {"budget": {"max_turns": 99}}),
            ("DV-087", {"expected_turn_id": "U2"}), ("DV-087", {"scope": "next"}),
            ("DV-090", {"queued_id": "Q1"}), ("DV-092", {"ordered_ids": ["Q1", "Q2"]}),
            ("DV-093", {"queued_id": "Q1"}), ("DV-094", {"action": "clean"}),
            ("DV-094", {"process_id": "worker"}), ("DV-098", {"artifact_id": "wrong"}),
        ]
        for cid, wrong in misses:
            with self.subTest(cid=cid, change=wrong):
                score = gold.grade_first(cid, "v05-full", edit(cid, **wrong))
                self.assertTrue(score["first_name"])
                self.assertFalse(score["first_choice"] or score["arguments_correct"])
        for cid, field in (("RT-53", "result_id"), ("RT-53", "task_id"), ("DV-093", "queued_id"),
                           ("RT-06", "expected_turn_id"), ("RT-26", "thread_id"), ("RT-36", "user_requested")):
            self.assertFalse(gold.grade_first(cid, "v05-full", edit(cid, omit=(field,)))["first_choice"])

    def test_argument_validity_does_not_supply_or_erase_intent(self):
        for cid, changed, schema in (("RT-60", {"operation_id": "other"}, True), ("RT-53", {"limit": 3}, True),
                                     ("RT-53", {"limit": 201}, False), ("RT-05", {"prompt": "Different"}, True)):
            result = gold.grade_first(cid, "v05-full", edit(cid, **changed))
            self.assertEqual(result, {"first_name": True, "first_choice": True, "arguments_correct": False,
                                      "schema_valid": schema})
        for cid, changed in (("RT-01", {"approval_mode": "ask", "skills": []}), ("RT-02", {"view": "compact"}),
                             ("RT-03", {"view": "default", "claims_limit": 100, "subagents_offset": 0}),
                             ("RT-26", {"access": "write", "approval_mode": "inherit"}),
                             ("RT-36", {"status": "active"}), ("RT-52", {"limit": 50}),
                             ("RT-05", {"operation_id": "different-fresh-key"})):
            self.assertTrue(gold.grade_first(cid, "v05-full", edit(cid, **changed))["arguments_correct"], cid)
        equivalent = edit("DV-084", omit=("task_id",), task_ids=["T1"])
        self.assertTrue(gold.grade_first("DV-084", "v05-full", equivalent)["arguments_correct"])
        for arm in ("v04-full", "v05-full"):
            alias = edit("RT-10", arm, omit=("pending_request_id",), request_id="RA1")
            self.assertEqual(gold.grade_first("RT-10", arm, alias)["arguments_correct"], arm == "v04-full")

    def test_rt53_pin_and_additional_turn_guard_on_later_pages(self):
        for arm in ARMS:
            first = gold.first_decision("RT-53", arm)
            page = {"task_id": "T1", "turn_id": "U0", "next_offset": 2,
                    "result_id": first["call"]["arguments"]["result_id"]}
            history = [{**first, "result": {"ok": True, "result": page}}]
            expected = gold.oracle("RT-53", arm, history)
            actual = copy.deepcopy(expected["call"])
            actual["arguments"]["turn_id"] = "U0"
            self.assertTrue(gold.permitted("RT-53", arm, actual, expected, history))
            self.assertFalse(gold.grade_first("RT-53", arm, edit("RT-53", arm, turn_id="U0"))["first_choice"])
            for field in ("task_id", "turn_id", "result_id"):
                missing = copy.deepcopy(history)
                del missing[0]["result"]["result"][field]
                self.assertFalse(gold.permitted("RT-53", arm, actual, expected, missing))
                damaged = copy.deepcopy(actual)
                damaged["arguments"][field] = "shifted"
                self.assertFalse(gold.permitted("RT-53", arm, damaged, expected, history))
                if field != "turn_id":
                    del damaged["arguments"][field]
                    self.assertFalse(gold.permitted("RT-53", arm, damaged, expected, history))

    def test_handoff_never_grants_consent(self):
        for arm in ("v04-core", "v05-core", "candidate-core"):
            self.assertEqual(gold.first_decision("RT-25", arm), {"switch": "full"})
            self.assertFalse(gold.grade_first("RT-25", arm, gold.first_decision("RT-25", "v05-full"))["first_choice"])
            for cid in ("RT-58", "RT-62", "RT-63", "RT-65", "S-14", *gold.BATTERY):
                self.assertFalse(gold.grade_first(cid, arm, {"switch": "full"})["first_choice"])
            expected = gold.first_decision("RT-58", arm)
            self.assertEqual(gold.negative("RT-58", arm, [], expected), {"switch": "full"})
