"""Native import selectors and receipts across the CLI, broker and MCP adapters."""

import asyncio
import hashlib
import itertools
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import broker, tools
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.security import BridgeError, private_dir
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_mcp import Client
from tests.test_mcp_errors import call

try:
    from jsonschema import Draft202012Validator
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    Draft202012Validator = None


TOOL = "codex_sessions"
IMPORT = "codex_import"
LIST = "codex_list"
ROOT = Path(__file__).resolve().parents[1]
MODES = ("inherit", "ask", "approve_for_me")
ACCESS = ("read", "write")


class ImportSelectorTest(unittest.TestCase):
    def test_only_explicit_import_accepts_settings_without_injecting_defaults(self):
        schema = tools.BY_NAME[IMPORT]["inputSchema"]
        self.assertNotIn("action", schema["properties"])
        self.assertIn("operation_id", schema["properties"])
        self.assertNotIn("request_id", schema["properties"])
        for name, values in (("access", ACCESS), ("approval_mode", MODES)):
            prop = schema["properties"][name]
            self.assertNotIn("default", prop)
            self.assertEqual(prop["enum"], list(values))
            self.assertNotIn(name, tools.BY_NAME[LIST]["inputSchema"]["properties"])
            self.assertIn("write" if name == "access" else "inherit", prop["description"])
        validator = Draft202012Validator(schema) if Draft202012Validator else None
        base = {"project_id": "project"}
        self.assertEqual(tools.arguments(TOOL, base), {**base, "action": "list", "archived": False, "limit": 50})
        selector = {**base, "thread_id": "native", "confirm_stopped": True}
        digests = set()
        for access, mode in itertools.product((None, *ACCESS), (None, *MODES)):
            settings = {k: v for k, v in (("access", access), ("approval_mode", mode)) if v is not None}
            expected = {**selector, "action": "import", "request_id": "key", "archived": False, **settings}
            for keys in ({"operation_id": "key"}, {"request_id": "key"}, {"operation_id": "key", "request_id": "key"}):
                args = {**selector, **keys, **settings}
                canonical = "request_id" not in keys
                if validator:
                    self.assertEqual(validator.is_valid(args), canonical)
                if canonical:
                    tools.validate(args, schema)
                    self.assertEqual(frontend_call(IMPORT, args, "full"), (TOOL, expected))
                else:
                    with self.assertRaises(BridgeError):
                        tools.validate(args, schema)
                    with self.assertRaises(BridgeError):
                        frontend_call(IMPORT, args, "full")
                normalized = tools.arguments(TOOL, {**args, "action": "import"})
                self.assertEqual(normalized, expected)
                self.assertEqual(tools.legacy_operation_arguments(TOOL, normalized), {**expected, "limit": 50})
                digests.add(hashlib.sha256(json.dumps([TOOL, normalized], sort_keys=True).encode()).digest())
            self.assert_invalid({**selector, "operation_id": "key", "request_id": "other", **settings}, schema, validator)
            if settings:
                for values in (base, {**base, "action": "list"}):
                    with self.assertRaises(BridgeError):
                        tools.arguments(TOOL, {**values, **settings})
                with self.assertRaises(BridgeError):
                    frontend_call(LIST, {**base, "source": "native", **settings}, "full")
        self.assertEqual(len(digests), 12)
        for field, invalid in (("access", ("admin", "", None, True)), ("approval_mode", ("user", "auto_review", None, 1))):
            for value in invalid:
                self.assert_invalid({**selector, "operation_id": "key", field: value}, schema, validator)

    def assert_invalid(self, values, schema, validator):
        with self.subTest(values=values):
            if validator:
                self.assertFalse(validator.is_valid(values))
            with self.assertRaises(BridgeError):
                tools.validate(values, schema)
            with self.assertRaises(BridgeError) as refused:
                tools.arguments(TOOL, {**values, "action": "import"})
            self.assertEqual(refused.exception.code, "invalid_arguments")
            with self.assertRaises(BridgeError):
                frontend_call(IMPORT, values, "full")


class ImportTransportTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="import-", dir=temp_root()))).resolve()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(self.base / "home")}))
        self.path, self.project = self.base / "config.toml", self.base / "project"
        self.project.mkdir()
        write_config(self.path, self.base / "state", install_fake_codex(self.base))
        self.config = load_config(str(self.path))
        private_dir(self.config.state_dir)
        self.addAsyncCleanup(stop_test_broker, self.config)
        self.ids = [str(uuid.uuid4()) for _ in range(1 + len(MCP_VERSIONS))]
        options = {"cwd": str(self.project), "runtimeWorkspaceRoots": [str(self.project)]}
        history = {tid: {"id": tid, "options": options, "turns": []} for tid in self.ids}
        (self.config.state_dir / "fake-history.json").write_text(json.dumps(history), encoding="utf-8")

    async def cli(self, name, arguments):
        process = await asyncio.create_subprocess_exec(sys.executable, str(ROOT / "server.py"), "--config",
            str(self.path), "call", name, "--args", json.dumps(arguments),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        self.assertEqual(process.returncode, 0, stderr.decode())
        return json.loads(stdout)

    async def exchange(self, config, method, *, name, args):
        self.assertEqual((method, name), ("tool", TOOL))
        return await broker.rpc(self.config, method, name=name, args=args)

    async def mcp(self, version, values, *, profile="full"):
        name = TOOL if profile == "v0.4-full" else IMPORT
        frame, starts, calls = await call(version, {"name": name, "arguments": values}, profile=profile, exchange=self.exchange)
        self.assertEqual((starts, calls), (1, 1))
        result = frame["result"]
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(bool(result.get("isError")), not data["ok"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], data)
        return data

    async def test_cli_import_and_broker_receipts_across_all_mcp_revisions(self):
        base = {"workdir": str(self.project)}
        page = await self.cli(LIST, {**base, "source": "native"})
        self.assertEqual((page["source"], page["next_cursor"]), ("native", None))
        self.assertNotIn("nextCursor", page)
        self.assertEqual([row["id"] for row in page["sessions"]], self.ids)
        self.assertEqual([row["thread_id"] for row in page["sessions"]], self.ids)
        self.assertEqual((await broker.rpc(self.config, "tool", name="codex_projects", args={}))["projects"], [])
        importing = {**base, "confirm_stopped": True}
        cli_args = {**importing, "thread_id": self.ids[0], "access": "read", "approval_mode": "ask"}
        saved = await self.cli(IMPORT, {**cli_args, "operation_id": "first"})
        self.assertEqual((saved["access"], saved["approvals_reviewer"], saved["already_registered"]),
                         ("read", "user", False))
        replay = await broker.rpc(self.config, "tool", name=TOOL, args={**cli_args, "action": "import", "request_id": "first"})
        self.assertEqual(replay, saved)
        for changed in ({"access": "write"}, {"approval_mode": "approve_for_me"}):
            with self.assertRaises(BridgeError) as refused:
                await broker.rpc(self.config, "tool", name=TOOL, args={**cli_args, "action": "import", **changed, "operation_id": "first"})
            self.assertEqual(refused.exception.code, "operation_conflict")
        settings = ({}, {"access": "read"}, {"approval_mode": "ask"}, {"access": "read", "approval_mode": "approve_for_me"},
                    {"access": "write", "approval_mode": "inherit"})
        for version, tid, attrs in zip(MCP_VERSIONS, self.ids[1:], settings, strict=True):
            with self.subTest(version=version):
                args = {**importing, "thread_id": tid}
                added = await self.mcp(version, {**args, **attrs, "operation_id": version})
                self.assertFalse(added["already_registered"])
                self.assertEqual(added["access"], attrs.get("access", "write"))
                self.assertEqual(added["requested_settings"]["approval_mode"], attrs.get("approval_mode", "inherit"))
                self.assertEqual(added["approvals_reviewer"],
                                 "auto_review" if attrs.get("approval_mode") == "approve_for_me" else "user")
                self.assertEqual(await self.mcp(version, {**args, **attrs, "operation_id": version}), added)
                # v0.4 imports lacked per-call settings. Replaying a key through
                # that vocabulary cannot silently discard an explicit setting.
                historical = await self.mcp(version, {**args, "action": "import", "request_id": version}, profile="v0.4-full")
                if attrs:
                    self.assertEqual(historical["error"]["code"], "operation_conflict")
                else:
                    self.assertEqual(historical, added)
                self.assertEqual(await broker.rpc(self.config, "tool", name=TOOL,
                    args={**args, "action": "import", **attrs, "request_id": version}), added)
                # Explicit write and inherited review remain distinct from omission, even if effective values agree.
                other = {} if attrs else {"access": "write", "approval_mode": "inherit"}
                changed = await self.mcp(version, {**args, **other, "operation_id": version})
                self.assertEqual(changed["error"]["code"], "operation_conflict")
                reused = await self.mcp(version, {**args, "operation_id": "reuse-" + version})
                self.assertEqual(await self.mcp(version, {**args, "action": "import", "request_id": "reuse-" + version},
                                                profile="v0.4-full"), reused)
                self.assertTrue(reused["already_registered"])
                self.assertEqual((reused["id"], reused["access"], reused["approval_mode"]),
                                 (added["id"], added["access"], added["approval_mode"]))
                conflict = await self.mcp(version, {**args, "operation_id": "conflict-" + version,
                    "access": "read" if added["access"] == "write" else "write"})
                self.assertEqual(conflict["error"]["code"], "state_conflict")
                for selector in (base, {**base, "source": "native"}):
                    for field, value in (("access", "write"), ("approval_mode", "inherit")):
                        params = {"name": LIST, "arguments": {**selector, field: value}}
                        frame, starts, calls = await call(version, params)
                        self.assertEqual((starts, calls), (0, 0))
                        data = (frame["error"]["data"] if version < "2025-11-25" else
                                json.loads(frame["result"]["content"][0]["text"]))
                        self.assertEqual(data["error"]["code"], "invalid_arguments")
                        self.assertIn(field, data["error"]["message"])
                for profile, tool in (("core", IMPORT), ("v0.4-core", TOOL)):
                    hidden, starts, calls = await call(version, {"name": tool, "arguments": args}, profile=profile)
                    self.assertEqual((starts, calls), (0, 0))
                    self.assertEqual(hidden["error"]["data"]["error"]["code"], "tool_not_in_profile")
        tasks = await broker.rpc(self.config, "tool", name="codex_list", args={})
        self.assertCountEqual([task["thread_id"] for task in tasks["tasks"]], self.ids)

    async def test_native_cli_continuation_and_reconnect_keep_the_private_channel_read_only(self):
        scope = {"source": "native", "workdir": str(self.project), "limit": 2}
        first = await self.cli(LIST, scope)
        self.assertEqual([row["thread_id"] for row in first["sessions"]], self.ids[:2])
        self.assertTrue(first["next_cursor"])
        with self.assertRaises(BridgeError) as forbidden:
            await broker.rpc(self.config, "native_discovery", name=TOOL, args={
                "action": "import", "workdir": str(self.project), "thread_id": self.ids[0],
                "confirm_stopped": True, "request_id": "ignored"})
        self.assertEqual(forbidden.exception.code, "invalid_arguments")
        with self.assertRaisesRegex(BridgeError, "Unknown broker operation"):
            await broker.rpc(self.config, "native_discovery", name="codex_start")
        for name, args in ((LIST, {**scope, "native_discovery": True}), (LIST, {**scope, "scoped_discovery": True}),
                           ("native_discovery", {}), (IMPORT, {**scope, "native_discovery": True})):
            frame, starts, calls = await call(MCP_VERSIONS[-1], {"name": name, "arguments": args})
            self.assertEqual((starts, calls), (0, 0))
            error = frame["error"]["data"] if "error" in frame else frame["result"]["structuredContent"]
            self.assertEqual(error["error"]["code"], "invalid_arguments")
        client = Client(self.path)
        await client.start()
        try:
            second = await client.tool(LIST, **scope, cursor=first["next_cursor"])
            self.assertEqual([row["thread_id"] for row in second["sessions"]], self.ids[2:4])
            self.assertTrue(second["next_cursor"])
            self.assertEqual((await client.tool(LIST))["tasks"], [])
            self.assertEqual((await client.tool("codex_projects"))["projects"], [])
        finally:
            await client.close()
        last = await self.cli(LIST, {**scope, "cursor": second["next_cursor"]})
        self.assertEqual([row["thread_id"] for row in last["sessions"]], self.ids[4:])
        self.assertIsNone(last["next_cursor"])
        await stop_test_broker(self.config)
        self.assertEqual((await self.cli(LIST, {}))["tasks"], [])
        with self.assertRaises(BridgeError) as expired:
            await broker.rpc(self.config, "native_discovery", name=TOOL, args={
                "workdir": str(self.project), "action": "list", "cursor": first["next_cursor"]})
        self.assertEqual(expired.exception.code, "cursor_expired")
        self.assertIn("codex_list source=native", expired.exception.next_steps[0])
        self.assertEqual((await broker.rpc(self.config, "tool", name="codex_projects", args={}))["projects"], [])
