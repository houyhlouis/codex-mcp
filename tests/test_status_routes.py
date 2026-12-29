"""Health and account allowance share discovery, never a native call."""

import json
import unittest
from unittest.mock import patch

from codex_local_mcp import __version__
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.results import result_envelope
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch, validate
from tests.native_wire import RecordingAppServer
from tests.test_catalog_delivery import listing
from tests.test_event_observation import EventHarness
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_result
from tests.test_service import ServiceHarness


STATUS, USAGE = "codex_status", "codex_usage"
HEALTH, LIMITS = "account/read", "account/rateLimits/read"
CURRENT = (ToolProfile.FULL, ToolProfile.CORE)
SNAPSHOT = {"rateLimits": {"primary": None, "secondary": {"usedPercent": 17, "resetsAt": None},
                           "credits": None, "individualLimit": None},
            "rateLimitsByLimitId": None, "accountId": None, "ordinaryUsageAllowed": None,
            "rateLimitResetCredits": None, "rateLimitUpsell": None,
            "warnings": ["Usage data may be delayed."]}


class StatusContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_views_and_exact_frontend_boundaries(self):
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                with self.subTest(version=version, profile=profile):
                    frame, raw = await listing(profile, version, raw=True)
                    tools = {tool["name"]: tool for tool in frame["result"]["tools"]}
                    self.assertEqual(USAGE in tools, profile == ToolProfile.V04_FULL)
                    schema = tools[STATUS]["inputSchema"]
                    self.assertTrue(tools[STATUS]["annotations"]["readOnlyHint"])
                    self.assertEqual(frontend_call(STATUS, {}, profile), (STATUS, {"requests_limit": 50}))
                    if profile.legacy:
                        self.assertNotIn("view", schema["properties"])
                        for view in ("health", "limits"):
                            with self.assertRaises(BridgeError):
                                frontend_call(STATUS, {"view": view}, profile)
                        continue
                    self.assertNotIn(USAGE.encode(), raw)
                    self.assertNotIn(USAGE, instructions_for(profile))
                    self.assertIn("account limits", tools[STATUS]["description"])
                    self.assertIn("codex_get", tools[STATUS]["description"])
                    self.assertEqual(schema["properties"]["view"]["enum"], ["health", "limits"])
                    self.assertEqual(schema["properties"]["view"]["default"], "health")
                    self.assertFalse(schema["additionalProperties"])
                    self.assertEqual(set(schema["properties"]), {"view", "requests_cursor", "requests_limit"})
                    self.assertEqual(frontend_call(STATUS, {"view": "limits"}, profile), (USAGE, {}))
                    page = {"requests_cursor": "opaque", "requests_limit": 200}
                    self.assertEqual(frontend_call(STATUS, {"view": "health", **page}, profile), (STATUS, page))
                    for values in ({}, page, {"view": "health", **page}, {"view": "limits"}):
                        validate(values, schema)
                    for invalid in ({"view": "usage"}, {"view": None}, {"view": ["limits"]},
                                    {"requests_limit": 0}, {"requests_limit": 201}, {"requests_cursor": ""},
                                    {"view": "limits", "requests_cursor": "opaque"},
                                    {"view": "limits", "requests_limit": 50}, {"view": "limits", "requests_limit": 1},
                                    {"view": "limits", "task_id": "T"}, {"view": "limits", "operation_id": "K"}):
                        with self.assertRaises(BridgeError):
                            validate(invalid, schema)
                        with self.assertRaises(BridgeError):
                            frontend_call(STATUS, invalid, profile)

    async def test_hidden_routes_and_mixed_arguments_refused_before_broker_start(self):
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                invalid = [(STATUS, {"view": "limits", "requests_limit": 50}, "invalid_arguments")]
                if profile != ToolProfile.V04_FULL:
                    invalid.append((USAGE, {}, "tool_not_in_profile" if profile.legacy else "invalid_arguments"))
                for name, values, code in invalid:
                    with self.subTest(profile=profile, version=version, name=name):
                        frame, starts, sends = await call(version, {"name": name, "arguments": values}, profile=profile)
                        self.assertEqual((starts, sends), (0, 0))
                        failure = frame["error"]["data"] if "error" in frame else frame["result"]["structuredContent"]
                        self.assertEqual(failure["error"]["code"], code)
                        self.assertEqual(failure["error"]["ids"], {})

    def test_both_original_success_shapes_retain_their_required_fields(self):
        health = {"codex_version": "v", "state_schema_version": 11, "pending_requests": [],
                  "os_process_check": {}, "pending_requests_next_cursor": None}
        for expanded in (False, True):
            schema = output_schema(STATUS, expanded=expanded)
            if Draft202012Validator:
                Draft202012Validator.check_schema(schema)
            for body in (health, SNAPSHOT, {"rateLimits": {}}):
                check_result(STATUS, result_envelope(body))
            incomplete = [{k: value for k, value in health.items() if k != missing} for missing in health]
            if expanded:
                # Historical replies omit the bridge version. Validate its type
                # when present without changing the compact discovery schema.
                incomplete.append({**health, "bridge_version": 1})
            for bad in (*incomplete, {}, {"rateLimits": None}, {"rateLimits": []}, {"rateLimitsByLimitId": {}}):
                with self.assertRaises(BridgeError):
                    validate(result_envelope(bad), schema)
                if Draft202012Validator:
                    self.assertFalse(Draft202012Validator(schema).is_valid(result_envelope(bad)))


