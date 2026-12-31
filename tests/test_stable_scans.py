"""Newest-first keysets must survive churn without transferring authority."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp import outcomes, protocol_tasks
from codex_local_mcp.catalog_routes import present_result
from codex_local_mcp.retention import Retention
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, arguments, dispatch, encoded_size, result_size, validate
from tests.test_execution_maintenance import execution
from tests.test_service import ServiceHarness


class StableScanTest(ServiceHarness):
    def task(self, task_id, path=None, **extra):
        return self.service.lifecycle.create({"id": task_id, "thread_id": "thread-" + task_id,
            "status": "completed", "turn_id": "turn-" + task_id, "turn_status": "completed",
            "project": str(path or self.root), **extra})

    async def page(self, name, **options):
        view = "compact" if name == "codex_list" else "outcome"
        args = arguments(name, {"view": view, **options})
        result = await dispatch(self.service, name, args)
        served = present_result(name, result, "full", args)
        validate(served, BY_NAME[name]["outputSchema"])
        if name == "codex_list":
            self.assertEqual(served["source"], "bridge")
            self.assertNotIn("next_offset", served)
        else:
            self.assertNotIn("tasks_next_offset", served)
        return served

    async def test_ten_thousand_tasks_and_full_execution_namespace(self):
        project = self.service.select_project(str(self.root))
        with self.store.transaction():
            for i in range(10000):
                self.task(f"task{i}", project_id=project["id"], thread_id=f"thread{i}", turn_id=f"turn{i}")
            self.store.db.executemany("INSERT INTO metadata(key,value) VALUES (?,?)",
                ((protocol_tasks.PREFIX + f"{i:032x}", json.dumps(execution(i))) for i in range(1024)))
        saved = {}
        with (patch.object(protocol_tasks, "_decode", side_effect=AssertionError("Unrelated execution read")),
              patch.object(self.store, "all", side_effect=AssertionError("Unbounded query"))):
            for name, records, argument, continuation, limit in (
                    ("codex_list", "tasks", "cursor", "next_cursor", 200),
                    ("codex_events", "outcomes", "tasks_cursor", "tasks_next_cursor", 50)):
                with self.subTest(name=name):
                    seen, args = [], {}
                    for i in range(10000 // limit):
                        page = await self.page(name, limit=limit, **args)
                        self.assertEqual(len(page[records]), limit)
                        seen.extend(row["id"] for row in page[records])
                        if name == "codex_events":
                            saved.update(page["cursors"])
                        if not page[continuation]:
                            break
                        args = {argument: page[continuation]}
                        await asyncio.sleep(0)
                    self.assertIsNone(page[continuation])
                    self.assertEqual(seen, [f"task{i}" for i in reversed(range(10000))])
            self.assertEqual(len(saved), 10000)
            self.assertGreater(encoded_size(saved), 1024 * 1024)
            self.service.lifecycle.metadata("task0", {"name": "changed"})
            # A direct caller can retain the entire map, even though it is
            # too large for one stdio frame. The echo must remain bounded.
            changed, args = [], {}
            with patch.object(outcomes, "forward_cursors", side_effect=AssertionError("Scanning future windows")):
                for _ in range(200):
                    page = await self.page("codex_events", limit=1, requests_limit=1, cursors=saved, **args)
                    self.assertTrue(page["cursors_partial"])
                    self.assertIn("Merge", page["cursor_guidance"])
                    self.assertEqual(page["cursors"], {t["id"]: t["cursor"] for t in page["outcomes"]})
                    self.assertLessEqual(result_size(page), outcomes.OUTCOME_BUDGET)
                    changed.extend(page["outcomes"])
                    saved.update(page["cursors"])
                    if not page["tasks_next_cursor"]:
                        break
                    args = {"tasks_cursor": page["tasks_next_cursor"]}
                    await asyncio.sleep(0)
            self.assertIsNone(page["tasks_next_cursor"])
            self.assertEqual([row["id"] for row in changed], ["task0"])
            self.assertEqual(saved["task0"], changed[0]["cursor"])
            self.assertEqual(len(saved), 10000)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM metadata WHERE key GLOB 'mcp_execution:*'").fetchone()[0], 1024)

    async def test_bounded_client_merges_only_the_selected_window_and_drains_live_inbox(self):
        # Eight changes in the last window outlive its three request pages.
        for i in range(108):
            self.task(str(i))
        for i in range(3):
            self.store.save("requests", {"id": "R" + str(i), "task_id": "0", "kind": "parent_question",
                            "status": "pending", "params": {"question": "?"}})
        saved = {}
        async def sweep():
            changes, pending, listing = [], set(), {}
            while True:
                tasks = await self.page("codex_list", limit=50, **listing)
                ids = [row["id"] for row in tasks["tasks"]]
                inbox = {}
                for _ in range(54):
                    batch = {"task_ids": ids, "cursors": {k: saved[k] for k in ids if k in saved},
                             "limit": 1, "requests_limit": 1, **inbox}
                    self.assertLess(encoded_size(batch), 1024 * 1024)
                    page = await self.page("codex_events", **batch)
                    changes.extend(row["id"] for row in page["outcomes"])
                    saved.update(page["cursors"])
                    pending.update(req["id"] for req in page["pending_requests"])
                    if not page["has_more"]:
                        break
                    # Hold the last non-null request position while draining
                    # remaining changes. Never re-open page one of the inbox.
                    if page["pending_requests_has_more"]:
                        inbox = {"requests_cursor": page["pending_requests_next_cursor"]}
                self.assertFalse(page["has_more"])
                if tasks["next_cursor"] is None:
                    return changes, pending
                listing = {"cursor": tasks["next_cursor"]}
        expected = {"R0", "R1", "R2"}
        self.assertEqual(await sweep(), ([str(i) for i in reversed(range(108))], expected))
        self.service.lifecycle.metadata("0", {"name": "changed"})
        self.service.lifecycle.archive("100", "delete")
        self.task("new")
        self.assertEqual(await sweep(), (["new", "0"], expected))
        self.assertEqual(await sweep(), ([], expected))

    async def test_large_map_validates_deferred_tokens_in_their_own_window(self):
        for i in range(53):
            self.task(str(i))
        saved = (await self.page("codex_events"))["cursors"]
        saved.update((await self.page("codex_events", tasks_offset=50))["cursors"])
        saved.update({f"unknown{i}": "untrusted" for i in range(outcomes.CARRY_LIMIT)})
        saved["0"] = saved["1"]
        first = await self.page("codex_events", cursors=saved)
        self.assertTrue(first["cursors_partial"])
        self.assertEqual(first["cursors"], {})
        self.service.lifecycle.archive("52", "delete")
        with self.assertRaises(BridgeError) as invalid:
            await self.page("codex_events", tasks_cursor=first["tasks_next_cursor"], cursors=saved)
        self.assertEqual(invalid.exception.code, "cursor_expired")
        self.assertEqual(invalid.exception.ids, {"task_id": "0"})
        del saved["0"]
        tail = await self.page("codex_events", tasks_cursor=first["tasks_next_cursor"], cursors=saved)
        self.assertEqual(list(tail["cursors"]), ["0"])
        self.assertEqual([t["id"] for t in tail["outcomes"]], ["0"])

    async def test_oversized_echo_cannot_hide_or_acknowledge_omitted_changes(self):
        for i in range(50):
            self.task(str(i))
        saved = (await self.page("codex_events"))["cursors"]
        for name in ("49", "0"):
            self.service.lifecycle.metadata(name, {"name": "changed"})
        with patch.object(outcomes, "OUTCOME_BUDGET", 5000):
            first = await self.page("codex_events", cursors=saved)
            self.assertTrue(first["cursors_partial"])
            self.assertEqual(list(first["cursors"]), ["49"])
            self.assertLessEqual(result_size(first), 5000)
            saved.update(first["cursors"])
            last = await self.page("codex_events", cursors=saved, tasks_cursor=first["tasks_next_cursor"])
            self.assertEqual(list(last["cursors"]), ["0"])
            self.assertIsNone(last["tasks_next_cursor"])

    async def test_mutations_live_access_recheck_and_replaced_lookahead(self):
        lost = self.root / "missing"
        lost.mkdir()
        for name in ("oldest", "still-visible", "lost", "remove", "archive", "lookahead", "second", "first"):
            self.task(name, lost if name == "lost" else None)
        pages = {}
        for name in ("codex_list", "codex_events"):
            pages[name] = await self.page(name, limit=2)
        lost.rmdir()
        self.service.lifecycle.archive("first", "delete")
        self.service.lifecycle.archive("archive", "archive")
        self.service.lifecycle.archive("lookahead", "delete")
        # Physical loss is stronger than normal deletion, which keeps tombstones.
        with self.store.transaction():
            self.store.db.execute("DELETE FROM tasks WHERE id IN ('second','remove')")
        self.task("new")
        for name, field, argument, continuation in (
                ("codex_list", "tasks", "cursor", "next_cursor"),
                ("codex_events", "outcomes", "tasks_cursor", "tasks_next_cursor")):
            with self.subTest(name=name):
                first = pages[name]
                self.assertEqual([t["id"] for t in first[field]], ["first", "second"])
                page = await self.page(name, limit=1, **{argument: first[continuation]})
                self.assertEqual([(t["id"], t["archived"]) for t in page[field]], [("archive", True)])
                tail = await self.page(name, **{argument: page[continuation]})
                self.assertEqual([t["id"] for t in tail[field]], ["still-visible", "oldest"])
                self.assertIsNone(tail[continuation])
                self.assertNotIn('"lost"', json.dumps(tail))
        lost.mkdir()
        for name, field in (("codex_list", "tasks"), ("codex_events", "outcomes")):
            fresh = await self.page(name)
            self.assertEqual([t["id"] for t in fresh[field]], ["new", "archive", "lost", "still-visible", "oldest"])

    async def test_forgery_cross_scope_and_database_replacement_require_restart(self):
        for name in "ABC":
            self.task(name)
            self.store.save("requests", {"id": "R" + name, "task_id": name, "kind": "parent_question",
                            "status": "pending", "params": {"question": "?"}})
        listing = (await self.page("codex_list", limit=1))["next_cursor"]
        initial = await self.page("codex_events", limit=1, requests_limit=1)
        scan, request = initial["tasks_next_cursor"], initial["pending_requests_next_cursor"]
        per_task = initial["outcomes"][0]["cursor"]
        for name, fields in (
                ("codex_list", {"cursor": scan}), ("codex_list", {"cursor": listing, "view": "default"}),
                ("codex_events", {"tasks_cursor": listing}), ("codex_events", {"tasks_cursor": request}),
                ("codex_events", {"tasks_cursor": per_task}), ("codex_events", {"requests_cursor": scan}),
                ("codex_events", {"tasks_cursor": scan, "include_descendants": False}),
                ("codex_events", {"tasks_cursor": scan, "task_id": "C"}),
                ("codex_events", {"tasks_cursor": scan, "task_ids": ["C"]})):
            with self.subTest(name=name, fields=fields):
                await self.expired(name, **fields)
        for name, arg, token in (("codex_list", "cursor", listing), ("codex_events", "tasks_cursor", scan),
                                 ("codex_events", "requests_cursor", request)):
            for altered in (token[0:-1] + ("1" if token[-1] != "1" else "0"), token + ".", "page:%%%%." + "0" * 64,
                            token.replace(".", "=."), "not-a-page", "🔥"):
                with self.subTest(name=name, arg=arg, altered=altered):
                    await self.expired(name, **{arg: altered})
        self.store.db.execute("UPDATE supervision_state SET identity='replacement'")
        await self.expired("codex_list", cursor=listing)
        await self.expired("codex_events", tasks_cursor=scan)
        await self.expired("codex_events", requests_cursor=request)

    async def expired(self, name, **fields):
        with self.assertRaises(BridgeError) as stale:
            await self.page(name, **fields)
        self.assertEqual(stale.exception.code, "cursor_expired")
        self.assertIn("restart", " ".join(stale.exception.next_steps).lower())
        self.assertIsNone(stale.exception.details["resume_cursor"])

    async def test_committed_compaction_expires_scans_and_rollback_keeps_them(self):
        for name in "ABC":
            self.task(name)
        listing = (await self.page("codex_list", limit=1))["next_cursor"]
        scan = (await self.page("codex_events", limit=1))["tasks_next_cursor"]
        with self.assertRaises(RuntimeError), self.store.transaction():
            self.store.db.execute("UPDATE supervision_state SET retention_epoch=retention_epoch+1")
            self.task("transient")
            raise RuntimeError("roll back")
        for name, field, args in (("codex_list", "tasks", {"cursor": listing}),
                                  ("codex_events", "outcomes", {"tasks_cursor": scan})):
            self.assertEqual([t["id"] for t in (await self.page(name, **args))[field]], ["B", "A"])
        maintenance = Retention(self.store, clock=lambda: 10000)
        dry_run = maintenance.plan(100)
        maintenance.commit(dry_run["plan_id"], compact=True)
        await self.expired("codex_list", cursor=listing)
        await self.expired("codex_events", tasks_cursor=scan)

    async def test_byte_trimming_advances_only_past_delivered_outcomes(self):
        for i in range(12):
            self.task(str(i))
        initial = await self.page("codex_events", limit=1)
        budget = result_size(initial) + 128
        args, seen = {}, []
        with patch.object(outcomes, "OUTCOME_BUDGET", budget):
            for i in range(12):
                page = await self.page("codex_events", limit=12, **args)
                self.assertLessEqual(result_size(page), budget)
                self.assertEqual(len(page["outcomes"]), 1)
                seen.extend(t["id"] for t in page["outcomes"])
                self.assertEqual(list(page["cursors"]), [seen[-1]])
                if not i:
                    self.service.lifecycle.archive("11", "delete")
                    self.task("12")
                if not page["has_more"]:
                    break
                args = {"tasks_cursor": page["tasks_next_cursor"]}
        self.assertEqual(seen, [str(i) for i in reversed(range(12))])
        self.assertIsNone(page["tasks_next_cursor"])

    async def test_acknowledged_window_can_advance_without_returning_changes(self):
        for i in range(102):
            self.task(str(i))
        old = {}
        for start in (0, 50, 100):
            old.update((await self.page("codex_events", tasks_offset=start))["cursors"])
        self.service.lifecycle.metadata("0", {"name": "changed"})
        args = {"cursors": old}
        for _ in range(2):
            page = await self.page("codex_events", **args)
            self.assertEqual(page["outcomes"], [])
            self.assertTrue(page["has_more"])
            args = {"tasks_cursor": page["tasks_next_cursor"], "cursors": page["cursors"]}
        final = await self.page("codex_events", **args)
        self.assertEqual([row["id"] for row in final["outcomes"]], ["0"])
        self.assertIsNone(final["tasks_next_cursor"])

    async def test_mixed_selectors_do_not_silently_switch_position_kind(self):
        for name, args in (("codex_list", {"cursor": "X", "offset": 1}),
                           ("codex_events", {"tasks_cursor": "X", "tasks_offset": 1}),
                           ("codex_events", {"tasks_cursor": "X", "view": "compact"}),
                           ("codex_subagents", {"task_id": "Y", "cursor": "X", "offset": 1})):
            with self.subTest(name=name), self.assertRaises(BridgeError) as invalid:
                await dispatch(self.service, name, {"view": "outcome", **args} if name == "codex_events" else args)
            self.assertEqual(invalid.exception.code, "invalid_arguments")
