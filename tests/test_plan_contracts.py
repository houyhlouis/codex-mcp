"""Plan preflight, launch controls and receipt recovery at the public boundary."""

import hashlib
import json
import unittest
from unittest.mock import patch

from codex_local_mcp import broker, plans, tools
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.operation_contracts import OPERATIONS, effective_hints
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.security import BridgeError
from tests.history import ToolProfile, catalog_for, check, frontend_call, instructions_for, public_route
from tests.history.dispatch import dispatch as archived_dispatch
from tests import test_legacy_catalog as legacy
from tests.helpers import stop_test_broker
from tests.test_catalog_clarity import calls
from tests.test_mcp import Client
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_result, check_schema
from tests.test_service import ServiceHarness


NAME = "codex_plans"
TASKS = {"extensions": {MCP_TASKS_EXTENSION: {}}}
START = {"id": "a", "action": "start", "prompt": "Inspect", "target": {"project_id": "P1"}}
REVIEW = {"id": "b", "action": "review", "target": {"node": "a"}, "after": ["a"]}
SETTINGS = {"access": "read", "approval_mode": "ask", "collaboration_mode": "plan",
            "model": "small", "effort": "low", "service_tier": "priority"}


def graph(*nodes):
    return {"version": 1, "name": "Inspect", "nodes": list(nodes)}


def reject(test, value, schema):
    with test.assertRaises(BridgeError, msg=value):
        tools.validate(value, schema)
    if Draft202012Validator:
        test.assertFalse(Draft202012Validator(schema).is_valid(value), value)


class PlanSchemaTest(unittest.TestCase):
    def test_only_current_full_offers_keyless_preview_and_submit_stays_keyed(self):
        op = OPERATIONS[NAME]
        self.assertEqual({k: (v.effect, v.keyed) for k, v in op.choices.items()}, {
            "validate": ("read", False), "inspect": ("read", False), "list": ("read", False),
            "submit": ("schedule", True), "cancel": ("interrupt", True)})
        preview = op.choices["validate"].example
        for profile in ToolProfile:
            examples = [args for name, args in calls(instructions_for(profile)) if name == NAME]
            self.assertEqual(examples, [preview] if profile is ToolProfile.FULL else [])
            if profile != ToolProfile.FULL:
                with self.assertRaises(ValueError):
                    public_route(NAME, "validate", profile)
                with self.assertRaises(BridgeError):
                    frontend_call(NAME, preview, profile)
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    tools_by_name = {t["name"]: t for t in catalog_for(version, profile)}
                    if profile.base == "core":
                        self.assertNotIn(NAME, tools_by_name)
                        continue
                    descriptor = tools_by_name[NAME]
                    schema = descriptor["inputSchema"]
                    if profile.legacy:
                        self.assertEqual(schema, legacy.FROZEN["full"][0]["inputSchema"])
                        reject(self, preview, schema)
                        continue
                    self.assertFalse(effective_hints(descriptor.get("annotations"))["readOnlyHint"])
                    self.assertIn("without saving or running", descriptor["description"])
                    self.assertIn("conflicts", schema["properties"]["action"]["description"])
                    spec = schema["properties"]["spec"]
                    self.assertIn("65536 UTF-8 bytes", spec["description"])
                    fields = spec["properties"]["nodes"]["items"]["properties"]
                    self.assertIn("Start only", fields["settings"]["description"])
                    self.assertIn("Nonempty for start/send", fields["prompt"]["description"])
                    self.assertIn("16384 UTF-8 bytes", fields["prompt"]["description"])
                    check_schema(preview, schema)
                    self.assertEqual(frontend_call(NAME, preview, profile), (NAME, preview))
                    for bad in ({"action": "validate"}, {**preview, "operation_id": "unused"},
                                {**preview, "request_id": "unused"}, {**preview, "plan_id": "a" * 64},
                                {**preview, "action": "submit"}, {"action": "cancel", "plan_id": "a" * 64},
                                {**preview, "action": "launch"}, {**preview, "legacy_plan": True}):
                        reject(self, bad, schema)
                        with self.assertRaises(BridgeError):
                            check(op, tools.arguments(NAME, bad))
        error = BridgeError("Lost reply", code="transport_unavailable")
        self.assertTrue(tools.tool_failure(error, NAME, preview)["error"]["retryable"])

    def test_prompts_and_start_settings_match_both_validators_and_the_graph_owner(self):
        valid = [graph(START), graph({**START, "settings": SETTINGS}, REVIEW),
                 graph(START, {**REVIEW, "prompt": ""}),
                 graph({**START, "prompt": " "}, {**REVIEW, "action": "send", "prompt": "\n"}),
                 graph(START, {**REVIEW, "action": "send", "prompt": "x"})]
        for key, values in (("access", ("read", "write")), ("approval_mode", ("inherit", "ask", "approve_for_me")),
                            ("collaboration_mode", ("default", "plan"))):
            valid.extend(graph({**START, "settings": {key: value}}) for value in values)
        invalid = [graph({**START, "settings": settings}) for settings in (
            {}, None, [], False, {"access": "admin"}, {"approval_mode": "never"}, {"collaboration_mode": "auto"},
            {"budget": {}}, {"skills": ["skill"]}, {"output_schema": {}}, {"access": "read", "workdir": "/other"})]
        for key in ("model", "effort", "service_tier"):
            valid.extend(graph({**START, "settings": {key: value}}) for value in ("x", "m" * 128))
            invalid.extend(graph({**START, "settings": {key: value}})
                           for value in ("", "  ", "x\n", "x\x00", "m" * 129, True, None, 1, {}))
        for action in ("send", "review"):
            invalid.append(graph(START, {**REVIEW, "action": action, "prompt": "Check", "settings": SETTINGS}))
        invalid.append(graph({**START, "prompt": ""}))
        for handoff in (True, False):
            invalid.append(graph(START, {**REVIEW, "action": "send", "prompt": "", "handoff": handoff}))
            invalid.append(graph(START, {**START, "id": "b", "after": ["a"], "prompt": "", "handoff": handoff}))
        for bad in invalid:
            with self.assertRaises(plans.PlanError):
                plans.validate(bad)
        for version in MCP_VERSIONS:
            schema = next(t["inputSchema"] for t in catalog_for(version, "full") if t["name"] == NAME)
            for extra in ({"action": "validate"}, {"action": "submit", "operation_id": "K"}):
                for spec in valid:
                    for value in (spec, plans.validate(spec)):
                        args = {**extra, "spec": value}
                        check_schema(args, schema)
                        check(OPERATIONS[NAME], frontend_call(NAME, args, "full")[1])
                for spec in invalid:
                    with self.subTest(version=version, action=extra["action"], spec=spec):
                        args = {**extra, "spec": spec}
                        reject(self, args, schema)
                        with self.assertRaises(BridgeError) as caught:
                            check(OPERATIONS[NAME], tools.arguments(NAME, args))
                        self.assertEqual(caught.exception.details["plan_error"], "invalid_plan")


