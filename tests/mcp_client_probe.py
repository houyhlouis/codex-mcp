"""Run the 0.180.0 Codex MCP client against a synthetic task and the real stdio bridge.

Run python -m tests.mcp_client_probe --codex /absolute/path/to/codex.
All App Server threads are ephemeral. Responses API output is canned
locally. Only the temporary home opts into the experimental modern MCP client.
"""

import argparse
import asyncio
import json
import os
import tempfile
import uuid
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_SERVER, META_VERSION
from codex_local_mcp.operation_contracts import PUBLIC_OPERATIONS
from codex_local_mcp.probe_environment import probe_environment
from codex_local_mcp.protocol_tasks import POLL_INTERVAL_MS
from codex_local_mcp.tools import TOOLS, validate
from scripts.protocol_stdio import OVERRIDES, stop_process


VERSION = "0.180.0"
CONFIG = """
model_provider = "offline"
model = "offline"
model_providers.offline = {{name="offline", base_url="{url}/v1", wire_api="responses", requires_openai_auth=false}}
feedback.enabled = false
# This synthetic MCP conversation has no repository instructions.
project_doc_max_bytes = 0
features.mcp_2026_07_28 = true
features.hooks = false
features.shell_tool = false
features.shell_snapshot = false
mcp_oauth_credentials_store = "file"
"""
HTTP_SERVER = 'mcp_servers.fixture = {{url="{url}/mcp", required=true}}\n'
TOOL = {"name": "long_job", "description": "Synthetic task",
        "inputSchema": {"type": "object", "properties": {"job": {"type": "string"}}, "required": ["job"]},
        "annotations": {"readOnlyHint": True, "openWorldHint": False}}
FORM = {"mode": "form", "message": "Choose a color",
        "requestedSchema": {"type": "object", "properties": {"color": {"type": "string"}}, "required": ["color"]}}
ANSWER = {"action": "accept", "content": {"color": "blue"}}
OUTPUT = "Synthetic result for blue"
PROGRESS = {"finish": ["Accepted", "Checking inputs", "Choose a color"],
            "stop": ["Accepted", "Waiting for cancellation"]}


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def check_parameters(tools):
    """Verify the provider-facing shapes after Codex translates the actual catalog.

    The client can omit bounds, defaults and conditional constraints. Our
    server checks those independently. Missing references, incorrect primitive
    types or discarded field guidance would make valid calls hard to produce.
    """
    received = {tool["name"]: tool["parameters"] for tool in tools}
    for descriptor in TOOLS:
        name = descriptor["name"]
        source, target = descriptor["inputSchema"], received[name]
        check(source["properties"].keys() == target["properties"].keys(), f"{name}: changed fields")
        for field, schema in source["properties"].items():
            actual = target["properties"][field]
            check(actual.get("description") == schema.get("description"), f"{name}.{field}: lost guidance")
            if "const" in schema and type(schema["const"]) is bool:
                check(actual.get("type") == "boolean" and actual.get("enum") == [True],
                      f"{name}.{field}: confirmation must remain boolean true")
        for choice in PUBLIC_OPERATIONS[name].choices.values():
            validate(choice.example, source)
            validate(choice.example, target)
        if name == "codex_events":
            # A projected oneOf can accept an unfiltered scan while
            # rejecting single-task journals and global continuations.
            for args in ({"task_id": "T1", "after": 1, "event_seq": 2, "event_offset": 1},
                         {"view": "compact", "task_id": "T1", "include_descendants": False},
                         {"view": "outcome", "task_id": "T1"},
                         {"view": "outcome", "tasks_cursor": "next"},
                         {"view": "outcome", "task_ids": ["T1", "T2"]}):
                validate(args, source)
                validate(args, target)

    # Include nested controls absent from the minimal registry examples.
    plan = received["codex_plans"]
    spec = plan["properties"]["spec"]["properties"]
    check(spec["version"].get("type") == "integer" and spec["version"].get("enum") == [1],
          "Plan version must remain integer 1")
    settings = spec["nodes"]["items"]["properties"]["settings"]
    controls = {"access": "read", "approval_mode": "ask", "collaboration_mode": "plan",
                "model": "small", "effort": "low", "service_tier": "priority"}
    check(settings.get("additionalProperties") is False and settings["properties"].keys() == controls.keys(),
          "Plan settings must retain the six closed controls")
    sample = PUBLIC_OPERATIONS["codex_plans"].choices["validate"].example["spec"]
    start, review = sample["nodes"]
    graph = {**sample, "nodes": [{**start, "settings": controls, "handoff": False}, review]}
    validate({"action": "validate", "spec": graph}, plan)
    validate({"action": "submit", "spec": graph, "operation_id": "probe"}, plan)
    for follow in ({**review, "prompt": ""}, {**review, "action": "send", "prompt": "Check"}):
        validate({"action": "validate", "spec": {**graph, "nodes": [start, follow]}}, plan)
    options = received["codex_options"]
    check(options["properties"]["kind"].get("enum") == ["models", "skills", "capabilities"],
          "codex_options: lost the available choices")
    check(options["properties"]["force_reload"].get("type") == "boolean", "Skill reload must remain boolean")
    validate({"kind": "models", "cursor": "opaque", "limit": 200}, options)
    for scope in ({"project_id": "P"}, {"workdir": "/work"}, {"task_id": "T"}):
        validate({"kind": "skills", "force_reload": False, **scope}, options)
    task = {"task_id": "T1", "operation_id": "probe"}
    organize = received["codex_organize"]
    check("action" in organize.get("required", []) and
          organize["properties"]["action"].get("enum") == ["rename", "archive", "restore"],
          "codex_organize: the action must remain explicit")
    validate({**task, "action": "rename", "name": "Inspection"}, organize)
    validate({**task, "scope": "next", "access": "read", "approval_mode": "ask", "budget": {"max_turns": 1}},
             received["codex_settings"])
    validate({**task, "mode": "delegate", "prompt": "Inspect", "contract": {"version": 1, "id": "check",
              "ttl_seconds": 600, "constraints": ["Read only"]}}, received["codex_send"])
    decision = {"version": 1, "id": "check", "context_hash": "0" * 64}
    for response in ({"text": "Use the first option", "decision": decision},
                     {"permissions": None}, {"permissions": False}, {"permissions": []},
                     {"action": "decline", "content": None}):
        validate({"pending_request_id": "R1", "response": response}, received["codex_respond"])


