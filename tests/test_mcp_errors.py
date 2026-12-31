"""Tool values, MCP protocol exchanges and delivery certainty on both adapters."""

import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp import broker, mcp, mcp_modern
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.protocol_tasks import ProtocolTasks
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, dispatch, validate
from tests.history.transport import MCP
from tests.test_service import ServiceHarness


async def call(version, params, *, profile="full", startup=None, exchange=None, caps=None, answer=None):
    modern = version == MCP_MODERN_VERSION
    module = mcp_modern if modern else mcp
    host = MCP(None, profile)
    if modern:
        params = {"_meta": {module.META_VERSION: version, module.META_CAPABILITIES: caps or {}}, **params}
    else:
        host.version, host.ready, host.capabilities = version, True, caps or {}

    async def write(frame):
        if frame.get("method") == "elicitation/create":
            host.pending_ui[frame["id"]].set_result({"result": answer})

    host.write = AsyncMock(side_effect=write)
    with (patch.object(module, "ensure_broker", AsyncMock(side_effect=startup)) as start,
          patch.object(module, "rpc", AsyncMock(side_effect=exchange)) as rpc):
        await host.handle({"jsonrpc": "2.0", "id": "caller", "method": "tools/call", "params": params})
    frame, = [entry.args[0] for entry in host.write.await_args_list if entry.args[0].get("id") == "caller"]
    return frame, start.await_count, rpc.await_count


