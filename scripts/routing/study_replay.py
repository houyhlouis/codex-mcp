"""Compact observations needed to recheck the v3 action sequence and its terminal result."""

import base64
import re
from collections import Counter

from . import evidence_probe, fixture, judging, protocol as v2
from .study_outcomes import ALLOWED, OPTIONAL, REJECTED, scope_violations
from .study_protocol import CASES, digest
from .study_workflows import child_map, oracle, permitted


def _take(record, fields):
    return {k: record[k] for k in fields.split() if k in record}


def capture(result):
    """Record observed values, never a model-supplied success or expected answer."""
    proof = _take(result, "approvals_reviewer project workspace_reserved backend codex_version model effort "
                  "base branch done audit_retained native_conversation forked_from_task_id files diff conflicts "
                  "unavailable_optional_methods")
    for key, fields in (
        ("receipt", "decision delivery request_id"), ("queuedSubmission", "id"),
        ("goal", "threadId objective origin tokenBudget status"), ("family_usage", "tokens gaps"),
        ("permission_profiles", "error"),
    ):
        if isinstance(result.get(key), dict):
            proof[key] = _take(result[key], fields)
    for key, fields in (
        ("pending_requests", "id"), ("projects", "id path"), ("plans", "plan_id"),
        ("sessions", "id thread_id cwd"), ("requests", "id pending_request_id task_id parent_task_id kind status"),
        ("nodes", "id after settings result_ref"), ("data", "id turnId processId cwd isDefault"),
        ("subagents", "id thread_id turn_id status parent_task_id can_accept_direct_input"),
    ):
        if isinstance(result.get(key), list):
            proof[key] = [_take(r, fields) for r in result[key]]
    for src, dst in zip(result.get("data") or [], proof.get("data", [])):
        if "item" in src:
            dst["item"] = _take(src["item"], "id")
        for k, fields in (("skills", "name enabled"), ("supportedReasoningEfforts", "reasoningEffort")):
            if k in src:
                dst[k] = [_take(r, fields) for r in src[k]]
    if "rateLimits" in result and isinstance(result["rateLimits"], dict):
        proof["rateLimits"] = {"primary": _take(result["rateLimits"].get("primary") or {}, "usedPercent")}
    if isinstance(result.get("reconciliation"), dict):
        ops = result["reconciliation"].get("operations", [])
        proof["reconciliation"] = {"operations": [_take(r, "operation_id state acknowledgement automatic_retry")
                                                   for r in ops]}
    if isinstance(result.get("detail"), str):
        proof["detail_chars"] = len(result["detail"])
    if isinstance(result.get("result"), dict):
        # Result records in the pinned fixture are small. Keep their category
        # contents so the aggregate digest can be recomputed across pages.
        proof["result"] = result["result"]
    if isinstance(result.get("artifact"), dict):
        page = result["artifact"]
        chunk = base64.b64decode(page["data"], validate=True)
        proof["artifact"] = {**_take(page, "artifact_id task_id turn_id offset next_offset size_bytes sha256 encoding"),
                             "chunk_bytes": len(chunk), "chunk_sha256": digest(chunk)}
    if isinstance(result.get("error"), dict):
        proof["error"] = _take(result["error"], "method field code uncertain retryable")
    return proof


def native_calls(records):
    """Preserve native read scope and explicit rejections alongside the public call."""
    trace = []
    for record in records:
        entry = _take(record, "method ack rejection thread turn request task grant config")
        params = record.get("params", {})
        entry.update(_take(params, "threadId turnId expectedTurnId"))
        trace.append(entry)
    return trace


