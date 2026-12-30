"""Golden result values and UTF-8 byte counts from the pre-extraction tools module."""

import unittest

from codex_local_mcp import mcp_output, results, tools
from codex_local_mcp.security import BridgeError


def wire_size(value):
    return len(mcp_output._encode({"jsonrpc": "2.0", "id": 0, "result": results.tool_result(value)}))


class ResultsModuleTest(unittest.TestCase):
    def test_tools_reexports(self):
        for name in ("RESULT_BUDGET", "FRAME_LIMIT", "REQUEST_PAGE_BUDGET", "DETAIL_CHARS", "RESULT_VERSION",
                     "result_envelope", "error_envelope", "json_text", "encoded_size", "tool_result",
                     "result_size", "bounded_result"):
            with self.subTest(name=name):
                self.assertIs(getattr(tools, name), getattr(results, name))

    def test_success_envelope_overrides(self):
        value = {"task_id": "old", "ok": False, "result_version": 0}
        self.assertEqual(results.result_envelope(value, task_id="current"),
                         {"task_id": "current", "ok": True, "result_version": 1})

    def test_escaped_multibyte_text_and_structured_wire_sizes(self):
        value = {"z": '雪\n"\\', "a": [1, True]}
        self.assertEqual(results.json_text(value), r'{"a":[1,true],"z":"雪\n\"\\"}')
        self.assertEqual(results.encoded_size(value), 34)
        wire_text = r'{"z": "雪\n\"\\", "a": [1, true]}'
        text_only = {"content": [{"type": "text", "text": wire_text}], "isError": False}
        for structured, expected, size, frame_size in (
                (False, text_only, 106, 146), (True, {**text_only, "structuredContent": value}, 163, 203)):
            with self.subTest(structured=structured):
                wrapped = results.tool_result(value, structured=structured)
                self.assertEqual(wrapped, expected)
                self.assertEqual(results.encoded_size(wrapped), size)
                frame = {"jsonrpc": "2.0", "id": 0, "result": wrapped}
                self.assertEqual(results.encoded_size(frame) + 1, frame_size)
        self.assertEqual(results.result_size(value), 203)

    def test_sizes_match_complete_modern_frames(self):
        metadata = {"_meta": {"雪😃": ['"\\\n\t', None, True]}, "rows": [{"nested": [0, -1.25, {}]}]}
        for value in (None, False, "", [], {}, metadata):
            with self.subTest(value=value):
                self.assertEqual(results.result_size(value), wire_size(value))

        # Each plain ASCII character appears in both copies.
        room = results.RESULT_BUDGET - wire_size({"text": ""})
        for delta in (-1, 0, 1):
            value = {"text": "x" * (room // 2 + delta)}
            size = wire_size(value)
            self.assertEqual(size, results.RESULT_BUDGET + 2 * delta)
            self.assertEqual(results.result_size(value), size)

    def test_sizing_rejects_the_same_invalid_values_as_output(self):
        cycle = []
        cycle.append(cycle)
        for value, error in ((cycle, ValueError), ({"x": set()}, TypeError), (["\ud800"], UnicodeEncodeError)):
            for size in (wire_size, results.result_size):
                with self.subTest(size=size.__name__, error=error.__name__), self.assertRaises(error):
                    size(value)

    def test_truncation_at_exact_byte_budgets(self):
        value = {"rows": ["雪" * 300, "two", "three"], "ok": True}
        self.assertEqual(results.result_size(value), 2018)
        self.assertIs(results.bounded_result(value, 2018), value)
        truncated = results.bounded_result(value, 810)
        self.assertEqual(truncated, {"rows": ["雪" * 64], "ok": True, "truncated": True,
                                    "truncated_fields": ["/rows", "/rows/0"],
                                    "truncated_fields_more": False, "original_bytes": 942})
        self.assertEqual(results.result_size(truncated), 810)
        with self.assertRaises(BridgeError) as caught:
            results.bounded_result(value, 809)
        self.assertEqual(caught.exception.code, "result_too_large")
        self.assertEqual(str(caught.exception), "Result exceeds the response budget; request a smaller page")

    def test_bridge_error_preserves_details_and_redaction(self):
        error = BridgeError("fixture", code="stale_turn", retryable=True, ids={"task_id": "t"},
                            next_steps=["Refresh"], details={"revision": 7, "password": "fixture"})
        envelope = results.error_envelope(error)
        self.assertEqual(envelope, {"result_version": 1, "ok": False, "error": {
            "code": "stale_turn", "message": "fixture", "retryable": True, "uncertain": False,
            "next_steps": ["Refresh"], "ids": {"task_id": "t"}, "revision": 7, "password": "[REDACTED]"}})
        self.assertEqual(results.encoded_size(envelope), 221)
        self.assertEqual(results.result_size(envelope), 600)

    def test_raw_error_envelopes(self):
        cases = (
            (TimeoutError, "native_timeout", "Inspect codex_get and codex_history; do not blindly retry", 220, 588),
            (OSError, "transport_unavailable",
             "Reconnect and inspect codex_get; use codex_resume to reconcile", 232, 612),
            (ValueError, "internal_error",
             "Inspect codex_status, codex_get and codex_events before repeating a mutation", 239, 626),
        )
        for error_type, code, step, size, frame_size in cases:
            with self.subTest(code=code):
                envelope = results.error_envelope(error_type("fixture"))
                self.assertEqual(envelope, {"result_version": 1, "ok": False, "error": {
                    "code": code, "message": "fixture", "retryable": False, "uncertain": True,
                    "next_steps": [step], "ids": {}}})
                self.assertEqual(results.encoded_size(envelope), size)
                self.assertEqual(results.result_size(envelope), frame_size)
