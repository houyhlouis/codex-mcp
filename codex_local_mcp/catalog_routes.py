"""Public references for bridge-owned guidance. Never walk arbitrary native data."""

import json

from .security import BridgeError, FULL_PROFILE_RESTART


def available(name, profile):
    from .operation_contracts import OPERATIONS

    return profile in OPERATIONS[name].profiles


def tool_name(name, profile="full"):
    """Resolve a registered operation, failing fast on a dangling sibling."""
    from .operation_contracts import OPERATIONS

    operation = OPERATIONS[name]
    if profile not in operation.profiles:
        raise ValueError(f"{name} unavailable in {profile}")
    return operation.name


class ToolNames(dict):
    """Only trusted catalog templates use {operation} placeholders."""

    def __init__(self, profile):
        super().__init__()
        self.profile = profile

    def __missing__(self, key):
        return tool_name("codex_" + key, self.profile)


def example(name, selector=None, *, profile="full", **values):
    from .operation_contracts import OPERATIONS

    target = tool_name(name, profile)
    arguments = {**OPERATIONS[name].choices[selector].example, **values}
    return target + " " + json.dumps(arguments, ensure_ascii=False, separators=(",", ":"))


def step(name, arguments, **fields):
    """Construct a registered read or an incomplete, non-executable mutation."""
    from .operation_contracts import KEY, OPERATIONS

    operation = OPERATIONS[name]
    choice = operation.choices[operation.select(arguments)]
    if choice.keyed:
        if KEY in arguments or "request_id" in arguments:
            raise ValueError("Recovery cannot supply a mutation key")
        fields["requires_new_operation_id"] = True
    return {"tool": tool_name(name), "arguments": arguments, **fields}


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
    if profile == "full":
        return failure
    error = failure["error"]
    code = error["code"]
    if error.get("recovery_profile") == "full" and isinstance(error.get("recovery_summary"), str):
        projected = {**error, "message": error["recovery_summary"], "next_steps": [FULL_PROFILE_RESTART]}
    elif summary := _legacy_workspace_summary(error, profile):
        projected = {**error, "message": summary, "next_steps": [FULL_PROFILE_RESTART]}
    elif code in _DEFAULT_RECOVERY and error["next_steps"] == list(BridgeError.CODES[code][3]):
        name, summary = _DEFAULT_RECOVERY[code]
        if available(name, profile):
            return failure
        projected = {**error, "next_steps": [summary, FULL_PROFILE_RESTART]}
    else:
        return failure
    return {**failure, "error": projected}


def present_result(name, result, profile):
    """Narrow only the broker's recovery actions before producing both MCP bodies.

    Evidence, past operation arguments, native text and even stored claim errors
    can contain tool-shaped data. None of them is an instruction to the caller.
    """
    if profile == "full" or name not in ("codex_get", "codex_resume"):
        return result
    if name == "codex_get" and result.get("view") != "reconciliation":
        return result
    report = result.get("reconciliation")
    if not isinstance(report, dict) or not isinstance(report.get("next_steps"), list):
        return result
    steps = report["next_steps"]
    # An archived owner cannot resume until the full-only recovery choice has
    # been made. Collapse those alternatives into one handoff per owner.
    archived = {s["arguments"]["task_id"] for s in steps if s.get("tool") == "codex_archive"
                and not available("codex_archive", profile)}
    handoffs, visible = set(), []
    for item in steps:
        target = item.get("tool")
        task_id = item.get("arguments", {}).get("task_id")
        if target and (not available(target, profile) or target == "codex_resume" and task_id in archived):
            if task_id not in handoffs:
                visible.append({"handoff": "full", "task_id": task_id,
                    "reason": "Check for surviving processes. Leave this archived task pending. " + FULL_PROFILE_RESTART})
                handoffs.add(task_id)
        else:
            visible.append(item)
    return {**result, "reconciliation": {**report, "next_steps": visible}} if handoffs else result
