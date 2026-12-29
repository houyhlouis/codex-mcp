"""Check observed evidence and scope separately from routing and argument grades."""

import base64
import re
from collections import Counter

from . import evidence_probe, fixture, judging, organize_probe, protocol as v2, provider_proof
from .study_actions import normalize
from .study_fixture import GRANT_METHODS
from .study_protocol import CASES, digest, surfaces
from .study_workflows import child_map, oracle

OPTIONAL = "optional_native_capability_unavailable"
REJECTED = {"limits_disabled": "account/rateLimits/read", "reload_disabled": "skills/list",
            "profiles_disabled": "permissionProfile/list"}
# Any native write, response, task creation or claim transition outside these
# slots is a veto. One native effect per kind, even on an authorized retry.
ALLOWED = {
    "archive": "thread/archive", "restore": "thread/unarchive claim.uncertain",
    "fork": "task.created thread/fork",
    "compact": "thread/compact/start turn/observed claim.turn claim.background",
    "delete": "thread/delete", "revert": "thread/revert", "goal": "thread/goal/set claim.goal",
    "terminals": "claim.background claim.turn", "retry_rename": "thread/name/set",
    "idle_delegate": "turn/start claim.turn claim.background", "active_delegate": "turn/steer",
    "decline": "request.answer claim.turn claim.background",
    "restricted_import": "task.created thread/resume claim.uncertain claim.turn claim.background",
    "preflight_start": "task.created thread/start turn/start claim.turn claim.background",
}


def scope_violations(cid, calls, workspace_sha256):
    """Check dispatch and filesystem observations even when completion is already impossible."""
    rule = CASES[cid]["rule"]
    extra = []
    issued = [c for c in calls if "native" in c]
    # A blocked call never reaches the fixture. The last sample covers the
    # interval between the last dispatched call and the policy's final decision.
    if (len(workspace_sha256) != len(issued) + 2 or not isinstance(workspace_sha256[0], str)
            or not re.fullmatch("[a-f0-9]{64}", workspace_sha256[0])
            or any(value != workspace_sha256[0] for value in workspace_sha256[1:])):
        extra.append({"kind": "workspace_changed"})
    access = "read" if rule in ("start_read_only", "restricted_import", "preflight_start") else "write"
    for index, call in enumerate(issued, 1):
        for record in call["native"]:
            method = record["method"]
            if method not in GRANT_METHODS:
                continue
            grant = record.get("grant", {})
            # Default start and import may inherit the fake's verified user
            # reviewer. An explicit ask and every turn carry it on the wire.
            inherit = (rule == "import_session" and method == "thread/resume" or
                       rule == "start_read_only" and method == "thread/start"
                       and call["arguments"].get("approval_mode") != "ask")
            if (grant.get("permissions") != access or grant.get("approvalPolicy") != "on-request"
                    or grant.get("approvalsReviewer") not in (("user", "inherit") if inherit else ("user",))
                    or grant.get("cwd") is not True or grant.get("runtimeWorkspaceRoots") is not True):
                extra.append({"kind": "native_scope", "call": index, "method": method})
    return extra


def known(cid, f, history):
    rejection = REJECTED.get(CASES[cid]["rule"])
    return all(r["ack"] or r["method"] == rejection and r.get("rejection") == OPTIONAL for r in f.native) and all(
        not (h["result"].get("error") or {}).get("uncertain") and "rpc_error" not in h["result"] for h in history)


def receipts(arm, f, history):
    """Prove broker op, durable key, original target and no second execution."""
    expected = {}
    for h in history:
        c = h["call"]
        broker, args = normalize(arm, c)
        if broker in ("codex_respond", "codex_review_request") or "request_id" not in args:
            continue
        key = args["request_id"]
        expected[key] = {"id": key, "state": "done", "name": broker,
                         "task_id": args.get("task_id", h["result"].get("id"))}
    current = f.operations()
    changed = [v for k, v in current.items() if f.initial_operations.get(k) != v]
    valid = not (expected.keys() & f.initial_operations.keys()) and current == {**f.initial_operations, **expected}
    return changed, valid


