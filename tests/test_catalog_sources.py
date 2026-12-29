"""Published operations, fields and choices come from the same registry."""

import unittest

from codex_local_mcp import catalog_guidance, catalog_routes
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.operation_contracts import PUBLIC_OPERATIONS, effective_hints
from codex_local_mcp.profiles import ToolProfile, catalog_for


class CatalogSourcesTest(unittest.TestCase):
    def test_published_descriptions_match_their_effective_operations(self):
        for version in MCP_VERSIONS:
            for profile in ("core", "full"):
                catalog = catalog_for(version, profile)
                self.assertEqual([d["name"] for d in catalog],
                                 [name for name, op in PUBLIC_OPERATIONS.items() if profile in op.profiles])
                for descriptor in catalog:
                    name = descriptor["name"]
                    with self.subTest(version=version, profile=profile, name=name):
                        op = ToolProfile(profile).operations[name]
                        self.assertEqual(descriptor["description"], catalog_guidance.describe(name, profile))
                        self.assertEqual(descriptor["annotations"], op.annotations())
                        properties = descriptor["inputSchema"]["properties"]
                        self.assertEqual(properties.keys(), op.properties.keys())
                        for key, prop in properties.items():
                            self.assertEqual(prop.get("description"), catalog_guidance.parameter(name, key, profile))
                        self.assertNotIn("request_id", properties)

    def test_effects_are_explicit_even_when_the_default_selector_only_reads(self):
        # Keep this inventory independent of the registry effects. In particular
        # evidence can stop work at a budget limit and refresh can adopt a child.
        reads = {"status", "options", "list", "get", "events", "history", "requests"}
        additive = {"projects", "fork"}
        for profile in ("core", "full"):
            closed = {"events", "requests"} | ({"list"} if profile == "core" else set())
            for version in MCP_VERSIONS:
                for tool in catalog_for(version, profile):
                    name = tool["name"].removeprefix("codex_")
                    with self.subTest(profile=profile, version=version, tool=name):
                        hints = tool["annotations"]
                        self.assertIs(hints["readOnlyHint"], name in reads)
                        if name in reads:
                            # MCP ignores both write-specific hints on a read.
                            self.assertNotIn("destructiveHint", hints)
                            self.assertNotIn("idempotentHint", hints)
                        else:
                            self.assertIs(hints["destructiveHint"], name not in additive)
                            # Retrying an exact key cannot promise safe repetition
                            # with another one. Leave the conservative default.
                            self.assertIs(effective_hints(hints)["idempotentHint"], False)
                        # Only local-only choices may override open-world behavior.
                        self.assertIs(effective_hints(hints)["openWorldHint"], name not in closed)

    def test_unknown_or_unavailable_siblings_fail_at_generation(self):
        with self.assertRaises(KeyError):
            catalog_routes.tool_name("codex_typo")
        with self.assertRaises(ValueError):
            catalog_routes.tool_name("codex_delete", "core")
        with self.assertRaises(ValueError):
            catalog_routes.example("codex_queue", "list", profile="core")
