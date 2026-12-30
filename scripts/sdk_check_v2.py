#!/usr/bin/env python3
"""Exercise modern MCP over stdio with mcp==2.4.1 and a fake Codex process."""
import asyncio
import sys
from importlib.metadata import version
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp import Client, MCPError, Method, types
from mcp.client import ClientRequestContext
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from codex_local_mcp import __version__
from scripts.sdk_fixture import (RETIRED_NAMES, body, check_catalog, check_evidence, check_lazy_start, check_options,
                                 check_organization, check_retired_profiles, check_saved_history, history_read,
                                 prepare_project, sdk_bridge, start_shared_broker, wait_status)
from scripts.sdk_tasks import GET, UPDATE, CANCEL, Handle, Report, TaskId, TaskUpdate, Tasks, poll
from tests.helpers import read_fake_history, stop_test_broker

PROTOCOL = "2026-07-28"
CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
TASKS = {"extensions": {Tasks.identifier: {}}}
FORMS = {"elicitation": {"form": {}}}


def reject(model, fields, defect):
    try:
        model.model_validate(fields, by_name=False)
    except ValidationError:
        return
    raise AssertionError(f"{model.__name__} accepted {defect}")


def check_required_fields(raw):
    """Exercise the test extension's parser on malformed copies of live replies."""
    model = Handle if raw["resultType"] == "task" else Report
    required = ["taskId", "ttlMs", "resultType"]
    if model is Handle:
        reject(Handle, {**raw, "status": "input_required"}, "an input round on a handle without forms")
    if model is Report and raw["status"] in ("input_required", "completed"):
        required.append("inputRequests" if raw["status"] == "input_required" else "result")
    if model is Report and raw["status"] == "input_required":
        assert raw["inputRequests"]
        reject(Report, {**raw, "inputRequests": {}}, "an empty Tasks input round")
        reject(TaskUpdate, {"taskId": raw["taskId"], "inputResponses": {}}, "an empty Tasks update")
    else:
        assert "inputRequests" not in raw
    for field in required:
        reject(model, {k: v for k, v in raw.items() if k != field}, f"a response missing {field}")


class Probe:
    """Vary only the capabilities on the SDK's outgoing requests, on one transport."""

    def __init__(self):
        self.tasks = Tasks()
        self.capabilities = TASKS | FORMS
        self.sent = []
        self.reviewed = []
        self.decision = "decline"

    def client(self, server, *, mode="auto"):
        return Client(server, mode=mode, extensions=[self.tasks], middleware=[self.observe],
            read_timeout_seconds=30, elicitation_callback=self.elicit,
            elicitation_capabilities=types.ElicitationCapability(form=types.FormElicitationCapability()))

    async def observe(self, message, call_next):
        # A silent fallback to initialize, or a missing SDK metadata stamp, fails here.
        if message.method == "server/discover" and message.meta["io.modelcontextprotocol/protocolVersion"] == "2099-01-01":
            return await call_next(message)
        assert message.meta["io.modelcontextprotocol/protocolVersion"] == PROTOCOL
        assert message.meta[CAPABILITIES] == TASKS | FORMS
        request = message.with_meta({CAPABILITIES: self.capabilities})
        self.sent.append(request)
        raw = await call_next(request)
        assert raw["_meta"]["io.modelcontextprotocol/serverInfo"] == {
            "name": "codex-local-mcp", "version": __version__}
        if raw["resultType"] == "task":
            assert "extensions" in self.capabilities and message.method == "tools/call"
        elif raw["resultType"] == "input_required":
            assert "elicitation" in self.capabilities and message.method == "tools/call" and raw["inputRequests"]
        else:
            assert raw["resultType"] == "complete"
        if raw["resultType"] == "task" or message.method == "tasks/get":
            check_required_fields(raw)
        return raw

    async def elicit(self, context, params):
        assert params.mode == "form" and "printf fixture" in params.message
        answer = {"decision": self.decision}
        Draft202012Validator(params.requested_schema).validate(answer)
        self.reviewed.append((context.request_id, params.message))
        return types.ElicitResult(action="accept", content=answer)


async def protocol_error(request, rpc_code, code):
    try:
        await request
    except MCPError as exc:
        assert exc.code == rpc_code and exc.data["ok"] is False, exc
        assert exc.data["error"]["code"] == code and exc.data["error"]["next_steps"], exc
        return exc.data
    raise AssertionError(f"Expected MCP error {rpc_code} ({code})")


