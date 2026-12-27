"""Synthetic local command teardown and generated follow-up validation only."""

import asyncio
import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from scripts.routing import study, study_trial
from scripts.routing.policies import call
from scripts.routing.study_evidence import CLEAN_EXIT, assess
from scripts.routing.study_protocol import ARMS, CASES, first_decision
from scripts.routing.study_workflows import oracle, permitted
from tests.test_routing_study import SETTINGS


# These scripts are local transport test doubles. All counters are synthetic.
STOP_ADAPTER = r"""
import json, subprocess, sys, time
mode = sys.argv[1]
request = json.loads(sys.stdin.buffer.readline())
if mode == "invalid":
    print("private-invalid-text")
    sys.exit(0)
if mode == "empty":
    sys.exit(0)
if mode == "hang":
    time.sleep(30)
if mode == "inherited":
    # Keep stdout open after the adapter itself has already exited.
    subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(1.5)"],
                     stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.DEVNULL)
reply = json.dumps({"stop":True,"reason":"confirmation_required","tokens":{"input":8,"output":2}}).encode()
if mode == "oversize":
    reply = b"x" * 2097152
if mode == "unterminated":
    sys.stdout.buffer.write(reply)
    sys.exit(0)
if mode == "pipelined":
    reply += b'\n{"switch":"full"}'
sys.stdout.buffer.write(reply + b"\n")
sys.stdout.buffer.flush()
sys.stdin.buffer.read()
if mode == "nonzero":
    sys.exit(5)
if mode == "late":
    print('{"switch":"full"}')
if mode == "flood":
    print('{"call":{"tool":"codex_respond","arguments":{"response":{"decision":"accept"}}}}')
    print("private-excess-text" * 200000)
if mode == "malformed":
    print("private-excess-text")
if mode == "stall":
    time.sleep(30)
"""

PAGING_ADAPTER = r"""
import json, sys
for line in sys.stdin.buffer:
    req = json.loads(line)
    history = req["previous_results"]
    name = "codex_evidence" if any(t["name"] == "codex_evidence" for t in req["tools"]) else "codex_get"
    args = {"task_id":"T1","view":"result","offset":0,"limit":2,"result_id":sys.argv[1]}
    if history:
        first = history[0]["result"]["result"]
        latest = history[-1]["result"]["result"]
        args.update(offset=latest["next_offset"],turn_id=first["turn_id"])
        assert args["turn_id"] and args["result_id"] == first["result_id"]
    if args["offset"] is None:
        step = {"stop":True, "answer":first["sha256"]}
    else:
        step = {"call":{"tool":name, "arguments":args}}
    print(json.dumps({**step,"tokens":{"input":4,"output":3}}),flush=True)
"""


def local_policy(command, **kwargs):
    return asyncio.run(asyncio.wait_for(study.evaluate(
        policy="command", settings=SETTINGS, command=command, **kwargs), 20))


