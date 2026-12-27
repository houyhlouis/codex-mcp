"""Unix request deadlines, bounded response delivery and ambiguous acknowledgements."""

import asyncio
import json
import os
import signal
import socket
import stat
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp import broker, mcp
from codex_local_mcp.config import load_config
from codex_local_mcp.platforms import IS_WINDOWS
from codex_local_mcp.security import BridgeError
from tests.helpers import FaultGate, install_fake_codex, read_fake_history, temp_root, write_config
from tests.test_native_deadlines import rpc_clock


async def settled(task, seconds=4):
    # A watchdog timeout must never satisfy an assertion about an RPC timeout.
    done, _ = await asyncio.wait([task], timeout=seconds)
    if not done:
        raise AssertionError("Broker task did not finish before the test watchdog")
    return task.result()


class MockDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        uid = getattr(os, "getuid", lambda: 0)()
        path = Mock()
        path.lstat.return_value = SimpleNamespace(st_mode=stat.S_IFSOCK | 0o600, st_uid=uid)
        self.config = SimpleNamespace(socket=path, state_dir=Path("fixture"), fingerprint="fixture")
        self.reader = Mock(spec=asyncio.StreamReader)
        self.reader.readline.return_value = b'{"result":{"ok":true}}\n'
        self.writer = Mock(spec=asyncio.StreamWriter)
        self.writer.transport = Mock(spec=asyncio.WriteTransport)
        self.connect = AsyncMock(return_value=(self.reader, self.writer))
        self.enterContext(patch.object(broker, "IS_WINDOWS", False))
        self.private_dir = self.enterContext(patch.object(broker, "private_dir"))
        self.enterContext(patch.object(broker.os, "getuid", return_value=uid, create=True))
        self.peer = self.enterContext(patch.object(broker, "check_peer"))
        self.enterContext(patch.object(asyncio, "open_unix_connection", self.connect, create=True))

    def stall(self, method):
        gate = FaultGate("broker I/O")
        async def wait(*args, **kwargs):
            await gate.hit()
        method.side_effect = wait
        self.addCleanup(gate.release.set)
        return gate

    async def test_connect_timeout_sends_nothing_and_preserves_review_identity(self):
        gate = self.stall(self.connect)
        with rpc_clock() as advance:
            task = asyncio.create_task(broker.rpc(self.config, "review", args={"request_id": "pending"}, timeout=30))
            await gate.wait()
            advance(31)
            with self.assertRaises(BridgeError) as caught:
                await settled(task)
        error = caught.exception
        self.assertEqual((error.code, error.retryable, error.uncertain), ("transport_unavailable", True, False))
        self.assertEqual(error.ids, {"pending_request_id": "pending"})
        self.assertEqual(error.next_steps, ["Reconnect and retry the same request"])
        self.writer.write.assert_not_called()

    async def test_expired_default_deadline_skips_connect(self):
        with rpc_clock() as advance:
            self.private_dir.side_effect = lambda path: advance(broker.RPC_TIMEOUT + 1)
            with self.assertRaises(BridgeError) as caught:
                await broker.rpc(self.config, "ping", timeout=None)
        self.assertEqual(caught.exception.code, "transport_unavailable")
        self.assertFalse(caught.exception.uncertain)
        self.connect.assert_not_awaited()

    async def test_peer_check_exhausts_deadline_before_write(self):
        with rpc_clock() as advance:
            self.peer.side_effect = lambda sock: advance(31)
            with self.assertRaises(BridgeError) as caught:
                await broker.rpc(self.config, "tool", name="codex_start", args={"operation_id": "start"}, timeout=30)
        error = caught.exception
        self.assertEqual((error.code, error.retryable, error.uncertain), ("transport_unavailable", True, False))
        self.assertEqual(error.ids, {"operation_id": "start"})
        self.writer.write.assert_not_called()
        self.writer.transport.abort.assert_called_once_with()

    async def test_missing_broker_connect_errors_propagate(self):
        for kind in (FileNotFoundError, ConnectionRefusedError):
            with self.subTest(kind=kind):
                self.connect.side_effect = kind()
                with self.assertRaises(kind):
                    await broker.rpc(self.config, "ping")
        self.writer.write.assert_not_called()

    async def test_drain_timeout_preserves_ambiguous_mutation(self):
        gate = self.stall(self.writer.drain)
        self.stall(self.writer.wait_closed)
        args = {"request_id": "send", "task_id": "task"}
        with rpc_clock() as advance:
            task = asyncio.create_task(broker.rpc(self.config, "tool", name="codex_send", args=args, timeout=30))
            await gate.wait()
            advance(31)
            with self.assertRaises(TimeoutError) as caught:
                await settled(task)
        error = mcp.tool_failure(caught.exception, "codex_send", args)["error"]
        self.assertEqual((error["code"], error["retryable"], error["uncertain"]), ("native_timeout", False, True))
        self.assertEqual(error["ids"], {"operation_id": "send", "task_id": "task"})
        self.writer.transport.abort.assert_called_once_with()

    async def test_read_uses_time_remaining_after_connect_and_drain(self):
        gate = self.stall(self.reader.readline)
        args = {"task_id": "task"}
        with rpc_clock() as advance:
            def connect(*args, **kwargs):
                advance(12)
                return self.reader, self.writer
            self.connect.side_effect = connect
            self.writer.drain.side_effect = lambda: advance(12)
            task = asyncio.create_task(broker.rpc(self.config, "tool", name="codex_get", args=args, timeout=30))
            await gate.wait()
            advance(7)
            with self.assertRaises(TimeoutError) as caught:
                await settled(task)
        error = mcp.tool_failure(caught.exception, "codex_get", args)["error"]
        self.assertEqual((error["code"], error["retryable"], error["uncertain"]), ("native_timeout", True, True))
        self.assertEqual(error["ids"], args)
        self.writer.transport.abort.assert_called_once_with()

    async def test_incomplete_frame_is_an_uncertain_disconnect(self):
        self.reader.readline.return_value = b'{"result":{}}'  # EOF before the delimiter.
        with self.assertRaises(BridgeError) as caught:
            await broker.rpc(self.config, "review", args={"pending_request_id": "pending"})
        error = caught.exception
        self.assertEqual((error.code, error.retryable, error.uncertain), ("transport_unavailable", False, True))
        self.assertEqual(error.ids, {"pending_request_id": "pending"})

    async def test_close_is_bounded_and_keeps_the_complete_reply(self):
        gate = self.stall(self.writer.wait_closed)
        for budget in (0.5, 90):
            with self.subTest(budget=budget), rpc_clock() as advance:
                gate.entered.clear()
                self.writer.transport.abort.reset_mock()
                task = asyncio.create_task(broker.rpc(self.config, "ping", timeout=budget))
                await gate.wait()
                advance(min(budget, broker.UNIX_CLOSE_TIMEOUT) + 0.1)
                self.assertEqual(await settled(task), {"ok": True})
                self.writer.transport.abort.assert_called_once_with()

    async def test_cancellation_aborts_during_io_and_during_close(self):
        close = self.stall(self.writer.wait_closed)
        for phase in ("drain", "close"):
            with self.subTest(phase=phase):
                gate = self.stall(self.writer.drain) if phase == "drain" else close
                task = asyncio.create_task(broker.rpc(self.config, "ping"))
                await gate.wait()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await settled(task, broker.UNIX_CLOSE_TIMEOUT + 3)
                self.writer.transport.abort.assert_called_once_with()
                self.writer.transport.abort.reset_mock()
                self.writer.drain.side_effect = None

    async def test_submitted_human_review_with_lost_reply_reports_uncertainty(self):
        adapter = mcp.MCP(self.config)
        adapter.version, adapter.capabilities = "2025-11-25", {"elicitation": {"form": {}}}
        request = {"id": "pending", "kind": "command_approval", "revision": 7, "params": {}}
        async def answer(message):
            adapter.pending_ui[message["id"]].set_result({"result": {"action": "accept", "content": {"decision": "accept"}}})
        adapter.write = answer
        gate = self.stall(self.reader.readline)
        with patch.object(mcp, "fetch_review_request", AsyncMock(return_value=request)), rpc_clock() as advance:
            task = asyncio.create_task(adapter.review(request["id"]))
            await gate.wait()
            self.writer.write.assert_called_once()
            submitted = json.loads(self.writer.write.call_args.args[0])
            self.assertEqual(submitted["method"], "review")
            self.assertEqual(submitted["args"], {"request_id": request["id"], "review_revision": request["revision"],
                "review_source": "host_elicitation", "response": {"decision": "accept"}})
            advance(91)
            with self.assertRaises(TimeoutError) as caught:
                await settled(task)
        error = mcp.tool_failure(caught.exception, "codex_review_request", {"request_id": request["id"]})["error"]
        self.assertEqual((error["code"], error["retryable"], error["uncertain"]), ("native_timeout", False, True))
        self.assertEqual(error["ids"], {"pending_request_id": request["id"]})


