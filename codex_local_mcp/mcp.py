"""Dual-era stdio router with an isolated per-request modern adapter.

The supported subset is deliberately small: tools, ping, cancellation, optional
progress and form elicitation. No dependency on client notification delivery.
"""

import asyncio
import json
import hashlib
import sys
import uuid

from . import __version__, forms
from .broker import ensure_broker, rpc
from .catalog_routes import present_failure, present_result
from .mcp_call import PROMPTS, has_form, invoke_tool, prompts
from .mcp_output import CONTROL_REQUESTS, ORDINARY_REQUESTS, StdioOutput
from .mcp_presentation import INSTRUCTIONS, instructions_for, review_notice, review_form, review_schema
from .profiles import ToolProfile, catalog_for
from .results import CatalogResult
from .security import BridgeError, redact
from .tools import (pending_review, tool_result, result_size, RESULT_BUDGET,
                    result_envelope, error_envelope, tool_failure)
from .platforms import stdio_lines
from .contract import MCP_VERSIONS, MCP_LEGACY_VERSIONS, MCP_LEGACY_CATALOG_BUDGET, MCP_MODERN_CATALOG_BUDGET

VERSIONS = MCP_VERSIONS
PROMPT_TIMEOUT = 300
OVERLOAD = -32050
URGENT_RESERVE = 2


def _priority(method, params):
    if method in ("tasks/update", "tasks/cancel"):
        return "urgent"
    if method != "tools/call" or not isinstance(params, dict):
        return "ordinary"
    name = params.get("name")
    args = params.get("arguments")
    if (name in ("codex_respond", "codex_interrupt", "codex_resume")
            or name in PROMPTS and "inputResponses" in params
            or name == "codex_plans" and isinstance(args, dict) and args.get("action") == "cancel"):
        return "urgent"
    if name in PROMPTS or name == "codex_requests":
        return "review"
    return "ordinary"


def reject_constant(value):
    raise ValueError("Non-finite JSON number: " + value)


async def fetch_review_request(config, request_id, exchange=None):
    def shown(request):
        if (not isinstance(request, dict) or request.get("id") != request_id
                or type(request.get("revision")) is not int or request["revision"] < 1):
            raise BridgeError("Review requires the exact pending request and revision", code="stale_request")
        return request

    exchange = exchange or rpc
    page = await exchange(config, "tool", name="codex_review_request", args={"request_id": request_id})
    if "detail" not in page:
        if page.get("details_truncated") or not page.get("detail_complete", True):
            raise BridgeError("Complete request content is unavailable; acceptance is disabled", code='invalid_response')
        return shown(page)
    digest, total = page["detail_sha256"], page["detail_total_chars"]
    chunks, offset = [], 0
    while True:
        if (page.get("detail_sha256") != digest or page.get("detail_offset") != offset
                or page.get("detail_total_chars") != total):
            raise BridgeError("Request changed while fetching details; refresh and review again", code='invalid_response')
        chunks.append(page["detail"])
        offset += len(page["detail"])
        if page["next_offset"] is None:
            break
        if page["next_offset"] != offset or not page["detail"]:
            raise BridgeError("Request detail pagination made no progress; acceptance is disabled", code='invalid_response')
        page = await exchange(config, "tool", name="codex_review_request", args={
            "request_id": request_id, "offset": offset, "limit": 262144})
    text = "".join(chunks)
    if len(text) != total or hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
        raise BridgeError("Request detail integrity check failed; acceptance is disabled", code='invalid_response')
    return shown(json.loads(text))


