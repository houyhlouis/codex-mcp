"""Versioned tool outputs keyed by the stable operation family.

Each tool needs a self-contained schema. Keep the fields used for routing and
continuation on the wire. The expanded form additionally checks the detailed
projections without repeating them throughout tools/list. Both forms leave
room for native payloads and require the same top-level success variants.
"""

from . import approval_routes, plans
from .results import RESULT_VERSION


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


def _array(items):
    return {"type": "array", "items": items}


TEXT, FLAG, NUMBER, OBJECT, ARRAY = ({"type": t} for t in ("string", "boolean", "integer", "object", "array"))
NULLABLE_TEXT = {"type": ["string", "null"]}
NULLABLE_NUMBER = {"type": ["integer", "null"]}
_NULLABLE_OBJECT = {"type": ["object", "null"]}
_NULLABLE_FLAG = {"type": ["boolean", "null"]}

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
_RESPONSE = {"response_tool": {"const": "codex_respond"}, "response_template": {"anyOf": [
    {**object_schema({"pending_request_id": TEXT, **{k: {"const": v} for k, v in template.items()}},
                     ("pending_request_id", *template)), "additionalProperties": False}
    for template in approval_routes.TEMPLATES.values()]}}
_PENDING = object_schema({"id": TEXT, "kind": TEXT, "task_id": TEXT, "pending_request_id": TEXT,
    **_RESPONSE, "detail_tool": TEXT, "detail_arguments": OBJECT,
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
    "cursor": TEXT, "progress_message": TEXT, "result_ref": {**_NULLABLE_OBJECT, "properties": {"captured_result_id": TEXT, "available": FLAG}},
    "evidence_complete": {"type": ["boolean", "null"]}, "evidence_gaps_truncated": FLAG}, ("id", "status", "cursor"))
_NODE = object_schema({"id": TEXT, "task_id": NULLABLE_TEXT, "turn_id": NULLABLE_TEXT, "status": TEXT,
    "operation_id": NULLABLE_TEXT, "result_ref": _NULLABLE_OBJECT, "next_steps": _STEPS, **_INBOX})


def _variant(*required, **guards):
    return {"required": list(required), **({"properties": guards} if guards else {})}


def _success(required=(), *, variants=(), details=None, **fields):
    """Generate a discovery and a detailed schema with common presence checks."""
    compact = {}
    if required:
        compact["required"] = list(required)
    if variants:
        compact["anyOf"] = list(variants)
    expanded = {"type": "object", **compact, "properties": {**_TRUNCATION, **fields, **(details or {})}}
    return {**compact, "properties": fields}, expanded


def _plan_results():
    # The same node IDs address two different projections. Preview has
    # dependencies and intended controls. Live nodes retain their receipts.
    settings = {**plans.START_SETTINGS["properties"], **dict.fromkeys(
        ("model", "effort", "service_tier"), {**plans.SETTING_VALUE, **NULLABLE_TEXT})}
    node = {"id": TEXT, "action": TEXT, "after": _array(TEXT), "start_node": TEXT,
            "scope": object_schema({"project_id": TEXT, "workdir": TEXT}, ("project_id", "workdir")),
            "settings": object_schema(settings, settings)}
    conflict = {"code": TEXT, "nodes": _array(TEXT), "message": TEXT}
    compact, expanded = _success(("action",), action=TEXT, plan_id=TEXT, next_offset=NULLABLE_NUMBER,
        nodes=ARRAY, conflicts=ARRAY, next_steps=ARRAY, details={"done": FLAG, "operation_id": TEXT,
            "next_steps": _STEPS, "existing": FLAG, "max_parallel": NUMBER,
            "conflicts": _array(object_schema(conflict, conflict))})
    for schema in (compact, expanded):
        schema["if"] = {"properties": {"action": {"const": "validate"}}}
        schema["then"] = _variant("plan_id", "nodes", "max_parallel", "conflicts", "existing",
                                  operation_id=False, spec=False)
    expanded["then"]["properties"]["nodes"] = _array({**object_schema(node, node), "additionalProperties": False})
    expanded["else"] = {"properties": {"nodes": _array(_NODE)}}
    return compact, expanded


_HISTORY_ARGS = object_schema({"task_id": TEXT, "kind": {"const": "items"}, "turn_id": TEXT, "cursor": TEXT},
                              ("task_id", "kind", "turn_id"))
