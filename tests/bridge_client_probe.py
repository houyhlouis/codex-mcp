"""Pinned Codex client over real bridge stdio and a disposable fake inner App Server."""

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from contextlib import closing
from dataclasses import replace
from pathlib import Path

from codex_local_mcp.broker import rpc
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.probe_environment import probe_environment
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config
from tests.mcp_client_probe import VERSION, Fixture, check, connection

AUTO = {"direct": "approval", "network": "network_approval", "child": "native_children", "mixed": "native_mixed",
        "passive": "parent", "no_form": "approval", "turnless": "turnless", "cancel": "parent"}
ACK = {"parent": "parent", "child_parent": "native_question"}
FORMS = {"direct": 2, "network": 1, "child": 1, "mixed": 1}
DENIAL = {"decision": "decline"}
PARENT = {"text": "Use only the offline fixture"}


class Provider(Fixture):
    """The only model output is this script. An acknowledgment supplies its next tool's ID."""

    def __init__(self, root):
        super().__init__()
        self.root = root
        self.outputs = {}
        self.calls = {}

    def begin(self, job, prompt):
        self.job = job
        project = self.root / job
        project.mkdir()
        self.current = (job, "codex_start", {"prompt": prompt, "operation_id": job,
                                             "access": "read", "approval_mode": "ask", "workdir": str(project)})

    def follow(self, output):
        call, name, _ = self.current
        check(output["type"] == "function_call_output" and output["call_id"] == call,
              "Wrong bridge reply reached the synthetic provider")
        text = output["output"]
        check(isinstance(text, str) and "{" in text, "Provider received no structured result")
        value, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        check(value.get("ok") is True, f"{call} was refused")
        self.outputs[call] = value
        if self.job in ACK:
            if name == "codex_start":
                check("native_execution" not in value and value.get("id") and value["status"] in ("running", "waiting"),
                      "Expected the bridge task ID while the caller can still answer")
                return self.job + "_read", "codex_requests", {"task_id": value["id"]}
            if name == "codex_requests":
                request, = value["requests"]
                check(request["kind"] == "parent_question", "Unexpected parent request")
                return self.job + "_reply", "codex_respond", {"pending_request_id": request["pending_request_id"],
                                                              "response": PARENT}
            check(value["status"] == "sent" and value["receipt"]["decision_source"] == "main_agent",
                  "Answering a parent question must not grant human authorization")
        else:
            execution = value["native_execution"]
            check(value["operation_id"] == self.job and value["status"] == execution["status"] == "completed"
                  and value["id"] == execution["task_id"], "Wrong terminal execution")
        return None

    def provider(self, request):
        self.responses += 1
        check(request["model"] == "offline" and self.responses <= 28, "Unexpected provider request")
        if self.current[0] in self.calls:
            self.current = self.follow(request["input"][-1])
        if self.current:
            call, name, arguments = self.current
            check(call not in self.calls and any(t.get("name") == "mcp__bridge"
                  and any(tool["name"] == name for tool in t["tools"]) for t in request["tools"]),
                  "Repeated or missing bridge tool")
            self.calls[call] = (name, arguments)
            item = {"type": "function_call", "id": "fc_" + call, "call_id": call, "namespace": "mcp__bridge",
                    "name": name, "arguments": json.dumps(arguments)}
        else:
            item = {"type": "message", "id": "msg_done_" + self.job, "role": "assistant",
                    "content": [{"type": "output_text", "text": "Done"}]}
        return self.events(item)

    def mcp(self, request):
        raise AssertionError("The stdio bridge must not use HTTP for MCP")


