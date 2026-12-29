"""Client continuations for global outcomes and scoped pending requests."""

import json
from unittest.mock import AsyncMock, patch

from codex_local_mcp import outcomes
from codex_local_mcp.catalog_routes import present_result
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, dispatch, result_size, validate
from tests.test_service import ServiceHarness


class EventHarness(ServiceHarness):
    def task(self, name, *, project=None, parent=None, running=False):
        self.store.save("tasks", {"id": name, "thread_id": "native-" + name,
            "turn_id": "turn-" + name, "turn_status": "inProgress" if running else "completed",
            "status": "running" if running else "completed", "evidence_complete": True,
            "root_task_id": "parent" if parent else name, "parent_task_id": parent,
            "project": str(project or self.root)})

    def pending(self, owner, name):
        self.store.save("requests", {"id": name, "task_id": owner, "status": "pending",
            "kind": "parent_question", "params": {"question": name}})

    async def events(self, view="outcome", **args):
        page = await dispatch(self.service, "codex_events", {"view": view, **args})
        shown = present_result("codex_events", page, "full")
        validate(shown, BY_NAME["codex_events"]["outputSchema"])
        self.assertNotIn("tasks_next_offset", shown)
        if view == "outcome":
            self.assertEqual(shown["tasks_next_cursor"], page["tasks_next_cursor"])
        return page


