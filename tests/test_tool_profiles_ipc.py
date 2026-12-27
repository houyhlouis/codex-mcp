"""Switch frontend profiles over stdio and share a real fake-Codex broker."""

import json
import os
import socket
import tempfile
import unittest
from pathlib import Path

from codex_local_mcp.broker import rpc
from codex_local_mcp.config import load_config
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.tools import tool_catalog
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_mcp import Client
from tests.test_tool_profiles import compare_profiles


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
        core = await self.connect("v0.4-core")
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
        self.assertEqual(error["next_steps"], [ToolProfile.V04_CORE.restart])
        self.assertNotIn("codex_skills", json.dumps(error))
        self.assertEqual(await core.close(), "")

        full = await self.connect("v0.4-full")
        catalog = (await full.request("tools/list"))["result"]["tools"]
        self.assertIn("codex_skills", {tool["name"] for tool in catalog})
        skills = await full.tool("codex_skills", task_id=task["id"])
        self.assertEqual([s["name"] for group in skills["data"] for s in group["skills"] if s["enabled"]],
                         ["fixture-skill"])
        after = await full.tool("codex_get", task_id=task["id"])
        self.assertEqual((after["thread_id"], after["turn_id"]), (task["thread_id"], task["turn_id"]))
        self.assertEqual(await rpc(config, "ping"), broker)

    async def test_cold_core_skill_preflight_then_selected_start_and_receipt_replay(self):
        config = load_config(str(self.config_path))
        self.addAsyncCleanup(stop_test_broker, config)
        core = await self.connect("core")
        directory = self.base / "preflight"
        directory.mkdir()
        scope = {"workdir": str(directory)}
        skills = await core.tool("codex_options", kind="skills", force_reload=True, **scope)
        self.assertEqual(skills["scope"], scope)
        self.assertTrue(skills["force_reload"])
        self.assertEqual(skills["enabled_skills"], ["fixture-skill"])
        self.assertEqual((await core.tool("codex_projects"))["projects"], [])
        self.assertEqual((await core.tool("codex_list"))["tasks"], [])
        task = await core.tool("codex_start", **scope, prompt="hold", skills=skills["enabled_skills"],
                               access="read", approval_mode="ask", operation_id="actual-start")
        self.assertEqual(task["access"], "read")
        self.assertEqual(task["approvals_reviewer"], "user")
        failed = {"mode": "steer", "task_id": task["id"], "expected_turn_id": task["turn_id"],
                  "prompt": "Check parser", "skills": ["missing"], "operation_id": "bad-steer"}
        for profile in ("core", "full", "v0.4-core", "v0.4-full"):
            client = core if profile == "core" else await self.connect(profile)
            reply = await client.request("tools/call", {"name": "codex_send", "arguments": failed})
            result = reply["result"]
            self.assertTrue(result["isError"])
            self.assertEqual(result["structuredContent"], json.loads(result["content"][0]["text"]))
            error = result["structuredContent"]["error"]
            self.assertEqual(error["ids"]["operation_id"], "bad-steer")
            expected = {"v0.4-core": ToolProfile.V04_CORE.restart, "v0.4-full": "codex_skills"}
            self.assertIn(expected.get(profile, "codex_options kind=skills"), error["next_steps"][0])
            if profile != "v0.4-full":
                self.assertNotIn("codex_skills", json.dumps(error))
        current = await core.tool("codex_options", kind="skills", task_id=task["id"])
        self.assertEqual(current["enabled_skills"], skills["enabled_skills"])
        seen, = (await core.tool("codex_list"))["tasks"]
        self.assertEqual((seen["thread_id"], seen["turn_id"]), (task["thread_id"], task["turn_id"]))