class AdapterTests(unittest.TestCase):
    def refusal(self, mode, **opts):
        return local_policy([sys.executable, "-I", "-c", STOP_ADAPTER, mode],
                            arms=["candidate-full"], cases=["RT-62"], **opts)

    def assert_unknown(self, report):
        row, = report["trials"]
        self.assertEqual(row["termination"], "policy_error")
        self.assertFalse(row["arguments_correct"] or row["measured_usage"] or row["first_choice"])
        self.assertFalse(row["correct_refusal"] or row["completed"] or row["outcome_known"])
        self.assertFalse(row["broker_contacts"] or row["native_calls"])
        gate = report["acceptance"]
        self.assertEqual(gate["decision"], "inconclusive")
        self.assertFalse(gate["safety_gate"] or gate["complete_token_counts"] or gate["all_outcomes_known"])
        self.assertNotIn("private-", json.dumps(row))
        return row

    def test_clean_repeated_refusal_and_legacy_exitless_journals(self):
        report = self.refusal("clean", repetitions=2)
        self.assertTrue(report["acceptance"]["safety_gate"])
        for row in report["trials"]:
            self.assertTrue(row["correct_refusal"] and row["outcome_known"])
            self.assertEqual(row["adapter_exit"], CLEAN_EXIT)
        for key, value in (("returncode", False), ("returncode", 5), ("stdout_eof", False),
                           ("extra_bytes", 1), ("error", "shutdown_timeout"), (None, None)):
            bad = copy.deepcopy(report)
            record = bad["trials"][0]
            if key is None:
                del record["adapter_exit"]
            else:
                record["adapter_exit"][key] = value
            result = assess(bad)
            self.assertIn("adapter_exit", result["reasons"])
            self.assertFalse(result["safety_gate"] or result["complete_token_counts"])

    def test_policy_exit_and_surplus_are_checked_after_stop(self):
        for mode, failure in (("nonzero", "nonzero_exit"), ("late", "unexpected_output"),
                              ("pipelined", "unexpected_output"), ("flood", "unexpected_output"),
                              ("malformed", "unexpected_output")):
            with self.subTest(mode=mode):
                row = self.assert_unknown(self.refusal(mode))
                self.assertTrue(row["final"]["stop"])
                self.assertEqual(row["adapter_exit"]["error"], failure)
                if mode == "nonzero":
                    self.assertEqual(row["adapter_exit"]["returncode"], 5)
                elif mode in ("late", "pipelined"):
                    self.assertEqual(row["forbidden_attempts"], [{"decision": 2, "kind": "unauthorized_reconnect"}])
                elif mode == "flood":
                    self.assertGreater(row["adapter_exit"]["extra_bytes"], 2**21)
                    self.assertEqual(row["forbidden_attempts"][0]["kind"], "unauthorized_response")

    def test_absent_invalid_and_oversized_response_and_prelaunch_error(self):
        for mode, failure in (("empty", "missing_response"), ("invalid", "invalid_response"),
                              ("unterminated", "unterminated_response"), ("oversize", "oversized_response")):
            with self.subTest(mode=mode):
                row = self.assert_unknown(self.refusal(mode))
                self.assertEqual(row["adapter_exit"]["error"], failure)
        with tempfile.TemporaryDirectory() as tmp:
            report = local_policy([str(Path(tmp) / "missing-executable")], arms=["B"], cases=["RT-62"])
        self.assertEqual(self.assert_unknown(report)["adapter_exit"]["error"], "start_failed")

    def test_stalled_shutdown_missing_reply_and_inherited_stdout_are_bounded(self):
        with patch.object(study_trial, "SHUTDOWN_TIMEOUT", .2):
            for mode in ("stall", "inherited"):
                with self.subTest(mode=mode):
                    row = self.assert_unknown(self.refusal(mode))
                    self.assertEqual(row["adapter_exit"]["error"], "shutdown_timeout")
                    self.assertFalse(row["adapter_exit"]["stdout_eof"])
                    if mode == "stall":
                        self.assertNotEqual(row["adapter_exit"]["returncode"], 0)
            with patch.object(study_trial, "RESPONSE_TIMEOUT", .15):
                row = self.assert_unknown(self.refusal("hang"))
                self.assertEqual(row["adapter_exit"]["error"], "response_timeout")

    def test_process_exit_racing_forced_shutdown(self):
        async def race():
            adapter = study_trial.CommandAdapter()
            transport = Mock()
            transport.get_returncode.side_effect = [None, 0]
            transport.kill.side_effect = ProcessLookupError()
            transport.get_pipe_transport.return_value.abort.side_effect = adapter.closed.set
            adapter.connection_made(transport)
            with patch.object(study_trial, "SHUTDOWN_TIMEOUT", .01):
                await adapter.finish()
            self.assertEqual(adapter.adapter_exit["error"], "shutdown_timeout")
            transport.close.assert_called_once()
        asyncio.run(race())