async def discovery(client, probe, profile):
    assert [m.method for m in probe.sent] == ["server/discover"]
    assert client.protocol_version == PROTOCOL and client.session.initialize_result is None
    info = client.session.discover_result
    assert PROTOCOL in info.supported_versions and info.capabilities.tools is not None
    assert info.capabilities.extensions == TASKS["extensions"]
    assert info.ttl_ms == 0 and info.cache_scope == "private"
    listing = await client.list_tools()
    check_catalog(listing, PROTOCOL, profile, info.instructions)
    assert listing.ttl_ms == 0 and listing.cache_scope == "private" and listing.next_cursor is None
    for name in RETIRED_NAMES:
        await protocol_error(client.call_tool(name, {}), -32602, "invalid_arguments")
    invalid = body(await client.call_tool("codex_prompt_human", {"request_id": "R"}), failed=True)["error"]
    assert invalid["code"] == "invalid_arguments" and "pending_request_id" in invalid["message"]
    assert not invalid["ids"] and not probe.reviewed and not probe.tasks.resolved


async def check_errors(client, profile):
    data = await protocol_error(client.session.send_discover("2099-01-01"), -32022, "mcp_version_unsupported")
    assert data["requested"] == "2099-01-01" and PROTOCOL in data["supported"]
    bad = body(await client.call_tool("codex_list", {"limit": 0}), failed=True)["error"]
    assert bad["code"] == "invalid_arguments" and "limit" in bad["message"] and bad["next_steps"]
    await protocol_error(client.call_tool("codex_unknown", {}), -32602, "invalid_arguments")
    if profile == "core":
        error = await protocol_error(client.call_tool("codex_review", {}), -32602, "tool_not_in_profile")
        assert "--tool-profile full" in str(error["error"])
        await protocol_error(client.call_tool("codex_list", {"source": "native", "project_id": "P"}),
                             -32602, "tool_not_in_profile")
        await protocol_error(client.call_tool("codex_import", {}), -32602, "tool_not_in_profile")
        await protocol_error(client.call_tool("codex_organize", {}), -32602, "tool_not_in_profile")
    for name in ("tasks/list", "tasks/result"):
        unsupported = Method(name, types.RequestParams, types.EmptyResult)
        await protocol_error(client.request(unsupported, types.RequestParams()), -32601, "unsupported_task_operation")
    await protocol_error(client.request(GET, TaskId(task_id="0" * 32)), -32602, "not_found")


async def begin(client, probe, project):
    skills = await prepare_project(client, project)
    args = {"workdir": str(project), "prompt": "approval", "operation_id": "sdk-start", "skills": skills}
    handle = await client.session.call_tool("codex_start", args, allow_claimed=True)
    assert isinstance(handle, Handle) and handle.status == "working" and handle.ttl_ms is None
    assert handle.poll_interval_ms > 0
    probe.capabilities = {}
    error = await protocol_error(client.request(GET, TaskId(task_id=handle.task_id)),
                                 -32021, "mcp_capability_required")
    assert error["requiredCapabilities"] == TASKS
    probe.capabilities = TASKS
    waiting = await poll(client, handle, "working", pending=True)
    assert waiting.input_requests is None and waiting.status_message
    proposal, = waiting.meta["codex-local-mcp/pendingRequests"]
    update = TaskUpdate(task_id=handle.task_id, input_responses={proposal["input_key"]:
        types.ElicitResult(action="accept", content={"decision": "accept"})})
    await protocol_error(client.request(UPDATE, update), -32602, "human_review_required")
    probe.capabilities = TASKS | FORMS
    pending = await poll(client, handle, "input_required")
    key, = pending.input_requests
    assert proposal["pending_request_id"] in pending.input_requests[key].params.message
    return handle, key


