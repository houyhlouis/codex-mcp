"""Map public calls and bridge-owned guidance. Never walk arbitrary native data."""

import json

from .security import BridgeError


def frontend_call(name, values, profile):
    """Resolve one public choice before eligibility, execution or retry handling."""
    from .operation_arguments import arguments
    from .operation_contracts import OPERATIONS
    from .profiles import ToolProfile

    profile = ToolProfile(profile)
    profile.check_tool(name, values)
    if not isinstance(values, dict):
        raise BridgeError("Tool arguments must be an object", code="invalid_arguments")
    op = profile.operations[name]
    if profile.legacy:
        from . import legacy_catalog
        legacy_catalog.check_arguments(name, values, profile)
    elif "request_id" in values:
        message = f"Use {op.identity} instead of request_id" if op.identity else "arguments: unknown field"
        raise BridgeError(message, code="invalid_arguments")
    args = arguments(name, values, registry=profile.operations)
    if profile.legacy and name == "codex_subagents" and "cursor" in args and "offset" not in values:
        # Omission resumes the signed offset. An explicit zero asserts zero.
        args.pop("offset")
    if target := op.choices[op.select(args)].target:
        name, selected = target
        args.pop(op.field, None)
        field = OPERATIONS[name].field
        if field and selected is not None:
            args[field] = selected
        # Apply the selected broker operation's own defaults before any
        # frontend decision. In particular, details always has an offset.
        args = arguments(name, args)
    return name, args


def public_route(name, selector, profile):
    from .operation_contracts import PUBLIC_ROUTES
    from .profiles import ToolProfile

    profile = ToolProfile(profile)
    route = (name, selector)
    if not profile.legacy:
        if name == "codex_list" and selector in ("default", "compact"):
            route = (name, None)
        name, selector = PUBLIC_ROUTES.get(route, route)
    op = profile.operations[name]
    if profile.base not in op.profiles or selector is not None and selector not in op.choices:
        raise ValueError(f"{name} unavailable in {profile}")
    return op, selector


def available(name, profile):
    from .profiles import ToolProfile

    profile = ToolProfile(profile)
    return name in profile.operations and profile.base in profile.operations[name].profiles


def tool_name(name, profile="full"):
    """Resolve a registered operation, failing fast on a dangling sibling."""
    operation, _ = public_route(name, None, profile)
    return operation.name


def parent_guidance(profile="full"):
    op, selector = public_route("codex_delegate", None, profile)
    route = op.name if selector is None else f"{op.name} with {op.field}={selector}"
    return f"Use {route} on its parent"


class ToolNames(dict):
    """Only trusted catalog templates use {operation} placeholders."""

    def __init__(self, profile):
        super().__init__()
        self.profile = profile

    def __missing__(self, key):
        return tool_name("codex_" + key, self.profile)


def example(name, selector=None, *, profile="full", **values):
    if name == "codex_list" and selector in ("default", "compact"):
        values.setdefault("view", selector)
    operation, selector = public_route(name, selector, profile)
    choice = operation.choices[selector]
    arguments = dict(choice.example)
    if values.keys() & set(choice.exactly):
        for key in choice.exactly:
            arguments.pop(key, None)
    arguments.update(values)
    return operation.name + " " + json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))


def step(name, arguments, **fields):
    """Construct a registered read or an incomplete, non-executable mutation."""
    from .operation_contracts import KEY, OPERATIONS

    operation = OPERATIONS[name]
    choice = operation.choices[operation.select(arguments)]
    if choice.keyed:
        if KEY in arguments or "request_id" in arguments:
            raise ValueError("Recovery cannot supply a mutation key")
        fields["requires_new_operation_id"] = True
    return {"tool": operation.name, "arguments": arguments, **fields}


def recovery_guidance(name, summary):
    """Tag broker-created guidance that needs a different frontend profile.

    The broker cannot know which frontend will recover a receipt. The short
    summary allows that frontend to leave the operation pending without ever
    parsing an exception, native text, task ID or filesystem path for names.
    """
    if available(name, "core"):
        return {}
    return {"recovery_profile": "full", "recovery_summary": summary}


