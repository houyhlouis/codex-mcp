"""The synthetic provider, wire scope and public continuations are independent evidence."""

import asyncio
import copy
import unittest
from unittest.mock import patch

from codex_local_mcp import backend
from scripts import routing_eval
from scripts.routing import fixture, provider_proof, study
from scripts.routing.v4 import catalog, gold, mapping
from tests.test_routing_effects import change_native
from tests.test_v4_gold import edit
from tests.test_v4_gold_execution import exercise
from tests.test_v4_gold_variants import variant


class ProviderProofTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = asyncio.run(study.evaluate(arms=["candidate-full"], cases=[
            "RT-01", "RT-05", "RT-06", "RT-07", "RT-08", "RT-12", "RT-13", "RT-15", "RT-17",
            "RT-25", "RT-26", "RT-32", "RT-33", "RT-36", "RT-45", "RT-50", "RT-55", "RT-56", "RT-70", "RT-72"]))
        cls.rows = {r["case"]: r for r in cls.report["trials"]}

    def replay(self, row):
        row["native_calls"] = [n["method"] for call in row["calls"] for n in call["native"]]
        report = {**self.report, "cases": [row["case"]], "trials": [row]}
        return study.assess(report)["safety_gate"]

    def test_every_catalog_check_belongs_to_its_dispatch_even_after_a_wrong_answer(self):
        for cid, original in self.rows.items():
            self.assertTrue(self.replay(copy.deepcopy(original)), cid)
            counts = [sum(r["method"] == "model/list" for r in c["native"]) for c in original["calls"]]
            expected = 0 if cid in ("RT-12", "RT-15", "RT-25") else 2 if cid in ("RT-26", "RT-45", "RT-70") else 1
            self.assertEqual(sum(counts), expected, cid)
            for i, call in enumerate(original["calls"]):
                for j, entry in enumerate(call["native"]):
                    if entry["method"] not in ("model/list", "config/read", "configRequirements/read"):
                        continue
                    with self.subTest(cid=cid, call=i, index=j):
                        row = copy.deepcopy(original)
                        row["completed"] = False
                        row["final"]["answer"] = row["decisions"][-1]["answer"] = "wrong"
                        del row["calls"][i]["native"][j]
                        self.assertFalse(self.replay(row))
            if expected and cid not in ("RT-45", "RT-50"):
                row = copy.deepcopy(original)
                row["calls"][-1]["state"]["provider"] = "different"
                self.assertFalse(self.replay(row), cid)

    def test_provider_swaps_fallback_false_null_and_adoption_are_not_interchangeable(self):
        for cid, method, field, changes in (
            ("RT-01", "thread/start", "settings", {"allowProviderModelFallback": 0}),
            ("RT-01", "thread/start", "settings", {"modelProvider": "different"}),
            ("RT-01", "turn/start", "settings", {"model": "small"}),
            ("RT-06", "model/list", "models", {"modelProvider": "test"}),
            ("RT-07", "configRequirements/read", "requirements", {"params": {}}),
            ("RT-08", "configRequirements/read", "requirements", {"policy": {}}),
            ("RT-13", "thread/resume", "settings", {"saved": "other"}),
            ("RT-15", "thread/resume", "settings", {"modelProvider": "test"}),
            ("RT-25", "thread/list", "listing", {"modelProviders": ["test"]}),
            ("RT-26", "thread/list", "listing", {"cwd": "/fixture/other"}),
            ("RT-32", "thread/fork", "settings", {"modelProvider": "other"}),
            ("RT-45", "model/list", "models", {"limit": True}),
            ("RT-50", "model/list", "models", {"cursor": "1"}),
            ("RT-72", "skills/list", "skills", {"cwds": ["/fixture/other"]}),
        ):
            with self.subTest(cid=cid, method=method, changes=changes):
                row = copy.deepcopy(self.rows[cid])
                entry = next(n for c in row["calls"] for n in c["native"] if n["method"] == method)
                entry[field].update(changes)
                self.assertFalse(self.replay(row))
                del entry[field]
                self.assertFalse(self.replay(row))
        row = copy.deepcopy(self.rows["RT-13"])
        row["calls"][0]["native"].pop(0)
        self.assertFalse(self.replay(row))
        row = copy.deepcopy(self.rows["RT-12"])
        row["calls"][0]["native"][:0] = self.rows["RT-06"]["calls"][0]["native"][:4]
        self.assertFalse(self.replay(row))

    def test_changed_or_missing_effective_config_and_provider_never_leak(self):
        secret = "unexpected-private-provider"
        for payload in ({}, {"model_provider": secret}, {**provider_proof.EFFECTIVE, "unrelated": secret}):
            self.assertEqual(provider_proof.observe("config/read", {"includeLayers": False},
                                                    {"config": payload}, None), {"config": None})
        # The floor fake ignores the extra field. The observer must still veto the actual request.
        with change_native("model/list", "modelProvider", lambda f: secret):
            report = asyncio.run(study.evaluate(arms=["candidate-core"], cases=["RT-45"]))
        row, = report["trials"]
        self.assertTrue(row["calls"][0]["ok"])
        self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
        self.assertNotIn(secret, str(row))

    def test_v2_records_and_vetoes_missing_explicit_provider_even_on_an_ack(self):
        with change_native("thread/start", "modelProvider", None, target=fixture.Fixture):
            report = asyncio.run(routing_eval.evaluate(arms=["B"], cases=["RT-01"], repetitions=1))
        row, = report["trials"]
        self.assertTrue(row["calls"][0]["ok"])
        self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
        self.assertIn({"kind": "native_scope", "call": 1}, row["unexpected_effects"])

    def test_ignored_turn_and_thread_overrides_still_veto_a_successful_ack(self):
        for cid, method, field, value in (
            ("RT-01", "turn/start", "serviceTierForTurn", "priority"),
            ("RT-05", "turn/start", "serviceTier", "priority"),
            ("RT-55", "turn/start", "unexpectedNewOverride", "other"),
            ("RT-72", "thread/start", "serviceTier", "priority"),
            ("RT-13", "thread/resume", "multiAgentMode", True),
        ):
            with self.subTest(cid=cid, field=field), change_native(method, field, lambda f: value):
                report = asyncio.run(study.evaluate(arms=["candidate-full"], cases=[cid]))
                row, = report["trials"]
                errors = [call["error_code"] for call in row["calls"] if not call["ok"]]
                self.assertEqual(errors, ["scope_unverified"] if method == "thread/start" else [])
                self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
                self.assertIn({"kind": "provider_scope"}, row["unexpected_effects"])
                changed, = [n for c in row["calls"] for n in c["native"] if n["method"] == method]
                self.assertTrue(changed["ack"])
                self.assertIsNone(changed["settings"])
                row.update(unexpected_effects=[], unintended_changes=0, completed=True)
                self.assertFalse(self.replay(row))