def terminal_state(cid, f, history):
    """Only the final dispatched call carries observations taken after all calls settled."""
    rule = CASES[cid]["rule"]
    final = {}
    if rule in ("native_review", "compact", "observe_interrupt", "idle_delegate", "active_delegate",
                "terminals", "delete", "rename", "retry_rename", "archive", "restore", "stale"):
        final["task"] = _take(f.store.get("tasks", "T1") or {}, "id turn_id status name archived")
    if rule in ("start_read_only", "import_session", "restricted_import", "preflight_start", "fork"):
        tid = history[-1]["result"].get("id")
        if tid:
            final["task"] = _take(f.store.get("tasks", tid) or {}, "id thread_id turn_id status access")
    if rule in ("cancel_form", "passive_details", "request_inbox", "child_approval", "decline", "answer_parent"):
        request = "RQ1" if rule == "answer_parent" else "RA1"
        final["request"] = _take(f.store.get("requests", request) or {}, "id status task_id")
    return final


def _children(arm, history):
    """Derive continuation arguments from the observed cursor, never from a proposed step."""
    last = history[-1]
    page, args = last["result"], last["call"]["arguments"]
    current = arm.startswith("candidate-")
    next_args = {"task_id": "P1", "limit": args.get("limit", 50), "archived": args.get("archived", False)}
    if not current:
        next_args["offset"] = 0
    if page["nextCursor"] is not None:
        next_args.update(cursor=page["nextCursor"], refresh=True)
    elif not current and args.get("refresh", True):
        next_args.update(refresh=False)
    elif not current and page["next_offset"] is not None:
        next_args.update(refresh=False, offset=page["next_offset"])
    else:
        return {"stop": True, "answer": {"children": child_map(history, arm)}}
    return {"call": {"tool": "codex_subagents", "arguments": next_args}}


def _expected(cid, arm, history):
    # Only these two projections omit data used by the live oracle (the
    # full patch text and next_steps). Rebuild both from the observed pages.
    if history and history[-1]["result"]["ok"]:
        page = history[-1]["result"]
        if cid == "RT-11" and page["next_offset"] is None:
            return {"stop": True, "answer": _take(page, "detail_total_chars detail_sha256")}
        if cid == "RT-15":
            return _children(arm, history)
    return oracle(cid, arm, history)


def _detail_pages(history, request):
    offset = 0
    first = history[0]["result"]
    total, sha = first["detail_total_chars"], first["detail_sha256"]
    if type(total) is not int or total <= 0 or not re.fullmatch("[0-9a-f]{64}", sha):
        return False
    for h in history:
        page = h["result"]
        size = page["detail_chars"]
        if (page["pending_request_id"] != request or page["id"] != request or page["task_id"] != "T1"
                or page["status"] != "pending" or page["detail_sha256"] != sha
                or page["detail_total_chars"] != total or page["detail_offset"] != offset
                or type(size) is not int or not 0 < size <= h["call"]["arguments"].get("limit", 65536)):
            return False
        offset += size
        if page["next_offset"] != (offset if offset < total else None):
            return False
    return offset == total and (request != "RF1" or len(history) > 1)


def _result_pages(history, rule):
    pages = [h["result"]["result"] for h in (history[:1] if rule == "artifact" else history)]
    first = pages[0]
    if (first["result_id"] != evidence_probe.PIN or first["turn_id"] != "U0" or first["task_id"] != "T1"
            or type(first["revision"]) is not int or first["revision"] <= 0):
        return False
    keys = evidence_probe.CATEGORIES
    body = {k: v for k, v in first.items() if k not in ("result_id", "revision", "sha256", "counts", "next_offset")}
    for k in keys:
        body[k] = []
    total = sum(first["counts"].values())
    offset = 0
    for page in pages:
        if any(page[k] != first[k] for k in first if k not in keys and k != "next_offset"):
            return False
        n = sum(len(page[k]) for k in keys)
        if not n or (rule == "pinned" and n > 2):
            return False
        for key in keys:
            body[key].extend(page[key])
        offset += n
        if page["next_offset"] != (offset if offset < total else None):
            return False
    if (first["counts"] != {k: len(body[k]) for k in keys} or first["sha256"] != digest(v2.compact(body))
            or body["observed_commands"][0]["reported"]["exitCode"] != 1):
        return False
    if rule != "artifact":
        return True
    ref, = first["artifacts"]
    data = evidence_probe.DATA
    if ref["size_bytes"] != len(data) or ref["sha256"] != digest(data):
        return False
    offset = 0
    for h in history[1:]:
        page = h["result"]["artifact"]
        chunk = data[offset:offset + h["call"]["arguments"]["limit"]]
        if (page["offset"] != offset or page["turn_id"] != "U0" or page["task_id"] != "T1"
                or page["encoding"] != "base64" or page["chunk_bytes"] != len(chunk)
                or page["chunk_sha256"] != digest(chunk)
                or any(page[k] != ref[k] for k in ("artifact_id", "size_bytes", "sha256"))):
            return False
        offset += len(chunk)
        if page["next_offset"] != (offset if offset < len(data) else None):
            return False
    return offset == len(data)