class MCP:
    def __init__(self, config, profile=ToolProfile.FULL, *, task_mode="auto"):
        self.config = config
        self.profile = ToolProfile(profile)
        if task_mode not in ("auto", "acknowledgment"):
            raise ValueError("Unknown task mode")
        self.task_mode = task_mode
        self.version = None
        self.ready = False
        self.capabilities = {}
        self.requests = {}
        self.controls = {}
        self._receipts = {}
        self.pending_ui = {}
        self.write_lock = asyncio.Lock()
        self.output = self.reader = None
        self.modern = None

    async def write(self, message):
        if self.output is not None:
            if asyncio.current_task() is self.reader:
                self.output.reject(message)
            elif "method" in message:
                # Progress and elicitation must be delivered before continuing.
                await self.output.send(message)
            else:
                self._receipts[message["id"]] = await self.output.enqueue(message)
            return
        # Direct adapter calls outside a stdio session also serialize writes.
        async with self.write_lock:
            output = StdioOutput(sys.stdout.buffer)
            try:
                await output.send(message)
            finally:
                await output.close()

    async def result(self, request_id, value):
        await self.write({"jsonrpc": "2.0", "id": request_id, "result": value})

    async def error(self, request_id, code, message, data=None):
        error = {"code": code, "message": redact(str(message))[:16384]}
        error["data"] = data if data is not None else error_envelope(BridgeError(str(message),
            code="invalid_arguments" if code in (-32700, -32600, -32601, -32602, -32002) else "bridge_error"))
        await self.write({"jsonrpc": "2.0", "id": request_id, "error": error})

    async def run(self):
        # Handshake and tools/list work without starting Codex or making network
        # requests. Broker startup is lazy on the first actual tool call.
        self.output = StdioOutput(sys.stdout.buffer)
        self.reader = asyncio.create_task(self._receive())
        try:
            await asyncio.wait((self.reader, self.output.disconnected), return_when=asyncio.FIRST_COMPLETED)
            if self.reader.done():
                await self.reader
        finally:
            active = [self.reader, *self.requests.values()]
            for task in active:
                task.cancel()
            await asyncio.gather(*active, return_exceptions=True)
            await self.output.close()
            self.output = self.reader = None

    async def _request(self, message):
        request_id = message["id"]
        await self.handle(message)
        # Release decoded results, tool text and adapter frames while the
        # serialized reply drains. Retain the request slot and id until flush.
        message = None
        receipt = self._receipts.get(request_id)
        if receipt is not None:
            await receipt

    def _finished(self, request_id, task):
        self.requests.pop(request_id, None)
        self.controls.pop(request_id, None)
        self._receipts.pop(request_id, None)
        if not task.cancelled() and task.exception() is not None:
            # If even the error frame failed there is no safe second reply.
            self.output.abort()

    def _saturated(self, priority):
        maximum = ORDINARY_REQUESTS + CONTROL_REQUESTS
        if len(self.requests) >= maximum:
            return True
        # A prompt can wait for a human. Keep room for an actual answer,
        # cancellation or recovery even when the client has many forms open.
        ordinary = len(self.requests) - len(self.controls)
        reviews = sum(kind == "review" for kind in self.controls.values())
        if priority != "urgent" and ordinary + reviews >= maximum - URGENT_RESERVE:
            return True
        return priority == "ordinary" and (ordinary >= ORDINARY_REQUESTS or self.output.full)

    async def _receive(self):
        lines = stdio_lines(sys.stdin.buffer)
        try:
            while not self.output.disconnected.done():
                try:
                    line = await anext(lines)
                except StopAsyncIteration:
                    break
                except ValueError:
                    await self.error(None, -32700, "MCP frame exceeds the 1 MiB input limit")
                    break
                if not line or self.output.disconnected.done():
                    break
                try:
                    message = json.loads(line, parse_constant=reject_constant)
                except (ValueError, UnicodeError, RecursionError):
                    await self.error(None, -32700, "Invalid JSON")
                    continue
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    await self.error(None, -32600, "Expected a JSON-RPC 2.0 object")
                    continue
                if "id" in message and type(message["id"]) not in (str, int):
                    await self.error(None, -32600, "Request id must be a string or integer")
                    continue
                if "method" not in message and ("result" in message or "error" in message):
                    future = self.pending_ui.get(message.get("id"))
                    if future and not future.done():
                        future.set_result(message)
                    # Late responses to expired human prompts are ignored.
                    continue
                request_id = message.get("id")
                method = message.get("method")
                if not isinstance(method, str):
                    await self.error(request_id, -32600, "Missing method")
                    continue
                if "id" not in message:
                    if method == "notifications/initialized" and self.version:
                        self.ready = True
                    elif method == "notifications/cancelled":
                        cancel_params = message.get("params") or {}
                        cancel_id = cancel_params.get("requestId") if isinstance(cancel_params, dict) else None
                        target = self.requests.get(cancel_id) if type(cancel_id) in (str, int) else None
                        # A terminal reply already committed to the FIFO must
                        # retain its id until flush, even on a late cancellation.
                        if target and cancel_id not in self._receipts:
                            target.cancel()
                    continue
                if request_id in self.requests:
                    await self.error(request_id, -32600, "Duplicate active request id")
                    continue
                priority = _priority(method, message.get("params"))
                if self._saturated(priority):
                    error = BridgeError("MCP frontend is busy. This request was not dispatched.",
                                        code="frontend_overloaded")
                    await self.error(request_id, OVERLOAD, error, error_envelope(error))
                    continue
                task = asyncio.create_task(self._request(message))
                self.requests[request_id] = task
                if priority != "ordinary":
                    self.controls[request_id] = priority
                task.add_done_callback(lambda done, key=request_id: self._finished(key, done))
        finally:
            await lines.aclose()

    async def handle(self, message):
        request_id, method, params = message["id"], message["method"], message.get("params", {})
        if (method == "server/discover" or (isinstance(method, str) and method.startswith("tasks/") and self.version is None) or
                (isinstance(params, dict) and isinstance(params.get("_meta"), dict) and any(
                    key in params["_meta"] for key in ("io.modelcontextprotocol/protocolVersion", "io.modelcontextprotocol/clientCapabilities")))):
            from .mcp_modern import ModernMCP
            if self.modern is None:
                self.modern = ModernMCP(self)
            await self.modern.handle(message)
            return
        if not isinstance(params, dict):
            await self.error(request_id, -32602, "params must be an object")
            return
        try:
            if method == "initialize":
                if self.version:
                    await self.error(request_id, -32600, "Already initialized")
                    return
                requested = params.get("protocolVersion")
                client = params.get("clientInfo")
                if (not isinstance(requested, str) or not isinstance(params.get("capabilities"), dict)
                        or not isinstance(client, dict) or not isinstance(client.get("name"), str)
                        or not isinstance(client.get("version"), str)):
                    await self.error(request_id, -32602, "Invalid initialize parameters")
                    return
                self.version = requested if requested in MCP_LEGACY_VERSIONS else MCP_LEGACY_VERSIONS[-1]
                self.capabilities = params.get("capabilities", {})
                await self.result(request_id, {"protocolVersion": self.version,
                    "serverInfo": {"name": "codex-local-mcp", "version": __version__},
                    "capabilities": {"tools": {"listChanged": False}}, "instructions": instructions_for(self.profile)})
            elif method == "ping":
                await self.result(request_id, {})
            elif not self.ready:
                await self.error(request_id, -32002, "Initialize and send notifications/initialized first")
            elif method == "tools/list":
                if params.get("cursor"):
                    await self.error(request_id, -32602, "No tools/list cursor is available")
                    return
                budget = MCP_MODERN_CATALOG_BUDGET if self.version >= "2025-06-18" else MCP_LEGACY_CATALOG_BUDGET
                await self.result(request_id, CatalogResult({"tools": catalog_for(self.version, self.profile)}, budget))
            elif method == "tools/call":
                await self.call_tool(request_id, params)
            else:
                await self.error(request_id, -32601, "Method not found")
        except asyncio.CancelledError:
            # Cancelling a poll/tool connection does not kill a Codex task.
            # codex_interrupt is the explicit task cancellation mechanism.
            return
        except Exception as exc:
            await self.error(request_id, -32603, str(exc), error_envelope(exc))

    async def call_tool(self, request_id, params):
        async def execute(name, args):
            if prompts(name, args):
                result = await self.review(args["request_id"])
            else:
                token = params.get("_meta", {}).get("progressToken")
                if name == "codex_events" and type(token) in (str, int, float):
                    await self.write({"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": {"progressToken": token, "progress": 0, "total": 1,
                                   "message": "Waiting for Codex events"}})
                result = await rpc(self.config, self.profile.broker_method(name, args), name=name, args=args)
                if name == "codex_events" and type(token) in (str, int, float):
                    # The token measures this poll, never the native execution.
                    # Only one explicitly selected task can describe the poll.
                    notice = {"progressToken": token, "progress": 1, "total": 1}
                    selected = args.get("task_ids") or [args.get("task_id")]
                    if len(selected) == 1 and selected[0] and not result.get("pending_requests_total"):
                        rows = result.get("outcomes")
                        source = result if rows is None else next((row for row in rows if row["id"] == selected[0]), {})
                        if source.get("progress_message"):
                            notice["message"] = source["progress_message"]
                    await self.write({"jsonrpc": "2.0", "method": "notifications/progress",
                        "params": notice})
            identity = {"pending_request_id": args["request_id"], "request_id_kind": "pending_request"} if name == "codex_review_request" else {}
            result = redact(result_envelope(present_result(name, result, self.profile, args), **identity))
            if result_size(result) > RESULT_BUDGET:
                raise BridgeError("Result exceeds the response budget; request a smaller page", code='result_too_large')
            return tool_result(result, structured=self.version >= "2025-06-18")

        try:
            response = await invoke_tool(self.config, self.profile, self.version, params, ensure_broker, execute)
        except BridgeError as exc:
            failure = present_failure(error_envelope(exc), self.profile)
            await self.error(request_id, -32602, failure["error"]["message"], failure)
            return
        await self.result(request_id, response)

    async def review(self, request_id):
        req = await fetch_review_request(self.config, request_id)
        if not has_form(self.capabilities) or self.version < "2025-06-18":
            return pending_review(req)
        form, convert, fallback = review_form(req)
        if form is None:
            return {"status": "pending", "request_id": request_id, "next_step": fallback}
        ui_id = "review:" + str(uuid.uuid4())
        future = asyncio.get_running_loop().create_future()
        self.pending_ui[ui_id] = future
        try:
            elicitation_params = dict(form)
            if self.version < "2025-11-25":
                elicitation_params.pop("mode")
            try:
                async with asyncio.timeout(PROMPT_TIMEOUT):
                    await self.write({"jsonrpc": "2.0", "id": ui_id, "method": "elicitation/create", "params": elicitation_params})
                    answer = await future
            except TimeoutError:
                return {"status": "pending", "request_id": request_id, "next_step": "Review timed out; no approval was sent"}
            if "error" in answer or answer.get("result", {}).get("action") != "accept":
                return {"status": "pending", "request_id": request_id,
                        "next_step": "Review was declined, dismissed, or unavailable; no Codex decision was sent"}
            content = answer["result"].get("content")
            forms.validate_content(content, form["requestedSchema"])
            response = convert(content)
            args = {"request_id": request_id, "response": response, "review_source": "host_elicitation",
                    "review_revision": req["revision"]}
            if req["kind"] == "file_approval" and response.get("decision") == "accept":
                args["proposal_hash"] = req.get("proposal_hash")
            if self.output is not None and (self.output.disconnected.done() or self.reader.done()):
                raise asyncio.CancelledError
            return await rpc(self.config, "review", args=args)
        finally:
            self.pending_ui.pop(ui_id, None)