@unittest.skipIf(IS_WINDOWS, "Requires Unix-domain sockets")
class UnixSocketDeadlineTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="ipc-", dir=temp_root()))
        self.base = Path(directory).resolve()
        path = self.base / "config.toml"
        write_config(path, self.base / "state", install_fake_codex(self.base))
        self.config = replace(load_config(str(path)), codex_home=str(self.base / "codex-home"))
        self.config.state_dir.mkdir(mode=0o700)

    async def abort_peer(self, writer):
        writer.transport.abort()
        await writer.wait_closed()

    def observe_backpressure(self):
        # Limit the real kernel send buffer so this exercises drain on Linux and macOS.
        blocked = asyncio.Queue()
        write = asyncio.StreamWriter.write
        def observed(writer, frame):
            if len(frame) < 800_000:
                return write(writer, frame)
            writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 16 * 1024)
            write(writer, frame)
            if writer.transport.get_write_buffer_size() > writer.transport.get_write_buffer_limits()[1]:
                blocked.put_nowait(writer)
        self.enterContext(patch.object(asyncio.StreamWriter, "write", observed))
        return blocked

    async def start_broker(self):
        loop = asyncio.get_running_loop()
        ready = loop.create_future()
        def on_signal(sig, callback):
            if sig == signal.SIGTERM:
                ready.set_result(callback)
        self.enterContext(patch.object(loop, "add_signal_handler", on_signal))
        running = asyncio.create_task(broker.run_broker(self.config))
        async def cleanup():
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        done, _ = await asyncio.wait([running, ready], timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if running in done:
            await running  # Surface startup errors, including a sandbox denying bind().
        self.assertIn(ready, done)
        return running, ready.result()

    async def test_stalled_request_write_times_out_and_cancels(self):
        def stall(reader, writer):
            writer.transport.pause_reading()
            self.addAsyncCleanup(self.abort_peer, writer)
        server = await asyncio.start_unix_server(stall, self.config.endpoint)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        os.chmod(self.config.socket, 0o600)
        blocked = self.observe_backpressure()
        args = {"workdir": str(self.base), "prompt": "Review fixture", "operation_id": "start",
                "output_schema": {"type": "object", "description": "x" * 800_000}}
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                task = asyncio.create_task(broker.rpc(self.config, "tool", name="codex_start", args=args,
                                                      timeout=60 if cancel else 0.5))
                writer = await asyncio.wait_for(blocked.get(), 5)
                if cancel:
                    task.cancel()
                with self.assertRaises(asyncio.CancelledError if cancel else TimeoutError):
                    await settled(task, broker.UNIX_CLOSE_TIMEOUT + 4)
                self.assertEqual(writer.transport.get_write_buffer_size(), 0)
                self.assertTrue(writer.is_closing())

    async def stalled_response(self):
        self.enterContext(patch.object(broker, "health_snapshot", return_value={"data": "x" * 800_000}))
        blocked = self.observe_backpressure()
        _, writer = await asyncio.open_unix_connection(self.config.endpoint)
        self.addAsyncCleanup(self.abort_peer, writer)
        writer.transport.pause_reading()
        writer.write(b'{"method":"health"}\n')
        await writer.drain()
        return await asyncio.wait_for(blocked.get(), 5)

    async def check_shutdown(self, *, signal_stop):
        running, sigterm = await self.start_broker()
        # A write deadline much longer than the watchdog makes tracking observable.
        with patch.object(broker, "UNIX_WRITE_TIMEOUT", 60):
            writer = await self.stalled_response()
            if signal_stop:
                sigterm()
            else:
                result = await broker.rpc(self.config, "stop", timeout=4)
                self.assertEqual(result, {"stopping": True, "pid": os.getpid()})
            await settled(running, broker.UNIX_CLOSE_TIMEOUT + 4)
        self.assertTrue(writer.is_closing())
        self.assertEqual(writer.transport.get_write_buffer_size(), 0)
        self.assertFalse(self.config.socket.exists())
        self.assertTrue(broker.broker_lock_free(self.config))

    async def test_stop_with_nonreading_client(self):
        await self.check_shutdown(signal_stop=False)

    async def test_sigterm_with_nonreading_client(self):
        await self.check_shutdown(signal_stop=True)

    async def test_response_write_deadline_aborts_without_shutdown(self):
        await self.start_broker()
        with rpc_clock() as advance:
            writer = await self.stalled_response()
            advance(broker.UNIX_WRITE_TIMEOUT + 1)
            await asyncio.wait_for(writer.wait_closed(), 4)
        self.assertEqual(writer.transport.get_write_buffer_size(), 0)
        self.assertEqual((await broker.rpc(self.config, "ping"))["pid"], os.getpid())

    async def test_accepted_start_finishes_once_and_retry_returns_stored_result(self):
        await self.start_broker()
        accepted = FaultGate("accepted start")
        completed, executions = asyncio.Event(), []
        run_operation = broker.Service._run_operation
        async def gated(service, key, *args, **kwargs):
            await accepted.hit()
            result = await run_operation(service, key, *args, **kwargs)
            row = service.store.db.execute("SELECT state, result FROM operations WHERE id=?", (key,)).fetchone()
            executions.append((row["state"], json.loads(row["result"])))
            completed.set()
            return result
        self.enterContext(patch.object(broker.Service, "_run_operation", gated))
        self.addCleanup(accepted.release.set)
        project = self.base / "project"
        project.mkdir()
        args = {"workdir": str(project), "prompt": "hold", "operation_id": "start"}
        with rpc_clock() as advance:
            first = asyncio.create_task(broker.rpc(self.config, "tool", name="codex_start", args=args, timeout=30))
            await accepted.wait()
            advance(31)
            with self.assertRaises(TimeoutError):
                await settled(first)
        accepted.release.set()
        await asyncio.wait_for(completed.wait(), 10)
        replay = await broker.rpc(self.config, "tool", name="codex_start", args=args, timeout=10)
        self.assertEqual([state for state, _ in executions], ["done"])
        self.assertEqual(replay, {**executions[0][1], "operation_id": "start", "request_id_kind": "operation",
                                  "result_version": 1, "ok": True})
        history = read_fake_history(self.config.state_dir)
        self.assertEqual(list(history), [replay["thread_id"]])
        self.assertEqual([turn["id"] for turn in history[replay["thread_id"]]["turns"]], [replay["turn_id"]])