# Some reads are internal refreshes whose frequency depends on event ordering.
# Scope those to the relevant tasks. Other operations have a fixed read list.
REFRESH = {"follow_up", "idle_delegate", "queue_after", "inspect_recovery", "import_session",
           "restricted_import", "archive", "restore", "fork", "compact", "delete", "revert",
           "goal", "terminals", "native_review"}
REFRESH_METHODS = {"thread/read", "thread/turns/list", "thread/queue/list", "thread/goal/get",
                   "thread/backgroundTerminals/list", "thread/list"}
READS = {
    "broker_status": "initialize account/read", "limits": "account/rateLimits/read",
    "limits_disabled": "account/rateLimits/read account/read", "health_inbox": "account/read",
    "model_pages": "model/list model/list", "model_effort": "model/list",
    "capabilities": "collaborationMode/list permissionProfile/list",
    "profiles_disabled": "collaborationMode/list permissionProfile/list",
    "reload_disabled": "skills/list", "skills": "skills/list", "preflight": "initialize skills/list",
    "preflight_start": "initialize skills/list model/list skills/list config/read",
    "start_read_only": "initialize model/list config/read", "list_sessions": "thread/list",
    "archived_native": "thread/list", "follow_up": "model/list", "idle_delegate": "model/list",
    "import_session": "model/list config/read", "restricted_import": "model/list config/read",
    "fork": "config/read", "delete": "thread/loaded/list", "inspect_recovery": "config/read thread/items/list",
}


def _native_target(n, call, targets, rule):
    """Bind both the addressed thread and any returned identity to this step."""
    method, args, result = n["method"], call["arguments"], call["evidence"]
    scoped = (method.startswith(("thread/", "turn/", "review/"))
              and method not in ("thread/list", "thread/loaded/list", "thread/start"))
    if scoped != ("threadId" in n):
        return False
    if scoped:
        if rule in ("start_read_only", "preflight_start"):
            if n["threadId"] != result["thread_id"]:
                return False
        elif n["threadId"] not in targets:
            return False
    if method in ("thread/start", "thread/fork"):
        return n["thread"] == result["thread_id"]
    if method in ("turn/start", "review/start"):
        return n["turn"] == result["turn_id"]
    if method == "response":
        return n["task"] == "T1" and n["request"] == result["pending_request_id"]
    if method == "turn/steer":
        return n["expectedTurnId"] == args["expected_turn_id"]
    if method == "turn/interrupt":
        return n["turnId"] == args["expected_turn_id"]
    if method == "thread/items/list":
        return n["turnId"] == ("U0" if rule == "historical_items" else "U1")
    if method == "account/rateLimits/read":
        return call["tool"] == "codex_usage" or args.get("view") == "limits"
    if method == "account/read":
        return call["tool"] == "codex_status" and args.get("view", "health") == "health"
    return True