class ToolErrorTest(unittest.IsolatedAsyncioTestCase):
    def check_error(self, frame, version, name, code, *, protocol=False):
        if protocol:
            self.assertNotIn("result", frame)
            self.assertEqual(frame["error"]["code"], -32602)
            value = frame["error"]["data"]
        else:
            self.assertNotIn("error", frame)
            result = frame["result"]
            self.assertIs(result["isError"], True)
            value = json.loads(result["content"][0]["text"])
            validate(value, output_schema(name) if name == "codex_review_request" else BY_NAME[name]["outputSchema"])
            if version >= "2025-06-18":
                self.assertEqual(result["structuredContent"], value)
            else:
                self.assertNotIn("structuredContent", result)
            if version == MCP_MODERN_VERSION:
                self.assertEqual(result["resultType"], "complete")
                self.assertIn(mcp_modern.META_SERVER, result["_meta"])
            else:
                self.assertNotIn("resultType", result)
        self.assertEqual(value["result_version"], 1)
        self.assertIs(value["ok"], False)
        self.assertEqual(value["error"]["code"], code)
        self.assertTrue(value["error"]["next_steps"])
        return value["error"]

    async def test_invalid_values_are_local_and_revision_specific(self):
        for version in MCP_VERSIONS:
            for profile in ("full", "core"):
                with self.subTest(version=version, profile=profile):
                    frame, starts, calls = await call(version, {"name": "codex_list", "arguments": {"limit": 0}}, profile=profile)
                    self.assertEqual((starts, calls), (0, 0))
                    error = self.check_error(frame, version, "codex_list", "invalid_arguments", protocol=version < "2025-11-25")
                    self.assertEqual(error["message"], "arguments.limit: number outside bounds")
                    self.assertEqual((error["retryable"], error["uncertain"], error["ids"]), (False, False, {}))

    async def test_review_mode_corrections_precede_broker_startup(self):
        name = "codex_review_request"
        for version in MCP_VERSIONS:
            for profile in ("v0.4-full", "v0.4-core"):
                for invalid in ({"mode": "prompt", "offset": 0}, {"mode": "prompt", "offset": 1},
                                {"mode": "details", "offset": False}, {"mode": "approve"}, {"mode": None},
                                {"mode": "prompt", "request_id": "other"}, {"mode": "details", "operation_id": "K"}):
                    with self.subTest(version=version, profile=profile, invalid=invalid):
                        params = {"name": name, "arguments": {"pending_request_id": "R", **invalid}}
                        frame, starts, calls = await call(version, params, profile=profile)
                        self.assertEqual((starts, calls), (0, 0))
                        error = self.check_error(frame, version, name, "invalid_arguments", protocol=version < "2025-11-25")
                        self.assertEqual(error["ids"], {})
                        if "offset" in invalid:
                            self.assertIn("offset", error["message"])

    async def test_invalid_fields_never_supply_identities_or_echo_untrusted_keys(self):
        secret = "PRIVATE_CALLER_VALUE"
        for version in ("2025-06-18", "2025-11-25", MCP_MODERN_VERSION):
            for tool, values in (
                ("codex_list", {secret * 10000: "invalid"}),
                ("codex_events", {"view": "outcome", "cursors": {secret: 123}}),
                ("codex_get", {"task_id": {"private": secret}}),
                ("codex_send", {"prompt": secret, "task_id": secret, "operation_id": [secret]}),
                ("codex_prompt_human", {"request_id": secret, "pending_request_id": "different"}),
                ("codex_projects", {"action": "select", "path": secret, "limit": 2}),
            ):
                with self.subTest(tool=tool, version=version):
                    frame, starts, calls = await call(version, {"name": tool, "arguments": values})
                    self.assertEqual((starts, calls), (0, 0))
                    self.assertLess(len(json.dumps(frame)), 2048)
                    self.assertNotIn(secret, json.dumps(frame))
                    error = self.check_error(frame, version, tool, "invalid_arguments", protocol=version < "2025-11-25")
                    self.assertEqual(error["ids"], {})

    async def test_malformed_and_unavailable_calls_are_protocol_errors_before_startup(self):
        for version in MCP_VERSIONS:
            bad_meta = {mcp_modern.META_VERSION: version} if version == MCP_MODERN_VERSION else "private"
            for params in ({"name": []}, {"name": "codex_unknown"}, {"name": "codex_review"},
                           {"name": "codex_list", "arguments": []}, {"name": "codex_list", "arguments": None},
                           {"name": "codex_list", "_meta": bad_meta}, {"name": "codex_list", "inputResponses": {}}):
                with self.subTest(version=version, params=params):
                    frame, starts, calls = await call(version, params, profile="core")
                    self.assertEqual((starts, calls), (0, 0))
                    code = "tool_not_in_profile" if params["name"] == "codex_review" else "invalid_arguments"
                    self.check_error(frame, version, params["name"], code, protocol=True)

    async def test_startup_transport_is_unsent_and_carries_only_validated_ids(self):
        for version in MCP_VERSIONS:
            for name, args, ids in (
                ("codex_list", {}, {}),
                ("codex_send", {"task_id": "T", "prompt": "private", "operation_id": "K"}, {"task_id": "T", "operation_id": "K"}),
                ("codex_prompt_human", {"pending_request_id": "password=SECRET"}, {"pending_request_id": "[REDACTED]"}),
            ):
                with self.subTest(version=version, tool=name):
                    unavailable = BridgeError("Outage password=SECRET", code="transport_unavailable")
                    frame, starts, calls = await call(version, {"name": name, "arguments": args}, startup=unavailable)
                    self.assertEqual((starts, calls), (1, 0))
                    error = self.check_error(frame, version, name, "transport_unavailable")
                    self.assertEqual((error["retryable"], error["uncertain"], error["ids"]), (True, False, ids))
                    self.assertNotIn("SECRET", json.dumps(frame))

    async def test_lost_reply_preserves_mutation_uncertainty_and_read_retryability(self):
        for version in MCP_VERSIONS:
            for name, values, ids, retryable in (
                ("codex_list", {}, {}, True),
                ("codex_organize", {"task_id": "T", "operation_id": "K", "action": "rename", "name": "renamed"},
                    {"task_id": "T", "operation_id": "K"}, False),
                ("codex_send", {"task_id": "password=SECRET", "operation_id": "K", "prompt": "SECRET"},
                    {"task_id": "[REDACTED]", "operation_id": "K"}, False),
                ("codex_requests", {"pending_request_id": "R", "view": "details"},
                    {"pending_request_id": "R"}, True),
                ("codex_prompt_human", {"pending_request_id": "R"}, {"pending_request_id": "R"}, False),
            ):
                with self.subTest(version=version, tool=name):
                    lost = broker.BrokerReplyTimeout("Lost acknowledgement Bearer SECRET", details={"password": "SECRET"})
                    frame, starts, calls = await call(version, {"name": name, "arguments": values}, exchange=lost,
                                                      caps={"extensions": {MCP_TASKS_EXTENSION: {}}})
                    self.assertEqual((starts, calls), (1, 1))
                    error = self.check_error(frame, version, name, "native_timeout")
                    self.assertEqual((error["retryable"], error["uncertain"], error["ids"]), (retryable, True, ids))
                    self.assertNotIn("SECRET", json.dumps(frame))

    async def test_invalid_issued_responses_are_protocol_errors_but_lost_answers_are_uncertain(self):
        params = {"name": "codex_prompt_human", "arguments": {"pending_request_id": "R"}}
        answer = {"action": "accept", "content": {"decision": "accept"}}
        caps = {"elicitation": {"form": {}}}
        continuation = {**params, "requestState": "0" * 32, "inputResponses": {"issued": answer}}
        for invalid, code, count in (
            ({"inputResponses": []}, "invalid_arguments", 0),
            ({"requestState": {}}, "stale_request", 0),
            ({"arguments": {"pending_request_id": []}}, "invalid_arguments", 0),
            ({"arguments": {"pending_request_id": "R", "mode": "details"}}, "invalid_arguments", 0),
            ({"arguments": {"pending_request_id": "R", "offset": 0}}, "invalid_arguments", 0),
            ({"arguments": {"pending_request_id": "R", "mode": "prompt", "offset": 0}}, "invalid_arguments", 0),
            ({}, "stale_request", 1),
        ):
            with self.subTest(invalid=invalid):
                frame, starts, calls = await call(MCP_MODERN_VERSION, {**continuation, **invalid},
                    exchange=BridgeError("Expired form", code="stale_request"), caps=caps)
                self.assertEqual((starts, calls), (count, count))
                self.check_error(frame, MCP_MODERN_VERSION, params["name"], code, protocol=True)
        review = {"id": "R", "kind": "command_approval", "params": {}, "revision": 1}
        for version in ("2025-11-25", MCP_MODERN_VERSION):
            with self.subTest(version=version):
                modern = version == MCP_MODERN_VERSION
                lost = TimeoutError("No reply")
                frame, starts, calls = await call(version, continuation if modern else params,
                    exchange=lost if modern else [review, lost], caps=caps, answer=answer)
                self.assertEqual((starts, calls), (1, 1 if modern else 2))
                error = self.check_error(frame, version, params["name"], "native_timeout")
                self.assertEqual((error["retryable"], error["uncertain"], error["ids"]),
                                 (False, True, {"pending_request_id": "R"}))
                self.assertNotIn("no approval was sent", json.dumps(frame))