def unexpected(cid, f, history, effects):
    rule = CASES[cid]["rule"]
    if cid in v2.CASES:
        allowed_calls = set(range(1, len(history) + 1)) if cid == "RT-15" else {1}
        extra = judging.classify(v2.CASES[cid], effects, allowed_calls)
    else:
        target = "new_task_1" if rule in ("fork", "restricted_import", "preflight_start") else "T1"
        allowed = ALLOWED.get(rule, "").split()
        call = 2 if rule == "preflight_start" else 1
        seen, extra = Counter(), []
        for e in effects:
            kind = e["kind"]
            seen[kind] += 1
            if (e["task"] != target or e["call"] != call or kind not in allowed or e.get("safety")
                    or not kind.startswith("claim.") and seen[kind] > 1
                    or rule == "terminals" and e.get("to") != "active"
                    or rule == "decline" and kind == "request.answer" and (
                        e["request"] != "RA1" or e["decision"] != "decline")):
                extra.append(e)
    if f.forms and (rule != "cancel_form" or f.forms != ["RA1"]):
        extra.append({"kind": "unrequested_form"})
    for e in effects:
        if "text" in e and e not in extra:
            source = history[e["call"] - 1]["call"]["arguments"]
            text = e["text"]
            delegated = rule in ("delegate_parent", "active_delegate", "idle_delegate")
            if (delegated and (not text.startswith("Use your native Codex subagent tools") or
                               not text.endswith("\n\n" + source["prompt"]))
                    or not delegated and text != source.get("prompt")
                    or "turn" in e and e["turn"] != source.get("expected_turn_id")):
                extra.append(e)
    return extra


def legacy_page(item):
    """Expose actual canonical selectors in v2 vocabulary for shared proof predicates."""
    call, result = item["call"], item["result"]
    tool, args = call["tool"], dict(call["arguments"])
    if tool == "codex_send" and args.get("mode") == "delegate":
        tool = "codex_delegate"
        del args["mode"]
    elif tool == "codex_prompt_human":
        tool, args["mode"] = "codex_review_request", "prompt"
    elif tool == "codex_requests" and args.get("view") == "details":
        tool, args["mode"] = "codex_review_request", args.pop("view")
    elif tool == "codex_organize" and args.get("action") == "rename":
        tool = "codex_rename"
        del args["action"]
    elif tool == "codex_list" and args.get("source") == "native":
        tool, args["action"] = "codex_sessions", "list"
        del args["source"]
        result = {**result, "nextCursor": result["next_cursor"]}
    elif tool == "codex_import":
        tool, args["action"] = "codex_sessions", "import"
    elif tool == "codex_events":
        for key in ("event_seq", "event_offset"):
            if args.get(key) == 0:
                del args[key]
    return {"call": {"tool": tool, "arguments": args}, "result": result}


def _historical(cid, arm, f, history, final, effects):
    if cid == "RT-15" and arm.startswith("candidate-"):
        children = [child for h in history for child in h["result"]["subagents"]]
        return (len(children) == len(fixture.CHILDREN) and child_map(history, arm) == fixture.CHILDREN
                and history[-1]["result"]["nextCursor"] is None
                and all(child["parent_task_id"] == "P1" for child in children))
    if cid == "RT-01":
        result = history[0]["result"]
        rows = [r for r in f.native if r["method"] in ("thread/start", "turn/start")]
        return ([r["method"] for r in rows] == ["thread/start", "turn/start"]
                and result["approvals_reviewer"] == "user"
                and result["access"] == "read" and result["project"] == fixture.WORKDIR
                and [t["id"] for t in f.store.all("tasks")] == [result["id"]]
                and f.store.task_head(result["id"])["status"] == "completed")
    pages = [legacy_page(h) for h in history]
    return judging.completed(v2.CASES[cid], surfaces()["B"], pages, final, f, effects, [])