async def controller(config, job):
    """An independent operator can release a passive wait on an automatic handle."""
    rows = await rpc(config, "tool", name="codex_requests", args={})
    kinds = {"no_form": "command_approval", "turnless": "elicitation"}
    row, = [row for row in rows["requests"] if row["kind"] == kinds.get(job, "parent_question")]
    response = {"no_form": DENIAL, "turnless": {"action": "decline", "content": None}}.get(job, PARENT)
    result = await rpc(config, "tool", name="codex_respond", args={"request_id": row["pending_request_id"],
                                                                  "response": response})
    expected = "main_agent" if response is PARENT else "main_agent_denial"
    check(result["status"] == "sent" and result["receipt"]["decision_source"] == expected,
          "Passive input received human authority")


async def turn(client, fixture, config, job, prompt):
    fixture.begin(job, prompt)
    result = await client.call("turn/start", {"threadId": client.thread, "input": [{"type": "text", "text": job}]})
    turn_id = result["turn"]["id"]
    current = None
    prompted = set()
    forms = 0
    controlled = False
    interrupted = False
    completed = set()
    while True:
        frame = client.events.popleft() if client.events else await client.read()
        method, params = frame["method"], frame.get("params", {})
        if method == "turn/completed":
            check(params["threadId"] == client.thread and params["turn"]["id"] == turn_id and
                  params["turn"]["status"] == ("interrupted" if job == "cancel" else "completed"),
                  "Unexpected native turn completion")
            break
        if "id" in frame:
            check(current and method == "mcpServer/elicitation/request" and params["mode"] == "form"
                  and params["serverName"] == "bridge" and params["threadId"] == client.thread
                  and params["turnId"] == turn_id, "Unexpected request, refusing to answer")
            name, _ = fixture.calls[current]
            schema = params["requestedSchema"]
            if params["message"] == f'Allow the bridge MCP server to run tool "{name}"?':
                # The real client separately authorizes the known synthetic
                # invocation. This is never an answer to the inner command.
                check(current not in prompted and schema == {"type": "object", "properties": {}},
                      "Unexpected tool invocation prompt")
                prompted.add(current)
                answer = {"action": "accept", "content": {}}
            else:
                check(job in FORMS and schema["required"] == ["decision"]
                      and "decline" in schema["properties"]["decision"]["enum"],
                      "Unexpected bridge human form, refusing to answer")
                if job == "network":
                    decision = schema["properties"]["decision"]
                    check(set(decision["enum"]) == {"accept", "decline", "cancel"},
                          "Unexpected destination decision scope")
                    for notice in (params["message"].splitlines()[-2], decision["description"]):
                        check('"Docs.Example.ORG." over "https"' in notice and "No command" in notice
                              and "multiple queued connections" in notice and "443" not in notice,
                              "Incomplete network destination warning in native form")
                else:
                    check("printf fixture" in params["message"], "Unexpected bridge command")
                forms += 1
                check(forms <= FORMS[job], "Unexpected repeat form")
                answer = ({"action": "cancel"} if job == "direct" and forms == 1
                          else {"action": "accept", "content": DENIAL})
            await client.send({"id": frame["id"], "result": answer})
        elif method == "item/mcpToolCall/progress":
            check(params["threadId"] == client.thread and params["turnId"] == turn_id and
                  params["itemId"] == current, "Wrong progress owner")
            if "Waiting for input" in params["message"]:
                if job == "cancel" and not interrupted:
                    row, = (await rpc(config, "tool", name="codex_requests", args={}))["requests"]
                    check(row["kind"] == "parent_question", "Wrong cancellation target")
                    cancel_id = row["task_id"]
                    await client.call("turn/interrupt", {"threadId": client.thread, "turnId": turn_id})
                    interrupted = True
                elif (job in ("passive", "mixed", "turnless", "no_form") and not controlled
                      and (job != "mixed" or "Review each issued form" in params["message"])):
                    await controller(config, job)
                    controlled = True
        elif method in ("item/started", "item/completed") and params["item"]["type"] == "mcpToolCall":
            item = params["item"]
            check(item["server"] == "bridge" and item["id"] in fixture.calls and params["threadId"] == client.thread
                  and params["turnId"] == turn_id, "Wrong MCP call")
            if method == "item/started":
                current = item["id"]
                check(fixture.calls[current] == (item["tool"], item["arguments"]) and current not in completed,
                      "Unexpected bridge invocation")
            elif job != "cancel":
                check(current == item["id"] and item["status"] == "completed"
                      and item["result"]["structuredContent"]["ok"], "Bridge tool failed: " + job)
                completed.add(current)
                current = None
    check(forms == FORMS.get(job, 0), f"Unexpected {job} form count")
    check(controlled == (job in ("passive", "mixed", "turnless", "no_form")), "Incorrect operator action")
    check(interrupted if job == "cancel" else (not current and job in completed), "Incomplete fixture job")
    # Codex sends cancellation best-effort. Observe the native effect before
    # shutting down either frontend, including on slower Windows runners.
    task = cancel_id if interrupted else fixture.outputs[job]["id"]
    status = "interrupted" if interrupted else "completed"
    while True:
        snapshot = await rpc(config, "tool", name="codex_get", args={"task_id": task})
        if snapshot["status"] == status:
            if interrupted:
                fixture.outputs[job] = snapshot
            break
        await rpc(config, "tool", name="codex_events", args={"task_id": task, "after": snapshot["event_cursor"],
                                                              "wait_seconds": 1})


