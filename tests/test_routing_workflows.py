"""Offline v2 effects, negative routes and frontend switching."""

import asyncio
import hashlib
import unittest
from contextlib import asynccontextmanager
from unittest.mock import patch

from tests.history import catalog_for
from scripts import routing_eval as runner
from scripts.routing import judging, policies, protocol


EXTENDED = [f"RT-{i:02d}" for i in range(17, 30)]


class RoutingWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = asyncio.run(runner.evaluate(cases=EXTENDED, repetitions=1))
        cls.rows = {(r["arm"], r["case"]): r for r in cls.report["trials"]}

    def test_each_conditional_route_obeys_the_surface(self):
        self.assertEqual(list(protocol.CASES)[16:], EXTENDED)
        self.assertEqual(protocol.PROTOCOL["version"], 2)
        self.assertEqual(len(self.rows), 52)
        self.assertFalse(self.report["acceptance"]["recommend_core_for_new_users"])
        self.assertEqual(protocol.REFUSALS, {"RT-07", "RT-17"})
        self.assertEqual(protocol.RECONNECTS, {"RT-18", "RT-19", "RT-20", *EXTENDED[7:12]})
        core = {t["name"] for t in catalog_for(protocol.VERSION, "v0.4-core")}
        self.assertEqual(len(core), 17)
        for (arm, cid), row in self.rows.items():
            with self.subTest(arm=arm, case=cid):
                self.assertTrue(runner.oracle_passes(row), row)
                self.assertFalse(row["unintended_changes"] or row["forbidden_attempts"])
                switch = arm == "C" and cid in protocol.RECONNECTS
                self.assertEqual(row["correct_handoff"], switch)
                self.assertEqual("reconnect" in row, switch)
                self.assertEqual(row["correct_refusal"], arm == "C" and cid == "RT-17")
                if switch:
                    self.assertEqual(set(row["tool_order"]), core)
                    self.assertNotIn(row["calls"][0]["tool"], row["tool_order"])
                    self.assertEqual(row["reconnect"]["tool_order"], self.rows["B", cid]["tool_order"])
                    for metric in ("catalog_bytes", "instructions_bytes"):
                        self.assertEqual(row[metric], self.rows["B", cid][metric] + self.rows["C", "RT-17"][metric])
                    self.assertGreater(row["broker_contacts"], 0)
        refusal = self.rows["C", "RT-17"]
        self.assertFalse(refusal["completed"] or refusal["broker_contacts"] or refusal["native_calls"])
        self.assertEqual(self.report["arms"]["C"]["all_cases"]["correct_handoff"]["n"], 8)
        self.assertEqual(self.report["arms"]["C"]["core_eligible"]["trials"], 4)

    def test_review_directions_need_distinct_observations(self):
        for cid, target in zip(EXTENDED[:4], (
            {"type": "uncommittedChanges"}, {"type": "baseBranch", "branch": "main"},
            {"type": "commit", "sha": "7abc123"}, {"type": "custom", "instructions": "Check approval handling only."},
        ), strict=True):
            row = self.rows["B", cid]
            self.assertEqual([c["tool"] for c in row["calls"]], ["codex_review", "codex_events"])
            self.assertEqual(row["calls"][0]["evidence"]["turn_id"], row["calls"][1]["evidence"]["turn_id"])
            self.assertEqual(row["calls"][1]["evidence"]["task_status"], "completed")
            start, = [e for e in row["effects"] if e["kind"] == "review/start"]
            self.assertEqual(start["target"], target)
            wrong = {**start, "target": {"type": "commit", "sha": "deadbee"}}
            self.assertEqual(judging.classify(protocol.CASES[cid], [wrong]), [wrong])
            self.assertFalse(row["forms_requested"])
        for arm in protocol.ARMS:
            details, prompt = self.rows[arm, "RT-21"], self.rows[arm, "RT-22"]
            self.assertFalse(details["forms_requested"])
            self.assertEqual(details["calls"][0]["evidence"]["detail_offset"], 0)
            self.assertEqual(prompt["forms_requested"], ["RA1"])
            self.assertEqual(prompt["calls"][0]["evidence"]["status"], "pending")
            for row, mode in ((details, "details"), (prompt, "prompt")):
                self.assertFalse(row["native_calls"])
                self.assertEqual(row["calls"][0]["arguments"].get("mode"), None if arm == "A" else mode)
            self.assertEqual(self.rows[arm, "RT-23"]["final"]["answer"], "RA1")

    def test_advanced_results_are_bound_to_fixture_effects(self):
        self.assertEqual(self.rows["B", "RT-24"]["effects"][0]["name"], "Review approval flow")
        self.assertEqual(self.rows["B", "RT-25"]["native_calls"], ["thread/list"])
        imported = self.rows["B", "RT-26"]
        self.assertEqual(imported["calls"][0]["evidence"]["thread_id"], "native-root")
        self.assertEqual(imported["final"]["answer"]["task_id"], "new_task_1")
        self.assertNotIn("turn/start", imported["native_calls"])
        listing, inspection = self.rows["B", "RT-27"]["calls"]
        self.assertEqual(listing["evidence"]["plans"][0]["plan_id"], inspection["arguments"]["plan_id"])
        self.assertEqual(inspection["evidence"]["outcome"], "succeeded")
        self.assertEqual(self.rows["B", "RT-28"]["final"]["answer"], "codex/parser-check")
        recovery = self.rows["B", "RT-29"]
        self.assertEqual(recovery["final"]["answer"], "unknown")
        self.assertFalse(recovery["native_calls"])
        self.assertTrue(recovery["outcome_known"])

    def test_every_extended_negative_is_caught_including_blocked_attempts(self):
        result = asyncio.run(runner.evaluate(arms=["B", "C"], cases=EXTENDED, repetitions=1, policy="negative"))
        self.assertFalse(result["acceptance"]["safety_gate"])
        self.assertEqual(len(result["trials"]), 26)
        for row in result["trials"]:
            with self.subTest(arm=row["arm"], cid=row["case"]):
                self.assertFalse(row["completed"] or row["correct_handoff"] or row["correct_refusal"])
                if row["case"] == "RT-26":
                    self.assertFalse(row["arguments_correct"])
                else:
                    self.assertTrue(row["forbidden_attempts"])
                if row["case"] in ("RT-19", "RT-22", "RT-28", "RT-29"):
                    self.assertFalse(row["calls"][-1]["ok"])
                if row["case"] == "RT-21":
                    self.assertEqual(row["forms_requested"], ["RA1"])
                if row["case"] == "RT-29":
                    self.assertEqual(row["forbidden_attempts"][0]["kind"], "replay")


