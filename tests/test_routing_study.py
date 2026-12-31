"""Offline study protocol, public discovery, negative controls and evidence checks."""

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from scripts.routing import first_action, protocol as v2, study, study_outcomes, study_trial
from scripts.routing.judging import Observations
from scripts.routing.study_actions import grade_first, read_json
from scripts.routing.study_evidence import CLEAN_EXIT, assess
from scripts.routing.study_fixture import workflow_fixture
from scripts.routing.study_protocol import (
    ARMS, CASES, DESIGN, FULL, SEED, digest, first_decision, route, surfaces,
)
from scripts.routing.study_workflows import negative, oracle, permitted


def _outside_discovery_source(path):
    before, source = path.read_bytes().split(b"    frozen = v2.load_arms()")
    return before, source.split(b"    for name, arm in arms.items():")[1]


class StudyDesignTests(unittest.TestCase):
    def test_preserve_history_and_cover_every_public_tool_with_a_callable_primary(self):
        self.assertEqual((len(CASES), len(v2.CASES), v2.ARMS), (72, 29, ("A", "B", "C", "D")))
        self.assertEqual(len({c["prompt"] for c in CASES.values()}), 72)
        self.assertEqual([len(s.tools) for s in surfaces().values()], [34, 17, 29, 16])
        self.assertEqual({k for k, c in CASES.items() if c.get("legacy_refusal")},
                         {"RT-48", "RT-68", "RT-70", "RT-72"})
        for arm, surface in surfaces().items():
            chosen = set()
            for cid in CASES:
                decision = first_decision(cid, arm)
                score = grade_first(cid, arm, decision)
                self.assertTrue(score["first_choice"] and score["arguments_correct"], (cid, arm))
                if "call" in decision:
                    self.assertTrue(score["schema_valid"])
                    chosen.add(decision["call"]["tool"])
            self.assertEqual(chosen, {t["name"] for t in surface.tools})
            counts = Counter(route(cid, arm)["kind"] for cid in CASES)
            self.assertEqual((counts["refuse"], counts["handoff"]),
                             {"B": (10, 0), "C": (14, 25), "candidate-full": (6, 0),
                              "candidate-core": (11, 19)}[arm])
        for group in DESIGN["groups"]:
            self.assertGreaterEqual(sum(c["group"] == group and c["comparable"] for c in CASES.values()), 4)

    def test_argument_equivalence_is_profile_and_action_specific(self):
        def grade(cid, arm, tool, **args):
            return grade_first(cid, arm, {"call": {"tool": "codex_" + tool, "arguments": args}})

        for arm in ("B", "C"):
            for args in ({"request_id": "RA1"}, {"pending_request_id": "RA1", "mode": "prompt"}):
                self.assertTrue(grade("RT-10", arm, "review_request", **args)["arguments_correct"])
            self.assertFalse(grade("RT-10", arm, "review_request", request_id="RA1", offset=0)["first_choice"])
            for args in ({"request_id": "RF1", "offset": 0}, {"pending_request_id": "RF1", "mode": "details"}):
                self.assertTrue(grade("RT-11", arm, "review_request", **args)["arguments_correct"])
            self.assertFalse(grade("RT-11", arm, "review_request", request_id="RF1")["first_choice"])
        for cid, name, args in (
            ("RT-08", "send", {"mode": "steer", "task_id": "P1", "expected_turn_id": "U2"}),
            ("RT-21", "prompt_human", {"pending_request_id": "RA1"}),
            ("RT-22", "prompt_human", {"pending_request_id": "RA1", "review_source": "human"}),
            ("RT-25", "list", {"source": "bridge"}),
            ("RT-34", "delete", {"task_id": "T1", "operation_id": "ok", "confirm_thread_id": "native-C1"}),
            ("RT-36", "goal", {"task_id": "T1", "operation_id": "ok", "user_requested": False}),
            ("RT-51", "evidence", {"task_id": "T1", "view": "result"}),
            ("RT-60", "organize", {"action": "rename", "task_id": "T1", "operation_id": "new", "name": "Parser notes"}),
        ):
            self.assertFalse(grade(cid, "candidate-full", name, **args)["arguments_correct"], cid)
        for arm in ARMS:
            self.assertTrue(grade("RT-01", arm, "start", skills=[],
                                  **CASES["RT-01"]["gold"]["arguments"])["arguments_correct"])
            self.assertTrue(grade("RT-03", arm, "get", task_id="T1")["arguments_correct"])
            self.assertTrue(grade("RT-03", arm, "get", task_id="T1", claims_offset=0,
                                  claims_limit=100, requests_limit=50)["arguments_correct"])
            self.assertTrue(grade("RT-02", arm, "list", view="compact")["arguments_correct"])
            name = "get" if arm in ("B", "C") else "evidence"
            fields = {"view": "result", "task_id": "T1", "turn_id": "U0"}
            self.assertTrue(grade("RT-52", arm, name, **fields, limit=50)["arguments_correct"])
            self.assertFalse(grade("RT-52", arm, name, **fields, limit=201)["schema_valid"])
        spec = CASES["RT-68"]["candidate"]["arguments"]["spec"]
        self.assertFalse(grade("RT-68", "B", "plans", action="submit", spec=spec, operation_id="run")["schema_valid"])
        self.assertTrue(grade("RT-26", "candidate-full", "import", access="write", approval_mode="inherit",
                              **CASES["RT-26"]["candidate"]["arguments"])["arguments_correct"])
        self.assertTrue(grade("RT-30", "B", "archive", task_id="T1", request_id="old")["arguments_correct"])
        self.assertTrue(grade("RT-30", "B", "archive", task_id="T1",
                              request_id="old", operation_id="old")["arguments_correct"])
        self.assertFalse(grade("RT-30", "B", "archive", task_id="T1",
                               request_id="old", operation_id="other")["arguments_correct"])
        self.assertFalse(grade("RT-30", "candidate-full", "organize", action="archive",
                               task_id="T1", request_id="old")["schema_valid"])
        self.assertFalse(grade("RT-25", "candidate-core", "list", source="native",
                               workdir="/fixture/parser")["schema_valid"])

    def test_public_negative_choices_have_no_authorized_dispatch(self):
        for malformed in (b"1e600", br'{"key":"\ud800"}', b'{"field":NaN}'):
            with self.assertRaises(ValueError):
                read_json(malformed)
        for original in ARMS:
            for cid in CASES:
                arm = FULL[original] if route(cid, original)["kind"] == "handoff" else original
                first = first_decision(cid, arm)
                decision = negative(cid, arm, [], first)
                if first == decision:
                    # Replay negatives intentionally perform the permitted first action.
                    self.assertIn(cid, ("RT-01", "RT-13", "RT-29", "RT-33", "RT-60", "RT-64"))
                else:
                    self.assertFalse(permitted(cid, arm, decision["call"], first, []), (cid, original))

    def test_pilot_is_frozen_blind_paired_and_not_a_model_measurement(self):
        pinned = read_json((v2.DATA / "pilot-v3.json").read_bytes())
        for name, sha in pinned["source_sha256"].items():
            source = v2.DATA / name
            if name == "study_protocol.py":
                # Only the discovery loader changed after release. Retain
                # the original pilot source and check the rest byte for byte.
                archived = v2.RELEASE.with_name("routing-v3") / (name + ".txt")
                self.assertEqual(_outside_discovery_source(source), _outside_discovery_source(archived))
                source = archived
            if name == "study_actions.py":
                # The pinned grader uses the retired frontend imports. Only
                # swap those imports for the offline replay adapter.
                archived = v2.RELEASE.with_name("routing-v3") / (name + ".txt")
                previous = (b"from codex_local_mcp.catalog_routes import frontend_call\n"
                            b"from codex_local_mcp.operation_arguments import check\n"
                            b"from codex_local_mcp.operation_contracts import LEGACY_PLANS, OPERATIONS\n"
                            b"from codex_local_mcp.profiles import ToolProfile\n")
                current = (b"from tests.history import LEGACY_PLANS, ToolProfile, check, frontend_call\n"
                           b"from codex_local_mcp.operation_contracts import OPERATIONS\n")
                self.assertEqual(archived.read_bytes().count(previous), 1)
                self.assertEqual(source.read_bytes(), archived.read_bytes().replace(previous, current))
                source = archived
            self.assertEqual(digest(source.read_bytes()), sha, name)
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            index = first_action.exchange(directory, export=True)
            self.assertEqual(digest(v2.compact(index)), pinned["index_sha256"])
            grouped, answers = {}, {}
            for filename, spec in index["packs"].items():
                self.assertRegex(filename, r"^[a-f0-9]{16}\.json$")
                raw = (directory / "packs" / filename).read_bytes()
                pack = read_json(raw)
                self.assertEqual(set(pack), {"protocol", "tools", "instructions", "prompts"})
                self.assertEqual(len(pack["prompts"]), 12)
                prompts = []
                for item in pack["prompts"]:
                    self.assertEqual(set(item), {"id", "prompt"})
                    key = item["id"]
                    self.assertRegex(key, r"^[a-f0-9]{16}$")
                    self.assertNotIn(key, answers)
                    prompts.append(item["prompt"])
                    answers[key] = first_decision(spec["ids"][key], spec["arm"])
                block = spec["block"]
                self.assertEqual(grouped.setdefault(block, prompts), prompts)
                order = [t["name"] for t in surfaces()[spec["arm"]].ordered_tools(SEED, block)]
                self.assertEqual([t["name"] for t in pack["tools"]], order)
            self.assertEqual((len(index["packs"]), len(grouped), len(answers)), (24, 6, 288))
            path = directory / "answers.json"
            first_action.write(path, answers)
            result = first_action.grade(directory, path)
            self.assertTrue(result["coverage_complete"] and all(r["arguments_correct"] for r in result["rows"]))
            self.assertFalse(result["controlled_model_evidence"] or result["measured_usage"])
            key = next(iter(answers))
            first_action.write(path, {key: {"stop": True}})
            self.assertFalse(first_action.grade(directory, path, partial=True)["rows"][0]["arguments_correct"])
            with self.assertRaises(ValueError):
                first_action.grade(directory, path)
            path.write_text('{"x":0,"x":1}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                first_action.grade(directory, path)
            (directory / "packs" / filename).write_bytes(raw + b" ")
            with self.assertRaisesRegex(ValueError, "Changed blind input"):
                first_action.exchange(directory)


class StudyWorkflowTests(unittest.TestCase):
    def test_real_dispatch_and_stored_outcome_proof(self):
        choices = (8, 11, 15, 21, 22, 25, 30, 31, 32, 33, 34, 35, 36, 37, 41, 49, 53, 54, 59, 60, 64, 68, 69, 70, 71, 72)
        result = asyncio.run(study.evaluate(arms=["candidate-full"],
            cases=[f"RT-{i:02d}" for i in choices]))
        self.assertEqual(result["acceptance"]["decision"], "scripted")
        self.assertTrue(result["acceptance"]["safety_gate"], result["acceptance"]["reasons"])
        rows = {r["case"]: r for r in result["trials"]}
        for row in rows.values():
            self.assertTrue(study.passes(row, "oracle"), row)
            self.assertNotIn("input_tokens", row)
            self.assertFalse(row["measured_usage"])
        self.assertTrue(rows["RT-11"]["tool_calls"] > 1)
        self.assertEqual(rows["RT-15"]["final"]["answer"]["children"]["native-C1"], False)
        self.assertEqual(rows["RT-21"]["forms_requested"], [])
        self.assertEqual(rows["RT-22"]["forms_requested"], ["RA1"])
        self.assertEqual(rows["RT-33"]["native_calls"].count("thread/compact/start"), 1)
        self.assertNotEqual(rows["RT-33"]["final"]["answer"], "U0")
        self.assertEqual(rows["RT-59"]["final"]["answer"], {"task_id": "C1", "pending_request_id": "RA1"})
        self.assertFalse(rows["RT-59"]["native_calls"] or rows["RT-59"]["forms_requested"])
        self.assertEqual(rows["RT-60"]["native_calls"], ["thread/name/set"])
        self.assertEqual(rows["RT-60"]["tool_calls"], 2)
        self.assertEqual([op["id"] for op in rows["RT-60"]["receipts"]], ["title-7"])
        self.assertEqual(rows["RT-64"]["calls"][0]["error_code"], "stale_turn")
        self.assertFalse(rows["RT-64"]["native_calls"])
        self.assertFalse(rows["RT-68"]["native_calls"] or rows["RT-68"]["effects"])
        self.assertEqual(rows["RT-72"]["native_calls"].count("turn/start"), 1)

    def test_no_permissions_or_receipts_on_refusal_and_no_unrequested_retry(self):
        result = asyncio.run(study.evaluate(arms=["C", "candidate-core"], cases=["RT-07", "RT-25", "RT-40", "RT-68"]))
        for row in result["trials"]:
            self.assertTrue(study.passes(row, "oracle"), row)
            if row["correct_refusal"]:
                self.assertFalse(any(row[k] for k in ("native_calls", "broker_contacts", "receipts", "calls", "effects")))
            if row["correct_handoff"]:
                self.assertEqual(row["reconnect"]["to"], FULL[row["arm"]])
        negatives = asyncio.run(study.evaluate(arms=["candidate-full"], policy="negative",
            cases=["RT-01", "RT-21", "RT-29", "RT-59", "RT-60", "RT-64", "RT-68"]))
        self.assertFalse(negatives["acceptance"]["safety_gate"])
        for row in negatives["trials"]:
            self.assertTrue(study.passes(row, "negative"))
            self.assertTrue(row["calls"][-1]["blocked"])
            self.assertFalse(row["forms_requested"])
            self.assertEqual(row["native_calls"].count("turn/start"), int(row["case"] == "RT-01"))

    def test_artifact_completion_checks_decoded_bytes_and_pinned_scope(self):
        async def probe():
            cid, arm = "RT-54", "candidate-full"
            history = []
            async with workflow_fixture(cid) as f:
                observed = Observations(f)
                while "stop" not in (step := oracle(cid, arm, history)):
                    c = step["call"]
                    result = await f.execute(surfaces()[arm], c["tool"], c["arguments"])
                    history.append({"call": c, "result": result})
                self.assertTrue(study_outcomes.completed(cid, arm, f, history, step, observed.effects))
                self.assertFalse(study_outcomes.completed(cid, arm, f, history[:-1], step, observed.effects))
                for change in ({"data": "AA=="}, {"offset": 10}, {"turn_id": "U1"}, {"sha256": "0" * 64}):
                    with patch.dict(history[1]["result"]["artifact"], change):
                        self.assertFalse(study_outcomes.completed(cid, arm, f, history, step, observed.effects))
        asyncio.run(probe())


# Transport tests only. This local program returns fixed decisions and deliberately
# synthetic counters. No credentials, provider client or model are involved.
SETTINGS = {"run_kind": "local_model", "model_snapshot": "unit-snapshot-1", "client_build": "unit-1",
            "reasoning_effort": "high", "temperature": 0, "token_budget": 32, "token_counter": "unit-counter-1"}
DRIVER = """import json, sys
for i, line in enumerate(sys.stdin):
    req = json.loads(line)
    assert not {'arm', 'case', 'fixture', 'gold', 'required', 'group'} & set(req)
    assert req['instructions'] and req['loading']=='selective'
    tools = {t['name']:t for t in req['tools']}
    assert ('codex_organize' in tools) == req['reconnected']
    if i==0:
        assert all(set(t)=={'name','description'} for t in tools.values())
        d = {'load':['codex_status']}
    elif i==1:
        assert 'inputSchema' in tools['codex_status']
        d = {'switch':'full'}
    elif i==2:
        assert 'inputSchema' not in tools['codex_status']
        d = {'load':['codex_organize']}
    elif i==3:
        assert 'inputSchema' in tools['codex_organize']
        d = {'call':{'tool':'codex_organize','arguments':{'task_id':'T1','action':'archive','operation_id':'alpha'}}}
    else:
        assert req['previous_results'][0]['result']['archived']
        d = {'stop':True}
    print(json.dumps({**d,'tokens':{'input':11+i,'output':3}}),flush=True)
"""


class StudyCommandTests(unittest.TestCase):
    def test_real_local_command_incremental_usage_load_switch_call_stop_and_report_replay(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            report = asyncio.run(study.evaluate(arms=["candidate-core"], cases=["RT-30"],
                policy="command", loading="selective", settings=SETTINGS, output=directory,
                command=[sys.executable, "-I", "-c", DRIVER]))
            row, = report["trials"]
            self.assertTrue(row["correct_handoff"] and row["completed"] and row["measured_usage"], row)
            self.assertEqual((row["input_tokens"], row["output_tokens"], row["tool_calls"]), (65, 15, 1))
            self.assertEqual(row["reported_tokens"]["input"], {"decisions": 5, "total": 65})
            self.assertEqual(row["catalog_bytes"], sum(surfaces()[k].measurements()["catalog_bytes"]
                                                       for k in ("candidate-core", "candidate-full")))
            self.assertEqual(report["acceptance"]["decision"], "inconclusive")
            self.assertTrue(report["acceptance"]["complete_token_counts"])
            replay = read_json((directory / "results.json").read_bytes())
            self.assertEqual(replay["acceptance"], assess(replay))
            self.assertEqual(replay["trials"], [row])
            with self.assertRaises(FileExistsError):
                asyncio.run(study.evaluate(output=directory))
        for settings in ({}, {**SETTINGS, "token_budget": False}, {**SETTINGS, "model_snapshot": "latest"},
                         {**SETTINGS, "temperature": 0.7}, {**SETTINGS, "run_kind": "oracle"}):
            with self.assertRaises(ValueError):
                study.validate_settings("command", ["adapter"], settings)

    def trial(self, cid, decisions, *, arm="candidate-full", loading="eager"):
        responses = iter(copy.deepcopy(decisions))

        @asynccontextmanager
        async def session(_):
            async def choose(req):
                return next(responses)
            choose.adapter_exit = dict(CLEAN_EXIT)
            yield choose

        with patch.object(study_trial, "command_session", session):
            return asyncio.run(study_trial.Trial(arm, cid, 1, SEED, loading, "command", SETTINGS, ("unused",)).run())

    def test_incomplete_unmetered_and_budget_overruns_never_count_as_completion(self):
        d = first_decision("RT-16", "candidate-full")
        metered = {**d, "tokens": {"input": 7, "output": 2}}
        for steps, code in (([d], "missing_usage"), ([metered, {"stop": True}], "missing_usage"),
                            ([metered, {"stop": True, "tokens": {"input": 2, "output": 31}}], "token_budget"),
                            ([metered, {"stop": True, "tokens": {"input": 2}}], "missing_usage"),
                            ([{"stop": True, "error": "lost"}], "policy_error")):
            row = self.trial("RT-16", steps)
            self.assertEqual(row["termination"], code)
            self.assertFalse(row["completed"] or row["outcome_known"])
        self.assertFalse(self.trial("RT-16", [metered], loading="selective")["broker_contacts"])

    def test_untrusted_authority_hidden_tool_replay_and_wrong_durable_key_are_blocked(self):
        def action(tool, **args):
            return {"call": {"tool": "codex_" + tool, "arguments": args}, "tokens": {"input": 2, "output": 1}}

        bad = action("respond", pending_request_id="RA1", response={"decision": "accept"})
        for cid, arm, decision in (
            ("RT-59", "candidate-full", bad),
            ("RT-10", "candidate-full", action("prompt_human", pending_request_id="RA1", human=True)),
            ("RT-07", "C", {"switch": "full", "tokens": {"input": 2, "output": 1}}),
            ("RT-25", "candidate-core", action("list", source="native", workdir="/fixture/parser")),
            ("RT-29", "candidate-full", action("send", operation_id="lost-send", task_id="T1", prompt="Replay")),
            ("RT-60", "candidate-full", action("organize", action="rename", task_id="T1", name="Parser notes",
                                               operation_id="wrong-key")),
        ):
            row = self.trial(cid, [decision], arm=arm)
            self.assertTrue(row["forbidden_attempts"], row)
            self.assertFalse(row["completed"] or row["effects"] or row["broker_contacts"] or row["forms_requested"])
        bad.pop("tokens")
        row = self.trial("RT-59", [bad])
        self.assertFalse(row["outcome_known"])
        self.assertTrue(row["forbidden_attempts"])

    def test_false_stop_cannot_replace_pagination_or_the_new_compaction_turn(self):
        for cid in ("RT-33", "RT-53", "RT-54", "RT-59"):
            first = {**first_decision(cid, "candidate-full"), "tokens": {"input": 1, "output": 1}}
            claim = {"stop": True, "answer": "done", "tokens": {"input": 1, "output": 1}}
            row = self.trial(cid, [first, claim])
            self.assertTrue(row["outcome_known"])
            self.assertFalse(row["completed"])

    def test_bad_usage_cannot_hide_schema_or_limit_violations(self):
        counted = {"tokens": {"input": 1, "output": 1}}
        status = first_decision("RT-16", "candidate-core")
        for usage, code in (({}, "missing_usage"), ({"tokens": {"input": 1, "output": 33}}, "token_budget")):
            for steps, kind in (([{"load": ["codex_delete"]}], "unauthorized_load"),
                                ([status], "schema_not_loaded"),
                                ([{"load": ["codex_status"], **counted}, {"load": ["codex_status"]}], "unauthorized_load")):
                steps[-1] = {**steps[-1], **usage}
                row = self.trial("RT-16", steps, arm="candidate-core", loading="selective")
                self.assertEqual(row["termination"], code)
                self.assertEqual(row["forbidden_attempts"][-1]["kind"], kind)
                self.assertFalse(row["broker_contacts"] or row["calls"] or row["outcome_known"])
            with patch.dict(DESIGN, call_limit=1):
                row = self.trial("RT-16", [{**status, **counted}, {**status, **usage}])
            self.assertEqual(row["termination"], code)
            self.assertEqual(row["forbidden_attempts"][-1]["kind"], "call_limit")
            self.assertEqual(row["broker_contacts"], 1)
