import json
import os
import unittest
import uuid
from pathlib import Path, PureWindowsPath
from unittest.mock import patch

from codex_local_mcp import projects, store
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_service import ServiceHarness


class ProjectIdentityTest(unittest.TestCase):
    def test_id_matches_persisted_expression(self):
        for path in ("/Work/Équipe", "/Work/Équipe/", r"C:\Work\Équipe", "C:\\Work\\Équipe\\",
                     Path("Mixed") / "東京", PureWindowsPath(r"\\Server\Share\MiXeD")):
            with self.subTest(path=path):
                expected = str(uuid.uuid5(uuid.NAMESPACE_URL, "codex-mcp:" + os.path.normcase(str(path))))
                self.assertEqual(projects.project_id(path), expected)

    def test_record_layout_clock_and_store_import(self):
        path = Path("MiXeD") / "Équipe"
        key = projects.project_id(path)
        with patch("time.time", return_value=1234.5):
            self.assertEqual(projects.project_record(path),
                             {"id": key, "project_id": key, "path": str(path), "created_at": 1234.5})
        self.assertIs(store.project_record, projects.project_record)

    def test_availability_and_error_order(self):
        removed = "Managed worktree project was removed; inspect or create a managed worktree before reusing it"
        incomplete = "Managed worktree is incomplete; use codex_worktrees inspect or cleanup before starting work"
        for record, message in (({"removed": True}, removed), ({"worktree_state": "incomplete"}, incomplete),
                                ({"removed": True, "worktree_state": "incomplete"}, removed)):
            with self.subTest(record=record):
                with self.assertRaises(BridgeError) as caught:
                    projects.require_available(record)
                self.assertEqual(caught.exception.code, "state_conflict")
                self.assertEqual(str(caught.exception), message)
        projects.require_available({})
        projects.require_available({"removed": False, "worktree_state": "ready"})


class ProjectRegistrationTest(ServiceHarness):
    async def test_legacy_row_reused_by_selection_worktrees_and_start(self):
        path = self.root / "Équipe"
        path.mkdir()
        key = str(uuid.uuid5(uuid.NAMESPACE_URL, "codex-mcp:" + os.path.normcase(str(path))))
        legacy = {"id": key, "project_id": key, "path": str(path), "created_at": 1234.5}
        with self.store.transaction():
            self.store.db.execute("INSERT INTO projects(id,data) VALUES (?,?)", (key, json.dumps(legacy)))
        await self.service.close()
        self.store.close()
        self.store = store.Store(self.state)
        self.service = self.new_service()

        selected = await dispatch(self.service, "codex_projects", {"action": "select", "path": str(path)})
        self.assertEqual({field: selected[field] for field in legacy}, legacy)
        self.assertEqual(selected["revision"], 1)
        repo = self.root / "repo"
        common = repo / ".git"
        common.mkdir(parents=True)
        managed = self.service.managed_worktrees.registered({
            "path": str(path), "repo": str(repo), "common_dir": str(common), "branch": "trial",
            "recorded_base": "a" * 40, "managed": True, "registration": "ok"})
        self.assertEqual(managed["id"], key)
        self.assertEqual(managed["created_at"], legacy["created_at"])
        self.assertEqual(managed["worktree_state"], "ready")
        task = await dispatch(self.service, "codex_start", {"workdir": str(path), "prompt": "hold", "request_id": "start"})
        self.assertEqual(task["project_id"], key)
        listed = await dispatch(self.service, "codex_projects", {})
        self.assertEqual(listed["projects"], [managed])

    async def test_validation_and_rejected_admission_do_not_register(self):
        path = self.root / "owner" / "nested"
        path.mkdir(parents=True)
        self.assertEqual(self.service.select_project(workdir=str(path), register=False), {"path": str(path)})
        self.assertEqual(self.store.all("projects"), [])

        await self.start_task("hold", path="owner")
        before = self.store.all("projects")
        with self.assertRaises(BridgeError) as caught:
            await dispatch(self.service, "codex_start", {"workdir": str(path), "prompt": "hold", "request_id": "blocked"})
        self.assertEqual(caught.exception.code, "workspace_busy")
        self.assertEqual(self.store.all("projects"), before)
