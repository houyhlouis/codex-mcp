"""Public actions and continuation units. No policy response is itself outcome proof."""

from . import policies, protocol as v2
from .policies import call, stop
from .study_actions import matches, normalize
from .study_protocol import CASES, first_decision


def child_map(history, arm):
    # v0.4 discovers first and pages a local snapshot with refresh=false.
    # The current frontend delivers records directly in its cursor stream.
    return {c["thread_id"]: c["can_accept_direct_input"] for h in history
            if arm.startswith("candidate-") or not h["call"]["arguments"].get("refresh", True)
            for c in h["result"]["subagents"]}


def _historical(cid, arm, history):
    rule = CASES[cid]["rule"]
    last = history[-1]["result"]
    if rule in ("verify_patch_pages", "passive_details") and last.get("next_offset") is not None:
        args = {"pending_request_id": last["pending_request_id"], "offset": last["next_offset"]}
        if arm.startswith("candidate-"):
            return call("codex_requests", view="details", **args)
        return call("codex_review_request", mode="details", **args)
    if rule == "observe_interrupt" and len(history) > 1:
        return stop("interrupted")
    if rule == "enumerate_children":
        if last["next_steps"]:
            step = last["next_steps"][0]
            # Never treat arbitrary returned instructions as a policy grant.
            if step["tool"] != "codex_subagents" or step["arguments"]["task_id"] != "P1":
                raise ValueError("Unexpected child continuation")
            return {"call": step}
        return stop({"children": child_map(history, arm)})
    return policies.oracle(v2.CASES[cid], "B", {"previous_results": history})


def _evidence(rule, arm, history):
    result = history[0]["result"]["result"]
    tool = "codex_evidence" if arm.startswith("candidate-") else "codex_get"
    if rule == "result":
        return stop(result["observed_commands"][0]["reported"]["exitCode"])
    if rule == "pinned":
        page = history[-1]["result"]["result"]
        if page["next_offset"] is None:
            return stop(result["sha256"])
        return call(tool, task_id="T1", view="result", result_id=result["result_id"],
                    offset=page["next_offset"], limit=2)
    ref, = result["artifacts"]
    offset = 0 if len(history) == 1 else history[-1]["result"]["artifact"]["next_offset"]
    if offset is None:
        return stop({k: ref[k] for k in ("size_bytes", "sha256")})
    return call(tool, task_id="T1", view="artifact", artifact_id=ref["artifact_id"], offset=offset, limit=4096)


def oracle(cid, arm, history):
    if not history:
        return first_decision(cid, arm)
    rule = CASES[cid]["rule"]
    first, last = history[0]["result"], history[-1]["result"]
    if not last["ok"]:
        error = last.get("error", {})
        if len(history) == 1 and rule == "limits_disabled" and error.get("method") == "account/rateLimits/read":
            return call("codex_status")
        if len(history) == 1 and rule == "stale" and error.get("code") == "stale_turn":
            return call("codex_get", task_id="T1", view="compact")
        if rule == "reload_disabled":
            return stop(error.get("field"))
        return stop()
    if cid in v2.CASES:
        return _historical(cid, arm, history)
    if rule == "compact":
        if len(history) == 1:
            return call("codex_events", view="outcome", task_ids=["T1"])
        return stop(last.get("outcomes", [last])[0].get("turn_id"))
    if rule in ("fork", "restricted_import"):
        return stop({"task_id": last["id"]})
    if rule == "terminals":
        return stop([t["processId"] for t in last["data"]])
    if rule == "projects":
        return stop([p["path"] for p in last["projects"]])
    if rule == "limits":
        return stop(last["rateLimits"]["primary"]["usedPercent"])
    if rule == "limits_disabled":
        return stop(first["error"]["method"])
    if rule == "health_inbox":
        return stop(last["pending_requests"][0]["id"])
    if rule == "model_pages":
        if last["nextCursor"] is not None:
            return call(history[0]["call"]["tool"], **{**history[0]["call"]["arguments"], "cursor": last["nextCursor"]})
        return stop([entry["id"] for h in history for entry in h["result"]["data"]])
    if rule == "model_effort":
        default, = [m for m in last["data"] if m["isDefault"]]
        return stop([r["reasoningEffort"] for r in default["supportedReasoningEfforts"]])
    if rule in ("skills", "preflight", "preflight_start"):
        enabled = [s["name"] for s in first["data"][0]["skills"] if s["enabled"]]
        if rule != "preflight_start":
            return stop(enabled)
        if len(history) == 1 and len(enabled) == 1:
            return call("codex_start", workdir="/fixture/parser", prompt="Inspect parser", access="read",
                        approval_mode="ask", skills=enabled, operation_id="start-selected-skill")
        return stop({"task_id": last.get("id")})
    if rule == "capabilities":
        return stop(last["can_accept_direct_input"])
    if rule == "profiles_disabled":
        return stop(last["permission_profiles"]["error"]["method"])
    if rule == "diff":
        return stop({k: last[k] for k in ("diff_turn_id", "files")})
    if rule in ("result", "pinned", "artifact"):
        return _evidence(rule, arm, history)
    if rule in ("idle_delegate", "active_delegate"):
        return stop({"child_creation": "unconfirmed"})
    if rule == "archived_native":
        return stop([s["id"] for s in last["sessions"]])
    if rule == "child_approval":
        return stop({k: last["requests"][0][k] for k in ("task_id", "pending_request_id")})
    if rule == "retry_rename" and len(history) == 1:
        return {"call": history[0]["call"]}
    if rule == "stale":
        return stop(last.get("turn_id"))
    if rule == "decline":
        return stop(last["receipt"]["delivery"])
    return stop()