async def finish(client, probe, handle, key):
    # Pin the version without discovery. The SDK may list tools *after* the
    # first call to validate its successful result against the output schema.
    listing = body(await client.call_tool("codex_list", {}), "codex_list")
    assert listing["source"] == "bridge" and listing["next_cursor"] is None
    task, = listing["tasks"]
    assert probe.sent[0].method == "tools/call" and all(m.method != "server/discover" for m in probe.sent)
    assert handle.task_id not in (task["id"], task["thread_id"], task["turn_id"])
    waiting = await poll(client, handle, "input_required")
    request = waiting.input_requests[key]
    context = ClientRequestContext(session=client.session, request_id=key)
    probe.decision = "accept"
    answer = await client.session.dispatch_input_request(context, request)
    probe.decision = "decline"
    assert isinstance(answer, types.ElicitResult) and probe.reviewed == [(key, request.params.message)]
    update = TaskUpdate(task_id=handle.task_id, input_responses={key: answer})
    # An issued key alone must not authorize acceptance after capability loss.
    probe.capabilities = TASKS
    await protocol_error(client.request(UPDATE, update), -32602, "human_review_required")
    probe.capabilities = TASKS | FORMS
    await client.request(UPDATE, update)
    done = await poll(client, handle, "completed")
    assert done.ttl_ms > 0
    await check_terminal_result(client, task, done)
    await check_evidence(client, task)
    page = body(await client.call_tool("codex_list", {"source": "native", "project_id": task["project_id"]}),
                "codex_list")
    thread, = page["sessions"]
    assert page["source"] == "native" and thread["thread_id"] == thread["id"] == task["thread_id"]
    args = {"project_id": task["project_id"], "thread_id": thread["thread_id"], "confirm_stopped": True,
            "operation_id": "sdk-reuse"}
    reused = body(await client.call_tool("codex_import", args), "codex_import")
    assert reused["already_registered"] and reused["id"] == task["id"]
    assert body(await client.call_tool("codex_import", args), "codex_import") == reused
    return task, done


async def check_terminal_result(client, task, done):
    await client.session.validate_tool_result("codex_start", done.result)
    result = body(done.result, "codex_start")
    assert result["operation_id"] == "sdk-start"
    assert result["native_execution"] == {"status": "completed", "task_id": task["id"],
                                          "thread_id": task["thread_id"], "turn_id": task["turn_id"]}
    assert result["status"] == result["turn_status"] == "completed"
    assert all(result[key] == task[key] for key in ("id", "thread_id", "turn_id"))
    assert result["summary"] == "Fixture summary: approval" and not result["summary_truncated"]
    pinned = body(await client.call_tool("codex_evidence", {"task_id": task["id"], "view": "result",
        "turn_id": task["turn_id"], "result_id": result["result_id"]}), "codex_evidence")["result"]
    assert pinned["status"] == "completed" and pinned["revision"] == result["result_revision"]
    assert pinned["agent_claims"][-1]["reported"]["text"] == result["summary"]
    assert pinned["evidence_completeness"]["complete"] == result["evidence_complete"]
    assert pinned["evidence_completeness"]["gaps"] == result["evidence_gaps"]
    assert pinned["counts"]["artifacts"] == result["artifact_count"] == len(result["artifacts"])


async def inline_review(client, probe, task_id):
    probe.capabilities = {}
    sent = body(await client.call_tool("codex_send", {"task_id": task_id, "prompt": "approval",
                                                        "operation_id": "sdk-inline"}))
    current = await wait_status(client, task_id, "waiting")
    assert current["turn_id"] == sent["turn_id"]
    request_id = current["pending_requests"][0]["id"]
    args = {"pending_request_id": request_id}
    name = "codex_prompt_human"
    prior = len(probe.reviewed)
    passive = body(await client.call_tool(name, args), name)
    assert passive["status"] == "pending" and passive["next_step"] and len(probe.reviewed) == prior

    probe.capabilities = FORMS
    details = current["pending_requests"][0]["detail_arguments"]
    assert details == {**args, "view": "details"}
    page = body(await client.call_tool("codex_requests", details), "codex_requests")
    assert page["detail_offset"] == 0 and page["detail_complete"] and len(probe.reviewed) == prior
    issued = await client.session.call_tool(name, args, allow_input_required=True)
    assert isinstance(issued, types.InputRequiredResult) and issued.request_state
    key, = issued.input_requests
    assert request_id in issued.input_requests[key].params.message
    dismiss = {"request_state": issued.request_state, "input_responses": {key: types.ElicitResult(action="cancel")}}
    await protocol_error(client.call_tool("codex_requests", details, **dismiss), -32602, "invalid_arguments")
    probe.capabilities = {}
    await protocol_error(client.call_tool(name, args, **dismiss), -32602, "human_review_required")
    probe.capabilities = FORMS
    assert body(await client.call_tool(name, args, **dismiss))["status"] == "pending"
    await protocol_error(client.call_tool(name, args, **dismiss), -32602, "stale_request")

    # Let the SDK drive the complete form exchange, including the retry, itself.
    start = len(probe.sent)
    response = body(await client.call_tool(name, args), name)
    first, second = probe.sent[start:]
    assert first.params["arguments"] == second.params["arguments"] == args
    assert "requestState" not in first.params and second.params["requestState"] != issued.request_state
    assert len(probe.reviewed) == prior + 1 and request_id in probe.reviewed[-1][1]
    assert set(second.params["inputResponses"]) == {probe.reviewed[-1][0]}
    receipt = response["receipt"]
    assert response["status"] == "sent" and receipt["pending_request_id"] == request_id
    assert receipt["one_shot"] and receipt["decision_source"] == "host_elicitation"
    assert receipt["decision"] == "decline" and receipt["turn_id"] == sent["turn_id"]
    done = await wait_status(client, task_id, "completed")
    assert done["summary"] == "Fixture summary: approval"
    return done["turn_id"]