class StatusRecoveryTest(ServiceHarness):
    automatic_reconciliation = True

    async def test_reading_status_defers_claim_changes_until_active_use(self):
        task = await self.start_task()
        task_id = task["id"]
        await self.until(task_id, ("completed",))
        await self.reconciliation_idle()
        for profile in CURRENT:
            for view in ("health", "limits"):
                with self.subTest(profile=profile, view=view):
                    await self.service.backend.close()
                    self.store.claim(task_id, "uncertain", "uncertain", {"reason": "schema_upgrade"})
                    before = self.store.claims(task_id=task_id)
                    self.assertTrue(before)
                    writes = self.store.db.total_changes
                    result = await dispatch(self.service, *frontend_call(STATUS, {"view": view}, profile))
                    self.assertIn("bridge_version" if view == "health" else "rateLimits", result)
                    await self.reconciliation_idle()
                    self.assertEqual(self.store.claims(task_id=task_id), before)
                    self.assertEqual(self.store.db.total_changes, writes)
                    self.assertFalse(self.service.trust.verified(self.service.task(task_id)))

                    # The reader is already running. Active use must still
                    # perform the delayed startup check without loading a chat.
                    await self.service.ensure_backend()
                    await self.reconciliation_idle()
                    self.assertFalse(self.store.claims(task_id=task_id))
                    self.assertNotIn(task_id, self.service.loaded)

        recovered = await self.service.resume(task_id)
        self.assertEqual(recovered["thread_id"], task["thread_id"])
        self.assertTrue(self.service.trust.verified(self.service.task(task_id)))


