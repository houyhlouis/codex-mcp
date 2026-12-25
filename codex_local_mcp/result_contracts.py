"""Versioned tool outputs keyed by the stable operation family.

Each tool needs a self-contained schema. Keep the fields used for routing and
continuation on the wire. The expanded form additionally checks the detailed
projections without repeating them throughout tools/list. Both forms leave
room for native payloads and require the same top-level success variants.
"""

from .results import RESULT_VERSION


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


def _array(items):
    return {"type": "array", "items": items}


TEXT, FLAG, NUMBER, OBJECT, ARRAY = ({"type": t} for t in ("string", "boolean", "integer", "object", "array"))
NULLABLE_TEXT = {"type": ["string", "null"]}
NULLABLE_NUMBER = {"type": ["integer", "null"]}
_NULLABLE_OBJECT = {"type": ["object", "null"]}

# An expired or uncertain operation may predate its task or native identity.
_IDS = {"task_id": NULLABLE_TEXT, "thread_id": NULLABLE_TEXT, "turn_id": NULLABLE_TEXT,
        "operation_id": TEXT, "expected_turn_id": TEXT, "project_id": TEXT, "pending_request_id": TEXT,
        "artifact_id": TEXT, "result_id": TEXT, "mcp_task_id": TEXT, "plan_id": TEXT,
        "task_ids": _array(TEXT), "family_ids": _array(TEXT), "operation_ids": _array(TEXT)}
_ERROR = {"code": TEXT, "message": TEXT, "retryable": FLAG, "uncertain": FLAG,
          "next_steps": _array(TEXT), "ids": object_schema(_IDS)}
ERROR_RESULT = object_schema(_ERROR, _ERROR)

_TRUNCATION = {"truncated": FLAG, "truncated_fields": _array(TEXT), "truncated_fields_more": FLAG,
               "original_bytes": NUMBER}
_PENDING = object_schema({"id": TEXT, "kind": TEXT, "task_id": TEXT, "pending_request_id": TEXT,
    "review_warning": NULLABLE_TEXT, "details_truncated": FLAG, "requires_human": FLAG}, ("id", "kind", "task_id"))
_INBOX = {"pending_requests": _array(_PENDING), "pending_requests_next_cursor": NULLABLE_TEXT,
          "pending_requests_has_more": FLAG, "pending_requests_total": NUMBER}
_STEPS = _array(object_schema({"tool": TEXT, "arguments": OBJECT, "requires_new_operation_id": FLAG,
                               "reason": TEXT, "handoff": TEXT}))
_ARTIFACT = object_schema({"artifact_id": TEXT, "sha256": TEXT, "size_bytes": NUMBER}, ("artifact_id",))
_EXECUTION = object_schema({"task_id": TEXT, "thread_id": TEXT, "turn_id": TEXT, "status": TEXT},
                           ("task_id", "thread_id", "turn_id", "status"))
_TASK_FIELDS = {"id": TEXT, "status": TEXT, "thread_id": NULLABLE_TEXT, "turn_id": NULLABLE_TEXT,
                "turn_status": NULLABLE_TEXT, "evidence_complete": FLAG, "evidence_gaps": ARRAY}
TASK_RESULT = object_schema({**_TASK_FIELDS, **_TRUNCATION}, ("id", "status"))
_RECOVERY = object_schema({"task_id": TEXT, "unknown": ARRAY, "next_steps": _STEPS,
    "evidence_complete": FLAG, "automatic_retry": FLAG, "replay_permitted": FLAG})
_RESULT = object_schema({"task_id": TEXT, "thread_id": NULLABLE_TEXT, "turn_id": TEXT, "result_id": TEXT,
    "revision": NUMBER, "artifacts": _array(_ARTIFACT), "next_offset": NULLABLE_NUMBER,
    "evidence_completeness": object_schema({"complete": FLAG, "gaps": ARRAY}, ("complete", "gaps"))},
    ("task_id", "turn_id", "result_id", "next_offset", "evidence_completeness"))
_ARTIFACT_PAGE = object_schema({"task_id": TEXT, "turn_id": TEXT, "artifact_id": TEXT,
    "offset": NUMBER, "next_offset": NULLABLE_NUMBER, "data": TEXT}, ("task_id", "turn_id", "artifact_id", "next_offset"))
_OUTCOME = object_schema({"id": TEXT, "status": TEXT, "turn_id": NULLABLE_TEXT, "turn_status": NULLABLE_TEXT,
    "cursor": TEXT, "result_ref": {**_NULLABLE_OBJECT, "properties": {"captured_result_id": TEXT, "available": FLAG}},
    "evidence_complete": {"type": ["boolean", "null"]}, "evidence_gaps_truncated": FLAG}, ("id", "status", "cursor"))