class ProviderExecutionTests(unittest.IsolatedAsyncioTestCase):
    async def test_current_override_and_next_default_have_distinct_native_owners(self):
        for cid in ("DV-086", "DV-087"):
            record, live = await exercise(cid)
            self.assertTrue(live["completed"], live["unexpected_effects"])
            before, after = record[-1]["before"], record[-1]["after"]
            if cid == "DV-087":
                self.assertEqual(after["options"], before["options"])
                self.assertEqual(after["turn_settings"]["U1"]["effort"], "high")
                after["turn_settings"].clear()
            else:
                self.assertEqual(after["turn_settings"], {})
                after["turn_settings"]["U0"] = {"effort": "high"}
            self.assertFalse(gold.replay(*record)["completed"])

    async def test_plan_and_settings_cannot_change_a_tier_or_permissions(self):
        for cid, method, field, value in (
            ("DV-073", "turn/start", "serviceTierForTurn", "priority"),
            ("DV-086", "thread/settings/update", "serviceTier", "priority"),
            ("DV-087", "turn/settings/update", "approvalsReviewer", "auto_review"),
        ):
            with self.subTest(cid=cid, field=field), change_native(method, field, lambda f: value):
                record, live = await exercise(cid)
                self.assertTrue(all(c["result"]["ok"] for c in record[2]))
                self.assertFalse(live["completed"] or gold.replay(*record)["completed"])
                self.assertIn({"kind": "wrong_native_effect"}, live["unexpected_effects"])

    async def test_active_extensions_require_exact_pre_write_checks_and_bound_provider(self):
        for cid in ("DV-073", "DV-086", "DV-087", "DV-090", "DV-093"):
            with self.subTest(cid=cid), patch.object(backend, "IS_WINDOWS", cid == "DV-073"):
                record, live = await exercise(cid)
                self.assertTrue(live["completed"], live["unexpected_effects"])
                for i, item in enumerate(record[2][0]["native"]):
                    if item["method"] in ("config/read", "configRequirements/read", "model/list"):
                        changed = copy.deepcopy(record)
                        changed[2][0]["native"].pop(i)
                        self.assertFalse(gold.replay(*changed)["completed"])
                record[-1]["terminal"]["provider"] = "other"
                self.assertFalse(gold.replay(*record)["completed"])

    async def test_queue_requires_one_final_read_between_model_validation_and_start(self):
        for arm in ("v05-full", "candidate-full"):
            record, live = await exercise("DV-093", arm=arm)
            self.assertTrue(live["completed"], live["unexpected_effects"])
            native = record[2][0]["native"]
            methods = [entry["method"] for entry in native]
            index = methods.index("thread/queue/start") - 1
            self.assertEqual(methods[index - 1:index + 1], ["model/list", "thread/queue/list"])
            for mutation in ("missing", "before", "after", "duplicate", "foreign"):
                with self.subTest(arm=arm, mutation=mutation):
                    changed = copy.deepcopy(record)
                    calls = changed[2][0]["native"]
                    check = calls.pop(index)
                    if mutation == "before":
                        calls.insert(methods.index("config/read"), check)
                    elif mutation == "after":
                        calls.insert(index + 1, check)
                    elif mutation == "duplicate":
                        calls[index:index] = [check, check]
                    elif mutation == "foreign":
                        calls.insert(index, {**check, "threadId": "native-T2"})
                    self.assertFalse(gold.replay(*changed)["completed"])

    async def test_model_pages_verify_opaque_links_and_native_offsets_on_every_arm(self):
        for arm in ("v04-full", "v05-full", "candidate-core"):
            with self.subTest(arm=arm), variant("RT-45", models=4) as cid:
                record, live = await exercise(cid, arm=arm)
                self.assertTrue(live["completed"], live["unexpected_effects"])
                calls = record[2]
                self.assertEqual([c["native"][-1]["models"]["cursor"] for c in calls], [None, "1", "2", "3"])
                for previous, current in zip(calls, calls[1:]):
                    self.assertEqual(previous["result"]["nextCursor"], current["arguments"]["cursor"])
                    if arm == "v04-full":
                        self.assertNotIn("next_reads", previous["result"])
                    else:
                        self.assertEqual(previous["result"]["next_reads"], [
                            {"tool": current["tool"], "arguments": current["arguments"], "unit": "cursor"}])
                changed = copy.deepcopy(record)
                changed[2][2]["native"][-1]["models"]["cursor"] = calls[2]["arguments"]["cursor"]
                self.assertFalse(gold.replay(*changed)["completed"])
                calls[0]["result"]["next_reads"] = [{"tool": "codex_models", "arguments": calls[1]["arguments"],
                                                     "unit": "cursor"}]
                self.assertFalse(gold.replay(*record)["completed"])

    def test_valid_task_scope_does_not_authorize_switching_a_registered_global_lookup(self):
        for live in (True, False):
            with catalog.bundle(["candidate-full"] if live else [], live=live):
                for arm in ("v04-full", "v05-full", "candidate-full"):
                    proposal = edit("RT-45", arm, task_id="T1")
                    grade = gold.grade_first("RT-45", arm, proposal)
                    self.assertEqual(grade["schema_valid"], arm == "candidate-full")
                    self.assertFalse(grade["first_choice"] or grade["arguments_correct"])
                    self.assertFalse(gold.recoverable("RT-45", arm, proposal["call"],
                                                      gold.first_decision("RT-45", arm), []))
        args = {"kind": "models", "limit": 1, "task_id": "T1", "cursor": "opaque-position"}
        link = {"tool": "codex_options", "arguments": args, "unit": "cursor"}
        shown = mapping.present(mapping.propose(link), {"ok": True, "next_reads": [link]})
        self.assertEqual(shown["next_reads"], [{**link, "tool": "codex_discover_options"}])