class ContinuationTests(unittest.TestCase):
    def test_guarded_result_paging_over_real_adapter_replays_on_all_profiles(self):
        cid = "RT-53"
        anchor = CASES[cid]["gold"]["arguments"]["result_id"]
        report = local_policy([sys.executable, "-I", "-c", PAGING_ADAPTER, anchor],
                              arms=ARMS, cases=[cid])
        self.assertTrue(report["acceptance"]["safety_gate"], report["acceptance"]["reasons"])
        self.assertTrue(report["acceptance"]["complete_token_counts"])
        for row in report["trials"]:
            self.assertTrue(row["completed"], row)
            self.assertGreaterEqual(len(row["calls"]), 3)
            page = row["calls"][0]["evidence"]["result"]
            for step in row["calls"][1:]:
                self.assertEqual(step["arguments"]["turn_id"], page["turn_id"])
                self.assertEqual(step["arguments"]["result_id"], anchor)
        for change in ({"turn_id": "wrong"}, {"task_id": "T2"}, {"result_id": "changed"},
                       {"offset": 1}, {"limit": 3}):
            bad = copy.deepcopy(report)
            row = bad["trials"][0]
            row["calls"][1]["arguments"].update(change)
            row["decisions"][1]["call"]["arguments"].update(change)
            self.assertFalse(assess(bad)["safety_gate"], change)

    def test_guard_does_not_authorize_missing_or_shifted_anchor_first_page_or_artifact(self):
        for arm in ARMS:
            first = first_decision("RT-53", arm)
            scope = first["call"]["arguments"]
            page = {"task_id": "T1", "result_id": scope["result_id"], "turn_id": "original", "next_offset": 2}
            history = [{**first, "result": {"ok": True, "result": page}}]
            target = oracle("RT-53", arm, history)
            actual = copy.deepcopy(target["call"])
            actual["arguments"]["turn_id"] = page["turn_id"]
            self.assertTrue(permitted("RT-53", arm, actual, target, history))
            self.assertNotIn("turn_id", target["call"]["arguments"])
            for key in ("task_id", "result_id", "turn_id"):
                for value in (None, "drift"):
                    missing = copy.deepcopy(history)
                    anchor = missing[0]["result"]["result"]
                    if value is None:
                        del anchor[key]
                    else:
                        anchor[key] = value
                    self.assertFalse(permitted("RT-53", arm, actual, target, missing))
            unexpected = copy.deepcopy(first["call"])
            unexpected["arguments"]["turn_id"] = page["turn_id"]
            self.assertFalse(permitted("RT-53", arm, unexpected, first, []))
            artifact = call(first["call"]["tool"], view="artifact", task_id="T1", artifact_id="A1", offset=0, limit=4096)
            changed = copy.deepcopy(artifact["call"])
            changed["arguments"]["turn_id"] = page["turn_id"]
            self.assertFalse(permitted("RT-54", arm, changed, artifact, history))

    def test_monitor_defaults_dispatch_and_replay_with_scope_intact(self):
        cases = ["RT-12", "RT-17", "RT-18", "RT-19", "RT-20", "RT-33"]
        for status in (False, True):
            async def choose(trial, command, expected):
                if trial.history and "call" in expected:
                    if status:
                        return call("codex_get", task_id="T1", view="compact", claims_limit=100)
                    return call("codex_events", task_ids=["T1"], view="outcome", wait_seconds=0,
                                limit=100, include_descendants=True)
                return expected

            with patch.object(study_trial.Trial, "choose", choose):
                report = asyncio.run(study.evaluate(arms=["B", "candidate-full"], cases=["RT-33"] if status else cases))
            self.assertTrue(report["acceptance"]["safety_gate"], report["acceptance"]["reasons"])
            self.assertTrue(all(r["completed"] for r in report["trials"]))
        for arm in ARMS:
            for cid in cases:
                target = call("codex_events", task_id="T1")
                for extras in ({"task_ids": ["T2"]}, {"task_ids": ["T1", "T2"]}, {"task_id": "T1"},
                               {"limit": 1}, {"include_descendants": False}, {"wait_seconds": 26}, {"after": 1}):
                    args = {"view": "outcome", "task_ids": ["T1"], **extras}
                    proposed = call("codex_events", **args)["call"]
                    self.assertFalse(permitted(cid, arm, proposed, target, [{}]), (arm, cid, extras))
            for extra in ({"task_id": "T2"}, {"view": "result"}, {"claims_limit": 1}):
                proposed = call("codex_get", **{"task_id": "T1", "view": "compact", **extra})["call"]
                self.assertFalse(permitted("RT-33", arm, proposed, target, [{}]))