async def failure_and_cancel(client, probe, task_id):
    probe.capabilities = TASKS
    # A native failure completes with an error tool result.
    result = await client.call_tool("codex_send", {"task_id": task_id, "prompt": "fail",
                                                    "operation_id": "sdk-failure"})
    failure, = probe.tasks.resolved
    assert failure.result == result
    failed = body(result, "codex_send", failed=True)
    assert failed["native_execution"]["status"] == "failed" and failed["error"]["code"] == "native_rejected"
    assert failed["native_execution"]["task_id"] == task_id and failed["operation_id"] == "sdk-failure"
    assert failed["status"] == failed["turn_status"] == "failed" and failed["native_error"]["message"] == "Fixture failure"
    assert failed["summary"] == "Fixture summary: fail" and failed["result_id"]

    args = {"task_id": task_id, "prompt": "hold", "operation_id": "sdk-cancel"}
    handle = await client.session.call_tool("codex_send", args, allow_claimed=True)
    assert isinstance(handle, Handle) and handle.status == "working"
    replay = await client.session.call_tool("codex_send", args, allow_claimed=True)
    assert replay.task_id == handle.task_id
    await poll(client, handle, "working")
    await client.request(CANCEL, TaskId(task_id=handle.task_id))
    cancelled = await poll(client, handle, "cancelled")
    assert cancelled.result is None and cancelled.error is None
    await client.request(CANCEL, TaskId(task_id=handle.task_id))
    interrupted = await wait_status(client, task_id, "interrupted")
    return failure, cancelled, interrupted["turn_id"]


async def descendant_inputs():
    """Check the first Tasks poll after the separate inbox discovers a grandchild."""
    async with sdk_bridge("2.4.1") as (project, config, server):
        probe = Probe()
        async with probe.client(server) as client:
            await check_lazy_start(client, config)
            body(await client.call_tool("codex_projects", {"action": "create", "path": str(project)}))
            args = {"workdir": str(project), "prompt": "native_grandchildren", "operation_id": "sdk-family"}
            handle = await client.session.call_tool("codex_start", args, allow_claimed=True)
            assert isinstance(handle, Handle)
            async with asyncio.timeout(25):
                while not (rows := body(await client.call_tool("codex_requests", {}))["requests"]):
                    await asyncio.sleep(0.05)
            request, = rows
            assert len({request["task_id"], request["parent_task_id"], request["root_task_id"]}) == 3
            probe.capabilities = TASKS
            query = TaskId(task_id=handle.task_id)
            passive = await client.request(GET, query)
            assert passive.status == "working" and passive.input_requests is None
            assert "codex_requests view=details" in passive.status_message
            detail, = passive.meta["codex-local-mcp/pendingRequests"]
            assert detail["task_id"] == request["task_id"] and detail["pending_request_id"] == request["id"]
            probe.capabilities = TASKS | FORMS
            pending = await client.request(GET, query)
            key, = pending.input_requests
            assert request["id"] in pending.input_requests[key].params.message
            context = ClientRequestContext(session=client.session, request_id=key)
            answer = await client.session.dispatch_input_request(context, pending.input_requests[key])
            assert probe.reviewed == [(key, pending.input_requests[key].params.message)]
            update = TaskUpdate(task_id=handle.task_id, input_responses={key: answer,
                "0" * 32: types.ElicitResult(action="accept", content={"decision": "accept"})})
            await client.request(UPDATE, update)
            await protocol_error(client.request(UPDATE, update), -32602, "stale_request")
            done = body((await poll(client, handle, "completed")).result)
            assert done["native_execution"]["task_id"] == request["root_task_id"]
            owner = body(await client.call_tool("codex_get", {"task_id": request["task_id"], "view": "permissions"}))
            receipt, = owner["decision_receipts"]
            assert receipt["pending_request_id"] == request["id"] and receipt["decision"] == "decline"
            assert receipt["one_shot"] and receipt["decision_source"] == "host_elicitation"
            assert (await stop_test_broker(config))["stopped"]
        history = read_fake_history(config.state_dir)
        assert len(history) == 3 and all(len(thread["turns"]) == 1 for thread in history.values())
        child_turn, = history[receipt["thread_id"]]["turns"]
        assert child_turn["id"] == receipt["turn_id"] and child_turn["fixture_response"] == {"decision": "decline"}


