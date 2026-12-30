"""Offline negative controls for the contributor upgrade exercise. No Git history required."""

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from scripts import check_upgrade as upgrade


class UpgradeCheckTest(unittest.TestCase):
    def test_verified_backup_rejects_missing_private_files_or_uncheckpointed_writes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        db, history = root / "state.sqlite3", root / "fake-history.json"
        with closing(sqlite3.connect(db)) as conn:
            conn.executescript("PRAGMA user_version=11; CREATE TABLE schema_migrations(version INTEGER);")
        db.chmod(0o600)
        with self.assertRaisesRegex(upgrade.CheckFailed, "backup entry"):
            upgrade.verified_backup(root)
        history.write_bytes(b"{}")
        if os.name != "nt":
            history.chmod(0o644)
            with self.assertRaisesRegex(upgrade.CheckFailed, "not private"):
                upgrade.verified_backup(root)
        history.chmod(0o600)
        self.assertEqual(upgrade.verified_backup(root), upgrade.digest(root))
        (root / "state.sqlite3-wal").write_bytes(b"not checkpointed")
        with self.assertRaisesRegex(upgrade.CheckFailed, "WAL"):
            upgrade.verified_backup(root)

    def test_rehearsal_requires_provider_for_both_owners_and_no_fallback(self):
        resumed = {"modelProvider": "test"}
        fresh = {**resumed, "allowProviderModelFallback": False}
        for left, right in ((resumed, fresh), ({}, fresh), ({"modelProvider": "other"}, fresh),
                            (resumed, {"allowProviderModelFallback": False}), (resumed, resumed),
                            (resumed, {**fresh, "allowProviderModelFallback": True})):
            with self.subTest(resumed=left, fresh=right):
                threads = {"old": {"options": left}, "new": {"options": right}}
                if left == resumed and right == fresh:
                    upgrade.check_providers(threads, "old", "new")
                else:
                    with self.assertRaisesRegex(upgrade.CheckFailed, "provider"):
                        upgrade.check_providers(threads, "old", "new")

    def test_completed_handle_keeps_the_first_terminal_evidence_after_another_turn(self):
        binding = {"id": "T", "thread_id": "H", "turn_id": "first", "operation_id": "start"}
        old = {"structuredContent": {**binding, "status": "running"}}
        saved = {"result": old, "terminal": "handle", "pin": ("pinned", 2)}
        task = {"status": "completed", "taskId": "handle"}
        upgrade.check_terminal({**task, "result": old}, saved, upgraded=False)
        for difference in ({"turn_id": "latest"}, {"status": "running"}, {"result_id": "later"},
                           {"result_revision": 3}, {"operation_id": "other"}, {}):
            with self.subTest(difference=difference):
                body = {**binding, "status": "completed", "turn_status": "completed", "result_id": "pinned",
                        "result_revision": 2, "summary": "Fixture summary: echo", **difference}
                result = {"isError": False, "structuredContent": body, "content": [{"text": json.dumps(body)}]}
                if difference:
                    with self.assertRaisesRegex(upgrade.CheckFailed, "terminal"):
                        upgrade.check_terminal({**task, "result": result}, saved, upgraded=True)
                else:
                    upgrade.check_terminal({**task, "result": result}, saved, upgraded=True)

    def test_unavailable_local_object_fails_without_fetch_or_environment_leak(self):
        output, errors = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, GIT_DIR="sentinel", OPENAI_API_KEY="sentinel", PYTHONPATH="sentinel"),
              patch.object(upgrade.subprocess, "run", return_value=Mock(returncode=1, stderr=b"sentinel")) as run,
              redirect_stdout(output), redirect_stderr(errors)):
            self.assertEqual(upgrade.main([]), 1)
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ["git", "--no-replace-objects", "archive", "--format=tar",
            "620a44e70ed50b1d7b6054f76a51e8fab21f5bc2", "--", "server.py", "codex_local_mcp", "tests/fake_codex.py"])
        env = run.call_args.kwargs["env"]
        self.assertEqual((env["GIT_ALLOW_PROTOCOL"], env["GIT_NO_LAZY_FETCH"]), ("", "1"))
        self.assertFalse({"GIT_DIR", "OPENAI_API_KEY", "PYTHONPATH"} & env.keys())
        self.assertFalse(Path(env["CODEX_HOME"]).exists())
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(json.loads(errors.getvalue()), {"status": "failed",
            "reason": "The pinned v0.3.0 Git object must be present locally"})

    def test_unexpected_error_does_not_print_paths_or_frames(self):
        errors = io.StringIO()
        with (patch.object(upgrade, "exercise", side_effect=AssertionError("private frame and path")),
              redirect_stderr(errors)):
            self.assertEqual(upgrade.main([]), 1)
        self.assertEqual(json.loads(errors.getvalue()), {"status": "failed", "reason": "AssertionError"})

    def test_only_running_disposition_can_change_on_reopen(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        db = self.enterContext(closing(sqlite3.connect(state / "state.sqlite3")))
        db.executescript("""
            CREATE TABLE operations (id, state, fingerprint, result, task_id);
            INSERT INTO operations VALUES ('inflight','running','one',NULL,'A'),
                ('lost','uncertain','two','error','B'), ('done','done','three','receipt','C');
            CREATE TABLE operation_tombstones (id);
            INSERT INTO operation_tombstones VALUES ('expired');
            CREATE TABLE admissions (operation_id);
        """)
        before = upgrade.verify_receipts(state, None, False)
        with self.assertRaisesRegex(upgrade.CheckFailed, "receipt"):
            upgrade.verify_receipts(state, before, False)
        with db:
            db.execute("UPDATE operations SET state='uncertain' WHERE id='inflight'")
        upgrade.verify_receipts(state, before, False)
        for statement, reason in (
            ("UPDATE operations SET fingerprint='changed' WHERE id='inflight'", "receipt"),
            ("UPDATE operations SET state='done' WHERE id='lost'", "receipt"),
            ("UPDATE operations SET result='different' WHERE id='done'", "receipt"),
            ("DELETE FROM operation_tombstones", "tombstone"),
            ("INSERT INTO admissions VALUES ('inflight')", "admission"),
        ):
            with self.subTest(statement=statement), closing(sqlite3.connect(":memory:")) as saved:
                db.backup(saved)
                with db:
                    db.execute(statement)
                with self.assertRaisesRegex(upgrade.CheckFailed, reason):
                    upgrade.verify_receipts(state, before, False)
                saved.backup(db)


class UpgradeAsyncTest(unittest.IsolatedAsyncioTestCase):
    async def test_historical_report_separates_bridge_and_candidate_profiles(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with (patch.object(upgrade, "snapshot"), patch.object(upgrade, "prepare", return_value={"turns": []}),
              patch.object(upgrade, "check_reopen"), patch.object(upgrade, "verify_receipts"),
              patch.object(upgrade, "layout"), patch.object(upgrade, "digest", return_value={}),
              patch.object(upgrade, "verified_backup", return_value={})):
            report = await upgrade.exercise(base)
        self.assertEqual(report["profiles"], ["full", "core"])
        self.assertEqual(report["bridge_profiles"], ["v0.4-full", "v0.4-core"])
        self.assertEqual(report["candidate_profiles"], ["full", "core"])

    async def test_history_and_journal_fail_on_skipped_or_repeated_records(self):
        data = {"history_id": "task", "turns": list(range(9)), "cursor": "old-native-cursor",
                "journal": {"events": [{"seq": 2}], "has_more": True, "cursor": 2}, "events": [2, 4, 7]}
        for turns, events, reason in (([6, 7], [4, 7], "History"), ([7, 8], [4, 4], "Journal"),
                                      ([7, 8], [7], "Journal"), ([7, 8], [4, 7], None)):
            with self.subTest(turns=turns, events=events):
                client = AsyncMock()
                client.tool.side_effect = [{"data": [{"id": i} for i in turns], "nextCursor": None},
                                           {"events": [{"seq": i} for i in events], "has_more": False}]
                if reason:
                    with self.assertRaisesRegex(upgrade.CheckFailed, reason):
                        await upgrade.check_history(client, data)
                else:
                    await upgrade.check_history(client, data)
                    self.assertEqual(client.tool.await_args_list[0].kwargs["cursor"], data["cursor"])
                    self.assertEqual(client.tool.await_args_list[1].kwargs["after"], data["journal"]["cursor"])

    async def test_failed_health_or_frontend_still_stops_and_reaps_owned_processes(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=upgrade.temp_root()))).resolve()
        source, state = base / "old", base / "state"
        (base / "fake.py").touch()
        for stage in ("health", "frontend", "stop"):
            process = Mock(pid=123, returncode=None)
            async def wait():
                process.returncode = 0
                return 0
            process.wait = AsyncMock(side_effect=wait)
            client = AsyncMock()
            client.start.side_effect = RuntimeError("frontend")
            health = AsyncMock(return_value={"pid": process.pid, "bridge_version": "0.3.0", "schema_version": 11})
            if stage == "health":
                health.side_effect = RuntimeError("health")
            command = Mock(return_value={"stopped": True, "pid": process.pid})
            if stage == "stop":
                command.side_effect = RuntimeError("stop")
            with (self.subTest(stage=stage), patch.object(upgrade.asyncio, "create_subprocess_exec", return_value=process),
                  patch.object(upgrade, "command", command),
                  patch.object(upgrade.broker, "read_health", health), patch.object(upgrade.test_mcp, "Client", return_value=client),
                  self.assertRaisesRegex(RuntimeError, stage)):
                async with upgrade.connections(source, state):
                    self.fail("Startup failure was ignored")
            command.assert_called_once_with(source, state.with_suffix(".toml"), "stop")
            process.wait.assert_awaited_once()
            self.assertEqual(process.kill.called, stage == "stop")
            if stage != "health":
                client.close.assert_awaited_once_with()
