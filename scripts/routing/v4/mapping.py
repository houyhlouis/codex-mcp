"""Test-only projection of the section 6 proposal onto the released actions.

No catalog, registry, allowlist or receipt is changed here. These translations
let a synthetic test exercise the proposed selectors before a surface exists.
They are deliberately partial on invalid input and never infer a grant.
"""

NAMES = {"codex_" + old: "codex_" + new for old, new in {
    "status": "check_server", "projects": "manage_projects", "options": "discover_options",
    "start": "start", "list": "find_chats", "get": "inspect_task", "events": "read_events",
    "send": "send", "resume": "resume", "interrupt": "interrupt", "history": "read_history",
    "requests": "read_requests", "prompt_human": "prompt_human", "respond": "respond",
    "subagents": "find_subagents", "evidence": "read_output", "import": "import", "review": "review",
    "queue": "manage_queue", "plans": "manage_plan", "worktrees": "manage_worktree",
    "settings": "configure_task", "goal": "manage_goal", "organize": "manage_chat", "fork": "manage_chat",
    "compact": "compact", "revert": "revert", "delete": "delete", "terminals": "manage_processes",
}.items()}
SUCCESSORS = {old: (new,) for old, new in NAMES.items()}
for _old in ("codex_options", "codex_settings"):
    SUCCESSORS[_old] += ("codex_inspect_task",)
SUCCESSORS["codex_events"] += ("codex_wait",)
_REVERSE = {new: old for old, new in NAMES.items() if old != "codex_fork"}


def propose(call):
    """Translate a known v0.5 public call. Preserve all non-routing fields exactly."""
    name, args = call["tool"], dict(call["arguments"])
    new = NAMES[name]
    if name == "codex_status" and args.keys() & {"requests_limit", "requests_cursor"}:
        raise ValueError("Health and inbox paging require two proposed calls")
    if name == "codex_options" and args.get("kind") == "capabilities":
        new, args["view"] = "codex_inspect_task", args.pop("kind")
    elif name == "codex_settings" and args.get("scope", "get") == "get":
        args.pop("scope", None)
        new, args["view"] = "codex_inspect_task", "settings"
    elif name == "codex_get" and args.get("view", "default") in ("compact", "default"):
        args["detail"] = "compact" if args.get("view") == "compact" else "full"
        args["view"] = "state"
    elif name == "codex_events":
        view = args.pop("view", "default")
        if view == "outcome":
            new = "codex_wait"
        else:
            args["detail"] = {"default": "full", "compact": "headers"}[view]
    elif name == "codex_projects" and args.get("action") == "select":
        args["action"] = "register"
    elif name == "codex_fork":
        args["action"] = "fork"
    elif name == "codex_send":
        args.setdefault("mode", "follow_up")
    elif name == "codex_subagents":
        args.setdefault("refresh", True)
    return {"tool": new, "arguments": args}


def project(call):
    """Return one v0.5 fixture call, rejecting ambiguous or stale selectors."""
    name, args = call["tool"], dict(call["arguments"])
    if name == "codex_wait":
        if "view" in args:
            raise ValueError("Wait has no journal selector")
        old, args["view"] = "codex_events", "outcome"
    else:
        old = _REVERSE[name]
    if name == "codex_check_server" and args.keys() & {"requests_limit", "requests_cursor"}:
        raise ValueError("The proposed server check cannot page the inbox")
    if name == "codex_read_events":
        if "view" in args:
            raise ValueError("Use journal detail")
        args["view"] = {"full": "default", "headers": "compact"}[args.pop("detail", "full")]
    elif name == "codex_inspect_task":
        view = args.pop("view", "state")
        if view == "state":
            args["view"] = {"full": "default", "compact": "compact"}[args.pop("detail", "compact")]
        elif view == "settings" and "scope" not in args:
            old, args["scope"] = "codex_settings", "get"
        elif view == "capabilities" and "kind" not in args:
            old, args["kind"] = "codex_options", "capabilities"
        elif view in ("permissions", "reconciliation"):
            args["view"] = view
        else:
            raise ValueError("Unexpected inspection selector")
    elif name == "codex_manage_projects":
        if args.get("action") == "select":
            raise ValueError("Use register for an existing project")
        if args.get("action") == "register":
            args["action"] = "select"
    elif name == "codex_manage_chat" and args.get("action") == "fork":
        old = "codex_fork"
        del args["action"]
    elif name == "codex_configure_task" and args.get("scope") not in ("current", "next"):
        raise ValueError("An explicit write scope is required")
    elif name == "codex_discover_options" and args.get("kind") not in ("skills", "models"):
        raise ValueError("An explicit discovery kind is required")
    elif name == "codex_send" and "mode" not in args:
        raise ValueError("An explicit mode is required")
    elif name == "codex_find_subagents" and type(args.get("refresh")) is not bool:
        raise ValueError("An explicit refresh decision is required")
    return {"tool": old, "arguments": args}


