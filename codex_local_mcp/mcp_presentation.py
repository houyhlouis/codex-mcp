"""Server instructions and human-review forms shared by the MCP adapters."""

import json

from . import forms
from .authority import command_approval_limitation
from .tools import RESULT_BUDGET, encoded_size
from .catalog_routes import ToolNames, available, example
from .security import FULL_PROFILE_RESTART


def _instructions(profile):
    names = ToolNames(profile)

    def call(operation, selector=None, **fields):
        return example("codex_" + operation, selector, profile=profile, **fields)

    text = f"""{names["status"]} reports sign-in and compatibility. Account limits via {call("status", "limits")}.
Models, efforts, tiers and defaults via {call("options", "models")}. Follow nextCursor. Visibility does not guarantee access.
Before starting, check {call("options", "skills", project_id="P")}. Use exact enabled_skills names.
Check direct input, collaboration and permissions via {call("options", "capabilities", task_id="T")}.
{names["start"]} needs a {names["projects"]} id or existing absolute workdir. Use access="read" to inspect (default write).
Save {names["list"]} tasks[].id as task_id. Follow next_cursor unchanged with the same source and filters until null.
thread_id is native. taskId polls one MCP execution.
Where supported, currentAccountOnly filters native listings without proving identity. Restart scans after account changes.
Use a fresh operation_id for each keyed change. Reuse only with identical arguments.
If delivery is uncertain, check task and events. Never replay blindly.
requires_new_operation_id needs a fresh decision and key.

Check workspace claims via {call("get", "compact", task_id="T")}. Page inbox, children and claims separately.
Check truncated_fields. Current diff and reported files via {call("evidence", "diff", task_id="T")}.
Agent claims, observed commands and gaps via {call("evidence", "result", task_id="T", turn_id="U1")}.
Keep result_id and the original turn_id to pin an immutable revision. Follow result.next_offset in records to null.
{call("evidence", "artifact", task_id="T", artifact_id="A1")} uses artifact.next_offset in bytes. Decode each base64 page separately.
Poll {call("events", "outcome", task_ids=["T"], wait_seconds=25)}. Verify turn_status.
Transient progress_message and acknowledgements prove neither completion nor approval.
Reuse cursors unchanged per task and scope. Global scans use tasks_cursor=tasks_next_cursor.
Replay via {call("events", "default", task_id="T", after=40, wait_seconds=25)}.
Hold after and event_seq through next_event_offset until fragment_complete. Drain has_more.
After restart use {names["resume"]} and inspect {names["history"]} before more work.

Read {call("history", "turns", task_id="T")}. For items use the native id as turn_id.
Pass returned items_read (also for null metadata), metadata.next, read (deferred output), after (past this item) or images[].read unchanged as {names["history"]} arguments.
Set cursor=nextCursor unchanged until null, keeping task_id, kind and turn_id. On expiry restart without cursor.
Join JSON chunks before parsing. Decode image chunks before joining. Verify sha256. Check for omissions and redactions.

When idle use {call("send", "follow_up", task_id="T", prompt="Add tests", operation_id="K1")}.
Only follow_up takes model, effort and output_schema.
Read active turn_id just before {names["interrupt"]} or {call("send", "steer", task_id="T", expected_turn_id="U1", prompt="Keep the API", operation_id="K2")}.
Ask an idle parent with optional guidance via {call("send", "delegate", task_id="T", prompt="Delegate test triage", operation_id="K4", contract={"version": 1, "id": "triage", "ttl_seconds": 600})}.
Add expected_turn_id for active parents. Delegation may use quota without spawning a child.
Respect can_accept_direct_input. Check {names["subagents"]}, family_status and child statuses.
Parent events include child requests by default.

Find pending_request_id and kind in {names["requests"]}, {names["events"]} or {names["status"]}.
Answer parent_question (ask_parent) via {call("respond", pending_request_id="R", response={"text": "Use SQLite."})}.
Read without prompting via {call("requests", "details", pending_request_id="R", offset=0)}.
Follow next_offset to null. Verify assembled text with detail_total_chars and detail_sha256.
Ask a human via {call("prompt_human", pending_request_id="R")} or server.py review REQUEST_ID.
Never infer approval from silence or timeout. Approvals and user_input need a human or configured approval_relay.
File acceptance must match the reviewed proposal_hash. Redacted files require a person.
approve_for_me uses the native sandbox reviewer. approval_relay governs bridge responses separately.
Forms and delegation contracts cannot grant authority.
"""
    if available("codex_queue", profile):
        return text + f"""
Queue via {call("queue", "add", task_id="T", prompt="Write release notes", operation_id="K3")}.
Add may run now. Check queue, task and history before retrying. Queue start uses task settings.
{names["review"]} may use quota. Findings via {names["evidence"]} view=result.
Preview without running, saving or granting access via {call("plans", "validate")}.
Check scope, settings and conflicts. If existing, inspect by plan_id.
Submit the same spec only when ready, with a fresh operation_id. Submit rechecks and may start paid work immediately.
Only {names["plans"]} inspect may show nodes[].pending_requests[].handoff_from for ask_parent. Review each listed node's pinned result_ref.
Share only approved same-project excerpts via {names["respond"]}. Handoffs grant no access or approval.
Family budgets apply immediately and may overshoot. Goal changes require explicit user instruction.
Find native threads without registering via {call("list", "native", project_id="P")}.
After all clients stop, use sessions[].thread_id with {call("import", project_id="P", thread_id="N", operation_id="K5", access="read", approval_mode="ask")}.
Use {names["organize"]} action=rename with name or action=archive to hide an idle family.
Restore via {call("organize", "restore", task_id="T", operation_id="K6")}. All three keep history and IDs.
For {names["revert"]} confirm logical_turn_id as the inclusive before_turn_id.
Only a verified never-started task uses its own id for {names["delete"]}.
{names["worktrees"]} never merges or pushes. {names["terminals"]} cannot send shell input.
"""
    return text + f"""
For unavailable work leave the requested operation pending. {FULL_PROFILE_RESTART} Refresh its cached tools.
"""


