"""Only documented app-server RPCs; Codex owns authentication and execution."""

import asyncio
import json
import os
import time
import traceback
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .security import BridgeError, redact, toolchain_path
from .platforms import IS_WINDOWS, executable_argv, codex_environment
from .contract import (MCP_TOOL_PROGRESS, NATIVE_METHODS, OPTIONAL, OPTIONAL_FIELD_GUIDANCE,
                       OPT_OUT_NOTIFICATIONS, REPLACEABLE_PROGRESS,
                       codex_compatibility, method_unavailable, native_history_request_error, native_reply_error,
                       native_supports, unavailable_parameter)

MAX_FRAME = 16 * 1024 * 1024
NATIVE_RPC_TIMEOUT = 30
EVENT_MAX_COUNT = 1024
EVENT_MAX_BYTES = 4 * 1024 * 1024
EVENT_DISPATCH_BATCH = 16
EVENT_DISPATCH_SECONDS = 0.010
EVENT_GAP_METHOD = "bridge/event_gap"
_TRANSIENT = (*OPT_OUT_NOTIFICATIONS, MCP_TOOL_PROGRESS)


def _native_object(pairs):
    # json.loads normally retains only the last occurrence. Conflicting ids
    # or duplicate result/error fields cannot establish an acknowledgement.
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate native field")
    return value


def _invalid_number(_):
    raise ValueError("non-finite native number")


class EventBudgetExceeded(BridgeError):
    code = "native_protocol_incompatible"


class NativeCompatibilityError(BridgeError):
    code = "native_protocol_incompatible"

    def __init__(self, method, version, reason):
        super().__init__(f"{self.code}: {method or '<invalid method>'} in {version or 'this Codex build'}: {reason}. "
                         "Inspect codex_status and codex_history before resuming", details={"method": method, "codex_version": version})


@dataclass
class QueuedEvent:
    message: dict
    size: int
    queued_at: float
    gap: bool = False


