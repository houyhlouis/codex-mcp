"""v0.4 review modes, form authority and one-shot replies over both MCP adapters."""

import hashlib
import json
from dataclasses import replace
from unittest.mock import patch

from codex_local_mcp import broker, cli
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.protocol_tasks import read_execution, update_execution
from tests.history.tasks import ProtocolTasks
from tests import test_prompt_adapters, test_response_budget
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS
from tests.test_service import ServiceHarness


TOOL = "codex_review_request"
ACCEPT = {"action": "accept", "content": {"decision": "accept"}}


class ReviewModesTest(ServiceHarness):
    exchange = test_prompt_adapters.PromptAdapterTest.exchange
    payload = test_prompt_adapters.PromptAdapterTest.payload
    proposal = test_response_budget.ResponseBudgetTest.proposal

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = ProtocolTasks(self.service)

    async def review(self, args, *, version=MCP_MODERN_VERSION, profile="v0.4-full", caps=FORM_CAPS,
                     answer=None, exchange=None, **fields):
        frame, _, _ = await call(version, {"name": TOOL, "arguments": args, **fields},
            profile=profile, caps=caps, answer=answer, exchange=exchange or self.exchange)
        return frame

    def continuation(self, prompt, answer=ACCEPT):
        self.assertEqual(prompt["resultType"], "input_required")
        (key, form), = prompt["inputRequests"].items()
        self.assertEqual(form["method"], "elicitation/create")
        return {"requestState": prompt["requestState"], "inputResponses": {key: answer}}

    def protocol_error(self, response, code):
        self.assertNotIn("result", response)
        self.assertEqual(response["error"]["code"], -32602)
        self.assertEqual(response["error"]["data"]["error"]["code"], code)

    async def test_details_match_offset_pages_without_forms_or_writes(self):
        request = await self.proposal(await self.start_task("hold"), '界"\\\n' * 125)
        identity = {"request_id": request["id"], "pending_request_id": request["id"]}
        changes = self.store.db.total_changes
        with (patch("codex_local_mcp.mcp.review_form") as legacy, patch.object(self.manager, "plan") as modern,
              patch.object(self.service.backend, "respond") as send):
            for profile in ("v0.4-core", "v0.4-full"):
                for version in MCP_VERSIONS:
                    for caps in ({}, FORM_CAPS):
                        with self.subTest(profile=profile, version=version, caps=caps):
                            options = {"profile": profile, "version": version, "caps": caps}
                            args = {**identity, "limit": 1024}
                            old = await self.review({**args, "offset": 0}, **options)
                            first = await self.review({**args, "mode": "details"}, **options)
                            self.assertEqual(first, old)
                            self.assertNotIn("requestState", first["result"])
                            self.assertEqual("structuredContent" in first["result"], version >= "2025-06-18")
                            page = self.payload(first, TOOL)
                            self.assertIsNotNone(page["next_offset"])
                            digest, total, text = page["detail_sha256"], page["detail_total_chars"], ""
                            while True:
                                self.assertEqual(page["pending_request_id"], request["id"])
                                self.assertNotIn("operation_id", page)
                                self.assertEqual((page["detail_sha256"], page["detail_total_chars"]), (digest, total))
                                self.assertEqual(page["detail_offset"], len(text))
                                text += page["detail"]
                                if page["next_offset"] is None:
                                    break
                                self.assertEqual(page["next_offset"], len(text))
                                page = self.payload(await self.review({**args, "mode": "details",
                                    "offset": len(text)}, **options), TOOL)
                            self.assertEqual(len(text), total)
                            self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), digest)
                            self.assertEqual(json.loads(text), request)
            legacy.assert_not_called()
            modern.assert_not_called()
            send.assert_not_awaited()
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_prompt_without_negotiated_forms_keeps_the_proposal_pending_even_with_relay(self):
        self.service.config = replace(self.cfg, approval_relay=True)
        request = await self.proposal(await self.start_task("hold"), "+ password=hidden-fixture-value")
        changes = self.store.db.total_changes
        for profile in ("v0.4-core", "v0.4-full"):
            for version in MCP_VERSIONS:
                capabilities = [{}, {"elicitation": {"url": {}}}]
                if version < "2025-06-18":
                    capabilities.append(FORM_CAPS)
                for caps in capabilities:
                    with self.subTest(profile=profile, version=version, caps=caps):
                        options = {"profile": profile, "version": version, "caps": caps}
                        args = {"pending_request_id": request["id"]}
                        old = await self.review(args, **options)
                        prompt = await self.review({**args, "mode": "prompt"}, **options)
                        self.assertEqual(prompt, old)
                        value = self.payload(prompt, TOOL)
                        self.assertEqual(value["status"], "pending")
                        self.assertIn("local review command", value["next_step"])
                        self.assertTrue(value["request"]["person_review_required"])
                        self.assertNotIn("hidden-fixture-value", json.dumps(prompt))
                        self.assertNotIn("requestState", prompt["result"])
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_explicit_prompt_requires_consent_and_records_only_the_shown_decision(self):
        for version in ("2025-06-18", "2025-11-25", MCP_MODERN_VERSION):
            for profile, decision in (("v0.4-full", "accept"), ("v0.4-core", "decline")):
                with self.subTest(version=version, profile=profile, decision=decision):
                    key = profile + version
                    task = await self.start_task("file_approval", key, key)
                    request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
                    args = {"request_id": request["id"], "mode": "prompt"}
                    options = {"profile": profile, "version": version, "caps": {"elicitation": {}}}
                    for answer in ({"action": "decline"}, {"action": "cancel"},
                                   {"action": "accept", "content": {"decision": decision}}):
                        frame = await self.review(args, **options, answer=answer)
                        if version == MCP_MODERN_VERSION:
                            fields = self.continuation(frame["result"], answer)
                            self.assertIn(request["proposal_hash"], json.dumps(frame))
                            frame = await self.review({**args, "pending_request_id": request["id"]}, **options, **fields)
                            self.protocol_error(await self.review(args, **options, **fields), "stale_request")
                        result = self.payload(frame, TOOL)
                        self.assertEqual(result["pending_request_id"], request["id"])
                        self.assertNotIn("operation_id", result)
                        if answer["action"] != "accept":
                            self.assertEqual(result["status"], "pending")
                            self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")
                    self.assertEqual(result["status"], "sent")
                    receipt = result["receipt"]
                    self.assertEqual(receipt["decision_source"], "host_elicitation")
                    self.assertEqual(receipt["decision"], decision)
                    self.assertEqual(receipt["proposal_hash"], request["proposal_hash"])
                    await self.until(task["id"], ("completed",))

    async def test_modern_replies_match_issued_mode_identity_capability_and_proposal(self):
        task = await self.start_task("hold")
        request = await self.proposal(task, "+ safe")
        legacy = {"request_id": request["id"]}
        explicit = {**legacy, "mode": "prompt"}
        current = self.continuation((await self.review(explicit))["result"])
        old = self.continuation((await self.review(legacy))["result"])
        changes = self.store.db.total_changes
        for args, fields in (
            (legacy, current), (explicit, old), ({**explicit, "request_id": "other"}, current),
            (explicit, {**current, "requestState": old["requestState"]}),
            (explicit, {**current, "inputResponses": {}}), (explicit, {**current, "requestState": "unknown"}),
        ):
            with self.subTest(args=args, fields=fields):
                self.protocol_error(await self.review(args, **fields), "stale_request")
        for args in ({**legacy, "mode": "details"}, {**legacy, "offset": 0}, {**explicit, "offset": 0}):
            self.protocol_error(await self.review(args, **current), "invalid_arguments")
        self.protocol_error(await self.review(explicit, caps={}, **current), "human_review_required")
        with patch.object(self.service.backend, "generation", self.service.backend.generation + 1):
            self.protocol_error(await self.review(explicit, **current), "stale_request")
        self.assertEqual(self.store.db.total_changes, changes)
        await self.service.on_message({"method": "item/fileChange/patchUpdated", "params": {
            "threadId": task["thread_id"], "turnId": task["turn_id"], "itemId": request["params"]["itemId"],
            "changes": [{"path": "safe.txt", "kind": {"type": "add"}, "diff": "+ changed"}]}})
        self.protocol_error(await self.review(explicit, **current), "stale_proposal")
        self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")

    async def test_saved_form_without_mode_only_accepts_legacy_continuation(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        args = {"pending_request_id": request["id"]}
        fields = self.continuation((await self.review(args))["result"])
        record = read_execution(self.store, fields["requestState"])
        binding, = record["inputs"].values()
        binding.pop("review_mode", None)  # Simulate the v0.3.0 private binding.
        update_execution(self.store, record["id"], {"inputs": record["inputs"]}, expected=record["revision"])
        self.protocol_error(await self.review({**args, "mode": "prompt"}, **fields), "stale_request")
        response = await self.review({"request_id": request["id"]}, **fields)
        self.assertEqual(self.payload(response, TOOL)["status"], "sent")
        self.protocol_error(await self.review(args, **fields), "stale_request")

    async def test_damaged_or_expired_form_cannot_grant_or_turn_into_an_agent_denial(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        args = {"pending_request_id": request["id"], "mode": "prompt"}
        prompt = (await self.review(args))["result"]
        record = read_execution(self.store, prompt["requestState"])
        (key, binding), = record["inputs"].items()
        self.assertEqual(binding["review_mode"], "prompt")
        self.assertNotEqual(record["operation_id"], request["id"])
        for change in ({"review_mode": "details"}, {"issued": False}, {"consumed": True},
                       {"turn_id": "other"}, {"form_hash": "changed"}, {"expires_at": 0}):
            with self.subTest(change=change):
                record = update_execution(self.store, record["id"], {"inputs": {key: {**binding, **change}}},
                                          expected=record["revision"])
                for answer in (ACCEPT, {"action": "accept", "content": {"decision": "decline"}}):
                    self.protocol_error(await self.review(args, **self.continuation(prompt, answer)), "stale_request")
                self.assertEqual(read_execution(self.store, record["id"]), record)
                self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")

    async def test_lost_form_capability_preserves_prompt_local_review_and_standalone_denial(self):
        for route in ("host_elicitation", "local_terminal", "main_agent_denial"):
            with self.subTest(route=route):
                task = await self.start_task("file_approval", route, route)
                request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
                args = {"pending_request_id": request["id"], "mode": "prompt"}
                prompt = (await self.review(args))["result"]
                for answer in (ACCEPT, {"action": "accept", "content": {"decision": "decline"}}):
                    denied = await self.review(args, caps={}, **self.continuation(prompt, answer))
                    self.protocol_error(denied, "human_review_required")
                    guidance = denied["error"]["data"]["error"]["next_steps"][0]
                    self.assertIn("server.py review", guidance)
                    self.assertIn("codex_respond", guidance)
                self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")
                if route == "local_terminal":
                    with (patch.object(cli, "rpc", self.exchange), patch.object(cli.sys.stdin, "isatty", return_value=True),
                          patch("builtins.input", return_value="accept"), patch("builtins.print") as displayed):
                        value = await cli.review(self.cfg, request["id"])
                    self.assertEqual(json.loads(displayed.call_args.args[0])["proposal_hash"], request["proposal_hash"])
                elif route == "main_agent_denial":
                    response, _, _ = await call(MCP_MODERN_VERSION, {"name": "codex_respond", "arguments": {
                        "pending_request_id": request["id"], "response": {"decision": "decline"}}}, exchange=self.exchange)
                    value = self.payload(response, "codex_respond")
                else:
                    value = self.payload(await self.review(args, **self.continuation(prompt)), TOOL)
                self.assertEqual(value["receipt"]["decision_source"], route)
                self.assertEqual(value["receipt"]["proposal_hash"], request["proposal_hash"])
                self.protocol_error(await self.review(args, **self.continuation(prompt)), "stale_request")

    async def test_lost_prompt_ack_is_uncertain_and_replaying_cannot_resend(self):
        async def lose_ack(config, method, *, name=None, args):
            result = await self.exchange(config, method, name=name, args=args)
            if method == "review" or name == "review_answer":
                raise broker.BrokerReplyTimeout("Lost response")
            return result

        for version in ("2025-11-25", MCP_MODERN_VERSION):
            with self.subTest(version=version):
                task = await self.start_task("approval", version, version)
                request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
                args = {"pending_request_id": request["id"], "mode": "prompt"}
                fields = self.continuation((await self.review(args))["result"]) if version == MCP_MODERN_VERSION else {}
                with patch.object(self.service.backend, "respond", wraps=self.service.backend.respond) as send:
                    frame = await self.review(args, version=version, answer=ACCEPT, exchange=lose_ack, **fields)
                    error = self.payload(frame, TOOL, success=False)["error"]
                    self.assertEqual((error["code"], error["uncertain"], error["retryable"]), ("native_timeout", True, False))
                    self.assertEqual(error["ids"], {"pending_request_id": request["id"]})
                    retry = await self.review(args, version=version, answer=ACCEPT, **fields)
                    if version == MCP_MODERN_VERSION:
                        self.protocol_error(retry, "stale_request")
                    else:
                        self.assertEqual(self.payload(retry, TOOL, success=False)["error"]["code"], "stale_request")
                    send.assert_awaited_once()
