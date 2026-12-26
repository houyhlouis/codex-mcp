"""Private local IPC: Unix sockets or Windows named pipes, never TCP."""

import asyncio
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

from .security import BridgeError, exception_code, private_dir, private_file, redact
from .service import Service
from .backend import OptionalCapabilityUnavailable
from .store import Store
from .tools import dispatch, FRAME_LIMIT, IDENTITY_FIELDS, protect_history_ids
from .platforms import (IS_WINDOWS, lock_file, unlock_file, detached_process_options,
                        process_running, unix_peer_uid)
from . import __version__
from .config import ParsedConfig, environment_identity

MAX_FRAME = FRAME_LIMIT
RPC_TIMEOUT = 90
UNIX_WRITE_TIMEOUT = 5  # Seconds to deliver a response to a local reader.
UNIX_CLOSE_TIMEOUT = 1  # Maximum time to flush a closing stream before aborting.


class BrokerReplyTimeout(BridgeError, TimeoutError):
    """A Unix request reached the write step but its reply missed the deadline."""
    code = "native_timeout"


def _request_id_field(method, name):
    if (method == "review" or name in ("codex_respond", "codex_review_request")
            or (method == "mcp_tasks" and name in ("review_begin", "review_answer"))):
        return "pending_request_id"
    return "operation_id"


def identity_mismatch(home_differs=False, *, ids=None, details=None):
    restart = "Stop it with `python server.py stop` (add the same --config option if you use one), then retry"
    if home_differs:
        message = (f"The running broker uses a different Codex home (CODEX_HOME). {restart}. "
                   "Use separate state directories (state_dir) to run different Codex homes at the same time.")
    else:
        message = ("A broker started by a different version or configuration is still running for this "
                   f"state directory. {restart}")
    return BridgeError(message, code="broker_identity_mismatch", ids=ids, details=details)


def check_peer(sock):
    if IS_WINDOWS:
        raise BridgeError("Windows uses identity-checked named pipes")
    uid = unix_peer_uid(sock)
    if uid != os.getuid():
        raise BridgeError("Broker accepts only its owner's local processes")


async def _close_writer(writer, timeout=None):
    try:
        writer.close()
        grace = UNIX_CLOSE_TIMEOUT if timeout is None else min(timeout, UNIX_CLOSE_TIMEOUT)
        async with asyncio.timeout(grace):
            await writer.wait_closed()
    except BaseException as exc:
        if isinstance(exc, (TimeoutError, asyncio.CancelledError)):
            writer.transport.abort()
        # A stream's close future may itself own this exception.
        traceback.clear_frames(exc.__traceback__)
        raise
    finally:
        writer = None


async def _unix_event_poll(service, args, reader):
    """Release this read-only wait when its private, single-request peer leaves."""
    poll = asyncio.create_task(dispatch(service, "codex_events", args))
    peer = asyncio.create_task(reader.read(1))
    try:
        await asyncio.wait((poll, peer), return_when=asyncio.FIRST_COMPLETED)
        if poll.done():
            return poll.result()
        # EOF, a connection error or additional input on a one-request socket.
        # No other client ever reads from this StreamReader.
        raise asyncio.CancelledError
    finally:
        peer.cancel()
        poll.cancel()
        await asyncio.gather(peer, poll, return_exceptions=True)
        peer = poll = reader = None