class EventBuffer:
    """Bound queued wire bytes without ever blocking the response reader."""
    def __init__(self, max_count=EVENT_MAX_COUNT, max_bytes=EVENT_MAX_BYTES, *, discard=None, transfer=None):
        if type(max_count) is not int or type(max_bytes) is not int or min(max_count, max_bytes) < 1:
            raise ValueError("Event count and byte budgets must be positive integers")
        self.maxsize, self.max_bytes = max_count, max_bytes
        self._items = deque()
        self._bytes = self.dropped_events = 0
        self._ready = asyncio.Event()
        self._closed = False
        self._discard = discard
        self._transfer = transfer

    def qsize(self):
        return len(self._items)

    @property
    def backlog(self):
        return {"events": self.qsize(), "bytes": self._bytes,
                "oldest_age_seconds": max(0.0, time.monotonic() - self._items[0].queued_at) if self._items else 0.0,
                "dropped_events": self.dropped_events}

    @staticmethod
    def _size(message):
        return len(json.dumps(message, ensure_ascii=False).encode("utf-8")) + 1

    @staticmethod
    def _progress(message):
        params = message.get("params")
        return ("id" not in message and message.get("method") in REPLACEABLE_PROGRESS
                and isinstance(params, dict) and isinstance(params.get("threadId"), str)
                and isinstance(params.get("turnId"), (str, type(None))))

    @staticmethod
    def _context(message):
        params = message["params"]
        return params.get("threadId"), params.get("turnId")

    def _drop_display(self, message):
        if "id" in message or message.get("method") not in _TRANSIENT:
            return False
        self.dropped_events += 1
        if self._discard:
            self._discard(message)
        return True

    def put_nowait(self, message, size=None):
        if self._closed:
            if self._discard:
                self._discard(message)
            raise EventBudgetExceeded("Codex event ingress is closed; event_gap_possible")
        entry = QueuedEvent(message, self._size(message) if size is None else size, time.monotonic())
        if entry.size > self.max_bytes and self._drop_display(message):
            return
        if self.qsize() >= self.maxsize or self._bytes + entry.size > self.max_bytes:
            # Optional display notices have no journal or accounting semantics.
            # Evict those first, without manufacturing an implicit turn or a
            # gap for a possibly unrelated thread named in display metadata.
            kept = deque()
            for candidate in self._items:
                if self._drop_display(candidate.message):
                    self._bytes -= candidate.size
                else:
                    kept.append(candidate)
            self._items = kept
        if self.qsize() < self.maxsize and self._bytes + entry.size <= self.max_bytes:
            self._items.append(entry)
            self._bytes += entry.size
        elif self._drop_display(message):
            return
        else:
            compacted = deque()
            for candidate in (*self._items, entry):
                value = candidate.message
                progress = self._progress(value)
                gap = candidate.gap
                if progress or gap:
                    count = 1 if progress else value["params"]["dropped_events"]
                    if progress:
                        self.dropped_events += 1
                    if (compacted and compacted[-1].gap
                            and self._context(compacted[-1].message) == self._context(value)
                            and (not self._transfer or self._transfer(value, compacted[-1].message))):
                        marker = compacted[-1]
                        marker.message["params"]["dropped_events"] += count
                        marker.size = self._size(marker.message)
                        continue
                    if gap:
                        compacted.append(candidate)
                        continue
                    thread_id, turn_id = self._context(value)
                    marker = {"method": EVENT_GAP_METHOD, "params": {
                        "threadId": thread_id, "turnId": turn_id, "reason": "event_ingress_budget",
                        "dropped_events": count, "event_gap_possible": True}}
                    if self._transfer:
                        self._transfer(value, marker)
                    compacted.append(QueuedEvent(marker, self._size(marker), candidate.queued_at, gap=True))
                else:
                    compacted.append(candidate)
            self._items = compacted
            self._bytes = sum(item.size for item in compacted)
            if self.qsize() > self.maxsize or self._bytes > self.max_bytes:
                self.close()
                raise EventBudgetExceeded("Codex event ingress budget exceeded; event_gap_possible; resume and inspect codex_history")
        self._ready.set()

    async def get(self):
        while not self._items:
            if self._closed:
                return None
            self._ready.clear()
            await self._ready.wait()
        entry = self._items.popleft()
        self._bytes -= entry.size
        return entry.message

    def close(self):
        self._closed = True
        if self._discard:
            for entry in self._items:
                self._discard(entry.message)
        self._items.clear()
        self._bytes = 0
        self._ready.set()


_PROVIDER_ERRORS = {
    "modelProviderNotConfigured": "The saved model provider is no longer configured.",
    "modelProviderMismatch": "This native build requires the saved provider to be the default.",
    "modelProviderPolicyConflict": "Managed Codex requirements block this provider.",
}


class RpcError(BridgeError):
    code = "native_rejected"
    def __init__(self, error, *, message=None, ids=None, next_steps=None):
        # All RPCs, including session writes, can carry these three reviewed
        # structured errors. Never preserve native provider IDs or messages.
        data = error.get("data") if isinstance(error, dict) else None
        kind = data.get("type") if isinstance(data, dict) else None
        self.provider_failure = isinstance(kind, str) and kind in _PROVIDER_ERRORS
        if self.provider_failure:
            message = _PROVIDER_ERRORS[kind]
            error = {"code": error.get("code"), "message": message, "data": {"type": kind}}
            next_steps = ["Restore the saved provider in Codex or ask an administrator to check managed requirements.",
                          "Inspect saved history or interrupt an active turn by its exact ID."]
        self.error = redact(error)
        super().__init__(message or json.dumps(self.error), ids=ids, next_steps=next_steps,
                         details={"native_code": self.error.get("code") if isinstance(self.error, dict) else None})