_NODE = object_schema({"id": TEXT, "task_id": NULLABLE_TEXT, "turn_id": NULLABLE_TEXT, "status": TEXT,
    "operation_id": NULLABLE_TEXT, "result_ref": _NULLABLE_OBJECT, "next_steps": _STEPS, **_INBOX})


def _success(required=(), *, variants=(), details=None, **fields):
    """Generate a discovery and a detailed schema with common presence checks."""
    compact = {}
    if required:
        compact["required"] = list(required)
    if variants:
        compact["anyOf"] = [{"required": list(keys)} for keys in variants]
    expanded = {"type": "object", **compact, "properties": {**_TRUNCATION, **fields, **(details or {})}}
    return {**compact, "properties": fields}, expanded


_CURSOR = {"data": ARRAY, "nextCursor": NULLABLE_TEXT}
_PAGE_OR_RECEIPT = (("data",), ("operation_id",))
_TASK = _success(("id", "status", "thread_id", "turn_id", "operation_id"), id=TEXT, status=TEXT,
    details={**_TASK_FIELDS, **_INBOX, "operation_id": TEXT, "event_cursor": NUMBER,
        "reconciliation": _RECOVERY, "native_execution": _EXECUTION, "result_id": TEXT, "result_revision": NUMBER,
        "artifacts": _array(_ARTIFACT), "artifact_count": NUMBER, "artifacts_truncated": FLAG,
        "summary": TEXT, "summary_truncated": FLAG,
        "summary_artifact_id": TEXT, "next_steps": _STEPS})

