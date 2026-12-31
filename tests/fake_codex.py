#!/usr/bin/env python3
"""Deterministic app-server double. Never performs inference or shell execution."""

import asyncio
import json
import os
import sys
import uuid
import copy
import threading
import time
from pathlib import Path

for stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(stream, "reconfigure"):
        stream.reconfigure(encoding="utf-8")

if "--version" in sys.argv:
    print("codex-cli 0.167.0")
    raise SystemExit(0)

DATA = Path.cwd() / "fake-history.json"
# The wire harness selects a pipe order out of band, so all recorded frames
# remain ordinary native messages, including on a fresh connection.
ORDER_FILE = DATA.with_name("wire-order")
WIRE_ORDER = ORDER_FILE.read_text(encoding="ascii") if ORDER_FILE.exists() else None
threads = json.loads(DATA.read_text(encoding="utf-8")) if DATA.exists() else {}
loaded = set()
for thread in threads.values():
    thread["background"] = []  # A new app-server cannot list the old process's terminals.
    if not thread.pop("fixture_stale_in_progress", False):
        for turn in thread["turns"]:
            if turn["status"] == "inProgress":
                turn["status"] = "interrupted"
pending = {}
jobs = {}
counter = 1000


def persist():
    # Replace atomically: tests read this file while the fixture is running,
    # and a truncate-then-write could expose an empty file (seen on Windows).
    temporary = DATA.with_name(DATA.name + ".tmp")
    temporary.write_text(json.dumps(threads), encoding="utf-8")
    for _ in range(100):
        try:
            os.replace(temporary, DATA)
            return
        except PermissionError:
            # Windows refuses to replace a file another process is reading.
            time.sleep(0.01)
    os.replace(temporary, DATA)


def send(value):
    print(json.dumps(value), flush=True)


def event(method, params):
    if method in ("item/started", "item/completed"):
        params = {**params, "startedAtMs" if method == "item/started" else "completedAtMs": 0}
    send({"method": method, "params": params})


def live_job(thread):
    job = jobs.get(thread["id"])
    return bool(thread.get("fixture_drive_on_read") or job and not job.done())


def view(thread):
    active = live_job(thread) and bool(thread["turns"] and thread["turns"][-1]["status"] == "inProgress")
    environments = [{"environmentId": "local", "cwd": thread["options"]["cwd"],
                     "runtimeWorkspaceRoots": thread["options"]["runtimeWorkspaceRoots"]}]
    return {"id": thread["id"], "cwd": thread["options"]["cwd"], "parentThreadId": thread.get("parent_id"),
            "environments": environments if thread["id"] in loaded else None,
            **({"forkedFromId": thread["forked_from_id"]} if thread.get("forked_from_id") else {}),
            "sessionId": thread.get("session_id", thread["id"]), "canAcceptDirectInput": thread.get("direct", True),
            "source": {"subAgent": {"thread_spawn": {"parent_thread_id": thread["parent_id"], "depth": 1}}} if thread.get("parent_id") else "appServer",
            "agentNickname": "Fixture child" if thread.get("parent_id") else None,
            "status": {"type": "notLoaded"} if thread["id"] not in loaded else ({"type": "active", "activeFlags": []} if active else {"type": "idle"}), "name": thread.get("name"),
            "cliVersion": "0.167.0", "createdAt": 0, "updatedAt": 0, "ephemeral": False,
            "modelProvider": thread["options"].get("modelProvider", "test"), "preview": "", "projectId": None, "turns": [],
            "model": thread["options"].get("model", "test-model"),
            "reasoningEffort": thread["options"].get("config", {}).get("model_reasoning_effort", "medium")}