def verify_wire(rows, fixture, jobs):
    check(fixture.responses == len(fixture.calls) + len(jobs) - int("cancel" in jobs),
          "Unexpected synthetic provider invocation count")
    incoming = [row for row in rows if "method" in row]
    requests = [row for row in incoming if row["method"] in ("tools/call", "tasks/get", "tasks/cancel", "tasks/update")]
    check(incoming[0]["method"] == "server/discover" and all(
        row["version"] == MCP_MODERN_VERSION and row["client"] == VERSION and row["tasks"]
        and row["call"] in fixture.calls and row.get("suppressed", False) == (row["call"] == "no_form")
        for row in requests), "Unexpected Codex client version, capabilities or call identity")
    check([r["call"] for r in requests if r["method"] == "tools/call"] == list(fixture.calls),
          "Missing or repeated bridge call")
    check([r["call"] for r in requests if r["method"] == "tasks/cancel"] ==
          (["cancel"] if "cancel" in jobs else []), "Unexpected or missing Tasks cancellation")
    for call in fixture.calls:
        replies = [r for r in rows if r.get("call") == call and "reply" in r]
        methods = [r["method"] for r in requests if r["call"] == call]
        check(replies[0]["reply"] == "tools/call", "Missing initial reply")
        if call not in AUTO:
            check(methods == ["tools/call"] and replies[0]["type"] == "complete",
                  "A Tasks-capable parent was blocked on a handle")
            continue
        check(replies[0]["type"] == "task" and replies[0]["status"] == "working", "Missing Tasks handle")
        polls = [r for r in replies if r["reply"] == "tasks/get"]
        rounds = [r for r in polls if r["status"] == "input_required"]
        check(len(rounds) == methods.count("tasks/update") == FORMS.get(call, 0)
              and all(p["forms"] == 1 if p in rounds else p["forms"] is None for p in polls),
              "Empty, missing or spurious Tasks input round")
        kinds = {"no_form": ["command_approval"], "turnless": ["elicitation"],
                 "passive": ["parent_question"], "cancel": ["parent_question"],
                 "mixed": ["command_approval", "parent_question"]}.get(call, ["command_approval"])
        check(any(p["ids"] and p["kinds"] == kinds and p["status"] == (
            "input_required" if call in FORMS else "working") for p in polls),
            "Lost or misclassified pending requests on " + call)
        check(call == "cancel" or polls[-1]["status"] == "completed", "Automatic consumer never finished")


