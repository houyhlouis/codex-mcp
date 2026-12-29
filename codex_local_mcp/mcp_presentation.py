"""Server instructions and human-review forms shared by the MCP adapters."""

import json

from . import forms
from .authority import command_approval_limitation, destination_notice
from .tools import RESULT_BUDGET, encoded_size
from .catalog_routes import ToolNames, available, example
from .security import FULL_PROFILE_RESTART


def _instructions(profile):
    names = ToolNames(profile)

    def call(operation, selector=None, **fields):
        return example("codex_" + operation, selector, profile=profile, **fields)

    text = f"""Check {names["status"]}, {names["options"]} and {names["projects"]}. Use access="read" to inspect.
{call("start", project_id="P", prompt="Inspect", operation_id="K", access="read", approval_mode="ask")}
Use bridge id or {names["list"]} tasks[].id as task_id. thread_id is native. taskId polls one MCP execution.
Use --task-mode acknowledgment when you must answer ask_parent yourself.
Use a fresh operation_id for each keyed change. Reuse only with identical arguments.
If uncertain check {names["get"]} and {names["events"]}. Never replay blindly.
After restart use {names["resume"]} and inspect {names["history"]} before more work.

{call("events", "outcome", task_ids=["T"], wait_seconds=25)}
Reuse cursors unchanged per task and scope. Verify turn_status before claiming completion.
{call("events", "default", task_id="T", after=40, wait_seconds=25)}
Hold after and event_seq through next_event_offset until fragment_complete. Drain has_more.
{call("evidence", "result", task_id="T", turn_id="U1")}
Pin result_id and turn_id. Follow next_reads. Check for gaps.

Check turn_id before {names["interrupt"]} or steering.
{call("send", "steer", task_id="T", expected_turn_id="U1", prompt="Keep API", operation_id="K2")}
For an idle parent use {call("send", "delegate", task_id="T", prompt="Delegate tests", operation_id="K4", contract={"version": 1, "id": "triage", "ttl_seconds": 600})}
Verify via {names["subagents"]}.

{call("requests", "details", pending_request_id="R", offset=0)}
Read to null next_offset. Verify detail_total_chars and detail_sha256.
{call("prompt_human", pending_request_id="R")} or server.py review REQUEST_ID.
Never infer approval from silence. Redacted files require a person.
approve_for_me is native. Only a human or configured approval_relay can grant.
Answer parent_question (ask_parent) via {call("respond", pending_request_id="Q", response={"text": "Use SQLite."})}
"""
    if available("codex_queue", profile):
        return text + f"""
{names["queue"]} start uses task settings. Check history before retrying.
Preview and resolve conflicts before submission.
{call("plans", "validate")}
For handoff_from in plan inspect, share only approved same-project excerpts. Handoffs grant no authority.
{call("list", "native", project_id="P")}
Restart scans after account changes. Verify all clients stopped before {names["import"]}.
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
    destination = destination_notice(req)
    if destination and destination not in (req.get("review_warning") or ""):
        lines.append(destination)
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
    description = "accept grants this request once; decline denies it; cancel cancels it"
    if destination := destination_notice(req):
        description = destination + (" Decline or cancel grants nothing." if "accept" in choices
                                     else " Acceptance is unavailable.")
    schema = {"type": "object", "properties": {"decision": {"type": "string", "enum": choices,
        "description": description}}, "required": ["decision"]}

    def convert(content):
        decision = content["decision"]
        if kind == "permissions":
            return {"permissions": params["permissions"] if decision == "accept" else {}, "scope": "turn"}
        return {"decision": decision}
    return schema, convert