class OptionalCapabilityUnavailable(RpcError):
    code = "optional_native_capability_unavailable"
    next_step = "Use another supported control, or install a tested Codex version and restart the broker"

    def __init__(self, method, version, error, *, field=None):
        self.method, self.version, self.error = method, version, redact(error)
        subject = method
        if field is not None:
            self.next_step = ("Run doctor --schema, verify the effective configuration and restart the broker "
                              "with a tested build that supports this option. Keep the requested scope")
            subject = f"{method}.{field}"
        BridgeError.__init__(self, f"{self.code}: {subject} is unavailable in {version or 'this Codex build'}. {self.next_step}",
                             details={"field": field} if field else None,
                             next_steps=[self.next_step] if field else None)

    def as_dict(self):
        return {**super().as_dict(), "method": self.method, "codex_version": self.version,
                "next_step": self.next_step}

    @classmethod
    def from_dict(cls, data):
        error = cls(data["method"], data.get("codex_version"), {}, field=data.get("field"))
        error.ids.update(data.get("ids", {}))
        error.retryable = data.get("retryable", error.retryable)
        error.uncertain = data.get("uncertain", error.uncertain)
        error.next_steps = data.get("next_steps", error.next_steps)
        return error


def toml_inline(value):
    if isinstance(value, dict):
        return "{" + ",".join(json.dumps(k) + "=" + toml_inline(v) for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ",".join(toml_inline(v) for v in value) + "]"
    return json.dumps(value)


def profile_config(config):
    # Distinct names avoid inheriting similarly named user profiles.
    suffix = config.fingerprint[:12]
    # Recheck at launch in case an operator path changed since configuration.
    toolchains = {str(toolchain_path(config, p)): "read" for p in config.toolchain_paths}
    profiles = {}
    for mode in ("read", "write"):
        fs = {":minimal": "read", ":workspace_roots": mode,
              # Standalone Codex installs under ~/.codex. Bubblewrap must be
              # able to execute this exact runtime binary, without granting
              # access to the surrounding home/auth/session directories.
              config.codex: "read", str(config.state_dir): "deny"}
        if config.path:
            fs[str(config.path)] = "deny"
        fs.update(toolchains)
        profiles[f"local_mcp_{mode}_{suffix}"] = {"filesystem": fs, "network": {"enabled": False}}
    return profiles


class AppServer:
    def __init__(self, config, on_message, on_exit, *, event_max_count=EVENT_MAX_COUNT, event_max_bytes=EVENT_MAX_BYTES):
        self.config, self.on_message, self.on_exit = config, on_message, on_exit
        self.process = None
        self.pending = {}
        self._requests = {}
        self.next_id = 0
        self.reader_task = self.stderr_task = None
        self.event_task = None
        self.event_max_count, self.event_max_bytes = event_max_count, event_max_bytes
        self.events = EventBuffer(event_max_count, event_max_bytes)
        self._event_in_flight = False
        self.event_failure = None
        self.stderr = deque(maxlen=20)
        self.write_lock = asyncio.Lock()
        self.version = None
        self.compatibility = {"version": None, "status": "unknown", "reason": "Codex version has not been checked"}
        self.unavailable_methods = set()
        self.generation = 0
        self.closed = False

    @property
    def alive(self):
        return self.process is not None and self.process.returncode is None and not self.closed

    def profile(self, access):
        return f"local_mcp_{access}_{self.config.fingerprint[:12]}"

    @property
    def backlog(self):
        return self.events.backlog

    async def start(self):
        env = self.config.subprocess_environment(codex_environment(self.config.codex))
        version = await asyncio.create_subprocess_exec(*executable_argv(self.config.codex), "--version",
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, env=env)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + 10
        try:
            async with asyncio.timeout_at(deadline):
                out, _ = await version.communicate()
                # A ready reply can run before the overdue timeout callback.
                if loop.time() >= deadline:
                    raise TimeoutError
                if version.returncode != 0:
                    # Failed commands can still leave a plausible version on
                    # stdout. Never publish it or start a server on its basis.
                    raise BridgeError("Codex version check failed", code="transport_unavailable", uncertain=False,
                                      next_steps=["Verify that the configured Codex executable can run --version"])
        except BaseException as exc:
            if version.returncode is None:
                try:
                    version.kill()
                except ProcessLookupError:
                    pass  # Exit raced the signal. Still collect the status.
            try:
                async with asyncio.timeout(5):
                    await version.wait()
            except TimeoutError:
                self.stderr.append("Codex version process exit could not be confirmed")
            if isinstance(exc, TimeoutError):
                raise BridgeError("Codex version check timed out", code='native_timeout') from exc
            raise
        self.version = out.decode().strip()
        self.compatibility = codex_compatibility(self.version)
        if self.compatibility["status"] == "unsupported":
            raise BridgeError(self.compatibility["reason"], code='native_protocol_incompatible')
        self.unavailable_methods.clear()
        self.event_failure = None
        overrides = {"permissions": profile_config(self.config),
                     "default_permissions": self.profile("read"),
                     "shell_environment_policy.inherit": "core",
                     "shell_environment_policy.ignore_default_excludes": False}
        # These restrict optional capabilities; existing policies, requirements,
        # rules, hooks and authentication are still loaded and enforced by Codex.
        if not self.config.allow_external_tools:
            overrides.update({"features.apps": False, "features.plugins": False})
        args = [*executable_argv(self.config.codex), "app-server", "--listen", "stdio://"]
        for key, value in overrides.items():
            args.extend(["-c", key + "=" + toml_inline(value)])
        self.closed = False
        self.generation += 1
        self.process = await asyncio.create_subprocess_exec(*args, cwd=self.config.state_dir, env=env,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, limit=MAX_FRAME)
        self.events = EventBuffer(self.event_max_count, self.event_max_bytes,
            discard=getattr(self, "on_discard", None), transfer=getattr(self, "on_transfer", None))
        self.event_task = asyncio.create_task(self._dispatch_events())
        self.reader_task = asyncio.create_task(self._read())
        self.stderr_task = asyncio.create_task(self._stderr())
        try:
            info = {"name": "codex_local_mcp", "title": "Codex Local MCP", "version": __version__}
            capabilities = {"experimentalApi": True}
            option = "capabilities.optOutNotificationMethods"
            if native_supports(self, "initialize", option):
                capabilities["optOutNotificationMethods"] = list(OPT_OUT_NOTIFICATIONS)
            try:
                await self.call("initialize", {"clientInfo": info, "capabilities": capabilities})
            except OptionalCapabilityUnavailable as exc:
                # Only an explicit refusal of this optional handshake field.
                # Never retry a timeout, safety failure or execution request.
                if exc.method != "initialize" or exc.details.get("field") != option or "optOutNotificationMethods" not in capabilities:
                    raise
                field = "initialize." + option
                self.compatibility["optional_field_guidance"][field] = OPTIONAL_FIELD_GUIDANCE[field]
                await self.call("initialize", {"clientInfo": info, "capabilities": {"experimentalApi": True}})
            await self.send({"method": "initialized", "params": {}})
            if IS_WINDOWS:
                effective = await self.call("config/read", {"includeLayers": False})
                mode = (effective.get("config", {}).get("windows") or {}).get("sandbox")
                if mode == "unelevated":
                    step = "Select a working native MXC/elevated sandbox in Codex before using the bridge"
                    raise BridgeError(f"The legacy unelevated Windows sandbox cannot enforce denied reads. {step}",
                                      code="native_protocol_incompatible", uncertain=False, next_steps=[step])
        except Exception as exc:
            await self.close()
            if isinstance(exc, BridgeError) and exc.code == "native_protocol_incompatible":
                raise
            raise BridgeError(f"Codex app-server startup failed: {exc}. " + "\n".join(self.stderr), code='transport_unavailable') from exc

    def _abort_connection(self, process, generation):
        if self.process is process and self.generation == generation and self.alive:
            # Fence queued writers immediately. The reader handles pending calls
            # and on_exit. Waiting for close here could join our own event callback.
            self.closed = True
            if self.reader_task:
                # Start recovery even if a descendant keeps stdout open. Give a
                # newly scheduled reader a chance to install its cleanup first.
                asyncio.get_running_loop().call_soon(self.reader_task.cancel)
            if self.stderr_task:
                self.stderr_task.cancel()
            try:
                process.kill()
            except ProcessLookupError:
                pass

    async def send(self, message, *, before_send=None, deadline=None):
        loop = asyncio.get_running_loop()
        if deadline is None:
            deadline = loop.time() + NATIVE_RPC_TIMEOUT
        if not self.alive:
            raise BridgeError("Codex connection is unavailable", code='transport_unavailable', retryable=True, uncertain=False)
        process, generation = self.process, self.generation
        capture = getattr(self, "write_guard", None)
        guard = capture(message) if capture is not None else None
        write_started = False

        def check_deadline():
            # The guards, an uncontended lock and a ready drain need never yield.
            if loop.time() >= deadline:
                raise TimeoutError

        try:
            async with asyncio.timeout_at(deadline):
                async with self.write_lock:
                    if not self.alive or self.process is not process or self.generation != generation:
                        raise BridgeError("Codex connection changed before native write; resume before retrying",
                                          code='transport_unavailable', retryable=True, uncertain=False)
                    check_deadline()
                    if guard is not None:
                        guard()
                    if before_send is not None:
                        write_started = True
                        before_send()
                    data = (json.dumps(message, ensure_ascii=False) + "\n").encode()
                    check_deadline()
                    write_started = True
                    observer = getattr(self, "on_write", None)
                    if observer is not None:
                        observer(message.get("method"))
                        check_deadline()
                    try:
                        process.stdin.write(data)
                        await process.stdin.drain()
                    except ConnectionError as exc:
                        self._abort_connection(process, generation)
                        raise BridgeError("Codex connection failed during native write", code='transport_unavailable') from exc
                    check_deadline()
                    if not self.alive or self.process is not process or self.generation != generation:
                        raise BridgeError("Codex connection changed during native write", code='transport_unavailable')
        except TimeoutError as exc:
            # asyncio's timeout traceback otherwise retains the failed task.
            traceback.clear_frames(exc.__traceback__)
            if not write_started:
                raise BridgeError("Codex native message timed out before it was sent", code='native_timeout',
                                  retryable=True, uncertain=False,
                                  next_steps=["Refresh task or request state before retrying"]) from exc
            self._abort_connection(process, generation)
            raise BridgeError("Codex native write timed out. The outcome is uncertain.", code='native_timeout') from exc
        except asyncio.CancelledError:
            if write_started:
                self._abort_connection(process, generation)
            raise

    async def call(self, method, params, timeout=None, *, before_send=None):
        reason = native_history_request_error(method, params)
        if reason:
            raise BridgeError(reason, code="invalid_arguments")

        def check_available():
            if future.done():
                raise NativeCompatibilityError(method, self.version, "reply arrived before the request was sent")
            if method in self.unavailable_methods:
                raise OptionalCapabilityUnavailable(method, self.version, {})
            if before_send is not None:
                before_send()
        if method in self.unavailable_methods:
            raise OptionalCapabilityUnavailable(method, self.version, {})
        process, generation = self.process, self.generation
        self.next_id += 1
        request_id = self.next_id
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (NATIVE_RPC_TIMEOUT if timeout is None else timeout)
        future = loop.create_future()
        self.pending[request_id] = future
        self._requests[request_id] = method, params, process, generation
        try:
            await self.send({"id": request_id, "method": method, "params": params}, before_send=check_available, deadline=deadline)
            async with asyncio.timeout_at(deadline):
                result = await future
            if self.closed or self.process is not process or self.generation != generation:
                raise BridgeError("Codex connection changed while awaiting native response; resume before retrying", code='transport_unavailable')
            acknowledge = getattr(self, "on_ack", None)
            if acknowledge is not None:
                acknowledge(method, result)
            # A late success cannot undo an unavailable observation from this
            # connection. Reconnecting resets the capability observations.
            return result
        except RpcError as exc:
            if self.closed or self.process is not process or self.generation != generation:
                raise BridgeError("Codex connection changed while awaiting native response; resume before retrying", code='transport_unavailable') from exc
            exc.method = method
            field = unavailable_parameter(method, params, exc.error)
            if field:
                limitation = OptionalCapabilityUnavailable(method, self.version, exc.error, field=field)
                name = f"{method}.{field}"
                observed = set(self.compatibility.get("unavailable_optional_fields", ()))
                self.compatibility.update(
                    unavailable_optional_fields=sorted(observed | {name}),
                    optional_field_guidance={**self.compatibility.get("optional_field_guidance", {}),
                                             name: limitation.next_step})
                raise limitation from exc
            if NATIVE_METHODS.get(method) == OPTIONAL and method_unavailable(exc.error, method):
                self.unavailable_methods.add(method)
                raise OptionalCapabilityUnavailable(method, self.version, exc.error) from exc
            raise
        except TimeoutError as exc:
            # The frame drained. Retiring its id lets the reader discard a late reply.
            traceback.clear_frames(exc.__traceback__)
            raise BridgeError(f"Codex {method} response timed out; action outcome may be uncertain. Do not blindly retry", code='native_timeout') from exc
        finally:
            self.pending.pop(request_id, None)
            self._requests.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                # Disconnect can cancel the callback waiting on this future.
                error = future.exception()
                if error is not None:
                    # Keep traceback locations, but release those frame locals.
                    traceback.clear_frames(error.__traceback__)
            future = error = None

    async def respond(self, request_id, result=None, error=None, *, before_send=None):
        await self.send({"id": request_id, "error": error} if error else {"id": request_id, "result": result},
                        before_send=before_send)

    async def _stderr(self):
        try:
            while line := await self.process.stderr.readline():
                self.stderr.append(redact(line.decode(errors="replace").strip())[:4000])
        except (ValueError, OSError):
            self.stderr.append("Codex stderr stream was interrupted")

    def _reply(self, message):
        # Only this side's monotonically increasing integer ids are replies.
        # Python dicts otherwise alias True, 1.0 and 1. Invalid identities
        # cannot be safely attributed to one pending call.
        identifier = message.get("id")
        if type(identifier) is not int or not 0 < identifier < 2**63:
            raise NativeCompatibilityError("<response>", self.version, "invalid response id")
        future = self.pending.get(identifier)
        if future is None or future.done():
            return  # Retired, late or duplicate. Never affect a newer call.
        method, params, process, generation = self._requests[identifier]
        if self.closed or self.process is not process or self.generation != generation:
            # The call's waiter also checks generation. Fence synchronous
            # invalidation hooks before stale data can affect a new owner.
            future.set_exception(BridgeError("Codex connection changed while awaiting native response; resume before retrying",
                                             code="transport_unavailable"))
            return
        reason = native_reply_error(method, params, message)
        if reason is None and "result" in message and method in ("thread/revert", "thread/unarchive"):
            verify = getattr(self, "on_thread_reply", None)
            if verify is not None:
                reason = verify(method, message["result"]["thread"])
        if reason:
            failure = NativeCompatibilityError(method, self.version, reason)
            future.set_exception(failure)
            invalidate = getattr(self, "on_invalid_reply", None)
            if invalidate is not None and isinstance(params, dict) and params.get("threadId"):
                invalidate(method, params["threadId"], reason)
        elif "error" in message:
            future.set_exception(RpcError(message["error"]))
        else:
            observe = getattr(self, "on_thread_read", None)
            if method == "thread/read" and observe is not None:
                observe(message["result"]["thread"])
            future.set_result(message["result"])

    async def _read(self):
        reason = "Codex app-server disconnected"
        protocol_error = False
        try:
            while line := await self.process.stdout.readline():
                message = json.loads(line, object_pairs_hook=_native_object, parse_constant=_invalid_number)
                if not isinstance(message, dict):
                    raise NativeCompatibilityError("<frame>", self.version, "frame must be an object")
                if "method" not in message or "result" in message or "error" in message:
                    self._reply(message)
                else:
                    ingress = getattr(self, "on_ingress", None)
                    if ingress is not None:
                        ingress(message)
                    self.events.put_nowait(message, len(line))
        except EventBudgetExceeded as exc:
            reason = str(exc)
            self.closed = True
            if self.process and self.process.returncode is None:
                try:
                    self.process.terminate()
                except ProcessLookupError:
                    pass
        except (NativeCompatibilityError, ValueError, TypeError) as exc:
            protocol_error = True
            reason = str(exc) if isinstance(exc, NativeCompatibilityError) else str(
                NativeCompatibilityError("<frame>", self.version, f"invalid native frame ({type(exc).__name__})"))
            self.closed = True
            if self.process and self.process.returncode is None:
                try:
                    self.process.terminate()
                except ProcessLookupError:
                    pass
        except (Exception, asyncio.CancelledError) as exc:
            reason = f"Codex stream stopped: {type(exc).__name__}"
        finally:
            if self.event_failure is not None:
                reason = self.event_failure
            self.closed = True
            for future in list(self.pending.values()):
                if not future.done():
                    future.set_exception(BridgeError(reason, code="native_protocol_incompatible"
                                                     if protocol_error else "transport_unavailable"))
            future = None
            if (self.events.qsize() or self._event_in_flight) and "event_gap_possible" not in reason:
                reason += "; event_gap_possible"
            self.events.close()
            try:
                if self.event_task:
                    if not self.event_task.done():
                        self.event_task.cancel()
                    await asyncio.gather(self.event_task, return_exceptions=True)
            finally:
                # Invalidate sessions and approvals even during cancellation.
                await self.on_exit(reason)

    async def _dispatch_events(self):
        # Ordered callbacks can query child metadata without deadlocking the
        # RPC response reader. Failure closes the backend, never grants access.
        count = 0
        try:
            while (message := await self.events.get()) is not None:
                if not count:
                    deadline = time.monotonic() + EVENT_DISPATCH_SECONDS
                self._event_in_flight = True
                try:
                    await self.on_message(message)
                finally:
                    self._event_in_flight = False
                # A ready buffer and a callback committing SQLite state can
                # both return without suspending. Let the reader deliver RPC
                # replies between callbacks, even under a continuous backlog.
                count += 1
                if not self.events.qsize():
                    count = 0
                elif count >= EVENT_DISPATCH_BATCH or time.monotonic() >= deadline:
                    count = 0
                    await asyncio.sleep(0)
        except Exception as exc:
            self.closed = True
            self.event_failure = redact(str(exc)) if isinstance(exc, NativeCompatibilityError) else "Codex event processing failed; event_gap_possible"
            self.stderr.append(redact(f"Event processing failed: {exc}"))
            if self.process and self.process.returncode is None:
                try:
                    self.process.terminate()
                except ProcessLookupError:
                    pass

    async def close(self):
        self.closed = True
        if self.process and self.process.returncode is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except TimeoutError:
                self.process.kill()
                await asyncio.wait_for(self.process.wait(), 5)
        for task in (self.reader_task, self.stderr_task, self.event_task):
            if task and task is not asyncio.current_task():
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.events.close()
