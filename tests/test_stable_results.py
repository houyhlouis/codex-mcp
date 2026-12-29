"""Public version-one fields, native extensions, task receipts and continuations."""

import base64
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp import mcp, mcp_modern
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_VERSIONS, MCP_MODERN_VERSION
from codex_local_mcp.evidence import artifact
from codex_local_mcp.operation_contracts import OPERATIONS
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.protocol_tasks import ProtocolTasks, TASK_TOOLS, read_execution
from codex_local_mcp.result_contracts import ERROR_RESULT, SUCCESS_SCHEMAS, output_schema
from codex_local_mcp.results import error_envelope, result_envelope
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, dispatch, validate
from tests.mcp_wire import RecordingMCP
from tests.test_result_contract import Draft202012Validator, check_result
from tests.test_service import ServiceHarness


ARCHIVE = Path(__file__).with_name("fixtures") / "audit-v0.4.0"


class EvidenceVariantTest(unittest.TestCase):
    def test_view_and_payload_agree_in_both_contracts(self):
        name = "codex_evidence"
        page = {"id": "T", "status": "completed"}
        common = {"task_id": "T", "turn_id": "U", "next_offset": None}
        replies = {
            "diff": {"view": "diff", "task_id": "T", "turn_id": "U", "diff_turn_id": "U",
                     "diff": "", "files": [], "source": "events"},
            "result": {**page, "view": "result", "result": {**common, "result_id": "R",
                        "evidence_completeness": {"complete": True, "gaps": []}}},
            "artifact": {**page, "view": "artifact", "artifact": {**common, "artifact_id": "A", "offset": 0}},
        }
        for kind, fields in replies.items():
            valid = result_envelope({**fields, "future_extension": ["allowed"]})
            check_result(name, valid)
            invalid = [{**valid, "view": view} for view in ("diff", "result", "artifact", "permissions", False, None)
                       if view != kind]
            if "view" in valid:
                invalid.append({k: v for k, v in valid.items() if k != "view"})
            # Each conflicting payload is well formed on its own.
            for other, reply in replies.items():
                if other != kind:
                    invalid.append({**valid, other: reply[other]})
            for schema in (BY_NAME[name]["outputSchema"], output_schema(name, expanded=True)):
                independent = Draft202012Validator(schema) if Draft202012Validator else None
                for bad in invalid:
                    with self.subTest(kind=kind, view=bad.get("view"), bodies=replies.keys() & bad.keys()):
                        with self.assertRaises(BridgeError):
                            validate(bad, schema)
                        if independent:
                            self.assertFalse(independent.is_valid(bad))


class ReleasedOutputTest(unittest.TestCase):
    def test_every_release_success_variant_retains_fields_or_translates_its_continuation(self):
        destinations = {"codex_delegate": "codex_send", "codex_usage": "codex_status", "codex_diff": "codex_evidence",
                        "codex_rename": "codex_organize", "codex_archive": "codex_organize",
                        "codex_models": "codex_options", "codex_skills": "codex_options", "codex_capabilities": "codex_options"}
        for tool in json.loads((ARCHIVE / "tools-list-full.json").read_bytes())["tools"]:
            name = tool["name"]
            previous = tool["outputSchema"]["anyOf"][0]
            for variant in previous.get("anyOf", [previous]):
                with self.subTest(name=name, variant=variant.get("required")):
                    required = set(variant.get("required", []))
                    target = destinations.get(name, name)
                    if name == "codex_review_request":
                        target = "codex_requests" if "kind" in required else "codex_prompt_human"
                    if name == "codex_sessions":
                        target = "codex_list" if "sessions" in required else "codex_import"
                    # Only the listing continuation changes. The numeric
                    # fields and raw native token remain in the v0.4 profiles.
                    continuation = {"codex_list": ("next_offset", "next_cursor"),
                                    "codex_subagents": ("next_offset", "nextCursor"),
                                    "codex_sessions": ("nextCursor", "next_cursor")}.get(name)
                    if continuation and continuation[0] in required:
                        required.remove(continuation[0])
                        required.add(continuation[1])
                    current = BY_NAME[target]["outputSchema"]["anyOf"][0]
                    choices = [set(current.get("required", [])) | set(branch.get("required", []))
                               for branch in current.get("anyOf", [{}])]
                    self.assertTrue(any(required <= fields for fields in choices))
                    for key, old in variant.get("properties", {}).items():
                        if continuation and key == continuation[0]:
                            self.assertNotIn(key, current["properties"])
                            self.assertEqual(current["properties"][continuation[1]], {"type": ["string", "null"]})
                            continue
                        new = current["properties"][key]
                        if "const" in old:
                            self.assertIs(new["const"], old["const"])
                        elif "anyOf" in old:
                            self.assertCountEqual(new["type"], [choice["type"] for choice in old["anyOf"]])
                        else:
                            self.assertEqual(new["type"], old["type"], key)


