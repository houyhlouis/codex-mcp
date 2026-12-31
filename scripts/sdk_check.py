#!/usr/bin/env python3
"""Optional black-box interoperability check with official mcp 1.26.0 or 1.30.0.

Uses the deterministic fake Codex process, not a real account. Install the MCP
SDK in a separate test environment; it is not a server runtime dependency.
"""
import asyncio
import hashlib
import json
import sys
from contextlib import AsyncExitStack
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
from scripts.sdk_fixture import (RETIRED_NAMES, body, check_catalog, check_evidence, check_lazy_start, check_options,
                                 check_organization, check_retired_profiles, check_saved_history, prepare_project,
                                 sdk_bridge, start_shared_broker, wait_status)
from tests.helpers import managed_test_broker
from tests.history import catalog_for as archived_catalog
from tests.history.transport import server_script


async def check_invalid_arguments(session, name, args, field, ids):
    # A bad value must reach the caller as a CallToolResult. Only protocol
    # errors (such as an unknown or hidden name) should raise McpError.
    failed = await session.call_tool(name, args)
    error = body(failed, name, failed=True)["error"]
    assert error["code"] == "invalid_arguments" and field in error["message"] and error["next_steps"]
    assert error["ids"] == ids
    assert not error["uncertain"] and not error["retryable"]


async def unavailable_tool(session, unavailable, code):
    try:
        await session.call_tool(unavailable, {})
    except McpError as exc:
        assert exc.error.code == -32602 and exc.error.data["error"]["code"] == code
    else:
        raise AssertionError("Unavailable tool did not raise an MCP protocol error")


async def check_retired_calls(session):
    for name in RETIRED_NAMES:
        await unavailable_tool(session, name, "invalid_arguments")
    await check_invalid_arguments(session, "codex_prompt_human", {"request_id": "R"}, "pending_request_id", {})


async def check_tool_errors(session, unavailable, code):
    await check_invalid_arguments(session, "codex_list", {"limit": 0}, "limit", {})
    await unavailable_tool(session, unavailable, code)
    body(await session.call_tool("codex_list", {"limit": 1}))


async def check_review(session, task_id, reviewed, *, explicit):
    current = await wait_status(session, task_id, "waiting")
    request_id = current["pending_requests"][0]["id"]
    name = "codex_prompt_human" if explicit else "codex_review_request"
    args = {"pending_request_id": request_id} if explicit else {"request_id": request_id}
    prior = len(reviewed)
    read = await session.call_tool("codex_requests" if explicit else name,
                                   {**args, **({"view": "details"} if explicit else {"offset": 0})})
    page = body(read, "codex_requests")
    assert page["detail_offset"] == 0 and page["next_offset"] is None and page["detail_complete"]
    assert len(page["detail"]) == page["detail_total_chars"]
    assert hashlib.sha256(page["detail"].encode()).hexdigest() == page["detail_sha256"]
    assert json.loads(page["detail"])["id"] == request_id
    if explicit:
        await check_invalid_arguments(session, name, {**args, "offset": 0}, "offset", {})
    assert len(reviewed) == prior
    response = body(await session.call_tool(name, args), "codex_prompt_human")
    assert response["status"] == "sent"
    assert len(reviewed) == prior + 1 and request_id in reviewed[-1]
    assert response["receipt"]["decision_source"] == "host_elicitation"
    assert response["receipt"]["one_shot"] and response["receipt"]["turn_id"] == current["turn_id"]
    assert response["pending_request_id"] == request_id and "operation_id" not in response
    done = await wait_status(session, task_id, "completed")
    assert done["turn_id"] == current["turn_id"] and done["summary"] == "Fixture summary: approval"


async def check_native_import(session, task):
    name = "codex_import"
    selector = {"project_id": task["project_id"]}
    native = {**selector, "source": "native"}
    for field, value in (("access", "read"), ("approval_mode", "inherit")):
        await check_invalid_arguments(session, "codex_list", {**native, field: value}, field, {})
    found = body(await session.call_tool("codex_list", native), "codex_list")
    assert found["source"] == "native" and found["next_cursor"] is None
    row, = found["sessions"]
    assert row["id"] == row["thread_id"] == task["thread_id"] != task["id"]
    values = {**selector, "thread_id": row["thread_id"], "confirm_stopped": True}
    args = {**values, "access": "write", "approval_mode": "inherit"}
    reused = await session.call_tool(name, {**args, "operation_id": "sdk-import"})
    assert body(reused, name)["already_registered"], reused
    assert reused.structuredContent["id"] == task["id"]
    await check_invalid_arguments(session, name, {**args, "request_id": "sdk-import"}, "operation_id", {})
    replay = await session.call_tool(name, {**args, "operation_id": "sdk-import"})
    assert not replay.isError and replay.structuredContent == reused.structuredContent
    changed = await session.call_tool(name, {**values, "operation_id": "sdk-import"})
    assert changed.isError and changed.structuredContent["error"]["code"] == "operation_conflict"
    refused = await session.call_tool(name, {**values, "access": "read", "operation_id": "sdk-change"})
    assert refused.isError and refused.structuredContent["error"]["code"] == "state_conflict"


