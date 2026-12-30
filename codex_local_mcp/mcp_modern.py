"""Stateless MCP 2026-07-28 stdio requests and the Tasks extension."""
from . import __version__
from .broker import ensure_broker, rpc
from .catalog_routes import present_failure, present_protocol, present_result
from .contract import MCP_MODERN_VERSION, MCP_VERSIONS, MCP_TASKS_EXTENSION, MCP_MODERN_CATALOG_BUDGET
from .mcp_call import INVALID_PARAMS, has_form, invoke_tool, prompts
from .mcp_presentation import instructions_for
from .profiles import ToolProfile, catalog_for
from .results import CatalogResult
from .security import BridgeError, redact
from .tools import (OPTION_OPERATIONS, RESULT_BUDGET, encoded_size, error_envelope, render_options,
                    result_envelope, tool_result)
from .protocol_tasks import ProtocolTasks

META_VERSION = "io.modelcontextprotocol/protocolVersion"
META_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER = "io.modelcontextprotocol/serverInfo"


def _with_server_info(value):
    return {**value, "_meta": {**value.get("_meta", {}), META_SERVER: {"name": "codex-local-mcp", "version": __version__}}}


class _SizedResult(dict):
    """Measure the final body once, including protocol metadata, before delivery."""

    def __init__(self, value):
        super().__init__(_with_server_info(value))
        self.size = encoded_size(self)


def has_tasks(capabilities):
    extensions = capabilities.get("extensions")
    return isinstance(extensions, dict) and isinstance(extensions.get(MCP_TASKS_EXTENSION), dict)


