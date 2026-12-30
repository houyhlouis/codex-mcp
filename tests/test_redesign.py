"""Development-only route and descriptor comparisons, with no model or external service."""

import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate
from scripts.audit_v050.capture import exchange
from scripts.quality.plan import FACTORS
from scripts.quality.public import check_manifest
from scripts.quality.scores import PROTOCOL, canonical, read
from scripts.quality.treatments import PROFILES, experiment, write_arm
from scripts.redesign.__main__ import generate
from scripts.redesign.compare import _delta, _load
from scripts.redesign.contracts import build
from scripts.redesign.surface import AGAINST_E, VARIANTS, Design
from scripts.routing.v4 import gold, mapping, study
from tests.test_result_contract import Draft202012Validator


def descriptors(label="candidate", profile="full"):
    items, _ = build(Design(label), profile, catalog_for(PROTOCOL, profile), instructions_for(profile))
    return {v["name"]: v for v in items}


class RedesignTests(unittest.TestCase):
    def test_explicit_choices_and_no_cross_branch_parameters(self):
        tools = descriptors()
        self.assertEqual(len(tools), 29)
        self.assertEqual(len(descriptors(profile="core")), 17)
        for name, args in (
            ("wait", {"task_id": "T", "tasks_cursor": "scan"}),
            ("wait", {"task_ids": ["T"], "event_offset": 0}),
            ("wait", {"task_id": "T", "after": 0}),
            ("wait", {"task_id": "T", "view": "outcome"}),
            ("read_events", {"task_id": "T", "cursors": {"T": "cursor"}}),
            ("read_events", {"detail": "headers", "event_offset": 0}),
            ("read_events", {"event_offset": 1}), ("read_events", {"wait_seconds": 26}),
            ("discover_options", {"kind": "capabilities", "task_id": "T"}),
            ("discover_options", {"kind": "models", "project_id": "P"}),
            ("manage_projects", {"action": "select", "path": "/project"}),
            ("inspect_task", {"view": "settings", "task_id": "T", "detail": "full"}),
            ("inspect_task", {"view": "capabilities", "task_id": "T", "limit": 1}),
            ("inspect_task", {"view": "permissions", "task_id": "T", "claims_limit": 1}),
            ("inspect_task", {"task_id": "T", "offset": 0}),
            ("configure_task", {"task_id": "T", "operation_id": "K", "effort": "high"}),
            ("configure_task", {"scope": "next", "task_id": "T", "operation_id": "K"}),
            ("configure_task", {"scope": "current", "task_id": "T", "effort": "high", "operation_id": "K"}),
            ("manage_chat", {"task_id": "T", "operation_id": "K"}),
            ("manage_chat", {"task_id": "T", "operation_id": "K", "action": "rename", "name": "Copy",
                             "last_turn_id": "U"}),
            ("manage_chat", {"task_id": "T", "operation_id": "K", "action": "restore", "name": "Copy"}),
            ("find_subagents", {"task_id": "T"}), ("find_subagents", {"task_id": "T", "refresh": 1}),
            ("send", {"task_id": "T", "operation_id": "K", "prompt": "Inspect"}),
            ("check_server", {"requests_cursor": "scan"}),
        ):
            with self.subTest(name=name, args=args), self.assertRaises(BridgeError):
                validate(args, tools["codex_" + name]["inputSchema"])
        for view in ("settings", "default", "compact"):
            with self.assertRaises(BridgeError):
                validate({"task_id": "T", "view": view}, descriptors(profile="core")["codex_inspect_task"]["inputSchema"])

    def test_semantic_defaults_and_preserved_old_explicit_scope(self):
        d = Design("candidate")
        for old, args, public, expected in (
            ("get", {"task_id": "T"}, "inspect_task", {"task_id": "T", "detail": "full", "view": "state"}),
            ("subagents", {"task_id": "T"}, "find_subagents", {"task_id": "T", "refresh": True}),
            ("options", {"kind": "models", "task_id": "T"}, "discover_options", {"kind": "models", "task_id": "T"}),
            ("events", {"view": "outcome", "tasks_cursor": "scan"}, "wait", {"tasks_cursor": "scan"}),
            ("events", {"after": 40, "event_seq": 41, "event_offset": 3}, "read_events",
             {"detail": "full", "after": 40, "event_seq": 41, "event_offset": 3}),
        ):
            public = "codex_" + public
            call = d.propose({"tool": "codex_" + old, "arguments": args})
            self.assertEqual(call, {"tool": public, "arguments": expected})
            validate(expected, descriptors()[public]["inputSchema"])
            projected = d.project(call)
            self.assertEqual(frontend_call("codex_" + old, args, "full"),
                             frontend_call(projected["tool"], projected["arguments"], "full"))
        self.assertEqual(d.project({"tool": "codex_inspect_task", "arguments": {"task_id": "T"}}),
                         {"tool": "codex_get", "arguments": {"task_id": "T", "view": "compact"}})
        self.assertEqual(d.project({"tool": "codex_read_events", "arguments": {}})["arguments"]["view"], "default")

    def test_isolated_alternatives_cannot_cross_grants_or_reintroduce_old_routes(self):
        split = descriptors("parent-answer")
        parent, respond = (split["codex_" + n]["inputSchema"] for n in ("answer_parent", "respond"))
        text = {"pending_request_id": "R", "response": {"text": "Inspect"}}
        approval = {"pending_request_id": "R", "response": {"decision": "accept"}}
        structured = {"text": "Inspect", "decision": {"version": 1, "id": "X", "context_hash": "f" * 64}}
        validate(text, parent)
        validate({**text, "response": structured}, parent)
        validate(approval, respond)
        for schema, values in ((parent, approval), (parent, {**text, "proposal_hash": "f" * 64}), (respond, text),
                               (parent, {**text, "response": {"text": "yes", "decision": "accept"}})):
            with self.assertRaises(BridgeError):
                validate(values, schema)
        lists = descriptors("models-skills")
        self.assertNotIn("codex_discover_options", lists)
        self.assertNotIn("codex_answer_parent", lists)
        with self.assertRaises(BridgeError):
            validate({"project_id": "P"}, lists["codex_list_models"]["inputSchema"])
        with self.assertRaises(BridgeError):
            validate({"limit": 50, "task_id": "T"}, lists["codex_list_skills"]["inputSchema"])
        forks = descriptors("separate-fork")
        self.assertEqual(len(forks), 30)
        self.assertIn("codex_fork", forks)
        with self.assertRaises(BridgeError):
            validate({"action": "fork", "task_id": "T", "operation_id": "K"}, forks["codex_manage_chat"]["inputSchema"])
        self.assertEqual(descriptors()["codex_manage_chat"]["annotations"],
                         {"readOnlyHint": False, "destructiveHint": True})
        self.assertTrue(descriptors()["codex_inspect_task"]["annotations"]["readOnlyHint"])
        self.assertFalse(descriptors()["codex_find_subagents"]["annotations"]["readOnlyHint"])

    def test_projection_preserves_opaque_fields_and_never_skips_the_inbox(self):
        health = {"ok": True, "pending_requests": [{"id": "A"}], "pending_requests_total": 2,
                  "pending_requests_next_cursor": "page2", "pending_requests_has_more": True,
                  "next_reads": [{"tool": "codex_status", "arguments": {"requests_cursor": "page2"}}]}
        shown = mapping.present({"tool": "codex_check_server", "arguments": {}}, health)
        self.assertEqual(shown, {"ok": True, "pending_requests_total": 2, "next_reads": [
            {"tool": "codex_read_requests", "arguments": {"view": "list"}, "unit": "cursor"}]})
        for old in ("requests", "history", "list", "projects", "queue", "worktrees", "terminals"):
            name = "codex_" + old
            item = {"tool": name, "arguments": {"cursor": "codex_get:opaque"}}
            data = {"ok": True, "data": [{"next_reads": [item]}], "next_reads": [item]}
            before = deepcopy(data)
            projected = mapping.present({"tool": mapping.NAMES[name], "arguments": {}}, data)
            self.assertEqual(projected["data"], data["data"])
            self.assertEqual(projected["next_reads"], [{**item, "tool": mapping.NAMES[name]}])
            self.assertEqual(data, before)
        page = mapping.present({"tool": "codex_read_requests", "arguments": {}},
                               {"ok": True, "detail_tool": "codex_requests", "next_offset": None})
        self.assertEqual(page["detail_tool"], "codex_read_requests")

    @unittest.skipUnless(Draft202012Validator, "Independent Draft 2020-12 validator unavailable")
    def test_reproduce_bundles_and_bind_registered_diagnostic_controls(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, out = Path(tmp), Path(tmp) / "out"
            for profile in PROFILES:
                frames = asyncio.run(exchange(profile, PROTOCOL))
                arm = "repaired-" + profile
                write_arm(root / arm, *experiment(arm, *(v.decode() for v in frames)))
            report = generate(root, out)
            self.assertEqual(report["selected"], "repaired")
            self.assertFalse(report["release_eligible"] or report["routing_claim_verified"] or report["judge_requests"])
            self.assertEqual(len(report["arms"]), 27)
            for label in FACTORS:
                self.assertEqual(VARIANTS[label], {label})
            for label in AGAINST_E:
                self.assertEqual(len(VARIANTS[label] ^ VARIANTS["candidate"]), 1)
            for label in VARIANTS:
                row = report["arms"][label + "-full"]
                self.assertEqual(row["bm25"]["cases"], 62)
                for key in ("choices", "rejected_negative_choices", "rejected_unknown_fields"):
                    self.assertEqual(row["checks"][key], 71)
                if label != "repaired":
                    source = read(out / (label + "-full") / "source.json")
                    self.assertFalse(source["release_eligible"])
                    self.assertFalse(source.keys() & {"revision", "tree", "listing", "hello", "artifact_sha256"})
                    with self.assertRaises((KeyError, ValueError)):
                        check_manifest(source)
            self.assertEqual(report["arms"]["candidate-core"]["checks"]["choices"], 33)
            _load(out)
            bound = asyncio.run(study.evaluate(arms=["candidate-full", "candidate-core"], suite="development",
                                               bundle_dir=out, binding=True))
            for row in bound["surfaces"].values():
                self.assertEqual(row["execution"], "projected")
                self.assertFalse(row["formal_eligible"])
            self.assertEqual(len(bound["cases"]), len(gold.PILOT))
            for filename in ("candidate-full/tools-list.json", "candidate-core/instructions.txt",
                             "repaired-full/tools-list.json", "candidate-full/source.json"):
                path = out / filename
                before = path.read_bytes()
                path.write_bytes(canonical({**read(path), "release_eligible": True})
                                 if filename.endswith("source.json") else before + b" ")
                with self.assertRaises(ValueError):
                    _load(out)
                path.write_bytes(before)
        with self.assertRaisesRegex(ValueError, "Unpaired"):
            _delta({"paired_facts_sha256": "a"}, {"paired_facts_sha256": "b"})