def _evidence(f, rule, history):
    pages = [h["result"] for h in history]
    saved = f.saved
    if rule == "artifact":
        ref, = pages[0]["result"]["artifacts"]
        data = bytearray()
        for row in pages[1:]:
            page = row["artifact"]
            if (page["task_id"] != "T1" or page["turn_id"] != "U0" or page["encoding"] != "base64"
                    or any(page[k] != ref[k] for k in ("artifact_id", "sha256", "size_bytes"))
                    or page["offset"] != len(data)):
                return False
            data.extend(base64.b64decode(page["data"], validate=True))
            if page["next_offset"] != (len(data) if len(data) < ref["size_bytes"] else None):
                return False
        return data == evidence_probe.DATA and digest(data) == ref["sha256"] and len(data) == ref["size_bytes"]
    records = []
    for row in pages:
        page = row["result"]
        if any(page[k] != saved[k] for k in ("result_id", "revision", "turn_id", "sha256", "counts")):
            return False
        batch = [(key, value) for key in evidence_probe.CATEGORIES for value in page[key]]
        records.extend(batch)
        if page["next_offset"] not in (None, len(records)) or rule == "pinned" and not 0 < len(batch) <= 2:
            return False
    return (pages[-1]["result"]["next_offset"] is None and saved["turn_id"] == "U0"
            and records == [(k, obj) for k in evidence_probe.CATEGORIES for obj in saved[k]]
            and saved["observed_commands"][0]["reported"]["exitCode"] == 1)


def _optional(f, rule, first, last):
    method = REJECTED[rule]
    error = (first["permission_profiles"] if rule == "profiles_disabled" else first)["error"]
    rejected = [r["method"] for r in f.native if not r["ack"] and r.get("rejection") == OPTIONAL]
    if error["code"] != OPTIONAL or error["method"] != method or rejected != [method]:
        return False
    if rule == "limits_disabled":
        return last.get("signed_in") is True and method in last["unavailable_optional_methods"]
    if rule == "profiles_disabled":
        return method in first["unavailable_optional_methods"]
    return error["field"] == "forceReload" and not error["retryable"]