class ModernMCP:
    def __init__(self, host):
        self.host, self.config = host, host.config
        self.profile = ToolProfile(getattr(host, "profile", ToolProfile.FULL))
        self.auto_tasks = getattr(host, "task_mode", "auto") == "auto"

    async def result(self, request_id, value, *, catalog=False):
        if catalog:
            value = CatalogResult(_with_server_info(value), MCP_MODERN_CATALOG_BUDGET, modern=True)
        else:
            if not isinstance(value, _SizedResult):
                value = _SizedResult(value)
            if value.size > RESULT_BUDGET:
                raise BridgeError("MCP result exceeds the response budget; use ordinary paged tools", code="result_too_large")
        await self.host.result(request_id, value)

    async def error(self, request_id, code, error, **data):
        failure = present_failure(error_envelope(error), self.profile)
        await self.host.error(request_id, code, failure["error"]["message"], redact({**failure, **data}))

    async def tasks(self, action, args):
        result = await rpc(self.config, "mcp_tasks", name=action, args=args)
        return present_protocol(result, self.profile)

    async def handle(self, message):
        request_id, method, params = message["id"], message["method"], message.get("params", {})
        try:
            meta = params.get("_meta") if isinstance(params, dict) else None
            if (not isinstance(meta, dict) or not isinstance(meta.get(META_VERSION), str)
                    or not isinstance(meta.get(META_CAPABILITIES), dict)):
                await self.error(request_id, -32602, BridgeError("Modern MCP requests require protocolVersion and clientCapabilities in _meta", code="invalid_arguments"))
                return
            version, capabilities = meta[META_VERSION], meta[META_CAPABILITIES]
            client = meta.get("io.modelcontextprotocol/clientInfo")
            extensions, elicitation = capabilities.get("extensions"), capabilities.get("elicitation")
            if ((client is not None and (not isinstance(client, dict) or not isinstance(client.get("name"), str) or not isinstance(client.get("version"), str)))
                    or (extensions is not None and (not isinstance(extensions, dict) or any(not isinstance(value, dict) for value in extensions.values())))
                    or (elicitation is not None and (not isinstance(elicitation, dict) or any(key in elicitation and not isinstance(elicitation[key], dict) for key in ("form", "url"))))):
                raise BridgeError("Invalid modern MCP client metadata", code="invalid_arguments")
            if version != MCP_MODERN_VERSION:
                await self.error(request_id, -32022, BridgeError("Unsupported protocol version", code="mcp_version_unsupported"),
                    requested=version, supported=list(MCP_VERSIONS))
                return
            if method.startswith("tasks/"):
                action = method.removeprefix("tasks/")
                if action not in ("get", "update", "cancel"):
                    await self.error(request_id, -32601, BridgeError("Unsupported MCP task operation", code="unsupported_task_operation"))
                    return
                if not has_tasks(capabilities):
                    await self.error(request_id, -32021, BridgeError("Missing required client capability", code="mcp_capability_required"),
                        requiredCapabilities={"extensions": {MCP_TASKS_EXTENSION: {}}})
                    return
                if not isinstance(params.get("taskId"), str):
                    raise BridgeError("tasks requests require taskId", code="invalid_arguments")
                values = {"taskId": params["taskId"], "form": has_form(capabilities)}
                if action == "update":
                    if not isinstance(params.get("inputResponses"), dict):
                        raise BridgeError("tasks/update requires inputResponses", code="invalid_arguments")
                    values["inputResponses"] = params["inputResponses"]
                await ensure_broker(self.config)
                value = await self.tasks(action, values)
            elif method == "server/discover":
                value = {"resultType": "complete", "supportedVersions": list(MCP_VERSIONS), "capabilities": {
                    "tools": {}, "extensions": {MCP_TASKS_EXTENSION: {}}}, "instructions": instructions_for(self.profile),
                    "ttlMs": 0, "cacheScope": "private"}
            elif method == "tools/list":
                if params.get("cursor"):
                    raise BridgeError("No tools/list cursor is available", code="invalid_arguments")
                value = {"resultType": "complete", "tools": catalog_for(MCP_MODERN_VERSION, self.profile),
                         "ttlMs": 0, "cacheScope": "private"}
            elif method == "ping":
                value = {"resultType": "complete"}
            elif method == "tools/call":
                value = await self.call_tool(params, capabilities)
            else:
                await self.error(request_id, -32601, BridgeError("Method not found", code="invalid_arguments"))
                return
            await self.result(request_id, value, catalog=method == "tools/list")
        except Exception as exc:
            error = exc if isinstance(exc, BridgeError) else BridgeError("Modern MCP request failed", code="internal_error")
            if method in ("tasks/get", "tasks/update", "tasks/cancel") and isinstance(params, dict) and isinstance(params.get("taskId"), str):
                error.ids.setdefault("mcp_task_id", params["taskId"])
            code = -32602 if error.code in INVALID_PARAMS else -32603
            await self.error(request_id, code, error)

    async def call_tool(self, params, capabilities):
        async def execute(name, args):
            responding = "requestState" in params
            if prompts(name, args):
                action = "review_answer" if responding else "review_begin"
                values = {"request_id": args["request_id"], "form": has_form(capabilities)}
                if "mode" in args:
                    values["mode"] = args["mode"]
                if responding:
                    values.update(requestState=params["requestState"], inputResponses=params["inputResponses"])
                return await self.tasks(action, values)
            # A parent waiting for a terminal reply cannot answer ask_parent.
            # This setting affects admission only. Existing handles still work.
            if self.auto_tasks and has_tasks(capabilities) and ProtocolTasks.eligible(name, args):
                return await self.tasks("create", {"name": name, "arguments": args})
            result = await rpc(self.config, self.profile.broker_method(name, args), name=name, args=args)

            def complete(value):
                shown = present_result(name, value, self.profile, args)
                return {"resultType": "complete", **tool_result(redact(result_envelope(shown)), structured=True)}

            if name in OPTION_OPERATIONS:
                # The broker also serves negotiated clients. Only this adapter
                # knows the exact size after adding resultType and server info.
                def render(value):
                    reply = _SizedResult(complete(value))
                    return reply if reply.size <= RESULT_BUDGET else None

                return render_options(name, result, render)
            return complete(result)

        return await invoke_tool(self.config, self.profile, MCP_MODERN_VERSION, params, ensure_broker, execute)
