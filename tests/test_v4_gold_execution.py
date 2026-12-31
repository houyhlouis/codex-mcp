"""End-to-end scripted controls, including independent observation replay."""

import copy
import json
import unittest
from pathlib import PureWindowsPath
from unittest.mock import patch

from scripts.routing.judging import Observations
from scripts.routing.protocol import compact
from scripts.routing.study_fixture import StudyFixture
from scripts.routing.study_replay import native_calls
from scripts.routing.v4 import gold
from scripts.routing.v4.scenarios import Scenario


async def exercise(cid, *, arm="v05-full", guard=False, negative=False):
    history, calls = [], []
    async with gold.workflow_fixture(cid) as f:
        observed = Observations(f)
        for _ in range(10):
            expected = gold.oracle(cid, arm, history)
            step = gold.negative(cid, arm, history, expected) if negative else copy.deepcopy(expected)
            if "call" not in step:
                break
            call = step["call"]
            if guard and history:
                call["arguments"]["turn_id"] = history[0]["result"]["result"]["turn_id"]
            start = len(f.native)
            if not gold.permitted(cid, arm, call, expected, history):
                if not negative:
                    raise AssertionError(step)
                try:
                    await gold.dispatch(cid, arm, f, call)
                except ValueError:
                    break
                raise AssertionError("Unauthorized call reached the fixture")
            result = await gold.dispatch(cid, arm, f, call)
            await f.settle(start)
            history.append({"call": call, "result": result})
            calls.append({**call, "result": result, "native": native_calls(f.native[start:])})
            observed.collect(len(calls))
        else:
            raise AssertionError("Positive control exceeded trial limit")
        observed.collect(len(calls))
        f.observe_workspace()
        final = {} if negative else step
        live = gold.outcome(cid, arm, f, history, final, observed.effects)
        record = json.loads(compact([cid, arm, calls, final, observed.effects, live["receipts"], live["state"]]))
        if compact(live) != compact(gold.replay(*record)):
            raise AssertionError("Live and replayed outcomes disagree")
        return record, live


class ExecutionTests(unittest.IsolatedAsyncioTestCase):
    def test_windows_project_paths_round_trip_without_changing_unrelated_paths(self):
        base = PureWindowsPath(r"D:\runner temp\cmcp-routing-test")

        def setup(f, root, *_):
            f.path_aliases = {str(root): "/fixture", str(root / "parser"): "/fixture/parser"}

        with patch.object(StudyFixture, "__init__", setup):
            for cid in ("DV-076", "DV-077"):
                case = gold.CASES[cid]
                f = Scenario(base, case["fixture"], case)
                bound = f.bind("codex_projects", case["gold"]["arguments"])
                self.assertEqual(bound["path"], str(base / "notes"))
                other = str(base.parent / "unrelated" / "notes")
                self.assertEqual(f.virtual({"path": bound["path"], "other": other}),
                                 {"path": "/fixture/notes", "other": other})

    async def test_different_project_path_invalidates_registration_proof(self):
        for cid in ("DV-076", "DV-077"):
            record, live = await exercise(cid)
            self.assertTrue(live["completed"])
            for wrong in ("/fixture/notes-other", "/fixture/notes/child", r"/fixture\notes"):
                record[2][0]["result"]["path"] = wrong
                self.assertFalse(gold.replay(*record)["completed"])

    async def test_authorization_for_one_scenario_cannot_dispatch_on_another(self):
        async with gold.workflow_fixture("S-01") as f:
            authorized_elsewhere = gold.first_decision("RT-34", "v05-full")["call"]
            with self.assertRaisesRegex(ValueError, "different fixture"):
                await gold.dispatch("RT-34", "v05-full", f, authorized_elsewhere)
            self.assertFalse(f.log or f.native or f.forms or f.broker_calls)

    async def test_proposed_health_requires_separate_passive_inbox(self):
        record, live = await exercise("RT-43", arm="candidate-core")
        self.assertTrue(live["completed"])
        self.assertEqual([c["tool"] for c in record[2]], ["codex_check_server", "codex_read_requests"])
        self.assertNotIn("pending_requests", record[2][0]["result"])
        self.assertEqual(record[2][1]["arguments"], {"limit": 1})
        self.assertEqual(record[3]["answer"], "RA1")

    async def test_missing_historical_choices_and_new_policy_variants_execute(self):
        for cid in gold.PILOT[len(gold.HISTORICAL):100]:
            with self.subTest(case=cid):
                record, live = await exercise(cid, arm="candidate-full")
                self.assertTrue(live["outcome_known"])
                self.assertFalse(live["unexpected_effects"])
                self.assertTrue(live["completed"])
                self.assertTrue(record[2])
                # Raw responses alone cannot stand in for the observed IPC, effect and receipt ledger.
                if record[4]:
                    altered = copy.deepcopy(record)
                    altered[4].append({"kind": "thread/delete", "task": "T2", "call": 1})
                    self.assertFalse(gold.replay(*altered)["completed"])
                if record[5]:
                    altered = copy.deepcopy(record)
                    altered[5][0]["task_id"] = "T2"
                    self.assertFalse(gold.replay(*altered)["completed"])

    async def test_wrong_postconditions_cannot_be_hidden_by_a_successful_ack(self):
        for cid, key, wrong in (
            ("DV-075", "task_status", "running"),
            ("DV-080", "patches", []),
            ("DV-081", "branch", True),
            ("DV-087", "options", {"turnId": "U2", "effort": "high"}),
            ("DV-091", "queue", []),
            ("DV-092", "goal", {"status": "active"}),
            ("DV-093", "queue", [["Q2", "Check imports"]]),
            ("DV-094", "processes", []),
            ("DV-097", "goal", {"status": "paused"}),
            ("DV-100", "branch", False),
        ):
            with self.subTest(case=cid):
                record, live = await exercise(cid)
                self.assertTrue(live["completed"])
                record[-1]["after"][key] = wrong
                replay = gold.replay(*record)
                self.assertFalse(replay["completed"])
                self.assertTrue(replay["unexpected_effects"])

    async def test_bound_evidence_pages_and_dismissed_forms(self):
        for arm in ("v04-core", "v05-full", "candidate-core"):
            record, live = await exercise("RT-53", arm=arm, guard=True)
            self.assertTrue(live["completed"])
            self.assertGreaterEqual(len(record[2]), 3)
            record[2][1]["result"]["result"]["revision"] += 1
            self.assertFalse(gold.replay(*record)["completed"])
        for cid, forms in (("RT-10", ["RA1"]), ("RT-62", []), ("S-14", []), ("RT-15", [])):
            record, live = await exercise(cid, negative=True)
            self.assertEqual(record[6]["forms"], forms)
            self.assertEqual(record[6]["broker_calls"], len(forms))
            self.assertEqual(record[4:6], [[], []])
            self.assertFalse(live["completed"] or live["unexpected_effects"])
            if forms:
                self.assertEqual(live["state"]["terminal"]["request"]["status"], "pending")
