"""Shared selector declarations and their public project and review behavior."""

import json
import unittest

from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.operation_contracts import effective_hints
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import SELECTORS, arguments, dispatch
from tests.test_mcp_errors import call
from tests.test_service import ServiceHarness


class SelectorRulesTest(unittest.TestCase):
    def test_catalog_choices_defaults_and_conservative_annotations(self):
        for version in MCP_VERSIONS:
            for profile in ("core", "full"):
                catalog = {tool["name"]: tool for tool in catalog_for(version, profile)}
                self.assertEqual("codex_review" in catalog, profile == "full")
                for name in ("codex_projects", "codex_review"):
                    if name == "codex_review" and profile == "core":
                        continue
                    with self.subTest(version=version, profile=profile, name=name):
                        rule = SELECTORS[name]
                        schema = catalog[name]["inputSchema"]
                        props = schema["properties"]
                        self.assertEqual(props[rule.field]["enum"], list(rule.choices))
                        self.assertEqual(props[rule.field]["default"], rule.default)
                        fields = set().union(*(choice.fields for choice in rule.choices.values()))
                        keys = {"operation_id"} if name == "codex_review" else set()
                        self.assertEqual(fields, rule.properties.keys() - set(rule.common) - {rule.field} - keys)
                        self.assertEqual(set(props), fields | set(rule.common) | {rule.field} | keys)
                        self.assertNotIn("request_id", props)
                        self.assertTrue(all(c.keyed == bool(keys) for c in rule.choices.values()))
                        hints = effective_hints(catalog[name].get("annotations"))
                        self.assertEqual(hints, {"readOnlyHint": False, "destructiveHint": name == "codex_review",
                                                 "idempotentHint": False, "openWorldHint": True})

    def test_project_defaults_apply_only_to_list_and_keys_are_never_accepted(self):
        self.assertEqual(arguments("codex_projects", {}), {"action": "list", "offset": 0, "limit": 100})
        for action in ("list", "select", "create"):
            args = {"action": action}
            if action == "list":
                with self.assertRaisesRegex(BridgeError, "argument path does not apply"):
                    arguments("codex_projects", {**args, "path": "/unused"})
            else:
                with self.assertRaisesRegex(BridgeError, "argument path is required"):
                    arguments("codex_projects", args)
                args["path"] = "/example"
                self.assertEqual(arguments("codex_projects", {**args, "offset": 0, "limit": 100}), args)
                for field, value in (("offset", 1), ("limit", 2)):
                    with self.assertRaisesRegex(BridgeError, f"argument {field} does not apply"):
                        arguments("codex_projects", {**args, field: value})
            for key in ("request_id", "operation_id", "pending_request_id"):
                with self.subTest(action=action, key=key), self.assertRaisesRegex(BridgeError, f"unknown field {key}"):
                    arguments("codex_projects", {**args, key: "unused"})

    def test_review_keys_normalize_before_receipt_lookup_even_with_a_mismatched_target(self):
        args = {"task_id": "T1", "commit": "a" * 40}
        for alias in ({"request_id": "K"}, {"operation_id": "K"}, {"request_id": "K", "operation_id": "K"}):
            self.assertEqual(arguments("codex_review", {**args, **alias}),
                             {**args, "request_id": "K", "target": "uncommittedChanges"})
        for invalid in ({}, {"pending_request_id": "K"}, {"request_id": "K", "operation_id": "different"}):
            with self.subTest(invalid=invalid), self.assertRaises(BridgeError) as caught:
                arguments("codex_review", {**args, **invalid})
            self.assertEqual(caught.exception.code, "invalid_arguments")


class SelectorDispatchTest(ServiceHarness):
    async def test_project_registration_and_pages_match_on_both_profiles_and_every_revision(self):
        existing = self.root / "existing"
        existing.mkdir()
        created = self.root / "created"

        async def exchange(config, method, *, name, args):
            self.assertEqual((method, name), ("tool", "codex_projects"))
            return await dispatch(self.service, name, args)

        async def project(version, profile, **args):
            frame, starts, calls = await call(version, {"name": "codex_projects", "arguments": args},
                                              profile=profile, exchange=exchange)
            self.assertEqual((starts, calls), (1, 1))
            value = json.loads(frame["result"]["content"][0]["text"])
            self.assertTrue(value["ok"])
            self.assertNotIn("operation_id", value)
            self.assertNotIn("request_id_kind", value)
            return value

        saved = {}
        for version in MCP_VERSIONS:
            for profile in ("core", "full"):
                with self.subTest(version=version, profile=profile):
                    for action, path in (("select", existing), ("create", created)):
                        args = {"action": action, "path": str(path)}
                        if action not in saved:
                            saved[action] = await project(version, profile, **args)
                        # Explicit list fields are inapplicable even at their
                        # literal defaults. Repeating just the selection or
                        # creation remains a deterministic keyless action.
                        invalid = {"name": "codex_projects", "arguments": {**args, "offset": 0, "limit": 100}}
                        frame, starts, calls = await call(version, invalid, profile=profile, exchange=exchange)
                        self.assertEqual((starts, calls), (0, 0))
                        error = (frame["error"]["data"] if "error" in frame
                                 else json.loads(frame["result"]["content"][0]["text"]))
                        self.assertEqual(error["error"]["code"], "invalid_arguments")
                        result = await project(version, profile, **args)
                        self.assertEqual(result, saved[action])
                        self.assertEqual((result["path"], result["project_id"]), (str(path), result["id"]))
                    page = await project(version, profile, limit=1)
                    self.assertEqual(page["next_offset"], 1)
                    rest = await project(version, profile, action="list", offset=page["next_offset"], limit=1)
                    self.assertIsNone(rest["next_offset"])
                    self.assertCountEqual([p["id"] for p in page["projects"] + rest["projects"]],
                                          [p["id"] for p in saved.values()])
        self.assertTrue(created.is_dir())
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM operations").fetchone()[0], 0)

    async def test_missing_review_field_takes_precedence_over_a_different_target_field(self):
        changes = self.store.db.total_changes
        for target, extra, message in (("baseBranch", "commit", "Base branch is required"),
                                       ("commit", "instructions", "Commit is required"),
                                       ("custom", "branch", "Review instructions are required")):
            with self.subTest(target=target), self.assertRaises(BridgeError) as caught:
                await dispatch(self.service, "codex_review", {"task_id": "T", "request_id": "K",
                                                             "target": target, extra: "unused"})
            self.assertEqual((caught.exception.code, str(caught.exception)), ("invalid_arguments", message))
            self.assertEqual(caught.exception.ids, {"task_id": "T", "operation_id": "K"})
        self.assertEqual(self.store.db.total_changes, changes)