_HISTORY_LINK = {**_HISTORY_ARGS, "required": [*_HISTORY_ARGS["required"], "cursor"]}
_HISTORY_ROW = object_schema({
    **_TRUNCATION, "id": TEXT, "logical_turn_id": NULLABLE_TEXT, "turnId": TEXT, "rootTurnId": NULLABLE_TEXT,
    "item": OBJECT, "items": ARRAY, "outputDeferred": FLAG, "read": _HISTORY_LINK, "after": _HISTORY_LINK,
    "items_read": _HISTORY_ARGS, "limitation": TEXT, "sourceItemId": NULLABLE_TEXT, "record": OBJECT,
    "metadata": {**_NULLABLE_OBJECT, "properties": {"data": ARRAY, "next": _HISTORY_LINK, "complete": FLAG}},
    "images": _array(object_schema({"index": NUMBER, "deferred": FLAG, "read": _HISTORY_LINK}, ("index", "read"))),
    "format": {"enum": ["json", "base64"]}, "chunk": TEXT, "offset": NUMBER, "next_offset": NULLABLE_NUMBER,
    "offset_unit": {"enum": ["characters", "bytes"]}, "total_chars": NUMBER, "total_bytes": NUMBER,
    "sha256": TEXT, "mime_type": TEXT, "index": NUMBER})
_HISTORY_ROW.update({"if": {"required": ["chunk"]}, "then": {"required": [
    "id", "turnId", "format", "offset", "next_offset", "offset_unit", "total_bytes", "sha256"]}})


_CURSOR = {"data": ARRAY, "nextCursor": NULLABLE_TEXT}
_PAGE_OR_RECEIPT = (_variant("data"), _variant("operation_id"))
_TASK = _success(("id", "status", "thread_id", "turn_id", "operation_id"), id=TEXT, status=TEXT,
    details={**_TASK_FIELDS, **_INBOX, "operation_id": TEXT, "event_cursor": NUMBER,
        "reconciliation": _RECOVERY, "native_execution": _EXECUTION, "result_id": TEXT, "result_revision": NUMBER,
        "artifacts": _array(_ARTIFACT), "artifact_count": NUMBER, "artifacts_truncated": FLAG,
        "summary": TEXT, "summary_truncated": FLAG,
        "summary_artifact_id": TEXT, "next_steps": _STEPS})

