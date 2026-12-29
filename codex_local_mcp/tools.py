"""Small, closed MCP surface. There is deliberately no raw RPC or shell tool."""

import hashlib

from . import approval_routes, catalog_guidance, catalog_routes, forms
from .operation_arguments import arguments, check, legacy_operation_arguments
from .operation_contracts import LEGACY_PLANS, OPERATIONS, PUBLIC_OPERATIONS, PENDING, REVIEW_OPERATION, compact_schema, integer, string
from .profiles import ToolProfile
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
    if not small and approval_routes.unverified_scope(request) and not approval_routes.unverified_scope(summary):
        # The complete permission_view may be too large for the inbox. Keep
        # its failed scope check even if an earlier summary said verified.
        summary["scope_verified"] = False
    params = json_text(request.get("params", {}))
    summary.update(content_bytes=len(text.encode("utf-8")),
        proposal_bytes=len(json_text(request.get("params", {}).get("proposedChanges", [])).encode("utf-8")),
        preview=params[:512], preview_truncated=len(params) > 512,
        # Stored summaries retain the original operation. Only the frontend
        # chooses the public name and the explicit, passive detail arguments.
        details_truncated=not small, detail_tool=REVIEW_OPERATION)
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
    # Determine the scope of defaults once for all labels in this descriptor.
    defaults = op.branch_defaults

    def guidance(field):
        return catalog_guidance.parameter(name, field, profile, branch_defaults=defaults)

    props = schema["properties"]
    for key, prop in props.items():
        if text := guidance(key):
            props[key] = {**prop, "description": text}
    if name == "codex_respond":
        props["response"]["properties"]["decision"]["description"] = guidance("response.decision")
    if name == "codex_events":
        props["task_ids"]["items"] = {**props["task_ids"]["items"], "description": guidance("task_ids[]")}
    return {"name": name, "description": catalog_guidance.describe(name, profile),
            "inputSchema": schema, "annotations": op.annotations(),
            "outputSchema": output_schema(name, profile=profile)}


TOOLS = [_descriptor(op, "full") for op in PUBLIC_OPERATIONS.values()]
BY_NAME = {t["name"]: t for t in TOOLS}
SELECTORS = {op.name: op for op in PUBLIC_OPERATIONS.values() if op.field}


def tool_catalog(version, profile="full"):
    profile = ToolProfile(profile)
    if profile.legacy:
        from . import legacy_catalog
        return legacy_catalog.tool_catalog(version, profile)
    tools = TOOLS if profile == "full" else [
        _descriptor(op, profile) for op in profile.operations.values() if profile in op.profiles]
    if version < "2025-06-18":
        return [{k: v for k, v in t.items() if k != "outputSchema"} for t in tools]
    return tools


def protect_history_ids(name, ids):
    """Fallback error IDs can come from unvalidated caller input."""
    if name == "codex_history":
        from .history_access import public_identity
        ids.update({key: public_identity(value) for key, value in ids.items()})


def _annotate_tool_error(name, args, ids, code, retryable):
    """Fill missing identities and return the retry flag for this tool."""
    for key in IDENTITY_FIELDS:
        if args.get(key):
            ids.setdefault(key, args[key])
    if args.get("request_id"):
        ids.setdefault(OPERATIONS[name].identity, args["request_id"])
    protect_history_ids(name, ids)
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


def _option_result(name, result, args):
    """Never shorten a selectable value or drop a row behind a native cursor."""
    def fits(value):
        # Both current profiles add a discriminator. The v0.4 replies omit
        # it and the additional skill scope metadata.
        return result_size(catalog_routes.present_result(name, value, ToolProfile.FULL, args)) <= RESULT_BUDGET

    if fits(result):
        return result
    omitted = []

    def brief(row, path):
        text = row.get("description") if isinstance(row, dict) else None
        if not isinstance(text, str) or len(text) <= 256:
            return row
        omitted.append(path + "/description")
        return {**row, "description": text[:256]}

    if name == "codex_models":
        data = [brief(model, f"/data/{i}") for i, model in enumerate(result["data"])]
        advice = "Use a smaller limit with the same model cursor. Inspect single oversized entries in Codex."
    elif name == "codex_skills":
        data = [{**group, "skills": [brief(skill, f"/data/{i}/skills/{j}") for j, skill in enumerate(group["skills"])]}
                for i, group in enumerate(result["data"])]
        advice = "Inspect enabled skills for this same directory in Codex before selecting names."
    else:
        advice = "Verify permissions and direct input in Codex before sending work to this task."
    if omitted:
        short = {**result, "data": data, "truncated": True, "truncated_fields": omitted[:100],
                 "truncated_fields_more": len(omitted) > 100, "original_bytes": encoded_size(result)}
        if fits(short):
            return short
    raise BridgeError("Discovery exceeds the response budget. " + advice, code="result_too_large",
                      next_steps=[advice])