def verify_config(config, url, *, stdio=None):
    """Check the effective config before allowing thread startup to load tools."""
    limit = config.get("project_doc_max_bytes")
    check(type(limit) is int and limit == 0, "Project instruction discovery must be disabled in the temporary probe home")
    provider = config["model_providers"]["offline"]
    servers = config["mcp_servers"]
    check(config["model_provider"] == config["model"] == "offline" and provider["base_url"] == url + "/v1"
          and provider["requires_openai_auth"] is False and not any(provider.get(key) for key in (
              "env_key", "experimental_bearer_token", "auth", "gateway_oauth", "aws", "credential_file",
              "http_headers", "env_http_headers", "model_catalog_url", "usage_url")), "Unexpected provider configuration")
    if stdio is None:
        check(set(servers) == {"fixture"} and servers["fixture"]["url"] == url + "/mcp"
              and not any(servers["fixture"].get(key) for key in ("command", "bearer_token_env_var", "http_headers",
                                                                  "env_http_headers")), "Unexpected MCP configuration")
    else:
        check(set(servers) == set(stdio) and all(
            all(servers[name].get(key) == value for key, value in expected.items())
            and not any(servers[name].get(key) for key in ("url", "env_vars", "bearer_token_env_var", "http_headers",
                                                          "env_http_headers"))
            for name, expected in stdio.items()), "Unexpected stdio bridge configuration")
    check(config["sandbox_mode"] == "read-only" and config["analytics"]["enabled"] is False
          and config["features"]["mcp_2026_07_28"] is True and not config.get("notify")
          and all(config["features"][feature] is False for feature in ("apps", "plugins", "hooks", "shell_tool")),
          "Unexpected tool or sandbox configuration")


