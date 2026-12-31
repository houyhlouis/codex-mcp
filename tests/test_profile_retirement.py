"""The installed path must reject old frontends and recognize their stored identities."""

import asyncio
import json
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp import broker, catalog_routes, mcp, mcp_modern, mcp_presentation, profiles, tools
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution, update_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.test_service import ServiceHarness


ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "tests" / "fixtures" / "audit-v0.4.0"
RETIRED = ("v0.4-full", "v0.4-core")


class LiveProfilesTest(unittest.IsolatedAsyncioTestCase):
    def test_retired_selectors_have_no_registry_catalog_or_frontend(self):
        self.assertEqual(profiles.ToolProfile.__members__, {"FULL": "full", "CORE": "core"})
        for old in RETIRED:
            for entry in (profiles.ToolProfile, lambda p: mcp.MCP(None, p), mcp_presentation.instructions_for,
                          lambda p: catalog_routes.frontend_call("codex_projects", {}, p)):
                with self.subTest(old=old, entry=entry), self.assertRaises(ValueError):
                    entry(old)
            for version in MCP_VERSIONS:
                for entry in (profiles.catalog_for, tools.tool_catalog):
                    with self.subTest(old=old, version=version, entry=entry), self.assertRaises(ValueError):
                        entry(version, old)

    async def test_retired_names_and_aliases_cannot_start_or_call_a_broker(self):
        old = json.loads((FROZEN / "tools-list-full.json").read_bytes())["tools"]
        hidden = {t["name"] for t in old} - tools.BY_NAME.keys()
        self.assertEqual(hidden, {"codex_delegate", "codex_rename", "codex_archive", "codex_skills", "codex_usage",
                                  "codex_sessions", "codex_capabilities", "codex_models", "codex_diff",
                                  "codex_review_request"})
        cases = [(name, {}) for name in sorted(hidden)] + [
            ("codex_send", {"task_id": "T", "prompt": "hold", "operation_id": "K", "request_id": "K"}),
            ("codex_prompt_human", {"pending_request_id": "R", "request_id": "R"}),
            ("codex_subagents", {"task_id": "T", "child_snapshots": True})]
        for version in MCP_VERSIONS:
            modern = version == MCP_MODERN_VERSION
            module = mcp_modern if modern else mcp
            caps = {"extensions": {MCP_TASKS_EXTENSION: {}}, "elicitation": {"form": {}}}
            for profile, count in (("full", 29), ("core", 16)):
                host = mcp.MCP(None, profile)
                host.version, host.ready, host.write = version, True, AsyncMock()
                self.assertEqual(len(profiles.catalog_for(version, profile)), count)
                with patch.object(module, "ensure_broker") as start, patch.object(module, "rpc") as call:
                    for name, args in cases:
                        with self.subTest(version=version, profile=profile, name=name):
                            params = {"name": name, "arguments": args}
                            if modern:
                                params["_meta"] = {module.META_VERSION: version, module.META_CAPABILITIES: caps}
                            await host.handle({"id": 1, "method": "tools/call", "params": params})
                            frame = host.write.await_args.args[0]
                            if "error" in frame:
                                self.assertEqual(frame["error"]["code"], -32602)
                                error = frame["error"]["data"]["error"]
                            else:
                                self.assertTrue(frame["result"]["isError"])
                                error = json.loads(frame["result"]["content"][0]["text"])["error"]
                            self.assertEqual(error["code"], "invalid_arguments")
                            self.assertNotIn("v0.4", json.dumps(error))
                    start.assert_not_called()
                    call.assert_not_called()

    async def test_real_cli_rejects_both_old_profiles_before_config_or_state_access(self):
        with tempfile.TemporaryDirectory(dir=temp_root()) as folder:
            path = Path(folder) / "never-read.toml"
            for profile in RETIRED:
                for cmd in (("serve",), ("call", "codex_status")):
                    with self.subTest(profile=profile, command=cmd):
                        child = await asyncio.create_subprocess_exec(
                            sys.executable, str(ROOT / "server.py"), "--config", str(path), *cmd,
                            "--tool-profile", profile, cwd=folder, stdin=asyncio.subprocess.DEVNULL,
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                        out, err = await asyncio.wait_for(child.communicate(), 20)
                        self.assertEqual((child.returncode, out), (2, b""))
                        self.assertIn(b"--tool-profile", err)
                        self.assertIn(profile.encode(), err)
                        self.assertNotIn(b"Traceback", err)
            self.assertEqual(list(Path(folder).iterdir()), [])

    async def test_private_broker_rejects_retired_methods_and_replays_only_the_same_effect(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp_root()))).resolve()
        path, state = base / "test.toml", base / "state"
        write_config(path, state, install_fake_codex(base))
        config = load_config(str(path))
        delegate = json.loads((FROZEN / "migration.json").read_bytes())["operations"]["codex_delegate"]
        args = {**delegate["arguments"], "mode": "delegate"}
        key = args["operation_id"]
        rows = json.loads((FROZEN / "persisted.json").read_bytes())["delegate"]
        expected = json.loads((FROZEN / "results.json").read_bytes())["examples"]["codex_delegate"]
        with closing(Store(state)) as store, store.transaction():
            store.db.executemany("INSERT INTO operations VALUES (:id,:fingerprint,:state,:result,:task_id)",
                                 rows["operations"])
            store.db.executemany("INSERT INTO operation_details VALUES (:id,:task_id,:name,:created_at,:data)",
                                 rows["operation_details"])
        self.addAsyncCleanup(stop_test_broker, config)
        await broker.ensure_broker(config)
        for method, name, values in (
            ("v04_plans", "codex_plans", {"action": "submit", "request_id": "never", "spec": {
                "version": 1, "name": "test", "nodes": [{"id": "start", "action": "start",
                "target": {"workdir": str(base)}, "prompt": "hold"}]}}),
            ("v04_subagents", "codex_subagents", {"task_id": "P1"})):
            with self.subTest(method=method), self.assertRaisesRegex(BridgeError, "Unknown broker operation"):
                await broker.rpc(config, method, name=name, args=values)
        for profile in profiles.ToolProfile:
            for change in ({}, {"mode": "steer"}, {"task_id": "other"}, {"prompt": "different"}):
                name, values = catalog_routes.frontend_call("codex_send", {**args, **change}, profile)
                if change:
                    with self.assertRaises(BridgeError) as conflict:
                        await broker.rpc(config, "tool", name=name, args=values)
                    self.assertEqual(conflict.exception.code, "operation_conflict")
                else:
                    self.assertEqual((name, values), ("codex_delegate", delegate["normalized"]))
                    reply = await broker.rpc(config, "tool", name=name, args=values)
                    self.assertEqual(reply, expected)
        self.assertFalse((state / "fake-history.json").exists())
        await stop_test_broker(config)
        with closing(Store(state)) as store:
            rows = store.db.execute("SELECT id, fingerprint, state FROM operations").fetchall()
            self.assertEqual(list(map(tuple, rows)), [(key, delegate["fingerprint"], "done")])
            self.assertFalse(store.db.execute("SELECT 1 FROM admissions").fetchone())
            self.assertEqual(store.all("tasks"), [])


