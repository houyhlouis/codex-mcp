"""Published operations, fields and choices come from the same registry."""

import unittest

from codex_local_mcp import catalog_guidance, catalog_routes
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.operation_contracts import DEFAULT_HINTS, PUBLIC_OPERATIONS, effective_hints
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
                        self.assertEqual(descriptor.get("annotations"), op.annotations())
                        resolved = effective_hints(descriptor.get("annotations"))
                        self.assertEqual("annotations" in descriptor, resolved != DEFAULT_HINTS)
                        properties = descriptor["inputSchema"]["properties"]
                        self.assertEqual(properties.keys(), op.properties.keys())
                        for key, prop in properties.items():
                            self.assertEqual(prop.get("description"), catalog_guidance.parameter(name, key, profile))
                        self.assertNotIn("request_id", properties)

    def test_unknown_or_unavailable_siblings_fail_at_generation(self):
        with self.assertRaises(KeyError):
            catalog_routes.tool_name("codex_typo")
        with self.assertRaises(ValueError):
            catalog_routes.tool_name("codex_delete", "core")
        with self.assertRaises(ValueError):
            catalog_routes.example("codex_queue", "list", profile="core")
