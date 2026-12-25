"""Switch frontend profiles over stdio and share a real fake-Codex broker."""

import json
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
from tests.test_tool_profiles import RESTART, compare_profiles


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
            if profile == "core":
                compare_profiles(self, full, catalog)
            else:
                self.assertEqual(catalog, full)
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

    @unittest.skipUnless(os.name == "posix" and hasattr(socket, "AF_UNIX"), "requires Unix-domain broker sockets")
    async def test_core_skill_error_reconnects_to_full_without_replaying_the_turn(self):
        config = load_config(str(self.config_path))
        self.addAsyncCleanup(stop_test_broker, config)
        core = await self.connect("core")
        project = await core.tool("codex_projects", action="create", path=str(self.base / "project"))
        task = await core.tool("codex_start", project_id=project["id"], prompt="hold", operation_id="initial")
        broker = await rpc(config, "ping")
        frame = await core.request("tools/call", {"name": "codex_send", "arguments": {
            "mode": "steer", "task_id": task["id"], "expected_turn_id": task["turn_id"],
            "prompt": "Check parser", "skills": ["missing"], "operation_id": "no-such-skill"}})
        result = frame["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"], json.loads(result["content"][0]["text"]))
        error = result["structuredContent"]["error"]
        self.assertEqual(error["code"], "invalid_arguments")
        self.assertEqual(error["ids"]["operation_id"], "no-such-skill")
        self.assertEqual(error["next_steps"], [RESTART])
        self.assertNotIn("codex_skills", json.dumps(error))
        self.assertEqual(await core.close(), "")

        full = await self.connect("full")
        catalog = (await full.request("tools/list"))["result"]["tools"]
        self.assertIn("codex_skills", {tool["name"] for tool in catalog})
        skills = await full.tool("codex_skills", task_id=task["id"])
        self.assertEqual([s["name"] for group in skills["data"] for s in group["skills"] if s["enabled"]],
                         ["fixture-skill"])
        after = await full.tool("codex_get", task_id=task["id"])
        self.assertEqual((after["thread_id"], after["turn_id"]), (task["thread_id"], task["turn_id"]))
        self.assertEqual(await rpc(config, "ping"), broker)