INSTRUCTIONS = _instructions("full")
CORE_INSTRUCTIONS = _instructions("core")


def instructions_for(profile):
    from .profiles import ToolProfile
    profile = ToolProfile(profile)
    if profile.legacy:
        from . import legacy_catalog
        return legacy_catalog.instructions_for(profile)
    return CORE_INSTRUCTIONS if profile is ToolProfile.CORE else INSTRUCTIONS


def review_notice(req):
    lines = ["Codex requests human review. Nothing is approved by default.",
        "content_redacted: " + json.dumps(bool(req.get("content_redacted"))),
        "redaction_count: " + str(req.get("redaction_count", 0))]
    if req.get("review_warning"):
        lines.append(req["review_warning"])
    return "\n".join(lines)


def review_form(req):
    """One form policy for legacy UI, modern MRTR and task input."""
    if reason := forms.limitation(req):
        return None, None, reason
    schema, convert = _review_schema(req)
    message = review_notice(req) + "\n" + json.dumps(req, ensure_ascii=False)
    if encoded_size({"message": message, "requestedSchema": schema}) > RESULT_BUDGET:
        return None, None, "Complete proposal exceeds the human UI budget; acceptance is disabled. Use the local review command."
    return {"mode": "form", "message": message, "requestedSchema": schema}, convert, None


def review_schema(req):
    forms.require_supported(req)
    return _review_schema(req)


def _review_schema(req):
    kind, params = req["kind"], req["params"]
    if kind == "user_input":
        properties = {q["id"]: {"type": "string", "title": q.get("header") or q["id"],
                      "description": q.get("question", "") + "\n" + json.dumps(q.get("options") or [])}
                      for q in params["questions"]}
        return {"type": "object", "properties": properties, "required": list(properties)}, lambda c: {
            "answers": {key: {"answers": [value]} for key, value in c.items()}}
    if kind == "parent_question":
        return {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, lambda c: c
    if kind == "elicitation":
        return params["requestedSchema"], lambda c: {"action": "accept", "content": c}
    choices = ["decline", "cancel", "accept"]
    if kind == "command_approval" and command_approval_limitation(params):
        choices.remove("accept")
    if kind in ("command_approval", "file_approval") and params.get("availableDecisions") is not None:
        choices = [x for x in choices if x in params["availableDecisions"]]
    schema = {"type": "object", "properties": {"decision": {"type": "string", "enum": choices,
        "description": "accept grants this request once; decline denies it; cancel cancels it"}}, "required": ["decision"]}

    def convert(content):
        decision = content["decision"]
        if kind == "permissions":
            return {"permissions": params["permissions"] if decision == "accept" else {}, "scope": "turn"}
        return {"decision": decision}
    return schema, convert
