"""Exercise the operator drill with disposable state and the local fake broker."""

import asyncio
import base64
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.config import load_config
from codex_local_mcp.diagnostics import render, validate_report
from codex_local_mcp.incidents import validate_incident
from codex_local_mcp.security import private_dir, private_file
from tests import test_mcp
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_history_reads import image, pictures


class PrivateMaintenanceTest(unittest.IsolatedAsyncioTestCase):
    client, task, until = test_mcp.MCPTest.client, test_mcp.MCPTest.task, test_mcp.MCPTest.until

    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="drill-", dir=temp_root()))).resolve()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.base / "home")}))
        (self.base / "projects").mkdir()
        self.binary = install_fake_codex(self.base)
        self.binary.write_text(self.binary.read_text(encoding="utf-8").replace("0.167.0", "0.180.0"), encoding="utf-8")
        self.state = self.base / "state"
        self.config_file = self.base / "config.toml"
        write_config(self.config_file, self.state, self.binary)
        self.config = load_config(str(self.config_file))
        self.addAsyncCleanup(stop_test_broker, self.config)
        self.picture = image(11, 7, rgb=b"abc")
        self.work, self.secret = "NOT_FOR_REPORTS_38015", "SYNTHETIC_VALUE_74843"
        self.source_key = "fixture-message-key:123"

    def check_private(self, text):
        for marker in (self.work, self.secret, self.source_key, base64.b64encode(self.picture).decode()):
            self.assertNotIn(marker, text)

    async def operator(self, *args, config=None):
        process = await asyncio.create_subprocess_exec(sys.executable, str(test_mcp.REPO / "server.py"),
            "--config", str(config or self.config_file), *args, "--json", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.check_private((out + err).decode())
        self.assertIn(process.returncode, (0, 1) if args[0] == "doctor" else (0,), err.decode())
        return json.loads(out)

    async def test_online_backup_offline_preview_and_read_only_restore_without_replay(self):
        client = await self.client()
        task = await self.task(client, prompt=f"{self.work} password={self.secret}")
        completed = await self.until(client, task["id"], ("completed",))
        self.assertIn(self.work, completed["summary"])
        self.assertNotIn(self.secret, completed["summary"])
        # Neither an image reference nor a passive listing should put
        # deferred native bytes or private source keys into the bridge store.
        fixture = {"turns": [{"id": task["turn_id"], "status": "completed", "items": pictures(self.picture)[:1]}],
                   "sourceKey": self.source_key}
        (self.state / "fixture-history.json").write_text(json.dumps({task["thread_id"]: fixture}), encoding="utf-8")
        listing = await client.tool("codex_history", task_id=task["id"], kind="items", turn_id=task["turn_id"])
        self.assertTrue(listing["data"][0]["images"][0]["deferred"])
        self.check_private(json.dumps(listing))
        waiting = await self.task(client, "approval", project="b", operation_id="needs-review")
        pending = await self.until(client, waiting["id"], ("waiting",))
        identity = pending["pending_requests"][0]["id"]
        report = await self.operator("doctor")
        validate_report(report)
        self.check_private(render(report))
        self.assertEqual(report["facts"]["database"]["retention_blockers"]["pending_requests"]["count"], 1)
        self.assertIn("Pending requests and responses in progress: 1", render(report))

        export = ("incident-export", "--task-id", task["id"], "--task-id", waiting["id"])
        preview = await self.operator(*export)
        destination = self.base / "incident.json"
        await self.operator(*export, "--output", str(destination), "--confirm-preview", preview["preview_id"])
        exported = destination.read_text(encoding="utf-8")
        self.check_private(exported)
        validate_incident(json.loads(exported))
        self.assertEqual(json.loads(exported), preview["fixture"])

        backup = await self.operator("backup")
        self.assertEqual(backup["integrity_check"], "ok")
        path = Path(backup["backup"])
        self.assertEqual(path.parent, self.state)
        with os.fdopen(private_file(path, os.O_RDONLY), "rb") as stream:
            original = stream.read()
        self.assertIn(self.work.encode(), original)  # A backup is private, not a sanitized incident.
        for marker in (self.secret.encode(), self.source_key.encode(), base64.b64encode(self.picture)):
            self.assertNotIn(marker, original)

        self.check_private(await client.close())
        await stop_test_broker(self.config)
        self.check_private((self.state / "broker.log").read_text(encoding="utf-8"))
        plan = await self.operator("prune", "--older-than", "30d")
        self.assertTrue(plan["dry_run"])
        self.assertGreater(plan["protected_task_families"], 0)
        self.assertEqual(plan["counts"]["requests"], 0)

        restored = self.base / "restored"
        private_dir(restored)
        database = restored / "state.sqlite3"
        with (os.fdopen(private_file(path, os.O_RDONLY), "rb") as source,
              os.fdopen(private_file(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as copy):
            shutil.copyfileobj(source, copy)
        config = self.base / "disposable.toml"
        write_config(config, restored, self.binary)
        checked = await self.operator("doctor", config=config)
        validate_report(checked)
        self.check_private(render(checked))
        facts = checked["facts"]["database"]
        self.assertEqual(facts["quick_check"], "ok")
        self.assertEqual(facts["retention_blockers"]["pending_requests"]["count"], 1)
        self.assertEqual(facts["counts"]["tasks"], 2)
        self.assertNotIn("start_broker", checked["facts"]["probes"]["attempted"])
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertEqual(db.execute("SELECT status FROM requests WHERE id=?", (identity,)).fetchone()[0], "pending")
            self.assertEqual(db.execute("SELECT count(*) FROM decision_receipts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM retention_plans").fetchone()[0], 0)
        self.assertEqual(list(restored.iterdir()), [database])
        self.assertEqual(database.read_bytes(), original)
        self.assertEqual(path.read_bytes(), original)
