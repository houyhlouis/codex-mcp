"""Single-cursor delivery after native refresh or directly from the verified cache."""

import asyncio
import json
import unittest
from unittest.mock import patch

from codex_local_mcp import children
from codex_local_mcp.backend import OptionalCapabilityUnavailable
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, dispatch, result_size, validate
from tests.history import catalog_for as tool_catalog
from tests.history.catalog_routes import present_result
from scripts.routing.fixture import CHILDREN, trial_fixture
from scripts.routing.protocol import CASES, load_candidates
from tests.helpers import read_fake_history
from tests.test_service import ServiceHarness


class SubagentCatalogTest(unittest.IsolatedAsyncioTestCase):
    def test_catalog_explains_one_continuation_for_both_sources(self):
        for version in MCP_VERSIONS:
            with self.subTest(version=version):
                tool = next(t for t in tool_catalog(version) if t["name"] == "codex_subagents")
                for term in ("refresh=true", "refresh=false", "cached", "cursor=nextCursor until null",
                             "can_accept_direct_input", "parent"):
                    self.assertIn(term, tool["description"])
                self.assertNotIn("offset", tool["inputSchema"]["properties"])
                for profile in ("v0.4-full", "v0.4-core"):
                    old = next(t for t in tool_catalog(version, profile) if t["name"] == "codex_subagents")
                    self.assertEqual(old["inputSchema"]["properties"]["offset"]["default"], 0)

    async def test_working_candidate_follows_one_scoped_cursor_end_to_end(self):
        async with trial_fixture("RT-15") as fixture:
            step = CASES["RT-15"]["gold"]
            children_seen = {}
            arm = load_candidates()["full"]
            for _ in range(3):
                page = await fixture.execute(arm, step["tool"], step["arguments"])
                self.assertTrue(page["ok"])
                for child in page["subagents"]:
                    self.assertNotIn(child["thread_id"], children_seen)
                    children_seen[child["thread_id"]] = child["can_accept_direct_input"]
                if page["nextCursor"] is not None:
                    step, = page["next_steps"]
                    self.assertEqual(step["arguments"]["cursor"], page["nextCursor"])
                    self.assertNotIn("offset", step["arguments"])
            self.assertIsNone(page["nextCursor"])
            self.assertFalse(page["next_steps"])
            self.assertEqual(children_seen, CHILDREN)
            self.assertEqual(fixture.broker_calls, 3)


class SubagentPaginationTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        self.parent = self.service.task(task["id"])

    def local_child(self, child_id, **fields):
        return self.service.lifecycle.create({**self.parent, "id": child_id, "thread_id": f"native-{child_id}",
            "parent_task_id": self.parent["id"], "root_task_id": self.parent["id"], "native_child": True,
            "status": "idle", "turn_id": None, **fields})

    async def seed_native_children(self, *thread_ids, archived=False, parents=None):
        await self.service.backend.close()
        history = read_fake_history(self.state)
        parent_thread = self.parent["thread_id"]
        for thread_id in thread_ids:
            history[thread_id] = {"id": thread_id, "parent_id": (parents or {}).get(thread_id, parent_thread),
                "session_id": parent_thread, "options": history[parent_thread]["options"], "turns": [],
                "archived": archived, "direct": False}
        (self.state / "fake-history.json").write_text(json.dumps(history), encoding="utf-8")

    async def subagents(self, **arguments):
        return await dispatch(self.service, "codex_subagents", {"task_id": self.parent["id"], **arguments})

    async def follow(self, page):
        step, = page["next_steps"]
        self.assertEqual(step["tool"], "codex_subagents")
        self.assertEqual(step["arguments"]["cursor"], page["nextCursor"])
        self.assertNotIn("offset", step["arguments"])
        result = await dispatch(self.service, step["tool"], step["arguments"])
        served = present_result(step["tool"], result, "full")
        validate(served, BY_NAME[step["tool"]]["outputSchema"])
        self.assertNotIn("next_offset", served)
        self.assertEqual(served["nextCursor"], result["nextCursor"])
        return result

    async def test_discovery_snapshots_then_enumerate_known_and_new_children_once(self):
        local_only = self.local_child("0-local-only")
        known = self.local_child("known")
        await self.seed_native_children(known["thread_id"], "native-new-a", "native-new-b")

        page = await self.subagents(limit=1)
        for native in ("1", "2"):
            self.assertNotEqual(page["nextCursor"], native)
            self.assertFalse(page["discovery_complete"])
            self.assertEqual(page["subagents"], [])
            self.assertIsNone(page["next_offset"])
            self.assertIs(page["next_steps"][0]["arguments"]["refresh"], True)
            page = await self.follow(page)

        self.assertTrue(page["discovery_complete"])
        self.assertEqual([c["id"] for c in page["subagents"]], [local_only["id"]])
        enumerated = []
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Enumeration called native Codex")):
            for offset in range(4):
                self.assertEqual(page["next_offset"], offset + 1 if offset < 3 else None)
                child, = page["subagents"]
                self.assertEqual(child["parent_task_id"], self.parent["id"])
                enumerated.append((child["thread_id"], child["can_accept_direct_input"]))
                if offset < 3:
                    page = await self.follow(page)
        self.assertIsNone(page["nextCursor"])
        self.assertEqual(page["next_steps"], [])
        self.assertCountEqual(enumerated, [(local_only["thread_id"], True), (known["thread_id"], False),
                                           ("native-new-a", False), ("native-new-b", False)])

        summaries, offset = [], 0
        for expected_offset in (1, 2, 3, None):
            view = await dispatch(self.service, "codex_get", {"task_id": self.parent["id"],
                "subagents_offset": offset, "subagents_limit": 1})
            child, = view["subagents"]
            summaries.append((child["thread_id"], child["can_accept_direct_input"]))
            offset = view["subagents_next_offset"]
            self.assertEqual(offset, expected_offset)
        self.assertCountEqual(summaries, enumerated)

    async def test_archived_discovery_pages_enumerate_only_locally_verified_archives(self):
        first = self.local_child("archived-a", archived=True)
        last = self.local_child("archived-b", archived=True)
        self.local_child("active")
        await self.seed_native_children(first["thread_id"], "unverified-archive", archived=True)

        page = await self.subagents(archived=True, limit=1, offset=1)
        self.assertNotEqual(page["nextCursor"], "1")
        self.assertFalse(page["subagents"])
        page = await self.follow(page)
        self.assertEqual([c["id"] for c in page["subagents"]], [last["id"]])
        self.assertIsNone(page["nextCursor"])
        self.assertIsNone(page["next_offset"])
        self.assertEqual(page["next_steps"], [])
        page = await self.subagents(archived=True, refresh=False, limit=1)
        for expected in (first, last):
            child, = page["subagents"]
            self.assertEqual(child["id"], expected["id"])
            self.assertTrue(child["archived"])
            if page["next_steps"]:
                page = await self.follow(page)
        self.assertEqual(page["next_steps"], [])
        self.assertIsNone(self.service.task_for_thread("unverified-archive"))

    async def test_byte_limited_page_resumes_after_the_last_returned_child(self):
        self.local_child("0-before-offset")
        ids = [f"large-{i:02d}" for i in range(28)]
        summary = "x" * (120 * 1024)
        for child_id in ids:
            self.local_child(child_id, status="completed", turn_id=f"turn-{child_id}", summary=summary)

        # Full summaries now live only in codex_get. Constrain the compact
        # page itself to exercise the same last-delivered boundary.
        with patch.object(children, "PAGE_BUDGET", 8192):
            first = await self.subagents(refresh=False, offset=1, limit=len(ids))
            self.assertLessEqual(result_size({"subagents": first["subagents"]}), children.PAGE_BUDGET)
        returned = [c["id"] for c in first["subagents"]]
        self.assertGreater(len(returned), 0)
        self.assertLess(len(returned), len(ids))
        self.assertTrue(all("summary" not in c for c in first["subagents"]))
        self.assertEqual(first["next_offset"], 1 + len(returned))
        last = await self.follow(first)
        self.assertEqual(returned + [c["id"] for c in last["subagents"]], ids)
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["next_steps"], [])

    async def test_empty_discovery_terminates_without_repeat(self):
        page = await self.subagents()
        self.assertTrue(page["discovery_complete"])
        self.assertIsNone(page["nextCursor"])
        self.assertEqual(page["subagents"], [])
        self.assertEqual(page["next_steps"], [])
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Cached read called native")):
            last = await self.subagents(refresh=False)
        self.assertEqual(last["subagents"], [])
        self.assertIsNone(last["next_offset"])
        self.assertEqual(last["next_steps"], [])

    async def test_duplicate_native_pages_delayed_adoption_and_nested_ownership(self):
        direct = [f"direct-{i:02}" for i in range(53)]
        nested = [f"nested-{i:02}" for i in range(53)]
        # Seeing a grandchild before its direct parent requires a verified
        # ancestor read. Duplicate rows on later pages must not join it twice.
        parents = dict.fromkeys(nested, direct[-1])
        await self.seed_native_children(*nested, *direct, parents=parents)
        original = self.service.backend.call
        reads, resumes, previous = [], [], []
        async def overlapping(method, params, **kwargs):
            result = await original(method, params, **kwargs)
            if method == "thread/list":
                reads.append(params["cursor"])
                data = result["data"]
                result = {**result, "data": previous + data}
                previous[:] = data[-2:]
            elif method == "thread/resume":
                resumes.append(params["threadId"])
                if params["threadId"] == nested[0]:
                    result["thread"].pop("canAcceptDirectInput", None)
            return result
        with (patch.object(self.service.backend, "call", overlapping),
              patch.object(self.service, "get", side_effect=AssertionError("Full child inspection"))):
            page = await self.subagents(limit=17)
            self.assertFalse(page["discovery_complete"])
            early = self.local_child("0-delayed")
            records = []
            while True:
                if not page["discovery_complete"]:
                    self.assertFalse(page["subagents"])
                records.extend(page["subagents"])
                if not page["next_steps"]:
                    break
                page = await self.follow(page)
                self.assertLessEqual(len(reads), 7)
        self.assertEqual(len(reads), 7)
        self.assertCountEqual(resumes, direct + nested)
        self.assertCountEqual([c["thread_id"] for c in records], direct + nested + [early["thread_id"]])
        owner = self.service.task_for_thread(direct[-1])["id"]
        for child in records:
            expected_parent = owner if child["thread_id"] in nested else self.parent["id"]
            self.assertEqual(child["parent_task_id"], expected_parent)
            self.assertEqual(child["root_task_id"], self.parent["id"])
            if child["thread_id"] != early["thread_id"]:
                self.assertIs(child["can_accept_direct_input"], None if child["thread_id"] == nested[0] else False)
        branch = await self.subagents(task_id=owner, refresh=False, limit=100)
        self.assertCountEqual([c["thread_id"] for c in branch["subagents"]], nested)
        with self.assertRaisesRegex(BridgeError, "parent"):
            await self.service.send(owner, "disallowed direct follow-up")

    async def test_cached_page_batches_inbox_counts_usage_and_projection_reads(self):
        with self.store.transaction():
            for i in range(75):
                self.local_child(f"C{i:02d}", parent_task_id="C00" if i else self.parent["id"])
                self.store.save("requests", {"id": f"R{i}", "task_id": f"C{i:02d}", "kind": "parent_question",
                    "status": "pending", "params": {"question": "?"}})
        sql = []
        self.store.db.set_trace_callback(sql.append)
        try:
            with (patch.object(self.service, "get", side_effect=AssertionError("Full inspection")),
                  patch.object(self.service.backend, "call", side_effect=AssertionError("Native call")),
                  patch.object(self.store, "_decode", wraps=self.store._decode) as bodies,
                  patch.object(self.service.resources, "usage", wraps=self.service.resources.usage) as usage):
                page = await self.subagents(limit=50, refresh=False)
        finally:
            self.store.db.set_trace_callback(None)
        usage.assert_called_once()
        self.assertLessEqual(len(sql), 20, sql)
        self.assertEqual(len([q for q in sql if "JOIN requests " in q]), 1)
        self.assertEqual([c.args[0] for c in bodies.call_args_list], ["projects"])
        self.assertEqual(len(page["subagents"]), 50)
        expected_usage = self.service.resources.usage(self.parent["id"], compact=True)
        for child in page["subagents"]:
            self.assertEqual(child["pending_requests_total"], 75 if child["id"] == "C00" else 1)
            self.assertEqual(child["family_usage"]["children"], 75)
            self.assertEqual(child["family_usage"], expected_usage)

    async def test_child_query_vm_steps_are_independent_of_other_families(self):
        self.local_child("first")
        for i in range(52):
            self.local_child(f"nested-{i}", parent_task_id="first")

        async def steps():
            total = 0
            def progress():
                nonlocal total
                total += 1
                return 0
            self.store.db.set_progress_handler(progress, 1)
            try:
                result = await self.subagents(refresh=False, limit=1)
            finally:
                self.store.db.set_progress_handler(None, 0)
            self.assertEqual(result["subagents"][0]["id"], "first")
            return total

        before = await steps()
        with self.store.transaction():
            for i in range(1000):
                self.store.save("tasks", {"id": f"unrelated-{i}", "status": "completed",
                    "project": self.parent["project"], "project_id": self.parent["project_id"]})
        self.assertLessEqual(await steps(), before + 100)

    async def test_stale_or_unavailable_discovery_gives_explicit_recovery(self):
        await self.seed_native_children("A", "B")
        page = await self.subagents(limit=1)
        await self.service.backend.close()
        with self.assertRaises(BridgeError) as stale:
            await self.follow(page)
        self.assertEqual(stale.exception.code, "cursor_expired")
        self.assertIn("Restart", stale.exception.next_steps[0])
        await self.service.ensure_backend()
        missing = OptionalCapabilityUnavailable("thread/list", "fixture", {}, field="ancestorThreadId")
        with patch.object(self.service.backend, "call", side_effect=missing) as call:
            with self.assertRaises(OptionalCapabilityUnavailable) as denied:
                await self.subagents()
            call.assert_awaited_once()
            self.assertIn("refresh=false", str(denied.exception.next_steps))
            cached = await self.subagents(refresh=False)
            self.assertCountEqual([c["thread_id"] for c in cached["subagents"]], ["A"])
            call.assert_awaited_once()

    async def test_final_page_waits_for_adoption_before_freezing_delivery(self):
        await self.seed_native_children("delayed")
        gate = self.gate_call("delayed-join", "thread/resume", before=True)
        pending = asyncio.create_task(self.subagents(limit=1))
        try:
            await gate.wait()
            self.assertFalse(pending.done())
            self.assertIsNone(self.service.task_for_thread("delayed"))
        finally:
            gate.release.set()
        page = await asyncio.wait_for(pending, 5)
        self.assertEqual([t["thread_id"] for t in page["subagents"]], ["delayed"])
        self.assertIsNone(page["nextCursor"])

    async def test_unavailable_parent_stops_discovery_before_join(self):
        await self.seed_native_children("unowned")
        gate = self.gate_call("listed", "thread/list")
        pending = asyncio.create_task(self.subagents())
        try:
            await gate.wait()
            self.service.lifecycle.archive(self.parent["id"], "delete")
        finally:
            gate.release.set()
        with self.assertRaises(BridgeError) as stale:
            await asyncio.wait_for(pending, 5)
        self.assertEqual(stale.exception.code, "cursor_expired")
        self.assertIsNone(self.service.task_for_thread("unowned"))

    async def test_unrelated_branch_returned_by_native_cannot_be_joined(self):
        branch = self.local_child("branch")
        await self.seed_native_children("native-branch", "sibling", "foreign",
                                        parents={"foreign": "sibling"})
        await self.service.ensure_backend()
        call = self.service.backend.call
        foreign = (await call("thread/read", {"threadId": "foreign", "includeTurns": False}))["thread"]
        async def wrong_branch(method, params, **kwargs):
            if method == "thread/list":
                self.assertEqual(params["ancestorThreadId"], "native-branch")
                return {"data": [foreign], "nextCursor": None}
            self.assertNotEqual(method, "thread/resume")
            return await call(method, params, **kwargs)
        with patch.object(self.service.backend, "call", wrong_branch):
            page = await self.subagents(task_id=branch["id"])
        self.assertEqual(page["subagents"], [])
        self.assertIsNone(self.service.task_for_thread("sibling"))
        self.assertIsNone(self.service.task_for_thread("foreign"))

    async def test_native_cursor_cycle_and_wrong_owner_do_not_escape_scope(self):
        self.local_child("branch")
        pages = iter(("A", "B", "A", "B"))
        async def cycle(method, params, **kwargs):
            self.assertEqual(method, "thread/list")
            return {"data": [], "nextCursor": next(pages)}
        with patch.object(self.service.backend, "call", cycle):
            page = await self.subagents()
            with self.assertRaises(BridgeError) as crossed:
                await self.subagents(task_id="branch", cursor=page["nextCursor"])
            self.assertEqual(crossed.exception.code, "cursor_expired")
            with self.assertRaises(BridgeError) as invalid:
                for _ in range(3):
                    page = await self.follow(page)
            self.assertEqual(invalid.exception.code, "cursor_expired")
            self.assertIn("Restart", invalid.exception.next_steps[0])

    async def test_delivery_rechecks_visibility_and_rejects_changed_scope(self):
        for name in "ABCDE":
            self.local_child(name)
        page = await self.subagents(refresh=False, limit=1)
        self.assertEqual(page["subagents"][0]["id"], "A")
        cursor = page["nextCursor"]
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Cursor leaked to native")):
            for options in ({"refresh": True}, {"archived": True}, {"task_id": "A"},
                            {"cursor": cursor + "x"}, {"cursor": "1"}):
                with self.subTest(options=options), self.assertRaises(BridgeError) as invalid:
                    await self.subagents(**{"refresh": False, "cursor": cursor, **options})
                self.assertEqual(invalid.exception.code, "cursor_expired")
                self.assertIn("Restart", invalid.exception.next_steps[0])
        self.service.lifecycle.archive("A", "delete")
        self.service.lifecycle.archive("B", "archive")
        self.service.lifecycle.archive("C", "delete")
        self.local_child("DD-new")
        last = await self.subagents(refresh=False, cursor=cursor)
        self.assertEqual([t["id"] for t in last["subagents"]], ["D", "E"])
        self.assertIsNone(last["nextCursor"])
        self.service.lifecycle.archive(self.parent["id"], "delete")
        with self.assertRaises(BridgeError) as lost:
            await self.follow(page)
        self.assertEqual(lost.exception.code, "cursor_expired")
        self.assertIn("Restart", lost.exception.next_steps[0])

    async def test_damaged_cached_parent_cannot_redirect_input(self):
        self.local_child("child")
        with self.store.transaction():
            self.store.db.execute("""UPDATE tasks SET projection=json_set(projection,'$.parent_task_id','wrong')
                WHERE id='child'""")
        with self.assertRaises(BridgeError) as invalid:
            await self.subagents(refresh=False)
        self.assertEqual(invalid.exception.code, "state_invalid")
        self.store.check_projections(rebuild=True)
        child, = (await self.subagents(refresh=False))["subagents"]
        self.assertEqual(child["parent_task_id"], self.parent["id"])

    async def test_parent_projection_must_match_ownership_before_native_or_cached_reads(self):
        self.local_child("child-a")
        self.local_child("child-b")
        first = await self.subagents(refresh=False, limit=1)
        owner = self.parent["id"]
        with patch.object(self.service, "ensure_backend", side_effect=AssertionError("Unexpected startup")), \
                patch.object(self.service.backend, "call", side_effect=AssertionError("Unverified native scope")):
            for field, value in (("thread_id", "unrelated"), ("session_id", "wrong"), ("parent_task_id", "other"),
                                 ("root_task_id", "other"), ("project_id", "external"), ("project", "/other"),
                                 ("archived", 1), ("deleted", 1)):
                with self.subTest(field=field):
                    with self.store.transaction():
                        self.store.db.execute("UPDATE tasks SET projection=json_set(projection,?,?) WHERE id=?",
                                              ("$." + field, value, owner))
                    for args in ({}, {"refresh": False}, {"refresh": False, "cursor": first["nextCursor"]}):
                        with self.assertRaises(BridgeError) as invalid:
                            await self.subagents(**args)
                        self.assertEqual(invalid.exception.code, "state_invalid")
                    self.assertTrue(self.store.check_projections(rebuild=True)["rebuilt"])
                    self.assertEqual((await self.follow(first))["subagents"][0]["id"], "child-b")
            # Even matching derived values must not override the recorded thread.
            with self.store.transaction():
                self.store.db.execute("""UPDATE tasks SET thread_id='unrelated',
                    projection=json_set(projection,'$.thread_id','unrelated') WHERE id=?""", (owner,))
            with self.assertRaises(BridgeError) as invalid:
                await self.subagents()
            self.assertEqual(invalid.exception.code, "state_invalid")
            self.assertTrue(self.store.check_projections(rebuild=True)["rebuilt"])
        self.assertEqual([t["id"] for t in (await self.subagents())["subagents"]], ["child-a", "child-b"])

    async def test_root_with_implicit_root_identity_can_enumerate_cached_children(self):
        root = self.service.lifecycle.create({"id": "root", "thread_id": "root-thread", "project": self.parent["project"],
                                              "status": "idle"})
        self.assertNotIn("root_task_id", root)
        self.local_child("child", root_task_id="root", parent_task_id="root")
        child, = (await self.subagents(task_id="root", refresh=False))["subagents"]
        self.assertEqual(child["parent_task_id"], "root")
