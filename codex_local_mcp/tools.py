"""Small, closed MCP surface. There is deliberately no raw RPC or shell tool."""

import hashlib

from . import catalog_guidance, catalog_routes, forms
from .operation_arguments import arguments, check, legacy_operation_arguments
from .operation_contracts import OPERATIONS, PENDING, compact_schema, integer, string
from .result_contracts import (output_schema, object_schema, TEXT, FLAG, NUMBER, OBJECT, ARRAY,
                               NULLABLE_TEXT, NULLABLE_NUMBER, TASK_RESULT, ERROR_RESULT, SUCCESS_SCHEMAS)
from .trusted_inputs import validate
from .security import BridgeError, redact
from .authority import review_markers
from .results import (RESULT_BUDGET, FRAME_LIMIT, REQUEST_PAGE_BUDGET, DETAIL_CHARS, RESULT_VERSION,
                      result_envelope, error_envelope, json_text, encoded_size, tool_result, result_size, bounded_result)

IDENTITY_FIELDS = ("task_id", "project_id", "thread_id", "turn_id", "expected_turn_id", "queued_id", "before_turn_id", "last_turn_id", "confirm_thread_id")


def request_summary(request):
    request = forms.public(request)
    request = {**request, **review_markers(request)}
    request.pop("session_revision", None)
    text = json_text(request)
    small = len(text.encode("utf-8")) <= 4096
    keys = ("id", "kind", "task_id", "parent_task_id", "root_task_id", "blocking", "requires_human",
            "proposal_revision", "proposal_hash", "status", "created_at", "revision", "content_redacted", "redaction_count",
            "person_review_required", "review_warning", "permission_summary", "decision_summary")
    summary = dict(request) if small else {k: request.get(k) for k in keys}
    params = json_text(request.get("params", {}))
    summary.update(content_bytes=len(text.encode("utf-8")),
        proposal_bytes=len(json_text(request.get("params", {}).get("proposedChanges", [])).encode("utf-8")),
        preview=params[:512], preview_truncated=len(params) > 512,
        details_truncated=not small, detail_tool=catalog_routes.tool_name("codex_review_request"))
    if request.get("id"):
        summary.update(pending_request_id=request["id"], request_id_kind="pending_request")
    return summary


def pending_review(request):
    """A frontend without a human form can only leave the proposal pending."""
    summary = request_summary(request)
    reason = summary.get("review_warning") if summary.get("kind") in forms.KINDS else None
    return {"status": "pending", "request": summary,
            "next_step": reason or ("Client has no form elicitation. Run the local review command, "
                                    f"or relay a denial with {catalog_routes.tool_name('codex_respond')}.")}