_DEFAULT_RECOVERY = {
    "budget_exceeded": ("codex_settings", "Review the root task's family budget before starting more work."),
    "worktree_plan_mismatch": ("codex_worktrees", "Plan the checkout again and review the new plan_id."),
    "worktree_interrupted": ("codex_worktrees", "Inspect the checkout before making any new changes."),
}

_WORKSPACE_CONTROLS = {"queue": "codex_queue", "goal": "codex_goal", "background": "codex_terminals"}
_OPTIONS = {"codex_models": "models", "codex_skills": "skills", "codex_capabilities": "capabilities"}
_DISCOVERY = {"discover_models": "codex_models", "discover_skills": "codex_skills"}


def _legacy_workspace_summary(error, profile):
    """Earlier WorkspaceBusy receipts carried typed ownership but no profile.

    The bridge retained up to 32 claims and admission families. A truncated
    list cannot establish that all recovery actions are visible to this client.
    Never infer a target from the original message or the saved step strings.
    """
    if error["code"] not in ("workspace_busy", "workspace_read_unavailable"):
        return None
    claims = error.get("blocking_claims")
    families = error["ids"].get("family_ids")
    count, admissions = error.get("blocking_claims_total"), error.get("admissions_total")
    if (not isinstance(claims, list) or not isinstance(families, list)
            or type(count) is not int or type(admissions) is not int):
        return None
    kinds = {claim["kind"] for claim in claims if isinstance(claim, dict) and isinstance(claim.get("kind"), str)}
    hidden = any(kind in kinds and not available(name, profile) for kind, name in _WORKSPACE_CONTROLS.items())
    checkout = any(isinstance(family, str) and family.startswith("worktree:") for family in families)
    if not (hidden or checkout and not available("codex_worktrees", profile)
            or count > len(claims) or admissions > len(families)):
        return None
    summary = "Workspace retained."
    if error["code"] == "workspace_read_unavailable":
        summary += " Native activity could not be verified."
    if error["uncertain"]:
        summary += " Outcome uncertain. Inspect the task and its events before new work."
    summary += f" Inspect {tool_name('codex_get', profile)} workspace_claims and check running processes."
    if "goal" in kinds:
        summary += " Only change goals on explicit user request."
    if admissions:
        summary += " Check pending admissions before proceeding."
    return summary


def present_failure(failure, profile):
    """Route known bridge advice only. Never search through an error's contents."""
    from . import approval_routes, organize_routes
    from .profiles import ToolProfile

    profile = ToolProfile(profile)
    failure = without_guidance(failure, profile)
    error = failure["error"]
    code = error["code"]
    archive = organize_routes.failure(error, profile)
    if archive is not error:
        return {**failure, "error": archive}
    review = approval_routes.failure(error, profile)
    if review is not None:
        return {**failure, "error": review}
    action = error.get("recovery_action")
    if code == "invalid_arguments" and isinstance(action, str) and action in _DISCOVERY:
        name = _DISCOVERY[action]
        if profile.legacy and not available(name, profile):
            advice = profile.restart
        else:
            op, selector = public_route(name, None, profile)
            target = op.name if selector is None else f"{op.name} {op.field}={selector}"
            advice = f"Check {target} for this project" if action == "discover_skills" else f"Check {target}"
        inspect = BridgeError.CODES["operation_uncertain"][3] if error["uncertain"] else ()
        return {**failure, "error": {**error, "message": error["message"] + " " + advice,
                                    "next_steps": [*inspect, advice]}}
    if code == "artifact_not_found" and error["next_steps"] == list(BridgeError.CODES[code][3]):
        op, view = public_route("codex_get", "result", profile)
        advice = f"Read {op.name} {op.field}={view} for retained references"
        return {**failure, "error": {**error, "next_steps": [advice]}}
    if code == "state_conflict" and error.get("recovery_action") == "delegate_to_parent":
        step = parent_guidance(profile)
        inspect = BridgeError.CODES["operation_uncertain"][3] if error["uncertain"] else ()
        message = error["message"].removesuffix(".")
        projected = {**error, "message": f"{message}. {step}.", "next_steps": [*inspect, step]}
    elif profile.base == "full":
        return failure
    elif error.get("recovery_profile") == "full" and isinstance(error.get("recovery_summary"), str):
        projected = {**error, "message": error["recovery_summary"], "next_steps": [profile.restart]}
    elif summary := _legacy_workspace_summary(error, profile):
        projected = {**error, "message": summary, "next_steps": [profile.restart]}
    elif code in _DEFAULT_RECOVERY and error["next_steps"] == list(BridgeError.CODES[code][3]):
        name, summary = _DEFAULT_RECOVERY[code]
        if available(name, profile):
            return failure
        projected = {**error, "next_steps": [summary, profile.restart]}
    else:
        return failure
    return {**failure, "error": projected}