class GlobalOutcomeTest(EventHarness):
    async def test_only_returned_offsets_reach_every_terminal_handoff(self):
        names = [f"task-{i}" for i in range(51)]
        with self.store.transaction():
            for name in names:
                self.task(name)
        for limit in (1, 7, 50):
            with self.subTest(limit=limit):
                seen, offset = [], 0
                while offset is not None:
                    page = await self.events(limit=limit, tasks_offset=offset)
                    self.assertEqual(len(page["outcomes"]), min(limit, len(names) - len(seen)))
                    for item in page["outcomes"]:
                        self.assertEqual(item["result_ref"]["arguments"]["task_id"], item["id"])
                        self.assertEqual(page["cursors"][item["id"]], item["cursor"])
                        seen.append(item["id"])
                    self.assertEqual(page["has_more"], page["tasks_next_offset"] is not None)
                    offset = page["tasks_next_offset"]
                    if offset is not None:
                        self.assertEqual(offset, len(seen))
                        self.assertLess(offset, len(names))
                self.assertEqual(seen, names[::-1])

    async def test_unchanged_tasks_consume_positions_but_no_slots_or_undelivered_cursors(self):
        for name in ("last", "second-change", "between", "first-change", "first"):
            self.task(name)
        initial = await self.events()
        old = initial["cursors"]
        self.assertFalse((await self.events(limit=1, cursors=old))["has_more"])
        for name in ("first-change", "second-change"):
            self.store.update("tasks", name, {"name": "changed"})
        for selector in ({}, {"task_ids": list(old)}):
            with self.subTest(selector=selector):
                first = await self.events(**selector, limit=1, cursors=old)
                self.assertEqual([t["id"] for t in first["outcomes"]], ["first-change"])
                self.assertEqual(first["cursors"]["second-change"], old["second-change"])
                self.assertEqual(first["cursors"]["first"], old["first"])
                self.assertTrue(first["has_more"])
                if selector:
                    self.assertIsNone(first["tasks_next_offset"])
                else:
                    selector = {"tasks_offset": first["tasks_next_offset"]}
                last = await self.events(**selector, limit=1, cursors=first["cursors"])
                self.assertEqual([t["id"] for t in last["outcomes"]], ["second-change"])
                self.assertFalse(last["has_more"])

    async def test_prior_cursor_beyond_the_window_survives_only_when_valid_and_visible(self):
        removed = self.root / "old"
        removed.mkdir()
        self.task("hidden", project=removed)
        names = [f"task-{i}" for i in range(51)]
        for name in names:
            self.task(name)
        first = await self.events()
        tail = await self.events(tasks_offset=first["tasks_next_offset"])
        old = {**first["cursors"], **tail["cursors"], "unknown": "untrusted"}
        removed.rmdir()
        for changed in ("task-50", "task-49"):
            self.store.update("tasks", changed, {"name": "new"})
        seen, follow = [], {"cursors": old}
        for _ in range(3):
            page = await self.events(limit=1, **follow)
            seen.extend(t["id"] for t in page["outcomes"])
            self.assertNotIn("hidden", page["cursors"])
            self.assertNotIn("unknown", page["cursors"])
            if page["tasks_next_offset"] is None:
                break
            follow = {"tasks_offset": page["tasks_next_offset"], "cursors": page["cursors"]}
        self.assertFalse(page["has_more"])
        self.assertEqual(seen, ["task-50", "task-49"])
        self.assertEqual(page["cursors"]["task-0"], old["task-0"])
        with self.assertRaises(BridgeError) as invalid:
            await self.events(cursors={**old, "task-0": old["task-1"]})
        self.assertEqual(invalid.exception.code, "cursor_expired")

    async def test_inaccessible_projects_are_filtered_only_during_discovery(self):
        removed = self.root / "removed"
        removed.mkdir()
        for name in ("hidden-last", "older", "hidden-middle", "newer", "hidden-first"):
            self.task(name, project=removed if name.startswith("hidden") else self.root)
            self.pending(name, "question-" + name)
        self.assertEqual(len((await self.events())["outcomes"]), 5)
        removed.rmdir()
        first = await self.events(limit=1, requests_limit=1)
        last = await self.events(limit=1, requests_limit=1, tasks_offset=first["tasks_next_offset"],
                                 requests_cursor=first["pending_requests_next_cursor"])
        for page, name, more in ((first, "newer", True), (last, "older", False)):
            self.assertEqual([t["id"] for t in page["outcomes"]], [name])
            self.assertEqual(page["pending_requests_total"], 2)
            self.assertEqual(page["pending_requests_has_more"], more)
            self.assertEqual(page["has_more"], more)
            self.assertNotIn("hidden", json.dumps(page))
        self.assertEqual([p["pending_requests"][0]["task_id"] for p in (first, last)], ["older", "newer"])
        self.assertEqual((await self.events(task_id="older"))["outcomes"][0]["id"], "older")
        for selector in ({"task_id": "hidden-middle"}, {"task_ids": ["older", "hidden-middle"]}):
            with self.assertRaises(BridgeError) as inaccessible:
                await self.events(**selector)
            self.assertEqual(inaccessible.exception.code, "bridge_error")

    async def test_discovery_propagates_broken_storage(self):
        self.task("invalid")
        self.store.db.execute("UPDATE projects SET data='{}'")
        with self.assertRaises(BridgeError) as invalid:
            await self.events()
        self.assertEqual(invalid.exception.code, "state_invalid")

    async def test_byte_limited_mixed_pages_keep_both_continuations(self):
        for i in range(6):
            self.task(f"task-{i}", running=i % 2 == 0)
            self.pending(f"task-{i - i % 2}", f"request-{i}")
        one = await self.events(limit=1, requests_limit=1)
        # Keep exactly the same margin above one served result, including
        # the passive detail link and both serialized body representations.
        controls = {"view": "outcome", "include_descendants": True, "limit": 1, "requests_limit": 1}
        budget = result_size(present_result("codex_events", one, "full", controls)) + 128
        seen, requests, follow = [], [], {}
        with patch.object(outcomes, "OUTCOME_BUDGET", budget):
            for _ in range(6):
                page = await self.events(limit=50, requests_limit=6, **follow)
                self.assertLessEqual(result_size(page), budget)
                for profile in ("full", "core", "v0.4-full", "v0.4-core"):
                    self.assertLessEqual(result_size(present_result("codex_events", page, profile,
                        {**controls, "limit": 50, "requests_limit": 6, **follow})), budget)
                self.assertEqual(page["pending_requests_total"], 6)
                seen.extend(t["id"] for t in page["outcomes"])
                requests.extend(r["pending_request_id"] for r in page["pending_requests"])
                if not page["has_more"]:
                    break
                follow = {"tasks_offset": page["tasks_next_offset"], "cursors": page["cursors"],
                          "requests_cursor": page["pending_requests_next_cursor"]}
        self.assertFalse(page["has_more"])
        self.assertEqual(seen, [f"task-{i}" for i in reversed(range(6))])
        self.assertEqual(requests, [f"request-{i}" for i in range(6)])

    async def test_constrained_page_never_returns_an_unusable_continuation(self):
        self.task("valid")
        with patch.object(outcomes, "OUTCOME_BUDGET", 1), self.assertRaises(BridgeError) as too_small:
            await self.events()
        self.assertEqual(too_small.exception.code, "result_too_large")
        # The signed form includes the JSON-escaped task ID. Keep the result
        # within the input schema even when the handoff itself would fit.
        name = "\u754c" * 260
        self.task(name)
        with self.assertRaises(BridgeError) as oversized:
            await self.events()
        self.assertEqual(oversized.exception.code, "result_too_large")
        self.assertEqual(oversized.exception.ids, {"task_id": name})


