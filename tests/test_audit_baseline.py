"""Reconstruct the v0.3.0 evidence independently of the evolving wire fixtures."""

import hashlib
import json
import unittest
from pathlib import Path

from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.results import encoded_size
from scripts.routing.protocol import compact
from tests.test_tool_profiles import CORE_NAMES, FULL_NAMES, compare_profiles


BASELINE = Path(__file__).with_name("fixtures") / "audit-v0.3.0"


def shape(value):
    """Allow profile-specific wording, including inside nested schemas."""
    if isinstance(value, dict):
        return {k: shape(v) for k, v in value.items() if k != "description" or not isinstance(v, str)}
    if isinstance(value, list):
        return [shape(item) for item in value]
    return value


class AuditBaselineTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = (BASELINE / "tools-list-full.json").read_bytes()
        cls.full = json.loads(cls.raw)["tools"]
        cls.metrics = json.loads((BASELINE / "measurements.json").read_bytes())
        cls.findings = json.loads((BASELINE / "findings.json").read_bytes())
        cls.names = [tool["name"] for tool in cls.full]
        cls.core = [tool for tool in cls.full if tool["name"] in cls.metrics["core_names"]]

    def test_frozen_probe_observations_and_measurements(self):
        self.assertEqual(hashlib.sha256(compact(self.findings)).hexdigest(),
                         "e47e844e0ea99b16583aec4defc51e44c2edc2d49c7f73c9781a3b69f064e39a")
        self.assertEqual(hashlib.sha256(compact(self.metrics)).hexdigest(),
                         "7a0543f100c9746326fd81cdbcc334422095421af497293160d7309c97579991")

    def test_normalized_catalog_and_per_tool_sizes(self):
        self.assertEqual(self.metrics["revision"], "620a44e70ed50b1d7b6054f76a51e8fab21f5bc2")
        self.assertEqual(self.raw, compact({"tools": self.full}))
        self.assertEqual(hashlib.sha256(self.raw).hexdigest(),
                         "11a1b995521b8eac5595c592eca7c8bb47fe02f57638c063309b683b007e6322")
        self.assertEqual(self.metrics["tool_bytes"], {
            tool["name"]: {"normalized": len(compact(tool)), "production": encoded_size(tool)}
            for tool in self.full
        })
        for profile, tools in (("full", self.full), ("core", self.core)):
            with self.subTest(profile=profile):
                measured = self.metrics["profiles"][profile]
                catalog = compact({"tools": tools})
                self.assertEqual(len(tools), measured["tools"])
                self.assertEqual(len(catalog), measured["catalog_bytes"])
                self.assertEqual(hashlib.sha256(catalog).hexdigest(), measured["catalog_sha256"])

    def test_complete_modern_results_include_the_original_metadata(self):
        for profile, tools, size in (("full", self.full, 53596), ("core", self.core, 27551)):
            with self.subTest(profile=profile):
                result = {"tools": tools, **self.metrics["modern_result_fields"]}
                frame = {"jsonrpc": "2.0", "id": "tools", "result": result}
                measured = self.metrics["profiles"][profile]
                modern = measured["revisions"]["2026-07-28"]
                self.assertEqual(encoded_size(result), size)
                self.assertEqual(modern["result_bytes"], size)
                self.assertEqual(modern["stdio_frame_bytes"], encoded_size(frame) + 1)
                self.assertEqual(measured["headroom_bytes"], self.metrics["modern_project_cap"] - size)

    def test_displayed_scores_cover_every_tool_without_recalculation(self):
        panels = json.loads((BASELINE / "panels.json").read_bytes())
        self.assertEqual(panels["schema_version_observed"], self.metrics["tag"])
        self.assertEqual((panels["profile"], panels["protocol"]), ("full", "2025-11-25"))
        self.assertEqual(panels["scored_at_as_displayed"], "2026-11-29 05:25")
        for field in ("scored_commit", "timezone", "named_flags"):
            self.assertIsNone(panels[field])
        self.assertEqual((panels["overall_grade"], panels["overall_score"]), ("C", 2.9))
        self.assertEqual(panels["server_dimensions"],
                         {"Disambiguation": 2, "Naming Consistency": 3, "Tool Count": 2, "Completeness": 4})
        scores = panels["tools"]
        self.assertEqual(len(scores), 34)
        self.assertCountEqual(scores, self.names)
        for name, tool in scores.items():
            with self.subTest(name=name):
                self.assertEqual(set(tool["dimensions"]),
                                 {"Behavior", "Conciseness", "Completeness", "Parameters", "Purpose", "Usage Guidelines"})
        # Preserve the displayed grades, decimal scores and 204 integer values from the CSV.
        self.assertEqual(hashlib.sha256(compact(scores)).hexdigest(),
                         "8747399f7a324ebd797b64a49d66344e508c68126a60c309ba4ab56158fcefbd")

    def test_findings_and_oracle_cover_the_recorded_cases(self):
        self.assertEqual(set(self.findings), {str(i) for i in range(1, 16)})
        oracle = self.metrics["oracle"]
        self.assertTrue(oracle["scripted"])
        self.assertFalse(oracle["model_evidence"])
        count = self.findings["9"]["observed"]["case_count"]
        self.assertEqual(oracle["trials"], 3 * count)
        for arm in ("B", "C", "D"):
            self.assertEqual(oracle[arm]["completed"] + oracle[arm]["correct_refusal"], count)
        for profile, size in self.findings["10"]["observed"]["result_bytes"].items():
            self.assertEqual(size, self.metrics["profiles"][profile]["revisions"]["2026-07-28"]["result_bytes"])

    def test_current_profiles_preserve_names_and_share_argument_and_result_shapes(self):
        for revision in MCP_VERSIONS:
            with self.subTest(revision=revision):
                full = catalog_for(revision, "v0.4-full")
                core = catalog_for(revision, "v0.4-core")
                self.assertCountEqual([t["name"] for t in full], self.names)
                self.assertCountEqual([t["name"] for t in core], self.metrics["core_names"])
                by_name = {t["name"]: t for t in full}
                for tool in core:
                    self.assertEqual(shape(tool), shape(by_name[tool["name"]]))

                current = catalog_for(revision, "full")
                current_core = catalog_for(revision, "core")
                self.assertEqual(tuple(t["name"] for t in current), FULL_NAMES)
                self.assertCountEqual([t["name"] for t in current_core], CORE_NAMES)
                compare_profiles(self, current, current_core)