class PlanRouteTest(ServiceHarness):
    async def exchange(self, config, method, *, name, args):
        self.assertEqual(name, NAME)
        self.assertIn(method, ("tool", "v04_plans"))
        return await archived_dispatch(self.service, name, args, legacy_plan=method == "v04_plans")

    async def invoke(self, version, profile, values, *, local=False):
        frame, starts, calls = await call(version, {"name": NAME, "arguments": values},
                                           profile=profile, caps=TASKS, exchange=self.exchange)
        self.assertEqual((starts, calls), (0, 0) if local else (1, 1))
        if "error" in frame:
            self.assertTrue(local)
            return frame["error"]["data"]
        result = frame["result"]
        value = json.loads(result["content"][0]["text"])
        if version == MCP_MODERN_VERSION:
            self.assertEqual(result["resultType"], "complete")
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], value)
        else:
            self.assertNotIn("structuredContent", result)
        check_result(NAME, value)
        return value

    async def test_preview_is_an_inline_read_and_has_no_receipt_or_prompt(self):
        start = {**START, "target": {"workdir": str(self.root)}, "settings": SETTINGS}
        values = {"action": "validate", "spec": graph(start, REVIEW)}
        before = self.store.db.total_changes
        with patch.object(self.service, "operation") as operation:
            for version in MCP_VERSIONS:
                for profile in ToolProfile:
                    with self.subTest(profile=profile, version=version):
                        hidden = profile is not ToolProfile.FULL
                        data = await self.invoke(version, profile, values, local=hidden)
                        if hidden:
                            expected = "invalid_arguments" if profile.legacy and profile.base == "full" else "tool_not_in_profile"
                            self.assertEqual(data["error"]["code"], expected)
                            continue
                        self.assertTrue(data["ok"])
                        self.assertFalse({"operation_id", "request_id", "request_id_kind", "spec"} & data.keys())
                        self.assertNotIn(START["prompt"], json.dumps(data))
                        self.assertEqual(data["nodes"][1]["settings"], SETTINGS)
                        for key in ("operation_id", "request_id"):
                            bad = await self.invoke(version, profile, {**values, key: "key"}, local=True)
                            self.assertEqual(bad["error"]["code"], "invalid_arguments")
                        overlap = graph(start, {**start, "id": "b"})
                        bad = await self.invoke(version, profile, {**values, "spec": overlap})
                        self.assertEqual(bad["error"]["plan_error"], "same_workspace_parallel")
                        self.assertNotIn("operation_id", bad["error"]["ids"])
                        for expanded in (False, True):
                            schema = output_schema(NAME, expanded=expanded)
                            for field in ("plan_id", "nodes", "conflicts", "existing", "max_parallel"):
                                reject(self, {k: v for k, v in data.items() if k != field}, schema)
                            reject(self, {**data, "operation_id": "never"}, schema)
                            reject(self, {**data, "spec": values["spec"]}, schema)
                        for field in ("scope", "after", "start_node", "settings"):
                            node = {k: v for k, v in data["nodes"][0].items() if k != field}
                            reject(self, {**data, "nodes": [node]}, output_schema(NAME, expanded=True))
            operation.assert_not_called()
        self.assertEqual(self.store.db.total_changes, before)

    async def test_prompt_byte_refusals_include_counts_and_node_without_echoing_text(self):
        schema = tools.BY_NAME[NAME]["inputSchema"]
        with patch.object(self.service.backend, "call") as native:
            for index, prompt in enumerate(("A" * 16385, "雪" * 6000, "界" * 21846, '"' * 16385)):
                for action in ("validate", "submit"):
                    with self.subTest(action=action, characters=len(prompt)):
                        node = {**START, "id": "oversize", "prompt": prompt}
                        args = {"action": action, "spec": graph(node)}
                        if action == "submit":
                            args["operation_id"] = f"oversize-{index}"
                        if len(prompt) <= plans.PROMPT_BYTES:
                            check_schema(args, schema)
                        else:
                            reject(self, args, schema)
                        result = await self.invoke(MCP_MODERN_VERSION, "full", args)
                        error = result["error"]
                        self.assertEqual((error["code"], error["plan_error"]), ("invalid_arguments", "too_large"))
                        self.assertEqual(error["node_id"], "oversize")
                        count = len(prompt.encode("utf-8"))
                        self.assertEqual((error["observed_bytes"], error["allowed_bytes"]), (count, plans.PROMPT_BYTES))
                        self.assertIn(f"{count} UTF-8 bytes", error["message"])
                        self.assertNotIn(prompt[:100], error["message"])
            native.assert_not_called()

    async def test_release_rejections_conflicts_and_tombstones_win_before_new_settings_checks(self):
        db = self.store.db
        failure = BridgeError("Unknown node fields are not supported.", code="invalid_arguments",
                              details={"plan_error": "invalid_plan"})
        rejected = json.dumps({"error": str(failure), "operation_rejected": True, "error_data": failure.as_dict()})
        for key, settings in (("known", SETTINGS), ("invalid", {})):
            spec = graph({**START, "settings": settings})
            # The released broker included both page defaults in its old digest.
            old = {"action": "submit", "request_id": key, "spec": spec, "offset": 0, "limit": 20}
            digest = hashlib.sha256(json.dumps([NAME, old], sort_keys=True).encode()).hexdigest()
            db.execute("INSERT INTO operations VALUES (?,?,'done',?,NULL)", (key, digest, rejected))
            db.execute("INSERT INTO operation_tombstones VALUES (?,?,NULL,1)", ("expired-" + key, digest))
            before = db.total_changes
            with patch.object(self.service, "_admit", side_effect=AssertionError("new operation")):
                for profile, alias in (("full", "operation_id"), ("v0.4-full", "request_id")):
                    args = {"action": "submit", "spec": spec, alias: key}
                    for version in MCP_VERSIONS:
                        with self.subTest(key=key, profile=profile, version=version):
                            saved = await self.invoke(version, profile, args)
                            self.assertEqual(saved["error"]["message"], str(failure))
                            changed = await self.invoke(version, profile, {**args, "spec": graph(START)})
                            self.assertEqual(changed["error"]["code"], "operation_conflict")
                            expired = await self.invoke(version, profile, {**args, alias: "expired-" + key})
                            self.assertEqual(expired["error"]["code"], "operation_expired")
            self.assertEqual(db.total_changes, before)

    async def test_old_empty_prompt_returns_its_terminal_receipt_without_admitting_new_work(self):
        # v0.4.0 (5549887) accepted an empty prompt and then failed the start.
        # Preserve that submission's fingerprint, plan ID and terminal fields.
        start = {**START, "prompt": "", "target": {"project_id": "48a67c1b-1035-5d35-8507-7fc4dd5c3764"}}
        spec = graph(start)
        identity = "13ce8cae8d94f735d259d3f980414e5f3e7a6a952197777a97cf63d3d46e10c9"
        digest = "79baf8d905f76f12a20295dda6c47a2ab22fd77eeaf4a5ef89d83810b384c584"
        saved = {"action": "submit", "plan_id": identity, "done": True, "outcome": "failed",
                 "nodes": [{"id": "a", "status": "failed", "operation_id": f"plan:{identity}:a:0",
                            "reason": "invalid_arguments"}], "next_steps": []}
        db = self.store.db
        db.execute("INSERT INTO operations VALUES ('empty',?,'done',?,NULL)", (digest, json.dumps(saved)))
        self.assertEqual(plans.plan_id(spec), identity)
        before = db.total_changes
        with (patch.object(self.service, "_admit", side_effect=AssertionError("new operation")),
              patch.object(self.service, "plans", side_effect=AssertionError("plan dispatched"))):
            for profile, alias in (("full", "operation_id"), ("v0.4-full", "request_id")):
                for version in MCP_VERSIONS:
                    with self.subTest(version=version, profile=profile):
                        args = {"action": "submit", "spec": spec, alias: "empty"}
                        replay = await self.invoke(version, profile, args)
                        self.assertEqual(replay, {**saved, "ok": True, "result_version": 1,
                                                 "operation_id": "empty", "request_id_kind": "operation"})
                        changed = await self.invoke(version, profile, {**args, "spec": graph({**start, "prompt": "x"})})
                        self.assertEqual(changed["error"]["code"], "operation_conflict")
                        for invalid in (spec, graph(START, {**REVIEW, "action": "send", "prompt": ""})):
                            bad = await self.invoke(version, profile, {**args, alias: "fresh", "spec": invalid})
                            self.assertEqual(bad["error"]["plan_error"], "invalid_plan")
                            if profile == "full":
                                bad = await self.invoke(version, profile, {"action": "validate", "spec": invalid})
                                self.assertEqual(bad["error"]["plan_error"], "invalid_plan")
        self.assertEqual(db.total_changes, before)


