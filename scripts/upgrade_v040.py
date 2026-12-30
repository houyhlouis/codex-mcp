"""Rehearse installed 0.4 → 0.5 → candidate and 0.5 → candidate upgrades over private IPC."""

import asyncio
import base64
import hashlib
import json
import shutil
import sqlite3
import subprocess
from collections import Counter
from contextlib import AsyncExitStack, asynccontextmanager, closing

from codex_local_mcp import __version__
from codex_local_mcp.contract import NATIVE_OBSERVATIONS
from codex_local_mcp.mcp_modern import META_CAPABILITIES
from codex_local_mcp.tools import FRAME_LIMIT
from scripts import check_upgrade as run
from scripts import upgrade_state
from scripts.upgrade_install import Installer, Installation, REVISIONS, archive_sources, check
from tests.helpers import write_config
from tests.test_mcp import Client

ARCHIVE = run.REPO / "tests" / "fixtures" / "audit-v0.4.0"
PROFILES = ("full", "core")
LEGACY = run.BRIDGE_PROFILES
FORMS = {**run.META, META_CAPABILITIES: {**run.META[META_CAPABILITIES], "elicitation": {"form": {}}}}
SAMPLE = "print('雪')\n".encode() * 75
DESTINATION = {"host": "Reviews.Example.Invalid.", "protocol": "https"}


def instrument(fake):
    """Extra wire observations and fixtures live only in the disposable test double."""
    code = fake.read_text(encoding="utf-8")

    def replace(boundary, body):
        nonlocal code
        check(code.count(boundary) == 1, "Archived native fixture changed")
        code = code.replace(boundary, body)

    replace('if method in ("thread/start", "turn/start", "review/start", "turn/steer", "turn/interrupt"):',
            f'if method not in {sorted(NATIVE_OBSERVATIONS)!r} and method != "thread/resume":')
    # Exercise a real v0.4 command form that predates destination-specific
    # warnings. The disposable native does not make a network connection.
    command = '"approval": {"itemId": "c1", "command": "printf fixture",'
    replace(command, command + f' "networkApprovalContext": {DESTINATION!r},')
    # Issue two distinct inputs on a single Tasks handle. Answer only one.
    callback = '            turn["fixture_response"] = await ask(methods[prompt], {**common, **extras[prompt]})'
    replace(callback, '''
            if prompt == "file_approval":
                await asyncio.gather(ask(methods["approval"], {**common, **extras["approval"]}),
                                     ask(methods[prompt], {**common, **extras[prompt]}))
            else:
    ''' + callback)
    replace('            if "method" not in msg:', '''
            if "method" not in msg:
                with Path("writes").open("a", encoding="utf-8") as log:
                    print(json.dumps(["response", msg["id"], msg.get("result", {}).get("decision")]), file=log)''')
    replace('            if method == "turn/steer":', '''
            if method == "thread/start" and Path(p["cwd"]).name == "never":
                send({"id": msg["id"], "error": {"code": -32602, "message": "Rejected fixture thread"}})
                continue
            if method == "thread/resume":
                with Path("resumes").open("a", encoding="utf-8") as log:
                    print(p["threadId"], file=log)
            if method == "model/list" and Path("revise").exists():
                thread_id, turn_id = json.loads(Path("revise").read_bytes())
                Path("revise").unlink()
                event("item/fileChange/patchUpdated", {"threadId": thread_id, "turnId": turn_id, "itemId": "patch",
                    "changes": [{"path": "source.txt", "kind": {"type": "update"}, "diff": "+ changed"}]})
            if method == "turn/steer":''')
    # Make a stopped, unowned root available for native list and import.
    replace('                threads[tid] = {"id": tid, "options": p, "turns": []}', '''
                threads[tid] = {"id": tid, "options": p, "turns": []}
                if Path(p["cwd"]).name == "history":
                    threads["unowned"] = {"id": "unowned", "options": copy.deepcopy(p), "turns": []}
                    for child in ("archived-one", "archived-two"):
                        threads[child] = {"id": child, "parent_id": tid, "session_id": tid,
                            "options": copy.deepcopy(p), "archived": True, "turns": []}''')
    # Archived native children are deliberately not adopted. Observe the
    # actual native page immediately after thread/list selects its records.
    replace('            elif method == "thread/fork":', '''
                if limit == 1:
                    with Path("child-pages").open("a", encoding="utf-8") as log:
                        print(json.dumps({"parent": p.get("ancestorThreadId"), "archived": p.get("archived"),
                            "kinds": p.get("sourceKinds"), "cursor": p.get("cursor"), "offset": offset, "limit": limit,
                            "ids": [t["id"] for t in result["data"]], "next": result["nextCursor"]}), file=log)
            elif method == "thread/fork":''')
    # Multiple sub-16 KiB records make the *revision* exceed the index
    # threshold. The captured file independently exercises byte continuation.
    replace('        item = {"id": str(uuid.uuid4()), "type": "commandExecution", "command": "python -m unittest",', '''
        if prompt == "approval":
            for i in range(4):
                item = {"id": "output-" + str(i), "type": "commandExecution", "command": "fixture",
                    "cwd": thread["options"]["cwd"], "status": "completed", "exitCode": 0, "durationMs": 1,
                    "commandActions": [], "aggregatedOutput": "record " + str(i) + " " + "x" * 7000}
                event("item/completed", {**common, "item": item})
                turn["items"].append(item)
        item = {"id": str(uuid.uuid4()), "type": "commandExecution", "command": "python -m unittest",''')
    fake.write_text(code, encoding="utf-8")