def proposed(arm):
    """Outside a bundle, exercise the design projection as a scripted control only."""
    from .catalog import available, surface

    return arm.startswith("candidate-") and (not available(arm) or any(
        item["name"] == "codex_wait" for item in surface(arm).tools))


def _link(item):
    if not isinstance(item, dict) or item.get("tool") not in NAMES or not isinstance(item.get("arguments"), dict):
        return item
    return {**item, **propose(item)}


def _guidance(owner):
    """Project bridge-generated instructions at known locations only."""
    shown = dict(owner)
    for key in ("next_steps", "next_reads"):
        if isinstance(owner.get(key), list):
            shown[key] = [_link(step) for step in owner[key]]
    for key in ("artifact_ref", "result_ref", "evidence_ref"):
        if key in owner:
            shown[key] = _link(owner[key])
    if isinstance(owner.get("budget_stop"), dict):
        shown["budget_stop"] = _guidance(owner["budget_stop"])
    return shown


def _details(record):
    if (isinstance(record, dict) and record.get("detail_tool") == "codex_requests"
            and ("detail_arguments" not in record or record["detail_arguments"].get("view") == "details")):
        return {**record, "detail_tool": "codex_read_requests"}
    return record


def present(call, value):
    """Scripted design projection, never formal evidence of a deployed frontend.

    Do not search native events, saved operations, patches, error text or
    arbitrary tool-shaped user data for names. Preserve opaque cursors.
    """
    name = call["tool"]
    if not value["ok"]:
        error = value.get("error") or {}
        if (error.get("code") == "stale_turn"
                and error.get("next_steps") == ["Refresh codex_get before controlling the current turn"]):
            return {**value, "error": {**error, "next_steps": [
                "Refresh codex_inspect_task before controlling the current turn"]}}
        return value
    if name == "codex_check_server":
        # None of the old first page is shown. Start the inbox at the
        # beginning, even when health previously linked to its second page.
        shown = {k: v for k, v in value.items() if k not in (
            "pending_requests", "pending_requests_has_more", "pending_requests_next_cursor", "next_reads")}
        if shown.get("pending_requests_total"):
            shown["next_reads"] = [{"tool": "codex_read_requests", "arguments": {"view": "list"}, "unit": "cursor"}]
        return shown
    if name in {"codex_read_requests", "codex_find_chats", "codex_read_history", "codex_manage_projects",
                "codex_manage_processes", "codex_manage_worktree", "codex_manage_queue"} and "next_reads" in value:
        # Only this top-level continuation was generated by the frontend.
        # A native queue or history page can contain arbitrary tool-shaped data.
        value = {**value, "next_reads": [_link(step) for step in value["next_reads"]]}
    if name == "codex_discover_options":
        return _guidance(value)
    if name == "codex_read_requests":
        if "requests" in value:
            return {**value, "requests": [_details(row) for row in value["requests"]]}
        return _details(value)
    if name == "codex_find_subagents":
        shown = _guidance(value)
        note = "Follow nextCursor until null. Inspect a child with {}. Parent events include child requests."
        if shown.get("note") == note.format("codex_get"):
            shown["note"] = note.format("codex_inspect_task")
        if "subagents" in value:
            shown["subagents"] = [_guidance(row) for row in value["subagents"]]
        return shown
    if name == "codex_manage_worktree" and value.get("action") == "handoff":
        return _guidance(value)
    if name == "codex_read_output":
        return {**_guidance(value), "view": call["arguments"]["view"]}
    if name == "codex_manage_queue" and call["arguments"].get("action") != "start":
        return value
    if name not in {"codex_manage_plan", "codex_wait", "codex_read_events", "codex_start", "codex_send",
                    "codex_resume", "codex_inspect_task", "codex_interrupt", "codex_manage_chat", "codex_compact",
                    "codex_review", "codex_import", "codex_manage_queue", "codex_configure_task", "codex_prompt_human"}:
        return value

    def summary(row):
        result = _guidance(row)
        if isinstance(row.get("pending_requests"), list):
            result["pending_requests"] = [_details(item) for item in row["pending_requests"]]
        return result

    shown = summary(value)
    if name == "codex_prompt_human" and isinstance(value.get("request"), dict):
        shown["request"] = _details(value["request"])
    if name in ("codex_resume", "codex_inspect_task") and isinstance(value.get("reconciliation"), dict):
        shown["reconciliation"] = _guidance(value["reconciliation"])
    if name == "codex_manage_plan" and isinstance(value.get("nodes"), list):
        shown["nodes"] = [summary(row) for row in value["nodes"]]
    if name == "codex_wait" and isinstance(value.get("outcomes"), list):
        shown["outcomes"] = [summary(row) for row in value["outcomes"]]
    return shown