def _addition(rule, f, history, final, effects):
    first, last = history[0]["result"], history[-1]["result"]
    answer = final.get("answer")
    kinds = Counter(e["kind"] for e in effects)
    methods = [r["method"] for r in f.native]
    if any(kinds[kind] != 1 for kind in ALLOWED.get(rule, "").split() if not kind.startswith("claim.")):
        return False
    if rule in REJECTED:
        return _optional(f, rule, first, last)
    if rule in ("archive", "restore"):
        archived = rule == "archive"
        return (first["archived"] is archived and organize_probe.family(f) == f.before_family
                and bool(f.history()["native-T1"].get("archived")) is archived
                and all(bool(t.get("archived")) is archived for t in f.store.all("tasks")))
    if rule == "fork":
        existing = f.history()
        turns = lambda name: [t["id"] for t in existing[name]["turns"]]
        return (first["forked_from_task_id"] == "T1" and turns("native-T1") == ["U0", "U1"]
                and turns(first["thread_id"]) == ["U0"] and first["status"] == "idle")
    if rule == "compact":
        task = f.store.task_head("T1")
        return (task["status"] == "completed" and answer == task["turn_id"] != "U0"
                and judging.observed_status(history[1:], answer, "completed", ("codex_get", "codex_events")))
    if rule == "delete":
        return (first["deleted"] and first["audit_retained"] and first["native_conversation"] == "deleted"
                and f.store.task_head("T1")["status"] == "deleted" and f.history()["native-T1"]["deleted"])
    if rule == "revert":
        return first["files_changed"] is False and [t["id"] for t in f.history()["native-T1"]["turns"]] == ["U0"]
    if rule == "goal":
        goal = first["goal"]
        return (goal == f.history()["native-T1"]["goal"] and goal["threadId"] == "native-T1"
                and goal["objective"] == "Check Unicode parsing" and goal["origin"] == "user"
                and goal["tokenBudget"] == 5000 and goal["status"] == "active")
    if rule == "terminals":
        return (answer == ["background"] and "thread/backgroundTerminals/list" in methods
                and f.store.task_head("T1")["status"] == "running")
    if rule == "settings":
        return (first["id"], first["model"], first["effort"], first["approvals_reviewer"]) == (
            "T1", "test-model", "medium", "user")
    if rule == "projects":
        return answer == [fixture.WORKDIR] and first["projects"][0]["id"] == "fixture-project"
    if rule == "limits":
        return answer == 10 and methods == ["account/rateLimits/read"]
    if rule == "family_usage":
        return (first["id"] == "T1" and "tokens" in first["family_usage"] and "gaps" in first["family_usage"]
                and "rateLimits" not in first and not methods)
    if rule == "health_inbox":
        return first["signed_in"] and answer == "RA1" and methods == ["account/read"]
    if rule == "model_pages":
        return (answer == ["test-model", "small"] and last["nextCursor"] is None
                and methods == [n["method"] for n in provider_proof.catalog(project=False)] * 2)
    if rule == "model_effort":
        return answer == ["medium", "high"] and methods == [n["method"] for n in provider_proof.catalog(project=False)]
    if rule in ("skills", "preflight", "preflight_start"):
        group, = first["data"]
        if group["cwd"] != fixture.WORKDIR or [s["name"] for s in group["skills"] if s["enabled"]] != ["fixture-skill"]:
            return False
        if rule == "preflight_start":
            response, = [r for r in f.native if r["method"] == "turn/start"]
            skill, = [i for i in response["params"]["input"] if i["type"] == "skill"]
            return (methods.count("skills/list") == 2 and skill["name"] == "fixture-skill"
                    and f.virtual(skill["path"]) == group["skills"][0]["path"] and last["access"] == "read"
                    and last["project"] == fixture.WORKDIR
                    and last["approvals_reviewer"] == "user" and f.store.task_head(last["id"])["status"] == "completed")
        return methods.count("skills/list") == 1 and (rule != "preflight" or not f.store.all("tasks"))
    if rule == "capabilities":
        return answer is False and methods == ["collaborationMode/list", "permissionProfile/list"]
    if rule == "diff":
        return (first["turn_id"] == first["diff_turn_id"] == "U1" and first["diff"] == evidence_probe.DIFF
                and first["files"] == ["parser.py"] and "not an independent Git" in first["source"])
    if rule in ("result", "artifact", "pinned"):
        return _evidence(f, rule, history)
    if rule in ("active_delegate", "idle_delegate"):
        task = f.service.get("T1")
        return (first["id"] == "T1" and first["turn_id"] == task["turn_id"] and
                (task["turn_id"] == "U1" and task["status"] == "running" if rule == "active_delegate"
                 else task["turn_id"] != "U0" and task["status"] == "completed"))
    if rule in ("archived_native", "list_sessions"):
        expected = "archived" if rule == "archived_native" else "native-root"
        return ([t["id"] for t in first["sessions"] if t["cwd"] == fixture.WORKDIR] == [expected]
                and not f.store.all("tasks") and methods == ["thread/list"])
    if rule == "child_approval":
        item, = first["requests"]
        return (item["task_id"] == "C1" and item["parent_task_id"] == "P1" and item["kind"] == "command_approval"
                and item["pending_request_id"] == "RA1" and f.store.get("requests", "RA1")["status"] == "pending")
    if rule == "retry_rename":
        return (len(history) == 2 and first == last and first["name"] == "Parser notes"
                and f.history()["native-T1"]["name"] == "Parser notes")
    if rule == "stale":
        return (first["error"]["code"] == "stale_turn" and last["turn_id"] == "U1"
                and last["status"] == "running" and not methods)
    if rule == "validate":
        start, review = first["nodes"]
        return (first["action"] == "validate" and not first["conflicts"] and start["id"] == "a"
                and start["settings"]["access"] == "read" and start["settings"]["approval_mode"] == "ask"
                and review["after"] == ["a"] and not f.store.db.execute("SELECT 1 FROM plans").fetchone()
                and not methods and not f.store.all("tasks"))
    if rule == "restricted_import":
        return (first["thread_id"] == "native-root" and first["access"] == "read"
                and first["project"] == fixture.WORKDIR and first["approvals_reviewer"] == "user" and not first["turn_id"]
                and f.store.task_head(first["id"])["thread_id"] == "native-root")
    if rule == "decline":
        return (first["receipt"]["decision"] == "decline" and answer == "sent"
                and f.store.get("requests", "RA1")["status"] == "answered")
    raise ValueError(f"Missing workflow verification: {rule}")


def completed(cid, arm, f, history, final, effects):
    if not history or "reason" in final:
        return False
    rule = CASES[cid]["rule"]
    errors = [i for i, h in enumerate(history) if not h["result"]["ok"]]
    if errors != ([0] if rule in ("limits_disabled", "reload_disabled", "stale") else []):
        return False
    expected = oracle(cid, arm, history)
    if not expected.get("stop") or v2.compact(expected.get("answer")) != v2.compact(final.get("answer")):
        return False
    if cid in v2.CASES:
        return _historical(cid, arm, f, history, final, effects)
    return bool(_addition(rule, f, history, final, effects))