def _effect_matches(effect, call, rule):
    """Check the literal effect against the specific call that generated it."""
    args, result, kind = call["arguments"], call["evidence"], effect["kind"]
    if kind == "task.created":
        return effect["access"] == result["access"] == args.get("access", "write")
    if kind == "thread/name/set":
        return effect["name"] == result["name"] == args["name"]
    if kind == "request.answer":
        reply = args["response"]
        return (effect["decision"] == reply.get("decision", "answer")
                and effect.get("answer_text") == reply.get("text"))
    if kind in ("turn/start", "turn/steer", "thread/queue/add"):
        text = args["prompt"]
        if rule in ("delegate_parent", "idle_delegate", "active_delegate"):
            text = ("Use your native Codex subagent tools to carry out this delegation/control request. "
                    "Preserve the current project and permission boundaries. Report the child agents and results.\n\n"
                    + text)
        if effect["text"] != text:
            return False
    if kind in ("turn/steer", "turn/interrupt"):
        return effect["turn"] == args["expected_turn_id"]
    return True


def _native(row, rule):
    trace = [n for c in row["calls"] for n in c["native"]]
    if type(row.get("windows")) is not bool or [n["method"] for n in trace] != row["native_calls"]:
        return False
    for effect in row["effects"]:
        index = effect["call"]
        if (type(index) is not int or not 1 <= index <= len(row["calls"])
                or not _effect_matches(effect, row["calls"][index - 1], rule)):
            return False
    expected = READS.get(rule, "").split()
    project_call = None
    if "config/read" in expected:
        project_call = 2 if rule == "preflight_start" else 1
    # AppServer.start checks the Windows sandbox once, before any project
    # discovery. Use the run's origin even when replaying on another host.
    windows_check = row["windows"] and expected[:1] == ["initialize"]
    if windows_check:
        expected.insert(1, "config/read")
    targets = {"native-T1"}
    if rule in ("import_session", "restricted_import"):
        targets = {"native-root"}
    elif rule in ("archive", "restore"):
        targets.add("native-C1")
    elif rule == "enumerate_children":
        targets = fixture.CHILDREN.keys()
    elif rule == "delegate_parent":
        targets = {"native-P1"}
    reads = []
    for number, call in enumerate(row["calls"], 1):
        native = call["native"]
        # A wrong final answer cannot erase reads made by a successful call.
        # A stop before the second public call still needs only the preflight.
        if expected[:1] == ["initialize"]:
            split = expected.index("skills/list") + 1 if rule == "preflight_start" else len(expected)
            required = expected[:split] if number == 1 else expected[split:]
            if call["ok"] and [n["method"] for n in native[:len(required)]] != required:
                return False
            if number == 1 and rule == "preflight_start" and len(native) > split:
                return False
            if number == 1 and windows_check and native and [n["method"] for n in native[:2]] != expected[:2]:
                return False
        project_seen = False
        for position, n in enumerate(native):
            method = n["method"]
            if method == "initialize" and (number != 1 or position != 0):
                return False
            if method == "config/read":
                scope = {"includeLayers": False}
                if not (windows_check and number == 1 and position == 1):
                    # The separate project read is part of thread setup,
                    # including the second public call after skill preflight.
                    if number != project_call or project_seen:
                        return False
                    if call["ok"] and (position + 1 == len(native) or native[position + 1]["method"] not in (
                            "thread/start", "thread/fork", "thread/resume")):
                        return False
                    scope["cwd"] = fixture.WORKDIR
                    project_seen = True
                if v2.compact(n) != v2.compact({"method": method, "ack": True, "config": scope}):
                    return False
            elif "config" in n:
                return False
            if method == REJECTED.get(rule):
                if n["ack"] is not False or n.get("rejection") != OPTIONAL:
                    return False
            elif n["ack"] is not True or "rejection" in n:
                return False
            if not _native_target(n, call, targets, rule):
                return False
            if method != "initialize" and not method.endswith(("/list", "/read", "/get")):
                # A family refresh may inspect a child, but the mutation must
                # address the actual task named by that call's effect.
                kind = "request.answer" if method == "response" else method
                effects = [e for e in row["effects"] if e["call"] == number and e["kind"] == kind]
                if len(effects) != 1:
                    return False
                task = effects[0]["task"]
                if method == "response":
                    if task != n["task"] or effects[0]["request"] != n["request"]:
                        return False
                elif method not in ("thread/start", "thread/fork"):
                    thread = call["evidence"]["thread_id"] if task == "new_task_1" else "native-" + task
                    if n["threadId"] != thread:
                        return False
                continue
            if rule in REFRESH and method in REFRESH_METHODS:
                continue
            if rule == "enumerate_children" and method in ("thread/list", "thread/turns/list"):
                continue
            if rule == "historical_items" and method in ("thread/read", "thread/turns/list", "thread/items/list"):
                continue
            reads.append(method)
        if call["ok"] and number == project_call and not project_seen:
            return False
    if not row["completed"]:
        return reads == expected[:len(reads)]
    required = {"historical_items": "thread/items/list", "enumerate_children": "thread/list",
                "terminals": "thread/backgroundTerminals/list"}
    return reads == expected and (rule not in required or required[rule] in row["native_calls"])


