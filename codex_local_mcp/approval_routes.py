"""Expose passive links only at bridge-owned request summary locations."""

from .catalog_routes import public_route, task_snapshot
from .results import tool_result
from .security import BridgeError


# The broker and existing SQLite projections use stable operation names.
_REVIEW = "codex_review_request"
_PENDING = "codex-local-mcp/pendingRequests"
# Both selectors have equal lengths. The legacy tool has the longer name.
BUDGET_PROFILE = "v0.4-full"


def _route(mode, profile):
    operation, selector = public_route(_REVIEW, mode, profile)
    return operation.name if selector is None else f"{operation.name} {operation.field}={selector}"


def failure(error, profile):
    """Only render the registered default advice. Preserve partial-delivery warnings."""
    code, steps = error["code"], error["next_steps"]
    if code not in ("invalid_response", "stale_proposal", "human_review_required", "person_review_required"):
        return None
    if steps[-1:] != list(BridgeError.CODES[code][3]):
        return None
    if code == "invalid_response":
        advice = f"Read {_route('details', profile)} using pending_request_id and supply a supported response"
    elif code == "stale_proposal":
        advice = f"Fetch {_route('details', profile)} using pending_request_id and review the current proposal_hash"
    else:
        advice = f"Use {_route('prompt', profile)} with pending_request_id or the local review command"
        if code == "person_review_required":
            advice += " and inspect the redaction warning"
    return {**error, "next_steps": [*steps[:-1], advice]}


def link(summary, profile, *, page=False):
    """Never infer review intent from a missing field or copy a supplied action."""
    if not isinstance(summary, dict) or summary.get("detail_tool") != _REVIEW:
        return summary
    identity = summary.get("pending_request_id", summary.get("id"))
    if (not isinstance(identity, str) or not identity or summary.get("id", identity) != identity
            or summary.get("request_id_kind", "pending_request") != "pending_request"):
        return summary
    operation, selector = public_route(_REVIEW, "details", profile)
    args = {operation.field: selector, "pending_request_id": identity}
    if page and type(summary.get("next_offset")) is int:
        args["offset"] = summary["next_offset"]
    return {**summary, "detail_tool": operation.name, "detail_arguments": args}


def _inbox(owner, profile, key="pending_requests"):
    entries = owner.get(key)
    if not isinstance(entries, list) or not entries:
        return owner
    return {**owner, key: [link(entry, profile) for entry in entries]}


def result(name, value, profile, args=None):
    if name == "codex_requests":
        return _inbox(value, profile, "requests")
    if name == _REVIEW:
        if value.get("status") == "pending" and isinstance(value.get("request"), dict):
            return {**value, "request": link(value["request"], profile)}
        return link(value, profile, page=True)
    if name in ("codex_status", "codex_events"):
        return _inbox(value, profile)
    if task_snapshot(name, value, args):
        return _inbox(value, profile)
    if name == "codex_plans" and isinstance(value.get("nodes"), list):
        return {**value, "nodes": [_inbox(node, profile) if isinstance(node, dict) else node for node in value["nodes"]]}
    return value


def protocol(value, profile):
    """Only mcp_tasks responses reach this hook. Issued forms and tokens stay opaque."""
    if value.get("resultType") != "complete":
        return value
    meta = value.get("_meta")
    if value.get("status") in ("working", "input_required") and isinstance(meta, dict) and meta.get(_PENDING):
        shown = _inbox(meta, profile, _PENDING)
        message = value.get("statusMessage", "")
        if any(isinstance(row, dict) and "detail_arguments" in row for row in shown[_PENDING]):
            message += f" Read a proposal via {_route('details', profile)} using pending_request_id."
        return {**value, "_meta": shown, "statusMessage": message}
    # An unaugmented creation returns a task snapshot. Inline review can
    # return a pending proposal when no supported form is available.
    body = value.get("structuredContent")
    if not isinstance(body, dict):
        return value
    shown = result(_REVIEW, body, profile) if body.get("request_id_kind") == "pending_request" else _inbox(body, profile)
    if shown is body:
        return value
    return {**value, "structuredContent": shown, "content": tool_result(shown)["content"]}
