"""Real OS pipe shutdown, and frontend loss during a broker-owned operation."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import signal
import socket
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from codex_local_mcp import broker, mcp, windows
from codex_local_mcp.config import load_config
from tests.helpers import FaultGate, install_fake_codex, read_fake_history, temp_root, thread_wakeups, write_config
from tests.test_frontend_limits import ANSWER, call, request, session

REPO = Path(__file__).resolve().parents[1]

# stderr is the independent synchronization channel. The parent does not need
# to consume even one byte of the blocked stdout pipe to observe progress.
PIPE_CHILD = r"""
import asyncio, json, os, threading
from codex_local_mcp import mcp, mcp_output

progress = mcp_output.StdioOutput._progress
def observe(self):
    progress(self)
    if threading.current_thread().name == "mcp-stdout" and not hasattr(self, "reported"):
        self.reported = True
        os.write(2, b"first write\n")
mcp_output.StdioOutput._progress = observe

class Server(mcp.MCP):
    async def handle(self, message):
        if message["id"] == "large":
            await self.result("large", {"data": "x" * (7 * 1024 * 1024)})
        else:
            os.write(2, b"control scheduled\n")
            await self.result(message["id"], {})

async def main():
    server = Server(None)
    await server.run()
    assert not server.requests and not server.pending_ui
    assert asyncio.all_tasks() == {asyncio.current_task()}
    assert not [t.name for t in threading.enumerate() if t.name.startswith("mcp-")]
    os.write(2, b"closed\n")