async def run_broker(config):
    os.umask(0o077)
    private_dir(config.state_dir)
    lock = private_file(config.state_dir / "broker.lock", os.O_CREAT | os.O_RDWR)
    try:
        lock_file(lock)
    except BlockingIOError:
        os.close(lock)
        raise BridgeError("Broker is already running")
    except BaseException:
        os.close(lock)
        raise
    store = None
    try:
        store = Store(config.state_dir)
        service = Service(config, store)
    except BaseException:
        if store is not None:
            store.close()
        release_lock(lock)
        raise
    stopping = asyncio.Event()
    from .protocol_tasks import ProtocolTasks
    protocol_tasks = ProtocolTasks(service)
    clients = set()
    recovery = asyncio.create_task(service.reconcile_startup())

    def tracked(handler):
        async def run(*args, **kwargs):
            current = asyncio.current_task()
            clients.add(current)
            try:
                return await handler(*args, **kwargs)
            finally:
                clients.discard(current)
                current = args = kwargs = None  # A cancelled Task can retain its traceback.
        return run

    async def handle_payload(raw, *, reader=None, cancel_on_disconnect=None):
        request = {}
        try:
            request = json.loads(raw)
            if not isinstance(request, dict) or (request.get("config") != config.fingerprint and request.get("method") not in ("stop", "health")):
                raise identity_mismatch(details={"codex_home_digest": config.codex_home_digest})
            method = request.get("method")
            if stopping.is_set() and method != "stop":
                raise BridgeError("Broker is stopping; reconnect after shutdown completes")
            if method == "ping":
                result = {"pid": os.getpid(), "config": config.fingerprint}
            elif method == "health":
                result = health_snapshot(config, service)
            elif method == "mcp_tasks":
                result = await protocol_tasks.handle(request.get("name"), request.get("args", {}))
            elif method == "stop":
                # The caller uses the PID to wait for the process to exit;
                # Windows keeps broker.log locked until then.
                result = {"stopping": True, "pid": os.getpid()}
                stopping.set()
            elif method == "review":
                # The local CLI and MCP elicitation adapter use this route after
                # human interaction. This is not a security boundary against the
                # same OS account, which already controls all of these processes.
                args = request.get("args")
                if not isinstance(args, dict) or "review_revision" not in args:
                    raise BridgeError("Review requires the displayed request revision", code="stale_request")
                result = await dispatch(service, "codex_respond", args, human=True)
            elif method == "v04_subagents" and request.get("name") == "codex_subagents":
                result = await dispatch(service, "codex_subagents", request.get("args", {}), child_snapshots=True)
            elif method == "v04_plans" and request.get("name") == "codex_plans":
                result = await dispatch(service, "codex_plans", request.get("args", {}), legacy_plan=True)
            elif method == "native_discovery" and request.get("name") == "codex_sessions":
                result = await dispatch(service, "codex_sessions", request.get("args", {}), native_discovery=True)
            elif method == "tool":
                name, args = request["name"], request.get("args", {})
                polling = name == "codex_events" and isinstance(args, dict) and args.get("wait_seconds")
                if polling and cancel_on_disconnect is not None:
                    cancel_on_disconnect.set()
                if polling and reader is not None:
                    result = await _unix_event_poll(service, args, reader)
                else:
                    result = await dispatch(service, name, args)
            else:
                raise BridgeError("Unknown broker operation")
            response = {"result": redact(result)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            response = {"error": redact(str(exc))[:16384]}
            error = exc if isinstance(exc, BridgeError) else BridgeError(str(exc), code=exception_code(exc))
            args = request.get("args") if isinstance(request, dict) else None
            if isinstance(args, dict):
                for key in (*IDENTITY_FIELDS, "operation_id", "pending_request_id"):
                    if args.get(key):
                        error.ids.setdefault(key, args[key])
                if args.get("request_id"):
                    field = _request_id_field(request.get("method"), request.get("name"))
                    error.ids.setdefault(field, args["request_id"])
                if request.get("method") == "tool":
                    protect_history_ids(request.get("name"), error.ids)
            response["error_data"] = error.as_dict()
            error = None  # BridgeError may carry this request's traceback.
        encoded = json.dumps(response, ensure_ascii=False).encode("utf-8")
        if len(encoded) + 1 > MAX_FRAME:
            error = BridgeError("Result exceeds the transport frame limit; request a smaller page", code="result_too_large")
            return json.dumps({"error": str(error), "error_data": error.as_dict()}).encode("utf-8")
        return encoded

    async def handle(reader, writer):
        try:
            check_peer(writer.get_extra_info("socket"))
            # An accept already queued when the listener closed may start late.
            if stopping.is_set():
                return
            raw = await asyncio.wait_for(reader.readline(), 10)
            result = await handle_payload(raw, reader=reader)
            async with asyncio.timeout(UNIX_WRITE_TIMEOUT):
                writer.write(result + b"\n")
                await writer.drain()
        except (BridgeError, OSError, TimeoutError, ValueError) as exc:
            # Rejected peers, oversized frames and vanished clients only end
            # this connection; they must not log unhandled-task tracebacks.
            if isinstance(exc, TimeoutError):
                writer.transport.abort()
            traceback.clear_frames(exc.__traceback__)
        finally:
            try:
                try:
                    await _close_writer(writer)
                except OSError:
                    pass
            finally:
                reader = writer = None

    server = None
    try:
        if IS_WINDOWS:
            from .windows import PipeServer
            server = PipeServer(config.endpoint, tracked(handle_payload), MAX_FRAME)
            server.pass_disconnect_event = True
            server.start()
        else:
            if config.socket.exists() or config.socket.is_symlink():
                info = config.socket.lstat()
                if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                    raise BridgeError("Refusing to remove an unexpected broker socket path")
                config.socket.unlink()
            server = await asyncio.start_unix_server(tracked(handle), config.endpoint, limit=MAX_FRAME)
            os.chmod(config.socket, 0o600)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            if IS_WINDOWS:
                signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stopping.set))
            else:
                loop.add_signal_handler(sig, stopping.set)
        await stopping.wait()
    finally:
        if server:
            server.close()
        recovery.cancel()
        await asyncio.gather(recovery, return_exceptions=True)
        await service.close()
        for client in list(clients):
            client.cancel()
        await asyncio.gather(*clients, return_exceptions=True)
        if server:
            await server.wait_closed()
        store.close()
        if server and not IS_WINDOWS:
            config.socket.unlink(missing_ok=True)
        release_lock(lock)


