"""Historical replay and current clients over stdio, CLI and the fake-backed broker."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import __version__, broker, tools
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_SERVER, META_VERSION
from codex_local_mcp.security import BridgeError
from codex_local_mcp.service import Service
from tests.history import catalog_for, frontend_call
from tests.history.transport import server_script
from tests.helpers import install_fake_codex, read_fake_history, stop_test_broker, temp_root, write_config
from tests.test_catalog_delivery import catalog_limit, compact
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS


ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "tests" / "fixtures" / "audit-v0.4.0"
LEGACY = ("v0.4-full", "v0.4-core")
PROFILES = (*LEGACY, "full", "core")
FROZEN = {base: json.loads((ARCHIVE / f"tools-list-{base}.json").read_bytes())["tools"] for base in ("full", "core")}
MIGRATION = json.loads((ARCHIVE / "migration.json").read_bytes())


def error_code(frame):
    body = frame["error"]["data"] if "error" in frame else json.loads(frame["result"]["content"][0]["text"])
    return body["error"]["code"]


class ProfileTransportTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="v04-", dir=temp_root()))).resolve()
        self.enterContext(patch.dict(os.environ, {"CODEX_HOME": str(base / "home")}))
        self.path, self.state, self.project = base / "client config.toml", base / "state", base / "project with spaces"
        self.project.mkdir()
        write_config(self.path, self.state, install_fake_codex(base))
        self.config = load_config(str(self.path))

    async def launch(self, *options):
        profile = options[options.index("--tool-profile") + 1] if "--tool-profile" in options else None
        return await asyncio.create_subprocess_exec(sys.executable, server_script(profile), "--config", str(self.path),
            *options, cwd=self.project, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)

    async def stdio(self, version, profile):
        process = await self.launch("serve", "--tool-profile", profile)
        modern = version == MCP_MODERN_VERSION

        async def request(method, *, request_id=None, **params):
            if modern:
                params.update(_meta={META_VERSION: version, META_CAPABILITIES: FORM_CAPS})
            message = {"jsonrpc": "2.0", "id": request_id or method, "method": method, "params": params}
            process.stdin.write(compact(message) + b"\n")
            await process.stdin.drain()
            raw = await process.stdout.readline()
            self.assertTrue(raw)
            frame = json.loads(raw)
            self.assertEqual(frame["id"], message["id"])
            if method == "tools/list":
                # The single-page result uses compact encoding. A rejected
                # cursor still receives an ordinary JSON-RPC error.
                expected = compact(frame) if "result" in frame else json.dumps(frame, ensure_ascii=False).encode()
                self.assertEqual(raw, expected + b"\n")
                self.assertLessEqual(len(raw), 64 * 1024)
            return frame

        try:
            async with asyncio.timeout(20):
                if modern:
                    hello = await request("server/discover")
                    server = hello["result"]["_meta"][META_SERVER]
                else:
                    hello = await request("initialize", protocolVersion=version, capabilities={},
                                          clientInfo={"name": "allowlist", "version": "1"})
                    server = hello["result"]["serverInfo"]
                    self.assertEqual(hello["result"]["protocolVersion"], version)
                    process.stdin.write(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
                self.assertEqual(server, {"name": "codex-local-mcp", "version": __version__})
                listing = await request("tools/list")
                refused = await request("tools/list", request_id="cursor", cursor="no-second-page")
                self.assertEqual(refused["error"]["code"], -32602)
                self.assertEqual(error_code(refused), "invalid_arguments")
                self.assertNotIn("result", refused)
                repeated = await request("tools/list", request_id="repeat")
                self.assertEqual(repeated, {**listing, "id": "repeat"})
                if profile.endswith("core"):
                    hidden = await request("tools/call", name="codex_review", arguments={"task_id": "T", "operation_id": "K"})
                    self.assertEqual(error_code(hidden), "tool_not_in_profile")
                    if profile == "v0.4-core":
                        self.assertIn("--tool-profile v0.4-full", hidden["error"]["message"])
                        self.assertIn("--tool-profile v0.4-full", hidden["error"]["data"]["error"]["next_steps"][0])
                else:
                    if profile in LEGACY:
                        invalid = await request("tools/call", name="codex_send", arguments={
                            "task_id": "T", "prompt": "P", "mode": "delegate", "operation_id": "K"})
                    else:
                        invalid = await request("tools/call", name="codex_delegate", arguments={
                            "task_id": "T", "prompt": "P", "operation_id": "K"})
                    self.assertEqual(error_code(invalid), "invalid_arguments")
                process.stdin.close()
                stdout, stderr = await process.communicate()
                self.assertEqual(process.returncode, 0, stderr)
                self.assertEqual(stdout, b"")
                self.assertNotIn(b"Traceback", stderr)
                return hello["result"]["instructions"], listing["result"]
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.wait_for(process.wait(), 5)

    async def test_real_stdio_profiles_preserve_allowlists_and_budgets_without_startup(self):
        for profile in PROFILES:
            base = profile.removeprefix("v0.4-")
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    instructions, result = await self.stdio(version, profile)
                    self.assertFalse(self.state.exists())
                    self.assertNotIn("nextCursor", result)
                    capacity = catalog_limit(version)
                    if profile in LEGACY:
                        capacity = 40000 if version < "2025-06-18" else 54000
                    self.assertLessEqual(len(compact(result)), capacity)
                    if version == MCP_MODERN_VERSION:
                        self.assertGreaterEqual(capacity - len(compact(result)), 400)
                    descriptors = result["tools"]
                    self.assertEqual(descriptors, catalog_for(version, profile))
                    if profile in LEGACY:
                        expected = FROZEN[base]
                        if version < "2025-06-18":
                            expected = [{k: v for k, v in t.items() if k != "outputSchema"} for t in expected]
                        self.assertEqual(descriptors, expected)
                        original = (ARCHIVE / f"instructions-{base}.txt").read_text(encoding="utf-8")
                        if base == "core":
                            handoff = "--tool-profile full\n(or without --tool-profile), reconnect"
                            self.assertEqual(original.count(handoff), 1)
                            original = original.replace(handoff, "--tool-profile v0.4-full,\nreconnect")
                            self.assertNotIn("without --tool-profile", instructions)
                        self.assertEqual(instructions, original)
                    else:
                        self.assertNotIn("codex_delegate", instructions)
                        self.assertNotIn("codex_delegate", json.dumps(descriptors))
                        for tool in descriptors:
                            self.assertNotIn("request_id", tool["inputSchema"]["properties"])

    async def cli_call(self, name, values, profile=None, *, failure=False):
        options = ["--tool-profile", profile] if profile is not None else []
        process = await self.launch("call", name, *options, "--args", "-")
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(compact(values)), 30)
        finally:
            if process.returncode is None:
                process.kill()
                await asyncio.wait_for(process.wait(), 5)
        self.assertEqual(process.returncode, int(failure), stderr)
        if failure:
            self.assertEqual(stdout, b"")
            self.assertNotIn(b"Traceback", stderr)
            return stderr.decode()
        return json.loads(stdout)

    async def test_cli_profiles_cannot_escalate_or_reexecute_under_a_new_name(self):
        self.addAsyncCleanup(stop_test_broker, self.config)
        args = {"task_id": "T", "prompt": "P", "request_id": "K"}
        for profile in ("core", "v0.4-core"):
            self.assertIn("not available", await self.cli_call("codex_review", args, profile, failure=True))
        self.assertIn("Unknown tool", await self.cli_call("codex_delegate", args, failure=True))
        self.assertIn("operation_id", await self.cli_call("codex_send", args, failure=True))
        self.assertFalse(self.state.exists())
        task = await self.cli_call("codex_start", {"workdir": str(self.project), "prompt": "hold",
                                                  "request_id": "start"}, "v0.4-core")
        self.assertEqual(task["project"], str(self.project))
        attempt = {"workdir": task["project"], "action": "import", "thread_id": task["thread_id"],
                   "confirm_stopped": True, "request_id": "import-active"}
        refusal = await self.cli_call("codex_sessions", attempt, "v0.4-full", failure=True)
        self.assertIn("Check the registered task's activity and archive state", refusal)
        common = {"task_id": task["id"], "prompt": "inspect", "expected_turn_id": task["turn_id"]}
        saved = await self.cli_call("codex_delegate", {**common, "request_id": "K"}, "v0.4-full")
        self.assertEqual(saved["operation_id"], "K")
        canonical = {**common, "mode": "delegate", "operation_id": "K"}
        for profile in (None, "core"):
            self.assertEqual(await self.cli_call("codex_send", canonical, profile), saved)
        self.assertIn("different arguments", await self.cli_call("codex_send",
            {**canonical, "prompt": "another"}, failure=True))

    async def test_cli_child_snapshot_continuations_cross_the_real_broker(self):
        self.addAsyncCleanup(stop_test_broker, self.config)
        task = await self.cli_call("codex_start", {"workdir": str(self.project), "prompt": "echo",
                                                  "request_id": "start"}, "v0.4-core")
        async with asyncio.timeout(10):
            while task["status"] == "running":
                task = await broker.rpc(self.config, "tool", name="codex_get", args={"task_id": task["id"]})
        self.assertEqual(task["status"], "completed")
        await stop_test_broker(self.config)
        history, root = read_fake_history(self.state), task["thread_id"]
        for _ in range(3):
            child = str(uuid.uuid4())
            history[child] = {"id": child, "parent_id": root, "session_id": root,
                              "options": history[root]["options"], "turns": [], "direct": False}
        (self.state / "fake-history.json").write_text(json.dumps(history), encoding="utf-8")
        values = {"task_id": task["id"], "limit": 2, "offset": 1}
        first = await self.cli_call("codex_subagents", values, "v0.4-core")
        self.assertEqual(len(first["subagents"]), 1)
        continuation = first["next_steps"][0]["arguments"]
        self.assertEqual(continuation, {**values, "refresh": True, "archived": False, "cursor": first["nextCursor"]})
        final = await self.cli_call("codex_subagents", continuation, "v0.4-full")
        self.assertIsNone(final["nextCursor"])
        self.assertEqual(len(final["subagents"]), 2)
        self.assertEqual(final["next_steps"][0]["arguments"], {**values, "offset": 0, "refresh": False, "archived": False})
        with self.assertRaisesRegex(BridgeError, "Unknown broker operation"):
            await broker.rpc(self.config, "v04_subagents", name="codex_start", args={"request_id": "unused"})


class LegacyVocabularyTest(unittest.IsolatedAsyncioTestCase):
    def test_pending_aliases_cannot_name_a_mutation_or_a_different_request(self):
        for profile in LEGACY:
            for name in MIGRATION["request_id_aliases"]["pending_request_id"]:
                values = {"response": {"text": "Inspect this."}} if name == "codex_respond" else {}
                with self.subTest(profile=profile, name=name):
                    old = {**values, "request_id": "R"}
                    normalized = frontend_call(name, old, profile)
                    self.assertEqual(normalized[1]["request_id"], "R")
                    for args in (values, old):
                        self.assertEqual(frontend_call(name, {**args, "pending_request_id": "R"}, profile), normalized)
                    for wrong in ({"pending_request_id": "other"}, {"operation_id": "R"}):
                        with self.assertRaises(BridgeError):
                            frontend_call(name, {**old, **wrong}, profile)

    def test_all_retry_keys_and_saved_defaults_round_trip_for_pinned_allowlists(self):
        for profile in LEGACY:
            allowed = {tool["name"] for tool in FROZEN[profile.removeprefix("v0.4-")]}
            for name, sample in MIGRATION["operations"].items():
                if name not in allowed:
                    continue
                with self.subTest(profile=profile, name=name):
                    args = dict(sample["arguments"])
                    key = args.pop("operation_id")
                    for identity in ({"operation_id": key}, {"request_id": key}, {"operation_id": key, "request_id": key}):
                        operation, normalized = frontend_call(name, {**args, **identity}, profile)
                        self.assertEqual((operation, normalized), (name, sample["normalized"]))
                        self.assertEqual(Service.operation_fingerprint(operation, normalized), sample["fingerprint"])
                        if "legacy_fingerprint" in sample:
                            old = tools.legacy_operation_arguments(operation, normalized)
                            self.assertEqual(Service.operation_fingerprint(operation, old), sample["legacy_fingerprint"])
                    with self.assertRaisesRegex(BridgeError, "must match"):
                        frontend_call(name, {**args, "operation_id": key, "request_id": "different"}, profile)
                    with self.assertRaises(BridgeError):
                        frontend_call(name, {**args, "pending_request_id": key}, profile)

    async def test_hidden_names_and_new_fields_never_reach_broker_even_with_tasks(self):
        hidden = {d["name"] for d in FROZEN["full"]} - {d["name"] for d in FROZEN["core"]}
        args = {"task_id": "T", "prompt": "P", "operation_id": "K"}
        wrong = [("codex_list", {"cursor": "new"}), ("codex_events", {"view": "outcome", "tasks_cursor": "new"}),
                 ("codex_send", {**args, "mode": "delegate"}), ("codex_send", {**args, "request_id": "X"})]
        for version in MCP_VERSIONS:
            for profile in PROFILES:
                frame, starts, calls = await call(version, {"name": "codex_subagents", "arguments": {
                    "task_id": "T", "child_snapshots": True}}, profile=profile, caps=FORM_CAPS)
                self.assertEqual((starts, calls, error_code(frame)), (0, 0, "invalid_arguments"))
            for name in hidden:
                frame, starts, calls = await call(version, {"name": name, "arguments": args},
                                                  profile="v0.4-core", caps=FORM_CAPS)
                self.assertEqual((starts, calls, error_code(frame)), (0, 0, "tool_not_in_profile"))
            for profile in LEGACY:
                for name, values in wrong:
                    with self.subTest(profile=profile, version=version, name=name):
                        frame, starts, calls = await call(version, {"name": name, "arguments": values},
                                                          profile=profile, caps=FORM_CAPS)
                        self.assertEqual((starts, calls, error_code(frame)), (0, 0, "invalid_arguments"))