async def main():
    sdk = version("mcp")
    if sdk not in ("1.26.0", "1.30.0"):
        raise RuntimeError("Use an isolated environment with mcp==1.26.0 or mcp==1.30.0")
    async with sdk_bridge(sdk) as (project, config, params), AsyncExitStack() as shared:
        reviewed = []

        async def elicit(context, params):
            assert params.mode == "form" and "printf fixture" in params.message
            Draft202012Validator(params.requestedSchema).validate({"decision": "accept"})
            reviewed.append(params.message)
            return ElicitResult(action="accept", content={"decision": "accept"})

        timeout = timedelta(seconds=30)
        await check_retired_profiles(params, config)
        core = params.model_copy(update={"args": [*params.args, "--tool-profile", "core"]})
        async with stdio_client(core) as (read, write):
            async with ClientSession(read, write, timeout) as session:
                init = await session.initialize()
                assert init.protocolVersion == "2025-11-25"
                check_catalog(await session.list_tools(), init.protocolVersion, "core", init.instructions)
                await check_retired_calls(session)
                assert not config.state_dir.exists()
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, timeout, elicitation_callback=elicit) as session:
                init = await session.initialize()
                assert init.protocolVersion == "2025-11-25"
                assert init.serverInfo.name == "codex-local-mcp" and init.capabilities.tools.listChanged is False
                check_catalog(await session.list_tools(), init.protocolVersion, "full", init.instructions)
                await check_retired_calls(session)
                async with managed_test_broker(config):
                    await check_lazy_start(session, config)
                    await check_tool_errors(session, "codex_unknown", "invalid_arguments")
                await start_shared_broker(params, config, shared)
                skills = await prepare_project(session, project)
                start = {"workdir": str(project), "prompt": "approval", "skills": skills}
                task = body(await session.call_tool("codex_start", {**start, "operation_id": "sdk-start"}), "codex_start")
                same = body(await session.call_tool("codex_start", {**start, "operation_id": "sdk-start"}), "codex_start")
                assert task == same and task["operation_id"] == "sdk-start"
                # Only the fake-backed history adapter accepts the expired vocabulary.
                profile = "v0.4-full"
                old = params.model_copy(update={"args": [server_script(profile), *params.args[1:], "--tool-profile", profile]})
                async with stdio_client(old) as (old_read, old_write):
                    async with ClientSession(old_read, old_write, timeout, elicitation_callback=elicit) as legacy:
                        hello = await legacy.initialize()
                        assert hello.protocolVersion == init.protocolVersion
                        listing = await legacy.list_tools()
                        assert [t.model_dump(by_alias=True, mode="json", exclude_unset=True) for t in listing.tools] == (
                            archived_catalog(hello.protocolVersion, profile))
                        old_skills = body(await legacy.call_tool("codex_skills", {"task_id": task["id"]}))
                        assert not {"kind", "enabled_skills", "scope", "force_reload"} & old_skills.keys()
                        assert old_skills["data"][0]["skills"][0]["name"] == skills[0]
                        replay = body(await legacy.call_tool("codex_start", {**start, "request_id": "sdk-start"}), "codex_start")
                        pending = []
                        for summary in task["pending_requests"]:
                            row = summary.copy()
                            identity = row["pending_request_id"]
                            assert row["kind"] == "command_approval"
                            assert row.pop("response_tool") == "codex_respond"
                            assert row.pop("response_template") == {
                                "pending_request_id": identity, "response": {"decision": None}}
                            pending.append({**row, "detail_tool": "codex_review_request", "detail_arguments": {
                                "mode": "details", "pending_request_id": identity}})
                        assert replay == {**task, "pending_requests": pending}
                        await check_review(legacy, task["id"], reviewed, explicit=False)
                        await check_saved_history(session, config, task, reader=legacy, deferred=False)
                        assert len(reviewed) == 1
                async with stdio_client(core) as (peer_read, peer_write):
                    async with ClientSession(peer_read, peer_write, timeout) as peer:
                        assert (await peer.initialize()).protocolVersion == init.protocolVersion
                        retry = await peer.call_tool("codex_start", {**start, "operation_id": "sdk-start"})
                        assert body(retry, "codex_start") == task
                        await check_saved_history(session, config, task, reader=peer, deferred=False)
                        assert len(reviewed) == 1
                pin = await check_evidence(session, task)
                followup = body(await session.call_tool("codex_send", {"task_id": task["id"], "prompt": "approval",
                    "operation_id": "sdk-prompt"}))
                assert followup["turn_id"] != task["turn_id"]
                await check_review(session, task["id"], reviewed, explicit=True)
                old = body(await session.call_tool("codex_evidence", {"task_id": task["id"], "view": "result",
                    "result_id": pin}), "codex_evidence")["result"]
                assert old["turn_id"] == task["turn_id"] and old["result_id"] == pin
                await check_native_import(session, task)
                await check_organization(session, task)
                ids = {"task_id": task["id"], "operation_id": "sdk-invalid-review"}
                await check_invalid_arguments(session, "codex_review", {**ids, "commit": "a" * 40}, "commit", ids)
        async with stdio_client(core) as (read, write):
            async with ClientSession(read, write, timeout) as session:
                resumed = await session.initialize()
                assert resumed.protocolVersion == init.protocolVersion
                check_catalog(await session.list_tools(), init.protocolVersion, "core", resumed.instructions)
                await check_options(session, project, task["id"])
                await check_tool_errors(session, "codex_review", "tool_not_in_profile")
                await check_tool_errors(session, "codex_organize", "tool_not_in_profile")
    print(f"Official MCP SDK {version('mcp')}, negotiated MCP {init.protocolVersion}: "
          f"pre-install initialize, lazy startup, {len(TOOLS)} tool schemas, full and core errors, structured results, "
          "retired profiles and calls rejected, coding lifecycle, import assertions and retries, "
          "archived client replay, explicit review reads and forms, "
          "cross-profile saved output and image reads passed")


if __name__ == "__main__":
    asyncio.run(main())