async def rpc(config, method, *, name=None, args=None, timeout=RPC_TIMEOUT):
    if isinstance(config, ParsedConfig):
        config = config.runtime
    if not IS_WINDOWS:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (RPC_TIMEOUT if timeout is None else timeout)
    private_dir(config.state_dir)
    identities = {k: v for k, v in (args or {}).items() if k in (*IDENTITY_FIELDS, "operation_id", "pending_request_id")}
    if (args or {}).get("request_id"):
        identities[_request_id_field(method, name)] = args["request_id"]
    if method == "tool":
        protect_history_ids(name, identities)
    payload = json.dumps({"config": config.fingerprint, "method": method, "name": name,
                          "args": args or {}}, ensure_ascii=False).encode("utf-8")
    if IS_WINDOWS:
        from .windows import exchange
        try:
            response = json.loads(await exchange(config.endpoint, payload, MAX_FRAME, timeout))
        except BridgeError as exc:
            raise BridgeError(str(exc), code="transport_unavailable", ids=identities) from exc
        if "error" in response:
            raise rpc_error(config, response, identities)
        return response["result"]
    info = config.socket.lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise BridgeError("Broker socket is not private or user-owned")
    payload += b"\n"
    writer = None
    write_started = False
    try:
        async with asyncio.timeout_at(deadline):
            if loop.time() >= deadline:
                raise TimeoutError
            reader, writer = await asyncio.open_unix_connection(str(config.socket), limit=MAX_FRAME)
            check_peer(writer.get_extra_info("socket"))
            # Peer checks and ready streams need never yield to the deadline.
            if loop.time() >= deadline:
                raise TimeoutError
            write_started = True
            writer.write(payload)
            await writer.drain()
            line = await reader.readline()
            if loop.time() >= deadline:
                raise TimeoutError
        if not line.endswith(b"\n"):
            raise BridgeError("Broker disconnected; reconnect and inspect task state before retrying", code="transport_unavailable", ids=identities)
        response = json.loads(line)
        if "error" in response:
            raise rpc_error(config, response, identities)
        return response["result"]
    except BaseException as exc:
        traceback.clear_frames(exc.__traceback__)
        if writer is not None and isinstance(exc, (TimeoutError, asyncio.CancelledError)):
            writer.transport.abort()
            writer = None
        if isinstance(exc, TimeoutError):
            if write_started:
                raise BrokerReplyTimeout("Timed out waiting for the broker reply. Inspect task state before retrying.",
                                         ids=identities) from exc
            raise BridgeError("Broker request timed out before it was sent", code="transport_unavailable",
                              retryable=True, uncertain=False, ids=identities,
                              next_steps=["Reconnect and retry the same request"]) from exc
        raise
    finally:
        try:
            if writer is not None:
                await _close_writer(writer, deadline - loop.time())
        except TimeoutError:
            pass  # Aborting a stalled close preserves the reply or the original error.
        finally:
            reader = writer = None


