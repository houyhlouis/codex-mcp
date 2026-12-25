"""Decision guidance, sibling routing and executable server examples."""

import json
import re
import unittest

from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_presentation import INSTRUCTIONS, instructions_for
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.tools import arguments, tool_catalog, validate


def calls(text):
    for match in re.finditer(r"(codex_\w+) (?=\{)", text):
        supplied, _ = json.JSONDecoder().raw_decode(text[match.end():])
        yield match.group(1), supplied


class CatalogClarityTest(unittest.TestCase):
    def test_every_input_has_meaning_beyond_the_field_name(self):
        for profile, count in (("full", 189), ("core", 97)):
            for version in MCP_VERSIONS:
                described = 0
                for tool in catalog_for(version, profile):
                    for key, field in tool["inputSchema"]["properties"].items():
                        with self.subTest(version=version, profile=profile, tool=tool["name"], key=key):
                            text = field.get("description", "").strip()
                            self.assertTrue(text)
                            self.assertNotEqual(text.lower().replace(" ", "_"), key)
                            self.assertNotIn(text, ("Task ID", "Retry key", "Or request_id", "nextCursor"))
                            self.assertNotRegex(text, r"\brequest_id\b")
                            self.assertNotEqual(key, "request_id")
                            described += 1
                self.assertEqual(described, count)

    def test_routing_and_consequences_across_every_full_descriptor(self):
        # Inspect the tool and its fields together. Conditions and defaults
        # belong in the schema, identities and consequences in the guidance.
        routes = {
            "status": ("Broker health", "sign-in", "version", "inbox", "codex_get"),
            "projects": ("register", "create", "Absolute", "codex_start"),
            "models": ("Models", "efforts", "Access", "codex_start"),
            "start": ("persistent", "default write", "codex_send", "exact retry"),
            "list": ("bridge tasks", "newest first", "cursor", "codex_get", "codex_sessions"),
            "get": ("state", "usage", "Compact", "claims", "result", "budget", "codex_events"),
            "events": ("Wait", "replay", "children", "fragments", "after=cursor", "outcome"),
            "send": ("idle", "active", "follow_up", "steer", "codex_queue", "codex_respond"),
            "resume": ("Reconnect", "reconcile intent", "claims", "without replay", "codex_history"),
            "history": ("saved native", "items", "IDs", "codex_events", "nextCursor"),
            "requests": ("pending IDs and kinds", "codex_review_request"),
            "respond": ("codex_requests", "ask_parent", "text", "human or relay", "user_input"),
            "review_request": ("proposal", "human", "mode", "offset", "prompt", "codex_review"),
            "review": ("code review turn", "idle task", "codex_events", "codex_review_request"),
            "subagents": ("children", "refresh=true", "refresh=false", "adopt", "resume", "can_accept_direct_input=false", "codex_delegate"),
            "delegate": ("parent", "Starts or steers", "active", "codex_subagents", "no authority"),
            "rename": ("Rename", "IDs stay", "exact retry", "codex_fork"),
            "interrupt": ("Request", "active turn", "Verify", "codex_events"),
            "queue": ("Schedule", "codex_send", "may run now", "add/update", "Listed id", "new order"),
            "diff": ("current turn", "files", "Past", "codex_get"),
            "plans": ("graph", "start work immediately", "Cancel", "interrupts", "dependencies", "codex_queue"),
            "worktrees": ("Git", "register", "reconcile", "patch", "removes checkout", "cleanup"),
            "capabilities": ("input", "collaboration", "permissions", "codex_subagents"),
            "settings": ("current", "next", "Pending approvals", "reviewer"),
            "fork": ("Copy", "idle", "without work", "codex_history"),
            "archive": ("Hide", "idle family", "Keeps history", "codex_delete"),
            "delete": ("Permanently", "idle family", "Audit", "Exact", "codex_archive"),
            "compact": ("idle", "quota", "codex_events"),
            "revert": ("logical root", "all later", "Idle family", "Files", "audit", "codex_fork", "codex_history"),
            "terminals": ("background processes", "terminate one", "clean all"),
            "goal": ("continue work", "quota", "Explicit human", "codex_settings"),
            "skills": ("existing task", "project", "Refresh", "codex_start", "codex_send"),
            "usage": ("Account limits", "Task usage", "codex_get"),
            "sessions": ("Native CLI", "codex_list", "ownership", "stopped root"),
        }
        for version in MCP_VERSIONS:
            catalog = tool_catalog(version)
            self.assertEqual({t["name"] for t in catalog}, {"codex_" + key for key in routes})
            for tool in catalog:
                name = tool["name"]
                text = " ".join([tool["description"], *(prop["description"] for prop in tool["inputSchema"]["properties"].values())])
                with self.subTest(version=version, name=name):
                    for phrase in routes[name.removeprefix("codex_")]:
                        self.assertIn(phrase, text)

    def test_examples_match_the_advertised_selectors_and_canonical_identities(self):
        for profile in ("full", "core"):
            instructions = instructions_for(profile)
            for version in MCP_VERSIONS:
                descriptors = {t["name"]: t for t in catalog_for(version, profile)}
                for name, supplied in calls(instructions):
                    with self.subTest(profile=profile, version=version, name=name):
                        self.assertNotIn("request_id", supplied)
                        validate(supplied, descriptors[name]["inputSchema"])
                        arguments(name, supplied)
        examples = {}
        for name, supplied in calls(INSTRUCTIONS):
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
