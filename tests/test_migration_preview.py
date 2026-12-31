"""Offline release-selector coverage and negative controls for the client preview."""

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from scripts import migration_preview as migration
from tests.contract_clients import route
from tests.history import ToolProfile as Historical, frontend_call as historical_call


class MigrationManifestTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(migration.MANIFEST.read_bytes())
        cls.rows = cls.data["routes"]

    def test_checked_file_is_generated_and_both_releases_are_complete(self):
        generated = migration.encoded(migration.manifest())
        self.assertEqual(generated, migration.MANIFEST.read_text(encoding="utf-8"))
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(migration.main(["--check"]), 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["manifest_sha256"], hashlib.sha256(generated.encode()).hexdigest())
        self.assertEqual(report["grants"], [])
        self.assertEqual(report["choices"], {"0.4.0": {"full": 71, "core": 31}, "0.5.0": {"full": 71, "core": 33}})
        for version, profiles in report["choices"].items():
            for profile, count in profiles.items():
                with self.subTest(version=version, profile=profile):
                    archived = migration.FIXTURES / f"audit-v{version}" / f"tools-list-{profile}.json"
                    names = {tool["name"] for tool in json.loads(archived.read_bytes())["tools"]}
                    items = [(s["name"], tuple(s["selector"].items())) for r in self.rows
                             for s in migration.sources(r, version == "0.4.0") if profile in s["profiles"]]
                    self.assertEqual({name for name, _ in items}, names)
                    self.assertEqual((len(items), len(set(items))), (count, count))

    def test_every_public_choice_and_old_broker_identity_is_present(self):
        for profile in ToolProfile:
            tools = catalog_for("2025-11-25", profile)
            expected = {(t["name"], value) for t in tools for value in profile.operations[t["name"]].choices}
            actual = set()
            for row in self.rows:
                target, original = row["to"], row["from_0.5.0"]
                if profile not in target["profiles"]:
                    continue
                name = target["name"]
                op = profile.operations[name]
                value = target["selector"].get(op.field)
                actual.add((name, value))
                with self.subTest(profile=profile, name=name, value=value):
                    self.assertEqual((name, target["selector"]), (original["name"], original["selector"]))
                    self.assertEqual((original["old_default"], target["selector_default"]), (op.default, op.default))
                    self.assertFalse(target["selector"].keys() & target["defaults"].keys())
                    choice = op.choices[value]
                    self.assertEqual(row["effect"], choice.effect)
                    self.assertEqual("operation_id" in row["response_ids"], choice.keyed)
                    self.assertEqual(row["identity"], op.identity if op.identity in op.allowed(choice) else None)
                    self.assertIn("cursor", row)
                    self.assertIn("confirmation", row)
                    broker, args = frontend_call(name, choice.example, profile)
                    self.assertEqual(broker, row["operation"]["name"])
                    for key, selected in row["operation"]["selector"].items():
                        self.assertEqual(args[key], selected)
                    for old in row["from_0.4.0"]:
                        selector = next(iter(old["selector"].values()), None)
                        self.assertEqual(route(Historical(profile), old["name"], selector), (name, value))
                        self.assertEqual(old["name"], broker)
                        self.assertLessEqual(set(old["profiles"]), set(target["profiles"]))
            self.assertEqual(actual, expected)

    def test_replay_identity_confirmation_defaults_and_page_units(self):
        rows = {(r["to"]["name"], next(iter(r["to"]["selector"].values()), None)): r for r in self.rows}
        for name, choice, expected in (
            ("delete", None, "confirm_thread_id"), ("import", None, "confirm_stopped"),
            ("revert", None, "confirm_history_only"), ("respond", None, "proposal_hash"),
            ("send", "steer", "expected_turn_id"), ("settings", "current", "expected_turn_id"),
            ("goal", "set", "user_requested"), ("worktrees", "create", "plan_id"),
        ):
            self.assertIn(expected, rows["codex_" + name, choice]["confirmation"])
        self.assertEqual(rows["codex_send", "delegate"]["operation"]["name"], "codex_delegate")
        self.assertEqual(rows["codex_send", "steer"]["from_0.5.0"]["old_default"], "follow_up")
        self.assertIs(rows["codex_subagents", False]["from_0.5.0"]["old_default"], True)
        self.assertEqual(rows["codex_start", None]["to"]["defaults"]["access"], "write")
        self.assertEqual(rows["codex_requests", "details"]["from_0.4.0"][0]["old_default"],
                         {"offset_present": "details", "offset_absent": "prompt"})
        self.assertIn("characters", rows["codex_requests", "details"]["cursor"])
        self.assertIn("bytes", rows["codex_evidence", "artifact"]["cursor"])
        self.assertIn("records", rows["codex_evidence", "result"]["cursor"])
        self.assertIn("tasks_next_cursor", rows["codex_events", "outcome"]["cursor"])
        self.assertIn("next_event_offset", rows["codex_events", "default"]["cursor"])
        self.assertIn("result.result_id", rows["codex_evidence", "result"]["response_ids"])
        self.assertIn("data[].logical_turn_id", rows["codex_history", "turns"]["response_ids"])

    def test_get_identifier_paths_follow_the_selected_response_projection(self):
        paths = {row["to"]["selector"]["view"]: row["response_ids"] for row in self.rows
                 if row["to"]["name"] == "codex_get"}
        self.assertEqual(paths, {
            "default": ["id", "thread_id", "turn_id"],
            "compact": ["id", "thread_id", "turn_id"],
            "reconciliation": ["id", "reconciliation.thread_id", "reconciliation.turn_id",
                               "reconciliation.operations[].operation_id"],
            "permissions": ["id", "decision_receipts[].receipt_id", "decision_receipts[].request_id"],
        })

    def test_ignored_queue_list_default_is_removed_only_for_an_identical_legacy_add(self):
        args = {"task_id": "T", "operation_id": "K", "action": "add", "prompt": "Inspect", "limit": 50}
        prior = historical_call("codex_queue", args, Historical.V04_FULL)
        self.assertEqual(prior, ("codex_queue", {"task_id": "T", "request_id": "K",
                                                 "action": "add", "prompt": "Inspect"}))
        current = {k: v for k, v in args.items() if k != "limit"}
        self.assertEqual(frontend_call("codex_queue", current, ToolProfile.FULL), prior)
        with self.assertRaises(BridgeError):
            frontend_call("codex_queue", args, ToolProfile.FULL)
        with self.assertRaises(BridgeError):
            historical_call("codex_queue", {**args, "limit": 49}, Historical.V04_FULL)
        self.assertIn("limit=50 on codex_queue action=add", self.data["identity"])


class MigrationPreviewTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(migration.MANIFEST.read_bytes())

    def preview(self, *entries, version="0.5.0", profile="full"):
        config = {"version": version, "profile": profile, "allowlist": list(entries)}
        before = json.dumps(config)
        result = migration.preview(config, self.data)
        self.assertEqual(json.dumps(config), before)
        self.assertEqual(result["status"], "preview")
        self.assertEqual(result["grants"], [])
        self.assertTrue(result["requires_review"])
        self.assertEqual(result["from_profile"], profile)
        self.assertEqual(result["to_profile"], profile.removeprefix("v0.4-"))
        return result

    def test_archived_grants_do_not_expand_by_name_or_by_union(self):
        for options in ({"version": "0.4.0"}, {"profile": "v0.4-full"}):
            for name, broader in (("codex_archive", {"action": "rename"}), ("codex_rename", {"action": "archive"}),
                                  ("codex_delegate", {"mode": "steer"}), ("codex_send", {"mode": "delegate"}),
                                  ("codex_list", {"source": "native"}), ("codex_diff", {"view": "result"}),
                                  ("codex_models", {"kind": "skills"}), ("codex_plans", {"action": "validate"})):
                with self.subTest(options=options, name=name):
                    result = self.preview(name, **options)
                    self.assertTrue(result["requires_reauthorization"])
                    self.assertTrue(any(broader in entry["additional_selectors_by_name"] for entry in result["changes"]))
            combined = self.preview("codex_send", "codex_delegate", **options)
            self.assertTrue(all(row["requires_reauthorization"] for row in combined["changes"]))
            archive = self.preview("codex_archive", **options)
            self.assertEqual([r["to"] for r in archive["changes"]],
                             [{"name": "codex_organize", "selector": {"action": action}} for action in ("archive", "restore")])

    def test_legacy_import_requires_reauthorization_even_without_a_new_sibling_selector(self):
        for options in ({"version": "0.4.0", "profile": "full"}, {"version": "0.5.0", "profile": "v0.4-full"}):
            for entry in ("codex_sessions", {"name": "codex_sessions", "selector": {"action": "import"}}):
                with self.subTest(options=options, entry=entry):
                    result = self.preview(entry, **options)
                    self.assertTrue(result["requires_reauthorization"])
                    imported, = (r for r in result["changes"] if r["to"]["name"] == "codex_import")
                    self.assertEqual(imported["additional_selectors_by_name"], [])
                    self.assertTrue(imported["requires_reauthorization"])
                    for field in ("access", "approval_mode", "approve_for_me", "persist"):
                        self.assertIn(field, imported["scope_review"])
        unchanged = self.preview("codex_import", version="0.5.0", profile="full")
        self.assertFalse(unchanged["requires_reauthorization"])
        self.assertFalse(unchanged["changes"][0]["requires_reauthorization"])
        self.assertIsNone(unchanged["changes"][0]["scope_review"])

    def test_v050_model_provider_scope_requires_review_by_name_and_selector(self):
        models = {"name": "codex_options", "selector": {"kind": "models"}}
        for profile in ("full", "core"):
            for entry in ("codex_options", models):
                with self.subTest(profile=profile, entry=entry):
                    result = self.preview(entry, profile=profile)
                    self.assertTrue(result["requires_reauthorization"])
                    row, = (r for r in result["changes"] if r["from"] == models)
                    self.assertEqual(row["to"], models)
                    self.assertTrue(row["requires_reauthorization"])
                    self.assertIsInstance(row["scope_review"], str)
                    for term in ("task_id", "provider", "broker default", "reauthorize", "omit"):
                        self.assertIn(term, row["scope_review"])
                    extras = [{"kind": "skills"}, {"kind": "capabilities"}] if entry == models else []
                    self.assertCountEqual(row["additional_selectors_by_name"], extras)

    def test_v050_other_options_retain_their_scopes(self):
        for profile in ("full", "core"):
            named = self.preview("codex_options", profile=profile)
            for kind in ("skills", "capabilities"):
                with self.subTest(profile=profile, kind=kind):
                    entry = {"name": "codex_options", "selector": {"kind": kind}}
                    row, = (r for r in named["changes"] if r["from"] == entry)
                    self.assertIsNone(row["scope_review"])
                    self.assertFalse(row["requires_reauthorization"])
                    narrow, = self.preview(entry, profile=profile)["changes"]
                    self.assertIsNone(narrow["scope_review"])
                    self.assertIn({"kind": "models"}, narrow["additional_selectors_by_name"])
                    self.assertTrue(narrow["requires_reauthorization"])

    def test_explicit_false_and_omitted_selectors_are_distinct_and_core_stays_core(self):
        cached = self.preview({"name": "codex_subagents", "selector": {"refresh": False}}, profile="core")
        row, = cached["changes"]
        self.assertEqual(row["effect"], "read")
        self.assertTrue(cached["requires_reauthorization"])
        self.assertEqual(row["additional_selectors_by_name"], [{"refresh": True}])
        self.assertFalse(self.preview("codex_send", profile="core")["requires_reauthorization"])
        for profile in ("core", "v0.4-core"):
            bridge = self.preview("codex_list", profile=profile)
            self.assertFalse(bridge["requires_reauthorization"])
            self.assertNotIn("native", json.dumps(bridge["changes"]))
        old = self.preview("codex_list", version="0.4.0", profile="core")
        self.assertEqual([c["to"]["selector"] for c in old["changes"]],
                         [{"source": "bridge", "view": "default"}, {"source": "bridge", "view": "compact"}])
        self.assertEqual(self.preview()["changes"], [])

    def test_unsupported_versions_profiles_grants_and_overlaps_fail_closed(self):
        bad = [
            {"version": "0.6.0"}, {"profile": "v0.4-core", "version": "0.4.0"},
            {"profile": "CORE"}, {"profile": []}, {"version": []}, {"grants": []},
            {"allowlist": "*"}, {"allowlist": ["*"]}, {"allowlist": ["codex_delete"]},
            {"allowlist": ["codex_delegate"]}, {"allowlist": ["codex_send", "codex_send"]},
            {"allowlist": ["codex_send", {"name": "codex_send", "selector": {"mode": "steer"}}]},
            {"allowlist": [{"name": "codex_list", "selector": {"source": "native"}}]},
            {"allowlist": [{"name": "codex_send", "selector": {"mode": "auto"}}]},
            {"allowlist": [{"name": "codex_subagents", "selector": {"refresh": 1}}]},
            {"allowlist": [{"name": "codex_send", "selector": {}}]},
            {"allowlist": [{"name": "codex_respond", "response": {"decision": "accept"}}]},
        ]
        for change in bad:
            with self.subTest(change=change), self.assertRaises(ValueError):
                migration.preview({"version": "0.5.0", "profile": "core", "allowlist": [], **change}, self.data)

    def test_preview_is_read_only_rejects_tampering_and_sanitizes_errors(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = directory / "client.json"
        config.write_bytes(b'{"version":"0.5.0","profile":"core","allowlist":["codex_send"]}')
        for stale in (False, True):
            manifest = directory / "manifest.json"
            manifest.write_bytes(migration.MANIFEST.read_bytes() + (b" " if stale else b""))
            before = {file: file.read_bytes() for file in directory.iterdir()}
            with (patch.object(migration, "MANIFEST", manifest), redirect_stdout(io.StringIO()) as output,
                  redirect_stderr(io.StringIO()) as errors):
                self.assertEqual(migration.main(["--config", str(config)]), int(stale))
            self.assertEqual(before, {file: file.read_bytes() for file in directory.iterdir()})
            report = json.loads(errors.getvalue() if stale else output.getvalue())
            self.assertEqual(report["status"], "failed" if stale else "preview")
            self.assertEqual(report["grants"], [])
        for raw in (b'{"version":"0.5.0","profile":"core","allowlist":[],"allowlist":["secret"]}',
                    b'{"version":"0.5.0","profile":"core","allowlist":["secret"]}', b'secret', b' ' * 65537):
            config.write_bytes(raw)
            with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(migration.main(["--config", str(config)]), 1)
            self.assertEqual(out.getvalue(), "")
            self.assertNotIn("secret", errors.getvalue())
            self.assertNotIn(str(config), errors.getvalue())
            self.assertEqual(json.loads(errors.getvalue())["grants"], [])