def check_catalog(profile, tools, *, old):
    original = json.loads((ARCHIVE / f"tools-list-{profile.removeprefix('v0.4-')}.json").read_bytes())["tools"]
    if old or profile in LEGACY:
        check(tools == original, "Archived client catalog changed")
    else:
        # Refresh the old allowlist independently of the current registry.
        expected = {t["name"] for t in original}
        expected.difference_update(("codex_models", "codex_skills", "codex_capabilities", "codex_usage",
            "codex_diff", "codex_review_request", "codex_delegate", "codex_sessions", "codex_rename", "codex_archive"))
        expected.update(("codex_options", "codex_evidence", "codex_prompt_human"))
        if profile == "full":
            expected.update(("codex_organize", "codex_import"))
        check(len(expected) == len(tools) and {t["name"] for t in tools} == expected
              and all("request_id" not in t["inputSchema"]["properties"] for t in tools),
              f"Unexpected refreshed {profile} allowlist")


@asynccontextmanager
async def clients(installation, state, *, profiles=PROFILES):
    version = installation.version if isinstance(installation, Installation) else "0.5.0"
    config = state.with_suffix(".toml")
    if not config.exists():
        write_config(config, state, state.parent / "fake.py")
    async with run.owner(installation, config, version), AsyncExitStack() as stack:
        opened = []
        for profile in profiles:
            client = Client(config)
            client.process = await asyncio.create_subprocess_exec(*run.launch(installation, config),
                "serve", "--tool-profile", profile, cwd=config.parent, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=FRAME_LIMIT)
            client.reader = asyncio.create_task(client.read())
            stack.push_async_callback(run.close_frontend, client)
            hello = await client.request("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "upgrade", "version": "1"}})
            check(hello["result"]["serverInfo"]["version"] == version, "Stale installed frontend")
            await client.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            catalog = (await client.request("tools/list"))["result"]["tools"]
            check_catalog(profile, catalog, old=version == "0.4.0")
            if version == "0.5.0" and profile in PROFILES:
                frozen = ARCHIVE.parent / "audit-v0.5.0" / f"tools-list-{profile}.json"
                check(catalog == json.loads(frozen.read_bytes())["tools"], "Released 0.5 catalog changed")
            client.tool_count = len(catalog)
            opened.append(client)
        yield (*opened, config)


async def form_call(client, method, **params):
    return await client.request(method, {**params, "_meta": FORMS})


def answer(key, decision):
    return {key: {"action": "accept", "content": {"decision": decision}}}


def prompt(request_id, canonical):
    if canonical:
        return "codex_prompt_human", {"pending_request_id": request_id}
    return "codex_review_request", {"request_id": request_id, "mode": "prompt"}


async def issue(client, request_id, canonical):
    name, args = prompt(request_id, canonical)
    reply = await form_call(client, "tools/call", name=name, arguments=args)
    form = reply["result"]
    check(form["resultType"] == "input_required", "No approval form")
    key, = form["inputRequests"]
    return {"requestState": form["requestState"], "inputResponses": answer(key, "accept")}


async def partial_round(client, handle):
    async with asyncio.timeout(10):
        while True:
            issued = (await form_call(client, "tasks/get", taskId=handle))["result"]
            if len(issued.get("inputRequests", {})) == 2:
                break
            await asyncio.sleep(0.02)
    requests = issued["_meta"]["codex-local-mcp/pendingRequests"]
    command, = (r for r in requests if r["kind"] == "command_approval")
    patch, = (r for r in requests if r["kind"] == "file_approval")
    key = command["input_key"]
    reply = await form_call(client, "tasks/update", taskId=handle, inputResponses=answer(key, "decline"))
    check(reply["result"]["resultType"] == "complete", "Partial update failed")
    pending = (await form_call(client, "tasks/get", taskId=handle))["result"]
    check(set(pending["inputRequests"]) == {patch["input_key"]}, "Wrong input after partial answer")
    return {"handle": handle, "answered": key, "pending": patch["input_key"],
            "answer_id": command["id"], "request_id": patch["id"]}


async def seed_approvals(full, core, base, state, canonical):
    operation = "operation_id" if canonical else "request_id"
    evidence = "codex_evidence" if canonical else "codex_get"
    # Drop the caller's reply after its denial reaches the native worker.
    project = await full.tool("codex_projects", action="create", path=str(base / "answer"))
    (base / "answer" / "sample.py").write_bytes(SAMPLE)
    args = {"project_id": project["id"], operation: "answer", "prompt": "approval"}
    created = (await run.task(core, "tools/call", name="codex_start", arguments=args))["result"]
    started = await full.tool("codex_start", **args)
    waiting = await run.wait_status(core, started["id"], "waiting")
    binding = (await form_call(full, "tasks/get", taskId=created["taskId"]))["result"]
    key, = binding["inputRequests"]
    original = binding["inputRequests"][key]["params"]
    decision = original["requestedSchema"]["properties"]["decision"]
    check(DESTINATION["host"] in original["message"] and "grants this request once" in decision["description"]
          and set(decision["enum"]) == {"accept", "decline", "cancel"}, "Missing historical destination form")
    query = {"task_id": started["id"], "turn_id": started["turn_id"], "view": "result"}
    provisional = (await core.tool(evidence, **query))["result"]
    update = {"taskId": created["taskId"], "inputResponses": answer(key, "decline")}
    # No future is registered for this id. Observe the native result through
    # a second client before retrying the same form on the next installation.
    await full.send({"jsonrpc": "2.0", "method": "tasks/update", "id": "discard", "params": {**update, "_meta": FORMS}})
    await run.wait_status(core, started["id"], "completed")
    responses = [r for r in run.writes(state) if r[0] == "response"]
    check(len(responses) == 1 and responses[0][2] == "decline", "Missing or duplicate native denial")
    result = (await core.tool(evidence, **query))["result"]
    check(provisional["status"] == "inProgress" and result["status"] == "completed"
          and provisional["revision"] < result["revision"], "No distinct baseline revisions")
    captured, = (a for a in result["artifacts"] if a.get("path") == "sample.py" and a["kind"] == "captured")
    first = (await full.tool(evidence, task_id=started["id"], view="artifact",
                             artifact_id=captured["artifact_id"], limit=8))["artifact"]
    check(first["next_offset"] == 8 and base64.b64decode(first["data"]) == SAMPLE[:8], "Wrong first artifact bytes")
    (base / "answer" / "sample.py").write_bytes(b"changed after capture")
    page = (await core.tool(evidence, **query, result_id=result["result_id"], limit=2))["result"]
    check(page["next_offset"] == 2, "No baseline record continuation")

    handle, _, patch = await run.create_handle(full, core, base / "proposal", "file_approval", key=operation)
    await run.wait_status(core, patch["id"], "waiting")
    partial = await partial_round(core, handle)
    request_id = partial["request_id"]
    read = "codex_requests" if canonical else "codex_review_request"
    detail = ({"pending_request_id": request_id, "view": "details", "offset": 0} if canonical else
              {"request_id": request_id, "offset": 0})
    previous = await core.tool(read, **detail)
    old_form = await issue(core, request_id, canonical)
    (state / "revise").write_text(json.dumps([patch["thread_id"], patch["turn_id"]]), encoding="utf-8")
    if canonical:
        await full.tool("codex_options", kind="models")
    else:
        await full.tool("codex_models")
    async with asyncio.timeout(10):
        while True:
            current = await full.tool(read, **detail)
            if current["proposal_revision"] > previous["proposal_revision"]:
                break
            await asyncio.sleep(0.02)
    check(current["proposal_hash"] != previous["proposal_hash"], "Unchanged proposal hash")
    name, args = prompt(request_id, canonical)
    stale = await form_call(core, "tools/call", name=name, arguments=args, **old_form)
    check(stale["error"]["data"]["error"]["code"] == "stale_proposal", "Old proposal accepted")
    form = await issue(full, request_id, canonical)
    return dict(answer_id=waiting["pending_requests"][0]["id"], destination=DESTINATION,
                update=update, previous=previous, proposal=current,
                old_form=old_form, form=form, request_id=request_id, result=result, provisional=provisional,
                artifact=first, page=page, partial=partial)


async def seed_plan(full, base, canonical):
    project = await full.tool("codex_projects", action="create", path=str(base / "plan"))
    spec = {"version": 1, "name": "rehearsal", "nodes": [
        {"id": "one", "action": "start", "target": {"project_id": project["id"]}, "prompt": "echo"},
        {"id": "two", "action": "send", "target": {"node": "one"}, "after": ["one"], "prompt": "echo"}]}
    args = {"action": "submit", "operation_id" if canonical else "request_id": "plan", "spec": spec}
    submitted = await full.tool("codex_plans", **args)
    async with asyncio.timeout(15):
        while True:
            plan = await full.tool("codex_plans", action="inspect", plan_id=submitted["plan_id"])
            if plan["done"]:
                break
            await asyncio.sleep(0.03)
    check([n["id"] for n in plan["nodes"]] == ["one", "two"] and all(
        n["status"] == "succeeded" and n["attempts"] == 1 and n["result_ref"] for n in plan["nodes"]),
        "Dependency plan did not complete exactly once")
    return dict(spec=spec, plan=plan, submitted=submitted)


async def seed_routes(full, core, base, history, canonical):
    history_id = history["id"]
    key = "operation_id" if canonical else "request_id"
    root = {"project_id": history["project_id"], "thread_id": "unowned", "confirm_stopped": True}
    if canonical:
        imported = await full.tool("codex_import", operation_id="import", **root)
    else:
        imported = await full.tool("codex_sessions", action="import", request_id="import", **root)
    check(imported["thread_id"] == root["thread_id"], "Missing native import")
    target = {"task_id": imported["id"]}
    rename = {**target, "name": "Saved name"}
    if canonical:
        named = await full.tool("codex_organize", action="rename", operation_id="name", **rename)
        archived = await full.tool("codex_organize", action="archive", operation_id="hide", **target)
        restored = await full.tool("codex_organize", action="restore", operation_id="show", **target)
    else:
        named = await full.tool("codex_rename", request_id="name", **rename)
        archived = await full.tool("codex_archive", request_id="hide", **target)
        restored = await full.tool("codex_archive", action="unarchive", operation_id="show", **target)
    check(named["name"] == "Saved name" and archived["archived"] and not restored["archived"], "Organization failed")

    project = await full.tool("codex_projects", action="create", path=str(base / "delegate"))
    parent = await core.tool("codex_start", project_id=project["id"], prompt="echo", **{key: "parent"})
    await run.wait_status(core, parent["id"], "completed", released=True)
    delegate = {"task_id": parent["id"], "prompt": "Inspect",
                "contract": {"id": "review", "version": 1, "ttl_seconds": 3600}}
    name = "codex_send" if canonical else "codex_delegate"
    selected = {**delegate, "mode": "delegate"} if canonical else delegate
    refused = {**selected, key: "refused", "expected_turn_id": parent["turn_id"]}
    error = await run.failure(core, name, refused, "stale_turn")
    check(not error["uncertain"], "No definite baseline refusal")
    handle = (await run.task(core, "tools/call", name=name, arguments={**selected, key: "delegate"}))["result"]["taskId"]
    delegated = await full.tool(name, operation_id="delegate", **selected)
    await run.wait_status(core, parent["id"], "completed", released=True)
    queue = {"task_id": parent["id"], "action": "add", "prompt": "deferred"}
    queued = await full.tool("codex_queue", **{key: "queue"}, **queue)
    # Each row fixes both public spellings independently of the route registry.
    routes = (
        ("delegate", "codex_delegate", delegate, "codex_send", {**delegate, "mode": "delegate"},
         {"prompt": "Changed"}, delegated),
        ("import", "codex_sessions", {**root, "action": "import"}, "codex_import", root,
         {"archived": True}, imported),
        ("name", "codex_rename", rename, "codex_organize", {**rename, "action": "rename"},
         {"name": "Changed"}, named),
        ("hide", "codex_archive", target, "codex_organize", {**target, "action": "archive"},
         {"task_id": history_id}, archived),
        ("show", "codex_archive", {**target, "action": "unarchive"}, "codex_organize", {**target, "action": "restore"},
         {"task_id": history_id}, restored),
        ("queue", "codex_queue", queue, "codex_queue", queue, {"prompt": "Changed"}, queued),
    )
    return dict(routes=routes, refused=refused, delegate_handle=handle, queue=queued, parent=parent)


def check_child_pages(state, parent, saved, positions):
    path = state / "child-pages"
    observed = [json.loads(line) for line in path.read_bytes().splitlines()] if path.exists() else []
    scope = {"parent": parent, "archived": True, "limit": 1,
             "kinds": ["subAgent", "subAgentThreadSpawn", "subAgentReview", "subAgentCompact", "subAgentOther"]}
    pages = ({**scope, "cursor": None, "offset": 0, "ids": ["archived-one"], "next": saved},
             {**scope, "cursor": saved, "offset": 1, "ids": ["archived-two"], "next": None})
    check(saved == "1" and observed == [pages[i] for i in positions], "Wrong native child scope or position")


async def seed_never_started(client, base):
    project = await client.tool("codex_projects", action="create", path=str(base / "never"))
    args = {"operation_id": "never", "project_id": project["id"], "prompt": "echo"}
    failed = await client.request("tools/call", {"name": "codex_start", "arguments": args})
    check(failed["result"]["isError"], "Fixture start unexpectedly succeeded")
    error = failed["result"]["structuredContent"]["error"]
    check(error["code"] == "native_rejected", "Wrong refusal for unstarted task")
    listed = await client.tool("codex_list")
    task_id, = (t["id"] for t in listed["tasks"] if t["project_id"] == project["id"])
    resumed = await client.tool("codex_resume", task_id=task_id, operation_id="resolve-never")
    check(resumed["status"] == "failed" and resumed["native_conversation"] == "not_started"
          and resumed["id"] == task_id and not resumed.get("thread_id"), "No verified never-started task")
    return {"args": args, "id": task_id, "error": error, "resumed": resumed}


async def seed(full, core, base, state, history_id, *, canonical):
    history = await core.tool("codex_get", task_id=history_id)
    children = await core.tool("codex_subagents", task_id=history_id, archived=True, limit=1)
    check(children["nextCursor"], "Missing historical child position")
    check_child_pages(state, history["thread_id"], "1" if canonical else children["nextCursor"], (0,))
    never = await seed_never_started(core, base)
    plan = await seed_plan(full, base, canonical)
    routes = await seed_routes(full, core, base, history, canonical)
    approvals = await seed_approvals(full, core, base, state, canonical)
    return {**plan, **routes, "approval": approvals, "child_cursor": children["nextCursor"],
            "history_thread": history["thread_id"], "never": never}


async def check_routes(client, data, *, canonical, core):
    checked = 0
    for key, old_name, values, current_name, translated, change, prior in data["routes"]:
        if core and key != "delegate":
            continue
        name = current_name if canonical else old_name
        args = {**translated, "operation_id": key} if canonical else {**values, "request_id": key}
        replay = await client.tool(name, **args)
        check(replay == prior and replay["operation_id"] == key, f"Changed {key} acknowledgement")
        error = await run.failure(client, name, {**args, **change}, "operation_conflict")
        check(error["ids"]["operation_id"] == key, f"Wrong {key} conflict")
        checked += 1
        if key == "delegate":
            restored = (await run.task(client, "tools/call", name=name, arguments=args))["result"]
            check(restored["taskId"] == data["delegate_handle"], "Delegation spawned a new handle")
            terminal = (await run.task(client, "tasks/get", taskId=restored["taskId"]))["result"]
            body = terminal["result"]["structuredContent"]
            check(terminal["status"] == "completed" and body["turn_id"] == prior["turn_id"]
                  and body["delegation_contract"]["scope"] == prior["delegation_contract"]["scope"],
                  "Lost delegation scope")
    refused = dict(data["refused"])
    name = "codex_delegate"
    if canonical:
        name = "codex_send"
        if "request_id" in refused:
            refused.update(operation_id=refused.pop("request_id"), mode="delegate")
    error = await run.failure(client, name, refused, "stale_turn")
    check(not error["uncertain"] and error["ids"]["operation_id"] == "refused", "Lost definitive refusal")
    await run.failure(client, name, {**refused, "prompt": "different"}, "operation_conflict")
    if canonical:
        active = dict(data["args"])
        if "request_id" in active:
            active["operation_id"] = active.pop("request_id")
        restored = (await run.task(client, "tools/call", name="codex_start", arguments=active))["result"]
        check(restored["taskId"] == data["working"], "Live handle rebound")
        check(await client.tool("codex_start", **active) == data["running"], "Lost committed start")
        terminal = (await run.task(client, "tasks/get", taskId=data["terminal"]))["result"]
        run.check_terminal(terminal, data, upgraded=True)
        stale = dict(active)
        stale["request_id"] = stale.pop("operation_id")
        await run.failure(client, "codex_start", stale, "invalid_arguments")
        await run.failure(client, "codex_start", data["expired"], "operation_expired")
        await run.failure(client, "codex_start", {**data["expired"], "prompt": "different"}, "operation_expired")
        steering = {**data["steering"], "mode": "delegate"}
        error = await run.failure(client, "codex_send", steering, "operation_uncertain")
        check(error["uncertain"] and error["ids"]["operation_id"] == "inflight", "Wrong uncertain replay")
        await run.failure(client, "codex_send", {**steering, "prompt": "changed"}, "operation_conflict")
        await run.failure(client, "codex_send", {**steering, "mode": "steer"}, "operation_conflict")
        if core:
            await run.failure(client, "codex_list", {"source": "native", "project_id": active["project_id"]},
                              "tool_not_in_profile")
    else:
        await run.failure(client, name, {**refused, "operation_id": "other"}, "invalid_arguments")
    return checked


async def check_approvals(client, approval, *, canonical):
    partial = approval["partial"]
    for key in (partial["answered"], partial["pending"]):
        reply = await form_call(client, "tasks/update", taskId=partial["handle"], inputResponses=answer(key, "accept"))
        check(reply["error"]["data"]["error"]["code"] == "stale_request", "Old partial form accepted")
    update = approval["update"]
    key, = update["inputResponses"]
    for inputs in (update["inputResponses"], answer(key, "accept")):
        reply = await form_call(client, "tasks/update", taskId=update["taskId"], inputResponses=inputs)
        check(reply["error"]["data"]["error"]["code"] == "stale_request", "Consumed answer accepted twice")
    await run.failure(client, "codex_respond", {
        "pending_request_id" if canonical else "request_id": approval["answer_id"],
        "response": {"decision": "accept"}}, "stale_request")
    request_id = approval["request_id"]
    name, args = prompt(request_id, canonical)
    for token in (approval["old_form"], approval["form"]):
        reply = await form_call(client, "tools/call", name=name, arguments=args, **token)
        check(reply["error"]["data"]["error"]["code"] == "stale_request", "Expired form accepted")
    pending = await client.tool("codex_requests")
    check(not pending["requests"], "A disconnected approval is still pending")
    args = {"pending_request_id" if canonical else "request_id": request_id, "response": {"decision": "decline"}}
    await run.failure(client, "codex_respond", args, "stale_request")


async def check_plan(client, data, *, canonical):
    args = {"action": "submit", "spec": data["spec"], "operation_id" if canonical else "request_id": "plan"}
    replay = await client.tool("codex_plans", **args)
    check(replay == data["submitted"], "Plan receipt changed")
    await run.failure(client, "codex_plans", {**args, "spec": {**data["spec"], "name": "changed"}},
                      "operation_conflict")
    prior = data["plan"]
    plan = await client.tool("codex_plans", action="inspect", plan_id=prior["plan_id"])
    check(len(plan["nodes"]) == 2 and all(plan[k] == prior[k] for k in ("plan_id", "revision", "spec", "outcome", "done")),
          "Plan identity or state changed")
    for old, node in zip(prior["nodes"], plan["nodes"]):
        ref = {**old["result_ref"], "tool": "codex_evidence" if canonical else "codex_get"}
        check(node == {**old, "result_ref": ref}, "Dependency binding changed")
        result = (await client.tool(ref["tool"], **ref["arguments"]))["result"]
        check(result["result_id"] == ref["result_id"] and result["turn_id"] == node["turn_id"],
              "Plan evidence rebound")


async def check_evidence(client, approval, *, canonical):
    name = "codex_evidence" if canonical else "codex_get"
    prior, first = approval["result"], approval["page"]
    query = {"task_id": prior["task_id"], "turn_id": prior["turn_id"], "view": "result"}
    earlier = approval["provisional"]
    check((await client.tool(name, **query, result_id=earlier["result_id"]))["result"] == earlier,
          "Provisional evidence revised in place")
    offset = first["next_offset"]
    rest = (await client.tool(name, **query, result_id=prior["result_id"], offset=offset))["result"]
    combined = {**rest, **{key: first[key] + rest[key] for key in rest["counts"]}}
    check(combined == prior, "Evidence record continuation changed")
    await run.failure(client, name, {**query, "result_id": prior["result_id"], "turn_id": "other"}, "not_found")
    artifact = approval["artifact"]
    tail = (await client.tool(name, task_id=prior["task_id"], view="artifact", artifact_id=artifact["artifact_id"],
                              offset=artifact["next_offset"]))["artifact"]
    raw = base64.b64decode(artifact["data"], validate=True) + base64.b64decode(tail["data"], validate=True)
    check(raw == SAMPLE and tail["sha256"] == artifact["sha256"] == hashlib.sha256(raw).hexdigest()
          and tail["next_offset"] is None and tail["offset"] == 8, "Captured byte continuation changed")
    await run.failure(client, name, {"task_id": approval["proposal"]["task_id"], "view": "artifact",
                      "artifact_id": artifact["artifact_id"]}, "artifact_not_found")


async def check_scans(current, legacy, data):
    old = {"task_id": data["history_id"], "archived": True, "limit": 1}
    for client in (current, legacy) if legacy else (current,):
        await run.failure(client, "codex_subagents", {**old, "cursor": data["child_cursor"]}, "cursor_expired")
    token = (await current.tool("codex_subagents", **old))["nextCursor"]
    check(token and token != data["child_cursor"], "Released child cursor was reused")
    await run.failure(current, "codex_subagents", {**old, "cursor": token, "archived": False}, "cursor_expired")
    check(not (await current.tool("codex_subagents", **old, cursor=token))["nextCursor"], "Child scan stalled")
    history = await current.tool("codex_history", task_id=data["history_id"], limit=7)
    await run.failure(current, "codex_history", {"task_id": data["parent"]["id"], "cursor": history["nextCursor"]},
                      "cursor_expired")
    for name, options, key, cursor, offset, changed in (
        ("codex_list", {}, "tasks", "cursor", "offset", {"view": "compact"}),
        ("codex_events", {"view": "outcome"}, "outcomes", "tasks_cursor", "tasks_offset",
         {"include_descendants": False}),
    ):
        args = {**options, "limit": 1}
        page = await current.tool(name, **args)
        token = page["next_cursor" if name == "codex_list" else "tasks_next_cursor"]
        check(token and token.startswith("page:"), "No scoped scan cursor")
        await run.failure(current, name, {**args, cursor: token, **changed}, "cursor_expired")
        await run.failure(current, name, {**args, offset: 1}, "invalid_arguments")
        following = await current.tool(name, **args, **{cursor: token})
        check(page[key][0]["id"] != following[key][0]["id"], "Scan repeated a task")
        if legacy:
            await run.failure(legacy, name, {**args, cursor: token}, "invalid_arguments")
            old = await legacy.tool(name, **args, **{offset: 1})
            check(following[key][0]["id"] == old[key][0]["id"], "Wrong scan continuation")


def resumes(state):
    path = state / "resumes"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


async def in_place_upgrade(installed, state, backup, stopped, data):
    """Open the actual stopped state before testing crash recovery on copies."""
    writes, resumed = run.writes(state), resumes(state)
    counts = Counter(entry[0] for entry in writes)
    check(all(counts[method] == 1 for method in ("thread/name/set", "thread/archive", "thread/unarchive",
          "thread/queue/add", "turn/steer")) and not counts["turn/interrupt"]
          and [r[2] for r in writes if r[0] == "response"] == ["decline", "decline"],
          "Wrong baseline side effects")
    identity = data["approval"]["result"]["result_id"]
    # A separate check for the optional index. Remove only derived offsets
    # in this disposable installation and require an identical lazy rebuild.
    pages = []
    for attempt in range(2):
        if attempt:
            with closing(sqlite3.connect(state / "state.sqlite3")) as db, db:
                removed = db.execute("DELETE FROM evidence_offsets WHERE result_id=?", (identity,)).rowcount
                check(removed == len(pages[0]), "Missing index repair fixture")
        async with clients(installed, state) as (full, core, _):
            status = await full.tool("codex_status")
            check(status["state_schema_version"] == 11 and status["codex_version"] == "codex-cli 0.167.0"
                  and not status["approval_relay"] and not status["allow_external_tools"], "Unsafe operator settings")
            await check_evidence(core, data["approval"], canonical=True)
            await check_plan(full, data, canonical=True)
            terminal = (await run.task(core, "tasks/get", taskId=data["terminal"]))["result"]
            run.check_terminal(terminal, data, upgraded=True)
        upgrade_state.schema(backup, state, indexed=True)
        with run.offline_database(state) as db:
            upgrade_state.verify_in_place(stopped, db, data["parent"]["id"])
            pages.append(set(db.execute("SELECT * FROM evidence_offsets WHERE result_id=?", (identity,))))
        check(run.writes(state) == writes and resumes(state) == resumed, "In-place upgrade replayed native work")
    check(pages[0] == pages[1] and len(pages[0]) > 1, "Inconsistent rebuilt evidence offsets")
    return len(pages[0])


async def check_claims(client, data):
    for key, kind, field in (("parent", "queue", "reserved_turns"), ("running", "turn", "reserved_children")):
        task_id = data[key]["id"]
        actual = await client.tool("codex_get", task_id=task_id)
        check(actual["workspace_reserved"] and actual["family_usage"][field] == 1
              and any(c["kind"] == kind and c["family_id"] == task_id for c in actual["workspace_claims"]),
              "Lost live reservation or claim on reopen")
    never = data["never"]
    unstarted = await client.tool("codex_get", task_id=never["id"])
    check(unstarted["id"] == never["id"] and unstarted["status"] == "failed" and not unstarted.get("thread_id")
          and not unstarted.get("turn_id") and not unstarted["workspace_reserved"], "Lost never-started task")
    recovered = await client.tool("codex_resume", task_id=never["id"], operation_id="resolve-never")
    check(recovered == never["resumed"], "Changed never-started receipt")
    await run.failure(client, "codex_start", never["args"], never["error"]["code"])
    await run.failure(client, "codex_start", {**never["args"], "prompt": "changed"}, "operation_conflict")


async def replay_copy(installed, state, data, label, catalogs, replays):
    bridge, upgrade = label == "bridge", label == "upgrade"
    profiles = (*PROFILES, *LEGACY) if bridge else PROFILES
    async with clients(installed, state, profiles=profiles) as group:
        full, core, _ = group[-3:]
        await check_claims(core, data)
        await run.replay_legacy(full, core, state, data, upgraded=upgrade or bridge,
                                canonical=upgrade or data["canonical"])
        if upgrade:
            handle = data["approval"]["partial"]["handle"]
            observed = (await form_call(core, "tasks/get", taskId=handle))["result"]
            check(observed["taskId"] == handle and observed["status"] == "working"
                  and not observed.get("inputRequests"), "Stale partial form is still actionable")
        for profile, client in zip(profiles, group[:-1], strict=True):
            canonical = installed.version != "0.4.0" and profile in PROFILES
            surface = profile if upgrade else f"{label}-{profile}"
            catalogs[surface] = client.tool_count
            replays[surface] = await check_routes(client, data, canonical=canonical, core=profile.endswith("core"))
            await check_approvals(client, data["approval"], canonical=canonical)
            await check_evidence(client, data["approval"], canonical=canonical)
            if profile.endswith("full"):
                await check_plan(client, data, canonical=canonical)
                queued = await client.tool("codex_queue", task_id=data["parent"]["id"], action="list")
                check(queued["data"] == [data["queue"]["queuedSubmission"]], "Changed queued submission")
        check(not run.writes(state) and not resumes(state), "Receipt recovery crossed the native write boundary")
        if installed.version == "0.4.0":
            children = await core.tool("codex_subagents", task_id=data["history_id"], archived=True, limit=1,
                                       cursor=data["child_cursor"])
            check(not children["nextCursor"], "Rollback lost native child position")
        else:
            await check_scans(group[1], core if bridge else None, data)
        if upgrade:
            await run.recover_active(full, core, state, data)
    check_child_pages(state, data["history_thread"], "1", (1,) if installed.version == "0.4.0" else (0, 1))
    check(resumes(state) == ([data["running"]["thread_id"]] if upgrade else []), "Unexpected native resume")
    check(len(run.writes(state)) == (3 if upgrade else 0), "Unexpected native write during shutdown")


def check_retired_profiles(installed, config):
    for profile in LEGACY:
        for action in (("serve",), ("call", "codex_status")):
            probe = subprocess.run([*run.launch(installed, config), *action, "--tool-profile", profile],
                                   cwd=config.parent, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
            check(probe.returncode == 2 and not probe.stdout and b"--tool-profile" in probe.stderr
                  and profile.encode() in probe.stderr, "Retired profile accepted or silently switched")


async def rehearsal(base, candidate_wheel=None, from_version="0.4.0"):
    release, backup, state = base / "release", base / "backup", base / "original"
    run.snapshot(release, base / "fake.py", from_version)
    instrument(base / "fake.py")
    sources = {from_version: release}
    if from_version == "0.4.0":
        sources["0.5.0"] = base / "v050"
        archive_sources(sources["0.5.0"], "0.5.0")
    installer = Installer(base, sources, candidate_wheel)
    old = installer.install(from_version)
    backup.mkdir(mode=0o700)
    data = await run.prepare(old, base, backup, connect=clients, enrich=seed)
    original = run.verified_backup(backup)
    before = run.verify_receipts(backup, None, False)
    rows = upgrade_state.baseline_counts(backup, data)
    config = state.with_suffix(".toml")
    settings = config.read_bytes()
    catalogs, replays, effects = {}, {}, Counter()
    with closing(sqlite3.connect(":memory:")) as stopped:
        upgrade_state.schema(backup, state, indexed=False)
        with run.offline_database(state) as db, run.offline_database(backup) as online:
            db.backup(stopped)
            upgrade_state.verify_shutdown(online, stopped, data)
        path = list(installer.wheels)
        for version in [*path[1:], from_version]:
            installed = installer.install(version)
            label = "rollback" if version == from_version else "upgrade" if version == __version__ else "bridge"
            if label == "upgrade":
                check_retired_profiles(installed, config)
            if label != "rollback":
                # Keep the actual stopped directory across all forward installations.
                index_rows = await in_place_upgrade(installed, state, backup, stopped, data)
            # Rehearse crash recovery independently, always restoring a verified
            # original backup. Rollback never opens a newer store with an older binary.
            preserved = base / "stopped"
            state.rename(preserved)
            check(run.verified_backup(backup) == original, "Original backup changed")
            shutil.copytree(backup, state)
            check(run.verified_backup(state) == original, "Restore differs from the backup")
            await replay_copy(installed, state, data, label, catalogs, replays)
            effects.update(row[0] for row in run.writes(state))
            run.verify_receipts(state, before, label == "upgrade")
            upgrade_state.verify_reopen(backup, state, data, upgraded=label == "upgrade", bridge=label == "bridge")
            check(config.read_bytes() == settings, "Operator settings changed")
            check(run.verified_backup(backup) == original, "Original backup changed")
            state.rename(base / ("after-" + label))
            preserved.rename(state)
    return {"status": "passed", "baseline": REVISIONS[from_version], "candidate": __version__, "schema": 11,
            "native": "fixture", "upgrade_path": path, "private_backup": "verified",
            "installed_wheels_sha256": installer.digests, "in_place_upgrade": "passed", "same_config": True,
            "profiles": list(PROFILES), "candidate_profiles": list(PROFILES), "broker_mismatch": "refused",
            "bridge_profiles": list(LEGACY) if from_version == "0.4.0" else [], "backup_rows": rows,
            "catalog_sizes": catalogs, "route_replays_and_conflicts": replays,
            "history_turns": len(data["turns"]), "journal_events": len(data["events"]), "journal_continuation": "passed",
            "upgrade_history_cursor": "restart", "upgrade_child_cursor": "restart", "inflight_after_restart": "uncertain",
            "approval_after_restart": "expired", "replayed_answers": effects["response"], "unauthorized_acceptances": 0,
            "replayed_writes": 0, "explicit_interrupts": effects["turn/interrupt"], "fresh_turns": effects["turn/start"],
            "rebuilt_evidence_offsets": index_rows, "partially_answered_form": "expired",
            "never_started": "preserved", "queued_entries": "preserved", "tombstones": "preserved",
            "pinned_artifact_bytes": len(SAMPLE), "rollback_from_backup": "passed"}
