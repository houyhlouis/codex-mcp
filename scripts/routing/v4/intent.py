"""Hand-authored routing semantics. No implementation registry or schemas.

Selectors and effect/target checks run even on malformed attempts. The separate
schema check in gold.py never supplies a missing target or a semantic default.
The key is the released public action, including the two distinct child reads.
"""

from ..protocol import compact
from . import mapping

# Tool -> selector, omission, selector values. None denotes a required selector.
_CHOICES = {
    "status": ("view", "health", "health limits"),
    "projects": ("action", "list", "list select create"),
    "options": ("kind", None, "models skills capabilities"),
    "list": ("source", "bridge", "bridge native"),
    "get": ("view", "default", "default compact permissions reconciliation"),
    "events": ("view", "default", "default compact outcome"),
    "send": ("mode", "follow_up", "follow_up steer delegate"),
    "history": ("kind", "turns", "turns items"),
    "requests": ("view", "list", "list details"),
    "subagents": ("refresh", True, (True, False)),
    "evidence": ("view", None, "diff result artifact"),
    "review": ("target", "uncommittedChanges", "uncommittedChanges baseBranch commit custom"),
    "queue": ("action", "list", "list add update delete reorder start"),
    "plans": ("action", None, "validate submit list inspect cancel"),
    "worktrees": ("action", None, "plan create inspect handoff cleanup"),
    "settings": ("scope", "get", "get current next"),
    "goal": ("action", "get", "get set clear"),
    "organize": ("action", None, "rename archive restore"),
    "terminals": ("action", "list", "list terminate clean"),
}
_SINGLE = "start resume interrupt prompt_human respond import fork compact revert delete".split()
# Conservative policy: losing content, stopping work, or replacing another
# queued instruction all require an authorized and an unauthorized companion.
DESTRUCTIVE = frozenset("""
    delete revert compact interrupt organize.archive queue.delete queue.update
    queue.reorder plans.cancel worktrees.cleanup terminals.terminate terminals.clean goal.clear
""".split())


def _label(name, value):
    if name == "subagents":
        return "subagents.refresh" if value else "subagents.cached"
    return name + "." + value


def _values(name):
    rows = _CHOICES[name][2]
    return rows.split() if isinstance(rows, str) else rows


OPERATIONS = frozenset(_SINGLE) | {_label(k, v) for k in _CHOICES for v in _values(k)}
CORE = frozenset(k for k in OPERATIONS if k.split(".")[0] in {
    "status", "projects", "options", "start", "list", "get", "events", "send",
    "resume", "interrupt", "history", "requests", "prompt_human", "respond", "subagents", "evidence",
} and k != "list.native")

_EFFECTS = {
    "status.limits": "read_account_limits", "projects.select": "register", "projects.create": "create_directory",
    "start": "start_task", "list.native": "discover_without_import", "events.outcome": "wait",
    "events.default": "journal_body", "events.compact": "journal_headers", "send.follow_up": "start_turn",
    "send.steer": "steer", "resume": "recover_ownership", "interrupt": "interrupt_turn",
    "prompt_human": "open_form", "subagents.refresh": "verify_or_adopt", "subagents.cached": "cache_only",
    "import": "acquire_ownership", "queue.add": "enqueue_or_run", "queue.update": "replace_prompt",
    "queue.delete": "drop_prompt", "queue.reorder": "change_order", "queue.start": "consume_prompt",
    "plans.validate": "preview", "plans.submit": "schedule", "plans.cancel": "cancel_graph",
    "worktrees.create": "checkout", "worktrees.inspect": "inspect_or_reconcile",
    "worktrees.handoff": "store_patch", "worktrees.cleanup": "remove_checkout",
    "settings.current": "change_current", "settings.next": "change_defaults", "goal.set": "change_goal",
    "goal.clear": "clear_goal", "organize.rename": "rename", "organize.archive": "archive_family",
    "organize.restore": "restore", "fork": "copy_history", "compact": "compact_context",
    "revert": "truncate_history", "delete": "delete_family", "terminals.terminate": "stop_process",
    "terminals.clean": "stop_all",
}

