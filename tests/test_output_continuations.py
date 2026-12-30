"""Execute only public next_reads against the fake broker, without guessing positions."""

import base64
import hashlib
import json
import unittest
from copy import deepcopy
from unittest.mock import patch

from codex_local_mcp import approval_routes, evidence, outcomes
from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.results import RESULT_BUDGET, result_envelope, result_size, tool_result
from codex_local_mcp.security import BridgeError
from codex_local_mcp.supervision import save_receipt
from codex_local_mcp.tools import dispatch, request_summary, validate
from tests.history import ToolProfile, catalog_for, frontend_call
from tests.history.catalog_routes import link as archived_link, present_protocol, present_result
from tests import test_response_budget
from tests.test_event_observation import EventHarness
from tests.test_history_reads import HistoryHarness, command, image, pictures
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_schema

PROFILES = (ToolProfile.FULL, ToolProfile.CORE)
CATALOG = {p: {t["name"]: t for t in catalog_for(MCP_MODERN_VERSION, p)} for p in PROFILES}


class Client:
    async def read_public(self, profile, name, arguments):
        async def exchange(config, method, *, name, args):
            self.assertIn(method, ("tool", "native_discovery"))
            return await dispatch(self.service, name, args, native_discovery=method == "native_discovery")

        descriptor = CATALOG[profile][name]
        check_schema(arguments, descriptor["inputSchema"], "arguments")
        frame, starts, calls = await call(MCP_MODERN_VERSION, {"name": name, "arguments": arguments},
                                         profile=profile, exchange=exchange)
        self.assertEqual((starts, calls), (1, 1), frame)
        self.assertIn("result", frame, frame)
        result = frame["result"]
        self.assertIs(result["isError"], False, result)
        page = result["structuredContent"]
        self.assertEqual(page, json.loads(result["content"][0]["text"]))
        self.assertLessEqual(result_size(page), RESULT_BUDGET)
        self.assertNotIn("continuation_warning", page)
        self.assertNotIn("_requests_tail", page)
        check_schema(page, descriptor["outputSchema"])
        check_schema(page, output_schema(name, profile=profile, expanded=True))
        return page

    async def drain(self, profile, name, arguments, *, units=("cursor",)):
        pages, seen = [], set()
        while True:
            key = name, json.dumps(arguments, sort_keys=True)
            self.assertNotIn(key, seen, "continuation cycle")
            seen.add(key)
            self.assertLess(len(seen), 128)
            page = await self.read_public(profile, name, arguments)
            pages.append(page)
            if "next_reads" not in page:
                return pages
            link, = page["next_reads"]
            self.assertEqual(set(link), {"tool", "arguments", "unit"})
            self.assertIn(link["unit"], units)
            name, arguments = link["tool"], link["arguments"]
            self.assertNotIn("operation_id", arguments)
            self.assertNotIn("response", arguments)


