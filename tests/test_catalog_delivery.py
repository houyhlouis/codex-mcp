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
from tests.test_audit_baseline import BASELINE, shape
from tests.test_tool_profiles import CORE_NAMES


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
                    self.assertEqual(shape(result["tools"]), expected)
                    for tool in result["tools"]:
                        fields = tool["inputSchema"]["properties"]
                        for name, field in fields.items():
                            if "description" in field:
                                self.assertEqual(field["description"], field["description"].strip())
                                self.assertTrue(field["description"], (tool["name"], name))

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