_OUTPUTS = {
    **{name: _TASK for name in ("codex_start", "codex_send", "codex_resume", "codex_interrupt",
        "codex_delegate", "codex_fork", "codex_rename", "codex_archive", "codex_review", "codex_compact")},
    "codex_plans": _success(("action",), action=TEXT, plan_id=TEXT, next_offset=NULLABLE_NUMBER,
        details={"done": FLAG, "nodes": _array(_NODE), "operation_id": TEXT, "next_steps": _STEPS}),
    "codex_worktrees": _success(("action",), action=TEXT, plan_id=TEXT, next_offset=NULLABLE_NUMBER,
        details={"operation_id": TEXT}),
    "codex_status": _success(("codex_version", "state_schema_version", "pending_requests", "os_process_check",
                              "pending_requests_next_cursor"),
        codex_version=TEXT, state_schema_version=NUMBER, pending_requests=ARRAY, os_process_check=OBJECT,
        details={**_INBOX, "event_cursor": NUMBER}),
    "codex_projects": _success(variants=(("projects",), ("id", "path")), projects=ARRAY, id=TEXT, path=TEXT,
        next_offset=NULLABLE_NUMBER, details={"project_id": TEXT}),
    "codex_list": _success(("tasks", "next_offset", "next_cursor"), tasks=ARRAY,
        next_offset=NULLABLE_NUMBER, next_cursor=NULLABLE_TEXT, details={"tasks": _array(TASK_RESULT)}),
    "codex_get": _success(("id", "status"), id=TEXT, status=TEXT, thread_id=NULLABLE_TEXT, turn_id=NULLABLE_TEXT,
        family_usage=OBJECT, budget=OBJECT, budget_stop=_NULLABLE_OBJECT, pending_requests_next_cursor=NULLABLE_TEXT,
        subagents_next_offset=NULLABLE_NUMBER, workspace_claims_next_offset=NULLABLE_NUMBER, receipts_next_offset=NULLABLE_NUMBER,
        event_cursor=NUMBER, truncated=FLAG, evidence_complete=FLAG,
        result={**OBJECT, "properties": {"result_id": TEXT, "next_offset": NULLABLE_NUMBER}},
        artifact={**OBJECT, "properties": {"artifact_id": TEXT, "next_offset": NULLABLE_NUMBER}},
        details={**_TASK_FIELDS, **_INBOX, "result": _RESULT, "artifact": _ARTIFACT_PAGE, "reconciliation": _RECOVERY}),
    "codex_events": _success(("events", "cursor", "has_more", "pending_requests", "pending_requests_next_cursor"),
        events=ARRAY, cursor=NUMBER, has_more=FLAG, pending_requests=ARRAY, tasks_next_cursor=NULLABLE_TEXT,
        cursors=OBJECT, next_event_offset=NUMBER, event_seq=NULLABLE_NUMBER,
        details={**_INBOX, "tasks_next_offset": NULLABLE_NUMBER, "cursors_partial": FLAG, "outcomes": _array(_OUTCOME),
                 "turn_id": NULLABLE_TEXT, "task_status": TEXT}),
    "codex_requests": _success(("requests", "next_cursor", "has_more", "total"),
        requests=_array(object_schema({"kind": TEXT, "pending_request_id": TEXT, "review_warning": NULLABLE_TEXT},
                                       ("id", "kind", "task_id"))), next_cursor=NULLABLE_TEXT, has_more=FLAG,
        total=NUMBER, details={"requests": _array(_PENDING)}),
    "codex_respond": _success(("request_id", "status", "pending_request_id"), request_id=TEXT,
        status=TEXT, details={"pending_request_id": TEXT, "receipt": OBJECT}),
    "codex_review_request": _success(("pending_request_id",),
        variants=(("id", "kind", "task_id"), ("status", "request"), ("request_id", "status")),
        id=TEXT, kind=TEXT, task_id=TEXT, request=OBJECT, request_id=TEXT, status=TEXT,
        next_offset=NULLABLE_NUMBER, detail_complete=FLAG,
        details={"pending_request_id": TEXT, "request": _PENDING, "detail_offset": NUMBER,
                 "details_truncated": FLAG, "review_warning": NULLABLE_TEXT}),
    "codex_settings": _success(("id",), id=TEXT, operation_id=TEXT),
    "codex_subagents": _success(("subagents", "nextCursor", "next_offset", "next_steps", "discovery_complete"),
        subagents=ARRAY, nextCursor=NULLABLE_TEXT, next_offset=NULLABLE_NUMBER, next_steps=ARRAY,
        details={"next_steps": _STEPS, "subagents": _array(TASK_RESULT), "discovery_complete": FLAG}),
    "codex_delete": _success(("task_id", "deleted", "audit_retained", "operation_id"),
        task_id=TEXT, deleted=FLAG, audit_retained=FLAG, details={"operation_id": TEXT, "process_states_truncated": FLAG}),
    "codex_revert": _success(("task_id", "history", "files_changed", "operation_id"),
        task_id=TEXT, history=OBJECT, files_changed=FLAG, details={"operation_id": TEXT}),
    "codex_diff": _success(("task_id", "turn_id", "diff", "files"), task_id=TEXT, turn_id=NULLABLE_TEXT,
        diff=TEXT, files=ARRAY, details={"diff_turn_id": NULLABLE_TEXT}),
    "codex_capabilities": _success(("native_methods", "compatibility", "os_process_check"),
        native_methods=OBJECT, compatibility=OBJECT, os_process_check=OBJECT),
    "codex_sessions": _success(variants=(("id", "status", "operation_id"), ("sessions", "nextCursor")),
        id=TEXT, status=TEXT, sessions=ARRAY, nextCursor=NULLABLE_TEXT, thread_id=NULLABLE_TEXT,
        details={**_TASK_FIELDS, "operation_id": TEXT}),
    "codex_models": _success(("data",), **_CURSOR),
    "codex_history": _success(("data",), **_CURSOR, details={"data": _array(object_schema(
        {"id": TEXT, "logical_turn_id": NULLABLE_TEXT, "truncated": FLAG, "truncated_fields": _array(TEXT)}))}),
    "codex_skills": _success(("data",), data=ARRAY),
    "codex_queue": _success(variants=_PAGE_OR_RECEIPT, **_CURSOR, details={**_TASK_FIELDS, "operation_id": TEXT}),
    "codex_terminals": _success(variants=_PAGE_OR_RECEIPT, **_CURSOR, details={"operation_id": TEXT}),
    "codex_goal": _success(goal=_NULLABLE_OBJECT, operation_id=TEXT),
    "codex_usage": _success(("rateLimits",), rateLimits=OBJECT, details={"rateLimitsByLimitId": _NULLABLE_OBJECT}),
}
SUCCESS_SCHEMAS = {name: expanded for name, (_, expanded) in _OUTPUTS.items()}


def output_schema(name, *, expanded=False):
    """Compile one standalone output schema for a tool or a detailed result check."""
    success = SUCCESS_SCHEMAS[name] if expanded else _OUTPUTS[name][0]
    error = ERROR_RESULT if expanded else {"type": "object", "required": ERROR_RESULT["required"]}
    failure = {"ok": {"const": False}, "error": error}
    if expanded and "native_execution" in success["properties"]:
        # A failed Tasks turn carries the same terminal projection as a
        # completed one. An ordinary bridge error may precede any execution.
        failure.update(success["properties"], native_error=_NULLABLE_OBJECT)
    return {"type": "object", "required": ["result_version", "ok"], "properties": {"result_version": {"const": RESULT_VERSION}},
            "anyOf": [{**success, "properties": {"ok": {"const": True}, **success["properties"]}},
                      {"properties": failure, "required": ["error"]}]}