_OUTPUTS = {
    **{name: _TASK for name in ("codex_start", "codex_send", "codex_resume", "codex_interrupt",
        "codex_delegate", "codex_fork", "codex_rename", "codex_archive", "codex_review", "codex_compact")},
    "codex_plans": _plan_results(),
    "codex_worktrees": _success(("action",), action=TEXT, plan_id=TEXT, next_offset=NULLABLE_NUMBER,
        details={"operation_id": TEXT}),
    "codex_status": _success(("codex_version", "state_schema_version", "pending_requests", "os_process_check",
                              "pending_requests_next_cursor"),
        codex_version=TEXT, state_schema_version=NUMBER, pending_requests=ARRAY, os_process_check=OBJECT,
        pending_requests_next_cursor=NULLABLE_TEXT,
        details={**_INBOX, "bridge_version": TEXT, "event_cursor": NUMBER,
                 "account_error": _NULLABLE_OBJECT, "signed_in": _NULLABLE_FLAG,
                 "authentication_type": NULLABLE_TEXT, "requires_openai_auth": _NULLABLE_FLAG}),
    "codex_projects": _success(variants=(_variant("projects"), _variant("id", "path")), projects=ARRAY, id=TEXT, path=TEXT,
        next_offset=NULLABLE_NUMBER, details={"project_id": TEXT}),
    "codex_list": _success(("tasks", "next_offset", "next_cursor"), tasks=ARRAY,
        next_offset=NULLABLE_NUMBER, next_cursor=NULLABLE_TEXT, details={"tasks": _array(TASK_RESULT)}),
    "codex_get": _success(("id", "status"), id=TEXT, status=TEXT, thread_id=NULLABLE_TEXT, turn_id=NULLABLE_TEXT,
        family_usage=OBJECT, budget=OBJECT, budget_stop=_NULLABLE_OBJECT, pending_requests_next_cursor=NULLABLE_TEXT,
        subagents_next_offset=NULLABLE_NUMBER, workspace_claims_next_offset=NULLABLE_NUMBER, receipts_next_offset=NULLABLE_NUMBER,
        event_cursor=NUMBER, truncated=FLAG, evidence_complete=FLAG,
        details={**_TASK_FIELDS, **_INBOX, "progress_message": TEXT, "result": _RESULT, "artifact": _ARTIFACT_PAGE, "reconciliation": _RECOVERY}),
    "codex_events": _success(("events", "cursor", "has_more", "pending_requests", "pending_requests_next_cursor"),
        events=ARRAY, cursor=NUMBER, has_more=FLAG, pending_requests=ARRAY, tasks_next_cursor=NULLABLE_TEXT,
        cursors={"type": "object", "additionalProperties": TEXT}, next_event_offset=NUMBER, event_seq=NULLABLE_NUMBER,
        pending_requests_next_cursor=NULLABLE_TEXT, outcomes=ARRAY, view={"enum": ["default", "compact", "outcome"]},
        details={**_INBOX, "tasks_next_offset": NULLABLE_NUMBER, "cursors_partial": FLAG, "outcomes": _array(_OUTCOME),
                 "turn_id": NULLABLE_TEXT, "task_status": TEXT, "progress_message": TEXT}),
    "codex_requests": _success(("requests", "next_cursor", "has_more", "total"),
        requests=_array(object_schema({"kind": TEXT, "id": TEXT, "task_id": TEXT, "pending_request_id": TEXT,
                                       "response_template": OBJECT, "review_warning": NULLABLE_TEXT},
                                       ("id", "kind", "task_id"))), next_cursor=NULLABLE_TEXT, has_more=FLAG,
        total=NUMBER, details={"requests": _array(_PENDING)}),
    "codex_respond": _success(("request_id", "status", "pending_request_id"), request_id=TEXT,
        status=TEXT, details={"pending_request_id": TEXT, "receipt": OBJECT}),
    "codex_review_request": _success(("pending_request_id",),
        variants=(_variant("id", "kind", "task_id"), _variant("status", "request"), _variant("request_id", "status")),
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
    "codex_sessions": _success(variants=(_variant("id", "status", "operation_id"), _variant("sessions", "nextCursor")),
        id=TEXT, status=TEXT, sessions=ARRAY, nextCursor=NULLABLE_TEXT, thread_id=NULLABLE_TEXT,
        details={**_TASK_FIELDS, "operation_id": TEXT}),
    "codex_models": _success(("data",), **_CURSOR),
    "codex_history": _success(("data",), **_CURSOR, details={"data": _array(_HISTORY_ROW),
        "source": {"enum": ["local", "turns", "items", "item", "image", "metadata"]}, "limitation": TEXT}),
    "codex_skills": _success(("data",), data=ARRAY),
    "codex_queue": _success(variants=_PAGE_OR_RECEIPT, **_CURSOR, details={**_TASK_FIELDS, "operation_id": TEXT}),
    "codex_terminals": _success(variants=_PAGE_OR_RECEIPT, **_CURSOR, details={"operation_id": TEXT}),
    "codex_goal": _success(goal=_NULLABLE_OBJECT, operation_id=TEXT),
    "codex_usage": _success(("rateLimits",), rateLimits=OBJECT,
        details={"rateLimitsByLimitId": _NULLABLE_OBJECT, "accountId": NULLABLE_TEXT,
                 "ordinaryUsageAllowed": _NULLABLE_FLAG, "rateLimitResetCredits": _NULLABLE_OBJECT}),
}
SUCCESS_SCHEMAS = {name: expanded for name, (_, expanded) in _OUTPUTS.items()}


_DETAILS = _success(("id", "kind", "task_id", "pending_request_id", "detail", "detail_offset",
                     "detail_total_chars", "detail_sha256", "next_offset", "detail_complete"),
    id=TEXT, kind=TEXT, task_id=TEXT, pending_request_id=TEXT, next_offset=NULLABLE_NUMBER, detail_complete=FLAG,
    details={"detail": TEXT, "detail_offset": NUMBER, "detail_total_chars": NUMBER, "detail_sha256": TEXT,
             **_RESPONSE, "review_warning": NULLABLE_TEXT, "details_truncated": FLAG})
_PROMPT = _success(("pending_request_id", "status"), variants=(_variant("request"), _variant("request_id")),
    status=TEXT, request_id=TEXT, request=OBJECT,
    details={"pending_request_id": TEXT, "request": _PENDING, "receipt": OBJECT})
_EVIDENCE = _success(("view",), variants=(
    _variant("task_id", "turn_id", "diff_turn_id", "diff", "files", "source",
             view={"const": "diff"}, result=False, artifact=False),
    _variant("id", "status", "result", view={"const": "result"}, diff=False, artifact=False),
    _variant("id", "status", "artifact", view={"const": "artifact"}, diff=False, result=False)),
    **_OUTPUTS["codex_diff"][0]["properties"], id=TEXT, status=TEXT, diff_turn_id=NULLABLE_TEXT, source=TEXT,
    result=object_schema({"result_id": TEXT, "turn_id": TEXT, "task_id": TEXT, "next_offset": NULLABLE_NUMBER,
                          "evidence_completeness": _RESULT["properties"]["evidence_completeness"]},
                          _RESULT["required"]),
    artifact=object_schema({"artifact_id": TEXT, "turn_id": TEXT, "task_id": TEXT, "next_offset": NULLABLE_NUMBER},
                           _ARTIFACT_PAGE["required"]),
    details={"result": _RESULT, "artifact": _ARTIFACT_PAGE, "family_usage": OBJECT, "budget_stop": _NULLABLE_OBJECT})
_BRIDGE = _success(("source", "tasks", "next_cursor"), source={"const": "bridge"}, tasks=ARRAY,
                   next_cursor=NULLABLE_TEXT, details={"tasks": _array(TASK_RESULT)})
_LIST = _success(("source", "next_cursor"), variants=(
    _variant("tasks", source={"const": "bridge"}, sessions=False),
    _variant("sessions", source={"const": "native"}, tasks=False)),
    tasks=ARRAY, sessions=_array(object_schema({"id": TEXT, "thread_id": TEXT}, ("id", "thread_id"))),
    next_cursor=NULLABLE_TEXT, details={"tasks": _array(TASK_RESULT)})
_IMPORT = _success(("id", "status", "thread_id", "operation_id"), id=TEXT, status=TEXT, thread_id=TEXT,
                   details={**_TASK_FIELDS, "thread_id": TEXT, "operation_id": TEXT, "already_registered": FLAG})
_CHILDREN = _success(("subagents", "nextCursor", "next_steps", "discovery_complete"),
    subagents=ARRAY, nextCursor=NULLABLE_TEXT, next_steps=ARRAY,
    details={"next_steps": _STEPS, "subagents": _array(TASK_RESULT), "discovery_complete": FLAG})
_OPTIONS = _success(("kind",), variants=(
    _variant("data", kind={"const": "models"}, enabled_skills=False, scope=False, force_reload=False, native_methods=False),
    _variant("data", "scope", "enabled_skills", "force_reload", kind={"const": "skills"}, native_methods=False,
             nextCursor=False),
    _variant("native_methods", "compatibility", "os_process_check", "can_accept_direct_input", "permission_profiles",
             kind={"const": "capabilities"}, data=False, enabled_skills=False)),
    data=ARRAY, nextCursor=NULLABLE_TEXT, enabled_skills={**_array({**TEXT, "minLength": 1}), "uniqueItems": True},
    scope=OBJECT, force_reload=FLAG, native_methods=OBJECT, compatibility=OBJECT, os_process_check=OBJECT,
    can_accept_direct_input=_NULLABLE_FLAG, permission_profiles=OBJECT,
    details={"scope": object_schema({"workdir": TEXT, "project_id": TEXT, "task_id": TEXT}, ("workdir",)),
             "data": _array(OBJECT), "approval_modes": _array(TEXT), "access": _array(TEXT),
             "collaboration_modes": OBJECT, "unavailable_optional_methods": _array(TEXT)})
_PUBLIC = {"codex_prompt_human": _PROMPT, "codex_evidence": _EVIDENCE, "codex_import": _IMPORT, "codex_organize": _TASK,
           "codex_list": _LIST, "codex_subagents": _CHILDREN, "codex_options": _OPTIONS}


# A page owner may continue one of its embedded streams through a different
# public reader. Discovery requires an array of objects with all three keys.
# Before emission, continuations.present checks the whole nonempty list with
# the expanded contract, including types, target, units, selector and inputs.
_LINK_FIELDS = ["tool", "arguments", "unit"]
_NEXT = _array({"type": "object", "required": _LINK_FIELDS})
_READS = {
    "codex_projects": (("records", "list", "offset"),),
    "codex_worktrees": (("records", "inspect", "offset"),),
    "codex_plans": (("records", "list", "offset"),),
    "codex_status": (("cursor", "health", "requests_cursor"),),
    "codex_options": (("cursor", "models", "cursor"),),
    "codex_list": (("cursor", "bridge", "cursor"), ("cursor", "native", "cursor")),
    "codex_get": (("records", "permissions", "offset"), ("records", "default", "subagents_offset", "claims_offset"),
                  ("records", "compact", "subagents_offset", "claims_offset")),
    "codex_events": (("sequence", "default", "after"), ("sequence", "compact", "after"),
                     ("characters", "default", "after", "event_seq", "event_offset"), ("outcome", "outcome")),
    "codex_history": (("cursor", "items", "cursor"), ("cursor", "turns", "cursor")),
    "codex_requests": (("cursor", "list", "cursor"), ("characters", "details", "offset")),
    "codex_subagents": (("cursor", False, "cursor"), ("cursor", True, "cursor")),
    "codex_evidence": (("records", "result", "offset", "turn_id", "result_id"), ("bytes", "artifact", "offset")),
    "codex_queue": (("cursor", "list", "cursor"),),
    "codex_terminals": (("cursor", "list", "cursor"),),
}


def _next_reads(name, profile, snapshot):
    from .profiles import ToolProfile

    targets = {}
    if name in _READS:
        targets[name] = _READS[name]
    if snapshot:
        targets.setdefault("codex_get", _READS["codex_get"][1:])
    if snapshot or name in ("codex_get", "codex_plans"):
        targets.setdefault("codex_requests", _READS["codex_requests"][:1])
    if not targets:
        return None
    choices = []
    for tool, variants in targets.items():
        op = ToolProfile(profile).operations[tool]
        schema = op.input_schema()
        for unit, selector, *required in variants:
            if selector not in op.choices:
                continue
            args = {**schema, "required": list(dict.fromkeys([*schema.get("required", []), op.field, *required])),
                    "properties": {**schema["properties"], op.field: {"const": selector}}}
            if unit == "sequence":
                args["properties"].update(event_seq=False, event_offset=False)
            choices.append({"properties": {"tool": {"const": tool}, "arguments": args, "unit": {"const": unit}}})
    return {**_array({"type": "object", "required": _LINK_FIELDS, "maxProperties": 3, "anyOf": choices}),
            "minItems": 1}


def output_schema(name, *, expanded=False, profile="full"):
    """Compile one standalone output schema for a tool or a detailed result check."""
    def contract(operation):
        return SUCCESS_SCHEMAS[operation] if expanded else _OUTPUTS[operation][0]

    success = _PUBLIC[name][expanded] if name in _PUBLIC else contract(name)
    if name == "codex_list" and profile == "core":
        # Exclude mixed pages without advertising a native result variant.
        success = {**_BRIDGE[expanded], "not": {"required": ["sessions"]}}
    if name in ("codex_status", "codex_requests"):
        # Keep each branch's original required fields. A passive proposal
        # cannot satisfy the prompt contract or depend on a live form.
        other = contract("codex_usage") if name == "codex_status" else _DETAILS[expanded]
        success = {"anyOf": [{"required": success["required"]}, {"required": other["required"]}],
                   "properties": {**success["properties"], **other["properties"]}}
    links = (_next_reads(name, profile, "native_execution" in success["properties"] or name in (
        "codex_settings", "codex_queue", "codex_import")) if expanded else _NEXT if name in _READS else None)
    if expanded:
        success = {**success, "properties": {**success["properties"], "next_reads": links or False,
                                             "continuation_warning": TEXT}}
    elif links is not None:
        success = {**success, "properties": {**success["properties"], "next_reads": links}}
    error = ERROR_RESULT if expanded else {"type": "object", "required": ERROR_RESULT["required"]}
    failure = {"ok": {"const": False}, "error": error}
    if expanded and "native_execution" in success["properties"]:
        # A failed Tasks turn carries the same terminal projection as a
        # completed one. An ordinary bridge error may precede any execution.
        failure.update(success["properties"], native_error=_NULLABLE_OBJECT)
    if expanded:
        failure["next_reads"] = False
    return {"type": "object", "required": ["result_version", "ok"], "properties": {"result_version": {"const": RESULT_VERSION}},
            "anyOf": [{**success, "properties": {"ok": {"const": True}, **success["properties"]}},
                      {"properties": failure, "required": ["error"]}]}
