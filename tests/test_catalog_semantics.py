"""Verify published decisions using field guidance, schemas and executable instructions."""

import hashlib
import json
import unittest

from codex_local_mcp import plans
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, request_detail, tool_catalog, validate
from tests.test_catalog_clarity import calls
from tests.mcp_wire import RecordingMCP


def catalogs():
    for version in MCP_VERSIONS:
        yield version, {tool["name"]: tool for tool in tool_catalog(version)}


class CatalogSemanticsTest(unittest.TestCase):
    def rejects(self, schema, values):
        with self.assertRaises(BridgeError, msg=values):
            validate(values, schema)

    def test_retry_and_pending_fields_have_distinct_meanings_in_both_profiles(self):
        for profile in ("core", "full"):
            instructions = " ".join(instructions_for(profile).split())
            self.assertIn("fresh operation_id for each keyed change", instructions)
            self.assertIn("Reuse only with identical arguments", instructions)
            self.assertIn("Find pending_request_id and kind in codex_requests", instructions)
            self.assertNotRegex(instructions, r"\brequest_id\b")
            for version in MCP_VERSIONS:
                keyed = pending = 0
                for tool in catalog_for(version, profile):
                    name = tool["name"]
                    props = tool["inputSchema"]["properties"]
                    with self.subTest(profile=profile, version=version, name=name):
                        self.assertNotIn("request_id", props)
                        ids = {"operation_id", "pending_request_id"} & props.keys()
                        if name in ("codex_respond", "codex_requests", "codex_prompt_human"):
                            self.assertEqual(ids, {"pending_request_id"})
                            self.assertIn("codex_requests", props["pending_request_id"]["description"])
                            pending += 1
                        elif ids:
                            self.assertEqual(ids, {"operation_id"})
                            self.assertIn("exact retry", props["operation_id"]["description"])
                            keyed += 1
                self.assertEqual((keyed, pending), (17 if profile == "full" else 4, 3))
                released = catalog_for(version, "v0.4-" + profile)
                old_fields = {d["name"]: d["inputSchema"]["properties"] for d in released}
                self.assertEqual({name for name, props in old_fields.items() if "pending_request_id" in props},
                                 {"codex_respond", "codex_review_request"})
                self.assertEqual(sum("operation_id" in props for props in old_fields.values()), 19 if profile == "full" else 5)
                for props in old_fields.values():
                    self.assertEqual("request_id" in props, bool({"pending_request_id", "operation_id"} & props.keys()))

    def test_queue_attachment_and_cleanup_choices_match_validation_and_defaults(self):
        for version, catalog in catalogs():
            queue = catalog["codex_queue"]
            fields = queue["inputSchema"]["properties"]
            for action in fields["action"]["enum"]:
                for attachment in ("images", "context_files", "skills"):
                    with self.subTest(version=version, action=action, field=attachment):
                        args = {"task_id": "T", "action": action, attachment: ["example"]}
                        if action in ("add", "update"):
                            args.update(prompt="Test", operation_id="K")
                            if action == "update":
                                args["queued_id"] = "Q"
                            self.assertEqual(arguments("codex_queue", args)[attachment], ["example"])
                        else:
                            with self.assertRaisesRegex(BridgeError, f"argument {attachment} does not apply"):
                                arguments("codex_queue", args)
            cleanup = {"action": "cleanup", "project_id": "P", "operation_id": "K"}
            keep = catalog["codex_worktrees"]["inputSchema"]["properties"]["keep_branch"]
            self.assertIs(keep["default"], False)
            self.assertIs(arguments("codex_worktrees", cleanup)["keep_branch"], False)
            self.assertIs(arguments("codex_worktrees", {**cleanup, "keep_branch": True})["keep_branch"], True)

    def test_request_inspection_and_human_review(self):
        base = {"pending_request_id": "R"}
        for profile in ("core", "full"):
            text = " ".join(instructions_for(profile).split())
            self.assertIn("Read without prompting via codex_requests", text)
            self.assertIn("Ask a human via codex_prompt_human", text)
            self.assertIn("server.py review REQUEST_ID", text)
            self.assertIn("Verify assembled text with detail_total_chars and detail_sha256", text)
            self.assertIn("Follow next_offset to null", text)
            self.assertNotRegex(text, r"(until|wait for)\s+detail_complete")
            self.assertIn("pending_request_id and kind in codex_requests, codex_events or codex_status", text)
            self.assertIn("match the reviewed proposal_hash", text)
            self.assertIn("Redacted files require a person", text)
            self.assertIn("human or configured approval_relay", text)
            self.assertIn("cannot grant authority", text)
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    catalog = {t["name"]: t for t in catalog_for(version, profile)}
                    self.assertNotIn("codex_review_request", catalog)
                    read, ask = catalog["codex_requests"], catalog["codex_prompt_human"]
                    props = read["inputSchema"]["properties"]
                    self.assertEqual(props["view"]["enum"], ["list", "details"])
                    self.assertEqual(props["view"]["default"], "list")
                    self.assertIn("passive details", props["view"]["description"])
                    self.assertIn("without prompting", read["description"])
                    self.assertIn("pending without forms", ask["description"])
                    self.assertIn("Character next_offset", props["offset"]["description"])
                    self.assertIn("detail characters/page", props["limit"]["description"])
                    self.assertEqual(set(ask["inputSchema"]["properties"]), {"pending_request_id"})
                    self.rejects(read["inputSchema"], base)
                    self.rejects(ask["inputSchema"], {**base, "offset": 0})
                    old = "v0.4-" + profile
                    released = next(t for t in catalog_for(version, old) if t["name"] == "codex_review_request")
                    schema = released["inputSchema"]
                    self.assertEqual(schema["properties"]["mode"]["enum"], ["details", "prompt"])
                    for field in ("mode", "offset"):
                        self.assertNotIn("default", schema["properties"][field])
                        self.assertNotIn(field, schema["required"])
                    self.assertIn("details never prompts", schema["properties"]["mode"]["description"])
                    self.assertIn("prompt asks a human and forbids offset", schema["properties"]["mode"]["description"])
                    self.assertIn("default 0 for details", schema["properties"]["offset"]["description"])
                    self.assertIn("Characters per page", schema["properties"]["limit"]["description"])
                    self.assertIn("Without mode, pass offset to read or omit it for a form", released["description"])
                    target, details = frontend_call("codex_requests", {**base, "view": "details"}, profile)
                    self.assertEqual((target, details), frontend_call(released["name"], {**base, "mode": "details"}, old))
                    self.assertEqual(details["offset"], 0)
                    self.assertEqual(frontend_call(released["name"], {**base, "offset": 0}, old)[1]["offset"], 0)
                    target, prompt = frontend_call("codex_prompt_human", base, profile)
                    self.assertEqual((target, prompt), frontend_call(released["name"], {**base, "mode": "prompt"}, old))
                    self.assertNotIn("offset", prompt)
                    self.assertNotIn("offset", frontend_call(released["name"], base, old)[1])
                    with self.assertRaises(BridgeError):
                        frontend_call(released["name"], {**base, "mode": "prompt", "offset": 0}, old)

    def test_multiple_request_pages_verify_as_one_text(self):
        request = {"id": "pending", "kind": "parent_question", "task_id": "task",
                   "params": {"question": "Which option? 雪 " * 40}, "status": "pending"}
        pages, offset = [], 0
        while offset is not None:
            page = request_detail(request, offset=offset, limit=128)
            self.assertEqual(page["detail_offset"], offset)
            self.assertFalse(page["detail_complete"])
            pages.append(page)
            offset = page["next_offset"]
            if offset is not None:
                self.assertTrue(page["detail"])
                self.assertEqual(offset, page["detail_offset"] + len(page["detail"]))
                self.assertLess(offset, page["detail_total_chars"])
        self.assertGreater(len(pages), 1)
        assembled = "".join(page["detail"] for page in pages)
        digest = hashlib.sha256(assembled.encode("utf-8")).hexdigest()
        for page in pages:
            self.assertEqual(len(assembled), page["detail_total_chars"])
            self.assertEqual(digest, page["detail_sha256"])
        self.assertEqual(json.loads(assembled), request)

    def test_goal_consequences_budgets_and_authority(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                goal = catalog["codex_goal"]
                schema = goal["inputSchema"]
                props = schema["properties"]
                self.assertIn("get reads, clear removes", props["action"]["description"])
                self.assertRegex(goal["description"], r"Active goals.*continue work.*quota")
                self.assertIn("Family caps via codex_settings", goal["description"])
                self.assertIn("Native goal tokens", props["token_budget"]["description"])
                self.assertIn("Explicit human request", props["user_requested"]["description"])
                self.assertIs(props["user_requested"]["const"], True)
                for change in ({"objective": "Inspect"}, {"status": "paused"}, {"token_budget": 50}, {}):
                    values = {"task_id": "T", "action": "set" if change else "clear",
                              "operation_id": "G", "user_requested": True, **change}
                    validate(values, schema)
                    self.rejects(schema, {**values, "user_requested": False})
                    for key in ("operation_id", "user_requested"):
                        self.rejects(schema, {k: v for k, v in values.items() if k != key})

    def test_plans_can_be_built_from_the_catalog(self):
        example, = (args for name, args in calls(instructions_for("full")) if name == "codex_plans")
        start, review = example["spec"]["nodes"]
        single = plans.validate({**example["spec"], "nodes": [start]})
        self.assertEqual(single["nodes"][0]["action"], "start")
        self.assertEqual(single["max_parallel"], 2)
        dependent = plans.validate(example["spec"])["nodes"][1]
        self.assertEqual(dependent["target"], {"node": start["id"]})
        self.assertEqual(dependent["after"], [start["id"]])
        self.assertEqual(review["action"], "review")
        self.assertNotIn("prompt", review)
        for version, catalog in catalogs():
            with self.subTest(version=version):
                tool = catalog["codex_plans"]
                schema = tool["inputSchema"]
                self.assertIn("may start work immediately", tool["description"])
                self.assertIn("Cancel blocks new steps and requests interrupts", tool["description"])
                spec = schema["properties"]["spec"]
                self.assertRegex(spec["description"], r"after[^.]*dependenc")
                self.assertRegex(spec["description"], r"send/review[^.]*start ancestor")
                nodes = spec["properties"]["nodes"]
                self.assertEqual((nodes["minItems"], nodes["maxItems"]), (1, 16))
                parallel = spec["properties"]["max_parallel"]
                self.assertEqual((parallel["minimum"], parallel["maximum"], parallel["default"]), (1, 4, 2))
                validate(example, schema)
                for bad in ([start, {**review, "action": "send"}], [start, {**review, "target": start["target"]}],
                            [{**start, "target": {"workdir": "relative"}}],
                            [{k: v for k, v in start.items() if k != "prompt"}]):
                    self.rejects(schema, {**example, "spec": {**example["spec"], "nodes": bad}})

    def test_get_selectors_units_and_paging(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                schema = catalog["codex_get"]["inputSchema"]
                props = schema["properties"]
                self.assertEqual(props["view"]["default"], "default")
                self.assertEqual(set(props["view"]["enum"]), {"default", "compact", "permissions", "reconciliation"})
                for phrase in ("Compact summary", "recovery", "permission receipts"):
                    self.assertIn(phrase, props["view"]["description"])
                for field, meaning in (("requests_cursor", "pending_requests_next_cursor"),
                        ("subagents_offset", "subagents_next_offset"), ("subagents_limit", "Children/page"),
                        ("claims_offset", "workspace_claims_next_offset"), ("claims_limit", "Claims/page"),
                        ("offset", "receipts_next_offset"), ("limit", "Receipts/page")):
                    self.assertIn(meaning, props[field]["description"])
                self.rejects(schema, {"task_id": "T", "view": "permissions", "limit": 201})
                self.rejects(schema, {"task_id": "T", "view": "compact", "artifact_id": "A"})
                evidence = catalog["codex_evidence"]["inputSchema"]
                fields = evidence["properties"]
                self.assertEqual(set(fields["view"]["enum"]), {"diff", "result", "artifact"})
                self.assertIn("view", evidence["required"])
                self.assertIn("record or byte", fields["offset"]["description"])
                self.assertIn("Result records or artifact bytes", fields["limit"]["description"])
                self.assertIn("Result turn, default current", fields["turn_id"]["description"])
                self.assertIn("Pin revision across pages", fields["result_id"]["description"])
                self.assertIn("From result.artifacts", fields["artifact_id"]["description"])
                self.rejects(evidence, {"task_id": "T", "view": "artifact"})
                self.rejects(evidence, {"task_id": "T", "view": "result", "limit": 201})
                for profile in ("core", "full"):
                    text = instructions_for(profile)
                    self.assertIn("Check workspace claims via codex_get", text)
                    self.assertIn("Agent claims, observed commands and gaps via codex_evidence", text)
                    self.assertIn("Keep result_id and the original turn_id", text)
                    self.assertIn("result.next_offset in records", text)
                    self.assertIn("artifact.next_offset in bytes", text)
                    self.assertIn("Decode each base64 page separately", text)
                    old = "v0.4-" + profile
                    legacy = {d["name"]: d for d in catalog_for(version, old)}
                    self.assertIn("codex_diff", legacy)
                    old_get = legacy["codex_get"]["inputSchema"]
                    self.assertEqual(set(old_get["properties"]["view"]["enum"]),
                                     {"default", "compact", "permissions", "reconciliation", "result", "artifact"})
                    for values in ({"task_id": "T", "view": "result", "turn_id": "U"},
                                   {"task_id": "T", "view": "artifact", "artifact_id": "A", "limit": 201}):
                        validate(values, evidence)
                        validate(values, old_get)
                        self.rejects(schema, values)
                        self.assertEqual(frontend_call("codex_evidence", values, profile), frontend_call("codex_get", values, old))

    def test_event_fragment_arguments_and_outcome_cursors(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                tool = catalog["codex_events"]
                self.assertIn("Wait or replay", tool["description"])
                self.assertIn("Finish fragments then set after=cursor", tool["description"])
                props = tool["inputSchema"]["properties"]
                self.assertEqual(props["wait_seconds"]["maximum"], 25)
                self.assertIs(props["include_descendants"]["default"], True)
                self.assertIn("Keep fragment sequence", props["event_seq"]["description"])
                self.assertIn("next_event_offset", props["event_offset"]["description"])
                self.assertIn("Journal, headers or outcome", props["view"]["description"])
                self.assertIn("Reuse outcome tokens per task", props["cursors"]["description"])
                self.assertIn("Global tasks_next_cursor", props["tasks_cursor"]["description"])
                for profile in ("core", "full"):
                    text = " ".join(instructions_for(profile).split())
                    self.assertIn("Hold after and event_seq through next_event_offset until fragment_complete", text)
                    self.assertIn("Reuse cursors unchanged per task and scope", text)
                    self.assertIn("Drain has_more", text)

    def test_rich_inputs_steering_and_queue_updates(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                for name in ("codex_start", "codex_send", "codex_queue"):
                    props = catalog[name]["inputSchema"]["properties"]
                    for field, terms in (
                        ("images", ("project-relative", "png", "jpeg", "webp", "gif")),
                        ("context_files", ("project-relative", "utf-8", "paths")),
                        ("skills", ("enabled_skills", "names", "codex_options")),
                    ):
                        for term in terms:
                            self.assertIn(term, props[field]["description"].lower(), (name, field))
                    if name == "codex_queue":
                        self.assertNotIn("output_schema", props)
                    else:
                        for term in ("json schema", "final answer"):
                            self.assertIn(term, props["output_schema"]["description"].lower())
                access = catalog["codex_start"]["inputSchema"]["properties"]["access"]
                self.assertIn("project", access["description"].lower())
                self.assertEqual(set(access["enum"]), {"read", "write"})
                self.assertEqual(access["default"], "write")

                send = catalog["codex_send"]["inputSchema"]
                self.assertIn("follow_up idle, steer active", send["properties"]["mode"]["description"])
                self.assertIn("codex_get turn_id", send["properties"]["expected_turn_id"]["description"])
                base = {"task_id": "T", "prompt": "Go", "operation_id": "K"}
                steering = {**base, "mode": "steer", "expected_turn_id": "U"}
                validate(steering, send)
                self.rejects(send, {**base, "mode": "steer"})
                self.rejects(send, {**base, "expected_turn_id": "U"})
                for key, value in (("model", "m"), ("effort", "high"), ("output_schema", {})):
                    validate({**base, key: value}, send)
                    self.rejects(send, {**steering, key: value})
                queue = catalog["codex_queue"]
                props = queue["inputSchema"]["properties"]
                self.assertIn("Add may run now", queue["description"])
                self.assertIn("Listed id, optional for start", props["queued_id"]["description"])
                self.assertEqual(props["ordered_ids"]["minItems"], 1)
                self.assertIs(props["ordered_ids"]["uniqueItems"], True)
                self.rejects(queue["inputSchema"], {"action": "update", "queued_id": "Q",
                                                     "task_id": "T", "operation_id": "K"})
                instructions = " ".join(instructions_for("full").split())
                self.assertIn("Queue start uses task settings", instructions)
                self.assertIn("Only follow_up takes model, effort and output_schema", instructions)
                self.assertIn("read", access["enum"])
                self.assertIn('Use access="read" to inspect', instructions)


async def served_catalogs():
    for version in MCP_VERSIONS:
        adapter = RecordingMCP()
        params = {}
        if version == MCP_MODERN_VERSION:
            params["_meta"] = {META_VERSION: version, META_CAPABILITIES: {}}
        else:
            adapter.version, adapter.ready = version, True
        await adapter.handle({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": params})
        tools = adapter.frames[-1]["message"]["result"]["tools"]
        yield version, {tool["name"]: tool for tool in tools}


class ServedCatalogNotesTest(unittest.IsolatedAsyncioTestCase):
    async def test_identifiers_selectors_and_operation_keys_are_described(self):
        fields = {"task_id", "task_ids", "workdir", "project_id", "repo", "pending_request_id", "operation_id"}
        async for version, catalog in served_catalogs():
            for name, tool in catalog.items():
                properties = tool["inputSchema"]["properties"]
                for field in fields.intersection(properties):
                    with self.subTest(version=version, tool=name, field=field):
                        schema = properties[field]
                        if field == "task_ids":
                            schema = schema["items"]
                        description = schema.get("description")
                        self.assertIsInstance(description, str)
                        self.assertTrue(description.strip())

    async def test_action_scope_and_field_meanings_in_tools_list(self):
        notes = {
            ("codex_revert",): ("Remove logical root turn and all later history", "Idle family only", "Files and audit stay", "codex_fork"),
            ("codex_revert", "before_turn_id"): ("codex_history logical_turn_id", "inclusive"),
            ("codex_revert", "confirm_history_only"): ("Confirm history removal",),
            ("codex_settings",): ("Pending approvals keep reviewer",),
            ("codex_settings", "scope"): ("Read", "change this turn", "set defaults"),
            ("codex_settings", "expected_turn_id"): ("Active codex_get turn_id",),
            ("codex_settings", "model"): ("codex_options", "model id"),
            ("codex_settings", "budget"): ("Root family caps now", "{} clears"),
            ("codex_projects",): ("register directories", "codex_start", "No key"),
            ("codex_projects", "action"): ("select registers", "create also makes directory"),
            ("codex_projects", "path"): ("Absolute",),
            ("codex_worktrees",): ("Git checkouts", "Inspect may register/reconcile", "Handoff saves patch",
                                   "Cleanup removes checkout", "Others need worktrees=true"),
            ("codex_worktrees", "action"): ("Repeat plan to create",),
            ("codex_worktrees", "project_id"): ("Cleanup", "repo/path"),
            ("codex_worktrees", "plan_id"): ("From plan for create",),
            ("codex_worktrees", "task_id"): ("Finished task",),
            ("codex_worktrees", "keep_branch"): ("Preserve on cleanup",),
            ("codex_list",): ("Bridge tasks", "native project sessions without registering", "ownership via codex_import"),
            ("codex_list", "source"): ("Bridge tasks or native threads",),
            ("codex_import",): ("Take ownership of a stopped native root", "bridge task id"),
            ("codex_import", "confirm_stopped"): ("Stopped in all other clients",),
            ("codex_terminals",): ("background processes",),
            ("codex_terminals", "action"): ("terminate one", "clean all"),
            ("codex_send",): ("ask parent to delegate", "codex_subagents"),
            ("codex_send", "mode"): ("delegate starts or steers",),
            ("codex_send", "expected_turn_id"): ("If active, codex_get turn_id",),
            ("codex_send", "contract"): ("Delegate guidance only, no authority", "Optional expiry", "ttl_seconds", "60", "604800", "seconds"),
            ("codex_respond",): ("approvals/user_input", "human or relay", "Denials exempt"),
            ("codex_respond", "proposal_hash"): ("Reviewed file hash", "Human if redacted"),
            ("codex_respond", "response"): ("ask_parent uses text",),
            ("codex_respond", "response", "decision"): ("Approval or ask_parent", "No authority"),
            ("codex_history",): ("saved native turns/items", "Live via codex_events"),
            ("codex_history", "kind"): ("IDs", "items_read"),
            ("codex_history", "turn_id"): ("Native id for items only",),
            ("codex_history", "cursor"): ("Scoped nextCursor",),
            ("codex_review",): ("code review turn on idle task", "Poll codex_events", "codex_prompt_human"),
            ("codex_review", "branch"): ("Comparison base",),
            ("codex_review", "commit"): ("Revision SHA",),
            ("codex_review", "instructions"): ("Custom focus",),
            ("codex_options",): ("Task input, collaboration and permissions", "codex_subagents",
                                 "Enabled project skills", "codex_start", "codex_send", "Models, efforts and tiers"),
            ("codex_options", "task_id"): ("Required for capabilities",),
            ("codex_options", "kind"): ("one task_id, project_id or workdir",),
            ("codex_delete",): ("Permanently delete idle family", "Audit stays"),
            ("codex_delete", "confirm_thread_id"): ("Exact codex_get thread_id",),
            ("codex_organize", "name"): ("Display name", "rename only"),
            ("codex_organize", "action"): ("Archive hides", "restore shows"),
            ("codex_options", "force_reload"): ("Refresh the project's skills",),
            ("codex_status",): ("version", "sign-in", "Broker health", "inbox", "account limits", "codex_get"),
            ("codex_status", "view"): ("Only health pages the inbox", "No billing changes"),
        }
        async for version, catalog in served_catalogs():
            for path, phrases in notes.items():
                name, *fields = path
                with self.subTest(version=version, path=path):
                    node = catalog[name]
                    if fields:
                        node = node["inputSchema"]
                        for field in fields:
                            node = node["properties"][field]
                    for phrase in phrases:
                        self.assertIn(phrase, node["description"])
            rename = catalog["codex_organize"]["inputSchema"]["properties"]["name"]
            self.assertEqual((rename["minLength"], rename["maxLength"]), (1, 200))
            decision = catalog["codex_respond"]["inputSchema"]["properties"]["response"]["properties"]["decision"]
            self.assertEqual(set(decision["anyOf"][1]["properties"]), {"version", "id", "context_hash", "option_id", "rationale"})
            self.assertEqual(catalog["codex_settings"]["inputSchema"]["properties"]["scope"]["enum"], ["get", "next", "current"])
            options = catalog["codex_options"]["inputSchema"]
            self.assertEqual(options["required"], ["kind"])
            validate({"kind": "skills", "task_id": "T"}, options)
            with self.assertRaises(BridgeError):
                validate({"kind": "skills"}, options)
            contract = catalog["codex_send"]["inputSchema"]["properties"]["contract"]
            self.assertEqual(set(contract["required"]), {"version", "id"})
            self.assertEqual(contract["properties"]["version"]["const"], 1)
            self.assertIn("goal", contract["properties"])
            for name, field in (("codex_goal", "user_requested"), ("codex_revert", "confirm_history_only"),
                                ("codex_import", "confirm_stopped")):
                self.assertIs(catalog[name]["inputSchema"]["properties"][field]["const"], True)
