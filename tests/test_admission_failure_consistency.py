"""First delivery and replay of admission failures through the public entry points."""

import asyncio
import io
import json
import runpy
import sys
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import cli, mcp, mcp_modern
from codex_local_mcp.contract import MCP_LEGACY_VERSIONS, MCP_MODERN_VERSION, MCP_TASKS_EXTENSION
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.protocol_tasks import ProtocolTasks
from codex_local_mcp.security import BridgeError
from codex_local_mcp.service import Service
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch, error_envelope
from tests.mcp_wire import RecordingMCP
from tests.test_error_mapping import failure
from tests.test_service import ServiceHarness


INTERNAL_STEP = "Inspect codex_status, codex_get and codex_events before repeating a mutation"
TRANSPORT_STEP = "Reconnect and inspect codex_get; use codex_resume to reconcile"


def admission_failures():
    # Both checks precede dispatch. A worker failure keeps its public code and
    # fallback message, with certainty supplied by the admission phase.
    return (
        ("_admit", OSError("failed password=fixture"), failure("internal_error", "failed [REDACTED]", INTERNAL_STEP, {})),
        ("check_new_family", OSError(), failure("transport_unavailable", "OSError", TRANSPORT_STEP, {})),
    )


class AdmissionFailureConsistencyTest(ServiceHarness):
    async def call_failure(self, route, tool, args):
        if route == "dispatch":
            with self.assertRaises(BridgeError) as caught:
                await dispatch(self.service, tool, args)
            return error_envelope(caught.exception)

        host = RecordingMCP()
        host.profile = ToolProfile.V04_FULL if "request_id" in args else ToolProfile.FULL
        host.config, host.version, host.ready = self.cfg, MCP_LEGACY_VERSIONS[-1], True
        params = {"name": tool, "arguments": args}
        if tool == "codex_rename" and not host.profile.legacy:
            params = {"name": "codex_organize", "arguments": {**args, "action": "rename"}}
        frontend = mcp
        if route != "legacy":
            frontend = mcp_modern
            caps = {"extensions": {MCP_TASKS_EXTENSION: {}}} if route == "modern-task" else {}
            params["_meta"] = {mcp_modern.META_VERSION: MCP_MODERN_VERSION, mcp_modern.META_CAPABILITIES: caps}

        async def exchange(config, method, *, name, args):
            if route == "modern-task":
                self.assertEqual((method, name), ("mcp_tasks", "create"))
                return await ProtocolTasks(self.service).handle(name, args)
            self.assertEqual((method, name), ("tool", tool))
            return await dispatch(self.service, name, args)

        with patch.object(frontend, "ensure_broker"), patch.object(frontend, "rpc", exchange):
            await host.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        result = host.frames[-1]["message"]["result"]
        self.assertTrue(result["isError"])
        if route != "legacy":
            self.assertEqual(result["resultType"], "complete")
            self.assertNotIn("taskId", result)
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        return result["structuredContent"]

    def operation_row(self, key):
        return self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (key,)).fetchone()

    async def check_rejections(self, tool, args, routes):
        task_id = args["task_id"]
        before = self.service.get(task_id)
        claims = self.store.claims(include_inactive=True)
        for route in routes:
            for hook, error, expected in admission_failures():
                key = f"{tool}-{route}-{hook}"
                expected["error"]["ids"] = {"operation_id": key, "task_id": task_id}
                with self.subTest(route=route, hook=hook):
                    with (patch.object(self.service, hook, side_effect=error) as fault,
                          patch.object(self.service.backend, "call") as native):
                        for field in ("operation_id", "request_id"):
                            self.assertEqual(await self.call_failure(route, tool, {**args, field: key}), expected)
                    fault.assert_called_once()
                    native.assert_not_called()
                    row = self.operation_row(key)
                    self.assertEqual(row["state"], "done")
                    self.assertEqual(json.loads(row["result"]), {"operation_rejected": True,
                        "error": expected["error"]["message"], "error_data": {**expected["error"], "ids": {}}})
                    details = self.store.db.execute("SELECT data FROM operation_details WHERE id=?", (key,)).fetchone()
                    self.assertEqual(json.loads(details[0])["operation_outcome"],
                                     {"acknowledgement": "rejected", "error_code": expected["error"]["code"]})
                    self.assertIsNone(self.store.db.execute("SELECT 1 FROM admissions WHERE operation_id=?", (key,)).fetchone())
                    self.assertIsNone(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE id=?", (key,)).fetchone())
                    self.assertEqual(self.store.claims(include_inactive=True), claims)
                    after = self.service.get(task_id)
                    self.assertEqual(after["status"], before["status"])
                    self.assertEqual(after["workspace_reserved"], before["workspace_reserved"])
        return await dispatch(self.service, tool, {**args, "request_id": "fresh-key"})

    async def test_rename_preserves_the_running_tasks_claim(self):
        task = await self.start_task("hold")
        self.assertTrue(self.store.claims(task_id=task["id"]))
        renamed = await self.check_rejections("codex_rename", {"task_id": task["id"], "name": "renamed"},
                                              ("dispatch", "legacy", "modern"))
        self.assertEqual(renamed["name"], "renamed")

    async def test_follow_up_releases_admission_and_can_start_a_new_turn(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        sent = await self.check_rejections("codex_send", {"task_id": task["id"], "mode": "follow_up", "prompt": "hold"},
                                           ("dispatch", "legacy", "modern", "modern-task"))
        self.assertEqual(sent["status"], "running")
        self.assertNotEqual(sent["turn_id"], task["turn_id"])

    async def test_cancellation_during_admission(self):
        class StopAdmission(BaseException):
            pass

        for kind in (asyncio.CancelledError, StopAdmission):
            for hook in ("_admit", "check_new_family"):
                key = f"{kind.__name__}-{hook}"
                args = {"workdir": str(self.root), "prompt": "echo", "request_id": key}
                with self.subTest(kind=kind, hook=hook):
                    with patch.object(self.service, hook, side_effect=kind("stopped")), self.assertRaises(kind):
                        await dispatch(self.service, "codex_start", args)
                    row = self.operation_row(key)
                    if hook == "_admit":
                        self.assertIsNone(row)
                    else:
                        self.assertEqual(row["state"], "uncertain")
                        data = failure("internal_error", "stopped", INTERNAL_STEP, {}, uncertain=True)["error"]
                        self.assertEqual(json.loads(row["result"]), {"error": "stopped", "error_data": data})
                    self.assertIsNone(self.store.db.execute("SELECT 1 FROM admissions WHERE operation_id=?", (key,)).fetchone())

    def test_cli_call_receives_the_same_error_and_prints_its_message(self):
        server = Path(__file__).resolve().parents[1] / "server.py"
        received = []

        async def exchange(config, method, *, name, args):
            self.assertEqual((method, name), ("tool", "codex_start"))
            # Each CLI invocation owns its event loop and reopens the same receipt.
            with closing(Store(config.state_dir)) as store:
                service = Service(config, store)
                try:
                    return await dispatch(service, name, args)
                except BridgeError as exc:
                    received.append(error_envelope(exc))
                    raise
                finally:
                    await service.close()

        argv = [str(server), "--config", str(self.config_file), "call", "codex_start", "--args", "-"]
        with patch.object(sys, "argv", argv), patch.object(cli, "ensure_broker"), patch.object(cli, "rpc", exchange):
            for hook, error, expected in admission_failures():
                key = "cli-" + hook
                args = {"workdir": str(self.root), "prompt": "echo", "operation_id": key}
                expected["error"]["ids"] = {"operation_id": key}
                received.clear()
                with self.subTest(hook=hook), patch.object(Service, hook, side_effect=error) as fault:
                    for _ in range(2):
                        stdout, stderr = io.StringIO(), io.StringIO()
                        with (patch.object(sys, "stdin", io.StringIO(json.dumps(args))), redirect_stdout(stdout),
                              redirect_stderr(stderr), self.assertRaises(SystemExit) as caught):
                            runpy.run_path(str(server), run_name="__main__")
                        self.assertEqual(caught.exception.code, 1)
                        self.assertEqual(stdout.getvalue(), "")
                        self.assertEqual(stderr.getvalue(), expected["error"]["message"] + "\n")
                    fault.assert_called_once()
                    self.assertEqual(received, [expected, expected])
