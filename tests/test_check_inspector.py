"""Offline controls for the optional Glama browser probe."""

from copy import deepcopy
import json
from types import SimpleNamespace
import unittest

from scripts import check_inspector as probe


class InspectorProbeTests(unittest.TestCase):
    def test_only_anonymous_static_gets_can_reach_asset_fetcher(self):
        def allowed(url, kind, method="GET"):
            return probe.public_asset(SimpleNamespace(method=method, url=url, resource_type=kind))

        self.assertTrue(allowed(probe.PAGE, "document"))
        for path, kind in (("app-X.js", "script"), ("assets/main.css", "stylesheet"), ("fonts/a.woff2", "font")):
            url = probe.ORIGIN + "/client/" + path
            self.assertTrue(allowed(url, kind))
            self.assertFalse(allowed(url, "fetch"))
            self.assertFalse(allowed(url, kind, "POST"))
            self.assertFalse(allowed(url + "?data=x", kind))
        for url in (probe.PROXY, probe.DEMO, probe.DIRECT, probe.ORIGIN + "/client/../sentry.js",
                    "https://glama.ai.example/client/foo.js", "https://example.org/analytics.js"):
            for kind in ("document", "script", "fetch"):
                self.assertFalse(allowed(url, kind))

    def test_never_forward_non_discovery_messages_to_stdio(self):
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        headers = {"origin": probe.ORIGIN, "dnt": "1", "content-type": "application/json",
                   "accept": "application/json, text/event-stream"}
        request = SimpleNamespace(method="POST", headers=headers, post_data_json=message)
        self.assertEqual(probe.discovery(request), message)
        for body in ([message], {**message, "method": "tools/call"}, {**message, "method": "tasks/cancel"},
                     {**message, "method": "notifications/initialized"}):
            request.post_data_json = body
            with self.assertRaises(ValueError):
                probe.discovery(request)

    def test_missing_tail_or_changed_nested_field_fails_even_with_matching_count(self):
        archive = probe.ROOT / "tests" / "fixtures" / "audit-v0.5.0"
        result = json.loads((archive / "tools-list-core.json").read_bytes())
        rows = [t["name"] + "\n" + t["description"] for t in result["tools"]]
        requests = [{"method": "initialize", "params": {"clientInfo": {}}}, {"method": "notifications/initialized"},
                    {"method": "tools/list"}, {"method": "tools/list"}]
        info = {"protocolVersion": probe.PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                "instructions": "example", "serverInfo": {}}
        responses = [{"id": 0, "result": info}, {"id": 1, "result": result}, {"id": 2, "result": result}]
        log = [{"direction": "outgoing", "message": m} for m in requests]
        log.extend({"direction": "incoming", "message": deepcopy(m)} for m in responses)
        report = probe.verify(log, requests, responses, rows, "core")
        self.assertEqual(report["ui_names"][-1], "codex_evidence")
        for bad in (rows[:-1], rows[:-1] + [rows[0]], list(reversed(rows))):
            with self.assertRaisesRegex(ValueError, "buttons"):
                probe.verify(log, requests, responses, bad, "core")
        log[-1]["message"]["result"]["tools"][-1]["outputSchema"]["type"] = "string"
        with self.assertRaisesRegex(ValueError, "Protocol Log"):
            probe.verify(log, requests, responses, rows, "core")
