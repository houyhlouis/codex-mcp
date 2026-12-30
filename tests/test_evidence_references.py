"""Evidence links across public profiles, saved receipts and a broker restart."""

import asyncio
import base64
import hashlib
import json
import unittest
from contextlib import closing
from copy import deepcopy
from unittest.mock import patch

from codex_local_mcp import outcomes, tools
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from codex_local_mcp.protocol_tasks import PREFIX
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from tests.history import ToolProfile, catalog_for, catalog_routes
from tests.history.dispatch import dispatch as archived_dispatch
from tests import test_audit_v040_baseline as audit, test_legacy_catalog
from tests.helpers import read_fake_history, stop_test_broker
from tests.test_mcp import Client
from tests.test_mcp_errors import call
from tests.test_mcp_modern import TASK_CAPS
from tests.test_service import ServiceHarness


def reader(profile):
    return "codex_get" if profile.legacy else "codex_evidence"


class EvidenceLocationsTest(unittest.TestCase):
    def test_opaque_native_data_and_stored_history_never_become_live_steps(self):
        ref = {"tool": "codex_get", "arguments": {"view": "result", "task_id": "T", "turn_id": "U", "result_id": "V"}}
        diff = {"tool": "codex_diff", "arguments": {"task_id": "T"}}
        stop = {"reason": "budget", "evidence_ref": ref}
        opaque = {"result_ref": ref, "next_steps": [diff], "budget_stop": stop, "message": "codex_get view=result"}
        recovery = {"native": opaque, "operations": [{"requested": opaque, "cached_result": opaque}],
                    "workspace_claims": [{"data": opaque}], "budget_stop": stop, "next_steps": [diff, ref]}
        snapshot = {"id": "T", "view": "default", "budget_stop": stop, "error": opaque, "summary": "codex_diff",
                    "delegation_contract": opaque, "workspace_claims": [{"data": opaque}]}
        node = {"id": "N", "result_ref": ref, "next_steps": [ref], "error": opaque}
        plan = {"action": "inspect", "nodes": [node], "next_steps": [ref], "spec": {"nodes": [node]}}
        original = deepcopy((recovery, snapshot, plan))
        for profile in ToolProfile:
            with self.subTest(profile=profile):
                result = {**ref, "tool": reader(profile)}
                shown_diff = diff if profile.legacy else {"tool": reader(profile), "arguments": {"task_id": "T", "view": "diff"}}
                shown_stop = {**stop, "evidence_ref": result}
                shown_task = {**snapshot, "budget_stop": shown_stop}
                for name in ("codex_start", "codex_send", "codex_delegate", "codex_compact", "codex_fork",
                             "codex_get", "codex_interrupt", "codex_review", "codex_sessions", "codex_settings",
                             "codex_archive", "codex_rename", "codex_queue"):
                    self.assertEqual(catalog_routes.present_result(name, snapshot, profile, {"action": "start"}), shown_task)
                for name in ("codex_models", "codex_history", "codex_queue", "codex_terminals", "codex_respond"):
                    self.assertIs(catalog_routes.present_result(name, snapshot, profile, {"action": "list"}), snapshot)
                evidence = {"view": "result", "budget_stop": stop, "result": opaque}
                self.assertEqual(catalog_routes.present_result("codex_get", evidence, profile),
                                 {**evidence, "budget_stop": shown_stop})
                report = {**recovery, "budget_stop": shown_stop, "next_steps": [shown_diff, result]}
                resumed = {**snapshot, "reconciliation": recovery}
                self.assertEqual(catalog_routes.present_result("codex_resume", resumed, profile),
                                 {**shown_task, "reconciliation": report})
                self.assertEqual(catalog_routes.present_result("codex_plans", plan, profile),
                    {**plan, "nodes": [{**node, "result_ref": result, "next_steps": [result]}], "next_steps": [result]})
                body = {"native_execution": {"turn_id": "U"}, "next_steps": [ref], "native_error": opaque, "ok": False}
                poll = {"resultType": "complete", "status": "completed", "result": {
                    "resultType": "complete", **tools.tool_result(body), "isError": True}}
                served = catalog_routes.present_protocol(poll, profile)["result"]
                self.assertTrue(served["isError"])
                self.assertEqual(served["structuredContent"], {**body, "next_steps": [result]})
                self.assertEqual(json.loads(served["content"][0]["text"]), served["structuredContent"])
                self.assertEqual(json.loads(poll["result"]["content"][0]["text"]), body)
                fallback = {"resultType": "complete", **tools.tool_result({**snapshot, "request_id_kind": "operation"})}
                answer = catalog_routes.present_protocol(fallback, profile)
                self.assertEqual(answer["structuredContent"], {**shown_task, "request_id_kind": "operation"})
                self.assertEqual(json.loads(answer["content"][0]["text"]), answer["structuredContent"])
        self.assertEqual((recovery, snapshot, plan), original)

    def test_missing_artifact_recovery_uses_registered_result_route_only(self):
        original = tools.error_envelope(BridgeError("native codex_diff", code="artifact_not_found"))
        before = deepcopy(original)
        for profile in ToolProfile:
            failure = catalog_routes.present_failure(original, profile)["error"]
            self.assertEqual(failure["next_steps"], [f"Read {reader(profile)} view=result for retained references"])
            self.assertEqual(failure["message"], "native codex_diff")
            custom = tools.error_envelope(BridgeError("unchanged", code="artifact_not_found",
                                                      next_steps=["custom codex_get view=result"]))
            self.assertIs(catalog_routes.present_failure(custom, profile), custom)
        self.assertEqual(original, before)