def request_detail(request, offset=None, limit=DETAIL_CHARS):
    if offset is None and result_size(request) <= RESULT_BUDGET:
        return {**request, "detail_complete": True}
    text = json_text(request)
    offset = offset or 0
    if offset > len(text):
        raise BridgeError("Request detail offset is beyond this request; restart at offset 0", code='invalid_arguments')
    end = min(len(text), offset + limit)
    return {**request_summary(request), "detail": text[offset:end], "detail_offset": offset,
        "next_offset": end if end < len(text) else None, "detail_total_chars": len(text),
        "detail_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "detail_complete": offset == 0 and end == len(text)}


def _descriptor(op, profile):
    name = op.name
    schema = compact_schema(op)
    props = schema["properties"]
    for key, prop in props.items():
        guidance = catalog_guidance.parameter(name, key, profile)
        if guidance:
            props[key] = {**prop, "description": guidance}
    if name == "codex_respond":
        props["response"]["properties"]["decision"]["description"] = catalog_guidance.parameter(
            name, "response.decision", profile)
    if name == "codex_events":
        props["task_ids"]["items"] = {**props["task_ids"]["items"],
            "description": catalog_guidance.parameter(name, "task_ids[]", profile)}
    hints = op.annotations()
    return {"name": name, "description": catalog_guidance.describe(name, profile),
            "inputSchema": schema, **({"annotations": hints} if hints else {}), "outputSchema": output_schema(name)}


TOOLS = [_descriptor(op, "full") for op in OPERATIONS.values()]
BY_NAME = {t["name"]: t for t in TOOLS}
SELECTORS = {op.name: op for op in OPERATIONS.values() if op.field}


def tool_catalog(version, profile="full"):
    tools = TOOLS if profile == "full" else [
        _descriptor(op, profile) for op in OPERATIONS.values() if profile in op.profiles]
    if version < "2025-06-18":
        return [{k: v for k, v in t.items() if k != "outputSchema"} for t in tools]
    return tools


def _annotate_tool_error(name, args, ids, code, retryable):
    """Fill missing identities and return the retry flag for this tool."""
    for key in IDENTITY_FIELDS:
        if args.get(key):
            ids.setdefault(key, args[key])
    if args.get("request_id"):
        ids.setdefault(OPERATIONS[name].identity, args["request_id"])
    if code in ("transport_unavailable", "native_timeout"):
        # Whole-tool annotations intentionally cover the strongest sibling.
        # Only the selected read may retry a lost acknowledgement as a read.
        op = OPERATIONS[name]
        choice = op.choices.get(op.select(args))
        if choice and choice.passive:
            return True
    return retryable


def tool_failure(exc, name, args):
    failure = error_envelope(exc)
    error = failure["error"]
    error["retryable"] = _annotate_tool_error(name, args, error["ids"], error["code"], error["retryable"])
    error["ids"] = redact(error["ids"])  # Fallback ids came from args after exception serialization.
    return failure


async def dispatch(service, name, values, *, human=False, guard=None):
    review_source = None
    if human and name == "codex_respond" and "review_source" in values:
        values = dict(values)
        review_source = values.pop("review_source")
    args = arguments(name, values)
    try:
        result = await _dispatch(service, name, args, human=human, review_source=review_source, guard=guard)
    except BridgeError as exc:
        exc.retryable = _annotate_tool_error(name, args, exc.ids, exc.code, exc.retryable)
        raise
    identity = {}
    if args.get("request_id"):
        pending = OPERATIONS[name].identity == PENDING
        identity = {"pending_request_id" if pending else "operation_id": args["request_id"], "request_id_kind": "pending_request" if pending else "operation"}
    result = result_envelope(result, **identity)
    # These owners have already committed a position to the returned rows.
    # Never truncate an opaque token or remove a row after that decision.
    if name in ("codex_list", "codex_subagents", "codex_events", "codex_requests", "codex_review_request"):
        if result_size(result) > RESULT_BUDGET:
            raise BridgeError("Result exceeds the response budget; request a smaller page", code='result_too_large')
        return result
    return bounded_result(result)


async def _dispatch(service, name, values, *, human=False, review_source=None, guard=None):
    args = dict(values)
    op = OPERATIONS[name]
    needs_operation = op.choices[op.select(args)].keyed
    key = args.get("request_id")
    try:
        check(op, args)
    except BridgeError:
        # Historical matches, conflicts, uncertain writes and tombstones all
        # belong to operation(). Never admit an invalid new key.
        if not needs_operation or not key or not service.store.db.execute(
                "SELECT 1 FROM operations WHERE id=? UNION ALL SELECT 1 FROM operation_tombstones WHERE id=? LIMIT 1",
                (key, key)).fetchone():
            raise
    if name == "codex_projects":
        return service.projects(**args)
    if name == "codex_get":
        return service.get(**args)
    if name == "codex_list":
        return service.list_tasks(**args)
    if name == "codex_requests":
        return service.request_page(**args)
    if name == "codex_respond":
        # An in-process check for issued forms. No tool argument can supply it.
        return await service.respond(**args, human=human, review_source=review_source, **({"guard": guard} if guard else {}))
    if name == "codex_review_request":
        request = service.public_request(service.review_request(args["request_id"]))
        # MCP frontends handle prompts. Direct calls have no form capability.
        if args.get("mode") == "prompt":
            return pending_review(request)
        return request_detail(request, args.get("offset"), args["limit"])
    method = getattr(service, name.removeprefix("codex_"))
    if needs_operation:
        call_args = dict(args)
        if name != "codex_start":
            call_args.pop("request_id")
        if name == "codex_queue":
            call_args["operation_id"] = key
        if name == "codex_interrupt" and guard is not None:
            # A Tasks write guard stays outside the public arguments and fingerprint.
            call_args["guard"] = guard
        # Only existing keys may use the old fingerprint with unused defaults.
        legacy_args = legacy_operation_arguments(name, args)
        return await service.operation(key, name, args, lambda: method(**call_args), legacy_args=legacy_args)
    args.pop("request_id", None)
    return await method(**args)
