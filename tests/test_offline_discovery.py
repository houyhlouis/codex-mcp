"""Discover without an installation. Only broker requests need the executable."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import broker, cli, config, diagnostics, mcp, platforms
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from codex_local_mcp.security import BridgeError
from tests.history import ToolProfile, catalog_for
from tests.history.transport import execute
from tests.helpers import temp_root, write_config


class OfflineDiscoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp_root()))).resolve()
        home, codex = self.base / "home", self.base / "codex-home"
        home.mkdir()
        (home / ".ssh").mkdir()
        codex.mkdir()
        self.enterContext(patch.dict(os.environ, HOME=str(home), USERPROFILE=str(home), CODEX_HOME=str(codex),
                                     XDG_STATE_HOME=str(self.base), LOCALAPPDATA=str(self.base), PATH=""))
        self.path, self.state = self.base / "config.toml", self.base / "state"
        self.binary = self.base / "fixture.py"
        self.binary.write_text("import sys\nassert sys.argv[1:] == ['--version']\nprint('codex-cli 0.167.0')\n")
        write_config(self.path, self.state, self.binary)

    async def test_discovery_and_list_before_any_runtime_access(self):
        self.binary.rename(self.base / "moved.py")
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                for path in (None, self.path):
                    with self.subTest(version=version, profile=profile, config=path):
                        await self.exchange(path, profile, version)
        self.assertFalse(self.state.exists())
        self.assertFalse(platforms.default_state_dir().exists())

    async def exchange(self, path, profile, version):
        modern = version == MCP_MODERN_VERSION
        meta = {"_meta": {META_VERSION: version, META_CAPABILITIES: {
            "extensions": {MCP_TASKS_EXTENSION: {}}}}} if modern else {}
        messages = asyncio.Queue()
        replies = {}

        async def lines(stream):
            if modern:
                yield json.dumps(dict(jsonrpc="2.0", id=1, method="server/discover", params=meta))
            else:
                params = dict(protocolVersion=version, capabilities={}, clientInfo=dict(name="test", version="1"))
                yield json.dumps(dict(jsonrpc="2.0", id=1, method="initialize", params=params))
            replies[1] = (await messages.get())["result"]
            if not modern:
                yield json.dumps(dict(jsonrpc="2.0", method="notifications/initialized"))
            yield json.dumps(dict(jsonrpc="2.0", id=2, method="tools/list", params=meta))
            replies[2] = (await messages.get())["result"]
            lookup.assert_not_called()
            params = dict(name="codex_status", arguments={}, **meta)
            yield json.dumps(dict(jsonrpc="2.0", id=3, method="tools/call", params=params))
            replies[3] = (await messages.get())["result"]
            if modern:
                yield json.dumps(dict(jsonrpc="2.0", id=4, method="tasks/get", params=dict(taskId="missing", **meta)))
                replies[4] = (await messages.get())["error"]

        with (patch.object(mcp, "stdio_lines", lines), patch.object(mcp.MCP, "write", messages.put),
              patch.object(config, "resolve_codex", wraps=config.resolve_codex) as lookup,
              patch.object(broker, "private_dir", side_effect=AssertionError("broker state access")) as private,
              patch.object(broker.subprocess, "Popen", side_effect=AssertionError("broker launch")) as launch,
              patch.object(asyncio, "create_subprocess_exec", side_effect=AssertionError("native launch")) as native):
            await asyncio.wait_for(execute(SimpleNamespace(command="serve", config=path, tool_profile=profile)), 5)
        private.assert_not_called()
        launch.assert_not_called()
        native.assert_not_called()
        if modern:
            self.assertEqual(replies[1]["supportedVersions"], list(MCP_VERSIONS))
            self.assertEqual(replies[3]["resultType"], "complete")
            self.assertEqual(replies[4]["data"]["error"]["ids"], {"mcp_task_id": "missing"})
            self.assertIn("executable not found", replies[4]["message"])
        else:
            self.assertEqual(replies[1]["protocolVersion"], version)
        self.assertEqual(replies[2]["tools"], catalog_for(version, profile))
        self.assertTrue(replies[3]["isError"])
        failure = json.loads(replies[3]["content"][0]["text"])
        error = failure["error"]
        self.assertEqual((error["code"], error["retryable"], error["uncertain"]), ("bridge_error", False, False))
        self.assertIn("executable not found", error["message"])
        self.assertIn(repr(str(self.binary)) if path else "PATH entries were ignored", error["message"])
        self.assertIn("codex_binary", error["next_steps"][0])

    async def test_invalid_configuration_never_enters_serve_or_runs_a_path_fallback(self):
        name = "codex.exe" if platforms.IS_WINDOWS else "codex"
        planted = self.base / name
        planted.write_text("never run")
        planted.chmod(0o700)
        for source, diagnostic in (("max_tasks = [", None), ("max_tasks = 0", None),
                                   ('codex_binary = "./relative"', "binary_relative"),
                                   ('codex_binary = ""', "binary_invalid"),
                                   ('codex_binary = "bad\\u0000name"', "binary_invalid"),
                                   ("codex_binary = 12", "binary_invalid"),
                                   ('toolchain_paths = ["~/.ssh"]', None)):
            for search in ("", str(self.base)):
                with (self.subTest(source=source, path=search), patch.dict(os.environ, PATH=search),
                      patch.object(mcp.MCP, "run") as serve):
                    self.path.write_text(source)
                    with self.assertRaises((BridgeError, ValueError)):
                        await cli.execute(SimpleNamespace(command="serve", config=self.path, tool_profile="full"))
                    serve.assert_not_awaited()
                    expected = {"config_invalid"}
                    if diagnostic:
                        expected.add(diagnostic)
                    await self.doctor(self.path, expected)

    async def doctor(self, path, expected):
        with (patch.object(diagnostics, "ipc_probe"),
              patch.object(diagnostics.procscan, "scan_for", return_value=diagnostics.procscan._result("disabled")),
              patch.object(diagnostics, "ensure_broker") as start, patch.object(diagnostics, "read_status") as status,
              patch.object(asyncio, "create_subprocess_exec", side_effect=AssertionError("native probe")) as native):
            report = await diagnostics.diagnose(path, start_broker=True, schema=True)
        diagnostics.validate_report(report)
        self.assertEqual(report["exit_code"], 2)
        self.assertEqual({f["code"] for f in report["findings"] if f["code"].startswith(("config_", "binary_"))}, expected)
        self.assertIsNone(report["facts"]["fingerprint"])
        self.assertEqual(report["facts"]["probes"]["attempted"], [])
        self.assertEqual(diagnostics.render(report).splitlines()[1],
                         "This check uses no model. It skipped the requested background server startup.")
        self.assertFalse(self.state.exists())
        self.assertFalse(platforms.default_state_dir().exists())
        start.assert_not_awaited()
        status.assert_not_awaited()
        native.assert_not_awaited()
        return report

    async def test_doctor_identifies_unsafe_readable_path_and_gives_narrower_setting(self):
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write('toolchain_paths = ["~/.ssh"]\n')
        report = await self.doctor(self.path, {"config_invalid"})
        tools = [f for f in report["findings"] if f["code"].startswith("toolchain_")]
        self.assertEqual([item["code"] for item in tools], ["toolchain_unreadable"])
        self.assertIn("~/.ssh", tools[0]["message"])
        self.assertIn("dedicated tool file or folder", tools[0]["next_step"])
        self.assertFalse(report["facts"]["toolchains"][0]["readable"])

    async def test_missing_installation_is_distinct_from_invalid_toml(self):
        self.binary.rename(self.base / "moved.py")
        for path in (None, self.path):
            report = await self.doctor(path, {"config_ok", "binary_missing"})
            self.assertEqual(report["facts"]["executable"]["configured"], str(self.binary) if path else "codex")
            self.assertNotIn("settings file is invalid", diagnostics.render(report))
        self.assertEqual(config.load_config(self.path, legacy_stop=True).codex, str(self.binary))

    async def test_runtime_resolution_ignores_untrusted_entries_and_pins_the_broker_identity(self):
        write_config(self.path, self.state, self.binary.name)
        with self.path.open("a", encoding="utf-8") as stream:
            stream.write("max_tasks = 6\napproval_relay = true\n")
        parsed = config.load_config(self.path, defer_binary=True)
        with patch.dict(os.environ, PATH=os.pathsep.join(["", ".", "relative"])):
            with self.assertRaisesRegex(BridgeError, "PATH entries were ignored"):
                await broker.ensure_broker(parsed)
        self.assertFalse(self.state.exists())
        self.binary.chmod(0o700)
        with patch.dict(os.environ, PATH=str(self.base)), patch.object(broker, "ping_existing") as ping:
            expected = config.load_config(self.path)
            await broker.ensure_broker(parsed)
            ping.assert_awaited_once_with(expected)
        self.assertEqual(parsed.runtime.fingerprint, expected.fingerprint)
        self.assertEqual(parsed.runtime.codex, str(self.binary.resolve()))
        self.assertEqual((parsed.runtime.max_tasks, parsed.runtime.approval_relay), (6, True))
        with (patch.object(broker, "IS_WINDOWS", True), patch.object(config.Config, "endpoint", "test-pipe"),
              patch("codex_local_mcp.windows.exchange", return_value=b'{"result": {}}') as exchange):
            await broker.rpc(parsed, "tool", name="codex_projects")
        self.assertEqual(json.loads(exchange.await_args.args[1])["config"], expected.fingerprint)