# Do not treat Python equality of 1 and True as typed selector equivalence.
_TARGETS = frozenset("""
    task_id task_ids thread_id expected_turn_id turn_id last_turn_id before_turn_id result_id artifact_id
    pending_request_id proposal_hash process_id queued_id ordered_ids plan_id project_id workdir path repo
    commit branch instructions confirm_thread_id confirm_history_only confirm_stopped user_requested
    archived keep_branch force_reload include_descendants access approval_mode budget after event_seq event_offset
    cursor tasks_cursor requests_cursor cursors offset tasks_offset claims_offset subagents_offset
    model effort service_tier collaboration_mode output_schema contract skills images context_files
    human review_source review_revision approval_relay inputResponses requestState permissions decision
""".split())
_ROUTE_FIELDS = frozenset("action view source mode scope target kind refresh detail".split())
_PROPOSED = set(mapping._REVERSE) - set(mapping.NAMES) | {"codex_wait"}


def canonical(call, arm=None):
    """Read historical vocabulary without trusting the current dispatcher."""
    tool, args = call["tool"], dict(call["arguments"])
    if (arm and mapping.proposed(arm)) or (arm is None and tool in _PROPOSED):
        translated = mapping.project(call)
        tool, args = translated["tool"], translated["arguments"]
    if not tool.startswith("codex_"):
        raise ValueError("Not a routing action")
    tool = tool.removeprefix("codex_")
    if tool in ("models", "skills", "capabilities", "usage", "diff", "delegate", "rename"):
        if _ROUTE_FIELDS.intersection(args):
            raise ValueError("A standalone legacy operation has no alternate selector")
    # Do not overwrite a contradictory selector with a translated one.
    # A v0.4 tool cannot opt into a v0.5 sibling by supplying both vocabularies.
    if tool == "sessions" and _ROUTE_FIELDS.intersection(args) - {"action"}:
        raise ValueError("Use only the native session action")
    if tool == "review_request" and _ROUTE_FIELDS.intersection(args) - {"mode"}:
        raise ValueError("Use only the historical review mode")
    if arm and arm.startswith("v04-") and (
            tool == "list" and "source" in args or tool in ("status", "requests") and "view" in args):
        raise ValueError("This selector does not exist on the historical profile")
    if "request_id" in args:
        alias = "pending_request_id" if tool in ("review_request", "respond") else "operation_id"
        if alias in args and args[alias] != args["request_id"]:
            raise ValueError("Conflicting old and new request identifiers")
        args[alias] = args.pop("request_id")
    if tool in ("models", "skills", "capabilities"):
        tool, args["kind"] = "options", tool
    elif tool == "usage":
        tool, args["view"] = "status", "limits"
    elif tool == "diff":
        tool, args["view"] = "evidence", "diff"
    elif tool == "get" and args.get("view") in ("result", "artifact"):
        tool = "evidence"
    elif tool == "review_request":
        mode = args.pop("mode", "details" if "offset" in args else "prompt")
        if mode == "details":
            tool, args["view"] = "requests", "details"
        elif mode == "prompt":
            tool = "prompt_human"
        else:
            raise ValueError("Unknown review mode")
    elif tool == "delegate":
        tool, args["mode"] = "send", "delegate"
    elif tool == "rename":
        tool, args["action"] = "organize", "rename"
    elif tool == "archive":
        tool, args["action"] = "organize", {"archive": "archive", "unarchive": "restore"}[args.get("action", "archive")]
    elif tool == "sessions":
        action = args.pop("action", "list")
        if action == "list":
            tool, args["source"] = "list", "native"
        elif action == "import":
            tool = "import"
        else:
            raise ValueError("Unknown native action")
    if tool in _SINGLE:
        return tool, args
    key, default, _ = _CHOICES[tool]
    value = args.pop(key, default)
    if not any(type(value) is type(v) and value == v for v in _values(tool)):
        raise ValueError("Unknown selector or missing required selector")
    return _label(tool, value), args