def health_snapshot(config, service):
    backend = service.backend
    return {"pid": os.getpid(), "bridge_version": __version__, "schema_version": service.store.schema_version,
            "fingerprint": config.fingerprint, "fingerprint_inputs": config.fingerprint_inputs,
            "environment_identity": environment_identity(config.codex_home), "backend_alive": backend.alive,
            "backend_generation": backend.generation,
            "compatibility": dict(backend.compatibility) if backend.version else None}


class HealthUnavailable(BridgeError):
    def __init__(self, code):
        super().__init__(code, code=code)


async def read_health(config, timeout=2):
    """Read-only health request; no directory creation or broker/native startup."""
    payload = json.dumps({"config": config.fingerprint, "method": "health"}).encode()
    return await _read_diagnostic(config, payload, timeout)


async def read_status(config, timeout=40):
    """Existing status tool over verified IPC, without repairing state permissions."""
    payload = json.dumps({"config": config.fingerprint, "method": "tool", "name": "codex_status", "args": {}}).encode()
    return await _read_diagnostic(config, payload, timeout)


async def _read_diagnostic(config, payload, timeout):
    if IS_WINDOWS:
        from .windows import exchange
        raw = await exchange(config.endpoint, payload, 1024 * 1024, timeout)
    else:
        info = config.socket.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise BridgeError("Broker socket is not private or user-owned")
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(config.endpoint, limit=1024 * 1024), timeout)
        try:
            check_peer(writer.get_extra_info("socket"))
            writer.write(payload + b"\n")
            await asyncio.wait_for(writer.drain(), timeout)
            raw = await asyncio.wait_for(reader.readline(), timeout)
        except BaseException as exc:
            traceback.clear_frames(exc.__traceback__)
            raise
        finally:
            try:
                await _close_writer(writer, timeout)
            finally:
                reader = writer = None
    response = json.loads(raw)
    if not isinstance(response, dict):
        raise BridgeError("Broker health returned an invalid response")
    if "error" in response:
        if response_error(response).code == "broker_identity_mismatch":
            raise HealthUnavailable("broker_identity_mismatch")
        raise HealthUnavailable("broker_identity_unchecked")
    if not isinstance(response.get("result"), dict):
        raise BridgeError("Broker health returned an invalid response")
    return response["result"]


def response_error(response):
    data = response.get("error_data")
    if data is None and isinstance(response.get("error"), dict):
        data = response["error"]
    if (isinstance(data, dict) and data.get("code") == OptionalCapabilityUnavailable.code
            and isinstance(data.get("method"), str)
            and isinstance(data.get("codex_version"), (str, type(None)))):
        return OptionalCapabilityUnavailable.from_dict(data)
    if isinstance(data, dict) and data.get("code") in BridgeError.CODES and {"message", "retryable", "uncertain", "next_steps"} <= data.keys():
        return BridgeError.from_dict(data)
    message = data.get("message", response.get("error")) if isinstance(data, dict) else response.get("error")
    code = data.get("code") if isinstance(data, dict) else None
    # Only legacy uncoded replies need text recognition. A structured code
    # always takes precedence over broker-supplied prose.
    legacy_identity = data is None and isinstance(message, str) and message.startswith((
        "Configuration differs", "A broker started by a different version or configuration"))
    if code in ("broker_identity_mismatch", "config_mismatch") or legacy_identity:
        return BridgeError(str(message), code="broker_identity_mismatch")
    return BridgeError(str(message))


