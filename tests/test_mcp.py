"""Black-box wire tests: MCP process -> private broker -> fake Codex process."""

import asyncio
import json
import os
import signal
import stat
import sys
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp.broker import broker_lock_free, ensure_broker, rpc
from codex_local_mcp.config import load_config
from codex_local_mcp.security import BridgeError, private_dir
from codex_local_mcp.tools import FRAME_LIMIT
from tests.helpers import install_fake_codex, managed_test_broker, write_config, stop_test_broker, temp_root
from codex_local_mcp.platforms import IS_WINDOWS, process_running
from tests.history import ToolProfile
from tests.history.transport import server_script

REPO = Path(__file__).resolve().parent.parent


class Client:
    def __init__(self, config):
        self.config = config
        self.counter = 0
        self.futures = {}
        self.server_requests = asyncio.Queue()
        self.notifications = []

    async def start(self, capabilities=None, version="2025-11-25", *, tool_profile=None, task_mode=None):
        self.profile = ToolProfile(tool_profile or ToolProfile.FULL)
        options = () if tool_profile is None else ("--tool-profile", tool_profile)
        if task_mode is not None:
            options += ("--task-mode", task_mode)
        self.process = await asyncio.create_subprocess_exec(sys.executable, server_script(tool_profile),
            "--config", str(self.config), "serve", *options, cwd=tempfile.gettempdir(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=FRAME_LIMIT)
        self.reader = asyncio.create_task(self.read())
        result = await self.request("initialize", {"protocolVersion": version,
            "clientInfo": {"name": "wire-test", "version": "1"}, "capabilities": capabilities or {}})
        await self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    async def send(self, value):
        self.process.stdin.write((json.dumps(value) + "\n").encode())
        await self.process.stdin.drain()

    async def read(self):
        while line := await self.process.stdout.readline():
            message = json.loads(line)
            if "method" in message:
                if "id" in message:
                    await self.server_requests.put(message)
                else:
                    self.notifications.append(message)
            else:
                future = self.futures.get(message.get("id"))
                if future and not future.done():
                    future.set_result(message)

    async def request(self, method, params=None):
        self.counter += 1
        key = str(self.counter)
        future = asyncio.get_running_loop().create_future()
        self.futures[key] = future
        try:
            await self.send({"jsonrpc": "2.0", "id": key, "method": method, "params": params or {}})
            return await asyncio.wait_for(future, 20)
        finally:
            self.futures.pop(key, None)

    async def tool(self, tool_name, **args):
        reply = await self.request("tools/call", {"name": tool_name, "arguments": args})
        if "error" in reply:
            raise AssertionError(reply)
        result = reply["result"]
        if result.get("isError"):
            raise AssertionError(result)
        body = json.loads(result["content"][0]["text"])
        if "structuredContent" in result and result["structuredContent"] != body:
            raise AssertionError("Structured tool result differs from the text fallback")
        return body

    async def close(self, kill=False):
        if not hasattr(self, "process"):
            return ""
        if self.process.returncode is None:
            if kill:
                self.process.kill()
            else:
                self.process.stdin.close()
            await asyncio.wait_for(self.process.wait(), 5)
        await self.reader
        return (await self.process.stderr.read()).decode()


class MCPTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="mcp-wire-", dir=temp_root()))).resolve()
        (self.base / "projects").mkdir()
        fixture = install_fake_codex(self.base)
        self.config_file = self.base / "config.toml"
        write_config(self.config_file, self.base / "state", fixture)
        self.config = load_config(str(self.config_file))
        # LIFO cleanup closes every frontend before the broker, even if a
        # different client fails. The directory goes last, after broker.log.
        self.addAsyncCleanup(stop_test_broker, self.config)

    async def client(self, **kwargs):
        client = Client(self.config_file)
        self.addAsyncCleanup(client.close)
        await client.start(**kwargs)
        return client

    async def task(self, client, prompt="echo", project="a", operation_id="start"):
        directory = str(self.base / "projects" / project)
        descriptor = await client.tool("codex_projects", action="create", path=directory)
        key = "request_id" if client.profile.legacy else "operation_id"
        return await client.tool("codex_start", project_id=descriptor["project_id"], prompt=prompt, **{key: operation_id})

    async def until(self, client, task_id, statuses=("completed", "waiting", "interrupted")):
        async def wait():
            task = await client.tool("codex_get", task_id=task_id)
            while task["status"] not in statuses:
                await client.tool("codex_events", task_id=task_id, after=task["event_cursor"], wait_seconds=1)
                task = await client.tool("codex_get", task_id=task_id)
            return task
        return await asyncio.wait_for(wait(), 10)

    async def test_handshake_tools_and_no_raw_execution(self):
        for profile, count in ((None, 29), ("core", 16), ("v0.4-full", 34), ("v0.4-core", 17)):
            with self.subTest(profile=profile):
                client = await self.client(tool_profile=profile)
                reply = await client.request("tools/list")
                names = [t["name"] for t in reply["result"]["tools"]]
                self.assertEqual(len(names), count)
                self.assertEqual(len(set(names)), count)
                self.assertEqual("codex_plans" in names, client.profile.base == "full")
                self.assertEqual("codex_review_request" in names, client.profile.legacy)
                self.assertEqual("codex_prompt_human" in names, not client.profile.legacy)
                self.assertNotIn("command/exec", names)
                self.assertEqual((await client.request("command/exec"))["error"]["code"], -32601)
                self.assertEqual((await client.request("ping"))["result"], {})
        self.assertFalse(self.config.state_dir.exists())

    async def test_result_contract_aliases_and_compact_views_cross_ipc(self):
        for version in ("2024-11-05", "2025-06-18"):
            with self.subTest(version=version):
                client = await self.client(version=version)
                catalog = (await client.request("tools/list"))["result"]["tools"]
                self.assertEqual(all("outputSchema" in tool for tool in catalog), version >= "2025-06-18")
                failed = (await client.request("tools/call", {"name": "codex_get", "arguments": {"task_id": "missing"}}))["result"]
                self.assertTrue(failed["isError"])
                error = json.loads(failed["content"][0]["text"])
                self.assertEqual(error["result_version"], 1)
                self.assertFalse(error["ok"])
                self.assertEqual(error["error"]["code"], "not_found")
                self.assertEqual(error["error"]["ids"]["task_id"], "missing")
                self.assertFalse(error["error"]["uncertain"])
                self.assertTrue(error["error"]["next_steps"])
                if version >= "2025-06-18":
                    self.assertEqual(failed["structuredContent"], error)
                else:
                    self.assertNotIn("structuredContent", failed)
                descriptor = await client.tool("codex_projects", action="create", path=str(self.base / "projects" / version))
                task = await client.tool("codex_start", project_id=descriptor["id"], prompt="echo", operation_id=version)
                self.assertEqual(task["operation_id"], version)
                self.assertEqual(task["request_id_kind"], "operation")
                await self.until(client, task["id"], ("completed",))
                compact = await client.tool("codex_get", task_id=task["id"], view="compact")
                self.assertNotIn("summary", compact)
                self.assertNotIn("diff", compact)
                self.assertIn("counts", compact)
                events = await client.tool("codex_events", task_id=task["id"], view="compact")
                self.assertTrue(events["ok"])
                self.assertTrue(all(event["data_omitted"] for event in events["events"]))

    async def test_normal_mcp_flow_and_replay_without_notifications(self):
        client = await self.client()
        task = await self.task(client)
        done = await self.until(client, task["id"])
        self.assertEqual(done["status"], "completed")
        page = await client.tool("codex_events", task_id=task["id"], after=0, limit=2)
        self.assertTrue(page["has_more"])
        self.assertEqual(client.notifications, [])
        if IS_WINDOWS:
            self.assertTrue(self.config.endpoint.startswith("\\\\.\\pipe\\codex-mcp-"))
        else:
            self.assertEqual(stat.S_IMODE(self.config.socket.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(self.config.state_dir.stat().st_mode), 0o700)

    async def test_killed_mcp_client_does_not_kill_task(self):
        first = await self.client()
        task = await self.task(first, "hold")
        await first.close(kill=True)
        second = await self.client()
        current = await second.tool("codex_get", task_id=task["id"])
        self.assertEqual(current["status"], "running")
        events = await second.tool("codex_events", task_id=task["id"], after=0)
        self.assertTrue(events["events"])
        await second.tool("codex_interrupt", task_id=task["id"], expected_turn_id=current["turn_id"], operation_id="stop")
        self.assertEqual((await self.until(second, task["id"]))["status"], "interrupted")

    async def test_two_clients_share_same_broker(self):
        # A failed first request must not leave the other client starting
        # its broker after teardown has already checked the endpoint.
        async def together(*calls):
            outcomes = await asyncio.gather(*calls, return_exceptions=True)
            failures = [item for item in outcomes if isinstance(item, BaseException)]
            if failures:
                raise BaseExceptionGroup("Concurrent MCP startup failed", failures)
            return outcomes

        first, second = await together(self.client(), self.client())
        await together(first.tool("codex_projects"), second.tool("codex_projects"))
        pid = (await rpc(self.config, "ping"))["pid"]
        task = await self.task(first, "hold")
        current = await second.tool("codex_get", task_id=task["id"])
        self.assertEqual(current["thread_id"], task["thread_id"])
        legacy = await self.client(tool_profile="v0.4-full")
        replay = await legacy.tool("codex_start", project_id=task["project_id"], prompt="hold", request_id="start")
        self.assertEqual(replay, task)
        self.assertEqual(len((await second.tool("codex_history", task_id=task["id"]))["data"]), 1)
        self.assertEqual((await rpc(self.config, "ping"))["pid"], pid)

    async def test_broker_crash_recovery_does_not_replay_turn_or_approval(self):
        client = await self.client()
        task = await self.task(client, "approval")
        request = (await self.until(client, task["id"]))["pending_requests"][0]
        pid = (await rpc(self.config, "ping"))["pid"]
        os.kill(pid, signal.SIGTERM if IS_WINDOWS else signal.SIGKILL)
        await asyncio.sleep(0.1)
        current = await client.tool("codex_get", task_id=task["id"])
        self.assertEqual(current["status"], "needs_resume")
        self.assertEqual(current["pending_requests"], [])
        reply = await client.request("tools/call", {"name": "codex_respond", "arguments": {
            "pending_request_id": request["id"], "response": {"decision": "accept"}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(reply["result"]["structuredContent"]["error"]["code"], "stale_request")
        result = await client.tool("codex_resume", task_id=task["id"], operation_id="resume")
        self.assertEqual(result["status"], "idle")
        history = await client.tool("codex_history", task_id=task["id"])
        self.assertEqual(len(history["data"]), 1)

    async def test_client_without_elicitation_gets_pending_fallback(self):
        client = await self.client()
        task = await self.task(client, "approval")
        req = (await self.until(client, task["id"]))["pending_requests"][0]
        result = await client.tool("codex_prompt_human", pending_request_id=req["id"])
        self.assertEqual(result["status"], "pending")
        legacy = await self.client(tool_profile="v0.4-full")
        previous = await legacy.tool("codex_review_request", request_id=req["id"])
        self.assertEqual(previous["status"], "pending")
        self.assertEqual(previous["pending_request_id"], result["pending_request_id"])
        await client.tool("codex_respond", pending_request_id=req["id"], response={"decision": "decline"})

    async def test_elicitation_accept_goes_through_human_channel(self):
        client = await self.client(capabilities={"elicitation": {"form": {}}})
        task = await self.task(client, "approval")
        req = (await self.until(client, task["id"]))["pending_requests"][0]
        detail = await client.tool("codex_requests", view="details", pending_request_id=req["id"])
        self.assertTrue(detail["detail_complete"])
        self.assertEqual(json.loads(detail["detail"])["id"], req["id"])
        self.assertTrue(client.server_requests.empty())
        review = asyncio.create_task(client.tool("codex_prompt_human", pending_request_id=req["id"]))
        prompt = await asyncio.wait_for(client.server_requests.get(), 5)
        self.assertEqual(prompt["method"], "elicitation/create")
        self.assertEqual(prompt["params"]["mode"], "form")
        self.assertNotIn("default", prompt["params"]["requestedSchema"]["properties"]["decision"])
        await client.send({"jsonrpc": "2.0", "id": prompt["id"], "result": {"action": "accept", "content": {"decision": "accept"}}})
        answered = await review
        self.assertEqual(answered["status"], "sent")
        self.assertEqual(answered["receipt"]["decision_source"], "host_elicitation")
        self.assertTrue(answered["receipt"]["one_shot"])
        self.assertEqual((await self.until(client, task["id"]))["status"], "completed")

    async def test_file_elicitation_accept_binds_displayed_proposal(self):
        client = await self.client(capabilities={"elicitation": {"form": {}}})
        task = await self.task(client, "file_approval")
        req = (await self.until(client, task["id"]))["pending_requests"][0]
        self.assertEqual(req["kind"], "file_approval")
        review = asyncio.create_task(client.tool("codex_prompt_human", pending_request_id=req["id"]))
        prompt = await asyncio.wait_for(client.server_requests.get(), 5)
        self.assertIn("\ncontent_redacted: false\nredaction_count: 0\n", prompt["params"]["message"])
        displayed = json.loads(prompt["params"]["message"].rsplit("\n", 1)[1])
        self.assertEqual(displayed["proposal_hash"], req["proposal_hash"])
        self.assertGreater(displayed["proposal_revision"], 0)
        await client.send({"jsonrpc": "2.0", "id": prompt["id"], "result": {"action": "accept", "content": {"decision": "accept"}}})
        self.assertEqual((await review)["status"], "sent")
        await self.until(client, task["id"], ("completed",))
        events = await client.tool("codex_events", task_id=task["id"])
        receipt = [e["data"] for e in events["events"] if e["kind"] == "bridge/response_sent"][-1]
        self.assertEqual(receipt["proposal_hash"], req["proposal_hash"])
        self.assertEqual(receipt["item_id"], "patch")

    async def test_broker_review_route_requires_file_proposal_hash(self):
        client = await self.client(tool_profile="v0.4-full")
        task = await self.task(client, "file_approval")
        req = (await self.until(client, task["id"]))["pending_requests"][0]
        answer = {"request_id": req["id"], "response": {"decision": "accept"}, "review_source": "local_terminal"}
        with self.assertRaisesRegex(BridgeError, "displayed request revision"):
            await rpc(self.config, "review", args={**answer, "proposal_hash": req["proposal_hash"]})
        answer["review_revision"] = req["revision"]
        with self.assertRaisesRegex(BridgeError, "stale or unknown"):
            await rpc(self.config, "review", args=answer)
        result = await rpc(self.config, "review", args={**answer, "proposal_hash": req["proposal_hash"]})
        self.assertEqual(result["status"], "sent")
        self.assertEqual((await self.until(client, task["id"], ("completed",)))["status"], "completed")

    async def test_dismissed_elicitation_does_not_approve(self):
        client = await self.client(capabilities={"elicitation": {"form": {}}})
        task = await self.task(client, "approval")
        req = (await self.until(client, task["id"]))["pending_requests"][0]
        legacy = await self.client(tool_profile="v0.4-full", capabilities={"elicitation": {"form": {}}})
        for caller, name, field in ((legacy, "codex_review_request", "request_id"),
                                    (client, "codex_prompt_human", "pending_request_id")):
            review = asyncio.create_task(caller.tool(name, **{field: req["id"]}))
            prompt = await asyncio.wait_for(caller.server_requests.get(), 5)
            await caller.send({"jsonrpc": "2.0", "id": prompt["id"], "result": {"action": "cancel"}})
            self.assertEqual((await review)["status"], "pending")
            self.assertEqual((await client.tool("codex_get", task_id=task["id"]))["status"], "waiting")

    async def test_invalid_arguments_follow_negotiated_revision_without_broker_startup(self):
        for version in ("2025-06-18", "2025-11-25"):
            with self.subTest(version=version):
                client = await self.client(version=version)
                reply = await client.request("tools/call", {"name": "codex_start", "arguments": {
                    "root": "work", "prompt": "hello", "operation_id": "x", "sandbox": "danger-full-access"}})
                if version == "2025-06-18":
                    self.assertEqual(reply["error"]["code"], -32602)
                    detail = reply["error"]["data"]
                else:
                    result = reply["result"]
                    self.assertTrue(result["isError"])
                    detail = result["structuredContent"]
                    self.assertEqual(json.loads(result["content"][0]["text"]), detail)
                self.assertFalse(detail["ok"])
                self.assertEqual(detail["error"]["code"], "invalid_arguments")
                self.assertFalse(self.config.state_dir.exists())

    async def test_extended_native_controls_through_mcp(self):
        legacy = await self.client(tool_profile="v0.4-full")
        task = await self.task(legacy)
        await self.until(legacy, task["id"])
        changed = await legacy.tool("codex_settings", task_id=task["id"], scope="next", approval_mode="approve_for_me", request_id="settings")
        self.assertEqual(changed["approval_mode"], "approve_for_me")
        fork = await legacy.tool("codex_fork", task_id=task["id"], name="MCP fork", request_id="fork")
        self.assertEqual(fork["name"], "MCP fork")
        client = await self.client()
        archived = await legacy.tool("codex_archive", task_id=fork["id"], request_id="archive")
        self.assertEqual(await client.tool("codex_organize", task_id=fork["id"], action="archive", operation_id="archive"), archived)
        restored = await client.tool("codex_organize", task_id=fork["id"], action="restore", operation_id="restore")
        self.assertEqual(await legacy.tool("codex_archive", task_id=fork["id"], action="unarchive", request_id="restore"), restored)
        self.assertIn("rateLimits", await legacy.tool("codex_usage"))
        self.assertIn("rateLimits", await client.tool("codex_status", view="limits"))

    async def test_late_ui_reply_and_malformed_notifications_do_not_break_session(self):
        client = await self.client()
        await client.send({"jsonrpc": "2.0", "id": "review:expired", "result": {"action": "accept", "content": {"decision": "accept"}}})
        await client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": ["invalid"]})
        self.assertEqual((await client.request("ping"))["result"], {})

    async def test_old_client_and_future_handshake_negotiation(self):
        client = await self.client(version="2024-11-05")
        result = await client.request("tools/call", {"name": "codex_projects", "arguments": {}})
        self.assertNotIn("structuredContent", result["result"])
        other = Client(self.config_file)
        self.addAsyncCleanup(other.close)
        reply = await other.start(version="2026-07-28")
        self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")

    async def test_stop_waits_for_the_broker_process_to_exit(self):
        client = await self.client()
        await client.tool("codex_projects")
        await client.close()
        pid = (await rpc(self.config, "ping"))["pid"]
        result = await stop_test_broker(self.config)
        self.assertEqual(result, {"stopped": True, "pid": pid})
        if IS_WINDOWS:
            self.assertFalse(process_running(pid))
        # The state directory can be cleaned up immediately (Windows locks open files).
        (self.config.state_dir / "broker.log").unlink()
        self.assertEqual((await stop_test_broker(self.config))["stopping"], False)

    async def test_sdk_broker_stops_before_its_frontend_and_shared_pid_survives_reconnect(self):
        async def start():
            return (await ensure_broker(self.config))["pid"]

        async with AsyncExitStack() as shared:
            client = await self.client()
            async with managed_test_broker(self.config):
                await client.tool("codex_projects")
                lazy_pid = (await rpc(self.config, "ping"))["pid"]
            self.assertIsNone(client.process.returncode)
            self.assertTrue(broker_lock_free(self.config))
            if IS_WINDOWS:
                self.assertFalse(process_running(lazy_pid))
            await shared.enter_async_context(managed_test_broker(self.config, start=start))
            pid = (await rpc(self.config, "ping"))["pid"]
            await client.close()
            peer = await self.client(tool_profile="core")
            await peer.tool("codex_projects")
            await peer.close()
            self.assertEqual((await rpc(self.config, "ping"))["pid"], pid)
        self.assertTrue(broker_lock_free(self.config))
        if IS_WINDOWS:
            self.assertFalse(process_running(pid))

    async def test_sdk_assertion_failure_cleans_up_while_frontend_is_alive(self):
        client = await self.client()
        with self.assertRaisesRegex(AssertionError, "failed SDK check"):
            async with managed_test_broker(self.config):
                await client.tool("codex_projects")
                raise AssertionError("failed SDK check")
        self.assertIsNone(client.process.returncode)
        self.assertTrue(broker_lock_free(self.config))

    async def test_sdk_stop_failure_and_wrong_pid_are_never_retried_or_hidden(self):
        for outcome, error in ((BrokenPipeError("closed"), BrokenPipeError),
                               ({"stopped": True, "pid": 22}, AssertionError),
                               ({"stopping": False}, AssertionError)):
            with self.subTest(outcome=outcome), patch("tests.helpers.stop_test_broker", side_effect=[outcome]) as stop:
                with self.assertRaises(error):
                    async with managed_test_broker(self.config, start=AsyncMock(return_value=11)):
                        pass
                stop.assert_awaited_once_with(self.config)

    async def test_sdk_cancellation_drains_start_and_stop_before_releasing_ownership(self):
        async def start():
            if phase == "start":
                entered.set()
                await release.wait()
            private_dir(self.config.state_dir)
            events.append("ready")
            return 11

        async def stop(config):
            if phase == "stop":
                entered.set()
                await release.wait()
            events.append("stopped")
            return {"stopped": True, "pid": 11}

        async def check():
            async with AsyncExitStack() as stack:
                await stack.enter_async_context(managed_test_broker(self.config, start=start))
                events.append("entered")

        for phase in ("start", "stop"):
            entered, release, events = asyncio.Event(), asyncio.Event(), []
            with self.subTest(phase=phase), patch("tests.helpers.stop_test_broker", side_effect=stop) as shutdown:
                task = asyncio.create_task(check())
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel(phase)
                await asyncio.sleep(0)
                task.cancel("again")
                release.set()
                with self.assertRaisesRegex(asyncio.CancelledError, phase):
                    await asyncio.wait_for(task, 5)
                shutdown.assert_awaited_once_with(self.config)
                expected = ["ready", "stopped"] if phase == "start" else ["ready", "entered", "stopped"]
                self.assertEqual(events, expected)

    async def test_progress_is_optional_and_poll_cancel_keeps_task(self):
        client = await self.client()
        task = await self.task(client, "hold")
        first = await client.tool("codex_events", task_id=task["id"])
        poll = asyncio.create_task(client.request("tools/call", {"name": "codex_events",
            "arguments": {"task_id": task["id"], "after": first["cursor"], "wait_seconds": 10},
            "_meta": {"progressToken": "progress"}}))
        for _ in range(100):
            if client.notifications:
                break
            await asyncio.sleep(0.01)
        self.assertEqual(client.notifications[-1]["method"], "notifications/progress")
        await client.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": str(client.counter)}})
        poll.cancel()
        await asyncio.gather(poll, return_exceptions=True)
        self.assertEqual((await client.tool("codex_get", task_id=task["id"]))["status"], "running")


if __name__ == "__main__":
    unittest.main()
