"""Visible offsets, project access and bounded retention in codex_list."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from weakref import WeakValueDictionary

from codex_local_mcp import queries, service
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import link_or_skip
from tests.test_service import ServiceHarness


class Projection(dict):
    """Allow a weak reference without changing mapping behavior."""


class TaskListingTest(ServiceHarness):
    def task(self, name, project, **fields):
        return self.store.save("tasks", {"id": name, "thread_id": "thread-" + name,
            "status": "completed", "project": str(project), **fields})

    async def page(self, view, offset=0, limit=2):
        return await dispatch(self.service, "codex_list", {"view": view, "offset": offset, "limit": limit})

    async def test_only_page_and_lookahead_survive_a_deep_offset(self):
        project = self.service.select_project(str(self.root))
        with self.store.transaction():
            for i in range(256):
                self.task(str(i), self.root, project_id=project["id"])
        original = self.store._projection

        def track(table, row):
            nonlocal decoded, peak
            value = original(table, row)
            if table == "tasks":
                decoded += 1
                value = Projection(value)
                live[decoded] = value
                peak = max(peak, len(live))
            return value

        for view in ("compact", "default"):
            for offset in (0, 125, 250):
                with self.subTest(view=view, offset=offset):
                    live, decoded, peak = WeakValueDictionary(), 0, 0
                    with (patch.object(self.store, "_projection", track),
                          patch.object(self.store, "_decode", wraps=self.store._decode) as decode,
                          patch.object(service, "project_path", wraps=service.project_path) as check):
                        page = await self.page(view, offset)
                    self.assertEqual([t["id"] for t in page["tasks"]], [str(255 - offset), str(254 - offset)])
                    self.assertEqual(page["next_offset"], offset + 2)
                    self.assertEqual([c.args[0] for c in decode.call_args_list],
                                     ["projects"] + (["tasks"] * 2 if view == "default" else []))
                    self.assertLessEqual(decoded, offset + 3)
                    self.assertLessEqual(peak, 3)
                    self.assertEqual(check.call_count, 1)

    async def test_visible_offsets_skip_inaccessible_rows_including_lookahead(self):
        missing, other = self.root / "missing", self.root / "other"
        missing.mkdir()
        other.mkdir()
        project = self.service.select_project(str(self.root))
        self.task("hidden-last", missing)
        self.task("old", self.root, archived=True)
        self.task("hidden", missing)
        self.task("deleted", self.root, deleted=True)
        self.task("protected", self.state)
        self.task("middle", other)
        self.task("relative", "relative")
        self.task("mismatched", other, project_id=project["id"])
        self.task("new", self.root, turn_id="turn", projection_turn_id="turn", summary="latest")
        self.task("hidden-first", missing)
        missing.rmdir()
        for view in ("compact", "default"):
            with self.subTest(view=view):
                first = await self.page(view)
                self.assertEqual([t["id"] for t in first["tasks"]], ["new", "middle"])
                self.assertEqual(first["next_offset"], 2)
                if view == "default":
                    self.assertEqual(first["tasks"][0]["summary"], "latest")
                else:
                    self.assertNotIn("summary", first["tasks"][0])
                tail = await self.page(view, first["next_offset"], 1)
                self.assertEqual([t["id"] for t in tail["tasks"]], ["old"])
                self.assertIsNone(tail["next_offset"])
                beyond = await self.page(view, 10)
                self.assertEqual(beyond["tasks"], [])
                self.assertIsNone(beyond["next_offset"])
        for task_id in ("hidden", "protected", "relative", "mismatched"):
            with self.subTest(task_id=task_id), self.assertRaises(BridgeError):
                await dispatch(self.service, "codex_get", {"task_id": task_id})

    async def test_project_replaced_after_selection_is_checked_on_every_request(self):
        path = self.root / "project"
        path.mkdir()
        self.task("old", path)
        self.task("new", path)
        self.assertEqual(len((await self.page("compact"))["tasks"]), 2)
        path.rmdir()
        link_or_skip(self, path, self.root)
        for view in ("compact", "default"):
            self.assertEqual((await self.page(view))["tasks"], [])
        with self.assertRaises(BridgeError):
            self.service.task("old")

    async def test_replacement_after_a_skipped_row_invalidates_the_verified_path(self):
        parent = self.root / "parent"
        project = parent / "project"
        project.mkdir(parents=True)
        self.task("visible", self.root)
        self.task("replaced", project)
        self.task("skipped", project)
        original = self.store._projection

        def replace(table, row):
            if table == "tasks" and row["id"] == "replaced":
                # The leaf stays the same directory behind a new symlink.
                moved = parent.rename(self.root / "moved")
                link_or_skip(self, parent, moved)
            return original(table, row)

        with patch.object(self.store, "_projection", replace):
            page = await self.page("compact", offset=1)
        self.assertEqual([t["id"] for t in page["tasks"]], ["visible"])
        self.assertIsNone(page["next_offset"])

    async def test_replacement_during_initial_validation_is_never_cached(self):
        project = self.root / "project"
        project.mkdir()
        self.task("visible", self.root)
        self.task("older", project)
        self.task("newer", project)
        check = self.service.checked_task

        def replace(task, **kwargs):
            result = check(task, **kwargs)
            if task["id"] == "newer":
                moved = project.rename(self.root / "moved")
                link_or_skip(self, project, moved)
            return result

        with patch.object(self.service, "checked_task", replace):
            page = await self.page("default")
        self.assertEqual([t["id"] for t in page["tasks"]], ["visible"])
        self.assertIsNone(page["next_offset"])

    async def test_protected_paths_can_change_independently_of_a_verified_project(self):
        home = self.base / "home"
        project = home / "project"
        project.mkdir(parents=True)
        cfg = replace(self.cfg, state_dir=self.base / "private", path=self.base / "settings.toml",
                      codex_home=str(home))
        self.task("tail", self.root)
        self.task("healthy", self.root)
        self.task("newly-protected", project)
        self.task("skipped", project)
        original = self.store._projection

        def change(table, row):
            if table == "tasks" and row["id"] == "newly-protected":
                link_or_skip(self, link, target)
            return original(table, row)

        with patch.object(Path, "home", return_value=home), patch.object(self.service, "config", cfg):
            for link, target in ((home / ".ssh", project), (home / ".aws", project), (cfg.state_dir, project),
                                 (cfg.path, project / "config.toml"), (home / "auth.json", project / "auth.json")):
                for view, offset in (("compact", 1), ("default", 2)):
                    with self.subTest(link=link.name, view=view):
                        try:
                            with patch.object(self.store, "_projection", change):
                                page = await self.page(view, offset)
                            self.assertEqual([t["id"] for t in page["tasks"]], ["healthy", "tail"][offset - 1:])
                            self.assertIsNone(page["next_offset"])
                            with self.assertRaises(BridgeError):
                                self.service.task("newly-protected")
                        finally:
                            link.unlink(missing_ok=True)

    async def test_lookahead_follows_a_preexisting_protected_link_whose_target_appears(self):
        home = self.base / "home"
        project, target = home / "project", home / "target"
        project.mkdir(parents=True)
        link_or_skip(self, home / ".ssh", target, directory=True)
        self.task("lookahead", project)
        self.task("visible", self.root)
        self.task("skipped", project)
        original = self.store._projection

        def change(table, row):
            if table == "tasks" and row["id"] == "lookahead":
                link_or_skip(self, target, project)
            return original(table, row)

        with patch.object(Path, "home", return_value=home), patch.object(self.store, "_projection", change):
            page = await self.page("compact", offset=1, limit=1)
        self.assertEqual([t["id"] for t in page["tasks"]], ["visible"])
        self.assertIsNone(page["next_offset"])

    async def test_listing_bounds_descriptors_and_verifications_across_distinct_projects(self):
        projects, verified = {}, {}
        for index in range(205):
            path = self.root / str(index)
            path.mkdir()
            task = self.task(str(index), path)
            queries.listed_project(self.service, task, projects, verified)
        self.assertLessEqual(len(projects), 200)
        self.assertEqual(set(verified), set(projects))

    async def test_removed_worktree_history_remains_visible_without_reopening_access(self):
        path = self.root / "worktree"
        path.mkdir()
        task = self.task("history", path)
        self.store.update("projects", task["project_id"], {"worktree": {"managed": True}, "removed": True})
        path.rmdir()
        for view in ("compact", "default"):
            page = await self.page(view)
            self.assertTrue(page["tasks"][0]["project_removed"])
        with self.assertRaises(BridgeError) as denied:
            self.service.task("history")
        self.assertEqual(denied.exception.code, "state_conflict")

    async def test_projection_errors_are_seen_only_up_to_the_visible_lookahead(self):
        for i in range(4):
            self.task(str(i), self.root)
        self.store.db.execute("UPDATE tasks SET projection='{}' WHERE id='0'")
        for view in ("compact", "default"):
            first = await self.page(view)
            self.assertEqual(first["next_offset"], 2)
            with self.assertRaises(BridgeError) as error:
                await self.page(view, first["next_offset"])
            self.assertEqual(error.exception.code, "state_invalid")

    async def test_size_limited_page_advances_only_over_delivered_tasks(self):
        for i in range(4):
            self.task(str(i), self.root)
        for view in ("compact", "default"):
            with patch.object(queries, "result_size", return_value=7 * 1024 * 1024):
                first = await self.page(view, offset=1, limit=3)
            self.assertEqual([t["id"] for t in first["tasks"]], ["2"])
            self.assertEqual(first["next_offset"], 2)
            last = await self.page(view, first["next_offset"])
            self.assertEqual([t["id"] for t in last["tasks"]], ["1", "0"])
            self.assertIsNone(last["next_offset"])
            stable = await dispatch(self.service, "codex_list", {"view": view, "cursor": first["next_cursor"]})
            self.assertEqual(stable, last)
