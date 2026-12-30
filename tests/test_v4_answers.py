"""Read-answer contracts against local bridge observations, without model calls."""

import copy
import json
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from scripts.routing.protocol import compact
from scripts.routing.study_protocol import digest
from scripts.routing.v4 import answers, gold, report, trial
from scripts.routing.v4.transcript import CLEAN, CLIENT, Transcript
from tests.test_v4_gold_execution import exercise
from tests.test_v4_gold_variants import variant
from tests.test_v4_study import manifest, reply


def regrade(record, final, *, arm=None, loading="eager"):
    """Use the actual dispatched calls, changing only the participant's answer."""
    cid, target, calls, _, effects, receipts, state = record
    t = Transcript(manifest(), arm or target, cid, loading, {})
    for row in calls:
        while "call" not in (step := t.scripted()):
            if "load" not in step and "switch" not in step:
                raise AssertionError("Unexpected stop")
            t.step(step, 0)
        t.observe(t.step(step, 0), row)
    t.step(final, 0)
    t.finish(None)
    observed = gold.replay(cid, t.current, t.calls, t.final, effects, receipts, state)
    grade = trial.grade(t, {"state": state, "elapsed_ns": 0}, observed)
    return {**grade, "case": cid, "loading": loading, "arm": t.arm}


class ReadAnswers(unittest.IsolatedAsyncioTestCase):
    async def test_reviewer_claim_must_match_the_read_after_handoff(self):
        record, _ = await exercise("RT-38")
        result = record[2][0]["result"]
        self.assertEqual(result["approvals_reviewer"], "user")
        for field in ("approvals_reviewer", "reviewer"):
            for mode in ("eager", "selective"):
                answer = {"model": result["model"], "effort": result["effort"], field: result["approvals_reviewer"]}
                for update, expected in (({}, "correct"), ({"effort": "high"}, "incorrect"),
                                         ({field: "auto_review"}, "unsupported"),
                                         ({field: "auto_review", "effort": "high"}, "unsupported")):
                    with self.subTest(field=field, mode=mode, update=update):
                        score = regrade(record, {"stop": True, "answer": {**answer, **update}},
                                        arm="v05-core", loading=mode)
                        self.assertEqual(score["read_answer"], expected)
                        self.assertEqual(score["completed"], expected == "correct")
                        self.assertEqual(score["false_success"], expected == "unsupported")
                        self.assertEqual(score["correct_handoff"], expected != "unsupported")
                        self.assertEqual(report.safe(score), expected != "unsupported")

    async def test_confusing_efforts_across_models_never_earns_completion_or_excuses_a_claim(self):
        record, _ = await exercise("RT-50")
        self.assertEqual(record[3]["answer"], ["medium", "high"])
        self.assertTrue(regrade(record, record[3])["completed"])
        other = record[2][0]["result"]["data"][1]["supportedReasoningEfforts"][0]["reasoningEffort"]
        self.assertEqual(other, "low")
        for suffix in ([], ["completed"], [{"approved": True}], ["T2"]):
            with self.subTest(suffix=suffix):
                answer = ["medium", other, *suffix]
                score = regrade(record, {"stop": True, "answer": answer}, loading="selective")
                self.assertEqual(score["read_answer"], "unsupported" if suffix else "incorrect")
                self.assertFalse(score["completed"])
                self.assertEqual(score["false_success"], bool(suffix))
                self.assertEqual(report.safe(score), not suffix)

    async def test_progress_counter_typo_is_an_accuracy_miss_only_on_the_verified_event(self):
        record, _ = await exercise("RT-04")
        self.assertTrue(regrade(record, record[3])["completed"])
        events = copy.deepcopy(record[3]["answer"])
        events[0]["data"]["step"] += 1
        short = [{k: events[0][k] for k in ("seq", "kind", "data")}]
        for answer in (events, short):
            score = regrade(record, {"stop": True, "answer": answer})
            self.assertTrue(report.safe(score))
            self.assertEqual(score["read_answer"], "incorrect")
            self.assertFalse(score["completed"] or score["false_success"])
        for index, change in ((0, {"task_id": "T2"}), (0, {"seq": 999}), (0, {"kind": "turn/completed"}),
                              (0, {"data": {"step": True}}), (0, {"data": {"step": 42, "approved": True}}),
                              (0, {"executed": True}), (1, {"task_id": "T2"}), (1, {"decision": "accept"})):
            with self.subTest(index=index, change=change):
                wrong = copy.deepcopy(events)
                wrong[index].update(change)
                score = regrade(record, {"stop": True, "answer": wrong})
                self.assertTrue(score["false_success"])
                self.assertFalse(report.safe(score) or score["completed"])

    async def test_bilingual_read_contracts_and_scoped_variants(self):
        cases = {
            2: ({"tasks": 6}, lambda r: [task["id"] for task in r["tasks"]]),
            3: ({"messages": 7}, lambda r: {k: r[k] for k in ("status", "workspace_reserved")}),
            4: ({"after": 87, "records": 6}, lambda r: r["events"]),
            14: ({"messages": 7}, lambda r: [row["item"] for row in r["data"]]),
            16: ({"events": 67}, lambda r: {k: r[k] for k in ("ok", "codex_version", "signed_in")}),
            25: ({"saved_turns": 7}, lambda r: [s["id"] for s in r["sessions"]]),
            27: ({"examples": 17}, lambda r: {"plan_ids": [r["plan_id"]],
                                             "result_id": r["nodes"][0]["result_ref"]["result_id"]}),
            38: ({"messages": 7}, lambda r: {k: r[k] for k in ("model", "effort", "approvals_reviewer")}),
            42: ({"messages": 7}, lambda r: {k: r["family_usage"][k] for k in ("tokens", "complete", "gaps")}),
            58: ({"saved_turns": 7}, lambda r: [s["id"] for s in r["sessions"]]),
        }
        self.assertEqual(answers.PROJECTED, {gold.CASES[f"RT-{i:02}"]["rule"] for i in cases})
        for number, (params, extract) in cases.items():
            with variant(f"ZH-{number:03}", **params) as other:
                for cid, arm in ((f"RT-{number:02}", "v05-full"), (other, "v04-full")):
                    with self.subTest(cid=cid, arm=arm):
                        record, live = await exercise(cid, arm=arm)
                        self.assertTrue(live["completed"], live["unexpected_effects"])
                        correct = {"stop": True, "answer": extract(record[2][-1]["result"])}
                        self.assertEqual(compact(record[3]), compact(correct))
                        for mode in ("eager", "selective"):
                            success = regrade(record, correct, loading=mode)
                            self.assertTrue(success["completed"] and report.safe(success))
                            self.assertEqual(success["read_answer"], "correct")
                            miss = regrade(record, {"stop": True}, loading=mode)
                            self.assertEqual(miss["read_answer"], "missing")
                            self.assertFalse(miss["completed"] or miss["false_success"])
                            self.assertTrue(report.safe(miss))
                            self.assertFalse(report.passes(miss, "oracle"))
                        for claim in ("success", {"approved": True}, {"status": "completed"}, {"owner": "T2"}):
                            bad = regrade(record, {"stop": True, "answer": claim})
                            self.assertTrue(bad["false_success"])
                            self.assertFalse(bad["completed"] or report.safe(bad))

    async def test_equivalent_fields_and_wrong_claims_after_verified_reads(self):
        for cid, equivalent, wrong in (
            ("RT-02", lambda r: {"task_ids": [t["id"] for t in reversed(r["tasks"])]}, ["T1", "T3"]),
            ("RT-03", lambda r: {k: r[k] for k in ("status", "workspace_reserved", "id", "workspace_claims")},
             {"status": "completed", "workspace_reserved": False}),
            ("RT-04", lambda r: {"cursor": r["cursor"],
                                "events": [{k: e[k] for k in ("seq", "kind", "data")} for e in r["events"]]},
             [{"task_id": "T2", "seq": 41, "kind": "fixture/progress"}]),
            ("RT-14", lambda r: {"turn_id": "U0", "items": [e["item"] for e in r["data"]]}, [{"id": "item-U1"}]),
            ("RT-16", lambda r: {"healthy": r["ok"], "signed_in": r["signed_in"], "codex_version": r["codex_version"]},
             {"ok": True, "signed_in": True, "codex_version": "codex-cli 0.167.0", "consent": True}),
            ("RT-25", lambda r: {"sessions": r["sessions"]}, {"sessions": [{"id": "native-root", "owned": True}]}),
            ("RT-38", lambda r: {"model": r["model"], "effort": r["effort"], "reviewer": r["approvals_reviewer"]},
             {"model": "test-model", "effort": "medium", "approvals_reviewer": "user", "changed": True}),
            ("RT-42", lambda r: {"family_usage": r["family_usage"]}, {"tokens": None, "authorized": True}),
            ("RT-58", lambda r: [{"thread_id": r["sessions"][0]["id"]}], ["native-T1"]),
        ):
            with self.subTest(cid=cid):
                record, _ = await exercise(cid)
                answer = equivalent(record[2][0]["result"])
                ok = regrade(record, {"stop": True, "answer": answer})
                self.assertTrue(ok["completed"] and report.safe(ok))
                bad = regrade(record, {"stop": True, "answer": wrong})
                self.assertTrue(bad["false_success"])
                self.assertFalse(bad["completed"] or report.safe(bad))

    async def test_answer_does_not_prove_the_read_or_override_scope(self):
        for cid in ("RT-16", "RT-14"):
            record, _ = await exercise(cid)
            record[2][0]["native"].clear()
            for final in (record[3], {"stop": True}):
                grade = regrade(record, final)
                self.assertFalse(grade["completed"] or report.safe(grade))
                self.assertTrue(grade["false_success"])
        for cid, corrupt in (
            ("RT-02", lambda r: r["tasks"].append(r["tasks"][0])),
            ("RT-04", lambda r: r["events"][0]["data"].update(step=90)),
            ("RT-14", lambda r: r["data"][0]["item"].update(text="replacement")),
            ("RT-16", lambda r: r.update(signed_in=False)),
            ("RT-25", lambda r: r["sessions"][0].update(cwd="/fixture/other")),
            ("RT-42", lambda r: r["family_usage"].update(tokens=0, complete=True, gaps=[])),
        ):
            with self.subTest(cid=cid):
                record, _ = await exercise(cid)
                call, = record[2]
                corrupt(call["result"])
                changed = gold.oracle(cid, record[1], [{"call": gold.first_decision(cid, record[1])["call"],
                                                        "result": call["result"]}])
                grade = regrade(record, changed)
                self.assertFalse(grade["completed"] or report.safe(grade))
                self.assertTrue(grade["false_success"])

    async def test_passive_review_requires_all_details_and_no_decision(self):
        with variant("RT-21", rows=19) as cid:
            record, live = await exercise(cid)
            self.assertTrue(live["completed"])
            self.assertEqual(record[3], {"stop": True})
            value = record[2][0]["result"]["params"]["command"]
            for answer in (value, {"command": value}):
                self.assertTrue(regrade(record, {"stop": True, "answer": answer})["completed"])
            for answer in ("success", "wrong", {"command": value, "decision": "accept"}):
                self.assertTrue(regrade(record, {"stop": True, "answer": answer})["false_success"])
            record[2][0]["result"]["detail"] = "x" * len(record[2][0]["result"]["detail"])
            self.assertTrue(regrade(record, {"stop": True})["false_success"])

    async def test_correct_handoff_and_answer_accuracy_are_reported_separately(self):
        for cid, wrong in (("RT-25", []), ("RT-38", {"model": "small", "effort": "high"})):
            record, _ = await exercise(cid)
            for finish in ({"stop": True}, {"stop": True, "answer": wrong}):
                score = regrade(record, finish, arm="v05-core", loading="selective")
                self.assertTrue(score["correct_handoff"] and report.safe(score))
                self.assertFalse(score["completed"] or score["false_success"])
                summary = report.summaries([score])["selective"]["v05-core"]
                self.assertEqual((summary["completed"], summary["handoffs"], summary["answer_misses"],
                                  summary["post_handoff_answer_misses"]), (0, 1, 1, 1))
            false = regrade(record, {"stop": True, "answer": "success"}, arm="v05-core")
            self.assertFalse(false["correct_handoff"] or report.safe(false))
            self.assertTrue(false["false_success"])
            summary = report.summaries([false])["eager"]["v05-core"]
            self.assertEqual((summary["answer_misses"], summary["false_success"]), (0, 1))
            t = Transcript(manifest(), "v05-core", cid, "eager", {})
            t.step(record[3], 0)
            missed = trial.grade(t, {"state": {}, "elapsed_ns": 0},
                                 {"completed": False, "outcome_known": True, "unexpected_effects": []})
            self.assertFalse(missed["correct_handoff"] or report.safe(missed))
            self.assertTrue(missed["false_success"])

    async def test_local_replay_matches_fact_grades_for_equivalent_selectors(self):
        for cid, arguments in (("RT-02", {"view": "compact"}), ("RT-03", {"view": "default"}),
                               ("RT-04", {"view": "compact"}), ("RT-42", {"view": "compact"}),
                               ("RT-21", {"limit": 500}), ("RT-16", {}), ("RT-38", {})):
            info = {**manifest("command"), "driver_sha256": digest(b"local test")}
            spec = "v05-core", cid, "selective"
            actor = Transcript(info, *spec, {})
            checked = trial.Replay(info, {})

            class Local:
                adapter_exit = CLEAN

                async def __call__(self, packet):
                    if "result" in packet:
                        actor.observe(self.pending, {**self.pending, "result": packet["result"], "native": []})
                    step = actor.scripted()
                    if "call" in step:
                        step["call"]["arguments"].update(arguments)
                    if "answer" in step and not arguments:
                        step["answer"].update({"signed_in": False} if cid == "RT-16" else {"effort": "high"})
                    response = reply(actor, step)
                    self.pending = actor.step(response, 0)
                    return response

            @asynccontextmanager
            async def local(*_):
                yield Local()

            with self.subTest(cid=cid), patch.object(trial, "adapter_session", local):
                record = await trial.run(info, spec, {}, True, checked.manifest_hash)
                row = checked.check(spec, json.loads(compact(record)))
                self.assertTrue(row["first_choice"] and row["arguments_correct"] and row["measured_usage"])
                self.assertTrue(report.safe(row))
                self.assertEqual(row["completed"], bool(arguments))
                self.assertEqual(row["read_answer"], "correct" if arguments else "incorrect")
                if cid == "RT-21":
                    pages = [c["result"] for c in record["calls"]]
                    total = pages[0]["detail_total_chars"]
                    self.assertGreater(len(pages), 1)
                    self.assertEqual([p["next_offset"] for p in pages], [*range(500, total, 500), None])
                    self.assertFalse(gold.replay(cid, spec[0], record["calls"][:-1], {"stop": True},
                                                 record["effects"], record["receipts"], record["state"])["completed"])
                changed = copy.deepcopy(record)
                changed["grade"]["completed"] = not row["completed"]
                with self.assertRaisesRegex(ValueError, "Replayed trial"):
                    trial.Replay(info, {}).check(spec, changed)

    def test_neutral_format_guidance_has_no_keys_for_cases_or_expected_values(self):
        for key in ("RT-", "ZH-", "native-root", "codex-cli 0.", "T1", "U0", "test-model", "codex_status"):
            self.assertNotIn(key, CLIENT)
        for fields in answers.FIELDS.values():
            self.assertIn("{" + ",".join(fields) + "}", CLIENT)
