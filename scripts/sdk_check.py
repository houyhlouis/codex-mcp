#!/usr/bin/env python3
"""Optional black-box interoperability check using official mcp==1.26.0.

Uses the deterministic fake Codex process, not a real account. Install the MCP
SDK in a separate test environment; it is not a server runtime dependency.
"""
import asyncio
import hashlib
import json
import sys
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp import ClientSession
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import ElicitResult

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from codex_local_mcp.tools import TOOLS
from scripts.sdk_fixture import body, check_catalog, check_lazy_start, sdk_bridge, wait_status


async def check_invalid_arguments(session, name, args, field, ids):
    # A bad value must reach the caller as a CallToolResult. Only protocol
    # errors (such as an unknown or hidden name) should raise McpError.
    failed = await session.call_tool(name, args)
    error = body(failed, name, failed=True)["error"]
    assert error["code"] == "invalid_arguments" and field in error["message"] and error["next_steps"]
    assert error["ids"] == ids
    assert not error["uncertain"] and not error["retryable"]


async def check_tool_errors(session, unavailable, code):
    await check_invalid_arguments(session, "codex_list", {"limit": 0}, "limit", {})
    try:
        await session.call_tool(unavailable, {})
    except McpError as exc:
        assert exc.error.code == -32602 and exc.error.data["error"]["code"] == code
    else:
        raise AssertionError("Unavailable tool did not raise an MCP protocol error")
    body(await session.call_tool("codex_list", {"limit": 1}))


async def check_review(session, task_id, reviewed, *, explicit):
    current = await wait_status(session, task_id, "waiting")
    request_id = current["pending_requests"][0]["id"]
    name = "codex_review_request"
    args = {"pending_request_id": request_id} if explicit else {"request_id": request_id}
    prior = len(reviewed)
    read = await session.call_tool(name, {**args, **({"mode": "details"} if explicit else {"offset": 0})})
    page = body(read, name)
    assert page["detail_offset"] == 0 and page["next_offset"] is None and page["detail_complete"]
    assert len(page["detail"]) == page["detail_total_chars"]
    assert hashlib.sha256(page["detail"].encode()).hexdigest() == page["detail_sha256"]
    assert json.loads(page["detail"])["id"] == request_id
    if explicit:
        args["mode"] = "prompt"
        await check_invalid_arguments(session, name, {**args, "offset": 0}, "offset", {})
    assert len(reviewed) == prior
    response = body(await session.call_tool(name, args), name)
    assert response["status"] == "sent"
    assert len(reviewed) == prior + 1 and request_id in reviewed[-1]
    assert response["receipt"]["decision_source"] == "host_elicitation"
    assert response["receipt"]["one_shot"] and response["receipt"]["turn_id"] == current["turn_id"]
    assert response["pending_request_id"] == request_id and "operation_id" not in response
    done = await wait_status(session, task_id, "completed")
    assert done["turn_id"] == current["turn_id"] and done["summary"] == "Fixture summary: approval"


async def check_native_import(session, task):
    name = "codex_sessions"
    selector = {"project_id": task["project_id"]}
    for field, value in (("access", "read"), ("approval_mode", "inherit")):
        await check_invalid_arguments(session, name, {**selector, field: value}, field, {})
    values = {**selector, "action": "import", "thread_id": task["thread_id"], "confirm_stopped": True}
    args = {**values, "access": "write", "approval_mode": "inherit"}
    reused = await session.call_tool(name, {**args, "operation_id": "sdk-import"})
    assert not reused.isError and reused.structuredContent["already_registered"], reused
    assert reused.structuredContent["id"] == task["id"]
    replay = await session.call_tool(name, {**args, "request_id": "sdk-import"})
    assert not replay.isError and replay.structuredContent == reused.structuredContent
    changed = await session.call_tool(name, {**values, "operation_id": "sdk-import"})
    assert changed.isError and changed.structuredContent["error"]["code"] == "operation_conflict"
    refused = await session.call_tool(name, {**values, "access": "read", "operation_id": "sdk-change"})
    assert refused.isError and refused.structuredContent["error"]["code"] == "state_conflict"


async def main():
    async with sdk_bridge("1.26.0") as (project, config, params):
        reviewed = []

        async def elicit(context, params):
            assert params.mode == "form" and "printf fixture" in params.message
            Draft202012Validator(params.requestedSchema).validate({"decision": "accept"})
            reviewed.append(params.message)
            return ElicitResult(action="accept", content={"decision": "accept"})

        timeout = timedelta(seconds=30)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, timeout, elicitation_callback=elicit) as session:
                init = await session.initialize()
                assert init.protocolVersion == "2025-11-25"
                assert init.serverInfo.name == "codex-local-mcp" and init.capabilities.tools.listChanged is False
                check_catalog(await session.list_tools(), init.protocolVersion, "full")
                await check_lazy_start(session, config)
                await check_tool_errors(session, "codex_unknown", "invalid_arguments")
                body(await session.call_tool("codex_projects", {"action": "create", "path": str(project)}))
                start = {"workdir": str(project), "prompt": "approval"}
                task = body(await session.call_tool("codex_start", {**start, "operation_id": "sdk-start"}), "codex_start")
                replay = body(await session.call_tool("codex_start", {**start, "request_id": "sdk-start"}), "codex_start")
                assert task == replay and task["operation_id"] == "sdk-start"
                await check_review(session, task["id"], reviewed, explicit=False)
                followup = body(await session.call_tool("codex_send", {"task_id": task["id"], "prompt": "approval",
                    "operation_id": "sdk-prompt"}))
                assert followup["turn_id"] != task["turn_id"]
                await check_review(session, task["id"], reviewed, explicit=True)
                await check_native_import(session, task)
                ids = {"task_id": task["id"], "operation_id": "sdk-invalid-review"}
                await check_invalid_arguments(session, "codex_review", {**ids, "commit": "a" * 40}, "commit", ids)
        core = params.model_copy(update={"args": [*params.args, "--tool-profile", "core"]})
        async with stdio_client(core) as (read, write):
            async with ClientSession(read, write, timeout) as session:
                assert (await session.initialize()).protocolVersion == init.protocolVersion
                check_catalog(await session.list_tools(), init.protocolVersion, "core")
                await check_tool_errors(session, "codex_review", "tool_not_in_profile")
        print(f"Official MCP SDK {version('mcp')}, negotiated MCP {init.protocolVersion}: "
              f"pre-install initialize, lazy startup, {len(TOOLS)} tool schemas, full and core errors, structured results, "
              "coding lifecycle, import assertions and retries, legacy and explicit review reads and forms passed")


if __name__ == "__main__":
    asyncio.run(main())
