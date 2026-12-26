"""Decision guidance for the operation registry, independent of wire versions."""

from . import decisions
from .catalog_routes import ToolNames, available


# Resolve sibling names when building the effective profile. The schemas carry
# numeric constraints and selector rules. Examples and workflows travel with
# server instructions instead of being repeated on this one-frame surface.
_DESCRIPTIONS = {
    "status": "Broker health, sign-in, version, inbox or account limits. Task/family usage via {get}.",
    "projects": "List/register directories for {start}. No key.",
    "options": "Models, efforts and tiers. Access varies. Enabled project skills for {start}/{send}. Task input, collaboration and permissions. Children via {subagents}.",
    "start": "New persistent chat (default write). Continue via {send}.",
    "list": "Bridge tasks, newest first. Inspect via {get}.",
    "get": "Task state, usage and claims. Poll {events}. Output via {evidence}.",
    "events": "Wait or replay. Finish fragments then set after=cursor.",
    "send": "Continue, steer or ask parent to delegate. Check {subagents}. Answer via {respond}.",
    "resume": "Reconnect, reconcile intent and claims without replay. Check {history}.",
    "interrupt": "Request active turn stop. Verify via {events}.",
    "history": "Read saved native turns/items. Live via {events}.",
    "requests": "List pending IDs and kinds or read a proposal without prompting. Ask via {prompt_human}.",
    "respond": "Answer approvals/user_input via human or relay. Denials exempt.",
    "prompt_human": "Ask a human to review a request. It stays pending without forms. Read via {requests}.",
    "subagents": "Find children (refresh=true or cached refresh=false). Follow cursor=nextCursor until null. For can_accept_direct_input=false use {send} mode=delegate on parent.",
    "evidence": "Read turn results, captured artifacts or current Codex diff and reported files. No Git audit. Results check budget.",
    "plans": "Submitting a graph may start work immediately. Cancel blocks new steps and requests interrupts. One chat via {queue}.",
    "worktrees": "Git checkouts. Inspect may register/reconcile. Others need worktrees=true. Handoff saves patch. Cleanup removes checkout.",
    "settings": "Task settings. Pending approvals keep reviewer.",
    "fork": "Copy idle chat without work or goal.",
    "organize": "Rename a chat, archive or restore an idle family. Keeps history and IDs. Copy via {fork}. Permanent removal via {delete}.",
    "delete": "Permanently delete idle family. Audit stays. Hide via {organize} action=archive.",
    "compact": "Compact idle history. May use quota. Poll {events}.",
    "revert": "Remove logical root turn and all later history. Idle family only. Files and audit stay. Preserve via {fork}.",
    "queue": "Schedule prompts. Add may run now. Steer via {send}.",
    "review": "Run code review turn on idle task. Poll {events}. Approvals via {prompt_human}.",
    "terminals": "List/stop background processes.",
    "goal": "Active goals can continue work and use quota. Family caps via {settings}.",
    "import": "Take ownership of a stopped native root from {list}. May resume it. Returns a bridge task id.",
}

_SIBLINGS = {
    "send": ("queue", " Later via {queue}.", " Queueing needs full profile."),
    "prompt_human": ("review", " Code review via {review}.", " Code review needs full profile."),
    "list": ("import", " Find native project sessions without registering. Take ownership via {import}.",
             " Native discovery needs full profile."),
}


def describe(name, profile="full"):
    operation = name.removeprefix("codex_")
    text = _DESCRIPTIONS[operation]
    if operation in _SIBLINGS:
        sibling, direct, handoff = _SIBLINGS[operation]
        text += direct if available("codex_" + sibling, profile) else handoff
    return text.format_map(ToolNames(profile))


_COMMON = {
    "response.decision": "Approval or ask_parent. No authority",
    "task_ids[]": "{list} task id",
    "task_id": "{list} id",
    "operation_id": "New or exact retry",
    "pending_request_id": "Open {requests} id",
    "project_id": "{projects} id",
    "workdir": "Absolute project dir",
    "requests_cursor": "pending_requests_next_cursor",
    "requests_limit": "Inbox/page",
    "model": "{options} model id",
    "effort": "Reasoning level",
    "access": "Project sandbox",
    "approval_mode": "ask human or approve_for_me native",
    "collaboration_mode": "Plan first",
    "service_tier": "Model priority",
    "images": "Project-relative PNG/JPEG/WebP/GIF",
    "context_files": "Project-relative UTF-8 paths",
    "skills": "Exact {options} enabled_skills names",
    "output_schema": "Final answer JSON Schema",
    "expected_turn_id": "Active {get} turn_id",
    "name": "Display name",
}