@unittest.skipUnless(Draft202012Validator, "Use an SDK environment for independent JSON Schema validation")
class PublishedSchemaTest(unittest.TestCase):
    def test_legacy_profiles_publish_the_original_standalone_output_schemas(self):
        for profile in (ToolProfile.V04_FULL, ToolProfile.V04_CORE):
            frozen = json.loads((ARCHIVE / f"tools-list-{profile.base}.json").read_bytes())["tools"]
            for version in MCP_VERSIONS:
                tools = catalog_for(version, profile)
                for old, tool in zip(frozen, tools, strict=True):
                    with self.subTest(profile=profile, version=version, name=tool["name"]):
                        self.assertEqual(old["name"], tool["name"])
                        if version < "2025-06-18":
                            self.assertNotIn("outputSchema", tool)
                            continue
                        schema = tool["outputSchema"]
                        self.assertEqual(schema, old["outputSchema"])
                        Draft202012Validator.check_schema(schema)
                        validator = Draft202012Validator(schema)
                        failure = error_envelope(BridgeError("Lost acknowledgement", code="native_timeout"))
                        validator.validate(failure)
                        for bad in (None, [], {}, {"ok": False, "result_version": 1},
                                    {**failure, "result_version": True}, {**failure, "result_version": 2},
                                    {**failure, "ok": 0}, {**failure, "error": []}):
                            self.assertFalse(validator.is_valid(bad))

    def test_every_published_output_and_expanded_contract_is_standalone(self):
        self.assertEqual(SUCCESS_SCHEMAS.keys(), OPERATIONS.keys())
        for profile in (ToolProfile.FULL, ToolProfile.CORE):
            for version in MCP_VERSIONS:
                for tool in catalog_for(version, profile):
                    with self.subTest(profile=profile, version=version, name=tool["name"]):
                        if version < "2025-06-18":
                            self.assertNotIn("outputSchema", tool)
                            continue
                        self.assertEqual(tool["outputSchema"], output_schema(tool["name"], profile=profile))
                        for schema in (tool["outputSchema"], output_schema(tool["name"], profile=profile, expanded=True)):
                            Draft202012Validator.check_schema(schema)
                            self.assertEqual(schema["type"], "object")
                            self.assertNotIn('"$ref"', json.dumps(schema))
                            valid = error_envelope(BridgeError("Lost acknowledgement", code="native_timeout"))
                            validator = Draft202012Validator(schema)
                            validator.validate(valid)
                            for bad in (None, [], {}, {"ok": False, "result_version": 1},
                                        {**valid, "result_version": True}, {**valid, "result_version": 2},
                                        {**valid, "ok": 0}, {**valid, "error": []}):
                                self.assertFalse(validator.is_valid(bad))
                            for missing in ERROR_RESULT["required"]:
                                partial = dict(valid["error"])
                                del partial[missing]
                                self.assertFalse(validator.is_valid({**valid, "error": partial}), missing)

    def test_expanded_error_checks_recovery_types_without_closing_native_extensions(self):
        valid = error_envelope(BridgeError("Possibly sent", code="operation_uncertain",
            ids={"operation_id": "K", "task_id": "T"}, details={"native": {"extension": [1, None]}}))
        check_result("codex_send", valid)
        check_result("codex_start", error_envelope(BridgeError("Pruned", code="operation_expired",
            ids={"operation_id": "K", "task_id": None})))
        wrong = {"code": 2, "message": ["rejected"], "retryable": "false", "uncertain": 1,
                 "next_steps": [{"tool": "codex_status"}], "ids": {"operation_id": 1}}
        validator = Draft202012Validator(output_schema("codex_send", expanded=True))
        for field, value in wrong.items():
            with self.subTest(field=field):
                bad = {**valid, "error": {**valid["error"], field: value}}
                self.assertFalse(validator.is_valid(bad))
                with self.assertRaises(BridgeError):
                    validate(bad["error"], ERROR_RESULT)

    def test_failed_native_turn_fields_remain_typed_when_the_error_is_present(self):
        failure = error_envelope(BridgeError("Native turn failed", code="native_rejected"))
        wrong = {"native_execution": 42, "turn_id": False, "operation_id": [], "thread_id": 4,
                 "result_id": True, "artifacts": "missing", "native_error": 1}
        for name in TASK_TOOLS:
            schema = output_schema(name, expanded=True)
            validator = Draft202012Validator(schema)
            validator.validate(failure)
            for field, invalid in wrong.items():
                with self.subTest(name=name, field=field):
                    value = {**failure, field: invalid}
                    self.assertFalse(validator.is_valid(value))
                    with self.assertRaises(BridgeError):
                        validate(value, schema)

    def test_native_list_and_action_variants_are_distinct_from_an_empty_reply(self):
        for name in ("codex_queue", "codex_terminals", "codex_status"):
            with self.subTest(name=name):
                for schema in (BY_NAME[name]["outputSchema"], output_schema(name, expanded=True)):
                    self.assertFalse(Draft202012Validator(schema).is_valid(result_envelope({})))
                if name != "codex_status":
                    check_result(name, result_envelope({"operation_id": "K", "future_detail": None}))

    def test_success_continuations_and_identities_reject_mistyped_values(self):
        for name, good, bad in (
            ("codex_start", {"id": "T", "status": "running", "thread_id": "N", "turn_id": "U",
                             "operation_id": "K"}, {"id": False}),
            ("codex_get", {"id": "T", "status": "idle", "turn_id": None}, {"turn_id": 7}),
            ("codex_evidence", {"id": "T", "status": "completed", "view": "result",
                "result": {"task_id": "T", "turn_id": "U", "result_id": "R", "next_offset": None,
                           "evidence_completeness": {"complete": True, "gaps": []}}}, {"result": {"result_id": 1}}),
            ("codex_evidence", {"id": "T", "status": "completed", "view": "artifact",
                "artifact": {"task_id": "T", "turn_id": "U", "artifact_id": "A", "offset": 0, "next_offset": None}},
                {"artifact": {"next_offset": False}}),
            ("codex_list", {"source": "bridge", "tasks": [], "next_cursor": None}, {"next_cursor": 1}),
            ("codex_list", {"source": "native", "sessions": [], "next_cursor": None}, {"source": "bridge"}),
            ("codex_requests", {"requests": [], "total": 0, "has_more": False, "next_cursor": None},
                               {"requests": [{"id": "R", "task_id": "T", "kind": 1}]}),
            ("codex_queue", {"data": [], "nextCursor": None}, {"nextCursor": False}),
            ("codex_terminals", {"data": [], "nextCursor": None}, {"data": 1}),
            ("codex_goal", {"goal": None}, {"goal": "active"}),
            ("codex_status", {"rateLimits": {}}, {"rateLimits": True}),
        ):
            with self.subTest(name=name, key=list(bad)):
                value = result_envelope({**good, "future_native_extension": [1]})
                check_result(name, value)
                if name == "codex_evidence":
                    key, = bad
                    bad = {key: {**value[key], **bad[key]}}
                for schema in (BY_NAME[name]["outputSchema"], output_schema(name, expanded=True)):
                    self.assertFalse(Draft202012Validator(schema).is_valid({**value, **bad}))
                    with self.assertRaises(BridgeError):
                        validate({**value, **bad}, schema)