async def dispatch(service, name, values, *, human=False, guard=None, child_snapshots=False, native_discovery=False,
                   legacy_plan=False):
    if child_snapshots and name != "codex_subagents":
        raise BridgeError("Child snapshots require codex_subagents", code="invalid_arguments")
    review_source = None
    shown = human and name == "codex_respond" and "review_revision" in values
    if human and name == "codex_respond":
        values = dict(values)
        review_source = values.pop("review_source", None)
        revision = values.pop("review_revision", None)
    args = arguments(name, values)
    if legacy_plan and (name != "codex_plans" or args["action"] != "submit"):
        raise BridgeError("The v0.4 plan route only accepts submit", code="invalid_arguments")
    if native_discovery and (name != "codex_sessions" or args.get("action") != "list"):
        raise BridgeError("Native discovery can only list conversations", code="invalid_arguments")
    try:
        if shown:
            from .approvals import shown_guard
            if guard is not None:
                raise BridgeError("Conflicting review bindings", code="invalid_arguments")
            guard = shown_guard(service, args["request_id"], revision)
        if native_discovery:
            check(OPERATIONS[name], args)
            result = await service.sessions(**args, scoped_discovery=True)
        elif child_snapshots:
            from . import children
            # arguments() validated the offset's type and bounds. For a v0.4
            # discovery continuation it asserts the position in the signed
            # token, so it must never also shift the local page.
            if "cursor" in args and args["refresh"]:
                args.pop("offset")
            check(OPERATIONS[name], args)
            result = await children.page(service, **args, snapshots=True, asserted_offset=values.get("offset"))
        else:
            op = LEGACY_PLANS if legacy_plan else OPERATIONS[name]
            result = await _dispatch(service, op, args, human=human, review_source=review_source, guard=guard)
    except BridgeError as exc:
        exc.retryable = _annotate_tool_error(name, args, exc.ids, exc.code, exc.retryable)
        raise
    identity = {}
    if args.get("request_id"):
        pending = OPERATIONS[name].identity == PENDING
        identity = {"pending_request_id" if pending else "operation_id": args["request_id"], "request_id_kind": "pending_request" if pending else "operation"}
    result = result_envelope(result, **identity)
    if name in ("codex_models", "codex_skills", "codex_capabilities"):
        return _option_result(name, result, args)
    # These owners have already committed a position to the returned rows.
    # Never truncate an opaque token or remove a row after that decision.
    if (name in ("codex_list", "codex_subagents", "codex_events", "codex_requests", REVIEW_OPERATION,
                 "codex_history", "codex_get", "codex_status")
            or name in ("codex_sessions", "codex_queue", "codex_terminals", "codex_projects", "codex_plans",
                        "codex_worktrees") and args.get("action") in ("list", "inspect")):
        def present(profile):
            return catalog_routes.present_result(name, result, profile, args)

        if name == REVIEW_OPERATION:
            measured = result_size(approval_routes.largest_rendering(result, present))
        elif name == "codex_requests":
            measured = max(result_size(present(profile)) for profile in ToolProfile)
        else:
            legacy = child_snapshots or name == "codex_sessions" and not native_discovery
            measured = result_size(present(ToolProfile.V04_FULL if legacy else ToolProfile.FULL))
        if measured > RESULT_BUDGET:
            raise BridgeError("Result exceeds the response budget; request a smaller page", code='result_too_large')
        return result
    return bounded_result(result)


async def _dispatch(service, op, values, *, human=False, review_source=None, guard=None):
    args = dict(values)
    name = op.name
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
    if name == REVIEW_OPERATION:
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
