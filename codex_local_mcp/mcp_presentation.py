"""Server instructions and human-review forms shared by the MCP adapters."""

import json

from .security import BridgeError
from .tools import RESULT_BUDGET, encoded_size

INSTRUCTIONS = """Use codex_status for broker health and sign-in. Find registered task ids with codex_list.
Use codex_projects to select or create an absolute directory without a key. Give codex_start
its project_id or an existing absolute workdir. Access defaults to write. For inspection
use access="read". Choose supported options with codex_models.
Save the task id. For controls that take a retry key, give each new operation a fresh
operation_id (alias request_id). Reuse the same key and arguments for an identical retry.
For pending requests, request_id means pending_request_id. If you give both names, they must match.
If uncertain, inspect the task and events before deciding what remains. Never replay blindly.

For current state and workspace claims use codex_get {"task_id":"T","view":"compact"}.
For turn evidence use codex_get {"task_id":"T","view":"result","turn_id":"U1"}. On later
pages pass result.result_id as result_id and result.next_offset as offset until it is null.
Poll codex_events {"view":"outcome","task_ids":["T"],"wait_seconds":25}
until the turn completes. Pass the returned cursors unchanged on the next outcome poll.
For detailed replay, save the journal cursor and use it as after on reconnect, for example
codex_events {"task_id":"T","after":40,"wait_seconds":25}. Drain has_more. After a backend
restart use codex_resume, then inspect the native transcript with codex_history before sending work.

Continue an idle task with codex_send {"task_id":"T","mode":"follow_up","prompt":"Add tests","operation_id":"K1"}.
To change active work, read its turn_id, then use codex_send {"task_id":"T","mode":"steer","expected_turn_id":"U1","prompt":"Keep the API","operation_id":"K2"}.
To queue later work use codex_queue {"task_id":"T","action":"add","prompt":"Write release notes","operation_id":"K3"}.
A queued instruction may run immediately. Inspect the queue, task and history before editing
or retrying. Queue updates and deletions take queued_id from the listed item's id. For reorder,
pass a nonempty ordered_ids list of distinct ids.
codex_delegate starts a parent turn or steers it with expected_turn_id. Codex decides whether
to spawn children. Find them with codex_subagents. Respect can_accept_direct_input.
Parent event polling includes child progress and requests by default. Check family_status
and child statuses before treating delegated work as done.

Find the exact pending_request_id and kind in codex_requests. For ask_parent guidance use
codex_respond {"pending_request_id":"R","response":{"text":"Use SQLite."}}. Ordinary user_input
and approvals require a human or configured approval_relay. Read without prompting using
codex_review_request {"pending_request_id":"R","mode":"details"}. Follow next_offset to null.
For a human decision use codex_review_request {"pending_request_id":"R","mode":"prompt"}
without offset or use the local review command.
Never interpret silence as approval. File acceptance must match the reviewed proposal_hash.
A person must review redacted file proposals. Native approval_mode="approve_for_me" uses
Codex's reviewer within the sandbox. approval_relay separately governs bridge responses.
codex_review starts a code review turn on an idle task. Poll codex_events for completion.
"""


def review_notice(req):
    lines = ["Codex requests human review. Nothing is approved by default.",
        "content_redacted: " + json.dumps(bool(req.get("content_redacted"))),
        "redaction_count: " + str(req.get("redaction_count", 0))]
    if req.get("review_warning"):
        lines.append(req["review_warning"])
    return "\n".join(lines)


def review_form(req):
    """One form policy for legacy UI, modern MRTR and task input."""
    if any(q.get("isSecret") for q in req["params"].get("questions", [])):
        return None, None, "Secret answers require Codex's native authentication or the provider's browser flow"
    schema, convert = review_schema(req)
    message = review_notice(req) + "\n" + json.dumps(req, ensure_ascii=False)
    if encoded_size({"message": message, "requestedSchema": schema}) > RESULT_BUDGET:
        return None, None, "Complete proposal exceeds the human UI budget; acceptance is disabled. Use the local review command."
    return {"mode": "form", "message": message, "requestedSchema": schema}, convert, None


def review_schema(req):
    kind, params = req["kind"], req["params"]
    if kind == "user_input":
        properties = {q["id"]: {"type": "string", "title": q.get("header") or q["id"],
                      "description": q.get("question", "") + "\n" + json.dumps(q.get("options") or [])}
                      for q in params["questions"]}
        return {"type": "object", "properties": properties, "required": list(properties)}, lambda c: {
            "answers": {key: {"answers": [value]} for key, value in c.items()}}
    if kind == "parent_question":
        return {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, lambda c: c
    if kind == "elicitation" and params.get("mode") in ("form", "openai/form"):
        schema = params["requestedSchema"]
        if any(any(word in key.lower() for word in ("password", "secret", "token", "api_key")) for key in schema.get("properties", {})):
            raise BridgeError("Sensitive form requires direct local review in Codex", code='invalid_response')
        return schema, lambda c: {"action": "accept", "content": c}
    choices = ["decline", "cancel", "accept"]
    if kind in ("command_approval", "file_approval") and params.get("availableDecisions") is not None:
        choices = [x for x in choices if x in params["availableDecisions"]]
    schema = {"type": "object", "properties": {"decision": {"type": "string", "enum": choices,
        "description": "accept grants this request once; decline denies it; cancel cancels it"}}, "required": ["decision"]}

    def convert(content):
        decision = content["decision"]
        if kind == "permissions":
            return {"permissions": params["permissions"] if decision == "accept" else {}, "scope": "turn"}
        if kind == "elicitation":
            return {"action": decision, "content": None}
        return {"decision": decision}
    return schema, convert


CORE_INSTRUCTIONS = """Use codex_status for bridge health. Choose a project via codex_projects without a key.
Check options via codex_models before codex_start. Save the task id
and event cursor. Find tasks with codex_list and inspect one with codex_get.
Poll codex_events (wait_seconds up to 25) until the turn finishes. Use codex_diff
for the current turn's file changes. On reconnect, replay from the saved cursor.
After a backend restart, use codex_resume and inspect codex_history before sending more work.
Use codex_send for follow-up or steering and codex_interrupt to interrupt an
active turn. Use a fresh operation_id (alias request_id) per keyed operation.
Reuse request_id only for identical retries with the same arguments.
For pending requests, request_id means pending_request_id. If you give both names, they must match.
List pending requests with codex_requests. Answer ask_parent with codex_respond. For codex_review_request use
mode=details to read or mode=prompt without offset to ask a human. Local review is also available.
Never infer approval from silence or timeout.
Relay a human approval with codex_respond only when approval_relay is configured.
With approval_mode=approve_for_me, Codex uses its native reviewer.
Use codex_delegate on a parent and codex_subagents to discover its children.
Respect can_accept_direct_input. Check family_status and child statuses before
treating delegated work as done.
For codex_capabilities, codex_skills, codex_usage, codex_settings, codex_queue,
codex_review, codex_terminals, codex_goal, codex_sessions, codex_plans,
codex_worktrees, codex_fork, codex_rename, codex_archive, codex_delete,
codex_compact or codex_revert, restart the MCP server with --tool-profile full
(or without --tool-profile), reconnect the client and refresh its cached tools.
Leave the requested operation pending until the full profile is available.
"""


def instructions_for(profile):
    from .profiles import ToolProfile
    return CORE_INSTRUCTIONS if ToolProfile(profile) is ToolProfile.CORE else INSTRUCTIONS