def verify_inner(config, fixture, jobs):
    """Join the independent fake-native history and durable one-shot receipts by exact thread."""
    history = json.loads((config.state_dir / "fake-history.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect((config.state_dir / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        receipts = [json.loads(raw) for raw, in db.execute("SELECT data FROM decision_receipts")]
        interrupts = [task for task, in db.execute("SELECT task_id FROM operation_details WHERE name='codex_interrupt'")]
    check(interrupts == ([fixture.outputs["cancel"]["id"]] if "cancel" in jobs else []),
          "Native interruption differs from the explicit cancellation")
    children = {"child", "mixed", "child_parent"}
    expected = {}
    for job in jobs:
        output = fixture.outputs[job]
        root = output["thread_id"]
        check(history[root]["turns"][0]["id"] == output["turn_id"], "Wrong bridge turn identity")
        expected[root] = job
        if job in children:
            child, = [key for key, row in history.items() if row.get("parent_id") == root]
            expected[child] = "parent" if job == "child_parent" else "direct"
    check(history.keys() == expected.keys() and len(history) == len(jobs) + len(children.intersection(jobs))
          and all(receipt["thread_id"] in expected for receipt in receipts),
          "Unexpected inner Codex work")
    for key, job in expected.items():
        turn, = history[key]["turns"]
        check(turn["status"] == ("interrupted" if job == "cancel" else "completed"), "Wrong inner turn status")
        decisions = [r for r in receipts if r["thread_id"] == key]
        if job in ("child", "child_parent", "cancel"):
            check(not decisions and "fixture_response" not in turn, "Unexpected decision on parent or cancelled turn")
            continue
        receipt, = decisions
        if job in ("passive", "parent", "mixed"):
            source, action = "main_agent", "answer"
            response = {"success": True, "contentItems": [{"type": "inputText", "text": PARENT["text"]}]}
        elif job == "turnless":
            source, action, response = "main_agent_denial", "decline", {"action": "decline", "content": None}
        else:
            source, action, response = ("main_agent_denial" if job == "no_form" else "host_elicitation"), "decline", DENIAL
        check(turn["fixture_response"] == response and receipt["delivery"] == "sent" and receipt["one_shot"]
              and receipt["decision_source"] == source and receipt["decision"] == action
              and receipt["turn_id"] == (None if job == "turnless" else turn["id"]),
              "Missing, duplicate or unauthorized native decision")


async def run_mode(binary, mode, jobs):
    with tempfile.TemporaryDirectory(prefix="cmcp-real-", dir=temp_root()) as tmp:
        root = Path(tmp).resolve()
        env = probe_environment(root)
        fixture = Provider(root)
        cfg_path = root / "bridge.toml"
        write_config(cfg_path, root / "state", install_fake_codex(root))
        cfg = replace(load_config(str(cfg_path)), codex_home=os.path.normcase(env["CODEX_HOME"]))
        cfg.state_dir.mkdir(mode=0o700)
        (cfg.state_dir / "wire-order").write_text("event-first", encoding="ascii")
        relay = Path(__file__).with_name("bridge_stdio_probe.py").resolve()
        stdio = {"bridge": {"command": sys.executable, "args": [str(relay), str(cfg_path), mode],
                             "env": {k: env[k] for k in ("CODEX_HOME", "HOME", "USERPROFILE")}, "required": True}}
        try:
            async with connection(binary, root, env, fixture, stdio=stdio) as client:
                for job, prompt in jobs.items():
                    async with asyncio.timeout(25):
                        await turn(client, fixture, cfg, job, prompt)
        finally:
            await stop_test_broker(cfg)
        rows = [json.loads(line) for line in cfg_path.with_suffix(".jsonl").read_text(encoding="utf-8").splitlines()]
        verify_wire(rows, fixture, jobs)
        verify_inner(cfg, fixture, jobs)


async def run(binary):
    for mode, jobs in (("auto", AUTO), ("acknowledgment", ACK)):
        await run_mode(binary, mode, jobs)
    return {"auto": list(AUTO), "acknowledgment": list(ACK), "suppressed_form_capability": ["no_form"],
            "dismissals": 1, "explicit_cancellations": 1, "unexpected_cancellations": 0}
