"""Server instructions and human-review forms shared by the MCP adapters."""

import json

from . import forms
from .authority import command_approval_limitation
from .tools import RESULT_BUDGET, encoded_size
from .catalog_routes import ToolNames, available, example
from .operation_contracts import OPERATIONS
from .security import FULL_PROFILE_RESTART


def _instructions(profile):
    names = ToolNames(profile)

    def call(operation, selector=None, **fields):
        return example("codex_" + operation, selector, profile=profile, **fields)

    text = f"""{names["status"]} checks health and sign-in. Choose options via {names["models"]}.
Give {names["start"]} a {names["projects"]} id or existing absolute workdir. Use access="read" to inspect (default write).
Save id from {names["list"]} as task_id. thread_id is native. taskId polls one MCP execution.
Use a fresh operation_id for each keyed change. Reuse only with identical arguments.
On uncertain delivery inspect task and events before more work. Never replay blindly.
requires_new_operation_id means decide again before supplying a new key.

Check turn and claims with {call("get", "compact", task_id="T")}.
Page inbox, children and claims independently. Check truncated_fields.
Turn evidence via {call("get", "result", task_id="T", turn_id="U1")}.
Pin result_id and follow result.next_offset to null. Current files via {names["diff"]}.
Poll {call("events", "outcome", task_ids=["T"], wait_seconds=25)} to completion.
Reuse cursors unchanged per task and scope. Replay via {call("events", "default", task_id="T", after=40, wait_seconds=25)}.
Hold after and event_seq through next_event_offset until fragment_complete. Drain has_more.
After restart use {names["resume"]} and inspect {names["history"]} before more work.

Idle follow-up via {call("send", "follow_up", task_id="T", prompt="Add tests", operation_id="K1")}.
Only follow_up takes model, effort and output_schema.
Read active turn_id just before {names["interrupt"]} or {call("send", "steer", task_id="T", expected_turn_id="U1", prompt="Keep the API", operation_id="K2")}.
Acknowledgement isn't completion. {names["delegate"]} needs expected_turn_id if active and may use quota without spawning.
Respect can_accept_direct_input. Check {names["subagents"]}, family_status and child statuses. Parent events include child requests by default.

Find pending_request_id and kind in {names["requests"]}, {names["events"]} or {names["status"]}.
Answer parent_question (ask_parent) via {call("respond", pending_request_id="R", response={"text": "Use SQLite."})}.
Read without prompting via {call("review_request", "details", pending_request_id="R", offset=0)}.
Follow next_offset to null. Verify assembled text with detail_total_chars and detail_sha256.
Ask a human via {call("review_request", "prompt", pending_request_id="R")} without offset or server.py review REQUEST_ID.
Never infer approval from silence or timeout. Approvals and user_input need a human or configured approval_relay.
File acceptance must match the reviewed proposal_hash. Redacted files require a person.
approve_for_me uses the native sandbox reviewer. approval_relay governs bridge responses separately.
Forms and delegation contracts cannot grant authority.
"""
    if available("codex_queue", profile):
        plan = OPERATIONS["codex_plans"].choices["submit"].example["spec"]
        first, = plan["nodes"]
        review = {"id": "review", "action": "review", "after": [first["id"]], "target": {"node": first["id"]}}
        return text + f"""
Queue via {call("queue", "add", task_id="T", prompt="Write release notes", operation_id="K3")}.
Add may run immediately. Inspect queue, task and history before retrying. Queue start uses task settings.
{names["review"]} may consume quota. Read findings via {names["get"]}.
Submit only when ready to run. A dependent review uses
{call("plans", "submit", spec={**plan, "nodes": [first, review]})}.
Family budgets apply immediately and may overshoot. Goal changes require explicit user instruction.
Confirm all clients stopped before import. Only a verified never-started task uses its own id for {names["delete"]}.
{names["worktrees"]} never merges or pushes. {names["terminals"]} cannot send shell input.
"""
    return text + f"""
For unavailable work leave the requested operation pending. {FULL_PROFILE_RESTART} Refresh its cached tools.
"""


INSTRUCTIONS = _instructions("full")
CORE_INSTRUCTIONS = _instructions("core")


def instructions_for(profile):
    from .profiles import ToolProfile
    return CORE_INSTRUCTIONS if ToolProfile(profile) is ToolProfile.CORE else INSTRUCTIONS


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