class StableResultsTest(ServiceHarness):
    async def reply(self, profile, version, name, *, failed=False, **values):
        adapter = RecordingMCP()
        adapter.profile = profile
        modern = version == MCP_MODERN_VERSION
        module = mcp_modern if modern else mcp
        params = {"name": name, "arguments": values}
        if modern:
            params["_meta"] = {mcp_modern.META_VERSION: version, mcp_modern.META_CAPABILITIES: {}}
        else:
            adapter.version, adapter.ready = version, True

        async def broker(config, method, *, name, args):
            self.assertEqual(method, "tool")
            return await dispatch(self.service, name, args)

        with patch.object(module, "ensure_broker", AsyncMock()), patch.object(module, "rpc", broker):
            await adapter.handle({"jsonrpc": "2.0", "method": "tools/call", "id": "sample", "params": params})
        frame, = adapter.frames
        response = frame["message"]["result"]
        self.assertIs(response["isError"], failed)
        if modern:
            self.assertEqual(response["resultType"], "complete")
        text, = response["content"]
        self.assertEqual(text["type"], "text")
        value = json.loads(text["text"])
        self.assertIs(value["ok"], not failed)
        if version >= "2025-06-18":
            self.assertEqual(value, response["structuredContent"])
            if profile.legacy:
                tool = next(t for t in catalog_for(version, profile) if t["name"] == name)
                validate(value, tool["outputSchema"])
        else:
            self.assertNotIn("structuredContent", response)
        if name == "codex_get" and values.get("view") in ("result", "artifact"):
            name = "codex_evidence"
        check_result("codex_requests" if name == "codex_review_request" else name, value)
        return value

    async def test_real_truncation_pinned_evidence_offsets_and_errors_round_trip(self):
        task = await self.start_task()
        tid = task["id"]
        await self.until(tid, ("completed",))
        self.store.update("tasks", tid, {"summary": "雪" * 100000})
        data = "snow 雪".encode()
        ref = artifact(self.store.db, tid, task["turn_id"], data)
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    async def get(**args):
                        name = "codex_get" if profile.legacy or not args else "codex_evidence"
                        return await self.reply(profile, version, name, task_id=tid, **args)

                    snapshot = await get()
                    self.assertTrue(snapshot["truncated"])
                    self.assertIn("/summary", snapshot["truncated_fields"])
                    first = (await get(view="result", limit=1))["result"]
                    self.assertEqual(first["next_offset"], 1)
                    second = (await get(view="result", result_id=first["result_id"], offset=first["next_offset"]))["result"]
                    self.assertEqual(second["result_id"], first["result_id"])
                    self.assertIsNone(second["next_offset"])
                    self.assertIn(ref["artifact_id"], {entry["artifact_id"] for entry in second["artifacts"]})
                    part = (await get(view="artifact", artifact_id=ref["artifact_id"], limit=6))["artifact"]
                    remaining = (await get(view="artifact", artifact_id=part["artifact_id"], offset=part["next_offset"]))["artifact"]
                    self.assertIsNone(remaining["next_offset"])
                    self.assertEqual(base64.b64decode(part["data"]) + base64.b64decode(remaining["data"]), data)
                    missing = await get(view="artifact", artifact_id="missing", failed=True)
                    self.assertEqual(missing["error"]["code"], "artifact_not_found")
                    self.assertEqual(missing["error"]["ids"], {"artifact_id": "missing", "task_id": tid})

    async def test_pending_and_outcome_routing_fields_form_valid_followups(self):
        completed = await self.start_task("echo", path="finished", key="finished")
        await self.until(completed["id"], ("completed",))
        task = await self.start_task("parent")
        tid = task["id"]
        await self.until(tid, ("waiting",))
        for profile in ToolProfile:
            with self.subTest(profile=profile):
                async def call(name, **args):
                    return await self.reply(profile, MCP_MODERN_VERSION, name, **args)

                inbox = await call("codex_requests", task_id=tid)
                request, = inbox["requests"]
                self.assertEqual(request["kind"], "parent_question")
                selector = {"mode" if profile.legacy else "view": "details"}
                self.assertEqual(request["detail_tool"], "codex_review_request" if profile.legacy else "codex_requests")
                self.assertEqual(request["detail_arguments"], {**selector, "pending_request_id": request["pending_request_id"]})
                detail = await call(request["detail_tool"], **request["detail_arguments"], limit=12)
                self.assertFalse(detail["detail_complete"])
                self.assertEqual(detail["next_offset"], 12)
                self.assertEqual(detail["detail_arguments"], {**request["detail_arguments"], "offset": 12})
                next_page = await call(detail["detail_tool"], **detail["detail_arguments"])
                self.assertIsNone(next_page["next_offset"])
                self.assertEqual(json.loads(detail["detail"] + next_page["detail"])["id"], request["id"])
                outcome = await call("codex_events", task_ids=[tid, completed["id"]], view="outcome")
                entries = {item["id"]: item for item in outcome["outcomes"]}
                self.assertIsNone(entries[tid]["result_ref"])
                entry = entries[completed["id"]]
                self.assertEqual(entry["cursor"], outcome["cursors"][entry["id"]])
                ref = entry["result_ref"]
                self.assertTrue(ref["available"])
                frontend_call(ref["tool"], ref["arguments"], profile)
                result = (await call(ref["tool"], **ref["arguments"]))["result"]
                self.assertEqual(result["turn_id"], entry["turn_id"])

    async def test_ordinary_acknowledgement_and_terminal_projection_are_distinct(self):
        manager = ProtocolTasks(self.service)
        for prompt, state in (("echo", "completed"), ("fail", "failed")):
            with self.subTest(state=state):
                path = str(self.root / prompt)
                self.service.projects("create", path)
                args = {"workdir": path, "prompt": prompt, "operation_id": prompt}
                handle = await manager.create("codex_start", args)
                record = read_execution(self.store, handle["taskId"])
                await self.until(record["bridge_task_id"], (state,))
                acknowledgement = await dispatch(self.service, "codex_start", args)
                check_result("codex_start", acknowledgement)
                self.assertNotIn("native_execution", acknowledgement)
                terminal = (await manager.get(handle["taskId"]))["result"]
                self.assertIs(terminal["isError"], state == "failed")
                body = terminal["structuredContent"]
                self.assertEqual(body, json.loads(terminal["content"][0]["text"]))
                check_result("codex_start", body)
                self.assertEqual(body["native_execution"]["status"], state)
                for name in ("id", "thread_id", "turn_id", "operation_id"):
                    self.assertEqual(body[name], acknowledgement[name])
                self.assertTrue(body["result_id"])