class Fixture:
    """One private loopback listener serves both sides of the scripted exchange."""

    def __init__(self):
        self.prefix = "/" + uuid.uuid4().hex
        self.responses = self.polls = self.updates = self.cancel_polls = 0
        self.calls = []
        self.cancelled = asyncio.Event()

    def provider(self, request):
        self.responses += 1
        check(request["model"] == "offline" and self.responses <= 3, "Unexpected provider request")
        if self.responses == 2:
            output = request["input"][-1]
            check(output["type"] == "function_call_output" and output["call_id"] == "finish"
                  and OUTPUT in json.dumps(output["output"]), "Tool result did not reach the provider")
            item = {"type": "message", "id": "msg_done", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}]}
        else:
            job = "finish" if self.responses == 1 else "stop"
            check(any(tool["name"] == "mcp__fixture" and any(t["name"] == TOOL["name"] for t in tool["tools"])
                      for tool in request["tools"]), "Synthetic MCP tool missing from the model request")
            check_parameters(next(tool["tools"] for tool in request["tools"] if tool["name"] == "mcp__fixture"))
            item = {"type": "function_call", "id": "fc_" + job, "call_id": job, "namespace": "mcp__fixture",
                    "name": TOOL["name"], "arguments": json.dumps({"job": job})}
        return self.events(item)

    def events(self, item):
        response_id = "resp_" + str(self.responses)
        events = [{"type": "response.created", "response": {"id": response_id}},
                  {"type": "response.output_item.added", "item": item, "output_index": 0},
                  {"type": "response.output_item.done", "item": item, "output_index": 0},
                  {"type": "response.completed", "response": {"id": response_id, "output": [item]}}]
        return "".join("data: " + json.dumps(e) + "\n\n" for e in events).encode()

    def mcp(self, request):
        method, params = request["method"], request["params"]
        meta = params["_meta"]
        check(meta[META_VERSION] == MCP_MODERN_VERSION and meta["io.modelcontextprotocol/clientInfo"]["version"] == VERSION,
              "Unexpected Codex client or MCP version")
        complete = {"resultType": "complete"}
        if method == "server/discover":
            return {**complete, "capabilities": {"extensions": {MCP_TASKS_EXTENSION: {}}, "tools": {}},
                    "supportedVersions": [MCP_MODERN_VERSION], "ttlMs": 0, "cacheScope": "private"}
        if method == "tools/list":
            # Only long_job can be called. The bridge descriptors are used
            # solely to check the projection to the local synthetic provider.
            return {**complete, "tools": [TOOL, *TOOLS], "ttlMs": 0, "cacheScope": "private"}
        check(MCP_TASKS_EXTENSION in meta[META_CAPABILITIES]["extensions"], "Tasks extension not negotiated")
        job = meta["callId"]
        check(job in PROGRESS, "Unexpected tool call identity")
        # Use the same advertised interval as bridge stdio. A 50 ms timer
        # can trigger another read while the synthetic user is still answering.
        seed = {"taskId": "task-" + job, "status": "working", "createdAt": "2026-01-01T00:00:00Z",
                "lastUpdatedAt": "2026-01-01T00:00:00Z", "ttlMs": None, "pollIntervalMs": POLL_INTERVAL_MS}
        if method == "tools/call":
            check(job not in self.calls and params["name"] == TOOL["name"] and params["arguments"] == {"job": job},
                  "Original tool call was repeated or changed")
            self.calls.append(job)
            return {"resultType": "task", **seed, "statusMessage": PROGRESS[job][0]}
        check(self.calls and self.calls[-1] == job and params["taskId"] == seed["taskId"], "Wrong task handle")
        if job == "stop":
            if method == "tasks/get" and not self.cancelled.is_set():
                self.cancel_polls += 1
                return {**complete, **seed, "statusMessage": PROGRESS[job][1]}
            check(method == "tasks/cancel" and self.cancel_polls and not self.cancelled.is_set(),
                  "Expected a single cancellation of the active task")
            self.cancelled.set()
            return complete
        if method == "tasks/update":
            check(self.polls == 3 and not self.updates and params["inputResponses"] == {"color": ANSWER},
                  "Unexpected or repeated task input")
            self.updates += 1
            return complete
        check(method == "tasks/get", "Expected a poll of the first task")
        self.polls += 1
        if self.polls == 1:
            return None  # One transient HTTP 503 on a read, never on tools/call.
        if self.polls == 2:
            return {**complete, **seed, "statusMessage": PROGRESS[job][1]}
        if self.polls == 3:
            return {**complete, **seed, "status": "input_required", "statusMessage": PROGRESS[job][2],
                    "inputRequests": {"color": {"method": "elicitation/create", "params": FORM}}}
        check(self.polls == 4 and self.updates == 1,
              f"Expected one final poll after input, observed {self.polls} polls and {self.updates} updates")
        return {**complete, **seed, "status": "completed",
                "result": {**complete, "content": [{"type": "text", "text": OUTPUT}]}}

    async def serve(self, reader, writer):
        # Only accept the small, fixed-length POSTs emitted by this local
        # client. Never log headers, provider inputs or native payloads.
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            first, *fields = head.splitlines()
            verb, path, _ = first.decode("ascii").split()
            headers = {k.lower(): v.strip() for k, _, v in (f.partition(b":") for f in fields if f)}
            length = int(headers.get(b"content-length", b"0"))
            check(verb == "POST" and 0 < length <= 4 * 1024 * 1024 and b"authorization" not in headers,
                  "Unexpected HTTP request or credentials")
            request = json.loads(await reader.readexactly(length))
            status, content_type = "200 OK", "application/json"
            if path == self.prefix + "/v1/responses":
                body, content_type = self.provider(request), "text/event-stream"
            else:
                check(path == self.prefix + "/mcp", "Unexpected loopback path")
                result = self.mcp(request)
                if result is None:
                    status, body = "503 Service Unavailable", b"{}"
                else:
                    result["_meta"] = {META_SERVER: {"name": "fixture", "version": "1"}}
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
            writer.write((f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n"
                          f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()


class Client:
    def __init__(self, process):
        self.process = process
        self.serial = 0
        self.events = deque()

    async def send(self, message):
        self.process.stdin.write(json.dumps(message).encode() + b"\n")
        await self.process.stdin.drain()

    async def read(self):
        raw = await self.process.stdout.readline()
        check(raw, "App Server exited early")
        frame = json.loads(raw)
        check("error" not in frame and frame.get("method") != "error", "App Server reported an error")
        return frame

    async def call(self, method, params):
        self.serial += 1
        await self.send({"id": self.serial, "method": method, "params": params})
        while True:
            frame = await self.read()
            if "method" in frame:
                self.events.append(frame)  # Turn events may precede the acknowledgement.
                continue
            check(frame["id"] == self.serial, "Mismatched App Server reply")
            return frame["result"]

    async def start(self, root, env, url, *, stdio=None):
        hello = await self.call("initialize", {"clientInfo": {"name": "offline", "version": "1"},
                                               "capabilities": {"experimentalApi": True}})
        check(Path(hello["codexHome"]) == Path(env["CODEX_HOME"]), "App Server home was not isolated")
        await self.send({"method": "initialized", "params": {}})
        verify_config((await self.call("config/read", {"includeLayers": False}))["config"], url, stdio=stdio)
        result = await self.call("thread/start", {"cwd": str(root), "ephemeral": True, "model": "offline",
                                "modelProvider": "offline", "approvalPolicy": "on-request", "approvalsReviewer": "user"})
        check(result["thread"]["ephemeral"] and result["modelProvider"] == result["model"] == "offline"
              and result["sandbox"]["type"] == "readOnly" and result["sandbox"]["networkAccess"] is False,
              "Unexpected native scope or provider")
        check(result.get("instructionSources", []) == [], "Unexpected project instructions in a disposable session")
        self.thread = result["thread"]["id"]

    async def turn(self, job):
        result = await self.call("turn/start", {"threadId": self.thread, "input": [{"type": "text", "text": job}]})
        turn = result["turn"]["id"]
        started = completed = answered = interrupted = False
        progress = []
        while True:
            frame = self.events.popleft() if self.events else await self.read()
            method, params = frame["method"], frame.get("params", {})
            if method == "turn/completed":
                expected = "completed" if job == "finish" else "interrupted"
                check(params["threadId"] == self.thread and params["turn"]["id"] == turn
                      and params["turn"]["status"] == expected, "Unexpected native turn completion")
                break
            if "id" in frame:
                check(job == "finish" and started and not answered and method == "mcpServer/elicitation/request"
                      and params["serverName"] == "fixture" and params["threadId"] == self.thread
                      and params["turnId"] == turn and all(params.get(k) == v for k, v in FORM.items()),
                      "Unexpected native request, refusing to answer")
                answered = True
                await self.send({"id": frame["id"], "result": ANSWER})
            elif method == "item/mcpToolCall/progress":
                check(started and not completed and params["threadId"] == self.thread and params["turnId"] == turn
                      and params["itemId"] == job, "Progress is not bound to the active MCP item")
                progress.append(params["message"])
                if job == "stop" and progress == PROGRESS[job]:
                    await self.call("turn/interrupt", {"threadId": self.thread, "turnId": turn})
                    interrupted = True
            elif method in ("item/started", "item/completed") and params["item"]["type"] == "mcpToolCall":
                item = params["item"]
                check(params["threadId"] == self.thread and params["turnId"] == turn and item["id"] == job
                      and item["server"] == "fixture" and item["tool"] == TOOL["name"], "Wrong MCP item identity")
                if method == "item/started":
                    check(not started, "Duplicate MCP item")
                    started = True
                elif job == "finish":
                    check(started and not completed and item["status"] == "completed"
                          and item["result"]["content"] == [{"type": "text", "text": OUTPUT}], "Wrong tool output")
                    completed = True
        check(progress == PROGRESS[job], "Missing or unexpected progress notification")
        check((answered and completed) if job == "finish" else interrupted, "Incomplete native interaction")
        return progress


@asynccontextmanager
async def connection(binary, root, env, fixture, *, stdio=None):
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("Supply an absolute path to a trusted Codex executable")
    process = None
    try:
        async with asyncio.timeout(90 if stdio else 45), asyncio.TaskGroup() as handlers:
            def accept(reader, writer):
                handlers.create_task(fixture.serve(reader, writer))

            server = await asyncio.start_server(accept, "127.0.0.1", 0)
            async with server:
                url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}{fixture.prefix}"
                config = CONFIG.format(url=url)
                if stdio is None:
                    config += HTTP_SERVER.format(url=url)
                else:
                    for name, values in stdio.items():
                        for key, value in values.items():
                            path = f"mcp_servers.{name}.{key}"
                            if isinstance(value, dict):
                                for k, v in value.items():
                                    config += f"{path}.{k} = {json.dumps(v)}\n"
                            else:
                                config += f"{path} = {json.dumps(value)}\n"
                (Path(env["CODEX_HOME"]) / "config.toml").write_text(config, encoding="utf-8")
                args = [str(binary), "app-server", "--listen", "stdio://"]
                for override in OVERRIDES:
                    args.extend(("-c", override))
                process = await asyncio.create_subprocess_exec(*args, cwd=root, env=env,
                    start_new_session=os.name == "posix", stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024)
                client = Client(process)
                await client.start(root, env, url, stdio=stdio)
                yield client
                process.stdin.close()
                while await process.stdout.read(65536):
                    pass
                check(await process.wait() == 0, "App Server did not exit cleanly")
    finally:
        if process and process.returncode is None:
            await stop_process(process)


async def run(binary):
    fixture = Fixture()
    with tempfile.TemporaryDirectory(prefix="cmcp-client-") as directory:
        root = Path(directory).resolve()
        async with connection(binary, root, probe_environment(root), fixture) as client:
            progress = {job: await client.turn(job) for job in ("finish", "stop")}
            await fixture.cancelled.wait()
    check(fixture.calls == ["finish", "stop"] and fixture.polls == 4 and fixture.updates == 1
          and fixture.responses == 3 and fixture.cancelled.is_set(), "Unexpected client invocation counts")
    return {"version": VERSION, "provider": "synthetic-loopback", "protocol": MCP_MODERN_VERSION,
            "features.mcp_2026_07_28": True, "tool_calls": fixture.calls, "progress": progress,
            "recovered_http_503": True, "input_updates": fixture.updates, "cancelled": "task-stop"}


async def run_all(binary):
    from tests.bridge_client_probe import run as run_bridge
    result = await run(binary)
    result["stdio_bridge"] = await run_bridge(binary)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    print(json.dumps(asyncio.run(run_all(parser.parse_args().codex)), indent=2))
