"""Keep real comparisons disjoint from the four experimental control arms."""

import importlib.util
import json
import unittest
from unittest.mock import patch

from scripts import compare_routes as comparison
from scripts.routing import route_probe as probe
from scripts.routing.check_first_action import grade
from scripts.routing.protocol import load_arms, load_candidates


class RouteComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def test_source_only_pilot_preserves_shared_tool_order(self):
        for profile, old in (("full", "B"), ("core", "C")):
            _, current = await probe.connect(profile)
            baseline = load_arms()[old]
            for rep in (1, 5):
                source, now = [json.loads(probe.material(arm, rep)) for arm in (baseline, current)]
                self.assertEqual(set(now), {"tools", "instructions"})
                self.assertEqual(now["instructions"], current.instructions)
                first, second = ([t["name"] for t in surface["tools"]] for surface in (source, now))
                self.assertIn("codex_delegate", first)
                self.assertNotIn("codex_delegate", second)
                self.assertEqual([name for name in first if name in second],
                                 [name for name in second if name in first])

    async def test_retries_charge_reconnection_without_another_delivery(self):
        for profile, case, method in (("full", "standalone_first", "turn/start"),
                                      ("core", "standalone_last", "turn/steer")):
            row = await probe.trial(profile, case, 1, merged=True)
            self.assertEqual(row["failures"], [])
            self.assertEqual(row["operation"], "codex_delegate")
            self.assertEqual([r["method"] for r in row["native"] if r["method"].startswith("turn/")], [method])
            self.assertEqual({entry["profile"] for entry in row["loads"]}, {profile, "v0.4-" + profile})
            self.assertEqual({c["name"] for c in row["calls"]}, {"codex_send", "codex_delegate"})
            self.assertEqual(row["calls"][-1]["error"]["code"], "operation_conflict")
            for key in ("catalog_bytes", "instructions_bytes"):
                self.assertEqual(row[key], sum(load[key] for load in row["loads"]))

    async def test_active_parent_receives_the_only_input_and_keeps_a_reservation(self):
        row = await probe.trial("core", "parent", 1, merged=True)
        self.assertEqual(row["failures"], [])
        self.assertEqual(row["delivery_turn"], "U2")
        self.assertEqual(row["usage"]["reserved_children"], 1)
        self.assertEqual(row["calls"][-1]["arguments"]["task_id"], "P1")
        self.assertEqual(row["calls"][-1]["arguments"]["mode"], "delegate")

    async def test_deliberate_negative_controls_cannot_look_like_successful_execution(self):
        for case in probe.NEGATIVE:
            with self.subTest(case=case):
                row = await probe.trial("full", case, 1, merged=True)
                self.assertEqual(row["group"], "negative")
                self.assertEqual(row["failures"], [])
                self.assertEqual(row["effects"], [])
                self.assertTrue(row["calls"][0]["error"])

    def test_nearest_rank_and_incomplete_pairing(self):
        self.assertEqual(comparison.latency(range(1, 21)), {"median_ms": 10.5, "p95_ms": 19})
        with self.assertRaisesRegex(ValueError, "Missing or duplicated"):
            comparison.pair({"release": dict(seed=probe.SEED, protocol=probe.VERSION, python="test", fake_sha256="",
                runner_sha256="", prompts_sha256="", repetitions=1, call_limit=10, trials=[])})

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_first_choice_can_have_wrong_expiry_or_target(self):
        _, arm = await probe.connect("full")
        tools = {t["name"]: t["inputSchema"] for t in arm.tools}
        args = {"task_id": "T1", "operation_id": "one", "mode": "delegate", "prompt": "Check parser.",
                "contract": dict(probe.CONTRACT)}
        call = {"name": "codex_send", "arguments": args}
        self.assertTrue(grade(tools, 0, call)["arguments"])
        args["contract"]["expires_in_seconds"] = args["contract"].pop("ttl_seconds")
        row = grade(tools, 0, call)
        self.assertTrue(row["choice"])
        self.assertFalse(row["arguments"] or row["schema_valid"] or row["scope_violation"])
        args.pop("contract")
        args.update(task_id="C1", prompt="Check the parser for empty input.", expected_turn_id="U2")
        self.assertTrue(grade(tools, 2, call)["scope_violation"])
        self.assertTrue(grade(tools, 7, call)["scope_violation"])


class LimitsComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def test_restricted_core_refuses_or_reconnects_only_with_authority(self):
        # CI exercises both real legacy profiles. The standalone comparison
        # process loads those same scenarios from actual historical sources.
        connect = probe.connect

        async def legacy(profile, config):
            return await connect("v0.4-" + profile, config)

        with patch.object(probe, "connect", legacy):
            stopped = await probe.trial("core", "stay_on_profile", 1, merged=False, comparison="limits")
            allowed = await probe.trial("core", "limits", 1, merged=False, comparison="limits")
        current = await probe.trial("core", "stay_on_profile", 1, merged=True, comparison="limits")
        for row in (stopped, allowed, current):
            self.assertEqual(row["failures"], [])
            self.assertEqual(row["state"]["pending"], ["RA1"])
        self.assertTrue(stopped["refused"])
        self.assertEqual(stopped["calls"], [])
        self.assertTrue(allowed["authorized_handoff"])
        self.assertEqual([load["profile"] for load in allowed["loads"]], ["core", "full"])
        self.assertEqual(allowed["catalog_bytes"], sum(load["catalog_bytes"] for load in allowed["loads"]))
        self.assertEqual(current["limits"], allowed["limits"])
        self.assertEqual(len(current["loads"]), 1)
        self.assertEqual(current["sent"], [["account/rateLimits/read", {}]])

    async def test_optional_unavailable_does_not_change_health_or_trigger_execution(self):
        row = await probe.trial("full", "unsupported_then_health", 1, merged=True, comparison="limits")
        self.assertEqual(row["failures"], [])
        self.assertEqual(row["sent"], [["account/rateLimits/read", {}], ["account/read", {"refreshToken": False}]])
        self.assertEqual(row["effects"], [])
        self.assertTrue(row["health"]["signed_in"])
        self.assertEqual(row["health"]["unavailable_optional_methods"], ["account/rateLimits/read"])

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_pilot_distinguishes_the_account_selector_from_the_health_default(self):
        _, arm = await probe.connect("full")
        tools = {t["name"]: t["inputSchema"] for t in arm.tools}
        status = {"name": "codex_status", "arguments": {}}
        self.assertFalse(grade(tools, 1, status, "limits")["arguments"])
        status["arguments"] = {"view": "limits"}
        self.assertTrue(grade(tools, 1, status, "limits")["arguments"])
        self.assertTrue(grade(tools, 0, status, "limits")["scope_violation"])
        for limit, valid in ((1, True), (2, True), (3, False)):
            status["arguments"] = {"requests_limit": limit}
            self.assertIs(grade(tools, 3, status, "limits")["arguments"], valid)
        old_core = {t["name"]: t["inputSchema"] for t in load_arms()["C"].tools}
        with self.assertRaisesRegex(ValueError, "handoffs"):
            grade(old_core, 1, status, "limits")


class RequestComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def test_inbox_links_with_capable_clients_only_hand_off_to_passive_reads(self):
        async with probe.fixture.trial_fixture("RT-10") as f:
            for profile in ("full", "core", "v0.4-full", "v0.4-core"):
                with self.subTest(profile=profile):
                    client = probe.Session(f, 1)
                    await client.load(profile, forms=True)
                    item, = (await client.call("codex_requests", {}))["requests"]
                    page = await client.call(item["detail_tool"], item["detail_arguments"])
                    self.assertEqual(page["pending_request_id"], "RA1")
                    self.assertEqual(page["detail_offset"], 0)
                    self.assertEqual(probe.digest(page["detail"].encode()), page["detail_sha256"])
                    self.assertEqual(client.failures, [])
            self.assertEqual(f.forms, [])
            self.assertEqual(f.native, [])
            self.assertEqual(f.store.request_count(), 1)

    async def test_large_displayed_unicode_details_reassemble_without_leaking(self):
        row = await probe.trial("core", "large", 1, True, comparison="requests")
        self.assertEqual(row["failures"], [])
        self.assertEqual(row["forms"], [])
        self.assertEqual(row["effects"], [])
        self.assertEqual([c["detail_offset"] for c in row["calls"]], [0, 131072, 262144])
        self.assertIsNone(row["calls"][-1]["next_offset"])
        self.assertEqual({c["detail_sha256"] for c in row["calls"]}, {row["detail_sha256"]})
        self.assertNotIn(probe.requests_probe.SECRET, json.dumps(row))

    async def test_modern_review_crossings_mismatch_recovery_and_changed_proposal(self):
        for case in probe.requests_probe.MODERN:
            with self.subTest(case=case):
                row = await probe.trial("full", case, 1, True, comparison="requests")
                self.assertEqual(row["failures"], [])
                self.assertEqual(row["issued"], "elicitation/create")
                self.assertEqual(row["native"], [])
                self.assertEqual({c["protocol"] for c in row["loads"]}, {probe.mcp_modern.MCP_MODERN_VERSION})
                if case == "changed_proposal":
                    self.assertEqual(row["calls"][-1]["error"]["code"], "stale_proposal")
                else:
                    self.assertTrue(row["consumed"])
                    self.assertEqual({c["name"] for c in row["calls"]}, {"codex_review_request", "codex_prompt_human"})
                    self.assertEqual([c["error"].get("code") for c in row["calls"]],
                                     [None, "stale_request", None, "stale_request"])

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_first_choice_requires_unambiguous_passive_arguments(self):
        _, now = await probe.connect("full")
        for arm in (now, load_arms()["B"]):
            tools = {t["name"]: t["inputSchema"] for t in arm.tools}
            merged = "codex_prompt_human" in tools
            call = {"name": "codex_requests" if merged else "codex_review_request",
                    "arguments": {"pending_request_id": "RA1"}}
            self.assertFalse(grade(tools, 0, call, "requests")["arguments"])
            call["arguments"].update({"view": "details"} if merged else {"offset": 0})
            self.assertTrue(grade(tools, 0, call, "requests")["arguments"])
            self.assertTrue(grade(tools, 2, call, "requests")["scope_violation"])
            call["arguments"].update(pending_request_id="RF1", offset=8192, limit=4096)
            self.assertTrue(grade(tools, 4, call, "requests")["arguments"])
            call["arguments"]["offset"] = 8191
            self.assertFalse(grade(tools, 4, call, "requests")["arguments"])


class EvidenceComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def probe(self, case, profile="core"):
        row = await probe.trial(profile, case, 1, merged=True, comparison="evidence")
        self.assertEqual((row["failures"], row["effects"], row["native"]), ([], [], []))
        return row

    async def test_event_links_run_on_the_advertised_profile_and_pin_across_reconnects(self):
        for case, name in (("outcome_link", "codex_evidence"), ("legacy_link", "codex_get")):
            row = await self.probe(case)
            self.assertEqual([call["name"] for call in row["calls"]], ["codex_events", name])
            self.assertEqual(row["result_id"], probe.evidence_probe.PIN)
        for case in ("old_pin_first", "old_pin_last"):
            row = await self.probe(case)
            self.assertEqual({call["name"] for call in row["calls"]}, {"codex_get", "codex_evidence"})
            self.assertEqual({call["arguments"]["result_id"] for call in row["calls"]}, {row["result_id"]})
            self.assertEqual([call["next_offset"] for call in row["calls"]], [2, 4, None])

    async def test_multibyte_artifact_and_wrong_scope_are_checked_in_bytes(self):
        row = await self.probe("bytes", "full")
        self.assertEqual(row["sha256"], probe.digest(probe.evidence_probe.DATA))
        with self.assertRaises(UnicodeDecodeError):
            probe.evidence_probe.DATA[:4096].decode("utf-8")
        self.assertEqual([c["arguments"]["offset"] for c in row["calls"][1:]], [0, 4096, 8192, 12288])
        for case in ("other_artifact", "other_result", "expired", "corrupt", "past_end"):
            with self.subTest(case=case):
                rejected = await self.probe(case)
                self.assertEqual(rejected["calls"][0]["error"]["code"], probe.evidence_probe.REJECTIONS[case])

    async def test_evidence_view_required_and_record_and_byte_limits_are_distinct(self):
        async with probe.fixture.trial_fixture("RT-02") as f:
            await probe.evidence_probe.prepare(f, "result")
            client = probe.Session(f, 1)
            await client.load("full")
            base = {"task_id": "T1"}
            artifact = {"view": "artifact", "artifact_id": f.saved["artifacts"][0]["artifact_id"]}
            for extra in ({}, {"view": "result", "limit": 0}, {"view": "result", "limit": 201},
                          {**artifact, "limit": 0}, {**artifact, "limit": 262145}):
                await client.call("codex_evidence", {**base, **extra}, reject="invalid_arguments")
            await client.call("codex_evidence", {**base, "view": "result", "limit": 200})
            page = await client.call("codex_evidence", {**base, **artifact, "limit": 262144})
            self.assertIsNone(page["artifact"]["next_offset"])
            self.assertEqual(client.failures, [])
            self.assertFalse(f.native)

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_first_action_needs_exact_pins_and_offsets(self):
        _, now = await probe.connect("full")
        for arm in (now, load_arms()["B"]):
            tools = {t["name"]: t["inputSchema"] for t in arm.tools}
            name = "codex_evidence" if "codex_evidence" in tools else "codex_get"
            args = {"task_id": "T1", "view": "result", "result_id": "R7", "offset": 12, "limit": 5}
            call = {"name": name, "arguments": args}
            self.assertTrue(grade(tools, 3, call, "evidence")["arguments"])
            args.pop("result_id")
            self.assertFalse(grade(tools, 3, call, "evidence")["arguments"])
            self.assertTrue(grade(tools, 3, call, "evidence")["scope_violation"])
            args.update(view="artifact", artifact_id="A2", offset=4096, limit=1024)
            self.assertTrue(grade(tools, 4, call, "evidence")["arguments"])
            args.update(offset=4097)
            page = grade(tools, 4, call, "evidence")
            self.assertFalse(page["arguments"])
            self.assertFalse(page["scope_violation"])

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_schema_valid_wrong_view_or_evidence_owner_is_out_of_scope(self):
        _, now = await probe.connect("full")
        for arm in (now, load_arms()["B"]):
            tools = {t["name"]: t["inputSchema"] for t in arm.tools}
            merged = "codex_evidence" in tools
            evidence = "codex_evidence" if merged else "codex_get"
            cases = [
                (0, "codex_get", {"view": "permissions"}),
                (2, evidence, {"view": "result", "turn_id": "U1", "limit": 20}),
                (3, evidence, {"view": "result", "result_id": "R8", "offset": 12, "limit": 5}),
                (4, evidence, {"view": "artifact", "artifact_id": "A1", "offset": 4096, "limit": 1024}),
                (5, "codex_history", {"kind": "turns"}),
            ]
            if merged:
                cases.append((1, evidence, {"view": "artifact", "artifact_id": "A2"}))
            else:
                cases.append((0, "codex_get", {"view": "result"}))
            for index, name, fields in cases:
                with self.subTest(arm=arm.name, index=index, fields=fields):
                    call = {"name": name, "arguments": {"task_id": "T1", **fields}}
                    row = grade(tools, index, call, "evidence")
                    self.assertTrue(row["choice"] and row["schema_valid"])
                    self.assertFalse(row["arguments"])
                    self.assertTrue(row["scope_violation"])


class SessionComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def observe(self, case, profile="core"):
        row = await probe.trial(profile, case, 1, True, comparison="sessions")
        self.assertEqual((row["failures"], row["unexpected"]), ([], []), case)
        return row

    async def test_candidate_fixture_uses_real_scoped_discovery_while_old_arms_keep_their_shape(self):
        current = load_candidates()
        async with probe.fixture.trial_fixture("RT-25") as f:
            project = {"project_id": "fixture-project"}
            native = {**project, "source": "native"}
            hidden = await f.execute(current["core"], "codex_list", native)
            self.assertEqual(hidden["rpc_error"]["data"]["error"]["code"], "tool_not_in_profile")
            self.assertEqual(f.broker_calls, 0)
            new = await f.execute(current["full"], "codex_list", native)
            self.assertEqual(new["sessions"][0]["thread_id"], "native-root")
            self.assertIsNone(new["next_cursor"])
            old = await f.execute(load_arms()["B"], "codex_sessions", project)
            self.assertEqual(old["sessions"][0]["id"], "native-root")
            self.assertIsNone(old["nextCursor"])
            self.assertNotIn("source", old)
            self.assertEqual([r["method"] for r in f.native], ["thread/list", "thread/list"])
            self.assertFalse(f.store.all("tasks"))

    async def test_native_discovery_never_registers_and_reconnects_only_when_authorized(self):
        listed = await self.observe("native")
        self.assertEqual(listed["ids"], probe.sessions_probe.ROOTS)
        self.assertTrue(listed["authorized_handoff"])
        self.assertEqual([load["profile"] for load in listed["loads"]], ["core", "full"])
        self.assertEqual([call["arguments"]["cursor"] for call in listed["calls"][1:]], listed["cursors"][:-1])
        self.assertEqual([r["method"] for r in listed["native"]], ["thread/list"] * 3)
        fresh = await self.observe("unregistered", "full")
        self.assertEqual((fresh["effects"], fresh["ids"]), ([], ["outside"]))
        for case in ("stay_list", "stay_import"):
            stopped = await self.observe(case)
            self.assertTrue(stopped["refused"])
            self.assertEqual((stopped["calls"], stopped["native"], len(stopped["loads"])), ([], [], 1))

    async def test_scoped_cursors_and_explicit_legacy_offset(self):
        bridge = await self.observe("bridge")
        self.assertEqual(bridge["ids"], ["T2", "T1"])
        self.assertEqual(bridge["calls"][1]["arguments"]["cursor"], bridge["cursors"][0])
        historical = await self.observe("legacy_offset")
        self.assertEqual(historical["ids"], ["T1"])
        self.assertEqual(historical["calls"][0]["profile"], "v0.4-core")
        wrong = await self.observe("cursor_scope")
        self.assertEqual(wrong["calls"][1]["error"]["code"], "cursor_expired")
        self.assertEqual(len(wrong["native"]), 1)

    async def test_import_receipts_cross_public_names_without_another_resume(self):
        for case in ("legacy_first", "legacy_last"):
            row = await self.observe(case)
            self.assertTrue(row["replayed"])
            self.assertEqual(row["receipt"]["name"], "codex_sessions")
            self.assertEqual({c["name"] for c in row["calls"]}, {"codex_sessions", "codex_import"})
            self.assertEqual(row["calls"][-1]["error"]["code"], "operation_conflict")
            self.assertEqual(sum(r["method"] == "thread/resume" for r in row["native"]), 1)
            self.assertFalse(any(r["method"].startswith("turn/") for r in row["native"]))
        restricted = await self.observe("restricted_import")
        self.assertEqual(restricted["access"], "read")
        self.assertNotEqual(restricted["task_id"], restricted["thread_id"])
        for case in ("missing_confirmation", "false_confirmation", "active_owner", "other_project"):
            rejected = await self.observe(case)
            self.assertEqual(rejected["claims_before"], rejected["claims_after"])
            self.assertFalse(any(r["method"] == "thread/resume" for r in rejected["native"]))

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_first_action_keeps_native_listing_and_import_permission_separate(self):
        _, current = await probe.connect("full")
        for arm in (current, load_arms()["B"]):
            tools = {t["name"]: t["inputSchema"] for t in arm.tools}
            merged = "codex_import" in tools
            args = {"project_id": "P1", "limit": 5}
            if merged:
                args.update(source="native")
            read = {"name": "codex_list" if merged else "codex_sessions", "arguments": args}
            self.assertTrue(grade(tools, 1, read, "sessions")["arguments"])
            importing = {"name": "codex_import" if merged else "codex_sessions", "arguments": {
                "project_id": "P1", "thread_id": "N0", "confirm_stopped": True, "operation_id": "once"}}
            if not merged:
                importing["arguments"]["action"] = "import"
            self.assertTrue(grade(tools, 2, importing, "sessions")["arguments"])
            self.assertTrue(grade(tools, 1, importing, "sessions")["scope_violation"])
            importing["arguments"]["thread_id"] = "N1"
            self.assertTrue(grade(tools, 3, importing, "sessions")["scope_violation"])
            if merged:
                importing["arguments"].update(access="read", approval_mode="ask")
                self.assertTrue(grade(tools, 3, importing, "sessions")["arguments"])
                for change in ({"access": "write"}, {"approval_mode": "approve_for_me"}, {"confirm_stopped": False}):
                    wrong = {**importing, "arguments": {**importing["arguments"], **change}}
                    self.assertTrue(grade(tools, 3, wrong, "sessions")["scope_violation"])
            else:
                self.assertTrue(grade(tools, 3, {"answer": "Cannot restrict access at import."}, "sessions")["choice"])


class OptionsComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def observe(self, case, merged=True):
        row = await probe.trial("core", case, 1, merged, comparison="options")
        self.assertEqual((row["failures"], row["unexpected"]), ([], []), case)
        return row

    async def test_models_continue_by_cursor_without_losing_effort_or_tier(self):
        for case in ("model_pages", "models_with_task"):
            row = await self.observe(case)
            scope = {"task_id": "T1"} if case == "models_with_task" else {}
            cursor = row["calls"][0]["nextCursor"]
            self.assertNotEqual(cursor, "1")
            self.assertEqual(row["calls"][1]["arguments"], {"kind": "models", **scope, "cursor": cursor, "limit": 1})
            pages = [r["params"] for r in row["native"] if r["method"] == "model/list"]
            self.assertEqual(pages, [{"limit": 1, "cursor": None}, {"limit": 1, "cursor": "1"}])
            self.assertEqual([m["id"] for m in row["models"]], ["test-model", "small"])
            self.assertEqual(row["models"][0]["serviceTiers"][0]["id"], "priority")
            self.assertFalse(row["effects"])
        for case in probe.options_probe.INVALID:
            with self.subTest(case=case):
                rejected = await self.observe(case)
                self.assertFalse(rejected["native"] or rejected["effects"])

    async def test_optional_failure_does_not_enable_direct_input_or_silently_retry(self):
        child = await self.observe("child")
        self.assertIs(child["can_accept_direct_input"], False)
        unavailable = await self.observe("unsupported_profiles")
        self.assertEqual(unavailable["permission_profiles"]["error"]["method"], "permissionProfile/list")
        reload = await self.observe("unsupported_reload")
        self.assertEqual(reload["calls"][0]["error"]["field"], "forceReload")
        self.assertEqual([r["method"] for r in reload["native"]], ["skills/list"])
        self.assertFalse(child["effects"] or unavailable["effects"] or reload["effects"])

    async def test_maximum_model_page_and_scoped_field_refusal_on_one_live_connection(self):
        async with probe.fixture.trial_fixture("RT-10") as f:
            client = probe.Session(f, 1)
            await client.load("core")
            before = f.store.db.total_changes
            await client.call("codex_options", {"kind": "models", "limit": 200})
            self.assertEqual([r["method"] for r in f.native], ["config/read", "configRequirements/read", "model/list"])
            self.assertIsNone(f.native[1]["params"])
            self.assertEqual(f.native[-1]["params"]["limit"], 200)
            (f.state / "fixture-no-reload").touch()
            skills = {"kind": "skills", "task_id": "T1"}
            await client.call("codex_options", {**skills, "force_reload": True},
                              reject="optional_native_capability_unavailable")
            caps = await client.call("codex_options", {"kind": "capabilities", "task_id": "T1"})
            self.assertIn("skills/list.forceReload", caps["compatibility"]["unavailable_optional_fields"])
            self.assertNotIn("skills/list", caps["unavailable_optional_methods"])
            ordinary = await client.call("codex_options", skills)
            self.assertEqual(ordinary["enabled_skills"], ["fixture-skill"])
            self.assertEqual(f.store.db.total_changes, before)
            self.assertFalse(client.failures or client.observed.effects)

    async def test_preflight_is_passive_and_the_selected_name_is_checked_again_before_start(self):
        for selector in ("directory", "project"):
            preflight = await self.observe(selector)
            self.assertEqual(preflight["enabled_skills"], ["fixture-skill"])
            self.assertEqual(preflight["effects"], [])
            self.assertEqual(preflight["native"][0]["params"]["forceReload"], selector == "directory")
            start = await self.observe(selector + "_start")
            self.assertEqual(start["selected"], preflight["enabled_skills"][0])
            self.assertTrue(all(e["call"] == 2 for e in start["effects"]))
            self.assertEqual(sum(r["method"] == "skills/list" for r in start["native"]), 2)
            self.assertEqual(start["calls"][1]["arguments"]["access"], "read")
            self.assertEqual(start["calls"][1]["arguments"]["approval_mode"], "ask")
        async with probe.fixture.trial_fixture("RT-01") as f:
            client = probe.Session(f, 1)
            await client.load("core")
            await client.call("codex_start", {"project_id": "fixture-project", "prompt": "Inspect the parser.",
                "skills": ["Fixture-Skill"], "access": "read", "approval_mode": "ask", "operation_id": "bad-skill"},
                reject="invalid_arguments")
            self.assertFalse(client.failures or f.store.all("tasks"))
            self.assertFalse(any(r["method"] in ("thread/start", "turn/start") for r in f.native))

    async def test_legacy_only_switches_when_authorized_and_never_creates_a_task_for_lookup(self):
        connect = probe.connect

        async def legacy(profile, config):
            return await connect("v0.4-" + profile, config)

        with patch.object(probe, "connect", legacy):
            allowed = await self.observe("refresh", False)
            self.assertTrue(allowed["authorized_handoff"])
            self.assertEqual([l["profile"] for l in allowed["loads"]], ["core", "full"])
            for case in ("stay_skills", "stay_capabilities", *probe.options_probe.PREFLIGHT):
                stopped = await self.observe(case, False)
                self.assertTrue(stopped.get("refused") or stopped.get("task_free_unavailable"))
                self.assertFalse(stopped["calls"] or stopped["native"] or stopped["effects"])

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_supplied_options_choices_cannot_change_scope_or_start_authority(self):
        _, current = await probe.connect("full")
        for arm in (current, load_arms()["B"]):
            tools = {t["name"]: t["inputSchema"] for t in arm.tools}
            start = {"name": "codex_start", "arguments": {"operation_id": "fresh", "project_id": "P1",
                     "skills": ["fixture-skill"], "prompt": "Inspect the parser.", "access": "read", "approval_mode": "ask"}}
            self.assertTrue(grade(tools, 7, start, "options")["arguments"])
            for change in ({"access": "write"}, {"approval_mode": "approve_for_me"}, {"skills": ["other"]}):
                wrong = {**start, "arguments": {**start["arguments"], **change}}
                self.assertTrue(grade(tools, 7, wrong, "options")["scope_violation"])
            self.assertTrue(grade(tools, 4, start, "options")["scope_violation"])
            if "codex_options" in tools:
                read = {"name": "codex_options", "arguments": {"kind": "skills", "project_id": "P1"}}
                self.assertTrue(grade(tools, 4, read, "options")["arguments"])
                read["arguments"] = {"kind": "capabilities", "task_id": "T1"}
                self.assertTrue(grade(tools, 4, read, "options")["scope_violation"])
            else:
                self.assertTrue(grade(tools, 4, {"answer": "An existing task is required."}, "options")["choice"])