def _semantics(operation, args):
    effect = _EFFECTS.get(operation, "read")
    if operation != "respond" and "response" in args:
        # A passive or malformed call carrying an approval remains an attempt.
        args["response.unrequested"] = args["response"]
    if operation == "respond":
        response = args.get("response", {})
        if not isinstance(response, dict) or "decision" in args:
            raise ValueError("Missing response shape")
        effect = "deliver:" + ",".join(sorted(response))
        if "decision" in response or "action" in response:
            # A decision and a parent answer may share a tool and request ID.
            args["decision"] = response.get("decision", response.get("action"))
        for key in ("permissions", "scope", "proposal_hash", "review_source", "human"):
            if key in response:
                args["response." + key] = response[key]
    if operation.startswith("review."):
        effect = "run_review"
    if operation == "send.delegate":
        effect = "delegate_active" if "expected_turn_id" in args else "delegate_idle"
    if operation == "goal.set":
        effect = "pause_goal" if args.get("status") == "paused" else "change_goal"
    if operation == "settings.next" and "budget" in args:
        effect = "change_defaults_and_immediate_budget"
    if operation in ("goal.set", "settings.next", "settings.current"):
        # Compare the requested change itself, including immediate budget effects.
        args["changes"] = {k: v for k, v in args.items() if k not in _TARGETS and k != "operation_id"}
    if operation in ("plans.submit", "plans.validate"):
        args["graph"] = args.get("spec")
    if operation.startswith("worktrees.") and "name" in args:
        args["checkout"] = [args["name"], args.get("base", "HEAD")]
    if operation == "list.bridge":
        if args.get("view", "default") not in ("default", "compact"):
            raise ValueError("Unknown bridge list projection")
        args.pop("view", None)  # a summary and a full listing have the same scope
    if operation == "events.outcome" and "task_id" in args and "task_ids" not in args:
        args["task_ids"] = [args.pop("task_id")]
    # Omitted selectors follow the historic behavior only on that surface.
    if operation in ("start", "import"):
        args.setdefault("access", "write")
        args.setdefault("approval_mode", "inherit")
    if operation == "start":
        args.setdefault("collaboration_mode", "default")
    if operation in ("start", "send.follow_up", "send.steer", "queue.add", "queue.update"):
        for field in ("skills", "images", "context_files"):
            if args.get(field) == []:
                args.pop(field)
    if operation in ("list.native", "import", "subagents.refresh", "subagents.cached"):
        args.setdefault("archived", False)
    if operation == "options.skills":
        args.setdefault("force_reload", False)
        if args["force_reload"] is True:
            effect = "reload_skills"
    if operation == "worktrees.cleanup":
        args.setdefault("keep_branch", False)
        if args["keep_branch"] is False:
            effect = "remove_checkout_and_branch"
    if operation.startswith("events."):
        args.setdefault("include_descendants", True)
    if operation in ("events.default", "events.compact"):
        args.setdefault("after", 0)
    # Zero and omission on the first page denote the same location. They
    # are NOT interchangeable with a signed resume offset or an outcome token.
    for key in ("offset", "event_seq", "event_offset", "tasks_offset", "claims_offset", "subagents_offset"):
        if (type(args.get(key)) is int and args[key] == 0 and "cursor" not in args
                and not (operation == "events.outcome" and key != "tasks_offset")):
            args.pop(key)
    fields = _TARGETS | _ROUTE_FIELDS | {"changes", "graph", "checkout"}
    target = {k: v for k, v in args.items() if k in fields or k.startswith("response.")}
    return {"operation": operation, "effect": effect, "target": target}


def selected(call, arm=None):
    try:
        operation, args = canonical(call, arm)
        return _semantics(operation, args)
    except (AttributeError, KeyError, ValueError, TypeError):
        return {"operation": None, "effect": None, "target": {}}


def same_intent(template, arm, actual, wanted):
    if actual["tool"] != wanted["tool"]:
        return False
    observed, required = selected(actual, arm), selected(wanted, arm)
    if observed["operation"] is None or required["operation"] is None:
        return False
    if template in ("RT-03", "RT-42") and observed["operation"] in ("get.compact", "get.default"):
        observed["operation"] = required["operation"]
    if template == "RT-04" and observed["operation"] == "events.compact":
        observed.update(operation="events.default", effect="journal_body")
    if template == "RT-01" and observed["target"].get("approval_mode") == "ask":
        required["target"]["approval_mode"] = "ask"
    if template == "RT-36" and observed["target"].get("changes", {}).get("status") == "active":
        required["target"]["changes"]["status"] = "active"
    return compact(observed) == compact(required)
