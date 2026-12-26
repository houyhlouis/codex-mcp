"""Decision guidance, sibling routing and executable server examples."""

import json
import re
import unittest

from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.tools import tool_catalog, validate


def calls(text):
    for match in re.finditer(r"(codex_\w+) (?=\{)", text):
        supplied, _ = json.JSONDecoder().raw_decode(text[match.end():])
        yield match.group(1), supplied


class CatalogClarityTest(unittest.TestCase):
    def test_every_input_has_meaning_beyond_the_field_name(self):
        for profile, count in (("full", 187), ("core", 100)):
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
            "status": ("Broker health", "sign-in", "version", "inbox", "account limits", "Task/family usage", "codex_get"),
            "projects": ("register", "create", "Absolute", "codex_start"),
            "options": ("Models", "efforts", "tiers", "Access", "nextCursor", "input", "collaboration", "permissions",
                        "codex_subagents", "project skills", "Refresh", "codex_start", "codex_send", "capabilities",
                        "one task_id, project_id or workdir"),
            "start": ("persistent", "default write", "codex_send", "exact retry"),
            "list": ("Bridge tasks", "newest first", "next_cursor", "codex_get", "native project sessions",
                     "without registering", "codex_import"),
            "get": ("state", "usage", "Compact", "claims", "recovery", "codex_evidence", "codex_events"),
            "events": ("Wait", "replay", "children", "fragments", "after=cursor", "outcome"),
            "send": ("idle", "active", "follow_up", "steer", "codex_queue", "codex_respond", "parent",
                     "delegate starts or steers", "codex_subagents", "no authority", "ttl_seconds"),
            "resume": ("Reconnect", "reconcile intent", "claims", "without replay", "codex_history"),
            "history": ("saved native", "items", "IDs", "codex_events", "nextCursor"),
            "requests": ("pending IDs and kinds", "proposal without prompting", "passive details", "codex_prompt_human"),
            "respond": ("codex_requests", "ask_parent", "text", "human or relay", "user_input"),
            "prompt_human": ("Ask a human", "request", "pending without forms", "codex_requests", "codex_review"),
            "review": ("code review turn", "idle task", "codex_events", "codex_prompt_human"),
            "subagents": ("children", "refresh=true", "refresh=false", "adopt", "resume", "can_accept_direct_input=false", "codex_send mode=delegate"),
            "organize": ("Rename", "Keeps history and IDs", "exact retry", "codex_fork", "idle family",
                         "Archive hides, restore shows", "Display name for rename only", "codex_delete"),
            "interrupt": ("Request", "active turn", "Verify", "codex_events"),
            "queue": ("Schedule", "codex_send", "may run now", "add/update", "Listed id", "new order"),
            "evidence": ("turn results", "captured artifacts", "current Codex diff", "reported files",
                         "No Git audit", "check budget", "Result records or artifact bytes"),
            "plans": ("graph", "start work immediately", "Cancel", "interrupts", "dependencies", "codex_queue"),
            "worktrees": ("Git", "register", "reconcile", "patch", "removes checkout", "cleanup"),
            "settings": ("Read", "change this turn", "set defaults", "Pending approvals", "reviewer"),
            "fork": ("Copy", "idle", "without work", "codex_history"),
            "delete": ("Permanently", "idle family", "Audit", "Exact", "codex_organize action=archive"),
            "compact": ("idle", "quota", "codex_events"),
            "revert": ("logical root", "all later", "Idle family", "Files", "audit", "codex_fork", "codex_history"),
            "terminals": ("background processes", "terminate one", "clean all"),
            "goal": ("continue work", "quota", "Explicit human", "codex_settings"),
            "import": ("native root", "codex_list", "ownership", "stopped", "sessions[].thread_id",
                       "bridge task id", "Match prior", "reviewer"),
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
        for profile in ToolProfile:
            instructions = instructions_for(profile)
            for version in MCP_VERSIONS:
                descriptors = {t["name"]: t for t in catalog_for(version, profile)}
                examples, targets = {}, {}
                for name, supplied in calls(instructions):
                    with self.subTest(profile=profile, version=version, name=name):
                        self.assertNotIn("request_id", supplied)
                        validate(supplied, descriptors[name]["inputSchema"])
                        target, args = frontend_call(name, supplied, profile)
                        examples.setdefault(name, []).append(supplied)
                        targets.setdefault(target, []).append(args)

                with self.subTest(profile=profile, version=version):
                    if profile is ToolProfile.V04_CORE:
                        # The released core instructions have no literal JSON calls.
                        self.assertEqual(examples, {})
                        continue
                    if profile.legacy:
                        self.assertEqual([a["view"] for a in examples["codex_get"]], ["compact", "result"])
                        self.assertEqual([a["mode"] for a in examples["codex_review_request"]], ["details", "prompt"])
                    else:
                        self.assertEqual([a["view"] for a in examples["codex_get"]], ["compact"])
                        self.assertEqual([a["view"] for a in examples["codex_evidence"]], ["diff", "result", "artifact"])
                        self.assertEqual([a["view"] for a in examples["codex_status"]], ["limits"])
                        self.assertEqual(targets["codex_usage"], [{}])
                        self.assertEqual([a["kind"] for a in examples["codex_options"]], ["models", "skills", "capabilities"])
                        self.assertEqual(targets["codex_models"], [{"limit": 100}])
                        self.assertEqual(targets["codex_skills"], [{"project_id": "P", "force_reload": False}])
                        self.assertEqual(targets["codex_capabilities"], [{"task_id": "T"}])
                        self.assertIn("Visibility does not guarantee access", instructions)
                        self.assertEqual(targets["codex_diff"], [{"task_id": "T"}])
                        snapshot, evidence, artifact = targets["codex_get"]
                        self.assertEqual([a["view"] for a in (snapshot, evidence, artifact)], ["compact", "result", "artifact"])
                        self.assertEqual((evidence["turn_id"], artifact["artifact_id"]), ("U1", "A1"))
                        self.assertEqual([a["mode"] for a in examples["codex_send"]], ["follow_up", "steer", "delegate"])
                        delegate, = targets["codex_delegate"]
                        self.assertEqual(delegate["contract"], {"version": 1, "id": "triage", "ttl_seconds": 600})
                        self.assertEqual(examples["codex_requests"][0]["view"], "details")
                        self.assertEqual(examples["codex_prompt_human"], [{"pending_request_id": "R"}])
                        if profile is ToolProfile.FULL:
                            self.assertIn("Only codex_plans inspect may show nodes[].pending_requests[].handoff_from for ask_parent",
                                          instructions)
                            discovery, take = targets["codex_sessions"]
                            self.assertEqual(discovery["action"], "list")
                            self.assertEqual((take["action"], take["thread_id"], take["confirm_stopped"]),
                                             ("import", "N", True))
                            self.assertEqual(examples["codex_organize"], [{"action": "restore", "task_id": "T",
                                                                           "operation_id": "K6"}])
                            self.assertEqual(targets["codex_archive"], [{"action": "unarchive", "task_id": "T",
                                                                         "request_id": "K6"}])
                        else:
                            self.assertNotIn("handoff_from", instructions)
                        self.assertEqual(examples["codex_history"], [{"kind": "turns", "task_id": "T"}])
                        self.assertEqual(targets["codex_history"], [{"kind": "turns", "task_id": "T", "limit": 50}])
                        self.assertEqual(sum(map(len, examples.values())), 22 if profile.base == "full" else 17)
                    outcome, replay = targets["codex_events"]
                    self.assertEqual((outcome["view"], outcome["task_ids"]), ("outcome", ["T"]))
                    self.assertEqual((replay["after"], replay["wait_seconds"]), (40, 25))
                    follow, steer = targets["codex_send"]
                    self.assertEqual((follow["mode"], steer["mode"], steer["expected_turn_id"]), ("follow_up", "steer", "U1"))
                    keys = [args["operation_id"] for group in examples.values() for args in group if "operation_id" in args]
                    self.assertEqual(len(keys), len(set(keys)))
                    self.assertNotEqual(follow["request_id"], steer["request_id"])
                    if profile.base == "full":
                        self.assertEqual(targets["codex_queue"][0]["action"], "add")
                    answer, = targets["codex_respond"]
                    self.assertEqual((answer["request_id"], answer["response"]), ("R", {"text": "Use SQLite."}))
                    details, form = targets["codex_review_request"]
                    self.assertEqual((details["mode"], form["mode"]), ("details", "prompt"))
                    self.assertEqual(details["offset"], 0)
                    self.assertNotIn("offset", form)
                    self.assertEqual(details["request_id"], form["request_id"])