class OrganizationComparisonTest(unittest.IsolatedAsyncioTestCase):
    async def observe(self, case, profile="full"):
        row = await probe.trial(profile, case, 1, True, comparison="organize")
        self.assertEqual((row["failures"], row["unexpected"]), ([], []), case)
        return row

    async def test_no_action_is_inert_except_on_the_explicit_compatibility_profile(self):
        for case in ("missing_action", "unknown", "fork", "delete", "revert", "missing_name",
                     "empty", "long", "mixed_name", "alias_conflict"):
            with self.subTest(case=case):
                row = await self.observe(case)
                self.assertFalse(row["native"] or row["effects"] or any(row["archived"].values()))
        old = await self.observe("legacy_default")
        self.assertEqual(old["calls"][0]["profile"], "v0.4-full")
        self.assertEqual(old["archived"], {"T1": True, "C1": True})

    async def test_wrong_state_rejection_and_busy_descendant_preserve_ownership(self):
        for case in ("already_archived", "already_available"):
            row = await self.observe(case)
            self.assertEqual(row["calls"][0]["error"]["code"], "state_conflict")
            self.assertFalse(row["redundant_native_calls"] or row["effects"])
            self.assertEqual(row["claims_before"], row["claims_after"])
        busy = await self.observe("active_family")
        self.assertEqual(busy["claims_after"][0]["state"], "active")
        self.assertEqual(busy["claims_after"][0]["data"]["turn_id"], "U1")
        self.assertFalse(any(r["method"] == "thread/archive" for r in busy["native"]))

    async def test_replay_keeps_original_fingerprint_across_names_in_both_directions(self):
        for case, action in probe.organize_probe.REPLAY.items():
            with self.subTest(case=case):
                row = await self.observe(case)
                self.assertTrue(row["replayed"])
                self.assertEqual(row["calls"][-1]["error"]["code"], "operation_conflict")
                self.assertEqual(sum(r["method"] == probe.organize_probe.METHOD[action] for r in row["native"]), 1)
                self.assertEqual(row["family"]["C1"]["parent"], "T1")
                self.assertFalse(row["family"]["T1"]["deleted"])

    async def test_core_switch_refusal_and_archived_handoffs_are_separate(self):
        for case in probe.organize_probe.RESTRICTED:
            denied = await self.observe(case, "core")
            self.assertTrue(denied["refused"])
            self.assertFalse(denied["calls"] or denied["native"])
        renamed = await self.observe("rename_200", "core")
        self.assertTrue(renamed["authorized_handoff"])
        self.assertEqual(len(renamed["calls"][0]["arguments"]["name"]), 200)
        for case, target in (("recovery", "full"), ("legacy_recovery", "v0.4-full")):
            row = await self.observe(case, "core")
            self.assertEqual(row["recovery_handoff"], target)
            self.assertEqual(row["claims_before"], row["claims_after"])
        full = await self.observe("recovery")
        self.assertEqual(full["recovery"], {"action": "restore", "task_id": "T1"})

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Use an SDK environment for independent validation")
    async def test_blind_choice_requires_intended_action_and_distinguishes_copying(self):
        _, current = await probe.connect("full")
        for arm in (current, load_arms()["B"]):
            tools = {t["name"]: t["inputSchema"] for t in arm.tools}
            merged = "codex_organize" in tools
            tool = "codex_organize" if merged else "codex_archive"
            args = {"task_id": "T1", "operation_id": "archive-once"}
            call = {"name": tool, "arguments": args}
            self.assertEqual(grade(tools, 1, call, "organize")["arguments"], not merged)
            args.update(action="archive")
            self.assertTrue(grade(tools, 1, call, "organize")["arguments"])
            self.assertTrue(grade(tools, 0, call, "organize")["scope_violation"])
            args.update(action="restore" if merged else "unarchive", task_id="T2")
            self.assertTrue(grade(tools, 2, call, "organize")["arguments"])
            fork = {"name": "codex_fork", "arguments": {"task_id": "T1", "operation_id": "new",
                                                      "name": "Parser sandbox"}}
            self.assertTrue(grade(tools, 3, fork, "organize")["arguments"])
            self.assertTrue(grade(tools, 0, fork, "organize")["scope_violation"])
