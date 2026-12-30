"""Deterministic work and visibility checks. Host timing belongs in benchmark_paired."""

from contextlib import closing
from dataclasses import replace
import unittest
from unittest.mock import patch

from codex_local_mcp import approval_routes, outcomes
from codex_local_mcp.results import appended_size, result_size
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from scripts import benchmark_evidence, benchmark_pages
from tests.test_service import ServiceHarness


class WorkTest(unittest.IsolatedAsyncioTestCase):
    def test_incremental_sizes_match_complete_unicode_wire_envelopes(self):
        for key in ("pending_requests", "requests"):
            rows = []
            size = result_size({key: rows})
            for row in ({"id": '雪\n"\\'}, {"nested": [{"emoji": "😃"}], "other": None}, {}, ["", True], 42):
                size += appended_size(row, first=not rows)
                rows.append(row)
                self.assertEqual(size, result_size({key: rows}))

    async def test_pinned_page_and_cold_rebuild(self):
        result = await benchmark_evidence.run(2)
        self.assertEqual(result["first_reply_sha256"], "5b70452053c6914bd394eb5aae7b36c89d4ac74a85025a82b77d615997e73a12")
        self.assertLessEqual(result["first"]["largest_decode_bytes"], 16384)
        self.assertEqual(result["first"]["response_bytes"], result["rebuild"]["response_bytes"])
        self.assertEqual(result["retained_handles"], 1024)
        self.assertTrue(result["history_pinned_to_original"] and result["handle_pinned_to_original"])

    async def test_sparse_and_dense_pages(self):
        pages = await benchmark_pages.run(2, pending=True)
        self.assertEqual(pages["codex_list"]["ids_sha256"], pages["codex_events"]["ids_sha256"])
        self.assertLessEqual(pages["codex_list"]["vm_steps"], 200)
        self.assertLessEqual(pages["codex_events"]["vm_steps"], 2500)
        self.assertLessEqual(pages["codex_subagents_50"]["sql_statements"], 20)
        for projects in (1, 64):
            inbox = pages[f"pending_{projects}_projects"]
            self.assertEqual(inbox["global"]["total"], 4096)
            self.assertEqual(inbox["global"]["access_checks"], projects + 2)
            self.assertLess(inbox["after_write"]["vm_steps"], 80000)
            for scope in ("global", "global_exact", "root", "subtree", "overlapping_batch", "exact", "exact_batch"):
                with self.subTest(projects=projects, scope=scope):
                    self.assertLess(inbox[scope]["vm_steps"], 20000)
        hidden = pages["pending_64_projects"]["inaccessible"]
        self.assertEqual(hidden["total"], 3072)
        self.assertLess(hidden["vm_steps"], 20000)


class PendingCountTest(ServiceHarness):
    def add(self, task, path, parent=None):
        self.store.save("tasks", {"id": task, "thread_id": "H" + task, "project": str(path),
                        "status": "waiting", "parent_task_id": parent, "root_task_id": parent or task})
        self.store.save("requests", {"id": "R" + task, "task_id": task, "status": "pending",
                        "kind": "parent_question", "params": {"question": "Question " + task}})

    async def inbox(self, **scope):
        page = await self.service.events(view="outcome", limit=1, requests_limit=2, **scope)
        return page["pending_requests_total"], [row["id"] for row in page["pending_requests"]]

    async def test_exact_byte_boundary_preserves_the_first_undelivered_question(self):
        for key in ("1", "2"):
            self.add(key, self.root)
            self.store.update("requests", "R" + key, {"params": {"question": '雪\n"\\'}})
        page = await self.service.events(view="outcome")
        budget = result_size({"pending_requests": [approval_routes.largest_link(r) for r in page["pending_requests"]]})
        with patch.object(outcomes, "REQUEST_PAGE_BUDGET", budget):
            self.assertEqual(await self.inbox(), (2, ["R1", "R2"]))
        with patch.object(outcomes, "REQUEST_PAGE_BUDGET", budget - 1):
            first = await self.service.events(view="outcome")
            self.assertEqual([r["id"] for r in first["pending_requests"]], ["R1"])
            self.assertEqual(await self.inbox(requests_cursor=first["pending_requests_next_cursor"]), (2, ["R2"]))

    async def test_project_access_is_checked_again_for_global_and_implicit_descendants(self):
        one, two = self.root / "one", self.root / "two"
        one.mkdir()
        two.mkdir()
        self.add("parent", one)
        self.add("child", two, "parent")
        for scope in ({}, {"task_id": "parent"}):
            self.assertEqual(await self.inbox(**scope), (2, ["Rparent", "Rchild"]))
        changes = self.store.db.total_changes
        with patch.object(self.service, "config", replace(self.cfg, codex_home=str(two))):
            self.assertEqual(await self.inbox(), (1, ["Rparent"]))
            self.assertEqual(await self.inbox(task_id="parent"), (1, ["Rparent"]))
            with self.assertRaises(BridgeError):
                await self.inbox(task_ids=["parent", "child"])
        self.assertEqual(await self.inbox(), (2, ["Rparent", "Rchild"]))
        self.assertEqual(self.store.db.total_changes, changes)
        # A matching descriptor alone cannot authorize a mismatched task path.
        self.store.update("tasks", "child", {"project": str(one)})
        self.assertEqual(await self.inbox(), (1, ["Rparent"]))

    async def test_updates_rollback_and_other_connection_commits_cannot_leave_stale_counts(self):
        self.add("owner", self.root)
        self.assertEqual(await self.inbox(), (1, ["Rowner"]))
        with self.assertRaises(RuntimeError), self.store.transaction():
            self.store.update("requests", "Rowner", {"status": "answering"})
            self.assertEqual(await self.inbox(), (0, []))
            raise RuntimeError("roll back")
        self.assertEqual(await self.inbox(), (1, ["Rowner"]))
        with closing(Store(self.state)) as other:
            other.update("requests", "Rowner", {"status": "expired"})
        self.assertEqual(await self.inbox(), (0, []))
        self.store.update("requests", "Rowner", {"status": "pending"})
        self.assertEqual(await self.inbox(), (1, ["Rowner"]))
        self.store.update("tasks", "owner", {"deleted": True})
        self.assertEqual(await self.inbox(), (0, []))

    async def test_snapshot_shares_project_text_without_merging_owners_or_paths(self):
        for owner in ("one", "two", "moved"):
            self.add(owner, self.root)
        self.store.update("tasks", "moved", {"project": str(self.root / "other")})
        first, second, moved = outcomes.pending_counts(self.store)
        self.assertIs(first[1], second[1])
        self.assertIs(first[2], second[2])
        self.assertNotEqual(first[2], moved[2])
        self.assertEqual(await self.inbox(), (2, ["Rone", "Rtwo"]))

    async def test_owner_snapshot_limit_is_never_a_result_limit(self):
        with self.store.transaction():
            for i in reversed(range(1026)):
                self.add(f"{i:04d}", self.root)
        first = await self.service.events(view="outcome", limit=1, requests_limit=2)
        self.assertEqual(await self.inbox(), (1026, ["R1025", "R1024"]))
        self.assertEqual(await self.inbox(requests_cursor=first["pending_requests_next_cursor"]), (1026, ["R1023", "R1022"]))
