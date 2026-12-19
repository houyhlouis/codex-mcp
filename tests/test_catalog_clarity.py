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
            self.assertGreaterEqual(count, 124)

    def test_routes_and_argument_examples_in_full_descriptions(self):
        routes = {
            "status": ("broker health", "sign-in type", "one task use codex_get"),
            "models": ("model ids", "reasoning efforts", "guarantee access"),
            "start": ("new persistent conversation", "default write", "codex_send", "identical arguments and key"),
            "list": ("bridge task ids", "newest first", "offset/limit", "codex_get"),
            "get": ("task state", "usage", "view=compact", "workspace claims", "view=result", "turn evidence",
                    "truncated_fields", "codex_events"),
            "events": ("Wait up to 25 seconds", "bridge changes", "descendants by default", "Replay journal from after",
                       "Finish fragments then use cursor as after", "Drain has_more"),
            "send": ("idle task", "active turn", "follow_up", "steer", "Queue later work via codex_queue",
                     "Answer requests via codex_respond"),
            "resume": ("reconnect after restart", "reconcile local task state", "execution intent", "workspace claims",
                       "No prompt or command replay",
                       "Check codex_history before idle follow-up"),
            "history": ("native history", "codex_events", "codex_review_request", "truncated_fields"),
            "requests": ("List pending IDs and kinds", "codex_review_request before approval", "Silence never grants consent"),
            "respond": ("codex_requests", "response.text for ask_parent", "human/relay", "user_input"),
            "review_request": ("pending proposal", "relay a human decision", "Without mode", "pass offset to read",
                               "omit it for a form", "complete assembled text", "Start code reviews via codex_review"),
            "review": ("Start a native code review turn on an idle task", "May use quota", "Poll codex_events",
                       "Read findings via codex_get", "For approvals use codex_review_request"),
            "subagents": ("Discover native descendants", "refresh=true", "refresh=false", "can_accept_direct_input=false", "codex_delegate"),
            "delegate": ("existing parent", "Starts a turn if idle", "steers with expected_turn_id if active",
                         "May use quota", "No child guaranteed", "Check codex_subagents"),
            "rename": ("owned native conversation", "Updates local metadata", "keeps IDs", "Reuse key on exact retry",
                       "Copy via codex_fork"),
            "interrupt": ("Request interruption", "active turn", "Poll for interrupted/completed after acknowledgement"),
            "queue": ("Queue prompts", "codex_send to steer or follow up now", "list(cursor,limit)",
                      "add(prompt) may run immediately", "update needs prompt", "start uses conversation settings",
                      "Only add/update take images/context_files/skills", "Changes need a key"),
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
        self.assertEqual((details["mode"], form["mode"]), ("details", "prompt"))
        self.assertEqual(details["offset"], 0)
        self.assertNotIn("offset", form)
        self.assertEqual(details["request_id"], form["request_id"])
