"""Server-side review selectors also apply to direct callers without a client form."""

import json
import unittest
from unittest.mock import Mock

from codex_local_mcp import tools
from codex_local_mcp.catalog_routes import frontend_call, present_result
from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.security import BridgeError
from tests.test_result_contract import check_result, check_schema


REVIEW = "codex_review_request"


class ApprovalSelectorTest(unittest.IsolatedAsyncioTestCase):
    def test_modes_preserve_legacy_absence_and_normalize_both_pending_id_spellings(self):
        for ids in ({"request_id": "R"}, {"pending_request_id": "R"},
                    {"pending_request_id": "R", "request_id": "R"}):
            for fields, expected in (
                ({}, {}), ({"offset": 0}, {"offset": 0}), ({"offset": 20}, {"offset": 20}),
                ({"mode": "details"}, {"mode": "details", "offset": 0}),
                ({"mode": "details", "offset": 20}, {"mode": "details", "offset": 20}),
                ({"mode": "prompt"}, {"mode": "prompt"}),
            ):
                with self.subTest(ids=ids, fields=fields):
                    normalized = tools.arguments(REVIEW, {**ids, **fields})
                    self.assertEqual(normalized, {"request_id": "R", "limit": tools.DETAIL_CHARS, **expected})
                    self.assertEqual(tools.arguments(REVIEW, normalized), normalized)

    async def test_invalid_combinations_never_read_the_proposal_or_reach_an_operation(self):
        service = Mock()
        for invalid in ({"mode": "prompt", "offset": 0}, {"mode": "prompt", "offset": 1},
                        {"mode": "details", "offset": False}, {"mode": "approve"}, {"mode": None},
                        {"operation_id": "R"}, {"request_id": "other"}):
            with self.subTest(invalid=invalid), self.assertRaises(BridgeError) as caught:
                await tools.dispatch(service, REVIEW, {"pending_request_id": "R", **invalid})
            self.assertEqual(caught.exception.code, "invalid_arguments")
        self.assertEqual(service.mock_calls, [])

    async def test_no_form_dispatch_preserves_legacy_reads_and_leaves_prompt_pending(self):
        request = {"id": "R", "task_id": "T", "kind": "parent_question", "status": "pending",
                   "params": {"question": "Where should I save café?"}}
        service = Mock()
        service.review_request.return_value = request
        service.public_request.return_value = request
        legacy_schema = next(t["outputSchema"] for t in catalog_for(MCP_MODERN_VERSION, ToolProfile.V04_FULL)
                             if t["name"] == REVIEW)

        async def fetch(**args):
            value = await tools.dispatch(service, REVIEW, {"pending_request_id": "R", **args})
            check_schema(value, legacy_schema)
            check_schema(value, output_schema(REVIEW, expanded=True))
            self.assertEqual((value["pending_request_id"], value["request_id_kind"]), ("R", "pending_request"))
            self.assertNotIn("operation_id", value)
            service.review_request.assert_called_with("R")
            return value

        legacy = await fetch()
        self.assertTrue(legacy["detail_complete"])
        self.assertNotIn("detail", legacy)
        self.assertEqual(legacy["params"], request["params"])
        first = await fetch(mode="details", limit=15)
        self.assertEqual(first, await fetch(offset=0, limit=15))
        self.assertEqual((first["detail_offset"], first["next_offset"]), (0, 15))
        rest = await fetch(mode="details", offset=first["next_offset"])
        self.assertEqual(rest, await fetch(offset=15))
        self.assertIsNone(rest["next_offset"])
        self.assertEqual(json.loads(first["detail"] + rest["detail"]), request)
        pending = await fetch(mode="prompt")
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["request"]["id"], "R")
        self.assertIn("local review command", pending["next_step"])
        for name, args, expected in (("codex_requests", {"view": "details", "limit": 15}, first),
                                     ("codex_prompt_human", {}, pending)):
            with self.subTest(name=name):
                method, values = frontend_call(name, {"pending_request_id": "R", **args}, ToolProfile.FULL)
                self.assertEqual(method, REVIEW)
                actual = await tools.dispatch(service, method, values)
                self.assertEqual(actual, expected)
                check_result(name, present_result(method, actual, ToolProfile.FULL, values))
        service.operation.assert_not_called()
        service.respond.assert_not_called()
