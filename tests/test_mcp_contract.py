import copy
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp.contract import MCP_LEGACY_VERSIONS as MCP_VERSIONS
from codex_local_mcp.results import catalog_bytes
from codex_local_mcp.tools import TOOLS, result_envelope
from tests.history import ToolProfile, catalog_for as tool_catalog
from tests.history.transport import MCP
from tests.mcp_wire import CATALOG_FIXTURE, capture_mcp_wire, message_shape, revision_fixture
from tests.test_catalog_delivery import catalog_limit

FIXTURES = Path(__file__).with_name("fixtures")


class LegacyMCPContractTest(unittest.IsolatedAsyncioTestCase):
    def test_catalog_stays_within_revision_budgets(self):
        for version in MCP_VERSIONS:
            budget = catalog_limit(version)
            with self.subTest(version=version):
                self.assertLessEqual(len(catalog_bytes({"tools": tool_catalog(version)})), budget)

    async def test_standard_handshake_and_catalog_frames_fit_64_kib(self):
        for version in MCP_VERSIONS:
            adapter, output = MCP(None), io.BytesIO()
            with patch("codex_local_mcp.mcp.sys.stdout", SimpleNamespace(buffer=output)):
                await adapter.handle({"jsonrpc": "2.0", "id": "initialize", "method": "initialize", "params": {
                    "protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "frame-test", "version": "1"}}})
                adapter.ready = True
                await adapter.handle({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": {}})
            frames = output.getvalue().splitlines(keepends=True)
            self.assertEqual(len(frames), 2)
            for frame in frames:
                self.assertLessEqual(len(frame), 64 * 1024, (version, len(frame)))
            self.assertEqual(json.loads(frames[1])["result"], {"tools": tool_catalog(version)})
            self.assertEqual(frames[1], catalog_bytes(json.loads(frames[1])) + b"\n")

    def check_transcript(self, fixture, profile=ToolProfile.FULL):
        version = fixture["protocol_version"]
        requests = {frame["message"]["id"]: frame["message"]["params"] for frame in fixture["messages"]
                    if frame["direction"] == "inbound" and frame["message"].get("method") == "tools/call"}
        self.assertEqual(requests["unsupported"], {"name": "codex_usage", "arguments": {}} if profile.legacy else
                         {"name": "codex_status", "arguments": {"view": "limits"}})
        self.assertEqual(requests["review"], {"name": "codex_review_request", "arguments": {"request_id": "fixture-request"}}
                         if profile.legacy else {"name": "codex_prompt_human", "arguments": {"pending_request_id": "fixture-request"}})
        responses = {frame["message"]["id"]: frame["message"] for frame in fixture["messages"]
                     if frame["direction"] == "outbound" and "result" in frame["message"]}
        self.assertEqual(responses["initialize"]["result"]["protocolVersion"], version)
        tools = responses["tools"]["result"]["tools"]
        if isinstance(tools, dict):
            expected = {"$fixture": CATALOG_FIXTURE}
            if version < "2025-06-18":
                expected["omit"] = ["outputSchema"]
            self.assertEqual(tools, expected)
            tools = json.loads((FIXTURES / CATALOG_FIXTURE).read_text(encoding="utf-8"))["tools"]
            if version < "2025-06-18":
                tools = [{k: v for k, v in t.items() if k != "outputSchema"} for t in tools]
        self.assertEqual(tools, tool_catalog(version, profile))
        self.assertTrue(tools)
        self.assertEqual(len({tool["name"] for tool in tools}), len(tools))
        self.assertTrue(all(tool["inputSchema"]["type"] == "object" for tool in tools))
        called = responses["call"]["result"]
        self.assertFalse(called["isError"])
        self.assertEqual(json.loads(called["content"][0]["text"]), result_envelope({"projects": [], "next_offset": None}))
        self.assertEqual("structuredContent" in called, version >= "2025-06-18")
        usage = [call for call in fixture["broker_calls"] if call["name"] == "codex_usage"]
        if profile is ToolProfile.V04_CORE:
            self.assertFalse(usage)
            hidden, = [f["message"]["error"] for f in fixture["messages"]
                       if f["direction"] == "outbound" and f["message"]["id"] == "unsupported"]
            self.assertEqual((hidden["code"], hidden["data"]["error"]["code"]), (-32602, "tool_not_in_profile"))
        else:
            self.assertEqual(usage, [{"method": "tool", "name": "codex_usage", "args": {}}])
            unsupported = responses["unsupported"]["result"]
            self.assertTrue(unsupported["isError"])
            error = json.loads(unsupported["content"][0]["text"])["error"]
            self.assertEqual(error["code"], "optional_native_capability_unavailable")
            self.assertEqual(error["method"], "account/rateLimits/read")
            self.assertEqual("structuredContent" in unsupported, version >= "2025-06-18")
        elicitation = fixture["client_capabilities"].get("elicitation")
        form = elicitation is not None and (elicitation == {} or "form" in elicitation)
        expected_form = version >= "2025-06-18" and form
        prompts = [frame["message"] for frame in fixture["messages"]
                   if frame["message"].get("method") == "elicitation/create"]
        self.assertEqual(len(prompts), int(expected_form))
        reviews = [call for call in fixture["broker_calls"] if call["method"] == "review"]
        review = responses["review"]["result"]
        body = json.loads(review["content"][0]["text"])
        self.assertFalse(review["isError"])
        self.assertEqual(body["pending_request_id"], "fixture-request")
        if version >= "2025-06-18":
            self.assertEqual(review["structuredContent"], body)
        if expected_form:
            self.assertEqual("mode" in prompts[0]["params"], version >= "2025-11-25")
            self.assertEqual(prompts[0]["params"].get("mode", "form"), "form")
            shown = json.loads(prompts[0]["params"]["message"].rsplit("\n", 1)[1])
            self.assertEqual((shown["id"], shown["revision"]), ("fixture-request", 1))
            self.assertEqual([call["args"] for call in reviews], [{"request_id": shown["id"],
                "response": {"decision": "decline"}, "review_source": "host_elicitation", "review_revision": shown["revision"]}])
            self.assertEqual(body["status"], "sent")
        else:
            self.assertFalse(reviews)
            self.assertEqual(body["status"], "pending")
            self.assertEqual(body["request"]["detail_tool"], "codex_review_request" if profile.legacy else "codex_requests")

    async def test_all_supported_revisions_match_recorded_real_adapter_shapes(self):
        for version in MCP_VERSIONS:
            with self.subTest(version=version):
                stored = json.loads((FIXTURES / f"mcp-{version}.json").read_text(encoding="utf-8"))
                current = await capture_mcp_wire(version)
                self.check_transcript(stored)
                self.check_transcript(current)
                self.assertEqual(message_shape(revision_fixture(current)), message_shape(stored))

    async def test_tool_catalog_matches_one_shared_fixture(self):
        stored = json.loads((FIXTURES / CATALOG_FIXTURE).read_text(encoding="utf-8"))
        self.assertEqual(stored["tools"], TOOLS,
                         "Regenerate all fixtures with scripts/check_protocol.py --update-fixtures")
        current = await capture_mcp_wire(MCP_VERSIONS[-1])
        result = next(frame["message"]["result"] for frame in current["messages"]
                      if frame["direction"] == "outbound" and frame["message"].get("id") == "tools")
        self.assertEqual(result, {"tools": stored["tools"]})

    async def test_catalog_changes_do_not_duplicate_revision_fixture_failures(self):
        changed = copy.deepcopy(TOOLS)
        changed[0]["inputSchema"]["properties"]["future_optional_page"] = {"type": "string"}
        stored = json.loads((FIXTURES / CATALOG_FIXTURE).read_text(encoding="utf-8"))
        self.assertNotEqual(stored["tools"], changed)
        for version in MCP_VERSIONS:
            with self.subTest(version=version):
                original = await capture_mcp_wire(version)
                with patch("codex_local_mcp.tools.TOOLS", changed):
                    updated = await capture_mcp_wire(version)
                self.assertEqual(revision_fixture(original), revision_fixture(updated))

    async def test_form_capability_and_revision_both_control_elicitation(self):
        for version in MCP_VERSIONS:
            for capabilities in ({}, {"elicitation": {}}, {"elicitation": {"form": {}}},
                                 {"elicitation": {"url": {}}}, {"elicitation": {"form": {}, "url": {}}}):
                for profile in ToolProfile:
                    with self.subTest(version=version, capabilities=capabilities, profile=profile):
                        self.check_transcript(await capture_mcp_wire(version, capabilities, profile=profile), profile)