asyncio.run(main())
"""


class PipeProcessTest(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, ending, *, sockets=False):
        reader = writer = process = None
        socket_fds = []
        try:
            if sockets:
                source, sink = socket.socketpair()
                reader, writer = socket.socketpair()
                source.setblocking(False)
                socket_fds = [source, sink, reader, writer]
            elif ending != "resume":
                reader, writer = os.pipe()
            process = await asyncio.create_subprocess_exec(sys.executable, "-Werror", "-c", PIPE_CHILD, cwd=REPO,
                stdin=sink if sockets else asyncio.subprocess.PIPE,
                stdout=writer if writer is not None else asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, limit=8192)
            if sockets:
                sink.close()
                writer.close()
            elif writer is not None:
                os.close(writer)
                writer = None
            async def send(message):
                data = json.dumps(message).encode() + b"\n"
                if sockets:
                    await asyncio.get_running_loop().sock_sendall(source, data)
                else:
                    process.stdin.write(data)
                    await process.stdin.drain()
            await send(request("large", "ping"))
            self.assertEqual((await process.stderr.readline()).strip(), b"first write")
            await send(call("stop", "codex_interrupt"))
            self.assertEqual((await process.stderr.readline()).strip(), b"control scheduled")
            if ending == "resume":
                # Reading resumes after the control is scheduled. The first
                # frame far exceeds both the pipe and StreamReader capacities.
                data = "x" * (7 * 1024 * 1024)
                expected = {"jsonrpc": "2.0", "id": "large", "result": {"data": data}}
                frame = await process.stdout.readexactly(len(json.dumps(expected)) + 1)
                self.assertEqual(json.loads(frame), expected)
                self.assertEqual(json.loads(await process.stdout.readline())["id"], "stop")
            if ending in ("eof", "resume"):
                (source if sockets else process.stdin).close()
            elif ending == "broken":
                if sockets:
                    reader.close()
                else:
                    os.close(reader)
                reader = None
            # For "idle" leave both ends open and never read the output.
            code = await process.wait()
            diagnostic = await process.stderr.read()
            self.assertEqual(code, 0, diagnostic)
            self.assertEqual(diagnostic.strip(), b"closed")
        finally:
            for sock in socket_fds:
                sock.close()
            for fd in (reader, writer):
                if isinstance(fd, int):
                    os.close(fd)
            if process is not None and process.returncode is None:
                process.kill()
                await asyncio.wait_for(process.wait(), 5)

    async def test_stalled_or_disconnected_reader_does_not_strand_process_or_workers(self):
        for ending in ("resume", "eof", "broken", "idle"):
            with self.subTest(ending=ending):
                async with asyncio.timeout(15):
                    await self.exercise(ending)

    @unittest.skipUnless(os.name == "posix", "POSIX socketpair file descriptors")
    async def test_socketpair_stdio_disconnect_and_stalled_eof(self):
        for ending in ("eof", "broken"):
            with self.subTest(ending=ending):
                async with asyncio.timeout(15):
                    await self.exercise(ending, sockets=True)


@asynccontextmanager
async def local_broker(config):
    """Run real IPC and fake Codex, with explicit listener-ready notification."""
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    def register(sig, callback):
        if sig == signal.SIGTERM:
            ready.set_result(callback)
    if broker.IS_WINDOWS:
        hooks = SimpleNamespace(SIGINT=signal.SIGINT, SIGTERM=signal.SIGTERM, signal=register)
        signals = patch.object(broker, "signal", hooks)
    else:
        signals = patch.object(loop, "add_signal_handler", register)
    services = []
    service_type = broker.Service
    def create(*args):
        service = service_type(*args)
        services.append(service)
        return service
    with signals, patch.object(broker, "Service", create):
        running = asyncio.create_task(broker.run_broker(config))
        try:
            done, _ = await asyncio.wait((running, ready), return_when=asyncio.FIRST_COMPLETED)
            if running in done:
                await running
                raise AssertionError("Broker exited before readiness")
            yield services[0]
        finally:
            if ready.done():
                ready.result()()
                await asyncio.wait_for(running, 15)
            else:
                running.cancel()
                await asyncio.gather(running, return_exceptions=True)


class FrontendBrokerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        base = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="stdio-", dir=temp_root()))).resolve()
        self.project = base / "project"
        self.project.mkdir()
        path = base / "config.toml"
        write_config(path, base / "state", install_fake_codex(base))
        self.config = load_config(str(path))

    async def test_windows_worker_passes_disconnect_flag_only_marked_for_read_only_polls(self):
        # Run the real worker and tracked broker callback on every CI host.
        # Stub only the Win32 endpoints. A peek on any pipe reports disconnect.
        loop = asyncio.get_running_loop()
        peers, replies, peeks, servers = {}, {}, [], []
        cancelled = asyncio.Event()

        class Server(windows.PipeServer):
            def __init__(self, address, handler, maximum):
                self.handler, self.maximum, self.loop = handler, maximum, loop
                self.workers, self.workers_lock = set(), threading.Lock()
                self.cancelled, self.write_timeout = threading.Event(), 5
                servers.append(self)

            def start(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        def read(handle, maximum, *args):
            return b"ACK" if maximum == 16 else peers[handle.raw]
        def write(handle, payload, *args):
            replies[handle.raw] = json.loads(payload)
        def peek(raw, *args):
            peeks.append(raw)
            return False
        api = SimpleNamespace(kernel=SimpleNamespace(DisconnectNamedPipe=lambda raw: None, PeekNamedPipe=peek))
        real_api = windows.api
        def worker_api():
            return api if threading.current_thread().name == "fixture-pipe" else real_api()
        async def dispatch(service, name, args, **kwargs):
            if name == "codex_respond":
                self.assertTrue(kwargs["human"])
                self.assertEqual(args["review_revision"], 7)
            if name == "codex_events" and args["wait_seconds"]:
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return {"method": name}
        async def invoke(key, method, name=None, wait=0):
            server, = servers
            args = {"wait_seconds": wait}
            if method == "review":
                args = {"request_id": "R", "review_revision": 7, "review_source": "host_elicitation",
                        "response": {"decision": "decline"}}
            peers[key] = json.dumps({"config": self.config.fingerprint, "method": method, "name": name,
                                     "args": args}).encode()
            pipe = windows.OwnedPipe(key, lambda _: None)
            released = asyncio.Event()
            worker = threading.Thread(target=server.serve, name="fixture-pipe",
                args=(pipe, lambda: loop.call_soon_threadsafe(released.set)), daemon=True)
            server.workers.add(worker)
            worker.start()
            await released.wait()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertTrue(pipe.closed)

        with (thread_wakeups(), patch.object(broker, "IS_WINDOWS", True), patch.object(windows, "PipeServer", Server),
              patch.object(windows, "read_line", read), patch.object(windows, "write_line", write),
              patch.object(windows, "api", worker_api), patch.object(broker, "dispatch", dispatch)):
            async with asyncio.timeout(10), local_broker(self.config):
                await invoke(1, "ping")
                await invoke(2, "tool", "codex_start", 25)
                await invoke(3, "review")
                await invoke(4, "tool", "codex_events")
                await invoke(5, "tool", "codex_events", 25)
                await cancelled.wait()
                await invoke(6, "ping")
            self.assertEqual(peeks, [5])
            self.assertEqual(set(replies), {1, 2, 3, 4, 6})
            self.assertTrue(all("result" in reply for reply in replies.values()))
            self.assertEqual(replies[3]["result"], {"method": "codex_respond"})
            self.assertEqual(replies[1], replies[6])

    async def test_abandoned_polls_release_only_their_connection_and_child_approval_still_runs(self):
        entered, left = asyncio.Queue(), asyncio.Queue()
        release = asyncio.Event()
        dispatch = broker.dispatch
        async def gated(service, name, args, **kwargs):
            if name != "codex_events":
                return await dispatch(service, name, args, **kwargs)
            entered.put_nowait(args["after"])
            try:
                await release.wait()
                return {"cursor": args["after"], "events": []}
            finally:
                left.put_nowait(args["after"])

        with patch.object(broker, "dispatch", gated):
            async with asyncio.timeout(45), local_broker(self.config) as service, session(self.config) as client:
                task = await broker.rpc(self.config, "tool", name="codex_start", args={
                    "workdir": str(self.project), "prompt": "native_children", "operation_id": "parent"})
                async with service.changed:
                    await service.changed.wait_for(lambda: service.requests(task["id"]))
                other = asyncio.create_task(broker.rpc(self.config, "tool", name="codex_events", args={
                    "after": 999, "wait_seconds": 25}))
                try:
                    self.assertEqual(await entered.get(), 999)
                    # More than a full Windows PipeServer worker budget. Each
                    # batch ends by explicit cancellation, never by poll timeout.
                    for batch in range(5):
                        keys = [batch * mcp.ORDINARY_REQUESTS + i for i in range(mcp.ORDINARY_REQUESTS)]
                        for key in keys:
                            await client.send(call(key, "codex_events", after=key, wait_seconds=25))
                        self.assertCountEqual([await entered.get() for _ in keys], keys)
                        if batch == 4:
                            await self.approve_child(client, service, task)
                        polls = [client.host.requests[key] for key in keys]
                        for key in keys:
                            await client.cancel(key)
                        self.assertCountEqual([await left.get() for _ in keys], keys)
                        await asyncio.gather(*polls, return_exceptions=True)
                        self.assertFalse(other.done())
                finally:
                    release.set()
                    reply = await other
                self.assertEqual(reply["cursor"], 999)
                self.assertEqual(await left.get(), 999)

    async def approve_child(self, client, service, parent):
        await client.send(call("inbox", "codex_requests", task_id=parent["id"]))
        pending, = (await client.stream.read())["result"]["structuredContent"]["requests"]
        self.assertNotEqual(pending["task_id"], parent["id"])
        child = service.task(pending["task_id"])
        self.assertEqual(pending["detail_tool"], "codex_requests")
        self.assertEqual(pending["detail_arguments"], {"view": "details", "pending_request_id": pending["id"]})
        await client.send(call("read", pending["detail_tool"], **pending["detail_arguments"]))
        detail = (await client.stream.read())["result"]["structuredContent"]
        self.assertEqual((detail["pending_request_id"], detail["detail_offset"]), (pending["id"], 0))
        self.assertFalse(client.host.pending_ui)
        await client.send(call("review", "codex_prompt_human", pending_request_id=pending["id"]))
        prompt = await client.stream.read()
        self.assertEqual(prompt["method"], "elicitation/create")
        client.stream.hold("flush")
        await client.send(request("busy", "ping"))
        await client.stream.entered.wait()
        answer = {"jsonrpc": "2.0", "id": prompt["id"], "result": ANSWER}
        await client.send(answer)
        await client.send(answer)
        async with service.changed:
            await service.changed.wait_for(lambda: service.task(parent["id"])["status"] == "completed")
        client.stream.release.set()
        self.assertEqual((await client.stream.read())["error"]["code"], mcp.OVERLOAD)
        result = (await client.stream.read())["result"]["structuredContent"]
        self.assertEqual(result["status"], "sent")
        turns = read_fake_history(self.config.state_dir)[child["thread_id"]]["turns"]
        self.assertEqual([t["fixture_response"] for t in turns], [{"decision": "accept"}])
        self.assertFalse(service.requests(parent["id"]))

    async def test_disconnect_after_admission_preserves_one_durable_result_for_explicit_retry(self):
        accepted = FaultGate("broker admitted keyed start")
        done, executions = asyncio.Event(), []
        run = broker.Service._run_operation
        async def observed(service, key, *args, **kwargs):
            await accepted.hit()
            result = await run(service, key, *args, **kwargs)
            row = service.store.db.execute("SELECT state, result FROM operations WHERE id=?", (key,)).fetchone()
            executions.append((key, row["state"], json.loads(row["result"])))
            done.set()
            return result
        message = call("start", "codex_start", workdir=str(self.project), prompt="hold", operation_id="key")
        with patch.object(broker.Service, "_run_operation", observed):
            async with asyncio.timeout(35), local_broker(self.config):
                try:
                    async with session(self.config) as first:
                        await first.send(message)
                        await accepted.wait()
                        first.stream.hold("write", BrokenPipeError())
                        await first.send(request("ping", "ping"))
                        await first.stream.entered.wait()
                        first.stream.release.set()
                        await first.run
                        self.assertTrue(first.stream.frames.empty())
                finally:
                    accepted.release.set()
                await done.wait()
                async with session(self.config) as second:
                    await second.send(message)
                    retry = (await second.stream.read())["result"]["structuredContent"]
                self.assertEqual(len(executions), 1)
                key, state, saved = executions[0]
                self.assertEqual((key, state), ("key", "done"))
                self.assertEqual(retry, {**saved, "operation_id": "key", "request_id_kind": "operation",
                                         "result_version": 1, "ok": True})
                history = read_fake_history(self.config.state_dir)
                self.assertEqual(list(history), [retry["thread_id"]])
                self.assertEqual([turn["id"] for turn in history[retry["thread_id"]]["turns"]], [retry["turn_id"]])
