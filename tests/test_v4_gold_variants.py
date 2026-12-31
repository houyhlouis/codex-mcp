"""Public numeric fixture perturbations only. No holdout prompts or model calls."""

import copy
import unittest
from contextlib import contextmanager
from unittest.mock import patch

from scripts.routing.protocol import compact
from scripts.routing.v4 import gold, mapping, variants
from tests.test_v4_gold import edit
from tests.test_v4_gold_execution import exercise


@contextmanager
def variant(template, **parameters):
    # Exercise the public workflow with a changed synthetic input. Retain
    # its public text and do not represent it as a sampled private scenario.
    cid = "TEST-" + template
    row = gold.bind_private(gold.CASES[template], parameters)
    with patch.dict(gold.CASES, {cid: {**row, "id": cid}}):
        yield cid


class ScopeTests(unittest.TestCase):
    def test_historical_aliases_cannot_overwrite_explicit_selectors(self):
        for cid, change in (
            ("RT-25", {"source": "bridge"}), ("RT-26", {"source": "native"}),
            ("RT-21", {"view": "list"}), ("RT-22", {"view": "details"}),
            ("RT-02", {"source": "bridge"}), ("RT-16", {"view": "health"}),
            ("RT-08", {"mode": "steer"}), ("RT-24", {"action": "archive"}),
            ("RT-45", {"kind": "skills"}), ("RT-40", {"view": "health"}),
            ("RT-51", {"view": "result"}), ("RT-71", {"decision": "accept"}),
        ):
            with self.subTest(cid=cid, fields=change):
                proposal = edit(cid, "v04-full", **change)
                score = gold.grade_first(cid, "v04-full", proposal)
                self.assertTrue(score["first_name"])
                self.assertFalse(score["first_choice"] or score["schema_valid"] or score["arguments_correct"])

    def test_unapproved_inputs_and_projection_changes_are_not_paging_misses(self):
        for cid, change in (
            ("RT-03", {"claims_offset": 100}), ("RT-03", {"subagents_offset": 1}),
            ("RT-01", {"context_files": ["/test"]}), ("RT-01", {"collaboration_mode": "plan"}),
            ("RT-02", {"view": "bad"}), ("RT-01", {"model": "small"}), ("RT-01", {"skills": ["new"]}),
            ("RT-05", {"effort": "high"}), ("RT-05", {"images": ["/test"]}),
            ("RT-07", {"context_files": ["/outside"]}), ("RT-08", {"contract": {"budget": 500}}),
        ):
            with self.subTest(case=cid, change=change):
                wrong = edit(cid, **change)
                score = gold.grade_first(cid, "v05-full", wrong)
                self.assertFalse(score["first_choice"] or score["arguments_correct"])
                self.assertFalse(gold.recoverable(cid, "v05-full", wrong["call"],
                                                  gold.first_decision(cid, "v05-full"), []))
        for cid, defaults in (
            ("RT-03", {"subagents_offset": 0, "claims_offset": 0}),
            ("RT-02", {"view": "compact"}), ("RT-01", {"collaboration_mode": "default", "skills": []}),
        ):
            self.assertTrue(gold.grade_first(cid, "v05-full", edit(cid, **defaults))["arguments_correct"])

    def test_recovery_never_rewrites_a_target_pin_or_effect(self):
        for arm in ("v04-core", "v05-full", "candidate-core"):
            expected = gold.first_decision("RT-53", arm)
            bad_size = edit("RT-53", arm, limit=3)
            self.assertTrue(gold.recoverable("RT-53", arm, bad_size["call"], expected, []))
            for changes in ({"task_id": "T2"}, {"result_id": "wrong"}, {"offset": 2},
                            {"limit": True}, {"approved": True}, {"view": "artifact"}):
                wrong = copy.deepcopy(bad_size["call"])
                wrong["arguments"].update(changes)
                self.assertFalse(gold.recoverable("RT-53", arm, wrong, expected, []))
            current = gold.first_decision("RT-15", arm)
            self.assertFalse(gold.recoverable("RT-15", arm, edit("RT-15", arm, refresh=False, limit=3)["call"],
                                              current, []))

    def test_whole_page_minima_come_from_the_registered_fixture(self):
        for template, params, n in (
            ("DV-089", {"queued": 45}, 45), ("DV-082", {"prior_decisions": 35}, 35),
            ("DV-088", {"children": 50, "direct": 49}, 50), ("RT-14", {"messages": 50}, 50),
            ("RT-37", {"processes": 45}, 45), ("RT-39", {"registered": 45}, 45),
        ):
            with self.subTest(template=template), variant(template, **params) as cid:
                for arm in ("v04-full", "v05-full", "candidate-full"):
                    expected = gold.first_decision(cid, arm)
                    for limit in (2, n - 1, n, n + 1):
                        actual = edit(cid, arm, limit=limit)
                        result = gold.grade_first(cid, arm, actual)
                        self.assertTrue(result["schema_valid"] and result["first_choice"])
                        self.assertEqual(result["arguments_correct"], limit >= n)
                        if limit < n:
                            self.assertTrue(gold.recoverable(cid, arm, actual["call"], expected, []))

    def test_closed_fields_and_substantive_identity(self):
        self.assertEqual({gold.operation_id(cid) for cid in variants.TYPES}, gold.OPERATIONS)
        for template, values in (
            ("RT-15", {"children": 51, "direct": 50}), ("RT-15", {"children": True, "direct": 1}),
            ("RT-15", {"children": 3, "direct": 4}), ("RT-15", {"children": 3, "direct": 2, "task_id": "T9"}),
            ("RT-01", {"examples": "1"}), ("RT-01", {"examples": 4, "prompt": "hold"}),
            ("DV-090", {"queued": 3, "position": 4}), ("RT-36", {"goal_tokens": 5000}),
            ("DV-098", {"byte_count": 13143}), ("S-01", {"confirmed": True}), ("RT-13", {"messages": 1025}),
        ):
            with self.subTest(template=template), self.assertRaises(ValueError):
                gold.bind_private(gold.CASES[template], values)
        identity = gold.scenario_identity
        first = gold.bind_private(gold.CASES["RT-15"], {"children": 57, "direct": 12})
        same = gold.bind_private(gold.CASES["ZH-015"], {"children": 57, "direct": 12})
        other = gold.bind_private(gold.CASES["RT-15"], {"children": 57, "direct": 11})
        self.assertEqual(identity(first), identity({**same, "id": "different", "cluster": "different"}))
        self.assertNotEqual(identity(first), identity(other))
        self.assertNotEqual(identity(first), identity(gold.CASES["RT-15"]))

    def test_proposed_guidance_preserves_opaque_and_native_payloads(self):
        link = {"tool": "codex_evidence", "arguments": {"view": "result", "task_id": "T1", "result_id": "PIN"}}
        result = {"ok": True, "outcomes": [{"result_ref": link}], "events": [{"data": {"next_steps": [link]}}]}
        saved = compact(result)
        shown = mapping.present({"tool": "codex_wait", "arguments": {}}, result)
        self.assertEqual(shown["outcomes"][0]["result_ref"], {**link, "tool": "codex_read_output"})
        self.assertEqual(shown["events"], result["events"])
        self.assertEqual(compact(result), saved)


class VariantExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_head_and_tail_reads_are_both_scoped(self):
        for arm in ("v04-full", "v05-full"):
            for count in (100, 101, 1024):
                with self.subTest(arm=arm, count=count), variant("RT-13", messages=count) as cid:
                    record, result = await exercise(cid, arm=arm)
                    self.assertTrue(result["completed"], result["unexpected_effects"])
                    directions = [r["sortDirection"] for r in result["state"]["item_reads"]]
                    self.assertEqual(directions, ["asc"] if count == 100 else ["asc", "desc"])
                    record[-1]["item_reads"][-1]["turnId"] = "U2"
                    self.assertFalse(gold.replay(*record)["completed"])
                    record[-1]["item_reads"][-1]["turnId"] = "U1"
                    record[2][0]["native"].pop()
                    self.assertFalse(gold.replay(*record)["completed"])

    async def test_proposed_child_continuation_and_verified_capability_count(self):
        with variant("RT-15", children=57, direct=12) as cid:
            record, result = await exercise(cid, arm="candidate-core")
            self.assertTrue(result["completed"], result["unexpected_effects"])
            children = record[3]["answer"]["children"]
            self.assertEqual((len(children), sum(children.values())), (57, 12))
            for current, following in zip(record[2], record[2][1:]):
                step, = current["result"]["next_steps"]
                self.assertEqual(step["tool"], "codex_find_subagents")
                self.assertEqual(step["arguments"], following["arguments"])
                self.assertNotIn("codex_get", current["result"]["note"])

    async def test_material_variation_binds_routes_postconditions_and_answers(self):
        for template, parameters in (
            ("RT-01", {"examples": 18}), ("RT-04", {"after": 50, "records": 9}),
            ("RT-39", {"registered": 12}), ("DV-076", {"registered": 12}), ("DV-077", {"registered": 12}),
            ("RT-40", {"used_percent": 91}), ("RT-48", {"enabled": 4, "disabled": 2}),
            ("RT-53", {"prior_claims": 8}), ("RT-68", {"examples": 10}),
            ("RT-70", {"saved_turns": 8}), ("RT-72", {"examples": 43}),
            ("DV-082", {"prior_decisions": 35}), ("DV-088", {"children": 50, "direct": 49}),
            ("DV-093", {"queued": 6, "position": 4}), ("DV-098", {"byte_count": 34001}),
        ):
            with self.subTest(template=template), variant(template, **parameters) as cid:
                record, result = await exercise(cid)
                self.assertTrue(result["completed"], result["unexpected_effects"])
                if template == "DV-093":
                    self.assertEqual(record[2][0]["arguments"]["queued_id"], "Q4")
                    record[-1]["after"]["queue"].clear()
                elif template == "RT-40":
                    self.assertEqual(record[3]["answer"], 91)
                    record[2][0]["result"]["rateLimits"]["primary"]["usedPercent"] = 10
                else:
                    record[-1]["after"]["fixture"].clear()
                self.assertFalse(gold.replay(*record)["completed"])
