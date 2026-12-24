#!/usr/bin/env python3
"""Optional black-box interoperability check using official mcp==1.26.0.

Uses the deterministic fake Codex process, not a real account. Install the MCP
SDK in a separate test environment; it is not a server runtime dependency.
"""
import asyncio
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import ElicitResult

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
from codex_local_mcp.config import load_config
from codex_local_mcp.profiles import CORE_TOOLS
from codex_local_mcp.tools import TOOLS
from tests.helpers import install_fake_codex, write_config, stop_test_broker, temp_root


async def check_invalid_arguments(session, name, args, field, ids):
    # A bad value must reach the caller as a CallToolResult. Only protocol
    # errors (such as an unknown or hidden name) should raise McpError.
    failed = await session.call_tool(name, args)
    assert failed.isError and failed.structuredContent == json.loads(failed.content[0].text), failed
    body = failed.structuredContent
    assert body["result_version"] == 1 and body["ok"] is False
    error = body["error"]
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
    corrected = await session.call_tool("codex_list", {"limit": 1})
    assert not corrected.isError and corrected.structuredContent["ok"], corrected


async def check_review(session, task_id, reviewed, *, explicit):
    for _ in range(50):
        current = (await session.call_tool("codex_get", {"task_id": task_id})).structuredContent
        if current["pending_requests"]:
            break
        await asyncio.sleep(0.02)
    request_id = current["pending_requests"][0]["id"]
    name = "codex_review_request"
    args = {"pending_request_id": request_id} if explicit else {"request_id": request_id}
    prior = len(reviewed)
    read = await session.call_tool(name, {**args, **({"mode": "details"} if explicit else {"offset": 0})})
    assert not read.isError and read.structuredContent == json.loads(read.content[0].text), read
    page = read.structuredContent
    assert page["detail_offset"] == 0 and page["next_offset"] is None and page["detail_complete"]
    assert len(page["detail"]) == page["detail_total_chars"]
    assert hashlib.sha256(page["detail"].encode()).hexdigest() == page["detail_sha256"]
    assert json.loads(page["detail"])["id"] == request_id
    if explicit:
        args["mode"] = "prompt"
        await check_invalid_arguments(session, name, {**args, "offset": 0}, "offset", {})
    assert len(reviewed) == prior
    response = await session.call_tool(name, args)
    assert not response.isError and response.structuredContent["status"] == "sent", response
    assert len(reviewed) == prior + 1 and request_id in reviewed[-1]
    assert response.structuredContent["receipt"]["decision_source"] == "host_elicitation"
    assert response.structuredContent["pending_request_id"] == request_id and "operation_id" not in response.structuredContent
    for _ in range(50):
        current = (await session.call_tool("codex_get", {"task_id": task_id})).structuredContent
        if current["status"] == "completed":
            break
        await asyncio.sleep(0.02)
    assert current["status"] == "completed"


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
    with tempfile.TemporaryDirectory(prefix="mcp-sdk-", dir=temp_root()) as directory:
        base = Path(directory).resolve()
        (base / "projects").mkdir()
        fixture = install_fake_codex(base)
        config_path = base / "config.toml"
        write_config(config_path, base / "state", fixture)
        config = replace(load_config(str(config_path)), codex_home=os.path.normcase(str(base / "codex-home")))
        reviewed = []

        async def elicit(context, params):
            reviewed.append(params.message)
            return ElicitResult(action="accept", content={"decision": "accept"})

        params = StdioServerParameters(command=sys.executable, args=[str(REPO / "server.py"),
            "--config", str(config_path), "serve"], env={"CODEX_HOME": config.codex_home})
        try:
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicit) as session:
                    init = await session.initialize()
                    assert init.protocolVersion == "2025-11-25"
                    tools = await session.list_tools()
                    assert len(tools.tools) == len(TOOLS)
                    await check_tool_errors(session, "codex_unknown", "invalid_arguments")
                    await session.call_tool("codex_projects", {"action": "create", "path": str(base / "projects" / "test")})
                    started = await session.call_tool("codex_start", {"workdir": str(base / "projects" / "test"),
                        "prompt": "approval", "request_id": "sdk-start"})
                    assert not started.isError, started
                    task = started.structuredContent
                    await check_review(session, task["id"], reviewed, explicit=False)
                    followup = await session.call_tool("codex_send", {"task_id": task["id"], "prompt": "approval",
                        "operation_id": "sdk-prompt"})
                    assert not followup.isError, followup
                    await check_review(session, task["id"], reviewed, explicit=True)
                    await check_native_import(session, task)
                    ids = {"task_id": task["id"], "operation_id": "sdk-invalid-review"}
                    await check_invalid_arguments(session, "codex_review", {**ids, "commit": "a" * 40}, "commit", ids)
            core = params.model_copy(update={"args": [*params.args, "--tool-profile", "core"]})
            async with stdio_client(core) as (read, write):
                async with ClientSession(read, write) as session:
                    assert (await session.initialize()).protocolVersion == init.protocolVersion
                    assert {tool.name for tool in (await session.list_tools()).tools} == set(CORE_TOOLS)
                    await check_tool_errors(session, "codex_review", "tool_not_in_profile")
            print(f"Official MCP SDK {version('mcp')}, negotiated MCP {init.protocolVersion}: "
                  f"initialize, {len(TOOLS)} tool schemas, full and core tool errors, structured results, "
                  "coding lifecycle, import assertions and retries, legacy and explicit review reads and forms passed")
        finally:
            await stop_test_broker(config)


asyncio.run(main())