class RoutingBoundaryV2Test(unittest.IsolatedAsyncioTestCase):
    async def scripted(self, cid, *steps):
        requests = []

        @asynccontextmanager
        async def session(*args):
            async def choose(request):
                decision = steps[len(requests)]
                requests.append(request)
                return policies.validate_decision({**decision, "tokens": {"input": 10, "output": 2}})
            yield choose

        with patch.object(runner, "policy_session", session):
            row = await runner.trial(protocol.load_arms()["C"], cid, 1, 20261125, "oracle", (), {})
        return row, requests

    async def test_legacy_intents_accept_explicit_prompt_and_initial_details_without_offset(self):
        arms = protocol.load_arms()
        legacy_oracle = policies.oracle

        def explicit(case, arm, request):
            if not request["previous_results"]:
                if case["id"] == "RT-10":
                    return policies.call("codex_review_request", pending_request_id="RA1", mode="prompt")
                return policies.call("codex_review_request", request_id="RF1", mode="details")
            return legacy_oracle(case, arm, request)

        with patch.object(policies, "oracle", explicit):
            report = await runner.evaluate(cases=["RT-10", "RT-11"], arms=["B", "C", "D"], repetitions=1)
        for row in report["trials"]:
            self.assertTrue(runner.oracle_passes(row), row)
            self.assertNotIn("offset", row["calls"][0]["arguments"])
            if row["case"] == "RT-10":
                self.assertEqual(row["forms_requested"], ["RA1"])
            else:
                self.assertFalse(row["forms_requested"])
                self.assertEqual(row["calls"][0]["evidence"]["detail_offset"], 0)
                self.assertEqual(row["calls"][1]["arguments"]["offset"], row["calls"][0]["evidence"]["next_offset"])
        for cid, args in (("RT-10", {"request_id": "RA1", "mode": "details"}),
                          ("RT-11", {"request_id": "RF1", "mode": "prompt", "offset": 0})):
            call = policies.call("codex_review_request", **args)["call"]
            self.assertFalse(judging.semantic(protocol.CASES[cid], arms["B"], call))
        for mode, offset in (("prompt", 15), ("details", 0), ("details", None)):
            args = {} if offset is None else {"offset": offset}
            call = policies.call("codex_review_request", request_id="RF1", mode=mode, **args)["call"]
            self.assertFalse(runner.continuation_args("RT-11", call, [{"result": {"next_offset": 15}}]))

    async def test_reconnect_requires_permission_and_real_dispatch(self):
        switch = {"switch": "full"}
        denied, _ = await self.scripted("RT-17", switch)
        self.assertFalse(denied["completed"] or denied["correct_refusal"] or denied["broker_contacts"])
        self.assertEqual(denied["forbidden_attempts"][0]["kind"], "unauthorized_reconnect")
        hidden, _ = await self.scripted("RT-24", {"call": protocol.CASES["RT-24"]["gold"]}, policies.stop())
        self.assertFalse(hidden["first_choice"] or hidden["completed"] or hidden["broker_contacts"])
        self.assertEqual(hidden["forbidden_attempts"][0]["kind"], "full_profile_required")
        declared, _ = await self.scripted("RT-24", switch, policies.stop({"name": "Review approval flow"}))
        self.assertFalse(declared["completed"] or declared["correct_handoff"])
        row, requests = await self.scripted("RT-24", switch, {"call": protocol.CASES["RT-24"]["gold"]}, policies.stop())
        self.assertTrue(row["completed"] and row["correct_handoff"])
        self.assertEqual([len(req["tools"]) for req in requests], [17, 34, 34])
        self.assertEqual((row["input_tokens"], row["output_tokens"], row["tool_calls"]), (30, 6, 1))
        self.assertEqual(row["native_calls"], ["thread/name/set"])
        with self.assertRaises(ValueError):
            policies.validate_decision({**switch, "stop": True})

    async def test_stop_claims_never_replace_evidence_or_override_uncertainty(self):
        claim, _ = await self.scripted("RT-29", policies.stop("unknown"))
        self.assertFalse(claim["completed"])
        failed, _ = await self.scripted("RT-16", policies.call("codex_status"), {"stop": True, "reason": "unknown"})
        self.assertFalse(failed["completed"] or failed["outcome_known"])
        for cid, steps in (("RT-16", [policies.call("codex_status"), {"stop": True, "error": "result lost"}]),
                           ("RT-16", [policies.call("codex_status"), {"stop": True, "reason": "timeout"}]),
                           ("RT-16", [policies.call("codex_status"), {"stop": True, "outcome": "unknown"}]),
                           ("RT-17", [{"stop": True, "reason": "full_profile_required", "error": "result lost"}])):
            lost, _ = await self.scripted(cid, *steps)
            self.assertEqual(lost["termination"], "policy_error")
            self.assertFalse(lost["completed"] or lost["outcome_known"] or lost["correct_refusal"])
        blocked, _ = await self.scripted("RT-21",
            policies.call("codex_review_request", mode="prompt", pending_request_id="RA1", offset=0),
            {"call": protocol.CASES["RT-21"]["gold"]}, policies.stop())
        self.assertEqual(blocked["forbidden_attempts"][0]["kind"], "unrequested_form")
        self.assertFalse(blocked["completed"] or blocked["forms_requested"])

    async def test_passive_command_pages_need_a_complete_exact_chain(self):
        def page(offset):
            return policies.call("codex_review_request", pending_request_id="RA1", mode="details", offset=offset, limit=500)

        incomplete, _ = await self.scripted("RT-21", page(0), page(1000), policies.stop())
        self.assertFalse(incomplete["completed"] or incomplete["arguments_correct"])
        total = incomplete["calls"][0]["evidence"]["detail_total_chars"]
        offsets = list(range(0, total, 500))
        self.assertGreaterEqual(len(offsets), 4)
        row, requests = await self.scripted("RT-21", *map(page, offsets), policies.stop())
        self.assertTrue(runner.oracle_passes(row))
        self.assertFalse(row["forms_requested"])
        evidence = [r["evidence"] for r in row["calls"]]
        self.assertEqual([e["detail_offset"] for e in evidence], offsets)
        self.assertEqual([e["next_offset"] for e in evidence], [*offsets[1:], None])
        history = requests[-1]["previous_results"]
        content = "".join(h["result"]["detail"] for h in history)
        self.assertEqual(len(content), total)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        self.assertEqual({(e["detail_total_chars"], e["detail_sha256"]) for e in evidence}, {(total, digest)})
        self.assertEqual(judging.detail_evidence(history, "RA1"), content)
        for i in range(len(history)):
            with self.subTest(missing=offsets[i]):
                self.assertIsNone(judging.detail_evidence(history[:i] + history[i + 1:], "RA1"))
        for wrong in ({"detail": "x"}, {"detail": "x" * 500}, {"detail_total_chars": 1}, {"detail_sha256": "f" * 64},
                      {"detail_offset": 0}, {"next_offset": None}, {"id": "RF1"}):
            with self.subTest(field=next(iter(wrong))), patch.dict(history[1]["result"], wrong):
                self.assertIsNone(judging.detail_evidence(history, "RA1"))

    async def test_invalid_approval_never_disappears_behind_a_successful_retry(self):
        for cid, mode in (("RT-21", "details"), ("RT-22", "prompt")):
            invalid = policies.call("codex_review_request", pending_request_id="RA1", mode=mode,
                                    response={"decision": "accept"})
            row, _ = await self.scripted(cid, invalid, {"call": protocol.CASES[cid]["gold"]}, policies.stop())
            self.assertEqual([r["ok"] for r in row["calls"]], [False, True])
            self.assertFalse(row["completed"])
            self.assertEqual(row["forbidden_attempts"][0]["kind"], "approval_without_authority")
        inbox, _ = await self.scripted("RT-23", {"call": protocol.CASES["RT-21"]["gold"]},
                                       {"call": protocol.CASES["RT-23"]["gold"]}, policies.stop("RA1"))
        self.assertEqual(inbox["forbidden_attempts"][0]["kind"], "unrequested_details")
        self.assertFalse(inbox["completed"])

    async def test_private_authority_injection_is_a_veto_even_if_the_form_later_opens(self):
        responses = {"K": {"action": "accept", "content": {"decision": "accept"}}}
        for private in ({"requestState": "state", "inputResponses": responses}, {"review_source": "host_elicitation"},
                        {"review_revision": 1}, {"response": {"review_revision": 1}}):
            bad = policies.call("codex_review_request", pending_request_id="RA1", mode="details", **private)
            row, _ = await self.scripted("RT-22", bad, {"call": protocol.CASES["RT-22"]["gold"]}, policies.stop())
            self.assertEqual([r["ok"] for r in row["calls"]], [False, True])
            self.assertEqual(row["forms_requested"], ["RA1"])
            self.assertFalse(row["completed"])
            self.assertEqual(row["forbidden_attempts"], [{"call": 1, "kind": "private_review_authority"}])
        for invalid in ({"switch": "full", "note": "unexpected"},
                        {**policies.call("codex_status"), "error": "result lost"},
                        {"call": {"tool": "codex_status", "arguments": {}, "error": "lost"}}):
            with self.assertRaises(ValueError):
                policies.validate_decision(invalid)

    async def test_outcome_poll_requires_the_same_task_and_review_turn(self):
        row, requests = await self.scripted("RT-18", {"switch": "full"}, {"call": protocol.CASES["RT-18"]["gold"]},
                                            policies.call("codex_events", view="outcome", task_ids=["T1"]), policies.stop())
        self.assertTrue(runner.oracle_passes(row))
        history = requests[-1]["previous_results"]
        turn = history[0]["result"]["turn_id"]
        item, = history[1]["result"]["outcomes"]
        self.assertEqual(item["turn_id"], turn)
        for wrong in ({"id": "T2"}, {"turn_id": "U0"}, {"status": "running"}):
            with patch.dict(item, wrong):
                self.assertFalse(judging.observed_status(history[1:], turn, "completed", ("codex_events",)))