class PagesTest(Client, EventHarness):
    proposal = test_response_budget.ResponseBudgetTest.proposal

    async def test_list_models_projects_and_bridge_tasks(self):
        for n in range(3):
            project = self.service.projects("create", str(self.root / str(n)))
            self.service.lifecycle.create({"id": str(n), "thread_id": f"native-{n}", "status": "completed",
                "project": project["path"], "project_id": project["id"], "turn_id": f"U{n}"})
        for profile in PROFILES:
            listings = await self.drain(profile, "codex_list", {"view": "compact", "limit": 1})
            self.assertEqual([p["tasks"][0]["id"] for p in listings], ["2", "1", "0"])
            self.assertTrue(all(p["view"] == "compact" and p["source"] == "bridge" for p in listings))
            projects = await self.drain(profile, "codex_projects", {"limit": 1}, units=("records",))
            self.assertEqual(len({p["projects"][0]["project_id"] for p in projects}), 3)
            models = await self.drain(profile, "codex_options", {"kind": "models", "limit": 1})
            self.assertEqual(len({p["data"][0]["model"] for p in models}), 2)
            self.assertTrue(all(p["kind"] == "models" for p in models))

    async def test_native_discovery_advances_an_empty_page_without_crossing_scope(self):
        options = {"cwd": str(self.root), "runtimeWorkspaceRoots": [str(self.root)]}
        rows = {tid: {"id": tid, "options": options, "turns": []} for tid in ("child", "one", "two")}
        rows["child"].update(parent_id="one", session_id="one")
        (self.state / "fake-history.json").write_text(json.dumps(rows), encoding="utf-8")
        args = {"source": "native", "workdir": str(self.root), "limit": 1, "archived": False}
        pages = await self.drain(ToolProfile.FULL, "codex_list", args)
        self.assertEqual(pages[0]["sessions"], [])
        self.assertEqual([s["thread_id"] for p in pages for s in p["sessions"]], ["one", "two"])
        for page in pages[:-1]:
            following = page["next_reads"][0]["arguments"]
            self.assertEqual(following, {**args, "cursor": page["next_cursor"]})
            with self.assertRaises(BridgeError):
                frontend_call("codex_list", following, ToolProfile.CORE)
        self.assertEqual(self.store.all("tasks"), [])
        self.assertEqual(self.store.all("projects"), [])

    async def test_health_inbox_and_multibyte_detail_with_unchanged_template(self):
        task = await self.start_task("hold")
        changes = [await self.proposal(task, '雪"\\\n' * 1500, item=str(i), rpc_id=8810 + i) for i in range(3)]
        before = self.store.db.total_changes
        with patch.object(self.service.backend, "respond", side_effect=AssertionError("passive read answered")):
            for profile in PROFILES:
                pages = await self.drain(profile, "codex_status", {"requests_limit": 1})
                health = [p["pending_requests"][0] for p in pages]
                pages = await self.drain(profile, "codex_requests", {"task_id": task["id"], "limit": 1})
                self.assertEqual(health, [p["requests"][0] for p in pages])
                self.assertEqual([r["id"] for r in health], [r["id"] for r in changes])
                summary = health[0]
                details = await self.drain(profile, summary["detail_tool"], {**summary["detail_arguments"], "limit": 4096},
                                           units=("characters",))
                self.assertGreater(len(details), 1)
                text = ""
                for page in details:
                    self.assertEqual(page["response_template"], summary["response_template"])
                    self.assertEqual(page["detail_offset"], len(text))
                    self.assertEqual(page["detail_sha256"], details[0]["detail_sha256"])
                    text += page["detail"]
                self.assertEqual(len(text), details[0]["detail_total_chars"])
                self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), details[0]["detail_sha256"])
                self.assertEqual(json.loads(text), changes[0])
                self.assertNotIn("detail_arguments", details[-1])
        self.assertEqual(self.store.db.total_changes, before)

    async def test_task_windows_exhaust_independently_and_receipts_stay_read_only(self):
        task = await self.start_task()
        key = task["id"]
        await self.until(key, ("completed",))
        parent = self.service.task(key)
        for i in range(4):
            child = f"child{i}"
            self.service.lifecycle.create({**parent, "id": child, "thread_id": "native-" + child,
                "parent_task_id": key, "root_task_id": key, "native_child": True, "status": "idle", "turn_id": None})
            self.pending(child, f"R{i}")
            if i < 3:
                self.store.claim(child, "background", "uncertain")
                save_receipt(self.store, {"task_id": key, "request_id": f"K{i}"})
        claims = [(c["task_id"], c["kind"]) for c in self.store.claims(family_id=key)]
        for profile in PROFILES:
            for limits in ((1, 2, 2), (3, 1, 3), (3, 2, 1)):
                arguments = dict(zip(("subagents_limit", "claims_limit", "requests_limit"), limits))
                pages = await self.drain(profile, "codex_get", {"task_id": key, "view": "compact", **arguments},
                                         units=("records", "cursor"))
                self.assertCountEqual([c["id"] for p in pages for c in p.get("subagents", [])],
                                      [f"child{i}" for i in range(4)])
                self.assertEqual([(c["task_id"], c["kind"]) for p in pages for c in p.get("workspace_claims", [])],
                                 claims)
                self.assertEqual([r["id"] for p in pages for r in p.get("pending_requests", p.get("requests", []))],
                                 [f"R{i}" for i in range(4)])
            with patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected child refresh")):
                pages = await self.drain(profile, "codex_subagents", {"task_id": key, "refresh": False, "limit": 1})
            self.assertEqual(len(pages), 4)
            for page in pages[:-1]:
                self.assertIs(page["next_reads"][0]["arguments"]["refresh"], False)
                self.assertEqual(page["next_reads"][0]["arguments"], page["next_steps"][0]["arguments"])
            receipts = await self.drain(profile, "codex_get", {"view": "permissions", "task_id": key, "limit": 1},
                                        units=("records",))
            self.assertCountEqual([p["decision_receipts"][0]["request_id"] for p in receipts], ["K0", "K1", "K2"])
            self.assertTrue(all(p["view"] == "permissions" for p in receipts))

    async def test_mixed_inbox_and_global_or_explicit_outcomes_never_restart(self):
        ids = [f"T{i}" for i in range(6)]
        for key in ids:
            self.task(key)
        for i in range(5):
            self.pending(ids[i], f"R{i}")
        for profile in PROFILES:
            for scope in ({}, {"task_ids": ids}):
                for limit, requests_limit in ((1, 2), (3, 1)):
                    args = {"view": "outcome", **scope, "limit": limit, "requests_limit": requests_limit,
                            "include_descendants": False}
                    pages = await self.drain(profile, "codex_events", args, units=("outcome",))
                    self.assertCountEqual([r["id"] for p in pages for r in p["outcomes"]], ids)
                    self.assertEqual([r["id"] for p in pages for r in p["pending_requests"]],
                                     [f"R{i}" for i in range(5)])
                    for page in pages[:-1]:
                        next_args = page["next_reads"][0]["arguments"]
                        self.assertFalse({"after", "event_seq", "event_offset"} & next_args.keys())
                        self.assertEqual(next_args["cursors"], page["cursors"])
                        self.assertIs(next_args["include_descendants"], False)
                    self.assertFalse(pages[-1]["has_more"])
            partial = await self.read_public(profile, "codex_events", {"view": "outcome", "limit": 1,
                "cursors": {f"nonexistent-{i}": "unverified" for i in range(outcomes.CARRY_LIMIT + 1)}})
            self.assertTrue(partial["cursors_partial"])
            self.assertNotIn("next_reads", partial)
            self.assertNotIn("unverified", json.dumps(partial))
            self.assertIn("Merge", partial["cursor_guidance"])

    async def test_requested_child_refresh_keeps_its_selector_through_discovery_and_delivery(self):
        from tests.test_subagent_pagination import SubagentPaginationTest

        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        self.parent = self.service.task(task["id"])
        await SubagentPaginationTest.seed_native_children(self, "child-one", "child-two")
        for profile in PROFILES:
            pages = await self.drain(profile, "codex_subagents", {"task_id": task["id"], "limit": 1, "refresh": True})
            self.assertEqual(pages[0]["subagents"], [])
            self.assertFalse(pages[0]["discovery_complete"])
            self.assertTrue(pages[-1]["discovery_complete"])
            self.assertCountEqual([s["thread_id"] for p in pages for s in p["subagents"]], ["child-one", "child-two"])
            for page in pages[:-1]:
                args = page["next_reads"][0]["arguments"]
                self.assertIs(args["refresh"], True)
                self.assertEqual(args, page["next_steps"][0]["arguments"])

    async def test_journal_sequence_and_fragment_positions_preserve_exact_task_scope(self):
        self.task("parent")
        self.task("child", parent="parent")
        for i in range(3):
            self.pending("parent", f"R{i}")
        self.pending("child", "unrelated")
        start = self.store.highwater()
        ignored = self.store.event("child", "hidden", {})
        data = {"message": "雪" * 1_100_000}
        large = self.store.event("parent", "large", data)
        final = self.store.event("parent", "done", {})
        for profile in PROFILES:
            for view in ("compact", "default"):
                args = {"task_id": "parent", "view": view, "include_descendants": False,
                        "after": start, "limit": 1, "requests_limit": 1}
                pages = await self.drain(profile, "codex_events", args, units=("characters", "sequence"))
                self.assertEqual([r["id"] for p in pages for r in p["pending_requests"]], ["R0", "R1", "R2"])
                events = [e for p in pages for e in p["events"]]
                self.assertNotIn(ignored, [e["seq"] for e in events])
                self.assertEqual(events[-1]["seq"], final)
                if view == "compact":
                    self.assertEqual(len(events), 2)
                    self.assertTrue(all(e["data_omitted"] for e in events))
                else:
                    content = "".join(e["fragment"] for e in events[:-1])
                    self.assertEqual(json.loads(content)["data"], data)
                    self.assertEqual(hashlib.sha256(content.encode()).hexdigest(), events[0]["fragment_sha256"])
                    for p in pages:
                        if p["next_event_offset"]:
                            continuation = p["next_reads"][0]
                            self.assertEqual(continuation["unit"], "characters")
                            values = continuation["arguments"]
                            self.assertEqual((values["after"], values["event_seq"], values["event_offset"]),
                                             (start, large, p["next_event_offset"]))

    async def test_result_revision_and_artifact_bytes_remain_pinned_after_late_evidence(self):
        task = await self.start_task()
        key, turn = task["id"], task["turn_id"]
        await self.until(key, ("completed",))
        raw = "雪🧪".encode() * 4
        ref = evidence.artifact(self.store.db, key, turn, raw)
        for profile in PROFILES:
            args = {"task_id": key, "view": "result", "limit": 1}
            page = await self.read_public(profile, "codex_evidence", args)
            saved = page["result"]
            evidence.artifact(self.store.db, key, turn, f"new evidence {profile}".encode())
            newer = await self.read_public(profile, "codex_evidence", args)
            self.assertNotEqual(newer["result"]["result_id"], saved["result_id"])
            link, = page["next_reads"]
            self.assertEqual(link["arguments"], {**args, "result_id": saved["result_id"], "turn_id": turn, "offset": 1})
            pages = [page, *await self.drain(profile, link["tool"], link["arguments"], units=("records",))]
            self.assertEqual(len(pages), sum(saved["counts"].values()))
            for p in pages:
                for field in ("result_id", "task_id", "turn_id", "sha256", "evidence_completeness"):
                    self.assertEqual(p["result"][field], saved[field])
            chunks = await self.drain(profile, "codex_evidence", {"view": "artifact", "task_id": key,
                "artifact_id": ref["artifact_id"], "limit": 4}, units=("bytes",))
            self.assertEqual(b"".join(base64.b64decode(p["artifact"]["data"]) for p in chunks), raw)
            for n, p in enumerate(chunks):
                self.assertEqual(p["artifact"]["offset"], 4 * n)
                self.assertEqual(p["artifact"]["artifact_id"], ref["artifact_id"])

    async def test_plan_reads_page_graphs_and_each_live_inbox(self):
        from tests.test_execution_plans import ExecutionPlanTest

        project = self.service.projects("create", str(self.root / "plan"))
        node = {"id": "root", "action": "start", "target": {"project_id": project["id"]}, "prompt": "hold"}
        spec = {"version": 1, "name": "first", "nodes": [node]}
        submission = await dispatch(self.service, "codex_plans", {"action": "submit", "spec": spec,
                                                                  "operation_id": "start-plan"})
        self.view = self.service.scheduler.inspect
        plan = await ExecutionPlanTest.wait_plan(self, submission["plan_id"],
                                                lambda p: p["nodes"][0]["status"] == "running")
        task = plan["nodes"][0]["task_id"]
        with patch.object(self.service.scheduler, "schedule"):
            for i in range(21):
                self.pending(task, f"R{i}")
            self.service.scheduler.submit({**spec, "name": "second"})
            pages = await self.drain("full", "codex_plans", {"action": "list", "limit": 1}, units=("records",))
            self.assertEqual(len({p["plans"][0]["plan_id"] for p in pages}), 2)
            pages = await self.drain("full", "codex_plans", {"action": "inspect", "plan_id": plan["plan_id"]})
            self.assertEqual(len(pages), 2)
            first, tail = pages
            self.assertEqual(first["next_reads"][0]["tool"], "codex_requests")
            rows = first["nodes"][0]["pending_requests"] + tail["requests"]
            self.assertEqual([r["id"] for r in rows], [f"R{i}" for i in range(21)])
            self.assertTrue(all(r["response_tool"] == "codex_respond" for r in rows))

    async def test_queue_and_terminal_continuations_never_select_an_action(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.reconciliation_idle()
        for name, method in (("codex_queue", "thread/queue/list"),
                             ("codex_terminals", "thread/backgroundTerminals/list")):
            calls = []
            original = self.service.backend.call

            async def paged(native, params, **kwargs):
                if native != method:
                    return await original(native, params, **kwargs)
                self.assertEqual(params["threadId"], task["thread_id"])
                self.assertEqual(params["limit"], 1)
                calls.append(params["cursor"])
                key = len(calls)
                return {"data": [{"id": f"Q{key}", "processId": f"P{key}"}],
                        "nextCursor": f"opaque-{key}" if key < 3 else None}

            with patch.object(self.service.backend, "call", paged), patch.object(self.service, "reconcile_claims"):
                pages = await self.drain("full", name, {"task_id": task["id"], "action": "list", "limit": 1})
            self.assertEqual(calls, [None, "opaque-1", "opaque-2"])
            self.assertEqual(len(pages), 3)
            for page in pages[:-1]:
                self.assertEqual(page["next_reads"][0]["arguments"]["action"], "list")

    async def test_worktree_inspection_reuses_the_checkout_and_limit(self):
        checkout = {"project_id": "X", "action": "inspect", "limit": 2}
        positions = []

        async def inspect(project_id, path, offset, limit):
            self.assertEqual((project_id, path, limit), ("X", None, 2))
            positions.append(offset)
            return {"project_id": "X", "tasks": [{"id": str(offset)}], "workspace_claims": [],
                    "next_offset": offset + 2 if offset < 4 else None}

        with patch.object(self.service.managed_worktrees, "inspect", inspect):
            pages = await self.drain("full", "codex_worktrees", checkout, units=("records",))
        self.assertEqual(positions, [0, 2, 4])
        self.assertEqual(len(pages), 3)


class HistoryPagesTest(Client, HistoryHarness):
    async def test_saved_metadata_uses_its_own_turn_scoped_cursor(self):
        await self.setup_history()
        facts = [{"firstSeenOrdinal": n, "turnId": self.turn, "sourceItemId": "shell",
                  "record": {"type": "command"}} for n in (1, 2, 3)]
        self.saved([command("saved")], metadata={"data": facts[:1], "nextCursor": "1"}, facts=facts)
        for profile in PROFILES:
            page = await self.read_public(profile, "codex_history", {"task_id": self.identity})
            metadata = page["data"][0]["metadata"]
            pages = await self.drain(profile, "codex_history", {**metadata["next"], "limit": 1})
            self.assertEqual([r["firstSeenOrdinal"] for p in pages for r in p["data"]], [2, 3])
            self.assertTrue(all(p["source"] == "metadata" for p in pages))
        self.unchanged()

    async def test_saved_native_and_logical_ids_and_deferred_json_and_image_reads(self):
        await self.setup_history()
        text = "雪" * 1_050_000
        data = image(1024, 345)
        self.saved(turns=[{"id": self.turn, "status": "completed", "items": []},
                          {"id": "nested", "rootTurnId": self.turn, "status": "completed",
                           "items": [command(text), *pictures(data)[:1]]}])
        for profile in PROFILES:
            turns = await self.drain(profile, "codex_history", {"task_id": self.identity, "limit": 1})
            row, = turns[1]["data"]
            self.assertEqual((row["id"], row["logical_turn_id"]), ("nested", self.turn))
            listing = await self.drain(profile, "codex_history", {**row["items_read"], "limit": 1})
            first, second = [p["data"][0] for p in listing]
            self.assertEqual(first["turnId"], "nested")
            for args, binary in ((first["read"], False), (second["images"][0]["read"], True)):
                chunks = await self.drain(profile, "codex_history", args)
                self.assertGreater(len(chunks), 1)
                raw = bytearray()
                for p in chunks:
                    part, = p["data"]
                    self.assertEqual(part["turnId"], "nested")
                    self.assertEqual(part["offset_unit"], "bytes" if binary else "characters")
                    raw.extend(base64.b64decode(part["chunk"]) if binary else part["chunk"].encode())
                    if p["nextCursor"] is not None:
                        link, = p["next_reads"]
                        self.assertEqual(link["arguments"]["turn_id"], "nested")
                        self.assertEqual(link["arguments"]["cursor"], p["nextCursor"])
                self.assertEqual(hashlib.sha256(raw).hexdigest(), part["sha256"])
                if binary:
                    self.assertEqual(raw, data)
                else:
                    self.assertEqual(json.loads(raw)["item"]["aggregatedOutput"], text)
        self.unchanged()


class LinkSafetyTest(unittest.TestCase):
    def test_templates_are_inert_and_specific_to_the_pending_kind(self):
        shapes = {"parent_question": {"text"}, "command_approval": {"decision"},
                  "file_approval": {"decision"}, "permissions": {"permissions", "scope"},
                  "user_input": {"answers"}, "elicitation": {"action", "content"}}
        for profile in PROFILES:
            for kind, shape in shapes.items():
                with self.subTest(profile=profile, kind=kind):
                    raw = request_summary({"id": "R", "task_id": "T", "kind": kind, "status": "pending",
                                           "params": {"decision": "accept", "human": True}})
                    shown = approval_routes.link(raw, profile)
                    self.assertEqual(shown["response_tool"], "codex_respond")
                    template = shown["response_template"]
                    self.assertEqual(set(template["response"]), shape)
                    self.assertEqual(template["pending_request_id"], "R")
                    self.assertNotIn('"accept"', json.dumps(template))
                    self.assertNotIn("human", template)
                    self.assertNotIn("response_template", raw)
                    self.assertEqual(shown["detail_arguments"], {"pending_request_id": "R", "view": "details"})
                    with self.assertRaises(BridgeError):
                        frontend_call("codex_respond", template, profile)
                    with self.assertRaises(BridgeError):
                        validate(template, CATALOG[profile]["codex_respond"]["inputSchema"])
                    legacy = archived_link(raw, "v0.4-" + profile)
                    self.assertNotIn("response_template", legacy)
                    for bad in ({"status": "answering"}, {"scope_verified": False},
                                {"pending_request_id": "other"}, {"request_id_kind": "operation"}):
                        self.assertNotIn("response_template", approval_routes.link({**raw, **bad}, profile))

    def test_continuations_are_local_and_cannot_offer_a_write_or_drop_a_pin(self):
        for profile in PROFILES:
            page = result_envelope({"id": "T", "status": "completed", "view": "result", "result": {
                "task_id": "T", "turn_id": "U", "result_id": "R", "next_offset": 2,
                "evidence_completeness": {"complete": False, "gaps": ["lost_event"]}}})
            args = {"task_id": "T", "turn_id": "U", "view": "result", "result_id": "R", "limit": 2}
            current = present_result("codex_get", page, profile, args)
            compact = CATALOG[profile]["codex_evidence"]["outputSchema"]
            expanded = output_schema("codex_evidence", profile=profile, expanded=True)
            for schema in (compact, expanded):
                check_schema(current, schema)
                for bad in ([], "cursor", 2, None):
                    self.assert_invalid({**current, "next_reads": [bad]}, schema)
                for field in ("tool", "arguments", "unit"):
                    invalid = deepcopy(current)
                    del invalid["next_reads"][0][field]
                    self.assert_invalid(invalid, schema)
                for field, value in (("task_id", 2), ("turn_id", {}), ("result_id", []), ("next_offset", False),
                                     ("evidence_completeness", {"complete": "yes"})):
                    invalid = deepcopy(current)
                    invalid["result"][field] = value
                    self.assert_invalid(invalid, schema)
            for change in ({"unit": "bytes"}, {"tool": "codex_respond"}, {"arguments": {}},
                           {"arguments": {**args, "operation_id": "K"}}, {"arguments": {"task_id": "T", "view": "result"}}):
                invalid = deepcopy(current)
                invalid["next_reads"][0].update(change)
                self.assert_invalid(invalid, expanded)
            for change in ({"turn_id": "U2"}, {"result_id": "new"}, {"task_id": "other"},
                           {"next_offset": 0}, {"next_offset": True}):
                invalid = {**page, "result": {**page["result"], **change}}
                shown = present_result("codex_get", invalid, profile, args)
                self.assertNotIn("next_reads", shown)
                self.assertIn("continuation_warning", shown)

    def assert_invalid(self, value, schema):
        with self.assertRaises(BridgeError):
            validate(value, schema)
        if Draft202012Validator:
            self.assertFalse(Draft202012Validator(schema).is_valid(value))

    def test_never_follow_an_unchanged_or_unsafe_cursor_and_never_copy_a_mutation(self):
        for profile in PROFILES:
            for cursor in ("before", "", False, ["scoped"], "password=hidden", "[REDACTED]"):
                page = {"data": [], "nextCursor": cursor}
                shown = present_result("codex_models", page, profile, {"cursor": "before"})
                self.assertIn("continuation_warning", shown)
                self.assertNotIn("next_reads", shown)
            task = {"id": "T", "status": "running", "view": "default", "pending_requests_next_cursor": "cursor"}
            args = {"prompt": "private", "request_id": "old", "human": True, "task_id": "T"}
            page = present_result("codex_send", task, profile, args)
            self.assertEqual(page["next_reads"], [{"tool": "codex_requests", "unit": "cursor",
                "arguments": {"task_id": "T", "view": "list", "cursor": "cursor", "limit": 50}}])
            self.assertIs(present_result("codex_send", task, "v0.4-" + profile, args), task)
            mismatch = present_result("codex_send", task, profile, {**args, "task_id": "other"})
            self.assertNotIn("next_reads", mismatch)
            self.assertIn("continuation_warning", mismatch)
            reply = {"resultType": "complete", **tool_result({**task, "request_id_kind": "operation"})}
            fallback = present_protocol(reply, profile)
            self.assertEqual(fallback["structuredContent"]["next_reads"], page["next_reads"])
            self.assertEqual(json.loads(fallback["content"][0]["text"]), fallback["structuredContent"])