class PendingScopeTest(EventHarness):
    views = ("default", "compact", "outcome")

    async def test_child_question_does_not_make_exact_poll_ready(self):
        await self.service.ensure_backend()
        self.task("parent")
        self.task("child", parent="parent", running=True)
        await self.service.on_message({"id": 88, "method": "item/tool/call", "params": {
            "threadId": "native-child", "turnId": "turn-child", "callId": "context",
            "tool": "ask_parent", "arguments": {"question": "Offline question?"}}})
        for view in self.views:
            with self.subTest(view=view):
                args = {"task_id": "parent", "include_descendants": False}
                initial = await self.events(view, **args)
                follow = {"cursors": initial["cursors"]} if view == "outcome" else {"after": initial["cursor"]}
                wait = AsyncMock(side_effect=TimeoutError)
                with patch.object(self.service.changed, "wait", wait):
                    exact = await self.events(view, **args, **follow, wait_seconds=1)
                wait.assert_awaited_once()
                for page in (initial, exact):
                    self.assertEqual(page["events"], [])
                    self.assertEqual(page["pending_requests"], [])
                    self.assertEqual(page["pending_requests_total"], 0)
                family = await self.events(view, task_id="parent")
                self.assertEqual(family["pending_requests_total"], 1)
                self.assertEqual(family["pending_requests"][0]["task_id"], "child")
        standalone = await dispatch(self.service, "codex_requests", {"task_id": "parent"})
        self.assertEqual(standalone["total"], 1)

    async def test_pending_ids_and_events_follow_the_same_subtree(self):
        for name, parent in (("parent", None), ("child", "parent"), ("sibling", "parent"),
                             ("grandchild", "child"), ("outside", None)):
            self.task(name, parent=parent)
            self.store.event(name, "example", {})
        owners = ["sibling", "child", "grandchild", "parent", "outside"] * 2
        for i, owner in enumerate(owners):
            self.pending(owner, f"pending-{i}")
        for task, subtree in (("parent", set(owners) - {"outside"}), ("child", {"child", "grandchild"}),
                              ("sibling", {"sibling"})):
            for descendants in (False, True):
                selected = subtree if descendants else {task}
                expected = [f"pending-{i}" for i, owner in enumerate(owners) if owner in selected]
                for view in self.views:
                    with self.subTest(task=task, view=view, descendants=descendants):
                        follow, seen = {}, []
                        for _ in range(len(expected)):
                            page = await self.events(view, task_id=task, include_descendants=descendants,
                                                     requests_limit=1, **follow)
                            if view != "outcome":
                                self.assertEqual({e["task_id"] for e in page["events"]}, selected)
                            self.assertEqual(page["pending_requests_total"], len(expected))
                            seen.extend(r["id"] for r in page["pending_requests"])
                            cursor = page["pending_requests_next_cursor"]
                            self.assertEqual(page["pending_requests_has_more"], cursor is not None)
                            if cursor is None:
                                break
                            follow = {"requests_cursor": cursor}
                        self.assertIsNone(cursor)
                        self.assertEqual(seen, expected)

    async def test_family_continuations_survive_and_cross_scope_requires_restart(self):
        self.task("parent")
        self.task("child", parent="parent")
        for i, owner in enumerate(("parent", "child", "parent")):
            self.pending(owner, f"pending-{i}")
        for epoch, legacy in ((0, "requests:parent:1"), (3, "requests:parent:3:1")):
            self.store.db.execute("UPDATE retention_state SET request_epoch=?", (epoch,))
            standalone = await dispatch(self.service, "codex_requests", {"task_id": "parent", "cursor": legacy})
            self.assertEqual([r["task_id"] for r in standalone["requests"]], ["child", "parent"])
            for view in self.views:
                args = {"task_id": "parent", "requests_limit": 1}
                for family in (False, True):
                    with self.subTest(view=view, epoch=epoch, family=family):
                        page = await self.events(view, **args, include_descendants=family)
                        cursor = page["pending_requests_next_cursor"]
                        if family and view != "outcome":
                            self.assertEqual(cursor, legacy)
                        with self.assertRaises(BridgeError) as stale:
                            await self.events(view, **args, include_descendants=not family, requests_cursor=cursor)
                        self.assertEqual(stale.exception.code, "cursor_expired")
                        self.assertEqual(stale.exception.details, {"cursor_kind": "requests", "resume_cursor": None})
                        self.assertIn("restart", str(stale.exception).lower())

    async def test_child_only_wakeup_is_rechecked_before_matching_parent_wakeup(self):
        self.task("parent")
        self.task("child", parent="parent")
        for view in self.views:
            with self.subTest(view=view):
                args = {"task_id": "parent", "include_descendants": False}
                initial = await self.events(view, **args)
                follow = {"cursors": initial["cursors"]} if view == "outcome" else {"after": initial["cursor"]}
                wakes = iter(("child", "parent"))
                async def wake():
                    owner = next(wakes)
                    self.pending(owner, view + "-" + owner)
                with patch.object(self.service.changed, "wait", wake):
                    page = await self.events(view, **args, **follow, wait_seconds=25)
                self.assertEqual([r["id"] for r in page["pending_requests"]], [view + "-parent"])
                self.store.update("requests", view + "-parent", {"status": "resolved"})