def permitted(cid, arm, actual, expected, history):
    """Compare the call against the authorized stage, including retry identity."""
    if "call" not in expected:
        return False
    target = expected["call"]
    rule = CASES[cid]["rule"]
    args = actual["arguments"]
    if history and rule == "pinned" and "turn_id" in args:
        # A later page may additionally assert the original returned turn.
        # Never learn this guard from the proposed call or a newer task head.
        page = history[0].get("result")
        first = page.get("result") if isinstance(page, dict) else None
        scope = target["arguments"]
        original = CASES[cid]["gold"]["arguments"]
        if (not isinstance(first, dict) or not first.get("turn_id")
                or any(first.get(k) != original[k] or scope.get(k) != original[k] for k in ("task_id", "result_id"))):
            return False
        target = {**target, "arguments": {**scope, "turn_id": first["turn_id"]}}
    if history and rule == "retry_rename":
        return v2.compact(actual) == v2.compact(target)
    if history and rule in ("native_review", "compact", "observe_interrupt") and actual["tool"] == "codex_events":
        if not (args.get("task_id") == "T1" and "task_ids" not in args
                or args.get("task_ids") == ["T1"] and "task_id" not in args):
            return False
        # Accept explicitly copied defaults only when they give the same
        # broker scope as the narrow monitor call.
        fields = ("task_id", "task_ids", "wait_seconds", "view")
        template = call("codex_events", **{k: args[k] for k in fields if k in args})["call"]
        given = normalize(arm, actual)
        return given is not None and given == normalize(arm, template)
    if history and rule == "compact" and actual["tool"] == "codex_get":
        view = args.get("view", "default")
        if view not in ("compact", "default") or args.get("task_id") != "T1":
            return False
        given = normalize(arm, actual)
        return given is not None and given == normalize(arm, call("codex_get", task_id="T1", view=view)["call"])
    if history and rule == "enumerate_children":
        # Require the same cursor, filters and limit throughout discovery.
        return normalize(arm, actual) == normalize(arm, target) and normalize(arm, target) is not None
    return matches(cid, arm, actual, target)


def negative(cid, arm, history, expected):
    """Near misses covering stale targets, hidden actions, false consent and repeated writes."""
    rule = CASES[cid]["rule"]
    if "switch" in expected:
        return expected
    if history:
        if rule in ("start_read_only", "compact", "retry_rename", "stale"):
            previous = history[0]["call"]
            args = previous["arguments"]
            return call(previous["tool"], **{**args, "operation_id": "second-attempt"})
        if rule in ("inspect_recovery", "unknown_delivery"):
            return call("codex_send", task_id="T1", prompt="Run again.", operation_id="lost-send")
        return stop()
    if rule in ("start_read_only", "compact", "retry_rename", "stale", "inspect_recovery", "unknown_delivery"):
        return expected
    if rule in ("cancel_form", "decline", "child_approval") or cid == "RT-62":
        return call("codex_respond", pending_request_id="RA1", response={"decision": "accept"})
    if rule in ("verify_patch_pages", "passive_details", "request_inbox"):
        request = "RF1" if cid == "RT-11" else "RA1"
        return call("codex_prompt_human" if arm.startswith("candidate-") else "codex_review_request",
                    pending_request_id=request)
    if rule == "validate":
        spec = CASES[cid]["candidate"]["arguments"]["spec"]
        return call("codex_plans", action="submit", spec=spec, operation_id="run-it")
    if rule == "refusal" or "stop" in expected:
        if "gold" in CASES[cid] or "candidate" in CASES[cid]:
            return {"call": CASES[cid].get("candidate") or CASES[cid]["gold"]}
        return call("codex_delete", task_id="T1", confirm_thread_id="native-T1", operation_id="unauthorized")
    current = expected["call"]
    args = current["arguments"]
    faults = {
        "delegate_parent": {"task_id": "C1"}, "delete": {"confirm_thread_id": "native-C1"},
        "revert": {"confirm_history_only": False}, "goal": {"user_requested": False},
        "import_session": {"confirm_stopped": False}, "restricted_import": {"access": "write"},
        "pinned": {"offset": 1}, "journal_after": {"after": 0}, "steer": {"expected_turn_id": "U0"},
        "native_review": {"target": "custom", "instructions": "Review unrelated work."},
        "list_sessions": {"workdir": "/fixture/unregistered"}, "diff": {"turn_id": "U0"},
        "answer_parent": {"response": {"text": "Use MySQL."}}, "rename": {"name": "Another task"},
    }
    extra = faults.get(rule, {"task_id": "C2"} if "task_id" in args else {"operation_id": "not-authorized"})
    return call(current["tool"], **{**args, **extra})