async def main():
    async with sdk_bridge("2.4.1") as (project, config, server):
        await check_retired_profiles(server, config)
        core = server.model_copy(update={"args": [*server.args, "--tool-profile", "core"]})
        initial_core = Probe()
        async with initial_core.client(core) as client:
            await discovery(client, initial_core, "core")
            assert not config.state_dir.exists()
        first = Probe()
        async with first.client(server) as client:
            await discovery(client, first, "full")
            await check_lazy_start(client, config, native_version="0.180.0")
            await check_errors(client, "full")
            assert (await stop_test_broker(config))["stopped"]
            pid = await start_shared_broker(server)
            handle, key = await begin(client, first, project)
        second = Probe()
        async with second.client(server, mode=PROTOCOL) as client:
            task, done = await finish(client, second, handle, key)
            # Saved reads stay ordinary tool results even with Tasks and
            # forms active. The original execution remains immutable.
            reader = Probe()
            async with reader.client(core) as peer:
                link = await check_saved_history(client, config, task, reader=peer, deferred=True)
            assert not reader.reviewed and len(second.reviewed) == 1
            assert not reader.tasks.resolved and not second.tasks.resolved
            assert await client.request(GET, TaskId(task_id=handle.task_id)) == done
            inline_turn = await inline_review(client, second, task["id"])
            failed, cancelled, interrupted_turn = await failure_and_cancel(client, second, task["id"])
            await check_organization(client, task)

        stopped = await stop_test_broker(config)
        assert stopped["stopped"] and stopped["pid"] == pid
        third = Probe()
        async with third.client(core) as client:
            await discovery(client, third, "core")
            await history_read(client, link, expired=True)
            for previous in (done, failed, cancelled):
                recovered = await client.request(GET, TaskId(task_id=previous.task_id))
                assert recovered == previous
                if previous is done:
                    await check_terminal_result(client, task, recovered)
            await check_errors(client, "core")
            await check_options(client, project, task["id"])
            body(await client.call_tool("codex_list", {"limit": 1}))
            assert (await stop_test_broker(config))["stopped"]

        # Count actual native turns independently of all bridge responses.
        history = read_fake_history(config.state_dir)
        assert set(history) == {task["thread_id"]}
        turns = history[task["thread_id"]]["turns"]
        failed_turn = failed.result.structured_content["native_execution"]["turn_id"]
        assert [(turn["id"], turn["status"]) for turn in turns] == [
            (task["turn_id"], "completed"), (inline_turn, "completed"),
            (failed_turn, "failed"), (interrupted_turn, "interrupted")]
        assert [turn["fixture_response"] for turn in turns[:2]] == [{"decision": "accept"}, {"decision": "decline"}]
    await descendant_inputs()
    print(f"Official MCP SDK {version('mcp')}, MCP {PROTOCOL} with test Tasks extension passed "
          "pre-install discovery, lazy startup, direct calls, both profiles, retired profiles and calls rejected, "
          "errors, capability changes, "
          "forms, completion, failure, cancellation, shared broker reconnect and restart with four native turns, "
          "cross-profile deferred history, stale cursors and images, plus grandchild review and mixed input "
          "responses with three separate native turns")


if __name__ == "__main__":
    asyncio.run(main())
