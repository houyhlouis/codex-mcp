"""Characterize v0.4.0 workflow defects with temporary SQLite and fake Codex.

When repairing a finding, assert the intended behavior in its live probe.
Keep the release observations and input data unchanged for comparison.
"""

import asyncio
import hashlib
import json
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp import mcp
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_presentation import review_form
from codex_local_mcp.operation_contracts import OPERATIONS, effective_hints
from codex_local_mcp.results import encoded_size
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, validate
from tests.history import ToolProfile
from tests.history.dispatch import dispatch
from tests.history.transport import invoke_tool
from tests.contract_clients import route
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer, wait_for
from tests.test_catalog_delivery import field_schema, listing
from tests.test_service import ServiceHarness

try:
    from jsonschema import Draft202012Validator
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    Draft202012Validator = None


CORPUS = Path(__file__).with_name("fixtures") / "audit-v0.4.0" / "findings-workflows.json"
FINDINGS = json.loads(CORPUS.read_bytes())


class AuditCorpusTest(unittest.TestCase):
    def test_frozen_workflow_findings(self):
        self.assertEqual(hashlib.sha256(CORPUS.read_bytes()).hexdigest(),
                         "397bb564b43e5735b6b5b800fe0dbc7db89c0e7f42ff435c5f516cf448ddb2a2")
        self.assertEqual(set(FINDINGS), {f"F{i:02}" for i in range(9, 31)})
        # Use canonical IDs even under filtered or top-level discovery.
        loader = unittest.TestLoader()
        prefix = f"tests.{Path(__file__).stem}."
        probes = {f"{prefix}{cls.__name__}.{method}" for cls in (AuditWorkflowTest, AuditFrontendTest, AuditCorpusTest)
                  for method in loader.getTestCaseNames(cls) if method != "test_frozen_workflow_findings"}
        referenced = {name for finding in FINDINGS.values() for name in finding.get("tests", [])}
        self.assertEqual({name for name in referenced if name.startswith(prefix)}, probes)

    def test_f14_f17_frozen_descriptors(self):
        tools = json.loads(CORPUS.with_name("tools-list-full.json").read_bytes())["tools"]
        counts = Counter(field.get("description") for tool in tools
                         for field in tool["inputSchema"]["properties"].values())
        self.assertEqual({
            "fields": counts.total(), "described": counts.total() - counts[None], "missing": counts[None],
            "repeated": {name: total for name, total in counts.items() if name and total >= 5},
        }, FINDINGS["F14"]["observed"])
        successes = {tool["name"]: tool["outputSchema"]["anyOf"][0] for tool in tools}
        failures = [tool["outputSchema"]["anyOf"][1]["properties"]["error"] for tool in tools]
        self.assertEqual({
            "id_status_only_required": sum(s.get("required") == ["id", "status"] for s in successes.values()),
            "open_success": sorted(name for name, s in successes.items()
                                   if s == {"type": "object", "properties": {"ok": {"const": True}}}),
            "generic_error_objects": failures.count({"type": "object"}),
        }, FINDINGS["F17"]["observed"])
        current = [field for tool in BY_NAME.values() for field in tool["inputSchema"]["properties"].values()]
        self.assertGreaterEqual(sum(bool(field.get("description")) for field in current) * 10, len(current) * 9)
        for name, tool in BY_NAME.items():
            with self.subTest(tool=name):
                self.assertNotIn("request_id", tool["inputSchema"]["properties"])
                success, error = tool["outputSchema"]["anyOf"]
                self.assertGreater(len(success["properties"].keys() - {"ok"}), 0)
                self.assertLessEqual({"code", "message", "retryable", "uncertain", "next_steps", "ids"},
                                     set(error["properties"]["error"]["required"]))


