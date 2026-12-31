"""Replay release rows and old client continuations through tools/call."""

import json
import unittest
from unittest.mock import patch

from codex_local_mcp import tools
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS, NATIVE_OBSERVATIONS
from codex_local_mcp.protocol_tasks import read_execution
from tests.history.dispatch import dispatch as archived_dispatch
from tests.history.tasks import ProtocolTasks
from scripts.routing.fixture import CHILDREN, trial_fixture
from tests import test_audit_v040_baseline as audit
from tests.test_legacy_catalog import LEGACY, MIGRATION, PROFILES, error_code
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS, TASK_CAPS


class LegacyWorkflowTest(unittest.IsolatedAsyncioTestCase):
    samples = audit.load("persisted.json")
    restore = audit.ReleaseMigrationTest.restore

    async def setup_fixture(self, case):
        fixture = await self.enterAsyncContext(trial_fixture(case))
        self.service, self.store = fixture.service, fixture.store
        self.manager = ProtocolTasks(fixture.service)
        return fixture

    async def exchange(self, config, method, *, name=None, args=None):
        if method == "mcp_tasks":
            return await self.manager.handle(name, args)
        if method == "v04_subagents":
            self.assertEqual(name, "codex_subagents")
            return await archived_dispatch(self.service, name, args, child_snapshots=True)
        self.assertEqual(method, "tool")
        return await tools.dispatch(self.service, name, args)

    async def invoke(self, profile, name, values, *, version=MCP_MODERN_VERSION, caps=None, **extra):
        params = {"name": name, "arguments": values, **extra}
        frame, _, _ = await call(version, params, profile=profile, caps=caps, exchange=self.exchange,
                                 answer={"action": "cancel"})
        return frame

    def body(self, frame):
        result = frame["result"]
        self.assertFalse(result["isError"], result)
        value = json.loads(result["content"][0]["text"])
        if "structuredContent" in result:
            self.assertEqual(value, result["structuredContent"])
        return value

    async def test_release_replays_conflicts_uncertainty_tombstones_and_bound_handles(self):
        fixture = await self.setup_fixture("RT-01")
        self.restore(self.store)
        examples = audit.load("results.json")["examples"]
        operations = MIGRATION["operations"]
        changes = self.store.db.total_changes
        with patch.object(self.service, "_admit", side_effect=AssertionError("duplicate admission")) as admission:
            for profile in PROFILES:
                legacy = profile in LEGACY
                for name in ("codex_send", "codex_queue", "codex_rename", "codex_archive"):
                    if profile.endswith("core") and name != "codex_send":
                        continue
                    args = dict(operations[name]["arguments"])
                    if legacy:
                        args["request_id"] = args.pop("operation_id")
                    with self.subTest(profile=profile, name=name):
                        target = name
                        if not legacy and name in ("codex_rename", "codex_archive"):
                            target = "codex_organize"
                            args["action"] = "rename" if name == "codex_rename" else "restore"
                        frame = await self.invoke(profile, target, args)
                        if name in ("codex_rename", "codex_archive"):
                            code = "operation_uncertain" if name == "codex_rename" else "operation_expired"
                            self.assertEqual(error_code(frame), code)
                        else:
                            expected = examples[name]
                            if name == "codex_send":
                                request, = expected["pending_requests"]
                                if not legacy:
                                    request = {**request, "response_tool": "codex_respond", "response_template": {
                                        "pending_request_id": request["pending_request_id"],
                                        "response": {"answers": {"<each question ID>": {"answers": []}}}}}
                                expected = {**expected, "pending_requests": [{**request,
                                    "detail_tool": "codex_review_request" if legacy else "codex_requests",
                                    "detail_arguments": {"mode" if legacy else "view": "details",
                                                         "pending_request_id": request["pending_request_id"]}}]}
                            self.assertEqual(self.body(frame), expected)
                            conflict = await self.invoke(profile, name, {**args, "prompt": "different"})
                            self.assertEqual(error_code(conflict), "operation_conflict")
                        if name == "codex_send":
                            replay = (await self.invoke(profile, name, args, caps=TASK_CAPS))["result"]
                            self.assertEqual(replay["taskId"], examples["task_handle"]["taskId"])
                            self.assertEqual(replay["status"], "working")
                            self.assertNotIn("inputRequests", replay)
                            binding, = read_execution(self.store, replay["taskId"])["inputs"].values()
                            self.assertFalse(binding["consumed"])
                consumed = json.loads(self.samples["pending"]["metadata"][1]["value"])
                key, = consumed["inputs"]
                args = {"request_id": "RQ1", "mode": "prompt"} if legacy else {"pending_request_id": "RQ1"}
                tool = "codex_review_request" if legacy else "codex_prompt_human"
                stale = await self.invoke(profile, tool, args, caps=FORM_CAPS,
                    requestState=consumed["id"], inputResponses={key: {"action": "cancel"}})
                self.assertEqual(error_code(stale), "stale_request")
            admission.assert_not_called()
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertEqual(fixture.native, [])

    async def test_replay_with_redundant_fields_is_distinct_from_a_new_invalid_call(self):
        await self.setup_fixture("RT-01")
        saved = {"id": "T1", "thread_id": "H1", "turn_id": "U1", "status": "completed"}
        for index, redundant in enumerate(({"expected_turn_id": "U0"},
                                         {"mode": "steer", "expected_turn_id": "U0", "output_schema": {}})):
            key = f"old-{index}"
            args = {"task_id": "T1", "prompt": "same", "mode": "follow_up", **redundant, "request_id": key}
            fingerprint = audit.sha(json.dumps(["codex_send", args], sort_keys=True).encode())
            self.store.db.execute("INSERT INTO operations VALUES (?,?,'done',?,'T1')", (key, fingerprint, json.dumps(saved)))
            changes = self.store.db.total_changes
            with patch.object(self.service, "_admit", side_effect=AssertionError("unexpected operation")) as admit:
                for profile in PROFILES:
                    values = dict(args)
                    if profile not in LEGACY:
                        values["operation_id"] = values.pop("request_id")
                    with self.subTest(profile=profile, redundant=redundant):
                        replay = self.body(await self.invoke(profile, "codex_send", values))
                        self.assertEqual((replay["operation_id"], replay["turn_id"]), (key, "U1"))
                        changed = await self.invoke(profile, "codex_send", {**values, "expected_turn_id": "U2"})
                        self.assertEqual(error_code(changed), "operation_conflict")
                        field = "request_id" if profile in LEGACY else "operation_id"
                        fresh = await self.invoke(profile, "codex_send", {**values, field: "fresh"})
                        self.assertIn(error_code(fresh), ("invalid_arguments", "state_conflict"))
                admit.assert_not_called()
            self.assertEqual(self.store.db.total_changes, changes)

    async def test_legacy_offset_and_detail_reads_remain_passive_with_forms_enabled(self):
        fixture = await self.setup_fixture("RT-10")
        for profile in LEGACY:
            for version in MCP_VERSIONS:
                for case in MIGRATION["review_request"]:
                    with self.subTest(version=version, profile=profile, case=case):
                        args = {"request_id": "RA1", "pending_request_id": "RA1", **case["arguments"]}
                        before = self.store.db.total_changes
                        frame = await self.invoke(profile, "codex_review_request", args, version=version, caps=FORM_CAPS)
                        if case["intent"] == "invalid_arguments":
                            self.assertEqual(error_code(frame), "invalid_arguments")
                        elif case["intent"] == "details":
                            page = self.body(frame)
                            self.assertEqual(page["pending_request_id"], "RA1")
                            self.assertNotIn("operation_id", page)
                            self.assertEqual(page["detail_offset"], args.get("offset", 0))
                            self.assertEqual(self.store.db.total_changes, before)
                        elif version == MCP_MODERN_VERSION:
                            prompt = frame["result"]
                            self.assertEqual(prompt["resultType"], "input_required")
                            binding, = read_execution(self.store, prompt["requestState"])["inputs"].values()
                            self.assertEqual(binding["review_mode"], args.get("mode"))
                            self.assertFalse(binding["consumed"])
                        else:
                            self.assertEqual(self.body(frame)["status"], "pending")
        self.assertEqual(self.store.get("requests", "RA1")["status"], "pending")
        self.assertFalse(any(record["method"] == "response" for record in fixture.native))

    async def test_two_phase_enumeration_preserves_verified_children_and_offsets(self):
        fixture = await self.setup_fixture("RT-15")
        ordered = sorted(CHILDREN)
        self.assertGreater(len(ordered), 50)
        for profile in LEGACY:
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    start = len(fixture.native)
                    args = {"task_id": "P1", "limit": 20, "offset": 4}
                    observed = {}
                    for index, offset in enumerate((4, 4, 4, 0, 20, 40)):
                        self.assertEqual(args.get("refresh", True), index < 3)
                        self.assertEqual(args["offset"], offset)
                        page = self.body(await self.invoke(profile, "codex_subagents", args, version=version))
                        ids = [child["thread_id"] for child in page["subagents"]]
                        self.assertEqual(ids, ordered[offset:offset + 20])
                        self.assertEqual(page["next_offset"], offset + 20 if offset + 20 < len(ordered) else None)
                        if index < 2:
                            self.assertTrue(page["nextCursor"])
                            self.assertNotIn(page["nextCursor"], ("20", "40"))
                        else:
                            self.assertIsNone(page["nextCursor"])
                        if index == 2:
                            after_discovery = len(fixture.native)
                        if index >= 3:
                            for child in page["subagents"]:
                                self.assertNotIn(child["thread_id"], observed)
                                observed[child["thread_id"]] = child["can_accept_direct_input"]
                        if index == 5:
                            self.assertEqual(page["next_steps"], [])
                        else:
                            step, = page["next_steps"]
                            self.assertEqual(step["tool"], "codex_subagents")
                            args = step["arguments"]
                            self.assertEqual(args.get("cursor"), page["nextCursor"])
                    self.assertEqual(observed, CHILDREN)
                    self.assertEqual(len(fixture.native), after_discovery)
                    reads = [r["params"]["cursor"] for r in fixture.native[start:] if r["method"] == "thread/list"]
                    self.assertEqual(reads, [None, "20", "40"])
        # Only C1 required adoption. Local snapshots never resume a child.
        writes = [r for r in fixture.native if r["method"] not in NATIVE_OBSERVATIONS]
        self.assertEqual([(r["method"], r["params"]["threadId"]) for r in writes], [("thread/resume", "native-C1")])

    async def test_discovery_cursor_checks_owner_and_offset_before_native_io(self):
        fixture = await self.setup_fixture("RT-15")
        name = "codex_subagents"
        for profile in LEGACY:
            canonical = profile.removeprefix("v0.4-")
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    async def page(values, selected=profile):
                        return await self.invoke(selected, name, values, version=version)

                    args = {"task_id": "P1", "limit": 20, "offset": 4}
                    old = self.body(await page(args))
                    new = self.body(await page({"task_id": "P1", "limit": 20}, canonical))
                    self.assertEqual(new["subagents"], [])
                    self.assertNotIn("next_offset", new)
                    continuation = old["next_steps"][0]["arguments"]
                    token = continuation["cursor"]
                    self.assertNotEqual(token, new["nextCursor"])
                    cursor_only = {k: v for k, v in continuation.items() if k != "offset"}
                    before = len(fixture.native)
                    for changed in ({"offset": 0}, {"offset": 5}, {"archived": True}, {"task_id": "C2"},
                                    {"refresh": False}, {"cursor": "20"}, {"cursor": token + "x"},
                                    {"cursor": new["nextCursor"]}):
                        invalid = await page({**cursor_only, **changed})
                        self.assertEqual(error_code(invalid), "cursor_expired")
                        self.assertIn("Restart codex_subagents", json.dumps(invalid))
                    self.assertEqual(error_code(await page(cursor_only, canonical)), "cursor_expired")
                    mixed = await page({**args, "cursor": new["nextCursor"]}, canonical)
                    self.assertEqual(error_code(mixed), "invalid_arguments")
                    self.assertEqual(len(fixture.native), before)
                    resumed = self.body(await page(cursor_only))
                    self.assertEqual(resumed["next_steps"][0]["arguments"]["offset"], 4)
                    self.assertEqual(resumed["subagents"], old["subagents"])
                    self.assertEqual(len(fixture.native), before + 1)

    async def test_legacy_history_cannot_bypass_inapplicable_turn_filter(self):
        fixture = await self.setup_fixture("RT-05")
        for profile in LEGACY:
            for version in MCP_VERSIONS:
                frame = await self.invoke(profile, "codex_history", {"task_id": "T1", "kind": "turns",
                                          "turn_id": "U0"}, version=version)
                self.assertEqual(error_code(frame), "invalid_arguments")
        self.assertEqual(fixture.native, [])

    async def test_legacy_list_and_outcome_emit_only_usable_continuations(self):
        await self.setup_fixture("RT-02")
        for profile in LEGACY:
            for name, values, offset, token in (("codex_list", {}, "next_offset", "next_cursor"),
                    ("codex_events", {"view": "outcome"}, "tasks_next_offset", "tasks_next_cursor")):
                with self.subTest(profile=profile, name=name):
                    page = self.body(await self.invoke(profile, name, {**values, "limit": 1}))
                    self.assertNotIn(token, page)
                    self.assertIsNotNone(page[offset])
                    key = "tasks_offset" if name == "codex_events" else "offset"
                    other = self.body(await self.invoke(profile, name, {**values, "limit": 1, key: page[offset]}))
                    self.assertIsNone(other[offset])
                    array = "outcomes" if name == "codex_events" else "tasks"
                    self.assertEqual({page[array][0]["id"], other[array][0]["id"]}, {"T1", "T2"})