def rpc_error(config, response, identities):
    error = response_error(response)
    if error.code == "broker_identity_mismatch":
        digest = error.details.get("codex_home_digest")
        return identity_mismatch(isinstance(digest, str) and digest != config.codex_home_digest, ids=identities)
    return error


def release_lock(fd):
    try:
        unlock_file(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def broker_lock_free(config):
    """True when no broker holds the state directory's lock."""
    try:
        fd = private_file(config.state_dir / "broker.lock", os.O_RDWR)
    except (FileNotFoundError, BridgeError):
        return True
    try:
        try:
            lock_file(fd)
        except (BlockingIOError, PermissionError):
            return False
        unlock_file(fd)
        return True
    finally:
        os.close(fd)


async def stop_broker(config, timeout=15):
    """Stop the broker and wait until it has actually shut down.

    The broker releases its lock at the end of shutdown, but the process can
    live a little longer. On Windows its open files (for example broker.log)
    cannot be deleted or replaced until it exits, so wait for the process too.
    """
    try:
        result = await rpc(config, "stop")
    except (FileNotFoundError, ConnectionRefusedError):
        return {"stopping": False, "message": "Broker is not running"}
    pid = result.get("pid")
    deadline = time.monotonic() + timeout
    while not broker_lock_free(config) or (IS_WINDOWS and pid and process_running(pid)):
        if time.monotonic() >= deadline:
            raise BridgeError("Broker accepted the stop request but is still shutting down; try again shortly")
        await asyncio.sleep(0.05)
    return {"stopped": True, "pid": pid}


async def ping_existing(config):
    return await rpc(config, "ping", timeout=2)


def _launch_broker(command, **options):
    """Own the child's exit status without keeping the launcher alive."""
    launched = threading.Event()
    child = None

    def reap():
        launched.wait()
        if child is not None:
            child.wait()

    # Reserve the waiter before spawning. Even cancellation during readiness
    # or a stop requested by a different client must leave one owner.
    try:
        threading.Thread(target=reap, daemon=True, name="mcp-broker-reaper").start()
    except RuntimeError as exc:
        raise BridgeError("Cannot start the broker monitor", code="transport_unavailable",
                          retryable=True, uncertain=False) from exc
    else:
        child = subprocess.Popen(command, **options)
        return child
    finally:
        launched.set()


async def ensure_broker(config):
    if isinstance(config, ParsedConfig):
        config = config.runtime
    private_dir(config.state_dir)
    try:
        return await ping_existing(config)
    except (FileNotFoundError, ConnectionRefusedError):
        pass
    # A separate startup lock avoids two clients spawning competing daemons.
    fd = private_file(config.state_dir / "startup.lock", os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        deadline = time.monotonic() + 15
        while True:
            try:
                lock_file(fd)
                locked = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BridgeError("Timed out waiting for broker startup", code="transport_unavailable",
                                      retryable=True, uncertain=False, next_steps=["Reconnect and retry the same request"])
                await asyncio.sleep(0.1)
        try:
            return await ping_existing(config)
        except (FileNotFoundError, ConnectionRefusedError):
            pass
        log = private_file(config.state_dir / "broker.log", os.O_CREAT | os.O_WRONLY | os.O_APPEND)
        try:
            command = [sys.executable, "-m", "codex_local_mcp"]
            if config.path:
                command.extend(["--config", str(config.path)])
            command.append("broker")
            child = _launch_broker(command,
                cwd=str(Path(__file__).resolve().parent.parent),
                env=config.subprocess_environment(),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                close_fds=True, **detached_process_options())
        finally:
            os.close(log)
        while time.monotonic() < deadline:
            try:
                return await rpc(config, "ping", timeout=2)
            except (FileNotFoundError, ConnectionRefusedError):
                if child.poll() is not None:
                    raise BridgeError("Broker failed to start; inspect the private broker.log")
                await asyncio.sleep(0.1)
        raise BridgeError("Broker did not become ready; inspect the private broker.log", code="transport_unavailable",
                          retryable=True, uncertain=False, next_steps=["Reconnect and retry the same request"])
    finally:
        if locked:
            release_lock(fd)
        else:
            os.close(fd)