class AccountReadsTest(EventHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.backend = self.service.backend = RecordingAppServer(self.cfg, self.service.on_message, self.service.on_exit)
        await self.service.ensure_backend()
        self.backend.frames.clear()
        self.override = self.state / "fixture-rate-limits.json"

    def native_calls(self):
        return [(f["message"]["method"], f["message"].get("params"))
                for f in self.backend.frames if f["direction"] == "outbound"]

    async def read(self, profile, values, *, version=MCP_MODERN_VERSION, failed=False, name=STATUS):
        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "tool")
            return await dispatch(self.service, name, args)

        frame, starts, sends = await call(version, {"name": name, "arguments": values},
            profile=profile, caps={"extensions": {MCP_TASKS_EXTENSION: {}}}, exchange=exchange)
        self.assertEqual((starts, sends), (1, 1), frame)
        result = frame["result"]
        self.assertIs(result["isError"], failed)
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
            tool = next(t for t in catalog_for(version, profile) if t["name"] == name)
            validate(body, tool["outputSchema"])
        if version == MCP_MODERN_VERSION:
            self.assertEqual(result["resultType"], "complete")
        check_result(STATUS, body)
        return body

    async def test_account_snapshot_and_legacy_read_are_identical_without_work_or_inbox_reads(self):
        self.override.write_text(json.dumps({"result": SNAPSHOT}), encoding="utf-8")
        writes = self.store.db.total_changes
        for version in MCP_VERSIONS:
            legacy = await self.read(ToolProfile.V04_FULL, {}, name=USAGE, version=version)
            self.assertEqual(legacy, result_envelope(SNAPSHOT))
            for profile in CURRENT:
                with self.subTest(profile=profile, version=version):
                    self.assertEqual(await self.read(profile, {"view": "limits"}, version=version), legacy)
        self.assertEqual(self.native_calls(), [(LIMITS, {})] * (3 * len(MCP_VERSIONS)))
        self.assertEqual(self.store.db.total_changes, writes)

    async def test_health_distinguishes_bridge_cli_and_schema_versions_without_private_diagnostics(self):
        for version in MCP_VERSIONS:
            for profile in CURRENT:
                for values in ({}, {"view": "health"}):
                    with self.subTest(version=version, profile=profile, values=values):
                        health = await self.read(profile, values, version=version)
                        self.assertEqual(health["bridge_version"], __version__)
                        self.assertEqual(health["codex_version"], self.backend.version)
                        self.assertEqual(health["state_schema_version"], self.store.schema_version)
                        self.assertFalse({"pid", "fingerprint", "fingerprint_inputs", "environment_identity",
                                          "account", "accountId"} & health.keys())
        self.assertEqual(self.native_calls(), [(HEALTH, {"refreshToken": False})] * (4 * len(MCP_VERSIONS)))

    async def test_status_does_not_schedule_recovery_for_a_held_turn(self):
        task = await self.start_task("hold")
        for view in ("health", "limits"):
            with self.subTest(view=view):
                await self.backend.close()
                self.assertTrue(self.store.claims(task_id=task["id"]))
                with patch.object(self.service, "schedule_reconciliation") as scheduled:
                    await self.read(ToolProfile.FULL, {"view": view})
                    scheduled.assert_not_called()
                    await self.service.ensure_backend()
                    scheduled.assert_called_once_with(task["id"])

    async def test_inbox_and_sign_in_continue_when_limits_are_unavailable(self):
        self.task("parent")
        self.pending("parent", "R1")
        self.pending("parent", "R2")
        self.backend.method_errors[LIMITS] = {"code": -32601, "message": "Method not found"}
        first = await self.read(ToolProfile.CORE, {"requests_limit": 1})
        self.assertEqual(self.native_calls(), [(HEALTH, {"refreshToken": False})])
        self.assertEqual(first["pending_requests"][0]["pending_request_id"], "R1")
        self.assertTrue(first["pending_requests_has_more"])
        for profile in CURRENT:
            error = (await self.read(profile, {"view": "limits"}, failed=True))["error"]
            self.assertEqual(error["code"], "optional_native_capability_unavailable")
            self.assertEqual((error["method"], error["ids"]), (LIMITS, {}))
            self.assertFalse(error["uncertain"] or error["retryable"])
        second = await self.read(ToolProfile.FULL, {"view": "health", "requests_limit": 1,
                                 "requests_cursor": first["pending_requests_next_cursor"]})
        self.assertEqual(second["pending_requests"][0]["pending_request_id"], "R2")
        self.assertIsNone(second["pending_requests_next_cursor"])
        self.assertTrue(second["signed_in"])
        self.assertIn(LIMITS, second["unavailable_optional_methods"])
        self.assertNotIn("rateLimits", second)
        self.assertEqual(self.native_calls(), [(HEALTH, {"refreshToken": False}), (LIMITS, {}),
                                               (HEALTH, {"refreshToken": False})])

    async def test_invalid_native_snapshots_fail_without_replacing_health_or_disabling_future_reads(self):
        for malformed in ({}, {"rateLimits": None}, {"rateLimits": []}):
            self.override.write_text(json.dumps({"result": malformed}), encoding="utf-8")
            error = (await self.read(ToolProfile.CORE, {"view": "limits"}, failed=True))["error"]
            self.assertEqual(error["code"], "native_protocol_incompatible")
            self.assertEqual(error["method"], LIMITS)
        self.override.unlink()
        self.backend.method_errors[HEALTH] = {"code": -32601, "message": "Method not found"}
        status = await self.read(ToolProfile.FULL, {})
        self.assertIsNone(status["signed_in"])
        self.assertIsNone(status["authentication_type"])
        self.assertEqual(status["account_error"]["method"], HEALTH)
        limits = await self.read(ToolProfile.CORE, {"view": "limits"})
        self.assertEqual(limits["rateLimits"]["primary"]["usedPercent"], 10)
        self.assertEqual([method for method, _ in self.native_calls()], [LIMITS] * 3 + [HEALTH, LIMITS])
