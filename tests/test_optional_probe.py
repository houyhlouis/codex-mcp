"""Check the recorded evaluation and the bridge's capability boundary offline."""

import asyncio
import json
import tomllib
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp.contract import NATIVE_METHODS, native_supports


class OptionalEvidenceTest(unittest.TestCase):
    def test_disposable_probe_homes_use_file_storage_without_updates_or_login(self):
        from tests import optional_probe, session_probe

        class ConfigurationInspected(Exception):
            pass

        def inspect(*args, codex_home, **kwargs):
            home = Path(codex_home)
            config = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            self.assertFalse((home / "auth.json").exists())
            self.assertEqual(config["cli_auth_credentials_store"], "file")
            self.assertEqual(config["mcp_oauth_credentials_store"], "file")
            self.assertIs(config["check_for_update_on_startup"], False)
            self.assertEqual(config["model_provider"], "offline")
            self.assertIs(config["model_providers"]["offline"]["requires_openai_auth"], False)
            raise ConfigurationInspected

        # Stop both probes after reading the files they actually wrote and
        # before attempting to spawn any binary or inspect a schema bundle.
        for probe, args in ((session_probe, ()), (optional_probe, (None,))):
            with (self.subTest(probe=probe.__name__), patch.object(probe, "Store"),
                  patch.object(probe, "Config", side_effect=inspect),
                  self.assertRaises(ConfigurationInspected)):
                asyncio.run(probe.run(Path(__file__).resolve(), *args))

    def test_observations_cover_both_reviewed_bundles_without_enabling_the_candidates(self):
        fixtures = Path(__file__).with_name("fixtures")
        record = json.loads((fixtures / "native-optional-evaluation.json").read_text(encoding="utf-8"))
        pins = json.loads((fixtures / "native-schema-hashes.json").read_text(encoding="utf-8"))
        self.assertEqual(record["format"], 1)
        self.assertEqual(sorted(run["version"] for run in record["runs"]), sorted(pins))
        self.assertEqual(set(record["deferred"]), {"thread/unsubscribe", "thread/search", "thread/prepareApprovedPlan",
                                                  "disabledPluginIds", "account/usage/read"})
        for run in record["runs"]:
            version, schema = run["version"], run["schema"]
            with self.subTest(version=version):
                backend = SimpleNamespace(version=version)
                self.assertEqual(schema["schema_sha256"], pins[version])
                self.assertRegex(run["binary_sha256"], r"^[a-f0-9]{64}$")
                self.assertTrue(set(schema["search_params"]).isdisjoint({"cwd", "projectId"}))
                self.assertEqual(schema["unsubscribe_params"], ["threadId"])
                self.assertTrue(schema["account_usage"])
                self.assertEqual(set(schema["usage_fields"]), {"summary", "dailyUsageBuckets", "threadUsage"})
                self.assertEqual(schema["search_partial"], "thread/search/stream" in schema["search_methods"])
                self.assertEqual(schema["prepare_approved_plan"], run["plan"] is not None)
                self.assertTrue(run["plugins"]["saved_on_resume"])
                self.assertTrue(run["unsubscribe"]["history_recovered"])
                for trial in ("early", "quiet"):
                    self.assertTrue(run["unsubscribe"][trial]["verified_identity"])
                self.assertTrue(run["search"]["matched_null_name"])
                self.assertNotIn("other", run["search"]["title"])
                for method in {"thread/search", "thread/search/stream"} & set(schema["search_methods"]):
                    self.assertTrue(run["search"][method]["other_project_snippet"])
                self.assertTrue(set(NATIVE_METHODS).isdisjoint({
                    "thread/unsubscribe", "thread/prepareApprovedPlan", "account/usage/read", *schema["search_methods"]}))
                for method, field in (("thread/list", "searchTerm"), ("thread/settings/update", "disabledPluginIds"),
                                      ("turn/start", "disabledPluginIds")):
                    self.assertFalse(native_supports(backend, method, field))