class StoredReviewTest(ServiceHarness):
    async def test_unbound_form_is_permanently_stale_and_only_a_fresh_human_review_can_answer(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        manager = ProtocolTasks(self.service)
        args = {"request_id": request["id"], "form": True, "mode": "prompt"}
        accept = {"action": "accept", "content": {"decision": "accept"}}
        stale = []
        with patch.object(self.service.backend, "respond", wraps=self.service.backend.respond) as send:
            for missing in (True, False):
                issued = await manager.handle("review_begin", args)
                old = read_execution(self.store, issued["requestState"])
                (key, binding), = old["inputs"].items()
                if missing:
                    binding.pop("review_mode")
                else:
                    binding["review_mode"] = None
                old = update_execution(self.store, old["id"], {"inputs": old["inputs"]}, expected=old["revision"])
                stale.append((old["id"], key))
                for mode in ("prompt", None):
                    with self.assertRaises(BridgeError) as refused:
                        await manager.review_answer(old["id"], request["id"], {key: accept}, form=True, mode=mode)
                    self.assertEqual(refused.exception.code, "stale_request")
                    self.assertIn("fresh human review", str(refused.exception))
                self.assertEqual(read_execution(self.store, old["id"]), old)
                with self.assertRaises(BridgeError) as omitted:
                    await manager.handle("review_answer", {"request_id": request["id"], "form": True,
                        "requestState": old["id"], "inputResponses": {key: accept}})
                self.assertEqual(omitted.exception.code, "stale_request")
            self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")
            fresh = await manager.handle("review_begin", args)
            for state, key in stale:
                self.assertNotEqual(fresh["requestState"], state)
                self.assertNotIn(key, fresh["inputRequests"])
            send.assert_not_called()
            key, = fresh["inputRequests"]
            reply = await manager.handle("review_answer", {**args, "requestState": fresh["requestState"],
                "inputResponses": {key: {"action": "accept", "content": {"decision": "decline"}}}})
            self.assertEqual(reply["structuredContent"]["receipt"]["decision"], "decline")
            send.assert_awaited_once()