class PlanTransportTest(unittest.IsolatedAsyncioTestCase):
    setUp = legacy.ProfileTransportTest.setUp
    launch = legacy.ProfileTransportTest.launch
    cli_call = legacy.ProfileTransportTest.cli_call

    async def test_cli_and_stdio_share_exact_receipts_but_legacy_cannot_launch_with_settings(self):
        self.addAsyncCleanup(stop_test_broker, self.config)
        spec = graph({**START, "target": {"workdir": str(self.project)}, "settings": {"access": "read"}})
        preview = await self.cli_call(NAME, {"action": "validate", "spec": spec})
        check_result(NAME, preview)
        self.assertFalse(preview["existing"])
        legacy_args = {"action": "submit", "request_id": "K", "spec": spec}
        denied = await self.cli_call(NAME, legacy_args, "v0.4-full", failure=True)
        self.assertIn("--tool-profile full", denied)
        self.assertEqual((await self.cli_call(NAME, {"action": "list"}))["plans"], [])
        client = Client(self.path)
        await client.start(tool_profile="v0.4-full")
        self.addAsyncCleanup(client.close)
        submitted = await self.cli_call(NAME, {"action": "submit", "operation_id": "K", "spec": spec})
        self.assertEqual(submitted["plan_id"], preview["plan_id"])
        check_result(NAME, submitted)
        for alias in ({"request_id": "K"}, {"operation_id": "K"}, {"operation_id": "K", "request_id": "K"}):
            args = {"action": "submit", "spec": spec, **alias}
            self.assertEqual(await client.tool(NAME, **args), submitted)
        for args, code in (({**legacy_args, "request_id": "new"}, "invalid_arguments"),
                           ({**legacy_args, "spec": graph(START)}, "operation_conflict"),
                           ({"action": "validate", "spec": spec}, "invalid_arguments")):
            frame = await client.request("tools/call", {"name": NAME, "arguments": args})
            self.assertEqual(legacy.error_code(frame), code)
        for args in ({"action": "validate", "spec": spec}, {"action": "list"},
                     {"action": "cancel", "plan_id": preview["plan_id"], "request_id": "wrong"}):
            with self.assertRaises(BridgeError) as error:
                await archived_dispatch(None, NAME, args, legacy_plan=True)
            self.assertEqual(error.exception.code, "invalid_arguments")
            with self.assertRaisesRegex(BridgeError, "Unknown broker operation"):
                await broker.rpc(self.config, "v04_plans", name=NAME, args=args)
        with self.assertRaisesRegex(BridgeError, "Unknown broker operation"):
            await broker.rpc(self.config, "v04_plans", name="codex_start", args={})
        self.assertTrue((await self.cli_call(NAME, {"action": "validate", "spec": spec}))["existing"])
