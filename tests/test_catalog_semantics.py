"""What a caller can learn from the published tool catalog alone."""

import hashlib
import json
import unittest

from codex_local_mcp import plans
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, request_detail, tool_catalog
from tests.mcp_wire import RecordingMCP


def catalogs():
    for version in MCP_VERSIONS:
        yield version, {tool["name"]: tool for tool in tool_catalog(version)}


def example_objects(description):
    decoder = json.JSONDecoder()
    while (start := description.find("{")) != -1:
        value, end = decoder.raw_decode(description[start:])
        yield value
        description = description[start + end:]


class CatalogSemanticsTest(unittest.TestCase):
    def test_retry_and_pending_fields_have_distinct_meanings_in_both_profiles(self):
        for profile in ("core", "full"):
            instructions = " ".join(instructions_for(profile).split())
            self.assertIn("operation_id (alias request_id)", instructions)
            self.assertRegex(instructions, r"Reuse [^.]*identical retr[^.]*")
            self.assertIn("request_id means pending_request_id", instructions)
            self.assertIn("both names, they must match", instructions)
            for version in MCP_VERSIONS:
                for tool in catalog_for(version, profile):
                    name = tool["name"]
                    props = tool["inputSchema"]["properties"]
                    if "request_id" not in props:
                        continue
                    with self.subTest(profile=profile, version=version, name=name):
                        pending = name in ("codex_respond", "codex_review_request")
                        alias = "pending_request_id" if pending else "operation_id"
                        self.assertEqual({"operation_id", "pending_request_id"} & props.keys(), {alias})
                        self.assertIn("Pending ID" if pending else "Retry key", props["request_id"]["description"])
                        self.assertIn("request_id", props[alias]["description"])
                        self.assertEqual(props[alias], {**props["request_id"], "description": "Or request_id"})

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
        for version, catalog in catalogs():
            with self.subTest(version=version):
                tool = catalog["codex_review_request"]
                text = tool["description"].lower()
                props = tool["inputSchema"]["properties"]
                self.assertEqual(props["mode"]["enum"], ["details", "prompt"])
                for field in ("mode", "offset"):
                    self.assertNotIn("default", props[field])
                    self.assertNotIn(field, tool["inputSchema"]["required"])
                mode = props["mode"]["description"]
                self.assertRegex(mode, r"details never prompts\.")
                self.assertRegex(mode, r"prompt asks a human[^.]*forbids offset")
                self.assertRegex(props["offset"]["description"], r"Character index[^.]*default 0 for details")
                self.assertIn("Characters per page", props["limit"]["description"])
                self.assertRegex(text, r"without mode[^.]*offset to read[^.]*omit it for a form")
                self.assertRegex(text, r"relay[^.]*decision")
                self.assertRegex(text, r"without [^.]*form[^.]*pending")
                self.assertIn("server.py review REQUEST_ID", tool["description"])
                self.assertRegex(text, r"verify complete assembled text[^.]*detail_total_chars[^.]*detail_sha256 before accept")
                self.assertRegex(text, r"next_offset[^.]*null")
                self.assertNotRegex(text, r"(until|wait for)\s+detail_complete")
                for term in ("form", "human", "assembled", "detail_total_chars", "detail_sha256"):
                    self.assertIn(term, text)
                for source in ("pending", "codex_requests", "codex_events", "codex_status"):
                    self.assertIn(source, props["request_id"]["description"].lower())
                self.assertIn("request_id", props["pending_request_id"]["description"])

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
                text = catalog["codex_goal"]["description"].lower()
                self.assertRegex(text, r"\bget\b[^.]*\bread\w*")
                self.assertRegex(text, r"\bclear\b[^.]*\bremove\w*")
                for field in ("objective", "status", "token_budget"):
                    self.assertRegex(text, rf"\bset\b[^.]*\b{field}\b")
                self.assertRegex(text, r"active goals?[^.]*work[^.]*usage")
                self.assertRegex(text, r"native[^.]*token_budget[^.]*separate[^.]*family budget")
                for term in ("codex_settings", "explicit human", "user_requested=true", "operation key"):
                    self.assertIn(term, text)

    def test_plans_can_be_built_from_the_catalog(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                tool = catalog["codex_plans"]
                text = tool["description"].lower()
                self.assertRegex(text, r"submit[^.]*start[^.]*work[^.]*admission")
                self.assertRegex(text, r"cancel[^.]*stop[^.]*new")
                self.assertRegex(text, r"running[^.]*interrupt|interrupt[^.]*running")
                spec = tool["inputSchema"]["properties"]["spec"]["description"]
                for term in ("1-16", "max_parallel", "1-4", "default 2", "absolute workdir"):
                    self.assertIn(term, spec)
                self.assertRegex(spec, r"after[^.]*dependenc")
                self.assertRegex(spec, r"review[^.]*omit prompt")
                self.assertRegex(spec, r"send/review[^.]*start ancestor")

                objects = list(example_objects(spec))
                example = next(obj for obj in objects if "nodes" in obj)
                start, = example["nodes"]
                single = plans.validate(example)
                self.assertEqual(single["nodes"][0]["action"], "start")
                self.assertEqual(single["max_parallel"], 2)

                target = next(obj for obj in objects if "node" in obj)
                review = {"id": "check", "action": "review", "target": target, "after": [start["id"]]}
                dependent = plans.validate({**example, "nodes": [start, review]})["nodes"][1]
                self.assertEqual(dependent["target"], {"node": start["id"]})
                self.assertEqual(dependent["after"], [start["id"]])

    def test_get_selectors_units_and_paging(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                props = catalog["codex_get"]["inputSchema"]["properties"]
                view = props["view"]["description"].lower()
                self.assertRegex(view, r"default[^.]*detail[^.]*compact[^.]*summary")
                self.assertRegex(view, r"reconciliation[^.]*recovery report")
                self.assertRegex(view, r"permissions[^.]*receipts[^.]*scope")
                for field in ("requests_cursor", "subagents_offset", "subagents_limit", "claims_offset", "claims_limit"):
                    self.assertIn(field, props)
                    self.assertIn(field, view)
                units = " ".join(props[field].get("description", "") for field in ("view", "offset", "limit")).lower()
                self.assertRegex(units, r"\boffset\b[^.]*\blimit\b")
                self.assertRegex(units, r"artifact[^.]*bytes|bytes[^.]*artifact")
                self.assertRegex(units, r"result[^.]*permissions[^.]*records|records[^.]*result[^.]*permissions")
                turn = props["turn_id"]["description"].lower()
                for term in ("result", "turn", "evidence", "default", "current"):
                    self.assertIn(term, turn)
                self.assertRegex(props["result_id"]["description"], r"pin[^.]*revision[^.]*pages")
                self.assertRegex(props["artifact_id"]["description"].lower(), r"required[^.]*artifact")

    def test_event_fragment_arguments_and_outcome_cursors(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                tool = catalog["codex_events"]
                text = tool["description"].lower()
                self.assertRegex(text, r"replay[^.]*\bafter\b")
                self.assertRegex(text, r"finish fragments[^.]*cursor as after")
                props = tool["inputSchema"]["properties"]
                self.assertEqual(props["wait_seconds"]["maximum"], 25)
                self.assertIs(props["include_descendants"]["default"], True)
                self.assertRegex(props["event_seq"]["description"], r"Keep after[^.]*sequence for fragments")
                self.assertRegex(props["event_offset"]["description"], r"next_event_offset until fragment_complete")
                self.assertRegex(props["view"]["description"], r"Journal[^.]*compact headers[^.]*coalesced state[^.]*task_ids[^.]*view=outcome")
                self.assertRegex(props["cursors"]["description"], r"opaque outcome tokens unchanged per task and scope")

    def test_rich_inputs_steering_and_queue_updates(self):
        for version, catalog in catalogs():
            with self.subTest(version=version):
                for name in ("codex_start", "codex_send", "codex_queue"):
                    props = catalog[name]["inputSchema"]["properties"]
                    for field, terms in (
                        ("images", ("project-relative", "png", "jpeg", "webp", "gif", "paths")),
                        ("context_files", ("project-relative", "utf-8", "files", "context")),
                        ("skills", ("enabled", "names", "codex_skills")),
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

                send = catalog["codex_send"]["description"].lower()
                self.assertRegex(send, r"follow_up[^.]*starts?[^.]*turn")
                self.assertRegex(send, r"steer[^.]*input[^.]*active turn")
                guard = catalog["codex_send"]["inputSchema"]["properties"]["expected_turn_id"]
                self.assertRegex(guard["description"], r"Required for steer\. Ignored on follow_up")
                options = next(sentence for sentence in send.split(".") if "output_schema" in sentence)
                for term in ("model", "effort"):
                    self.assertIn(term, options)
                self.assertRegex(options, r"only.*follow_up|follow_up.*only|steer.*reject|reject.*steer")
                queue = catalog["codex_queue"]["description"].lower()
                self.assertRegex(queue, r"add[^.]*immediately")
                self.assertRegex(queue, r"update[^.]*prompt")
                props = catalog["codex_queue"]["inputSchema"]["properties"]
                self.assertRegex(props["queued_id"]["description"], r"Listed ID for update/delete[^.]*optional for start")
                self.assertRegex(props["ordered_ids"]["description"], r"Reorder[^.]*distinct IDs[^.]*at least one")
                self.assertRegex(queue, r"start[^.]*conversation[^.]*settings")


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
        fields = {"task_id", "task_ids", "workdir", "project_id", "repo", "request_id", "operation_id"}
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
            ("codex_revert",): ("Trim native history", "Files and local audit stay"),
            ("codex_revert", "before_turn_id"): ("codex_history logical_turn_id", "remove with all later turns"),
            ("codex_revert", "confirm_history_only"): ("Set true", "history only"),
            ("codex_settings",): ("get reads settings", "current (running turn only, expected_turn_id)",
                                  "next (future turns) with a key", "model/effort/service_tier from codex_models",
                                  "next adds access/collaboration_mode/budget", "Pending approvals keep their reviewer"),
            ("codex_settings", "budget"): ("Root-only family lifetime caps apply now", "{} clears"),
            ("codex_projects",): ("List projects by offset/limit", "select registers an existing directory",
                                  "create also makes it on disk", "Stable ID", "No key"),
            ("codex_projects", "path"): ("Required absolute path for select/create",),
            ("codex_worktrees",): ("Plan a Git checkout (repo, name)", "Repeat with plan_id and key to create",
                                   "Inspect by path", "Handoff by finished task_id returns a patch artifact",
                                   "Cleanup by project_id and key removes checkout", "All but inspect need worktrees=true",
                                   "Never merges/pushes"),
            ("codex_worktrees", "project_id"): ("Instead of repo/path", "Needed for cleanup"),
            ("codex_worktrees", "plan_id"): ("Plan receipt for create",),
            ("codex_worktrees", "keep_branch"): ("Keep the branch cleanup would delete",),
            ("codex_sessions",): ("List native project sessions beyond codex_list", "including Codex CLI",
                                  "Import a stopped root thread_id with a key", "register or reuse a task",
                                  "Native scope checked before work"),
            ("codex_sessions", "confirm_stopped"): ("Import needs true", "stopped in all other Codex clients"),
            ("codex_terminals",): ("this task's native background processes", "terminate(process_id,key) stops one",
                                   "clean(key) stops all"),
            ("codex_delegate",): ("Prompt an existing parent to delegate", "Starts a turn if idle",
                                  "steers with expected_turn_id if active", "No child guaranteed", "Check codex_subagents"),
            ("codex_delegate", "contract"): ("Guidance, no authority", "Needs version=1,id", "Optional goal"),
            ("codex_respond",): ("Answer one pending ID", "response.text for ask_parent", "Approvals need human/relay",
                                 "as does user_input", "Denials need no human"),
            ("codex_respond", "proposal_hash"): ("Accept file_approval with reviewed hash", "If redacted, human only"),
            ("codex_respond", "response"): ("Match request kind",),
            ("codex_respond", "response", "decision"): ("Approval string or ask_parent object",
                                                        "version,id,context_hash,option_id,rationale", "No form grants authority"),
            ("codex_history",): ("Page native history across outages", "owned turns/items", "Journal via codex_events"),
            ("codex_history", "cursor"): ("Native nextCursor",),
            ("codex_review",): ("native code review turn on an idle task", "Poll codex_events", "Read findings via codex_get"),
            ("codex_review", "target"): ("Only branch for baseBranch", "commit SHA for commit", "instructions for custom"),
            ("codex_capabilities",): ("task support for direct input, collaboration and permissions",
                                      "models, health or children", "codex_models, codex_status or codex_subagents"),
            ("codex_delete",): ("Permanently delete", "idle owned conversation and descendants", "Local audit remains"),
            ("codex_delete", "confirm_thread_id"): ("Exact native thread_id",),
            ("codex_rename", "name"): ("Display name", "1-200 characters"),
            ("codex_skills",): ("List native project skills",),
            ("codex_status",): ("Codex version", "sign-in type", "broker health", "pending request summaries"),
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
