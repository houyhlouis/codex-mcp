"""Switch frontend profiles over stdio and share a real fake-Codex broker."""

import os
import socket
import tempfile
import unittest
from pathlib import Path

from codex_local_mcp.broker import rpc
from codex_local_mcp.config import load_config
from codex_local_mcp.tools import tool_catalog
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_mcp import Client
from tests.test_tool_profiles import CORE_NAMES


class ProfileProcessTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = self.enterContext(tempfile.TemporaryDirectory(prefix="profiles-", dir=temp_root()))
        self.base = Path(base).resolve()
        self.config_path = self.base / "config.toml"
        write_config(self.config_path, self.base / "state", install_fake_codex(self.base))

    async def connect(self, profile):
        client = Client(self.config_path)

        async def close():
            if hasattr(client, "process") and client.process.returncode is None:
                await client.close(kill=True)

        self.addAsyncCleanup(close)
        await client.start(tool_profile=profile)
        return client

    async def test_reconnect_lists_the_new_frontend_profile(self):
        full = tool_catalog("2025-11-25")
        for profile in ("core", None):
            client = await self.connect(profile)
            catalog = (await client.request("tools/list"))["result"]["tools"]
            self.assertEqual(catalog, [t for t in full if t["name"] in CORE_NAMES] if profile == "core" else full)
            self.assertEqual(await client.close(), "")
        self.assertFalse((self.base / "state").exists())

    @unittest.skipUnless(os.name == "posix" and hasattr(socket, "AF_UNIX"), "requires Unix-domain broker sockets")
    async def test_core_and_full_share_broker_identity_and_task(self):
        config = load_config(str(self.config_path))
        self.addAsyncCleanup(stop_test_broker, config)
        full = await self.connect("full")
        core = await self.connect("core")
        project = await full.tool("codex_projects", action="create", path=str(self.base / "project"))
        task = await full.tool("codex_start", project_id=project["id"], prompt="hold", operation_id="shared-task")
        broker = await rpc(config, "ping")
        self.assertEqual(broker["config"], config.fingerprint)
        seen = await core.tool("codex_get", task_id=task["id"])
        self.assertEqual((seen["id"], seen["thread_id"]), (task["id"], task["thread_id"]))
        self.assertEqual(seen["status"], "running")
        rejected = await core.request("tools/call", {"name": "codex_queue", "arguments": {
            "task_id": task["id"], "action": "add", "prompt": "hidden", "operation_id": "hidden-add"}})
        self.assertEqual(rejected["error"]["data"]["error"]["code"], "tool_not_in_profile")
        self.assertEqual((await full.tool("codex_queue", task_id=task["id"]))["data"], [])
        self.assertEqual(await rpc(config, "ping"), broker)