_FIELDS = {
    "status": dict(view="Only health pages the inbox. No billing changes"),
    "projects": dict(action="select registers, create also makes directory", path="Absolute target", offset="Skip projects", limit="Projects/page"),
    "plans": dict(action="validate checks conflicts without running or saving", plan_id="From submit/list",
                  operation_id="submit/cancel only. New or exact retry",
                  offset="Skip plans", limit="Plans/page",
                  spec="after for dependencies. Serialize shared paths. Only start takes settings. "
                       "start/send need a nonempty prompt. send/review target start ancestor"),
    "worktrees": dict(action="Repeat plan to create", repo="Absolute Git root", name="Branch/folder",
                      project_id="Cleanup or replace repo/path", base="Local starting ref", plan_id="From plan for create",
                      path="Absolute checkout", task_id="Finished task id", keep_branch="Preserve on cleanup",
                      offset="Skip tasks/claims", limit="Tasks/claims/page"),
    "options": dict(kind="Skills need one task_id, project_id or workdir", cursor="Model nextCursor",
                    limit="Models/page", task_id="Required for capabilities",
                    force_reload="Refresh the project's skills"),
    "start": dict(prompt="First instruction"),
    "list": dict(source="Bridge tasks or native threads", view="Bridge detail/summary",
                 archived="Native archived only", cursor="Same scope next_cursor", limit="Rows/page"),
    "get": dict(view="Compact summary, recovery or permission receipts",
                subagents_offset="subagents_next_offset", subagents_limit="Children/page",
                claims_offset="workspace_claims_next_offset", claims_limit="Claims/page",
                offset="receipts_next_offset", limit="Receipts/page"),
    "evidence": dict(view="Latest diff, turn result, artifact bytes",
                     turn_id="Result turn, default current", result_id="Pin revision across pages",
                     artifact_id="From result.artifacts", offset="Next record or byte",
                     limit="Result records or artifact bytes"),
    "events": dict(view="Journal, headers or outcome", task_id="Omit for all", task_ids="Bridge id batch",
                   after="Journal cursor", wait_seconds="Long poll seconds", include_descendants="Track children",
                   event_seq="Keep fragment sequence", event_offset="next_event_offset",
                   cursors="Reuse outcome tokens per task", tasks_cursor="Global tasks_next_cursor",
                   limit="Events or outcomes/page"),
    "send": dict(prompt="Next instruction", mode="follow_up idle, steer active, delegate starts or steers",
                 expected_turn_id="If active, {get} turn_id",
                 contract="Delegate guidance only, no authority. "
                          f"Optional expiry in ttl_seconds ({decisions.TTL_MIN}–{decisions.TTL_MAX} seconds)"),
    "history": dict(kind="Turns for IDs and items_read", turn_id="Native id for items only",
                    cursor="Scoped nextCursor", limit="Turns or items/page"),
    "requests": dict(view="Inbox or passive details", task_id="Family or omit for all", cursor="Inbox next_cursor",
                     offset="Character next_offset", limit="Requests or detail characters/page"),
    "respond": dict(proposal_hash="Reviewed file hash. Human if redacted", response="ask_parent uses text"),
    "settings": dict(scope="Read, change this turn or set defaults", budget="Root family caps now. {{}} clears"),
    "subagents": dict(task_id="{list} parent", cursor="Same scope nextCursor", limit="Children/page",
                      refresh="May adopt/resume", archived="Archived only"),
    "fork": dict(last_turn_id="Through {history} id"),
    "organize": dict(action="Archive hides, restore shows", name="Display name for rename only"),
    "delete": dict(confirm_thread_id="Exact {get} thread_id"),
    "revert": dict(before_turn_id="{history} logical_turn_id inclusive", confirm_history_only="Confirm history removal"),
    "queue": dict(action="Attach on add/update", prompt="New or replacement", cursor="Queue nextCursor",
                  limit="Prompts/page", queued_id="Listed id, optional for start", ordered_ids="Listed IDs in new order"),
    "review": dict(target="Changes to inspect", branch="Comparison base", commit="Revision SHA", instructions="Custom focus"),
    "terminals": dict(action="terminate one, clean all", process_id="Listed process", cursor="Process nextCursor", limit="Processes/page"),
    "goal": dict(action="get reads, clear removes", user_requested="Explicit human request",
                 objective="Desired outcome", status="Pause or resume", token_budget="Native goal tokens"),
    "import": dict(thread_id="sessions[].thread_id", access="Match prior or default write",
                   approval_mode="Match reviewer or inherit", archived="Archived only",
                   confirm_stopped="Stopped in all other clients"),
}


def parameter(name, field, profile="full"):
    if name == "codex_list" and field == "source" and not available("codex_import", profile):
        return "Bridge tasks"
    specific = _FIELDS.get(name.removeprefix("codex_"), {})
    guidance = specific[field] if field in specific else _COMMON[field]
    return guidance.format_map(ToolNames(profile))
