"""Expose passive links only at bridge-owned request summary locations."""

from copy import deepcopy

from .catalog_routes import public_route, task_snapshot, without_guidance
from .operation_contracts import PENDING, REVIEW_OPERATION
from .profiles import ToolProfile
from .results import result_size, tool_result
from .security import BridgeError


_PENDING = "codex-local-mcp/pendingRequests"
TEMPLATES = {
    "parent_question": {"response": {"text": ""}},
    "command_approval": {"response": {"decision": None}},
    "file_approval": {"response": {"decision": None}, "proposal_hash": "<verified hash for acceptance only>"},
    "permissions": {"response": {"permissions": "<requested subset or {}>", "scope": "turn"}},
    "user_input": {"response": {"answers": {"<each question ID>": {"answers": []}}}},
    "elicitation": {"response": {"action": None, "content": {}}},
}


def unverified_scope(summary):
    """A failed live or stored scope check takes precedence over other markers."""
    return any(row.get("scope_verified", True) is not True for row in
               (summary, summary.get("permission_summary"), summary.get("permission_view")) if isinstance(row, dict))


def _response(summary, identity, profile):
    """Describe the matching branch without handing out a ready-to-send answer.

    Each blank deliberately fails the public input schema. In particular, {}
    for permissions would deliver a real denial and a nonempty text placeholder
    could send a real parent answer. Never copy live proposal or form values.
    """
    if profile.legacy or summary.get("status", "pending") != "pending" or unverified_scope(summary):
        return {}
    kind = summary.get("kind")
    if not isinstance(kind, str) or kind not in TEMPLATES:
        return {}
    operation, selector = public_route("codex_respond", None, profile)
    template = {PENDING: identity, **deepcopy(TEMPLATES[kind])}
    if selector is not None:
        template[operation.field] = selector
    return {"response_tool": operation.name, "response_template": template}


def _route(mode, profile):
    operation, selector = public_route(REVIEW_OPERATION, mode, profile)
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
    if not isinstance(summary, dict):
        return summary
    profile = ToolProfile(profile)
    # A detail page was already scrubbed before its validated next read
    # was attached. Nested summaries have no continuation of their own.
    summary = without_guidance(summary, profile, keep_reads=page)
    if summary.get("detail_tool") != REVIEW_OPERATION:
        return summary
    identity = summary.get("pending_request_id", summary.get("id"))
    if (not isinstance(identity, str) or not identity or summary.get("id", identity) != identity
            or summary.get("request_id_kind", "pending_request") != "pending_request"):
        return summary
    operation, selector = public_route(REVIEW_OPERATION, "details", profile)
    args = {operation.field: selector} if selector is not None else {}
    args[PENDING] = identity
    if page and type(summary.get("next_offset")) is int:
        args["offset"] = summary["next_offset"]
    shown = {**summary, **_response(summary, identity, profile),
             "detail_tool": operation.name, "detail_arguments": args}
    if page and not profile.legacy and ("offset" not in args or type(summary.get("detail_offset")) is not int
                                        or args["offset"] <= summary["detail_offset"]):
        # The final detail page is already open. Do not offer a restart
        # disguised as a continuation.
        del shown["detail_arguments"]
    return shown


def largest_link(summary):
    """Budget every profile's rendered fields before committing an inbox position."""
    return largest_rendering(summary, lambda profile: link(summary, profile))


def largest_rendering(value, present):
    """Choose by the encoded size of both MCP bodies, including escaping."""
    rendered = [present(profile) for profile in ToolProfile]
    # Avoid re-encoding proposal content. Only discard fields whose exact
    # objects survive every projection, including old saved guidance.
    common = {k for k, v in value.items() if all(k in row and row[k] is v for row in rendered)}

    def overhead(row):
        return result_size({k: v for k, v in row.items() if k not in common})
    return max(rendered, key=overhead)


def _inbox(owner, profile, key="pending_requests"):
    entries = owner.get(key)
    if not isinstance(entries, list) or not entries:
        return owner
    return {**owner, key: [link(entry, profile) for entry in entries]}


def result(name, value, profile, args=None):
    if name == "codex_requests":
        return _inbox(value, profile, "requests")
    if name == REVIEW_OPERATION:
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
    value = without_guidance(value, profile)
    if value.get("resultType") != "complete":
        return value
    meta = value.get("_meta")
    if value.get("status") in ("working", "input_required") and isinstance(meta, dict) and meta.get(_PENDING):
        shown = _inbox(without_guidance(meta, profile), profile, _PENDING)
        message = value.get("statusMessage", "")
        if any(isinstance(row, dict) and "detail_arguments" in row for row in shown[_PENDING]):
            message += f" Read a proposal via {_route('details', profile)} using pending_request_id."
        return {**value, "_meta": shown, "statusMessage": message}
    if value.get("status") == "completed" and isinstance(value.get("result"), dict):
        wrapped = _wrapped(value["result"], profile)
        return value if wrapped is value["result"] else {**value, "result": wrapped}
    return _wrapped(value, profile)


def _wrapped(value, profile):
    # An unaugmented creation returns a task snapshot. Inline review can
    # return a pending proposal when no supported form is available.
    value = without_guidance(value, profile)
    body = value.get("structuredContent")
    if not isinstance(body, dict):
        return value
    if body.get("request_id_kind") == "operation" and body.get("view") in ("default", "compact"):
        from . import continuations
        shown = continuations.present("codex_get", body, profile, {})
    else:
        shown = without_guidance(body, profile)
    if body.get("ok") is not False:
        shown = result(REVIEW_OPERATION, shown, profile) if body.get("request_id_kind") == "pending_request" else _inbox(shown, profile)
    if shown is body:
        return value
    return {**value, "structuredContent": shown, "content": tool_result(shown)["content"]}
