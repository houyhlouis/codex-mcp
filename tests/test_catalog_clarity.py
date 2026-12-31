"""Decision guidance, sibling routing and executable server examples."""

import json
import re
import unittest

from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.tools import validate
from tests.history import ToolProfile, catalog_for, frontend_call, instructions_for
from tests.history.catalog_routes import example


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

    def test_summary_only_selection_and_consequences(self):
        # A selective client may have neither instructions nor a schema yet.
        # Check action and target at the front and the decisions in the summary.
        routes = {
            "settings": ("Read task settings", "get", "active turn", "current", "defaults", "next",
                         "budgets", "immediately", "reviewer"),
            "events": ("Wait", "25s", "completion", "blockers", "view=outcome", "reuse per-task tokens",
                       "journal replay", "finish fragments before after=cursor", "check fragment_complete",
                       "children by default"),
            "goal": ("Get", "persistent objective", "set", "pause", "clear", "explicit user", "quota", "codex_settings"),
            "options": ("List models", "efforts", "tiers", "enabled", "skills", "task input", "collaboration",
                        "permissions", "capabilities", "access"),
            "terminals": ("List", "background processes", "terminate", "process_id", "clean all", "codex_interrupt"),
            "resume": ("Reconnect", "owned task", "restart", "check host for surviving OS processes first",
                       "reconciles turns and claims without replay", "new work via codex_send"),
            "get": ("Inspect task", "usage", "claims", "compact", "reconciliation", "permissions", "codex_events",
                    "codex_evidence"),
            "send": ("Prompt", "idle", "follow_up", "steer", "active turn ID", "delegate", "parent",
                     "turn ID if active", "without targeting or promising a child", "all may spend quota",
                     "write if allowed", "codex_subagents"),
            "worktrees": ("Plan", "Git", "create", "plan_id", "inspect", "register", "handoff", "patch",
                          "dirty or ignored files block cleanup", "checkout", "branch by default", "no prompt"),
            "compact": ("Summarize", "idle", "context", "quota", "undo", "codex_events", "codex_revert"),
            "plans": ("Validate", "dependencies", "without saving", "submit", "paid", "list", "inspect", "cancel",
                      "interrupts", "codex_queue"),
            "projects": ("List registered projects", "select registers existing folders", "create can make one",
                         "no operation_id", "codex_start uses project_id"),
            "respond": ("Answer", "pending_request_id", "response.text", "ask_parent",
                        "approvals/user_input need a human (codex_prompt_human) or enabled relay",
                        "agent may deny approvals",
                        "file approvals need a reviewed hash", "check receipt"),
            "queue": ("List", "queued prompts", "update", "delete", "start", "reorder", "may run now", "quota",
                      "no hold option", "codex_send"),
            "fork": ("Copy", "new task", "same project", "idle family", "goal", "codex_organize"),
            "evidence": ("Read turn output", "pin result_id", "artifact bytes", "current Codex diff and file list",
                         "no Git audit", "result reads may stop tasks at soft budget caps", "check gaps", "codex_get"),
            "import": ("Take ownership", "native root", "codex_list", "clients stop", "write", "bridge task ID",
                       "codex_resume"),
            "interrupt": ("Request", "active turn ID", "codex_get", "verify", "codex_events", "acknowledgement"),
            "requests": ("List pending", "kinds", "proposal", "without prompting", "cursor", "character",
                         "codex_prompt_human"),
            "start": ("Start", "new", "persistent", "project", "fresh operation_id", "quota", "write by default",
                      "codex_events", "codex_send"),
            "subagents": ("List", "descendants", "refresh=false", "cached", "default refresh=true", "adopt", "resume",
                          "cursor=nextCursor until null", "can_accept_direct_input=false", "codex_send mode=delegate",
                          "parent"),
            "status": ("Check broker", "health", "sign-in", "version", "inbox", "account limits", "usage", "codex_get"),
            "delete": ("Permanently delete", "idle", "descendants", "owner", "confirmation", "audit",
                       "codex_organize action=archive"),
            "history": ("Read saved native", "turns", "items", "messages", "commands", "codex_events"),
            "list": ("Find bridge tasks", "newest first", "tasks[].id", "codex_get"),
            "prompt_human": ("Ask a human", "pending request", "decision", "dismissed", "expired", "codex_requests"),
            "review": ("Run", "code review", "idle task", "quota", "codex_events", "codex_evidence", "codex_prompt_human"),
            "revert": ("Remove", "logical turn", "all later", "idle family", "files", "audit", "codex_fork",
                       "codex_history", "logical_turn_id"),
            "organize": ("Rename", "archive", "restore", "idle family", "history and IDs", "codex_fork", "codex_delete"),
        }
        full_only_links = {"send": ("codex_queue",), "prompt_human": ("codex_review",),
                           "list": ("source=native", "without registering", "codex_import")}
        for version in MCP_VERSIONS:
            for profile in ("full", "core"):
                summaries = {t["name"].removeprefix("codex_"): t["description"]
                             for t in catalog_for(version, profile)}
                if profile == "full":
                    self.assertEqual(summaries.keys(), routes.keys())
                for name, text in summaries.items():
                    lead, *decisions = routes[name]
                    if name in full_only_links:
                        decisions.extend(full_only_links[name] if profile == "full" else ("full profile",))
                    with self.subTest(version=version, profile=profile, name=name):
                        self.assertTrue(text.startswith(lead), text)
                        for term in decisions:
                            self.assertIn(term.lower(), text.lower())

    def test_additional_examples_resolve_without_repeating_them_at_startup(self):
        # Examples available from the operation registry need not appear in
        # every session. Keep their public and broker-side identities covered.
        for version in MCP_VERSIONS:
            for profile in ("core", "full"):
                schemas = {d["name"]: d["inputSchema"] for d in catalog_for(version, profile)}

                def invoke(name, selector, **fields):
                    (call,) = calls(example("codex_" + name, selector, profile=profile, **fields))
                    method, supplied = call
                    validate(supplied, schemas[method])
                    return frontend_call(method, supplied, profile)

                with self.subTest(version=version, profile=profile):
                    self.assertEqual(invoke("status", "limits"), ("codex_usage", {}))
                    self.assertEqual(invoke("options", "models"), ("codex_models", {"limit": 100}))
                    self.assertEqual(invoke("options", "skills", project_id="P"),
                                     ("codex_skills", {"project_id": "P", "force_reload": False}))
                    self.assertEqual(invoke("options", "capabilities", task_id="T"),
                                     ("codex_capabilities", {"task_id": "T"}))
                    self.assertEqual(invoke("evidence", "diff", task_id="T"), ("codex_diff", {"task_id": "T"}))
                    method, artifact = invoke("evidence", "artifact", task_id="T", artifact_id="A1")
                    self.assertEqual((method, artifact["view"], artifact["artifact_id"]), ("codex_get", "artifact", "A1"))
                    self.assertEqual(invoke("get", "compact", task_id="T")[1]["view"], "compact")
                    self.assertEqual(invoke("history", "turns", task_id="T"),
                                     ("codex_history", {"kind": "turns", "task_id": "T", "limit": 50}))
                    self.assertEqual(invoke("send", "follow_up", task_id="T", prompt="Add tests",
                                            operation_id="K1")[1]["mode"], "follow_up")
                    if profile == "full":
                        self.assertEqual(invoke("queue", "add", task_id="T", prompt="Write notes",
                                                operation_id="K3")[1]["action"], "add")
                        method, take = invoke("import", None, project_id="P", thread_id="N", operation_id="K5",
                                              access="read", approval_mode="ask")
                        self.assertEqual((method, take["action"], take["thread_id"], take["confirm_stopped"]),
                                         ("codex_sessions", "import", "N", True))
                        self.assertEqual((take["access"], take["approval_mode"]), ("read", "ask"))
                        self.assertEqual(invoke("organize", "restore", task_id="T", operation_id="K6"),
                                         ("codex_archive", {"action": "unarchive", "task_id": "T", "request_id": "K6"}))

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
                        self.assertLessEqual(len(instructions.encode()), 3000 if profile == ToolProfile.FULL else 2200)
                        start, = targets["codex_start"]
                        self.assertEqual((start["access"], start["approval_mode"], start["project_id"]), ("read", "ask", "P"))
                        self.assertIn("--task-mode acknowledgment", instructions)
                        evidence, = targets["codex_get"]
                        self.assertEqual((evidence["view"], evidence["turn_id"]), ("result", "U1"))
                        self.assertEqual([a["mode"] for a in examples["codex_send"]], ["steer", "delegate"])
                        delegate, = targets["codex_delegate"]
                        self.assertEqual(delegate["contract"], {"version": 1, "id": "triage", "ttl_seconds": 600})
                        self.assertEqual(examples["codex_requests"][0]["view"], "details")
                        self.assertEqual(examples["codex_prompt_human"], [{"pending_request_id": "R"}])
                        if profile is ToolProfile.FULL:
                            self.assertIn("handoff_from", instructions)
                            self.assertIn("approved same-project excerpts", instructions)
                            self.assertIn("grant no authority", instructions)
                            self.assertEqual(targets["codex_sessions"][0]["action"], "list")
                            self.assertEqual(examples["codex_plans"][0]["action"], "validate")
                        else:
                            self.assertNotIn("handoff_from", instructions)
                    outcome, replay = targets["codex_events"]
                    self.assertEqual((outcome["view"], outcome["task_ids"]), ("outcome", ["T"]))
                    self.assertEqual((replay["after"], replay["wait_seconds"]), (40, 25))
                    if profile.legacy:
                        follow, steer = targets["codex_send"]
                        self.assertEqual(follow["mode"], "follow_up")
                        self.assertNotEqual(follow["request_id"], steer["request_id"])
                    else:
                        steer, = targets["codex_send"]
                    self.assertEqual((steer["mode"], steer["expected_turn_id"]), ("steer", "U1"))
                    keys = [args["operation_id"] for group in examples.values() for args in group if "operation_id" in args]
                    self.assertEqual(len(keys), len(set(keys)))
                    if profile.legacy:
                        self.assertEqual(targets["codex_queue"][0]["action"], "add")
                    answer, = targets["codex_respond"]
                    self.assertEqual((answer["request_id"], answer["response"]), ("R" if profile.legacy else "Q", {"text": "Use SQLite."}))
                    details, form = targets["codex_review_request"]
                    self.assertEqual((details["mode"], form["mode"]), ("details", "prompt"))
                    self.assertEqual(details["offset"], 0)
                    self.assertNotIn("offset", form)
                    self.assertEqual(details["request_id"], form["request_id"])
                    if not profile.legacy:
                        self.assertNotEqual(answer["request_id"], form["request_id"])