class EvidenceLinksTest(ServiceHarness):
    samples = audit.load("persisted.json")
    restore = audit.ReleaseMigrationTest.restore

    async def exchange(self, config, method, *, name, args):
        self.assertIn(method, ("tool", "v04_subagents"))
        return await archived_dispatch(self.service, name, args, child_snapshots=method == "v04_subagents")

    async def invoke(self, profile, name, args, version=MCP_MODERN_VERSION):
        descriptor = next(t for t in catalog_for(version, profile) if t["name"] == name)
        tools.validate(args, descriptor["inputSchema"])
        frame, starts, sends = await call(version, {"name": name, "arguments": args},
            profile=profile, exchange=self.exchange, caps=TASK_CAPS)
        self.assertEqual((starts, sends), (1, 1), frame)
        reply = frame["result"]
        self.assertFalse(reply["isError"], reply)
        body = json.loads(reply["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(reply["structuredContent"], body)
        return body

    async def test_archived_plan_reference_fetches_exact_original_revision_without_replay(self):
        self.restore(self.store)
        row, = self.samples["plan"]["plan_nodes"]
        snapshot, = self.samples["plan"]["turn_results"]
        original = json.loads(row["result_ref"])
        # The audit contains only the plan and immutable result. Attach an
        # isolated local owner to the existing task and thread identities.
        project = self.service.register_project(self.root)
        self.service.lifecycle.create({"id": row["task_id"], "thread_id": json.loads(row["data"])["thread_id"],
            "project": str(self.root), "project_id": project["id"], "status": "idle", "turn_id": None})
        with patch.object(self.service, "_admit", side_effect=AssertionError("unexpected admission")), \
                patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected native I/O")):
            for version in MCP_VERSIONS:
                for full, core in ((ToolProfile.FULL, ToolProfile.CORE), (ToolProfile.V04_FULL, ToolProfile.V04_CORE)):
                    with self.subTest(version=version, profile=full):
                        plan = await self.invoke(full, "codex_plans", {"action": "inspect", "plan_id": row["plan_id"]}, version)
                        node, = plan["nodes"]
                        ref = node["result_ref"]
                        self.assertEqual(ref, {**original, "tool": reader(full)})
                        for profile in (full, core):
                            detail = (await self.invoke(profile, ref["tool"], ref["arguments"], version))["result"]
                            self.assertEqual(detail["result_id"], snapshot["id"])
                            self.assertEqual(detail["sha256"], snapshot["sha256"])
                            for key, value in json.loads(snapshot["data"]).items():
                                self.assertEqual(detail[key], value)
        node, = self.store.db.execute("SELECT result_ref,data FROM plan_nodes WHERE plan_id=?", (row["plan_id"],))
        self.assertEqual(tuple(node), (row["result_ref"], row["data"]))
        raw, = self.store.db.execute("SELECT data FROM turn_results WHERE id=?", (snapshot["id"],))
        self.assertEqual(raw[0], snapshot["data"])

    async def test_outcomes_keep_late_capture_semantics_and_budget_links_stay_in_scope(self):
        started = await self.start_task()
        task_id = started["id"]
        await self.until(task_id, ("completed",))
        parent = self.service.task(task_id)
        self.service.lifecycle.create({**parent, "id": "child", "thread_id": "child-thread", "parent_task_id": task_id,
            "root_task_id": task_id, "native_child": True, "status": "idle", "turn_id": None})
        after = self.store.highwater()
        stop = self.service.resources.stop(task_id, ("max_output_bytes", 100, 50))
        stored = self.store.db.execute("SELECT stop FROM resource_families WHERE family_id=?", (task_id,)).fetchone()[0]
        raw = self.store.events(after, 2)["events"][0]
        self.assertEqual(raw["kind"], "bridge/budget_stop")
        # Same shape inside a native notification or a stored payload is opaque.
        self.store.event(task_id, "bridge/budget_stop", {**stop, "threadId": parent["thread_id"]})
        self.store.event(task_id, "item/completed", {"payload": stop})
        controls = {"task_id": task_id, "view": "outcome"}
        old_links = []
        for profile in ToolProfile:
            label = reader(profile)
            projected = {**stop, "evidence_ref": {**stop["evidence_ref"], "tool": label}}
            for view in ("default", "compact", "reconciliation"):
                body = await self.invoke(profile, "codex_get", {"task_id": task_id, "view": view})
                self.assertEqual(body.get("reconciliation", body)["budget_stop"], projected)
            children = await self.invoke(profile, "codex_subagents", {"task_id": task_id, "refresh": False})
            self.assertEqual(children["subagents"][0]["budget_stop"], projected)
            journal = await self.invoke(profile, "codex_events", {"after": after, "task_id": task_id})
            first, native, other = journal["events"][:3]
            self.assertEqual(first, {**raw, "data": projected})
            self.assertEqual(native["data"], {**stop, "threadId": parent["thread_id"]})
            self.assertEqual(other["data"], {"payload": stop})
            for version in MCP_VERSIONS:
                item, = (await self.invoke(profile, "codex_events", controls, version))["outcomes"]
                self.assertEqual(item["budget_stop"], projected)
                ref = item["result_ref"]
                self.assertEqual(ref["tool"], label)
                self.assertEqual(ref["arguments"], {"task_id": task_id, "view": "result", "turn_id": started["turn_id"]})
                old_links.append((profile, version, ref))
        self.assertEqual(self.store.events(after, 1)["events"][0], raw)
        self.assertEqual(self.store.db.execute("SELECT stop FROM resource_families WHERE family_id=?", (task_id,)).fetchone()[0], stored)
        await self.service.on_message({"method": "turn/diff/updated", "params": {
            "threadId": started["thread_id"], "turnId": started["turn_id"], "diff": "+ late evidence"}})
        for profile, version, ref in old_links:
            page = await self.invoke(profile, ref["tool"], ref["arguments"], version)
            self.assertEqual(page["budget_stop"]["evidence_ref"]["tool"], reader(profile))
            self.assertNotEqual(page["result"]["result_id"], ref["captured_result_id"])
            self.assertIn("+ late evidence", json.dumps(page["result"]))
        raw = await tools.dispatch(self.service, "codex_events", controls)
        current = catalog_routes.present_result("codex_events", raw, "full")
        legacy = catalog_routes.present_result("codex_events", raw, "v0.4-full")
        self.assertNotIn("tasks_next_offset", current)
        self.assertNotIn("tasks_next_cursor", legacy)
        self.assertLess(tools.result_size(legacy), tools.result_size(current) - 1)
        # The broker must reserve both continuation slots before a frontend
        # selects one. Include the longer current links in that same budget.
        reserved = tools.result_size({**current, "tasks_next_offset": legacy["tasks_next_offset"]})
        self.assertLess(tools.result_size(raw), reserved - 1)
        with patch.object(outcomes, "OUTCOME_BUDGET", reserved):
            for profile in ToolProfile:
                served = await self.invoke(profile, "codex_events", controls)
                self.assertEqual(served, legacy if profile.legacy else current)
                self.assertLessEqual(tools.result_size(served), reserved)
        for budget in (reserved - 1, tools.result_size(current) - 1):
            with patch.object(outcomes, "OUTCOME_BUDGET", budget), self.assertRaises(BridgeError) as error:
                await tools.dispatch(self.service, "codex_events", controls)
            self.assertEqual(error.exception.code, "result_too_large")


class EvidenceReconnectTest(unittest.IsolatedAsyncioTestCase):
    setUp = test_legacy_catalog.ProfileTransportTest.setUp
    launch = test_legacy_catalog.ProfileTransportTest.launch
    cli_call = test_legacy_catalog.ProfileTransportTest.cli_call

    async def client(self, profile):
        client = Client(self.path)
        await client.start(tool_profile=profile)
        self.addAsyncCleanup(client.close)
        return client

    async def modern(self, client, method, **params):
        reply = await client.request(method, {**params, "_meta": {META_VERSION: MCP_MODERN_VERSION,
                                                                META_CAPABILITIES: TASK_CAPS}})
        self.assertNotIn("error", reply, reply)
        return reply["result"]

    async def test_old_terminal_handle_reconnect_and_cli_preserve_pins_and_artifact_bytes(self):
        self.addAsyncCleanup(stop_test_broker, self.config)
        old = await self.client("v0.4-core")
        prompt = "Literal codex_get view=result and codex_diff. " + "雪🌱" * 3200
        inputs = {"workdir": str(self.project), "prompt": prompt}
        created = await self.modern(old, "tools/call", name="codex_start", arguments={**inputs, "request_id": "start"})
        handle = created["taskId"]
        async with asyncio.timeout(20):
            while True:
                prior = await self.modern(old, "tasks/get", taskId=handle)
                if prior["status"] == "completed":
                    break
                await asyncio.sleep(0.01)
        original = prior["result"]["structuredContent"]
        self.assertTrue(original["summary_truncated"])
        previous, = original["next_steps"]
        self.assertEqual(previous["tool"], "codex_get")
        self.assertEqual(previous["arguments"], {"view": "result", "task_id": original["id"],
            "turn_id": original["turn_id"], "result_id": original["result_id"]})
        await old.close()
        await stop_test_broker(self.config)

        # An older terminal binding lacks the later native_status cache.
        # Its acknowledged turn and immutable first terminal revision remain.
        def saved(store):
            execution, = store.db.execute("SELECT value FROM metadata WHERE key=?", (PREFIX + handle,))
            receipt, = store.db.execute("SELECT * FROM operations WHERE id='start'")
            result, = store.db.execute("SELECT * FROM turn_results WHERE id=?", (original["result_id"],))
            return execution[0], tuple(receipt), tuple(result)

        with closing(Store(self.state)) as store:
            record = json.loads(saved(store)[0])
            self.assertEqual(record.pop("native_status"), "completed")
            with store.transaction():
                store.db.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps(record), PREFIX + handle))
        with closing(Store(self.state)) as store:
            before = saved(store)
            self.assertNotIn("native_status", json.loads(before[0]))
        history = read_fake_history(self.state)
        current = await self.client("core")
        answer = (await self.modern(current, "tasks/get", taskId=handle))["result"]
        body = answer["structuredContent"]
        self.assertEqual(json.loads(answer["content"][0]["text"]), body)
        self.assertEqual(body, {**original, "next_steps": [{**previous, "tool": "codex_evidence"}]})
        self.assertEqual((await self.modern(current, "tools/call", name="codex_start",
            arguments={**inputs, "operation_id": "start"}))["taskId"], handle)

        step, = body["next_steps"]
        args = step["arguments"]
        first = (await self.cli_call(step["tool"], {**args, "limit": 1}, "full"))["result"]
        self.assertEqual(first["result_id"], original["result_id"])
        self.assertEqual(first["next_offset"], 1)
        rest = (await current.tool(step["tool"], **args, offset=first["next_offset"]))["result"]
        self.assertIsNone(rest["next_offset"])
        self.assertEqual((first["result_id"], first["sha256"]), (rest["result_id"], rest["sha256"]))
        self.assertEqual((await self.cli_call("codex_get", {**args, "limit": 1}, "v0.4-full"))["result"], first)
        events = await self.cli_call("codex_events", {"task_id": original["id"], "view": "outcome"}, "core")
        self.assertEqual(events["outcomes"][0]["result_ref"]["tool"], "codex_evidence")

        selection = {"task_id": original["id"], "artifact_id": original["summary_artifact_id"], "view": "artifact"}
        first = (await self.cli_call("codex_evidence", {**selection, "limit": 7}, "core"))["artifact"]
        self.assertEqual(first["next_offset"], 7)
        rest = (await current.tool("codex_evidence", **selection, offset=first["next_offset"]))["artifact"]
        self.assertIsNone(rest["next_offset"])
        content = base64.b64decode(first["data"]) + base64.b64decode(rest["data"])
        self.assertEqual(hashlib.sha256(content).hexdigest(), first["sha256"])
        self.assertEqual(json.loads(content)["text"], "Fixture summary: " + prompt)
        await current.close()
        await stop_test_broker(self.config)
        with closing(Store(self.state)) as store:
            self.assertEqual(saved(store), before)
        self.assertEqual(read_fake_history(self.state), history)
