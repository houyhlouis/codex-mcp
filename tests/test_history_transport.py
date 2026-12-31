"""Follow saved history links between real CLI and stdio clients of one fake broker."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_LEGACY_VERSIONS, MCP_MODERN_VERSION, MCP_TASKS_EXTENSION
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from tests.history import ToolProfile, catalog_for
from tests.history.transport import server_script
from tests import test_mcp
from tests.helpers import install_fake_codex, read_fake_history, stop_test_broker, temp_root, write_config, write_history_fixture
from tests.test_history_reads import command
from tests.test_result_contract import check_result, check_schema


HISTORY = "codex_history"


class HistoryFixtureTest(unittest.TestCase):
    def test_interrupted_write_never_exposes_partial_history_to_the_fake(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp_root())))
        published = state / "fixture-history.json"
        fixture = {"thread": {"turns": []}}

        def interrupt(path, data, **kwargs):
            path.write_bytes(data[:1].encode("utf-8"))
            self.assertFalse(published.exists())
            raise OSError("interrupted write")

        with patch.object(Path, "write_text", interrupt), self.assertRaisesRegex(OSError, "interrupted write"):
            write_history_fixture(state, fixture)
        self.assertEqual(list(state.iterdir()), [])
        write_history_fixture(state, fixture)
        self.assertEqual(json.loads(published.read_bytes()), fixture)


class HistoryTransportTest(unittest.IsolatedAsyncioTestCase):
    client, task, until = test_mcp.MCPTest.client, test_mcp.MCPTest.task, test_mcp.MCPTest.until

    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="history-", dir=temp_root()))).resolve()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.base / "home")}))
        (self.base / "projects").mkdir()
        self.config_file = self.base / "config.toml"
        write_config(self.config_file, self.base / "state", install_fake_codex(self.base))
        self.config = load_config(str(self.config_file))
        self.addAsyncCleanup(stop_test_broker, self.config)

    async def cli(self, profile, args, *, expired=False):
        process = await asyncio.create_subprocess_exec(sys.executable, server_script(profile),
            "--config", str(self.config_file), "call", "--tool-profile", profile, HISTORY, "--args", "-",
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(json.dumps(args).encode()), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertNotIn(b"NEVER", stdout + stderr)
        if expired:
            self.assertEqual((process.returncode, stdout), (1, b""))
            self.assertIn(b"Restart codex_history", stderr)
            self.assertNotIn(args["cursor"].encode(), stderr)
            return
        self.assertEqual((process.returncode, stderr), (0, b""))
        result = json.loads(stdout)
        check_result(HISTORY, result)
        return result

    async def read(self, client, version, args, *, expired=False):
        params = {"name": HISTORY, "arguments": args}
        if version == MCP_MODERN_VERSION:
            params["_meta"] = {META_VERSION: version, META_CAPABILITIES: {"extensions": {MCP_TASKS_EXTENSION: {}}}}
        frame = await client.request("tools/call", params)
        self.assertNotIn("NEVER", json.dumps(frame))
        result = frame["result"]
        self.assertIs(result["isError"], expired)
        if version == MCP_MODERN_VERSION:
            self.assertEqual(result["resultType"], "complete")
            self.assertNotIn("taskId", result)
        value = json.loads(result["content"][0]["text"])
        check_result(HISTORY, value)
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], value)
            descriptor = next(t for t in catalog_for(version, client.profile) if t["name"] == HISTORY)
            check_schema(value, descriptor["outputSchema"])
        else:
            self.assertNotIn("structuredContent", result)
        if expired:
            self.assertEqual(value["error"]["code"], "cursor_expired")
            self.assertNotIn(args["cursor"], json.dumps(value))
        return value

    async def test_scoped_cli_links_round_trip_through_every_stdio_profile_and_revision(self):
        producer = await self.client()
        task = await self.task(producer)
        await self.until(producer, task["id"], ("completed",))
        state = self.config.state_dir
        before = read_fake_history(state)
        items = [command("visible Bearer NEVER01234567890 end"),
                 {"type": "agentMessage", "id": "reply", "text": "saved 雪"},
                 {"type": "imageView", "id": "outside", "path": "/Users/Other/private/NEVER.png"}]
        fixture = {"turns": [{"id": task["turn_id"], "status": "completed", "items": items}]}
        write_history_fixture(state, {task["thread_id"]: fixture})
        turn, = (await self.cli("full", {"task_id": task["id"]}))["data"]
        args = turn["items_read"]
        head = await self.cli("v0.4-core", {**args, "limit": 1})
        first, = head["data"]
        self.assertTrue(head["nextCursor"])
        stale = {**first["read"], "turn_id": "wrong-turn"}
        for profile in ToolProfile:
            for version in MCP_LEGACY_VERSIONS:
                client = await self.client(version=version, tool_profile=profile)
                revisions = [version]
                if version == MCP_LEGACY_VERSIONS[-1]:
                    revisions.append(MCP_MODERN_VERSION)
                for revision in revisions:
                    with self.subTest(profile=profile, revision=revision):
                        body, = (await self.read(client, revision, first["read"]))["data"]
                        self.assertEqual(body["turnId"], task["turn_id"])
                        self.assertEqual(body["item"]["aggregatedOutput"], "visible [REDACTED] end")
                        after = await self.read(client, revision, {**first["after"], "limit": 1})
                        message, = after["data"]
                        self.assertEqual(message["item"]["text"], "saved 雪")
                        self.assertTrue(after["nextCursor"])
                        await self.read(client, revision, stale, expired=True)
                await client.close()
        tail = await self.cli("core", {**args, "cursor": after["nextCursor"]})
        outside, = tail["data"]
        self.assertEqual(outside["item"]["path"], "[PATH]")
        self.assertIsNone(tail["nextCursor"])
        await self.cli("v0.4-full", stale, expired=True)
        self.assertEqual(read_fake_history(state), before)