def present_protocol(value, profile):
    from . import approval_routes, evidence_routes, organize_routes
    from .profiles import ToolProfile

    profile = ToolProfile(profile)
    value = evidence_routes.protocol(approval_routes.protocol(value, profile), profile)
    return organize_routes.protocol(value, profile)


_TASK_SNAPSHOTS = frozenset({
    "codex_start", "codex_send", "codex_delegate", "codex_interrupt", "codex_resume",
    "codex_get", "codex_review", "codex_settings", "codex_fork", "codex_compact",
    "codex_rename", "codex_archive", "codex_queue", "codex_sessions",
})


def task_snapshot(name, value, args):
    """Only queue start returns a task. Other queue results are native."""
    return (name in _TASK_SNAPSHOTS and value.get("view") in ("default", "compact")
            and (name != "codex_queue" or args is not None and args.get("action") == "start"))


_PRIVATE_FIELDS = frozenset({"_requests_tail"})
_RESPONSE_FIELDS = _PRIVATE_FIELDS | {"response_tool", "response_template"}
_PROJECTION_FIELDS = _RESPONSE_FIELDS | {"next_reads", "continuation_warning"}


def without_guidance(value, profile, *, keep_reads=False):
    """Reserve only the current projection's own slots. Never descend into native payloads."""
    hidden = _PRIVATE_FIELDS if profile.legacy else _RESPONSE_FIELDS if keep_reads else _PROJECTION_FIELDS
    if hidden.isdisjoint(value):
        return value
    return {key: item for key, item in value.items() if key not in hidden}


def native_listing(value):
    """Label native identities without changing the owner's original fields."""
    return {**{k: v for k, v in value.items() if k != "nextCursor"}, "source": "native",
            "sessions": [{**row, "thread_id": row["id"]} for row in value["sessions"]],
            "next_cursor": value["nextCursor"]}


def present_result(name, result, profile, args=None):
    """Narrow only the broker's recovery actions before producing both MCP bodies.

    Evidence, past operation arguments, native text and even stored claim errors
    can contain tool-shaped data. None of them is an instruction to the caller.
    """
    from . import approval_routes, continuations, evidence_routes, organize_routes
    from .profiles import ToolProfile

    profile = ToolProfile(profile)
    result = continuations.present(name, result, profile, args)
    if result.get("ok") is False:
        return result
    if (name in _OPTIONS and (isinstance(result.get("native_methods"), dict) if name == "codex_capabilities"
                             else isinstance(result.get("data"), list))):
        if not profile.legacy:
            return {**result, "kind": _OPTIONS[name]}
        if name == "codex_skills":
            return {k: v for k, v in result.items() if k not in ("enabled_skills", "scope", "force_reload")}
        return result
    result = approval_routes.result(name, result, profile, args)
    result = evidence_routes.result(name, result, profile, args)
    result = organize_routes.result(name, result, profile, args)
    if profile.legacy and name in ("codex_list", "codex_events"):
        from . import legacy_catalog
        return legacy_catalog.present_result(name, result)
    if not profile.legacy:
        if name == "codex_sessions" and args and args.get("action") == "list":
            return native_listing(result)
        if name == "codex_list":
            return {**{k: v for k, v in result.items() if k != "next_offset"}, "source": "bridge"}
        if name == "codex_subagents":
            return {k: v for k, v in result.items() if k != "next_offset"}
        if name == "codex_events" and result.get("view") == "outcome":
            return {k: v for k, v in result.items() if k != "tasks_next_offset"}
    return result
