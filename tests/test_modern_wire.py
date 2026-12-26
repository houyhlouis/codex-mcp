import json
import unittest
from pathlib import Path

from codex_local_mcp import __version__
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_MODERN_CATALOG_BUDGET
from codex_local_mcp.mcp_modern import META_SERVER
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.results import catalog_bytes
from tests.mcp_wire import capture_mcp_wire, revision_fixture, message_shape


class ModernWireTest(unittest.IsolatedAsyncioTestCase):
    async def test_recorded_modern_frames_match_real_adapter_and_have_separate_budgets(self):
        directory = Path(__file__).with_name("fixtures")
        recorded = json.loads((directory / f"mcp-{MCP_MODERN_VERSION}.json").read_text())
        current = await capture_mcp_wire(MCP_MODERN_VERSION)
        self.assertEqual(message_shape(revision_fixture(current)), message_shape(recorded))
        self.check_exchange(current, ToolProfile.FULL)
        for profile in (ToolProfile.CORE, ToolProfile.V04_FULL, ToolProfile.V04_CORE):
            with self.subTest(profile=profile):
                self.check_exchange(await capture_mcp_wire(MCP_MODERN_VERSION, profile=profile), profile)

    def check_exchange(self, current, profile):
        requests = {f["message"]["id"]: f["message"]["params"] for f in current["messages"] if f["direction"] == "inbound"}
        results = {frame["message"]["id"]: frame["message"]["result"] for frame in current["messages"]
            if frame["direction"] == "outbound" and "result" in frame["message"]}
        listing = results["tools"]
        self.assertEqual(listing["tools"], catalog_for(MCP_MODERN_VERSION, profile))
        self.assertLessEqual(len(catalog_bytes(listing)), MCP_MODERN_CATALOG_BUDGET)
        # Normalization replaces the server version in stored frames.
        meta = {**listing["_meta"], META_SERVER: {**listing["_meta"][META_SERVER], "version": __version__}}
        self.assertGreaterEqual(MCP_MODERN_CATALOG_BUDGET - len(catalog_bytes({**listing, "_meta": meta})), 400)
        self.assertEqual(results["create"]["resultType"], "task")
        self.assertEqual(results["pending"]["status"], "input_required")
        self.assertEqual(results["cancel-pending"]["status"], "working")
        self.assertEqual(results["cancelled"]["status"], "cancelled")
        self.assertEqual(results["complete"]["status"], "completed")
        self.assertEqual(results["review"]["resultType"], "input_required")
        self.assertTrue(all(frame["message"].get("method") != "elicitation/create" for frame in current["messages"]))
        name = "codex_review_request" if profile.legacy else "codex_prompt_human"
        key = "request_id" if profile.legacy else "pending_request_id"
        for exchange in ("review-no-form", "review", "review-response"):
            self.assertEqual(requests[exchange]["name"], name)
            self.assertEqual(set(requests[exchange]["arguments"]), {key})
        fallback = results["review-no-form"]["structuredContent"]
        self.assertEqual(fallback["status"], "pending")
        self.assertEqual(fallback["pending_request_id"], requests["review-no-form"]["arguments"][key])
        self.assertEqual(fallback["request"]["detail_tool"], "codex_review_request" if profile.legacy else "codex_requests")
        self.assertEqual(requests["review"]["arguments"], requests["review-response"]["arguments"])
        self.assertEqual(requests["review-response"]["requestState"], results["review"]["requestState"])
        self.assertEqual(requests["review-response"]["inputResponses"].keys(), results["review"]["inputRequests"].keys())
        for exchange in ("review-no-form", "review-response"):
            result = results[exchange]
            self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        receipt = results["review-response"]["structuredContent"]["receipt"]
        self.assertEqual(receipt["pending_request_id"], requests["review"]["arguments"][key])
        self.assertEqual((receipt["decision_source"], receipt["decision"], receipt["one_shot"]),
                         ("host_elicitation", "decline", True))
