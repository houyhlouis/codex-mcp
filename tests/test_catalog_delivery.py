"""One complete tools/list frame per profile, including modern server metadata."""

import copy
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import mcp, mcp_modern, tools
from codex_local_mcp.contract import (MCP_LEGACY_CATALOG_BUDGET, MCP_MODERN_CATALOG_BUDGET,
                                      MCP_MODERN_VERSION, MCP_VERSIONS)
from codex_local_mcp.mcp import MCP
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from tests.mcp_wire import CATALOG_FIXTURE
from tests.test_audit_baseline import shape
from tests.test_tool_profiles import CORE_NAMES

FIXTURES = Path(__file__).with_name("fixtures")


def compact(value):
    # Independent of both the production writer and its budget calculation.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def listing(profile, version, *, raw=False):
    adapter, output = MCP(None, profile), io.BytesIO()
    params = {}
    if version == MCP_MODERN_VERSION:
        params["_meta"] = {mcp_modern.META_VERSION: version, mcp_modern.META_CAPABILITIES: {}}
    else:
        adapter.version, adapter.ready = version, True
    with patch("codex_local_mcp.mcp.sys.stdout", SimpleNamespace(buffer=output)):
        await adapter.handle({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": params})
    frame, = output.getvalue().splitlines(keepends=True)
    return json.loads(frame), frame if raw else len(frame)


class CatalogDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_complete_frame_preserves_frozen_shapes_except_optional_review_mode(self):
        # The immutable audit references this test by name. Stage 5 replaces
        # the descriptor format, retaining the earlier operations and fields.
        pinned = json.loads((FIXTURES / CATALOG_FIXTURE).read_bytes())["tools"]
        for profile in ("full", "core"):
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    frame, raw = await listing(profile, version, raw=True)
                    result = frame["result"]
                    self.assertEqual(raw, compact(frame) + b"\n")
                    self.assertLessEqual(len(raw), 64 * 1024)
                    self.assertEqual(frame, {"jsonrpc": "2.0", "id": "tools", "result": result})
                    self.assertNotIn("nextCursor", result)
                    self.assertEqual(result["tools"], catalog_for(version, profile))
                    if version == MCP_MODERN_VERSION:
                        self.assertIn(mcp_modern.META_SERVER, result["_meta"])
                        self.assertEqual(result["resultType"], "complete")
                        self.assertGreaterEqual(MCP_MODERN_CATALOG_BUDGET - len(compact(result)), 400)
                    else:
                        self.assertLessEqual(len(compact(result)), 40000 if version < "2025-06-18" else 54000)
                    expected = [t for t in pinned if profile == "full" or t["name"] in CORE_NAMES]
                    if version < "2025-06-18":
                        expected = [{k: v for k, v in t.items() if k != "outputSchema"} for t in expected]
                    self.assertEqual(shape(result["tools"]), shape(expected))
                    for tool in result["tools"]:
                        for name, field in tool["inputSchema"]["properties"].items():
                            if "description" in field:
                                self.assertEqual(field["description"], field["description"].strip())
                                self.assertTrue(field["description"], (tool["name"], name))

    def test_canonical_descriptors_keep_release_selectors_fields_and_applicable_defaults(self):
        released = json.loads((FIXTURES / "audit-v0.4.0" / "tools-list-full.json").read_bytes())["tools"]
        additions = {"codex_list": {"cursor"}, "codex_events": {"tasks_cursor"},
                     "codex_sessions": {"access", "approval_mode"}}
        self.assertEqual([tool["name"] for tool in released], [tool["name"] for tool in tools.TOOLS])
        for current, previous in zip(tools.TOOLS, released, strict=True):
            name = current["name"]
            schema, before = current["inputSchema"], previous["inputSchema"]
            with self.subTest(name=name):
                props = schema["properties"]
                self.assertEqual(set(props), set(before["properties"]) - {"request_id"} | additions.get(name, set()))
                self.assertIs(schema["additionalProperties"], False)
                self.assertLessEqual(set(before["required"]), set(schema.get("required", [])))
                for key, field in before["properties"].items():
                    if key == "request_id":
                        self.assertEqual(len({"operation_id", "pending_request_id"} & props.keys()), 1)
                        continue
                    current_field = props[key]
                    if "$ref" in current_field:
                        root, group, target = current_field["$ref"].split("/")
                        self.assertEqual(root, "#")
                        self.assertIn(group, ("$defs", "properties"))
                        definition = schema[group][target]
                        self.assertNotIn("$ref", definition)
                        if group == "properties":
                            self.assertIn(definition["type"], ("string", "integer"))
                            self.assertTrue(current_field["description"])
                        current_field = {**definition, **current_field}
                    if "enum" in field:
                        self.assertEqual(current_field["enum"], field["enum"], key)
                    if key in ("user_requested", "confirm_stopped"):
                        self.assertIs(field["default"], False)
                        self.assertIs(current_field["const"], True)
                    elif "default" in field:
                        self.assertEqual(current_field["default"], field["default"], key)
                if name in ("codex_list", "codex_events"):
                    key = "cursor" if name == "codex_list" else "tasks_cursor"
                    self.assertEqual((props[key]["minLength"], props[key]["maxLength"]), (1, 2048))
                if name == "codex_sessions":
                    self.assertEqual(props["access"]["enum"], ["read", "write"])
                    self.assertEqual(props["approval_mode"]["enum"], ["inherit", "ask", "approve_for_me"])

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
        self.assertEqual((MCP_LEGACY_CATALOG_BUDGET, MCP_MODERN_CATALOG_BUDGET), (40000, 54000))
        for profile in ("full", "core"):
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    frame, _ = await listing(profile, version)
                    padded = copy.deepcopy(frame["result"])
                    budget = 40000 if version < "2025-06-18" else 54000
                    extra = budget - len(compact(padded))
                    # Split UTF-8 cost from Python's character count.
                    padded["tools"][0]["description"] += "雪" + "x" * (extra - 3)
                    self.assertEqual(len(compact(padded)), budget)
                    module = mcp_modern if version == MCP_MODERN_VERSION else mcp
                    with patch.object(module, "catalog_for", return_value=padded["tools"]):
                        accepted, raw = await listing(profile, version, raw=True)
                        self.assertEqual(accepted["result"], padded)
                        self.assertEqual(raw, compact(accepted) + b"\n")
                        self.assertEqual(len(compact(accepted["result"])), budget)
                        padded["tools"][0]["description"] += "x"
                        self.assertEqual(len(compact(padded)), budget + 1)
                        rejected, raw = await listing(profile, version, raw=True)
                        self.assertNotIn("result", rejected)
                        self.assertNotIn(b'"nextCursor"', raw)
                        self.assertNotIn(b'"codex_start"', raw)
                        self.assertEqual(rejected["error"]["data"]["error"]["code"], "result_too_large")
                        # A refusal uses the ordinary JSON-RPC error encoding.
                        self.assertEqual(raw, json.dumps(rejected, ensure_ascii=False).encode() + b"\n")
