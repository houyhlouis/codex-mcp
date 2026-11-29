"""Full-catalog routing, executable examples and description coverage."""

import json
import re
import unittest

from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_presentation import INSTRUCTIONS
from codex_local_mcp.tools import arguments, tool_catalog


# The top-level arguments described at c739871, before the routing edits.
DESCRIBED = {
    "codex_plans": "spec request_id operation_id",
    "codex_status": "requests_cursor",
    "codex_projects": "path",
    "codex_worktrees": "repo project_id plan_id task_id request_id keep_branch operation_id",
    "codex_models": "cursor",
    "codex_start": "workdir project_id request_id access approval_mode images context_files skills output_schema operation_id",
    "codex_list": "view",
    "codex_get": "task_id requests_cursor view turn_id artifact_id result_id",
    "codex_events": "task_id requests_cursor view",
    "codex_send": "task_id request_id images context_files skills output_schema operation_id",
    "codex_resume": "task_id request_id operation_id",
    "codex_interrupt": "task_id request_id operation_id",
    "codex_history": "task_id cursor",
    "codex_requests": "task_id cursor",
    "codex_respond": "request_id proposal_hash response pending_request_id",
    "codex_review_request": "request_id pending_request_id",
    "codex_capabilities": "task_id",
    "codex_settings": "task_id budget request_id operation_id",
    "codex_subagents": "task_id cursor",
    "codex_delegate": "task_id request_id contract operation_id",
    "codex_fork": "task_id request_id operation_id",
    "codex_rename": "task_id request_id operation_id",
    "codex_archive": "task_id request_id operation_id",
    "codex_delete": "task_id request_id operation_id",
    "codex_compact": "task_id request_id operation_id",
    "codex_revert": "task_id before_turn_id confirm_history_only request_id operation_id",
    "codex_queue": "task_id cursor request_id images context_files skills operation_id",
    "codex_review": "task_id request_id operation_id",
    "codex_terminals": "task_id cursor request_id operation_id",
    "codex_goal": "task_id request_id operation_id",
    "codex_skills": "task_id",
    "codex_diff": "task_id",
    "codex_usage": "",
    "codex_sessions": "workdir project_id cursor confirm_stopped request_id operation_id",
}


class CatalogClarityTest(unittest.TestCase):
    def test_every_previously_described_argument_keeps_a_description(self):
        for version in MCP_VERSIONS:
            catalog = tool_catalog(version)
            self.assertEqual({t["name"] for t in catalog}, DESCRIBED.keys())
            count = 0
            for tool in catalog:
                name = tool["name"]
                described = {k for k, v in tool["inputSchema"]["properties"].items()
                             if v.get("description", "").strip()}
                with self.subTest(version=version, tool=name):
                    self.assertLessEqual(set(DESCRIBED[name].split()), described)
                count += len(described)
            self.assertGreaterEqual(count, 112)

    def test_routes_and_argument_examples_in_full_descriptions(self):
        routes = {
            "status": ("broker health", "sign-in type", "one task use codex_get"),
            "models": ("model ids", "reasoning efforts", "guarantee access"),
            "start": ("new persistent conversation", "default write", "codex_send", "identical arguments and key"),
            "list": ("bridge task ids", "newest first", "offset/limit", "codex_get"),
            "get": ("view=compact", "workspace claims", "view=result", "turn evidence", "codex_events"),
            "events": ("view=outcome", "saved cursor", "after=40", "has_more", "fragment_complete"),
            "send": ("idle task", "active turn", "expected_turn_id=U1", "codex_queue", "codex_respond"),
            "resume": ("execution intent", "reconnect", "No prompt or command replay", "codex_history"),
            "history": ("native history", "codex_events", "codex_review_request", "truncated_fields"),
            "respond": ("codex_requests", "response.text for ask_parent", "human/relay", "user_input"),
            "review_request": ("offset=0", "no prompt", "Omit offset", "client form may relay", "complete content"),
            "subagents": ("Discover native descendants", "refresh=true", "refresh=false", "can_accept_direct_input=false", "codex_delegate"),
            "delegate": ("Guide a parent", "expected_turn_id if active", "no guarantee of a new child", "codex_subagents"),
            "queue": ("list(cursor,limit)", "add(prompt) may run immediately", "update(queued_id,prompt)",
                      "delete(queued_id)", "reorder(ordered_ids)", "start(optional queued_id)", "conversation settings"),
            "diff": ("current native turn", "reported file changes", "Old diffs", "no Git hooks or shell"),
        }
        for version in MCP_VERSIONS:
            descriptions = {t["name"]: t["description"] for t in tool_catalog(version)}
            for name, phrases in routes.items():
                with self.subTest(version=version, name=name):
                    for phrase in phrases:
                        self.assertIn(phrase, descriptions["codex_" + name])

    def test_full_instruction_examples_parse_with_the_advertised_selectors(self):
        examples = {}
        for match in re.finditer(r"(codex_\w+) (?=\{)", INSTRUCTIONS):
            supplied, _ = json.JSONDecoder().raw_decode(INSTRUCTIONS[match.end():])
            name = match.group(1)
            examples.setdefault(name, []).append(arguments(name, supplied))

        self.assertEqual([args["view"] for args in examples["codex_get"]], ["compact", "result"])
        outcome, replay = examples["codex_events"]
        self.assertEqual((outcome["view"], outcome["task_ids"]), ("outcome", ["T"]))
        self.assertEqual((replay["after"], replay["wait_seconds"]), (40, 25))
        follow, steer = examples["codex_send"]
        self.assertEqual((follow["mode"], steer["mode"], steer["expected_turn_id"]), ("follow_up", "steer", "U1"))
        self.assertNotEqual(follow["request_id"], steer["request_id"])
        self.assertEqual(examples["codex_queue"][0]["action"], "add")
        answer, = examples["codex_respond"]
        self.assertEqual((answer["request_id"], answer["response"]), ("R", {"text": "Use SQLite."}))
        details, form = examples["codex_review_request"]
        self.assertEqual(details["offset"], 0)
        self.assertNotIn("offset", form)
        self.assertEqual(details["request_id"], form["request_id"])