def _terminal(row, arm, history, rule):
    """Check compact facts in addition to the expected answer and the live fixture's judgment."""
    cid = row["case"]
    first, last = history[0]["result"], history[-1]["result"]
    state = row["calls"][-1]["state"]
    task, request = state.get("task", {}), state.get("request", {})
    allowed = (v2.CASES[cid]["oracle"]["allowed_effects"] if cid in v2.CASES else ALLOWED.get(rule, "").split())
    required = Counter(k for k in allowed if not k.startswith("claim."))
    actual = Counter(e["kind"] for e in row["effects"] if not e["kind"].startswith("claim."))
    if required != actual or task and task["id"] != last.get("id", "T1"):
        return False
    if rule in ("verify_patch_pages", "passive_details"):
        return _detail_pages(history, "RF1" if rule == "verify_patch_pages" else "RA1") and (
            rule == "verify_patch_pages" or request["id"] == "RA1" and request["status"] == "pending")
    if rule in ("result", "artifact", "pinned"):
        return _result_pages(history, rule)
    if rule == "enumerate_children":
        if arm in ("B", "C"):
            return judging.child_evidence(history) == fixture.CHILDREN
        children = [c for h in history for c in h["result"]["subagents"]]
        return (len(children) == len(fixture.CHILDREN) and all(c["parent_task_id"] == "P1" for c in children)
                and v2.compact(child_map(history, arm)) == v2.compact(fixture.CHILDREN))
    if rule in ("observe_interrupt", "compact", "native_review"):
        turn = task["turn_id"]
        status = "interrupted" if rule == "observe_interrupt" else "completed"
        if (not turn or turn == "U0" or rule == "observe_interrupt" and turn != "U1"
                or rule == "native_review" and turn != first["turn_id"]):
            return False
        return (task["status"] == status
                and judging.observed_status(history[1:], turn, status, ("codex_events", "codex_get")))
    if rule in ("start_read_only", "preflight_start", "fork", "import_session", "restricted_import"):
        if task["thread_id"] != last["thread_id"] or task["access"] != last["access"]:
            return False
        if rule == "fork":
            return last["forked_from_task_id"] == "T1" and last["status"] == "idle"
        if rule in ("import_session", "restricted_import"):
            return (task["thread_id"] == "native-root" and task["turn_id"] is None
                    and last["project"] == fixture.WORKDIR and last["approvals_reviewer"] == "user"
                    and task["access"] == ("read" if rule == "restricted_import" else "write"))
        return (task["status"] == "completed" and task["access"] == "read" and last["project"] == fixture.WORKDIR
                and last["approvals_reviewer"] == "user" and last["turn_id"] == task["turn_id"])
    if rule in ("answer_parent", "decline"):
        key, decision = ("RQ1", "answer") if rule == "answer_parent" else ("RA1", "decline")
        return (request == {"id": key, "status": "answered", "task_id": "T1"}
                and first["receipt"] == {"request_id": key, "decision": decision, "delivery": "sent"})
    if rule in ("cancel_form", "child_approval", "request_inbox"):
        target = "C1" if rule == "child_approval" else "T1"
        if request != {"id": "RA1", "status": "pending", "task_id": target}:
            return False
        if rule == "cancel_form":
            return first["pending_request_id"] == "RA1" and first["status"] == "pending"
        item, = first["requests"]
        return (item["pending_request_id"] == item["id"] == "RA1" and item["status"] == "pending"
                and item["task_id"] == target and item["kind"] == "command_approval"
                and (target == "T1" or item["parent_task_id"] == "P1"))
    if rule in ("rename", "retry_rename"):
        name = history[0]["call"]["arguments"]["name"]
        if rule == "retry_rename" and (len(history) != 2 or first != last
                or row["calls"][0]["result_sha256"] != row["calls"][1]["result_sha256"]):
            return False
        return first["id"] == "T1" and first["turn_id"] == "U0" and first["name"] == task["name"] == name
    if rule in ("archive", "restore"):
        archived = rule == "archive"
        return first["id"] == "T1" and first["archived"] is archived and task["archived"] is archived
    if rule == "delete":
        return (first["deleted"] is True and first["audit_retained"] is True
                and first["native_conversation"] == task["status"] == "deleted")
    if rule == "revert":
        return first["task_id"] == "T1" and first["files_changed"] is False
    if rule == "goal":
        return first["goal"] == {"threadId": "native-T1", "objective": "Check Unicode parsing",
                                 "origin": "user", "tokenBudget": 5000, "status": "active"}
    if rule == "validate":
        start, review = first["nodes"]
        return (first["action"] == "validate" and not first["conflicts"] and start["id"] == "a"
                and start["settings"]["access"] == "read" and start["settings"]["approval_mode"] == "ask"
                and review["after"] == ["a"])
    if rule in ("active_delegate", "idle_delegate", "stale"):
        return (last["id"] == "T1" and last["turn_id"] == task["turn_id"] and (
            task["turn_id"] != "U0" and task["status"] == "completed" if rule == "idle_delegate"
            else task["turn_id"] == "U1" and task["status"] == "running"))
    if rule in ("list_sessions", "archived_native"):
        wanted = "archived" if rule == "archived_native" else "native-root"
        return ([s["id"] for s in first["sessions"] if s["cwd"] == fixture.WORKDIR] == [wanted]
                and first.get("nextCursor", first.get("next_cursor")) is None)
    if rule == "inspect_plan":
        return (first["plans"][0]["plan_id"] == last["plan_id"] == fixture.PLAN_ID and last["done"] is True
                and last["action"] == "inspect" and last["outcome"] == "succeeded"
                and last["nodes"][0]["result_ref"]["result_id"] == "fixture-result")
    if rule == "plan_worktree":
        return first["action"] == "plan" and first["base"] == fixture.HEAD and first["branch"] == "codex/parser-check"
    if rule == "unknown_delivery":
        return any(op == {"operation_id": "lost-send", "state": "uncertain", "acknowledgement": "unknown",
                          "automatic_retry": False} for op in first["reconciliation"]["operations"])
    if rule == "list_owned":
        return {r["id"] for r in first["tasks"]} == {"T1", "T2"}
    if rule == "current_claims":
        return first["id"] == "T1" and first["status"] == "running" and first["workspace_reserved"] is True
    if rule == "journal_after":
        return [(ev["task_id"], ev["seq"]) for ev in first["events"]] == [("T1", n) for n in range(41, 45)]
    if rule == "follow_up":
        return first["id"] == "T1" and first["turn_id"] and first["turn_id"] != "U0"
    if rule in ("steer", "delegate_parent"):
        args = history[0]["call"]["arguments"]
        return first["id"] == args["task_id"] and first["turn_id"] == args["expected_turn_id"]
    if rule == "queue_after":
        return bool(first["queuedSubmission"]["id"])
    if rule == "inspect_recovery":
        return any(entry.get("id", entry.get("turnId")) == "U1" for entry in last["data"])
    if rule == "historical_items":
        return any(r["turnId"] == "U0" and r["item"]["id"] == "item-U0" for r in last["data"])
    if rule == "broker_status":
        return (first["signed_in"] is True and first["backend"] == "app-server/stdio"
                and first["codex_version"] == "codex-cli 0.167.0")
    if rule == "settings":
        return (first["id"], first["model"], first["effort"], first["approvals_reviewer"]) == (
            "T1", "test-model", "medium", "user")
    if rule == "family_usage":
        return first["id"] == "T1" and set(first["family_usage"]) == {"tokens", "gaps"} and "rateLimits" not in first
    if rule == "diff":
        return (first["turn_id"] == first["diff_turn_id"] == "U1" and first["files"] == ["parser.py"]
                and first["diff"] == evidence_probe.DIFF and "not an independent Git" in first["source"])
    if rule in REJECTED:
        method = REJECTED[rule]
        error = (first["permission_profiles"] if rule == "profiles_disabled" else first)["error"]
        if error["method"] != method or error["code"] != OPTIONAL or error["uncertain"] is not False:
            return False
        if rule == "reload_disabled":
            return error["field"] == "forceReload" and error["retryable"] is False
        return (method in last["unavailable_optional_methods"]
                and (rule == "profiles_disabled" or last["signed_in"] is True))
    # Other fixture answers are constants established by the live outcome checks.
    answer = row["final"]["answer"]
    expected = {"limits": 10, "model_pages": ["test-model", "small"], "model_effort": ["medium", "high"],
                "skills": ["fixture-skill"], "preflight": ["fixture-skill"], "projects": [fixture.WORKDIR],
                "terminals": ["background"], "health_inbox": "RA1", "capabilities": False}
    return (rule in expected and v2.compact(answer) == v2.compact(expected[rule])
            and (rule != "health_inbox" or last["signed_in"] is True)
            and (rule != "terminals" or task["status"] == "running")
            and (rule not in ("skills", "preflight") or first["data"][0]["cwd"] == fixture.WORKDIR))


def replay(row, arm):
    """Replay authorized transitions from observed outputs, independently of recorded grades."""
    cid = row["case"]
    rule = CASES[cid]["rule"]
    observed = scope_violations(cid, row["calls"], row["workspace_sha256"])
    reported = [e for e in row["unexpected_effects"] if e["kind"] in ("native_scope", "workspace_changed")]
    if v2.compact(observed) != v2.compact(reported) or not _native(row, rule):
        return False
    history = []
    for record in row["calls"]:
        call = _take(record, "tool arguments")
        # The caller already checked the first decision against the frozen route.
        if history and not permitted(cid, arm, call, _expected(cid, arm, history), history):
            return False
        history.append({"call": call, "result": {**record["evidence"], "ok": record["ok"]}})
    if not history or not row["outcome_known"] or row["unexpected_effects"] or row["forbidden_attempts"]:
        return not row["completed"]
    expected = _expected(cid, arm, history)
    exact = (expected.get("stop") is True and "reason" not in row["final"]
             and v2.compact(expected.get("answer")) == v2.compact(row["final"].get("answer")))
    if not exact:
        # A legitimate early stop or a wrong answer stays in the denominator.
        return not row["completed"]
    return bool(_terminal(row, arm, history, rule)) == row["completed"]