class BrokerToolErrorTest(ServiceHarness):
    async def test_broker_startup_deadlines_are_transient_but_child_exit_is_not(self):
        for phase in ("lock", "readiness", "child-exit"):
            blocked = phase == "lock"
            clock = Mock(monotonic=Mock(side_effect=[0, 16] if blocked else [0, 1, 16]))
            with (self.subTest(phase=phase), patch.object(broker, "time", clock),
                  patch.object(broker, "lock_file", side_effect=BlockingIOError if blocked else broker.lock_file),
                  patch.object(broker, "rpc", AsyncMock(side_effect=FileNotFoundError)) as rpc,
                  patch.object(broker.asyncio, "sleep", AsyncMock()),
                  patch.object(broker.subprocess, "Popen") as popen):
                popen.return_value.poll.return_value = 1 if phase == "child-exit" else None
                with self.assertRaises(BridgeError) as caught:
                    await broker.ensure_broker(self.cfg)
                error = caught.exception
                self.assertEqual(popen.call_count, 0 if blocked else 1)
                self.assertEqual([c.args[1] for c in rpc.await_args_list], ["ping"] * (1 if blocked else 3))
                transient = phase != "child-exit"
                self.assertEqual(error.code, "transport_unavailable" if transient else "bridge_error")
                self.assertEqual((error.retryable, error.uncertain), (transient, False))

    async def test_startup_exceptions_do_not_bypass_broker_identity_or_access_checks(self):
        for version in ("2025-11-25", MCP_MODERN_VERSION):
            for cause, code, retryable in (
                (broker.identity_mismatch(), "broker_identity_mismatch", False),
                (PermissionError("Access denied"), "transport_unavailable", False),
                (ConnectionRefusedError("Disconnected"), "transport_unavailable", True),
                (TimeoutError("No ping reply"), "native_timeout", True),
            ):
                with self.subTest(version=version, cause=cause):
                    frame, starts, calls = await call(version, {"name": "codex_list"}, startup=cause)
                    self.assertEqual((starts, calls), (1, 0))
                    self.assertTrue(frame["result"]["isError"])
                    error = frame["result"]["structuredContent"]["error"]
                    self.assertEqual((error["code"], error["retryable"], error["uncertain"]), (code, retryable, False))

    async def test_review_selector_rejection_including_task_creation_returns_correctable_result(self):
        task = await self.until((await self.start_task())["id"], ("completed",))
        ids = {"task_id": task["id"], "operation_id": "review-key"}
        params = {"name": "codex_review", "arguments": {**ids, "commit": "a" * 40}}
        manager = ProtocolTasks(self.service)

        async def exchange(config, method, *, name, args):
            if method == "mcp_tasks":
                return await manager.handle(name, args)
            return await dispatch(self.service, name, args)

        changes = self.store.db.total_changes
        for version in MCP_VERSIONS:
            modes = ({}, {"extensions": {MCP_TASKS_EXTENSION: {}}}) if version == MCP_MODERN_VERSION else ({},)
            for caps in modes:
                with self.subTest(version=version, caps=caps):
                    # Receipt lookup requires dispatch. Older clients have
                    # always received tool results for these broker refusals.
                    frame, starts, calls = await call(version, params, exchange=exchange, caps=caps)
                    self.assertEqual((starts, calls), (1, 1))
                    result = frame["result"]
                    self.assertTrue(result["isError"])
                    error = json.loads(result["content"][0]["text"])["error"]
                    self.assertEqual((error["code"], error["ids"]), ("invalid_arguments", ids))
                    self.assertIn("argument commit does not apply", error["message"])
                    self.assertFalse(error["retryable"] or error["uncertain"])
                    if version >= "2025-06-18":
                        self.assertEqual(result["structuredContent"]["error"], error)
                    if version == MCP_MODERN_VERSION:
                        self.assertEqual(result["resultType"], "complete")
                    self.assertEqual(self.store.db.total_changes, changes)
