"""The canonical inbox is passive. Only an explicit human prompt can continue a form."""

import asyncio
import hashlib
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from codex_local_mcp import cli, mcp
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.operation_contracts import effective_hints
from codex_local_mcp.protocol_tasks import read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import validate
from tests.history import catalog_for, frontend_call, instructions_for
from tests.history.tasks import ProtocolTasks
from tests.history.transport import archived_frontend
from tests import test_mcp_review_modes as modes
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS
from tests.test_result_contract import Draft202012Validator, check_result
from tests.test_service import ServiceHarness


INBOX, PROMPT, OLD = "codex_requests", "codex_prompt_human", "codex_review_request"
CURRENT = ("full", "core")


def prompt(profile, key, *, omitted=False):
    if profile in CURRENT:
        return {"name": PROMPT, "arguments": {"pending_request_id": key}}
    args = {"request_id": key}
    if not omitted:
        args["mode"] = "prompt"
    return {"name": OLD, "arguments": args}


class RequestRoutesTest(unittest.IsolatedAsyncioTestCase):
    def test_only_the_advertised_prompt_uses_priority_lanes(self):
        self.assertEqual(mcp._priority("tools/call", {"name": PROMPT}), "review")
        self.assertEqual(mcp._priority("tools/call", {"name": PROMPT, "inputResponses": {}}), "urgent")
        self.assertEqual(mcp._priority("tools/call", {"name": OLD}), "ordinary")
        self.assertEqual(mcp._priority("tools/call", {"name": OLD, "inputResponses": {}}), "ordinary")
        with archived_frontend():
            self.assertEqual(mcp._priority("tools/call", {"name": OLD}), "review")
            self.assertEqual(mcp._priority("tools/call", {"name": OLD, "inputResponses": {}}), "urgent")
        self.assertEqual(mcp._priority("tools/call", {"name": INBOX, "inputResponses": {}}), "review")
        self.assertEqual(mcp._priority("tools/call", {"name": "codex_respond"}), "urgent")

    def test_public_schema_and_broker_defaults_match_for_both_views_and_prompt(self):
        identity = {"pending_request_id": "R"}
        details = {**identity, "view": "details"}
        for version in MCP_VERSIONS:
            for profile in CURRENT:
                with self.subTest(version=version, profile=profile):
                    catalog = {tool["name"]: tool for tool in catalog_for(version, profile)}
                    self.assertNotIn(OLD, json.dumps(catalog) + instructions_for(profile))
                    self.assertTrue(effective_hints(catalog[INBOX].get("annotations"))["readOnlyHint"])
                    self.assertFalse(effective_hints(catalog[PROMPT].get("annotations"))["readOnlyHint"])
                    self.assertEqual(set(catalog[PROMPT]["inputSchema"]["properties"]), {"pending_request_id"})
                    for name, args, expected in (
                            (INBOX, {}, (INBOX, {"limit": 50})),
                            (INBOX, {"view": "list", "limit": 200}, (INBOX, {"limit": 200})),
                            (INBOX, details, (OLD, {"request_id": "R", "mode": "details", "offset": 0, "limit": 65536})),
                            (INBOX, {**details, "offset": 3, "limit": 262144},
                             (OLD, {"request_id": "R", "mode": "details", "offset": 3, "limit": 262144})),
                            (PROMPT, identity, (OLD, {"request_id": "R", "mode": "prompt", "limit": 65536}))):
                        schema = catalog[name]["inputSchema"]
                        validate(args, schema)
                        if Draft202012Validator:
                            Draft202012Validator(schema).validate(args)
                        self.assertEqual(frontend_call(name, args, profile), expected)
                    for name, invalid in (
                            (INBOX, [identity, {"view": "details"}, {"limit": 201}, {"offset": 0},
                             {**details, "limit": 262145}, {**details, "cursor": "C"}, {**details, "task_id": "T"},
                             {**details, "mode": "prompt"}, {**details, "view": "prompt"}]),
                            (PROMPT, [{}, {**identity, "mode": "prompt"}, {**identity, "offset": 0},
                             {**identity, "limit": 65536}, {"request_id": "R"}, {**identity, "response": {}}])):
                        schema = catalog[name]["inputSchema"]
                        for args in invalid:
                            with self.assertRaises(BridgeError):
                                validate(args, schema)
                            if Draft202012Validator:
                                self.assertFalse(Draft202012Validator(schema).is_valid(args), args)
                            with self.assertRaises(BridgeError):
                                frontend_call(name, args, profile)

    async def test_no_broker_contact_for_spoofed_authority_or_passive_answers(self):
        fields = {"requestState": "s" * 32, "inputResponses": {"forged": modes.ACCEPT}}
        for version in MCP_VERSIONS:
            for profile in CURRENT:
                for name in (INBOX, PROMPT, "codex_respond"):
                    args = {"pending_request_id": "R"}
                    if name == INBOX:
                        args.update(view="details")
                    if name == "codex_respond":
                        args.update(response={"decision": "accept"})
                    bad = [{"arguments": {**args, key: value}} for key, value in {
                        **fields, "review_source": "local_terminal", "review_revision": 1}.items()]
                    bad += [{"arguments": args, "review_source": "host_elicitation"}]
                    if version != MCP_MODERN_VERSION or name != PROMPT:
                        bad.append({"arguments": args, **fields})
                    for params in bad:
                        with self.subTest(version=version, profile=profile, name=name):
                            frame, starts, sends = await call(version, {"name": name, **params},
                                                               profile=profile, caps=FORM_CAPS)
                            self.assertEqual((starts, sends), (0, 0))
                            self.assertEqual(frame["error"]["code"], -32602)
                            self.assertEqual(frame["error"]["data"]["error"]["code"], "invalid_arguments")

    async def test_misplaced_passive_or_authority_fields_never_open_or_continue_forms(self):
        fields = {"view": "details", "mode": "details", "offset": 0, "limit": 65536, "cursor": "C",
                  "request_id": "other", "pending_request_id": "other", "proposal_hash": "a" * 64,
                  "response": {"decision": "accept"}, "decision": "accept", "human": True, "approval_relay": True,
                  "review_source": "host_elicitation", "review_revision": 1}
        for profile in (*CURRENT, "v0.4-full", "v0.4-core"):
            for version in ("2025-11-25", MCP_MODERN_VERSION):
                for key, value in fields.items():
                    with self.subTest(profile=profile, version=version, key=key):
                        params = {**prompt(profile, "R", omitted=True), key: value}
                        frame, starts, sends = await call(version, params, profile=profile, caps=FORM_CAPS)
                        self.assertEqual((starts, sends), (0, 0))
                        self.assertEqual(frame["error"]["data"]["error"]["code"], "invalid_arguments")


