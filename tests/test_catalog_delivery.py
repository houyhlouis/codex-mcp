"""One complete tools/list frame per profile, including the modern server metadata."""

import copy
import io
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import mcp_modern, tools
from codex_local_mcp.contract import MCP_MODERN_CATALOG_BUDGET, MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp import MCP
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from tests.test_audit_baseline import BASELINE, shape
from tests.test_tool_profiles import CORE_NAMES


def release_tools(test, descriptors):
    """Reverse only the proven v0.5 changes before comparing archived bytes."""
    restored = copy.deepcopy(descriptors)
    for tool in restored:
        name, schema = tool["name"], tool["inputSchema"]
        props = schema["properties"]
        if name == "codex_list":
            test.assertEqual(tool["description"],
                "Find bridge task ids newest first (cursor or offset/limit). Inspect via codex_get.")
            tool["description"] = "Find bridge task ids newest first (offset/limit). Inspect via codex_get. See truncated_fields."
        if name == "codex_subagents":
            test.assertEqual(tool["description"], "Discover native descendants (refresh=true) or cached (refresh=false). "
                "Use cursor=nextCursor until null. For can_accept_direct_input=false use codex_delegate on parent.")
            tool["description"] = ("Discover native descendants (refresh=true, cursor=nextCursor until null). "
                "Page locally (refresh=false, offset=0 then next_offset until null). "
                "For can_accept_direct_input=false use codex_delegate on parent.")
        if name in ("codex_list", "codex_events"):
            listing = name == "codex_list"
            test.assertEqual(props.pop("cursor" if listing else "tasks_cursor"), {
                "type": "string", "description": "next_cursor" if listing else "Global tasks_next_cursor",
                "minLength": 1, "maxLength": 2048})
            if "outputSchema" in tool:
                success = tool["outputSchema"]["anyOf"][0]["properties"]
                test.assertEqual(success.pop("next_cursor" if listing else "tasks_next_cursor"),
                    {"anyOf": [{"type": "string"}, {"type": "null"}]})
        if name == "codex_sessions":
            test.assertEqual(schema.pop("anyOf"), [
                {"required": ["action"], "properties": {"action": {"const": "import"}}},
                {"properties": {"access": False, "approval_mode": False}},
            ])
            test.assertEqual(props.pop("access"), {"type": "string", "enum": ["read", "write"],
                "description": "Import only. New tasks default to write. Must match existing access."})
            test.assertEqual(props.pop("approval_mode"), {"type": "string",
                "enum": ["inherit", "ask", "approve_for_me"],
                "description": "Import only. New tasks inherit by default. Use ask for human review or "
                               "approve_for_me for native auto_review. Must match the registered preference."})
        for key, field in props.items():
            if "enum" not in field or (name, key) == ("codex_review_request", "mode"):
                continue
            # Every permitted value satisfies the removed bounds. The exact
            # enum, type, aliases and defaults still have to match the archive.
            test.assertEqual(field["type"], "string")
            test.assertNotIn("minLength", field)
            test.assertNotIn("maxLength", field)
            test.assertTrue(field["enum"])
            test.assertTrue(all(isinstance(s, str) and 1 <= len(s) <= 100000 for s in field["enum"]))
            field.update(minLength=1, maxLength=100000)
    return restored


