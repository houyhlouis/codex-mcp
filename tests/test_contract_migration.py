"""Profile boundaries and historical operation outcomes across MCP revisions."""

import json
from collections import Counter

from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, validate
from tests.contract_clients import MOVED, ProfileHarness, route
from tests.test_legacy_catalog import FROZEN
from tests.test_operation_identity import historical_inputs, old_fingerprint, release_selector
from tests.test_result_contract import Draft202012Validator, check_schema


class ProfileContractTest(ProfileHarness):
    async def refused(self, profile, version, name, args, code, **extra):
        frame = await self.request(profile, version, name, args, **extra)
        failure = self.response(frame, profile, version, name, failed=True)["error"]
        self.assertEqual(failure["code"], code, (name, args, failure))
        return failure

    def assert_no_work(self, changes):
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertEqual(self.outbound(0), [])
        self.assertFalse(self.service.backend.alive)
        self.assertFalse(self.service.operation_tasks)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM admissions").fetchone())

    async def test_negative_examples_on_every_advertised_route(self):
        self.assertEqual(len(MCP_VERSIONS), 5)
        expected = {"full": (29, 71), "core": (16, 33), "v0.4-full": (34, 71), "v0.4-core": (17, 31)}
        self.assertEqual(set(expected), set(ToolProfile))
        for profile, catalog in self.catalogs.items():
            self.assertEqual((len(catalog), sum(len(profile.operations[n].choices) for n in catalog)),
                             expected[profile])
            for version in MCP_VERSIONS:
                tools = catalog_for(version, profile)
                original = FROZEN[profile.base] if profile.legacy else list(catalog.values())
                if version < "2025-06-18":
                    original = [{k: v for k, v in t.items() if k != "outputSchema"} for t in original]
                self.assertEqual(tools, original)
        changes = self.store.db.total_changes
        runtime_only = Counter()
        for profile, version, name, selector in self.matrix():
            with self.subTest(profile=profile, version=version, name=name, selector=selector):
                choice = profile.operations[name].choices[selector]
                schema = self.catalogs[profile][name]["inputSchema"]
                check_schema(choice.example, schema, "arguments")
                try:
                    validate(choice.negative, schema)
                except BridgeError:
                    accepted = False
                else:
                    accepted = True
                    self.assertTrue(profile.legacy)
                    runtime_only[profile, version] += 1
                if Draft202012Validator:
                    self.assertEqual(Draft202012Validator(schema).is_valid(choice.negative), accepted)
                code = "stale_turn" if selector == "steer" else "invalid_arguments"
                if name == "codex_goal" and selector in ("set", "clear"):
                    code = "user_request_required"
                if profile.legacy and name == "codex_subagents" and selector is True:
                    # Legacy discovery permits an offset asserted against a signed
                    # cursor. The example's forged token must demand a fresh scan.
                    code = "cursor_expired"
                failure = await self.refused(profile, version, name, choice.negative, code)
                if code == "cursor_expired":
                    self.assertEqual(failure["cursor_kind"], "subagents")
                    self.assertIsNone(failure["resume_cursor"])
        # The archived schemas were permissive. These inputs must be refused
        # by the shared broker or the adapter without changing those schemas.
        self.assertEqual(runtime_only, {(profile, version): count for version in MCP_VERSIONS
                                       for profile, count in (("v0.4-full", 50), ("v0.4-core", 19))})
        self.assert_no_work(changes)

    async def test_identity_collisions_and_aliases_cannot_start_a_broker_call(self):
        changes = self.store.db.total_changes
        for profile, version, name, selector in self.matrix():
            operation = profile.operations[name]
            args = operation.choices[selector].example
            if operation.identity not in args:
                continue
            with self.subTest(profile=profile, version=version, name=name, selector=selector):
                collision = {**args, "request_id": "conflicting"}
                await self.refused(profile, version, name, collision, "invalid_arguments")
                if not profile.legacy:
                    old = dict(args)
                    old["request_id"] = old.pop(operation.identity)
                    await self.refused(profile, version, name, old, "invalid_arguments")
        self.assertEqual(self.calls, [])
        self.assert_no_work(changes)

    async def test_moved_vocabulary_does_not_cross_profiles(self):
        changes = self.store.db.total_changes
        for profile in ToolProfile:
            foreign = ToolProfile.FULL if profile.legacy else ToolProfile.V04_FULL
            for original, public in MOVED.items():
                name, selector = public if profile.legacy else original
                values = foreign.operations[name].choices[selector].example
                if not profile.legacy and name in ("codex_status", "codex_requests", "codex_list"):
                    # The old unspecialized reads remain valid defaults.
                    self.assertEqual(frontend_call(name, values, profile), (name, arguments(name, values)))
                    continue
                code = ("tool_not_in_profile" if name in profile.operations and name not in self.catalogs[profile]
                        else "invalid_arguments")
                for version in MCP_VERSIONS:
                    with self.subTest(profile=profile, version=version, name=name, selector=selector):
                        await self.refused(profile, version, name, values, code)
        self.assertEqual(self.calls, [])
        self.assert_no_work(changes)

    async def test_live_detail_links_and_invalid_replies_never_prompt_or_consume_consent(self):
        task = await self.start_task("approval")
        pending, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        rid = pending["id"]
        before, position = self.store.db.total_changes, len(self.service.backend.frames)
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    inbox = await self.request(profile, version, "codex_requests", {})
                    item, = self.response(inbox, profile, version, "codex_requests")["requests"]
                    name = "codex_review_request" if profile.legacy else "codex_requests"
                    fields = {"mode" if profile.legacy else "view": "details", "pending_request_id": rid}
                    self.assertEqual((item["detail_tool"], item["detail_arguments"]), (name, fields))
                    frame = await self.request(profile, version, name, item["detail_arguments"])
                    detail = self.response(frame, profile, version, name)
                    self.assertEqual(json.loads(detail["detail"])["id"], rid)
                    if profile.legacy:
                        read = await self.request(profile, version, name, {"request_id": rid, "offset": 0})
                        self.assertEqual(self.response(read, profile, version, name), detail)
                    prompt = "codex_review_request" if profile.legacy else "codex_prompt_human"
                    identity = {"request_id" if profile.legacy else "pending_request_id": rid}
                    misplaced = {**identity, "offset": 0}
                    if profile.legacy:
                        misplaced["mode"] = "prompt"
                    calls = len(self.calls)
                    await self.refused(profile, version, prompt, misplaced, "invalid_arguments")
                    self.assertEqual(len(self.calls), calls)
                    unauthorized = {**identity, "response": {"decision": "accept"}}
                    await self.refused(profile, version, "codex_respond", unauthorized, "human_review_required")
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(self.outbound(position), [])
        self.assertEqual(self.store.get("requests", rid)["status"], "pending")
        denial = {"request_id": rid, "response": {"decision": "decline"}}
        profile, version = ToolProfile.V04_CORE, MCP_VERSIONS[0]
        sent = await self.request(profile, version, "codex_respond", denial)
        self.assertEqual(self.response(sent, profile, version, "codex_respond")["status"], "sent")
        await self.until(task["id"], ("completed",))
        retry = {"pending_request_id": rid, "response": denial["response"]}
        await self.refused(ToolProfile.CORE, MCP_VERSIONS[-1], "codex_respond", retry, "stale_request")
        self.assertEqual([m["result"] for m in self.outbound(position) if "result" in m], [denial["response"]])

    async def test_every_keyed_choice_respects_old_outcomes_before_admission(self):
        keys, released, earlier = {}, {}, {}
        for name, op in ToolProfile.V04_FULL.operations.items():
            for selector, choice in op.choices.items():
                if not choice.keyed:
                    continue
                private, all_defaults = historical_inputs(name, choice.example)
                key = private["request_id"]
                self.assertNotIn(key, keys)
                self.assertEqual(release_selector(name, choice.example), selector)
                keys[key] = (name, selector)
                released[key] = old_fingerprint(name, private)
                if private != all_defaults:
                    earlier[key] = old_fingerprint(name, all_defaults)
                    self.assertNotEqual(released[key], earlier[key])
        self.assertEqual(len(keys), 33)
        self.assertEqual({keys[key] for key in earlier}, {
            ("codex_plans", "submit"), ("codex_plans", "cancel"),
            ("codex_worktrees", "create"), ("codex_worktrees", "cleanup"),
            *(("codex_queue", action) for action in ("add", "update", "delete", "reorder", "start")),
            ("codex_terminals", "terminate"), ("codex_terminals", "clean"), ("codex_sessions", "import")})
        attempts = [case for case in self.matrix() if case[0].operations[case[2]].choices[case[3]].keyed]
        self.assertEqual(len(attempts), 390)
        variants = [case for case in attempts if
                    case[0].operations[case[2]].choices[case[3]].example["operation_id"] in earlier]
        self.assertEqual(len(variants), 120)
        # Reuse the same wire arguments against two generations of stored rows.
        for generation, digests, cases in (("v0.4", released, attempts), ("all-defaults", earlier, variants)):
            with self.subTest(generation=generation):
                await self.check_outcomes(keys, digests, cases)

    async def check_outcomes(self, keys, digests, attempts):
        db = self.store.db
        db.executemany("INSERT INTO operations VALUES (?, ?, 'uncertain', NULL, NULL)", digests.items())
        for code in ("operation_uncertain", "operation_expired"):
            if code == "operation_expired":
                db.execute("INSERT INTO operation_tombstones SELECT id,fingerprint,task_id,1 FROM operations")
                db.execute("DELETE FROM operations")
            before = db.total_changes
            for profile, version, name, selector in attempts:
                with self.subTest(profile=profile, version=version, name=name, selector=selector, outcome=code):
                    choice = profile.operations[name].choices[selector]
                    values = dict(choice.example)
                    key = values["operation_id"]
                    self.assertEqual(route(profile, *keys[key]), (name, selector))
                    if profile.legacy:
                        values["request_id"] = key
                    failure = await self.refused(profile, version, name, values, code)
                    self.assertEqual(failure["ids"]["operation_id"], key)
                    self.assertIs(failure["uncertain"], code == "operation_uncertain")
                    self.assertFalse(failure["retryable"])
                    if code == "operation_uncertain":
                        for field in ("task_id", "project_id", "plan_id"):
                            if field in values:
                                values[field] = "b" * 64
                                break
                        else:
                            values["spec"] = {**values["spec"], "name": "Different plan"}
                        await self.refused(profile, version, name, values, "operation_conflict")
            self.assert_no_work(before)
        db.executemany("DELETE FROM operation_tombstones WHERE id=?", ((key,) for key in digests))

    async def test_blocked_legacy_start_stays_rejected_when_the_workspace_becomes_free(self):
        owner = await self.start_task("hold", key="owner")
        old = {"project_id": owner["project_id"], "prompt": "Never execute", "request_id": "blocked"}
        failure = await self.refused(ToolProfile.V04_CORE, MCP_VERSIONS[0], "codex_start", old, "workspace_busy")
        self.assertEqual(failure["ids"]["operation_id"], "blocked")
        await self.service.interrupt(owner["id"], owner["turn_id"])
        await self.until(owner["id"], ("interrupted",))
        await self.service.reconcile_claims(owner["id"])
        self.assertFalse(self.service.get(owner["id"])["workspace_reserved"])
        before, position = self.store.db.total_changes, len(self.service.backend.frames)
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    retry = dict(old)
                    if not profile.legacy:
                        retry["operation_id"] = retry.pop("request_id")
                    error = await self.refused(profile, version, "codex_start", retry, "workspace_busy")
                    self.assertEqual(error["ids"], failure["ids"])
                    self.assertFalse(error["uncertain"])
        self.assertEqual(self.outbound(position), [])
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual([t["id"] for t in self.store.all("tasks")], [owner["id"]])