class AuditFrontendTest(unittest.IsolatedAsyncioTestCase):
    async def test_f21_inflight_requests(self):
        server = mcp.MCP(None)
        started, all_started, hold = set(), asyncio.Event(), asyncio.Event()
        active, rejected = [], []

        async def handle(message):
            started.add(message["id"])
            if len(started) == mcp.ORDINARY_REQUESTS:
                all_started.set()
            await hold.wait()

        async def write(message):
            rejected.append(message)

        async def lines(stream):
            for i in range(64):
                yield json.dumps({"jsonrpc": "2.0", "method": "ping", "id": i}).encode()
            await all_started.wait()
            active.extend(server.requests.values())
            # EOF exercises the router's own cancellation and cleanup.

        with (patch.object(mcp, "stdio_lines", lines), patch.object(server, "handle", handle),
              patch.object(server, "write", write)):
            await asyncio.wait_for(server.run(), 5)
        observed = FINDINGS["F21"]["observed"]
        self.assertEqual(len(active), mcp.ORDINARY_REQUESTS)
        self.assertLess(len(active), observed["active"])
        self.assertEqual(started, set(range(mcp.ORDINARY_REQUESTS)))
        self.assertEqual([message["id"] for message in rejected], list(range(mcp.ORDINARY_REQUESTS, 64)))
        for message in rejected:
            error = message["error"]["data"]["error"]
            self.assertEqual((error["code"], error["retryable"], error["uncertain"]),
                             ("frontend_overloaded", True, False))
        self.assertTrue(all(task.cancelled() for task in active))
        self.assertEqual(len(server.requests), observed["after_eof"])


class AuditWorkflowTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    def outbound(self, method=None):
        return [frame["message"] for frame in self.service.backend.frames
                if frame["direction"] == "outbound" and frame["message"].get("method") == method]

    async def test_f09_form_authority(self):
        task = await self.start_task("hold")
        scope = {"threadId": task["thread_id"], "turnId": task["turn_id"]}
        expected = FINDINGS["F09"]["observed"]

        async def ask(rpc_id, key, field):
            schema = {"type": "object", "properties": {key: field}, "required": [key]}
            await self.service.on_message({"id": rpc_id, "method": "mcpServer/elicitation/request",
                "params": {**scope, "mode": "form", "serverName": "fixture", "message": "Offline",
                           "requestedSchema": schema}})
            request, = self.service.requests(task["id"])
            return request

        text = {"type": "string"}
        nested = {"type": "object", "properties": {"name": text}, "required": ["name"]}
        for rpc_id, (key, field, value) in enumerate((
            ("password", text, "synthetic-only"), ("nested", nested, {"name": "Ada"}), ("ordinary", text, "blue")
        ), 101):
            with self.subTest(key=key):
                request = await ask(rpc_id, key, field)
                form, convert, reason = review_form(request)
                if key == "ordinary":
                    self.assertEqual(form["requestedSchema"]["properties"][key], field)
                else:
                    self.assertEqual((form, convert), (None, None))
                    self.assertIn("native Codex", reason)
                    self.assertNotIn("requestedSchema", request["params"])
                response = {"action": "accept", "content": {key: value}}
                args = {"pending_request_id": request["id"], "response": response}
                with self.assertRaises(BridgeError) as denied:
                    await dispatch(self.service, "codex_respond", args)
                self.assertEqual(denied.exception.code, expected["relay_off"] if key == "ordinary" else "invalid_response")
                self.assertFalse(any(msg["id"] == rpc_id for msg in self.outbound()))
                with patch.object(self.service, "config", replace(self.cfg, approval_relay=True)):
                    if key != "ordinary":
                        with self.assertRaises(BridgeError) as blocked:
                            await dispatch(self.service, "codex_respond", args)
                        self.assertEqual(blocked.exception.code, "invalid_response")
                        self.assertFalse(any(msg["id"] == rpc_id for msg in self.outbound()))
                        await self.service.respond(request["id"], {"action": "cancel"})
                        self.assertEqual(self.outbound()[-1], {"id": rpc_id, "result": {"action": "cancel", "content": None}})
                        continue
                    result = await dispatch(self.service, "codex_respond", args)
                self.assertEqual(result["receipt"]["decision_source"], "operator_relay")
                self.assertEqual(result["receipt"]["decision"], expected[key]["relay"])
                self.assertEqual(self.outbound()[-1], {"id": rpc_id, "result": response})

        request = await ask(104, "password", text)
        await self.service.respond(request["id"], {"action": "decline"})
        self.assertEqual(self.outbound()[-1], {"id": 104, "result": expected["denial"]})
        await self.service.on_message({"id": 105, "method": "item/tool/requestUserInput", "params": {
            **scope, "itemId": "q", "isBlocking": True,
            "questions": [{"id": "q", "header": "Choice", "question": "Reply?", "isSecret": True}]}})
        request, = self.service.requests(task["id"])
        self.assertIsNone(review_form(request)[0])
        with self.assertRaises(BridgeError) as secret:
            await self.service.respond(request["id"], {"answers": {"q": {"answers": ["synthetic-only"]}}}, human=True)
        self.assertEqual(secret.exception.code, expected["native_secret"])
        self.assertEqual([m["id"] for m in self.outbound()], [101, 102, 103, 104])
        self.assertNotIn("synthetic-only", str(self.outbound()))
        self.assertFalse(any("synthetic-only" in statement for statement in self.store.db.iterdump()))

    async def test_f10_managed_checkpoint_disabled(self):
        await self.service.ensure_backend()
        initialize, = self.outbound("initialize")
        capabilities = dict(initialize["params"]["capabilities"])
        self.assertEqual(capabilities.pop("optOutNotificationMethods"),
                         ["item/reasoning/textDelta", "thread/realtime/outputAudio/delta"])
        self.assertEqual({"capabilities": capabilities,
                          "requiredHumanApproval_advertised": "requiredHumanApproval" in capabilities},
                         FINDINGS["F10"]["observed"])

    async def test_f11_f19_f22_child_discovery(self):
        parent = await self.start_task("native_grandchildren")
        await wait_for(self.service, lambda: self.service.requests(parent["id"]))
        request, = self.service.requests(parent["id"])
        await self.service.respond(request["id"], {"decision": "decline"})
        await self.until(parent["id"], ("completed",))
        children = [child for _, child in self.store.records("tasks", family_id=parent["id"],
                    exclude_id=parent["id"], sort_ids=True, light=True)]
        self.assertEqual(len(children), 2)
        ids = [child["id"] for child in children]
        await self.service.backend.close()
        self.service.backend.frames.clear()
        loaded_before = len(self.service.loaded)
        self.assertTrue(FINDINGS["F11"]["observed"]["readOnlyHint"])
        self.assertTrue(OPERATIONS["codex_subagents"].choices[False].passive)
        cached = await dispatch(self.service, "codex_subagents", {"task_id": parent["id"], "refresh": False})
        self.assertEqual([child["id"] for child in cached["subagents"]], ids)
        self.assertFalse(self.service.backend.frames)
        self.assertEqual(len(self.service.loaded), loaded_before)
        step = {"tool": "codex_subagents", "arguments": {"task_id": parent["id"], "limit": 1}}
        refresh, delivered = [], []
        with patch.object(self.service, "get", wraps=self.service.get) as get:
            for _ in range(3):
                self.assertEqual(step["tool"], "codex_subagents")
                refresh.append(step["arguments"].get("refresh", True))
                page = await dispatch(self.service, step["tool"], step["arguments"])
                self.assertEqual(len(page["subagents"]), int(page["discovery_complete"]))
                delivered.extend(child["id"] for child in page["subagents"])
                step = page["next_steps"][0] if page["next_steps"] else None
                if step:
                    self.assertEqual(step["arguments"]["cursor"], page["nextCursor"])
                    self.assertNotIn("offset", step["arguments"])
        self.assertIsNone(step)
        resumes = self.outbound("thread/resume")
        self.assertCountEqual([m["params"]["threadId"] for m in resumes], [c["thread_id"] for c in children])
        self.assertEqual({
            "readOnlyHint": effective_hints(BY_NAME["codex_subagents"].get("annotations"))["readOnlyHint"],
            "loaded_before": loaded_before, "thread_resume_calls": len(resumes), "loaded_after": len(self.service.loaded),
        }, {**FINDINGS["F11"]["observed"], "readOnlyHint": False})
        get.assert_not_called()
        self.assertEqual([m["params"]["cursor"] for m in self.outbound("thread/list")],
                         FINDINGS["F22"]["observed"]["native_cursors"])
        self.assertEqual(delivered, ids)
        self.assertEqual(refresh, [True, True, True])

    async def test_f13_schema_runtime_matrix(self):
        expected = FINDINGS["F13"]["observed"]
        matrix, live, rejected = [], [], Counter()
        ensure_broker = AsyncMock()
        # Keep the release messages pinned by the frozen digest. Only a
        # translated selector or revised recovery wording changes a refusal.
        messages = {
            ("codex_get", "result"): "Result record limit must be between 1 and 200",
            ("codex_evidence", "result"): "arguments.limit: number outside bounds",
            ("codex_evidence", "artifact"): "codex_evidence view=artifact: argument artifact_id is required",
            ("codex_prompt_human", None): "arguments: unknown field offset",
        }

        async def exercise(profile, version, name, values, code, message):
            async def execute(target, args):
                method = profile.broker_method(target, args)
                return await dispatch(self.service, target, args, legacy_plan=method == "v04_plans")

            try:
                reply = await invoke_tool(self.cfg, profile, version, {"name": name, "arguments": values},
                                          ensure_broker, execute)
            except BridgeError as exc:
                self.assertLess(version, "2025-11-25")
                error = exc.as_dict()
            else:
                self.assertTrue(reply["isError"])
                body = json.loads(reply["content"][0]["text"])
                if version >= "2025-06-18":
                    self.assertEqual(reply["structuredContent"], body)
                error = body["error"]
            self.assertEqual((error["code"], error["message"]), (code, message))
            self.assertFalse(error["uncertain"] or error["retryable"])
            rejected[profile] += 1

        changes = self.store.db.total_changes
        for base, count in expected["cases_per_revision"].items():
            current, legacy = ToolProfile(base), ToolProfile("v0.4-" + base)
            frozen = json.loads(CORPUS.with_name(f"tools-list-{base}.json").read_bytes())["tools"]
            released = {tool["name"]: tool["inputSchema"] for tool in frozen}
            for revision in MCP_VERSIONS:
                actual = {}
                for profile in (current, legacy):
                    frame, _ = await listing(profile, revision)
                    actual[profile] = {tool["name"]: tool["inputSchema"] for tool in frame["result"]["tools"]}
                self.assertEqual(actual[legacy], released)
                self.assertEqual(actual[current].keys(), {name for name, op in current.operations.items()
                                                          if base in op.profiles})
                cases = [case for case in expected["cases"] if case["tool"] in released]
                self.assertEqual(len(cases), count)
                for case in cases:
                    name, args = case["tool"], case["arguments"]
                    with self.subTest(profile=base, revision=revision, tool=name, args=args):
                        matrix.append([base, revision, name, args, released[name]])
                        validate(args, released[name])
                        original = OPERATIONS[name]
                        selector = original.select(args)
                        public, selected = route(current, name, selector)
                        supplied = dict(args)
                        if public != name:
                            supplied.pop(original.field)
                            if selected is not None:
                                supplied[current.operations[public].field] = selected
                        schema = actual[current][public]
                        live.append([base, revision, public, supplied, schema])
                        with self.assertRaises(BridgeError):
                            validate(supplied, schema)
                        if Draft202012Validator is not None:
                            previous = Draft202012Validator(released[name])
                            previous.validate(args)
                            self.assertFalse(previous.is_valid({**args, "unknown_field": True}))
                            validator = Draft202012Validator(schema)
                            self.assertFalse(validator.is_valid(supplied))
                            self.assertFalse(validator.is_valid({**supplied, "unknown_field": True}))
                        await exercise(legacy, revision, name, args, case["code"],
                                       messages.get((name, selector), case["message"]))
                        await exercise(current, revision, public, supplied, case["code"],
                                       messages.get((public, selected), case["message"]))

        # A stdlib-only checkout must still match every independently validated
        # (profile, revision, tool, arguments, schema) tuple byte for byte.
        raw = json.dumps(matrix, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(hashlib.sha256(raw).hexdigest(), expected["matrix_sha256"])
        self.assertEqual(len(matrix), expected["schema_acceptances"])
        # Preserve the pre-contract matrix digest after enum compaction and
        # the import-settings addition, independently of today's descriptions.
        previous = json.loads(json.dumps(matrix))
        for _, _, name, _, schema in previous:
            for field in schema["properties"].values():
                if "enum" in field and "minLength" in field:
                    self.assertEqual((field.pop("minLength"), field.pop("maxLength")), (1, 100000))
            if name == "codex_sessions":
                schema["properties"].update({
                    "access": {"type": "string", "enum": ["read", "write"],
                               "description": "Import only. New tasks default to write. Must match existing access."},
                    "approval_mode": {"type": "string", "enum": ["inherit", "ask", "approve_for_me"],
                        "description": "Import only. New tasks inherit by default. Use ask for human review or "
                                       "approve_for_me for native auto_review. Must match the registered preference."}})
                schema["anyOf"] = [{"required": ["action"], "properties": {"action": {"const": "import"}}},
                                   {"properties": {"access": False, "approval_mode": False}}]
        previous_raw = json.dumps(previous, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertEqual(hashlib.sha256(previous_raw).hexdigest(),
                         "ef78d96ba33413e0200783f47f53e7057701bfc758bc193bb3ed827f09ad47cd")
        self.assertEqual(len(live), expected["schema_acceptances"])
        for old, new in zip(matrix, live, strict=True):
            self.assertEqual(old[:2], new[:2])
            self.assertNotEqual(old[4], new[4])
            if old[2] == new[2]:
                self.assertEqual(old[3], new[3])
            else:
                self.assertEqual(old[3].keys() - new[3].keys(),
                                 {OPERATIONS[old[2]].field} - new[3].keys())
                self.assertEqual({k: old[3][k] for k in new[3]}, new[3])
        for _, _, name, _, schema in live:
            if name == "codex_events":
                cursor = field_schema(schema, "tasks_cursor")
                self.assertEqual((cursor["type"], cursor["minLength"], cursor["maxLength"]), ("string", 1, 2048))
                self.assertIn("tasks_next_cursor", cursor["description"])
        self.assertEqual(rejected, {p: expected["cases_per_revision"][p.base] * len(MCP_VERSIONS)
                                    for p in ToolProfile})
        self.assertEqual(sum(rejected.values()), 2 * expected["bridge_rejections"])
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM operations").fetchone())
        self.assertFalse(self.service.backend.frames)

    async def test_f15_ignored_history_turn(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        self.service.backend.frames.clear()
        wrong = "nonmatching-turn"
        for options in ({}, {"kind": "turns"}):
            with self.assertRaisesRegex(BridgeError, "turn_id does not apply") as invalid:
                await dispatch(self.service, "codex_history", {"task_id": task["id"], **options, "turn_id": wrong})
            self.assertEqual(invalid.exception.code, "invalid_arguments")
            with self.assertRaisesRegex(BridgeError, "turn_id does not apply") as direct:
                await self.service.history(task["id"], **options, turn_id=wrong)
            self.assertEqual(direct.exception.code, "invalid_arguments")
        self.assertFalse(self.outbound("thread/turns/list"))
        result = await dispatch(self.service, "codex_history", {"task_id": task["id"], "kind": "turns"})
        turns, = self.outbound("thread/turns/list")
        self.assertEqual(turns["params"]["threadId"], task["thread_id"])
        self.assertEqual([turn["id"] for turn in result["data"]], [task["turn_id"]])
        control = await dispatch(self.service, "codex_history", {
            "task_id": task["id"], "kind": "items", "turn_id": task["turn_id"]})
        items, = self.outbound("thread/items/list")
        self.assertEqual({item["turnId"] for item in control["data"]}, {task["turn_id"]})
        expected = FINDINGS["F15"]["observed"]
        self.assertEqual({
            "native_method": turns["method"], "native_turnId_present": "turnId" in turns["params"],
            "returned": len(result["data"]), "matched": sum(turn["id"] == wrong for turn in result["data"]),
        }, expected["turns"])
        self.assertEqual({
            "native_method": items["method"], "native_turnId_matched": items["params"]["turnId"] == task["turn_id"],
        }, expected["items"])

    def add_task(self, identity):
        self.store.save("tasks", {"id": identity, "thread_id": "H" + identity, "project": str(self.root),
            "status": "completed", "turn_id": "U" + identity, "turn_status": "completed", "evidence_complete": True})

    async def check_task_pages(self, change):
        for identity in ("1", "2", "3"):
            self.add_task(identity)
        expected = FINDINGS["F18"]["observed"]
        tools = (("codex_list", "tasks", "offset", "next_offset", "cursor", "next_cursor", {}),
                 ("codex_events", "outcomes", "tasks_offset", "tasks_next_offset",
                  "tasks_cursor", "tasks_next_cursor", {"view": "outcome"}))
        first = {}
        for tool, field, offset, continuation, cursor, token, options in tools:
            page = first[tool] = await dispatch(self.service, tool, {**options, "limit": 2})
            self.assertEqual([t["id"] for t in page[field]], expected["first"])
            self.assertEqual(page[continuation], expected["offset"])
            static = await dispatch(self.service, tool, {**options, "limit": 2, offset: page[continuation]})
            self.assertEqual([t["id"] for t in static[field]], expected["unchanged_second"])
            self.assertIsNone(static[continuation])
            self.assertIsNone(static[token])
            self.assertIsInstance(page[token], str)

        # Interleave a committed mutation between reads without relying on a race.
        if change == "insert":
            self.add_task("4")
        else:
            self.service.lifecycle.archive("3", "delete")
        for tool, field, offset, continuation, cursor, token, options in tools:
            fresh = await dispatch(self.service, tool, {**options, "limit": 4})
            visible = ["4", "3", "2", "1"] if change == "insert" else ["2", "1"]
            self.assertEqual([t["id"] for t in fresh[field]], visible)
            legacy = {**options, "limit": 2, offset: first[tool][continuation]}
            moved = await dispatch(self.service, tool, legacy)
            key = "list" if tool == "codex_list" else "outcome"
            self.assertEqual([t["id"] for t in moved[field]], expected[change][key])
            self.assertIsNone(moved[continuation])
            args = {**options, "limit": 2, cursor: first[tool][token]}
            second = await dispatch(self.service, tool, args)
            self.assertEqual([t["id"] for t in second[field]], expected["unchanged_second"])
            self.assertIsNone(second[continuation])
            self.assertIsNone(second[token])
            if tool == "codex_events":
                old = await dispatch(self.service, tool, {**legacy, "cursors": first[tool]["cursors"]})
                self.assertEqual([t["id"] for t in old[field]], expected[change]["outcome_with_cursors"])
                changed = await dispatch(self.service, tool, {**args, "cursors": first[tool]["cursors"]})
                self.assertEqual([t["id"] for t in changed[field]], expected["unchanged_second"])
                self.assertIsNone(changed[continuation])
                self.assertIsNone(changed[token])

    async def test_f18_insert_between_pages(self):
        await self.check_task_pages("insert")

    async def test_f18_delete_between_pages(self):
        await self.check_task_pages("delete")

    async def test_f19_pinned_evidence_decode(self):
        fixture = FINDINGS["F19"]["fixture"]
        expected = FINDINGS["F19"]["observed"]
        task_id, thread_id, turn_id = fixture["task_id"], fixture["thread_id"], fixture["turn_id"]
        self.service.resources.clock = lambda: fixture["clock"]
        with self.store.transaction():
            self.service.lifecycle.create({"id": task_id, "thread_id": thread_id,
                                           "project": str(self.root), "status": "idle"})
            self.service.lifecycle.begin(task_id, turn_id)
            for i in range(fixture["commands"]):
                # Fixed lengths reproduce both reported sizes. Never adjust them to runtime output.
                length = 292 if i == 0 else 225 if i % 100 == 0 else 175
                item = {"type": "commandExecution", "id": f"cmd-{i}", "command": fixture["command"],
                        "status": "completed", "exitCode": fixture["exitCode"], "aggregatedOutput": "x" * length}
                self.store.event(task_id, "item/completed", {"threadId": thread_id, "turnId": turn_id, "item": item})
            self.service.lifecycle.complete(task_id, turn_id, "completed")
        row, = self.store.db.execute("SELECT id,sha256,data FROM turn_results")
        self.assertEqual(row["sha256"], expected["result_sha256"])
        self.assertEqual(len(row["data"].encode()), expected["stored_bytes"])
        loads, sizes = json.loads, []

        def measure(data, *args, **kwargs):
            sizes.append(len(data.encode()) if isinstance(data, str) else len(data))
            return loads(data, *args, **kwargs)

        with patch.object(json, "loads", measure):
            reply = await dispatch(self.service, "codex_get", {**fixture["read"], "result_id": row["id"]})
        result = reply["result"]
        self.assertEqual((result["result_id"], result["revision"], result["sha256"]), (row["id"], 1, row["sha256"]))
        self.assertEqual(result["counts"]["observed_commands"], fixture["commands"])
        self.assertEqual(result["next_offset"], 1)
        stored = loads(row["data"])
        normalized = json.dumps(stored, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(hashlib.sha256(normalized).hexdigest(), expected["result_sha256"])
        self.assertEqual(result["observed_commands"], stored["observed_commands"][:1])
        self.assertEqual(result["observed_commands"][0]["reported"]["id"], "cmd-0")
        self.assertEqual(encoded_size(reply), expected["response_bytes"])
        self.assertEqual(fixture["largest_decode_target_bytes"], expected["largest_decode_bytes"] // 10)
        self.assertLessEqual(max(sizes), fixture["largest_decode_target_bytes"])

    async def test_f20_idle_family_locks(self):
        keys = {f"reject-{i}" for i in range(40)}
        for key in sorted(keys):
            with self.assertRaises(BridgeError) as refused:
                await dispatch(self.service, "codex_plans", {"action": "submit", "operation_id": key,
                    "spec": {"version": 1, "name": "empty", "nodes": []}})
            self.assertEqual((refused.exception.code, refused.exception.details["plan_error"]),
                             ("invalid_arguments", "invalid_plan"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM operations").fetchone())
        # The old empty graph now fails before admission. Exercise the very
        # same 40 locks and receipts with a shape-valid cyclic dependency.
        cycle = {"version": 1, "name": "cycle", "nodes": [{"id": "a", "action": "start",
            "target": {"project_id": "P1"}, "prompt": "Check", "after": ["a"]}]}
        for key in sorted(keys):
            args = {"action": "submit", "operation_id": key, "spec": cycle}
            validate(args, BY_NAME["codex_plans"]["inputSchema"])
            with self.assertRaises(BridgeError) as refused:
                await dispatch(self.service, "codex_plans", args)
            self.assertEqual((refused.exception.code, refused.exception.details["plan_error"]),
                             ("invalid_arguments", "cycle"))
        await asyncio.sleep(0)  # Allow any queued completion callbacks to run.
        rejected = {row["id"] for row in self.store.db.execute("SELECT * FROM operations WHERE state='done'")
                    if json.loads(row["result"]).get("operation_rejected") is True}
        self.assertEqual(rejected, keys)
        locks = self.service.family_locks
        self.assertFalse(locks)
        self.assertEqual({
            "rejections": len(rejected), "locks": len(locks), "locked": sum(lock.locked() for lock in locks.values()),
            "operation_tasks": len(self.service.operation_tasks),
            "plans": self.store.db.execute("SELECT COUNT(*) FROM plans").fetchone()[0],
        }, {**FINDINGS["F20"]["observed"], "locks": 0})
        self.assertFalse(self.service.backend.frames)
