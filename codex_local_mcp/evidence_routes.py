"""Project bridge-owned evidence links, leaving immutable captures and receipts alone."""

from .catalog_routes import public_route, task_snapshot
from .results import tool_result


def _read(ref, profile):
    if not isinstance(ref, dict) or not isinstance(ref.get("arguments"), dict):
        return ref
    name, args = ref.get("tool"), ref["arguments"]
    if name == "codex_get" and args.get("view") in ("result", "artifact"):
        selector = args["view"]
    elif name == "codex_diff" and set(args) == {"task_id"}:
        selector = None
    else:
        return ref
    # Preserve the entire original binding. An outcome's captured_result_id
    # is informational, while a plan or Tasks step pins a specific revision.
    target, selected = public_route(name, selector, profile)
    if target.name == name and selected == selector:
        return ref
    if selected != selector:
        args = {**args, target.field: selected}
    return {**ref, "tool": target.name, "arguments": args}


def _field(owner, key, render, profile):
    """Copy only the named field and only when its presentation changed."""
    if not isinstance(owner, dict) or key not in owner:
        return owner
    original = owner[key]
    shown = render(original, profile)
    return owner if shown is original else {**owner, key: shown}


def _rows(owner, key, render, profile):
    rows = owner.get(key)
    if not isinstance(rows, list) or not rows:
        return owner
    shown = [render(row, profile) if isinstance(row, dict) else row for row in rows]
    if all(a is b for a, b in zip(rows, shown)):
        return owner
    return {**owner, key: shown}


def _stop(stop, profile):
    return _field(stop, "evidence_ref", _read, profile)


def budget(owner, profile):
    return _field(owner, "budget_stop", _stop, profile)


def outcome(row, profile):
    return _field(budget(row, profile), "result_ref", _read, profile)


def _event(event, profile):
    # Only the bridge's own complete stop record has a projected link.
    # Native notifications carry a thread identity. Fragments, compact
    # headers and stored event text are never parsed or reserialized here.
    if event.get("kind") != "bridge/budget_stop":
        return event
    data = event.get("data")
    if (not isinstance(data, dict) or data.get("reason") != "budget"
            or {"thread", "threadId", "turn", "turnId"} & data.keys()):
        return event
    ref = data.get("evidence_ref")
    if not isinstance(ref, dict) or ref.get("arguments") != {"task_id": event.get("task_id"), "view": "result"}:
        return event
    return _field(event, "data", _stop, profile)


def _steps(owner, profile):
    return _rows(owner, "next_steps", _read, profile)


def _node(node, profile):
    return _field(_steps(node, profile), "result_ref", _read, profile)


def _recovery(report, profile):
    # Do not follow cached operations, claim data or native observations.
    return _steps(budget(report, profile), profile) if isinstance(report, dict) else report


def result(name, value, profile, args=None):
    if profile.legacy:
        return value
    if name == "codex_events":
        if value.get("view") == "outcome":
            return _rows(value, "outcomes", outcome, profile)
        return _rows(value, "events", _event, profile)
    if name == "codex_subagents":
        return _rows(value, "subagents", budget, profile)
    if name == "codex_worktrees" and value.get("action") == "handoff":
        return _field(value, "artifact_ref", _read, profile)
    if name == "codex_plans":
        return _rows(_steps(value, profile), "nodes", _node, profile)
    if task_snapshot(name, value, args) or name == "codex_get" and value.get("view") == "result":
        value = budget(value, profile)
    if name == "codex_resume" or name == "codex_get" and value.get("view") == "reconciliation":
        value = _field(value, "reconciliation", _recovery, profile)
    return value


def _wrapped(reply, profile):
    if not isinstance(reply, dict) or not isinstance(reply.get("structuredContent"), dict):
        return reply
    body = reply["structuredContent"]
    if "native_execution" in body:
        shown = _steps(body, profile)
    elif body.get("request_id_kind") == "operation":
        # Optional Tasks augmentation can fall back to a task acknowledgement.
        shown = budget(body, profile)
    else:
        return reply
    if shown is body:
        return reply
    return {**reply, "structuredContent": shown, "content": tool_result(shown)["content"]}


def protocol(value, profile):
    if profile.legacy or value.get("resultType") != "complete":
        return value
    if value.get("status") == "completed":
        return _field(value, "result", _wrapped, profile)
    return _wrapped(value, profile)