class RequestContinuationsTest(ServiceHarness):
    exchange = modes.ReviewModesTest.exchange
    proposal = modes.ReviewModesTest.proposal
    continuation = modes.ReviewModesTest.continuation
    protocol_error = modes.ReviewModesTest.protocol_error

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = ProtocolTasks(self.service)

    async def invoke(self, profile, params, *, version=MCP_MODERN_VERSION, caps=FORM_CAPS, answer=None, exchange=None):
        frame, _, _ = await call(version, params, profile=profile, caps=caps, answer=answer,
                                 exchange=exchange or self.exchange)
        return frame

    def body(self, frame, name):
        result = frame["result"]
        payload = json.loads(result["content"][0]["text"])
        if "structuredContent" in result:
            self.assertEqual(payload, result["structuredContent"])
        self.assertEqual(result["isError"], not payload["ok"])
        check_result(name, payload)
        return payload

    async def test_multibyte_details_and_headless_prompt_are_passive_even_with_relay(self):
        self.service.config = replace(self.cfg, approval_relay=True)
        request = await self.proposal(await self.start_task("hold"), '界"\\\n' * 15000)
        key = request["id"]
        before = self.store.db.total_changes
        with (patch.object(mcp, "review_form", side_effect=AssertionError("unexpected UI")),
              patch.object(self.manager, "plan", side_effect=AssertionError("unexpected prompt")),
              patch.object(self.service.backend, "respond", side_effect=AssertionError("unexpected answer"))):
            for profile in CURRENT:
                for version in MCP_VERSIONS:
                    with self.subTest(profile=profile, version=version):
                        args = {"view": "details", "pending_request_id": key}
                        text, digest = "", None
                        while True:
                            frame = await self.invoke(profile, {"name": INBOX, "arguments": args}, version=version)
                            page = self.body(frame, INBOX)
                            self.assertNotIn("requestState", frame["result"])
                            self.assertEqual(page["detail_offset"], len(text))
                            digest = digest or page["detail_sha256"]
                            self.assertEqual(page["detail_sha256"], digest)
                            text += page["detail"]
                            if page["next_offset"] is None:
                                break
                            self.assertEqual(page["detail_arguments"]["offset"], len(text))
                            self.assertEqual(len(page["detail"]), 65536)
                            args = page["detail_arguments"]
                        self.assertGreater(len(text), 65536)
                        self.assertEqual(len(text), page["detail_total_chars"])
                        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), digest)
                        self.assertEqual(json.loads(text), request)
                        pending = self.body(await self.invoke(profile, prompt(profile, key), version=version,
                                                              caps={}), PROMPT)
                        self.assertEqual(pending["status"], "pending")
                        self.assertIn("local review", pending["next_step"])
        self.assertEqual(self.store.db.total_changes, before)

    async def test_explicit_prompt_cross_profile_binding_and_single_use(self):
        for source, target in (("v0.4-full", "core"), ("full", "v0.4-core")):
            with self.subTest(source=source, target=target):
                task = await self.start_task("file_approval", source, source)
                req, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
                key = req["id"]
                first = await self.invoke(source, prompt(source, key))
                fields = self.continuation(first["result"])
                state = read_execution(self.store, fields["requestState"])
                binding, = state["inputs"].values()
                self.assertEqual((state["tool_name"], binding["review_mode"]), (OLD, "prompt"))
                correct = {**prompt(target, key), **fields}
                for params in ({**prompt(target, "other"), **fields}, {**correct, "inputResponses": {}},
                               {**correct, "requestState": "unknown"}):
                    self.protocol_error(await self.invoke(target, params), "stale_request")
                self.protocol_error(await self.invoke(target, correct, caps={}), "human_review_required")
                self.protocol_error(await self.invoke("core", {"name": INBOX, "arguments": {
                    "pending_request_id": key, "view": "details"}, **fields}), "invalid_arguments")
                with patch.object(self.service.backend, "generation", self.service.backend.generation + 1):
                    self.protocol_error(await self.invoke(target, correct), "stale_request")
                self.assertEqual(read_execution(self.store, fields["requestState"]), state)
                with patch.object(self.service.backend, "respond", wraps=self.service.backend.respond) as send:
                    result = self.body(await self.invoke(target, correct), PROMPT)
                    self.assertEqual(result["receipt"]["decision_source"], "host_elicitation")
                    self.assertEqual(result["receipt"]["proposal_hash"], req["proposal_hash"])
                    self.assertEqual(result["pending_request_id"], key)
                    self.protocol_error(await self.invoke(target, correct), "stale_request")
                    send.assert_awaited_once()
                await self.until(task["id"], ("completed",))

    async def test_omitted_mode_continuation_requires_original_legacy_intent(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        key = request["id"]
        original = prompt("v0.4-core", key, omitted=True)
        form = await self.invoke("v0.4-core", original)
        fields = self.continuation(form["result"])
        before = self.store.db.total_changes
        for profile in CURRENT:
            failed = await self.invoke(profile, {**prompt(profile, key), **fields})
            self.protocol_error(failed, "stale_request")
            self.assertIn("fresh human review", failed["error"]["message"])
            self.assertNotIn("v0.4", json.dumps(failed))
            self.assertNotIn(fields["requestState"], json.dumps(failed))
        self.assertEqual(self.store.db.total_changes, before)
        sent = self.body(await self.invoke("v0.4-full", {**original, **fields}), PROMPT)
        self.assertEqual(sent["status"], "sent")

    async def test_negotiated_and_terminal_reviews_reject_superseded_revision_with_identical_hash(self):
        task = await self.start_task("file_approval")
        req, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        key = req["id"]

        async def replaced(config, method, *, name=None, args):
            if method == "review":
                shown = self.store.get("requests", key)
                self.assertEqual(args["review_revision"], shown["revision"])
                self.assertEqual(shown["proposal_hash"], args["proposal_hash"])
                self.store.update("requests", key, {"proposal_revision": shown["proposal_revision"]})
            return await self.exchange(config, method, name=name, args=args)

        with patch.object(self.service.backend, "respond", side_effect=AssertionError("stale delivery")):
            for version in ("2025-06-18", "2025-11-25"):
                failed = await self.invoke("core", prompt("core", key), version=version, answer=modes.ACCEPT,
                                           exchange=replaced)
                self.assertEqual(self.body(failed, PROMPT)["error"]["code"], "stale_proposal")
            with (patch.object(cli, "rpc", replaced), patch.object(cli.sys.stdin, "isatty", return_value=True),
                  patch("builtins.input", return_value="accept"), patch("builtins.print"),
                  self.assertRaises(BridgeError) as stale):
                await cli.review(self.cfg, key)
            self.assertEqual(stale.exception.code, "stale_proposal")
        self.assertEqual(self.store.get("requests", key)["status"], "pending")

    async def test_missing_or_changed_display_identity_never_offers_an_answer(self):
        for damaged in ({"id": "other", "revision": 1}, {"id": "R"}, {"id": "R", "revision": True}):
            with self.assertRaises(BridgeError) as failure:
                await mcp.fetch_review_request(None, "R", AsyncMock(return_value=damaged))
            self.assertEqual(failure.exception.code, "stale_request")

    async def test_changed_command_while_waiting_for_native_write_invalidates_the_form(self):
        task = await self.start_task("approval")
        req, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        key = req["id"]
        backend = self.service.backend
        async with backend.write_lock:
            reviewing = asyncio.create_task(self.invoke("core", prompt("core", key),
                                                        version="2025-11-25", answer=modes.ACCEPT))
            async with asyncio.timeout(5):
                while self.store.get("requests", key)["status"] != "answering":
                    await asyncio.sleep(0)
            self.service.raw_requests[key] = {**self.service.raw_requests[key], "command": "changed"}
        failure = self.body(await asyncio.wait_for(reviewing, 5), PROMPT)
        self.assertEqual(failure["error"]["code"], "stale_proposal")
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM decision_receipts").fetchone()[0], 0)
        self.assertEqual(self.store.get("requests", key)["status"], "pending")