async def listing(profile, version):
    adapter, output = MCP(None, profile), io.BytesIO()
    params = {}
    if version == MCP_MODERN_VERSION:
        params["_meta"] = {mcp_modern.META_VERSION: version, mcp_modern.META_CAPABILITIES: {}}
    else:
        adapter.version, adapter.ready = version, True
    with patch("codex_local_mcp.mcp.sys.stdout", SimpleNamespace(buffer=output)):
        await adapter.handle({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": params})
    frame, = output.getvalue().splitlines(keepends=True)
    return json.loads(frame), len(frame)


class CatalogDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_complete_frame_preserves_frozen_shapes_except_optional_review_mode(self):
        frozen = json.loads((BASELINE / "tools-list-full.json").read_bytes())["tools"]
        for profile in ("full", "core"):
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    frame, length = await listing(profile, version)
                    result = frame["result"]
                    self.assertEqual(length, tools.encoded_size(frame) + 1)
                    self.assertLessEqual(length, 64 * 1024)
                    self.assertNotIn("nextCursor", result)
                    self.assertEqual(result["tools"], catalog_for(version, profile))
                    if version == MCP_MODERN_VERSION:
                        self.assertIn(mcp_modern.META_SERVER, result["_meta"])
                        self.assertEqual(result["resultType"], "complete")
                        self.assertGreaterEqual(MCP_MODERN_CATALOG_BUDGET - tools.encoded_size(result), 400)
                    else:
                        self.assertLessEqual(tools.encoded_size(result), 40000 if version < "2025-06-18" else 54000)

                    expected = shape([t for t in frozen if profile == "full" or t["name"] in CORE_NAMES])
                    if version < "2025-06-18":
                        for tool in expected:
                            tool.pop("outputSchema")
                    review = next(t for t in expected if t["name"] == "codex_review_request")
                    review["inputSchema"]["properties"]["mode"] = {"type": "string", "enum": ["details", "prompt"]}
                    # Preserves every required field, allowed alias, default, annotation and output.
                    self.assertEqual(shape(release_tools(self, result["tools"])), expected)
                    for tool in result["tools"]:
                        fields = tool["inputSchema"]["properties"]
                        for name, field in fields.items():
                            if "description" in field:
                                self.assertEqual(field["description"], field["description"].strip())
                                self.assertTrue(field["description"], (tool["name"], name))

    def test_finite_enums_keep_all_values_and_explicit_length_constraints(self):
        for tool in tools.TOOLS:
            for name, prop in tool["inputSchema"]["properties"].items():
                if "enum" not in prop:
                    continue
                with self.subTest(name=tool["name"], field=name):
                    for value in prop["enum"]:
                        tools.validate(value, prop)
                    if "default" in prop:
                        self.assertIn(prop["default"], prop["enum"])
                    for invalid in ("", "unknown", "z" * 100001, True, None, [], {}):
                        with self.assertRaises(BridgeError):
                            tools.validate(invalid, prop)
        for choice in ("", "z" * 100001):
            with self.assertRaises(BridgeError):
                tools.validate(choice, tools.string(enum=[choice]))
        bounded = tools.string(enum=["a", "aa", "aaa"], minLength=2, maxLength=2)
        tools.validate("aa", bounded)
        for choice in ("a", "aaa"):
            with self.assertRaises(BridgeError):
                tools.validate(choice, bounded)

    async def test_both_profiles_fit_at_cap_and_refuse_the_next_byte_without_partial_listing(self):
        self.assertEqual(MCP_MODERN_CATALOG_BUDGET, 54000)
        for profile in ("full", "core"):
            with self.subTest(profile=profile):
                frame, _ = await listing(profile, MCP_MODERN_VERSION)
                padded = copy.deepcopy(frame["result"])
                extra = MCP_MODERN_CATALOG_BUDGET - tools.encoded_size(padded)
                padded["tools"][0]["description"] += "x" * extra
                with patch.object(mcp_modern, "catalog_for", return_value=padded["tools"]):
                    accepted, _ = await listing(profile, MCP_MODERN_VERSION)
                    self.assertEqual(accepted["result"], padded)
                    self.assertEqual(tools.encoded_size(accepted["result"]), MCP_MODERN_CATALOG_BUDGET)
                    padded["tools"][0]["description"] += "x"
                    rejected, _ = await listing(profile, MCP_MODERN_VERSION)
                    self.assertNotIn("result", rejected)
                    self.assertEqual(rejected["error"]["data"]["error"]["code"], "result_too_large")
