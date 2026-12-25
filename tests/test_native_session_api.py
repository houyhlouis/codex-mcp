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
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.security import BridgeError, private_dir
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_mcp_errors import call

try:
    from jsonschema import Draft202012Validator
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    Draft202012Validator = None


TOOL = "codex_sessions"
ROOT = Path(__file__).resolve().parents[1]
MODES = ("inherit", "ask", "approve_for_me")
ACCESS = ("read", "write")


class ImportSelectorTest(unittest.TestCase):
    def test_only_explicit_import_accepts_settings_without_injecting_defaults(self):
        schema = tools.BY_NAME[TOOL]["inputSchema"]
        self.assertIn("operation_id", schema["properties"])
        self.assertNotIn("request_id", schema["properties"])
        for name, values in (("access", ACCESS), ("approval_mode", MODES)):
            prop = schema["properties"][name]
            self.assertNotIn("default", prop)
            self.assertEqual(prop["enum"], list(values))
            self.assertIn("Import only", prop["description"])
        validator = Draft202012Validator(schema) if Draft202012Validator else None
        base = {"project_id": "project"}
        self.assertEqual(tools.arguments(TOOL, base), {**base, "action": "list", "archived": False, "limit": 50})
        selector = {**base, "action": "import", "thread_id": "native", "confirm_stopped": True}
        digests = set()
        for access, mode in itertools.product((None, *ACCESS), (None, *MODES)):
            settings = {k: v for k, v in (("access", access), ("approval_mode", mode)) if v is not None}
            expected = {**selector, "request_id": "key", "archived": False, **settings}
            for keys in ({"operation_id": "key"}, {"request_id": "key"}, {"operation_id": "key", "request_id": "key"}):
                args = {**selector, **keys, **settings}
                canonical = "request_id" not in keys
                if validator:
                    self.assertEqual(validator.is_valid(args), canonical)
                if canonical:
                    tools.validate(args, schema)
                else:
                    with self.assertRaises(BridgeError):
                        tools.validate(args, schema)
                normalized = tools.arguments(TOOL, args)
                self.assertEqual(normalized, expected)
                self.assertEqual(tools.legacy_operation_arguments(TOOL, normalized), {**expected, "limit": 50})
                digests.add(hashlib.sha256(json.dumps([TOOL, normalized], sort_keys=True).encode()).digest())
            self.assert_invalid({**selector, "operation_id": "key", "request_id": "other", **settings}, schema, validator)
            if settings:
                for values in (base, {**base, "action": "list"}):
                    self.assert_invalid({**values, **settings}, schema, validator)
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
                tools.arguments(TOOL, values)
            self.assertEqual(refused.exception.code, "invalid_arguments")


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

    async def cli(self, arguments):
        process = await asyncio.create_subprocess_exec(sys.executable, str(ROOT / "server.py"), "--config",
            str(self.path), "call", TOOL, "--args", json.dumps(arguments),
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

    async def mcp(self, version, values):
        frame, starts, calls = await call(version, {"name": TOOL, "arguments": values}, exchange=self.exchange)
        self.assertEqual((starts, calls), (1, 1))
        result = frame["result"]
        data = json.loads(result["content"][0]["text"])
        self.assertEqual(bool(result.get("isError")), not data["ok"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], data)
        return data

    async def test_cli_import_and_broker_receipts_across_all_mcp_revisions(self):
        base = {"workdir": str(self.project)}
        page = await self.cli(base)
        self.assertEqual([row["id"] for row in page["sessions"]], self.ids)
        self.assertEqual((await broker.rpc(self.config, "tool", name="codex_projects", args={}))["projects"], [])
        importing = {**base, "action": "import", "confirm_stopped": True}
        cli_args = {**importing, "thread_id": self.ids[0], "access": "read", "approval_mode": "ask"}
        saved = await self.cli({**cli_args, "operation_id": "first"})
        self.assertEqual((saved["access"], saved["approvals_reviewer"], saved["already_registered"]),
                         ("read", "user", False))
        replay = await broker.rpc(self.config, "tool", name=TOOL, args={**cli_args, "request_id": "first"})
        self.assertEqual(replay, saved)
        for changed in ({"access": "write"}, {"approval_mode": "approve_for_me"}):
            with self.assertRaises(BridgeError) as refused:
                await broker.rpc(self.config, "tool", name=TOOL, args={**cli_args, **changed, "operation_id": "first"})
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
                self.assertEqual(await self.mcp(version, {**args, **attrs, "request_id": version}), added)
                # Explicit write and inherited review remain distinct from omission, even if effective values agree.
                other = {} if attrs else {"access": "write", "approval_mode": "inherit"}
                changed = await self.mcp(version, {**args, **other, "operation_id": version})
                self.assertEqual(changed["error"]["code"], "operation_conflict")
                reused = await self.mcp(version, {**args, "operation_id": "reuse-" + version})
                self.assertTrue(reused["already_registered"])
                self.assertEqual((reused["id"], reused["access"], reused["approval_mode"]),
                                 (added["id"], added["access"], added["approval_mode"]))
                conflict = await self.mcp(version, {**args, "operation_id": "conflict-" + version,
                    "access": "read" if added["access"] == "write" else "write"})
                self.assertEqual(conflict["error"]["code"], "state_conflict")
                for selector in (base, {**base, "action": "list"}):
                    for field, value in (("access", "write"), ("approval_mode", "inherit")):
                        params = {"name": TOOL, "arguments": {**selector, field: value}}
                        frame, starts, calls = await call(version, params)
                        self.assertEqual((starts, calls), (0, 0))
                        data = (frame["error"]["data"] if version < "2025-11-25" else
                                json.loads(frame["result"]["content"][0]["text"]))
                        self.assertEqual(data["error"]["code"], "invalid_arguments")
                        self.assertIn(field, data["error"]["message"])
                hidden, starts, calls = await call(version, {"name": TOOL, "arguments": args}, profile="core")
                self.assertEqual((starts, calls), (0, 0))
                self.assertEqual(hidden["error"]["data"]["error"]["code"], "tool_not_in_profile")
        tasks = await broker.rpc(self.config, "tool", name="codex_list", args={})
        self.assertCountEqual([task["thread_id"] for task in tasks["tasks"]], self.ids)