def configuration(thread):
    p = thread["options"]
    policy = {"type": "readOnly", "networkAccess": False}
    if p["permissions"].startswith("local_mcp_write_"):
        policy = {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
                  "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
    return {"thread": view(thread),
            "cwd": p["cwd"], "runtimeWorkspaceRoots": p["runtimeWorkspaceRoots"],
            "activePermissionProfile": {"id": p["permissions"]},
            "approvalPolicy": p["approvalPolicy"], "approvalsReviewer": p.get("approvalsReviewer", "user"),
            "model": p.get("model", "test-model"), "modelProvider": p.get("modelProvider", "test"),
            "serviceTier": p.get("serviceTier"), "reasoningEffort": p.get("config", {}).get("model_reasoning_effort"),
            "sandbox": policy}


async def ask(method, params):
    global counter
    counter += 1
    request_id = counter
    future = asyncio.get_running_loop().create_future()
    pending[request_id] = future
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval"):
        params = {**params, "startedAtMs": 0}
    send({"id": request_id, "method": method, "params": params})
    try:
        response = await future
        event("serverRequest/resolved", {"threadId": params["threadId"], "requestId": request_id})
        return response
    finally:
        pending.pop(request_id, None)


async def drive(thread, turn, prompt, *, started_turn=None, started=None, start_first=False):
    tid, turn_id = thread["id"], turn["id"]
    common = {"threadId": tid, "turnId": turn_id}
    # Exercise the native question flow only after a real plan handoff arrived.
    if isinstance(prompt, str) and prompt.startswith("plan_"):
        choice, block, _ = prompt.partition("\n\nDependency references only.")
        if block and choice in ("plan_parent", "plan_supervision", "plan_native_question"):
            prompt = choice.removeprefix("plan_")
    try:
        if started_turn and not start_first:
            item = {"id": "review-entry", "type": "enteredReviewMode", "review": "fixture review"}
            event("item/started", {**common, "item": item})
            event("item/completed", {**common, "item": item})
        event("turn/started", {"threadId": tid, "turn": started_turn} if started_turn else {**common, "turn": turn})
        # In the consumer probe's event-first mode, put the child's request
        # on the pipe before acknowledging a turn that depends on it.
        child_start = WIRE_ORDER == "event-first" and prompt in ("native_mixed", "native_question")
        if started is not None and not child_start:
            started.set()
        if started_turn and start_first:
            item = {"id": "review-entry", "type": "enteredReviewMode", "review": "fixture review"}
            event("item/started", {**common, "item": item})
            event("item/completed", {**common, "item": item})
        event("turn/plan/updated", {**common, "plan": [{"step": "Run fixture", "status": "inProgress"}]})
        event("item/agentMessage/delta", {**common, "itemId": "message", "delta": "Working"})
        event("item/reasoning/textDelta", {**common, "itemId": "reasoning", "contentIndex": 0, "delta": "private reasoning should not be exposed"})
        if prompt == "disconnect":
            os._exit(17)
        elif prompt in ("native_children", "native_grandchildren", "native_outside", "native_siblings",
                        "native_spawn", "native_wait", "native_unrelated", "native_question", "native_patch", "native_mixed"):
            child_id = str(uuid.uuid4())
            child = {"id": child_id, "parent_id": tid, "session_id": thread.get("session_id", tid),
                     "options": copy.deepcopy(thread["options"]), "turns": []}
            if prompt == "native_outside":
                child["options"]["cwd"] = str(Path.cwd())
            child_turn = {"id": str(uuid.uuid4()), "rootTurnId": turn.get("rootTurnId") or turn_id,
                          "status": "inProgress", "items": []}
            if prompt in ("native_spawn", "native_wait"):
                child_turn["rootTurnId"] = None
            if prompt == "native_unrelated":
                child_turn["rootTurnId"] = str(uuid.uuid4())
            child["turns"].append(child_turn)
            threads[child_id] = child
            loaded.add(child_id)
            if prompt == "native_siblings":
                # A parallel branch with the same causal root. The parent
                # only waits on the other agent, whose request arrives last.
                sibling = copy.deepcopy(child)
                sibling["id"] = str(uuid.uuid4())
                sibling["turns"][0]["id"] = str(uuid.uuid4())
                threads[sibling["id"]] = sibling
                loaded.add(sibling["id"])
                jobs[sibling["id"]] = asyncio.create_task(drive(sibling, sibling["turns"][0], "approval"))
                event("thread/started", {"thread": view(sibling)})
            if prompt in ("native_siblings", "native_spawn", "native_wait"):
                # Both pinned App Server schemas use these collab item fields.
                spawn = prompt == "native_spawn"
                call = {"id": "child-call", "type": "collabAgentToolCall", "tool": "spawnAgent" if spawn else "wait",
                        "senderThreadId": tid, "receiverThreadIds": [child_id], "agentsStates": {},
                        "status": "completed" if spawn else "inProgress"}
                event("item/completed" if spawn else "item/started", {**common, "item": call})
            persist()
            child_prompt = {"native_grandchildren": "native_children", "native_question": "parent",
                            "native_patch": "file_approval"}.get(prompt, "approval")
            jobs[child_id] = asyncio.create_task(drive(child, child_turn, child_prompt,
                                                      started=started if child_start else None))
            event("thread/started", {"thread": view(child)})
            if prompt == "native_mixed":
                turn["fixture_response"] = await ask("item/tool/call", {**common, "tool": "ask_parent",
                    "callId": "mixed", "arguments": {"question": "Which test?"}})
            await jobs[child_id]
            if prompt in ("native_siblings", "native_wait"):
                event("item/completed", {**common, "item": {**call, "status": "completed"}})
        elif prompt in ("hold", "hold_command", "hold_command_background"):
            if prompt.startswith("hold_command"):
                item = {"id": "running-command", "type": "commandExecution", "command": "fixture sleep",
                        "cwd": thread["options"]["cwd"], "status": "inProgress", "commandActions": []}
                event("item/started", {**common, "item": item})
                if prompt.endswith("_background"):
                    thread["background"] = [{"processId": "background", "itemId": "running-command",
                        "command": "fixture sleep", "cwd": thread["options"]["cwd"]}]
                persist()
            await asyncio.Future()
        elif prompt == "turnless":
            turn["fixture_response"] = await ask("mcpServer/elicitation/request", {"threadId": tid,
                "serverName": "offline", "mode": "form", "message": "Select a label",
                "requestedSchema": {"type": "object", "properties": {"label": {"type": "string"}}}})
        elif prompt == "supervision":
            await ask("item/tool/call", {**common, "tool": "ask_parent", "callId": "context",
                "arguments": {"question": "Which checks should I run?"}})
            await ask("item/commandExecution/requestApproval", {**common, "itemId": "check",
                "command": "python -m unittest", "cwd": thread["options"]["cwd"],
                "availableDecisions": ["accept", "decline", "cancel"]})
        elif prompt in ("parent", "approval", "network_approval", "file_approval", "question", "permission", "unknown"):
            methods = {"parent": "item/tool/call", "approval": "item/commandExecution/requestApproval",
                       "network_approval": "item/commandExecution/requestApproval",
                       "file_approval": "item/fileChange/requestApproval",
                       "question": "item/tool/requestUserInput", "permission": "item/permissions/requestApproval",
                       "unknown": "future/unknownApproval"}
            extras = {
                "parent": {"tool": "ask_parent", "callId": "c1",
                           "arguments": {"question": thread.get("fixture_question", "Which test?")}},
                "approval": {"itemId": "c1", "command": "printf fixture", "cwd": thread["options"]["cwd"],
                             "availableDecisions": ["accept", "decline", "cancel"]},
                "network_approval": {"itemId": "net1", "networkApprovalContext": {
                    "host": "Docs.Example.ORG.", "protocol": "https"},
                    "availableDecisions": ["accept", "acceptForSession", "decline", "cancel"]},
                "file_approval": {"itemId": "patch", "availableDecisions": ["accept", "decline", "cancel"]},
                "question": {"itemId": "q1", "isBlocking": True, "questions": [
                    {"id": "choice", "header": "Choose", "question": "Which option?", "options": None}]},
                "permission": {"itemId": "p1", "cwd": thread["options"]["cwd"],
                               "permissions": {"network": {"enabled": True}}}, "unknown": {}}
            if prompt == "file_approval":
                event("item/started", {**common, "item": {"id": "patch", "type": "fileChange", "status": "inProgress", "changes": [
                    {"path": "source.txt", "kind": {"type": "update", "move_path": "destination.txt"},
                     "diff": thread.get("fixture_patch", "+ fixture")}]}})
            turn["fixture_response"] = await ask(methods[prompt], {**common, **extras[prompt]})
        if not WIRE_ORDER:
            # Simulated work for ordinary interactive fixtures. Wire captures
            # synchronize at the start, completion and reply boundaries.
            await asyncio.sleep(0.025)
        item = {"id": str(uuid.uuid4()), "type": "commandExecution", "command": "python -m unittest",
                "cwd": thread["options"]["cwd"], "status": "completed", "exitCode": 0, "durationMs": 1, "commandActions": []}
        event("item/completed", {**common, "item": item})
        turn["items"].append(item)
        file_item = {"id": "file1", "type": "fileChange", "status": "completed",
                     "changes": [{"path": "sample.py", "kind": {"type": "update"}, "diff": "+ example"}]}
        event("item/completed", {**common, "item": file_item})
        event("turn/diff/updated", {**common, "diff": "+ example"})
        turn["items"].append(file_item)
        item = {"id": "message", "type": "agentMessage", "phase": "final_answer", "text": "Fixture summary: " + prompt}
        event("item/completed", {**common, "item": item})
        turn["items"].append(item)
        turn["status"] = "failed" if prompt == "fail" else "completed"
        if prompt == "fail":
            turn["error"] = {"message": "Fixture failure"}
        persist()
        event("turn/completed", {**common, "turn": turn})
    except asyncio.CancelledError:
        if prompt.startswith("hold_command"):
            item = {"id": "running-command", "type": "commandExecution", "command": "fixture sleep",
                    "cwd": thread["options"]["cwd"], "status": "failed", "exitCode": 130, "durationMs": 1, "commandActions": []}
            turn["items"].append(item)
            event("item/completed", {**common, "item": item})
        turn["status"] = "interrupted"
        persist()
        event("turn/completed", {**common, "turn": turn})
        if prompt.startswith("hold_command"):
            event("thread/status/changed", {"threadId": tid, "status": {"type": "idle"}})


HISTORY_READS = ("thread/turns/list", "thread/items/list", "thread/items/read", "thread/images/read", "thread/metadata/list")


def saved_history(method, params):
    """Read fixture data through native methods. Never change the underlying rollout."""
    path = DATA.with_name("fixture-history.json")
    scoped = json.loads(path.read_bytes()).get(params["threadId"], {}) if path.exists() else {}
    for field in scoped.get("unsupported", []):
        if field == method:
            return {"error": {"code": -32601, "message": "Method not found"}}
        if field in params:
            return {"error": {"code": -32602, "message": "Unsupported field " + field}}
    turns = scoped.get("turns", threads[params["threadId"]]["turns"])
    turn_id = params.get("turnId")
    turn = next((t for t in turns if t["id"] == turn_id), None)
    cursor, limit = params.get("cursor"), params.get("limit", 50)
    if method == "thread/metadata/list":
        data = scoped.get("facts")
        page = {"unavailableTurnIds": [turn_id] if data is None else []}
        data = data or []
    elif method == "thread/turns/list":
        data = []
        page = {}
        for row in turns:
            if params.get("itemsView") == "notLoaded":
                data.append({**{k: v for k, v in row.items() if k != "metadata"}, "items": [], "itemsView": "notLoaded"})
            else:
                shown = row.get("summary", row["items"]) if params.get("itemsView") == "summary" else row["items"]
                data.append({**row, "items": [saved_item(row["id"], item, params, scoped)["item"] for item in shown]})
    else:
        items = [(t["id"], item) for t in turns if not turn_id or turn_id == t["id"] for item in t["items"]]
        if method == "thread/images/read":
            item = next(item for _, item in items if item["id"] == params["itemId"])
            if item["type"] == "imageGeneration":
                assert params["index"] == 0
                return {"result": {"result": item["result"]}}
            part = item["content"][params["index"]]
            assert params.get("sourceKey") == scoped.get("sourceKey")
            return {"result": {"url": part["url"]}}
        if method == "thread/items/read":
            data = [saved_item(key, item, params, scoped) for key, item in items if item["id"] in params["itemIds"]]
            return {"result": {"data": data}}
        if isinstance(cursor, dict):
            index = next((i for i, item in enumerate(turn["items"]) if item["id"] == cursor["itemId"]), None)
            if index is None:
                return {"error": {"code": -32602, "message": "Unknown item anchor"}}
            cursor = len(turn["items"]) - index if params.get("sortDirection") == "desc" else index + 1
        page = {}
        data = [saved_item(key, item, params, scoped) for key, item in items]
    if params.get("sortDirection") == "desc":
        data = list(reversed(data))
    offset = int(cursor or 0)
    page.update(data=data[offset:offset + limit], nextCursor=str(offset + limit) if offset + limit < len(data) else None)
    return {"result": page}


def saved_item(turn_id, item, params, scoped):
    entry = {"turnId": turn_id, "item": item}
    if scoped.get("ignore_options"):
        return entry
    if params.get("deferOutput", {}).get(item["type"]) and item.get("status") == "completed":
        field = {"commandExecution": "aggregatedOutput", "mcpToolCall": "result"}[item["type"]]
        if item.get(field):
            entry.update(outputDeferred=True, item={**item, field: None})
    if params.get("deferImages"):
        def deferred(part, index, field):
            ref = {"turnId": turn_id, "itemId": item["id"], "index": index, "sourceKey": scoped.get("sourceKey")}
            return {**{k: v for k, v in part.items() if k != field}, "imageRef": ref}

        if item["type"] == "imageGeneration" and item.get("result"):
            entry["item"] = deferred(item, 0, "result")
        if item["type"] == "userMessage":
            entry["item"] = {**item, "content": [deferred(part, index, "url")
                if part["type"] == "image" and part.get("url", "").startswith("data:") else part
                for index, part in enumerate(item["content"])]}
    return entry


async def main():
    loop = asyncio.get_running_loop()
    incoming = asyncio.Queue()
    transport = None
    def pump():
        while True:
            line = sys.stdin.buffer.readline()
            loop.call_soon_threadsafe(incoming.put_nowait, line)
            if not line:
                return
    if sys.platform == "win32":
        threading.Thread(target=pump, daemon=True).start()
        read_line = incoming.get
    else:
        reader = asyncio.StreamReader()
        transport, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
        read_line = reader.readline
    try:
        while line := await read_line():
            msg = json.loads(line)
            if "method" not in msg:
                future = pending.get(msg.get("id"))
                if future and not future.done():
                    future.set_result(msg.get("result", msg.get("error")))
                continue
            method, p = msg["method"], msg.get("params", {})
            if method == "initialized":
                continue
            # Only the options comparison opts into these native refusals.
            if method == "permissionProfile/list" and DATA.with_name("fixture-no-profiles").exists():
                send({"id": msg["id"], "error": {"code": -32601, "message": "Method not found"}})
                continue
            if method == "skills/list" and p.get("forceReload") and DATA.with_name("fixture-no-reload").exists():
                send({"id": msg["id"], "error": {"code": -32602, "message": "Unsupported field forceReload"}})
                continue
            result = {}
            if method == "initialize":
                # Optional synthetic snapshot with loaded threads and live, interruptible jobs.
                for thread in threads.values():
                    if thread.pop("fixture_loaded", False):
                        loaded.add(thread["id"])
                    prompt = thread.pop("fixture_drive", None)
                    if prompt:
                        jobs[thread["id"]] = asyncio.create_task(drive(thread, thread["turns"][-1], prompt))
                persist()
                result = {"userAgent": "fixture/0.167.0", "codexHome": str(Path.cwd()), "platformFamily": "fixture", "platformOs": "fixture"}
            elif method == "model/list":
                catalog = [{"id": "test-model", "model": "test-model", "isDefault": True,
                            "defaultReasoningEffort": "medium", "supportedReasoningEfforts": [
                                {"reasoningEffort": "medium"}, {"reasoningEffort": "high"}],
                            "serviceTiers": [{"id": "priority", "name": "Fast", "description": "Fixture tier"}]},
                           {"id": "small", "model": "small", "isDefault": False,
                            "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}]
                for entry in catalog:
                    entry.update(displayName=entry["id"], description="Offline fixture model", hidden=False)
                    for effort in entry["supportedReasoningEfforts"]:
                        effort["description"] = "Offline fixture effort"
                offset, limit = int(p.get("cursor") or 0), p.get("limit", 100)
                result = {"data": catalog[offset:offset + limit], "nextCursor": str(offset + limit) if offset + limit < 2 else None}
            elif method == "account/read":
                result = {"account": {"type": "chatgpt", "email": "not-exposed@example.invalid",
                                      "planType": "pro", "access_token": "not-exposed"}, "requiresOpenaiAuth": True}
            elif method == "config/read":
                result = {"config": {"model_provider": "test", "mcp_servers": {"unrelated": {"enabled": True}}}, "origins": {}}
            elif method == "configRequirements/read":
                assert p is None
                result = {"requirements": None}
            elif method == "account/rateLimits/read":
                # Opt-in wire controls include rejected and malformed replies.
                override = DATA.with_name("fixture-rate-limits.json")
                if override.exists():
                    send({**json.loads(override.read_bytes()), "id": msg["id"]})
                    continue
                result = {"rateLimits": {"primary": {"usedPercent": 10}}}
            elif method == "collaborationMode/list":
                result = {"data": [{"mode": "default", "name": "Default"}, {"mode": "plan", "name": "Plan"}]}
            elif method == "permissionProfile/list":
                result = {"data": []}
            elif method == "skills/list":
                result = {"data": [{"cwd": p["cwds"][0], "skills": [{"name": "fixture-skill", "path": str(Path(__file__).resolve().parent / "fixture-skill" / "SKILL.md"),
                    "enabled": True, "scope": "user", "description": "Fixture skill"}], "errors": []}]}
            elif method == "thread/start":
                assert p["config"]['mcp_servers."unrelated".enabled'] is False
                tid = str(uuid.uuid4())
                threads[tid] = {"id": tid, "options": p, "turns": []}
                loaded.add(tid)
                persist()
                result = configuration(threads[tid])
            elif method == "thread/resume":
                if p["threadId"] not in threads or threads[p["threadId"]].get("deleted"):
                    send({"id": msg["id"], "error": {"code": -32600, "message": "no rollout found for thread id " + p["threadId"]}})
                    continue
                thread = threads[p["threadId"]]
                loaded.add(thread["id"])
                thread["options"].update(p)
                for turn in thread["turns"]:
                    if turn["status"] == "inProgress" and not live_job(thread):
                        turn["status"] = "interrupted"
                result = configuration(thread)
                persist()
            elif method == "thread/read":
                if p["threadId"] not in threads or threads[p["threadId"]].get("deleted"):
                    send({"id": msg["id"], "error": {"code": -32600, "message": "thread not loaded: " + p["threadId"]}})
                    continue
                thread = threads[p["threadId"]]
                # Routing fixtures seed an active turn. Release its first
                # events at the read checkpoint after owner verification.
                prompt = thread.pop("fixture_drive_on_read", None)
                if prompt:
                    persist()
                    started = asyncio.Event()
                    jobs[thread["id"]] = asyncio.create_task(drive(thread, thread["turns"][-1], prompt, started=started))
                    await started.wait()
                result = {"thread": view(thread)}
            elif method == "thread/loaded/list":
                data = sorted(loaded)
                offset, limit = int(p.get("cursor") or 0), p.get("limit", 50)
                result = {"data": data[offset:offset + limit], "nextCursor": str(offset + limit) if offset + limit < len(data) else None}
            elif method == "thread/list":
                data = list(threads.values())
                if p.get("ancestorThreadId"):
                    def below(t):
                        while t.get("parent_id"):
                            if t["parent_id"] == p["ancestorThreadId"]:
                                return True
                            t = threads[t["parent_id"]]
                        return False
                    data = [t for t in data if below(t)]
                if p.get("cwd"):
                    data = [t for t in data if t["options"]["cwd"] == p["cwd"]]
                data = [t for t in data if bool(t.get("archived")) == bool(p.get("archived")) and not t.get("deleted")]
                offset, limit = int(p.get("cursor") or 0), p.get("limit", 50)
                result = {"data": [view(t) for t in data[offset:offset + limit]], "nextCursor": str(offset + limit) if offset + limit < len(data) else None}
            elif method == "thread/fork":
                source = threads[p["threadId"]]
                target = copy.deepcopy(source)
                target["id"] = str(uuid.uuid4())
                target["forked_from_id"] = source["id"]
                target["session_id"] = target["id"]
                target.pop("parent_id", None)
                target["options"].update(p)
                if p.get("lastTurnId"):
                    index = next(i for i, t in enumerate(target["turns"]) if t["id"] == p["lastTurnId"])
                    target["turns"] = target["turns"][:index + 1]
                threads[target["id"]] = target
                loaded.add(target["id"])
                persist()
                result = configuration(target)
            elif method == "thread/name/set":
                threads[p["threadId"]]["name"] = p["name"]
                persist()
            elif method == "thread/settings/update":
                threads[p["threadId"]]["options"].update(p)
                persist()
            elif method == "turn/settings/update":
                # Current-turn overrides are not thread defaults. A later
                # resume confirms only the persistent thread settings.
                thread = threads[p["threadId"]]
                current = thread["turns"][-1] if thread["turns"] else {}
                if current.get("id") == p["turnId"] and current.get("status") == "inProgress":
                    thread.setdefault("turn_settings", {}).setdefault(p["turnId"], {}).update(p)
                    persist()
                    result = {"status": "applied"}
                else:
                    result = {"status": "targetUnavailable"}
            elif method in ("thread/archive", "thread/unarchive", "thread/delete"):
                thread = threads[p["threadId"]]
                if method == "thread/delete":
                    thread["deleted"] = True
                    loaded.discard(thread["id"])
                else:
                    thread["archived"] = method == "thread/archive"
                persist()
                result = {"thread": view(thread)} if method == "thread/unarchive" else {}
            elif method == "thread/revert":
                thread = threads[p["threadId"]]
                index = next(i for i, t in enumerate(thread["turns"]) if t["id"] == p["beforeTurnId"])
                thread["turns"] = thread["turns"][:index]
                persist()
                result = {"thread": view(thread)}
            elif method.startswith("thread/goal/"):
                thread = threads[p["threadId"]]
                if method.endswith("/set"):
                    thread["goal"] = {"status": "active", "createdAt": 0, "updatedAt": 0, "tokensUsed": 0, "timeUsedSeconds": 0,
                                      **thread.get("goal", {}), **p}
                elif method.endswith("/clear"):
                    thread.pop("goal", None)
                persist()
                result = {"cleared": True} if method.endswith("/clear") else {"goal": thread.get("goal")}
            elif method.startswith("thread/backgroundTerminals/"):
                if method.endswith("/list") and p["threadId"] not in loaded:
                    send({"id": msg["id"], "error": {"code": -32600, "message": "thread not found: " + p["threadId"]}})
                    continue
                thread = threads[p["threadId"]]
                if method.endswith("/list"):
                    result = {"data": thread.get("background", []), "nextCursor": None}
                elif method.endswith("/terminate"):
                    result = {"terminated": any(t["processId"] == p["processId"] for t in thread.get("background", []))}
                    thread["background"] = [t for t in thread.get("background", []) if t["processId"] != p.get("processId")]
                    persist()
                else:
                    thread["background"] = []
                    persist()
            elif method.startswith("thread/queue/"):
                thread = threads[p["threadId"]]
                queue = thread.setdefault("queue", [])
                action = method.rsplit("/", 1)[-1]
                if action == "list":
                    result = {"data": queue, "nextCursor": None}
                elif action == "add":
                    record = {"id": str(uuid.uuid4()), "input": p["input"], "clientUserMessageId": p["clientUserMessageId"]}
                    queue.append(record)
                    result = {"queuedSubmission": record}
                elif action in ("update", "delete", "start"):
                    record = next((q for q in queue if not p.get("queuedSubmissionId") or q["id"] == p["queuedSubmissionId"]), None)
                    if action == "update":
                        record["input"] = p["input"]
                        result = {"queuedSubmission": record}
                    else:
                        queue.remove(record)
                        result = {"deleted": True}
                    if action == "start":
                        turn = {"id": str(uuid.uuid4()), "status": "inProgress", "items": []}
                        thread["turns"].append(turn)
                        jobs[thread["id"]] = asyncio.create_task(drive(thread, turn, record["input"][0]["text"]))
                        result = {"turn": turn}
                elif action == "reorder":
                    thread["queue"] = [next(q for q in queue if q["id"] == key) for key in p["queuedSubmissionIds"]]
                persist()
            elif method in ("review/start", "thread/compact/start"):
                thread = threads[p["threadId"]]
                turn = {"id": str(uuid.uuid4()), "status": "inProgress", "items": []}
                thread["turns"].append(turn)
                started_turn, started = None, None
                prompt = "compact"
                if method == "review/start":
                    # Inline reviews announce a nested Turn; items and completion
                    # belong to its root. The response can precede either event.
                    turn["rootTurnId"] = turn["id"]
                    started_turn = {"id": str(uuid.uuid4()), "rootTurnId": turn["id"], "status": "inProgress", "items": []}
                    instructions = p.get("target", {}).get("instructions")
                    if instructions == "review_parent_root":
                        turn["rootTurnId"] = thread["turns"][-2]["rootTurnId"]
                        started_turn["rootTurnId"] = turn["rootTurnId"]
                    prompt = "hold" if instructions == "hold" else "review"
                    if instructions in ("review_before_ack", "review_early_start") or WIRE_ORDER == "event-first":
                        started = asyncio.Event()
                result = {"turn": copy.deepcopy(turn), "reviewThreadId": thread["id"]} if method == "review/start" else {}
                jobs[thread["id"]] = asyncio.create_task(drive(thread, turn, prompt, started_turn=started_turn, started=started,
                    start_first=method == "review/start" and instructions == "review_early_start"))
                if started is not None:
                    await started.wait()
                persist()
            elif method == "turn/start":
                thread = threads[p["threadId"]]
                turn = {"id": str(uuid.uuid4()), "status": "inProgress", "items": []}
                thread["turns"].append(turn)
                persist()
                started = None if WIRE_ORDER == "ack-first" else asyncio.Event()
                job = asyncio.create_task(drive(thread, turn, p["input"][0]["text"], started=started))
                jobs[p["threadId"]] = job
                if started is not None:
                    await started.wait()
                result = {"turn": {"id": turn["id"], "status": "inProgress", "items": []}}
            elif method == "turn/interrupt":
                job = jobs[p["threadId"]]
                job.cancel()
                if WIRE_ORDER != "ack-first":
                    try:
                        await job
                    except asyncio.CancelledError:
                        pass  # The job had not started.
            elif method == "turn/steer":
                turn = threads[p["threadId"]]["turns"][-1]
                assert p["expectedTurnId"] == turn["id"]
                result = {"turnId": turn["id"]}
            elif method in HISTORY_READS:
                send({"id": msg["id"], **saved_history(method, p)})
                continue
            else:
                send({"id": msg["id"], "error": {"code": -32601, "message": "Unknown fixture method"}})
                continue
            send({"id": msg["id"], "result": result})
    finally:
        if transport:
            transport.close()
        for job in jobs.values():
            job.cancel()


asyncio.run(main())
