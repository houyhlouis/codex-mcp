"""Decision guidance for the operation registry, independent of wire versions."""

from .catalog_routes import ToolNames, available


# Resolve sibling names when building the effective profile. The schemas carry
# numeric constraints and selector rules. Examples and workflows travel with
# server instructions instead of being repeated on this one-frame surface.
_DESCRIPTIONS = {
    "status": "Broker health, sign-in, version and inbox. Task via {get}.",
    "projects": "List/register directories for {start}. No key.",
    "models": "Models and efforts for {start}. Access varies.",
    "start": "Start persistent chat (default write). Continue via {send}.",
    "list": "Find bridge tasks newest first. Inspect via {get}.",
    "get": "Inspect task state, usage and claims. Turn results check budget. Poll {events}.",
    "events": "Wait or replay. Finish fragments then set after=cursor.",
    "send": "Continue or steer. Answer via {respond}.",
    "resume": "Reconnect and reconcile intent and claims without replay. Check {history}.",
    "interrupt": "Request active turn stop. Verify via {events}.",
    "history": "Read saved native turns/items. Live via {events}.",
    "requests": "List pending IDs and kinds. Inspect via {review_request}.",
    "respond": "Answer approvals/user_input via human or relay. Denials exempt.",
    "review_request": "Read proposal or ask human. Omit mode and offset to prompt. Stays pending without forms.",
    "subagents": "Find children (refresh=true or cached refresh=false). Follow cursor=nextCursor until null. For can_accept_direct_input=false use {delegate} on parent.",
    "delegate": "Ask parent to delegate. Starts or steers. Check {subagents}.",
    "diff": "Read current turn diff and files. Past via {get}.",
    "plans": "Submitting graph may start work immediately. Cancel blocks starts and requests interrupts. One chat via {queue}.",
    "worktrees": "Git checkouts. Inspect may register/reconcile. Others need worktrees=true. Handoff saves patch. Cleanup removes checkout.",
    "capabilities": "Task input, collaboration and permissions. Children via {subagents}.",
    "settings": "Task settings. Pending approvals keep reviewer.",
    "fork": "Copy idle chat without work or goal.",
    "rename": "Rename chat. IDs stay. Copy via {fork}.",
    "archive": "Hide idle family. Keeps history unlike {delete}.",
    "delete": "Permanently delete idle family. Audit stays. Hide via {archive}.",
    "compact": "Compact idle history. May use quota. Poll {events}.",
    "revert": "Remove logical root turn and all later history. Idle family only. Files and audit stay. Preserve via {fork}.",
    "queue": "Schedule prompts. Add may run now. Steer via {send}.",
    "review": "Start code review turn on idle task. Poll {events}. Approvals via {review_request}.",
    "terminals": "List/stop background processes.",
    "goal": "Active goals can continue work and use quota. Family caps via {settings}.",
    "skills": "List project skills for {start}/{send}. Needs existing task.",
    "usage": "Account limits. Task usage via {get}.",
    "sessions": "Native CLI sessions beyond {list}. Import claims stopped root.",
}

_SIBLINGS = {
    "send": ("queue", " Later via {queue}.", " Queueing needs full profile."),
    "review_request": ("review", " Code review via {review}.", " Code review needs full profile."),
    "list": ("sessions", " Native via {sessions}.", " Native discovery needs full profile."),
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
    "task_ids[]": "{list} id",
    "task_id": "{list} id",
    "operation_id": "Fresh or exact retry",
    "pending_request_id": "Open {requests} id",
    "project_id": "{projects} id",
    "workdir": "Absolute project dir",
    "requests_cursor": "pending_requests_next_cursor",
    "requests_limit": "Inbox/page",
    "model": "{models} id",
    "effort": "Reasoning level",
    "access": "Project sandbox",
    "approval_mode": "ask human or approve_for_me native",
    "collaboration_mode": "Plan before work",
    "service_tier": "Model priority",
    "images": "Project-relative PNG/JPEG/WebP/GIF",
    "context_files": "Project-relative UTF-8 paths",
    "skills": "Enabled {skills} names",
    "output_schema": "Final answer JSON Schema",
    "expected_turn_id": "Active {get} turn_id",
    "name": "Display name",
}

_FIELDS = {
    "projects": dict(action="select registers, create also makes directory", path="Absolute target", offset="Skip projects", limit="Projects/page"),
    "plans": dict(action="Inspect blockers first", plan_id="From submit/list", offset="Skip plans", limit="Plans/page",
                  spec="after for dependencies. Serialize shared paths. send/review target start ancestor"),
    "worktrees": dict(action="Repeat plan to create", repo="Absolute Git root", name="Branch/folder",
                      project_id="Cleanup or replace repo/path", base="Local starting ref", plan_id="From plan for create",
                      path="Absolute checkout", task_id="Finished task id", keep_branch="Preserve on cleanup",
                      offset="Skip tasks/claims", limit="Tasks/claims per page"),
    "models": dict(cursor="Model nextCursor", limit="Models/page"),
    "start": dict(prompt="First instruction"),
    "list": dict(view="Detail or summary", offset="Skip without cursor", cursor="View next_cursor", limit="Tasks/page"),
    "get": dict(view="Compact summary, reconciliation report or permission receipts",
                subagents_offset="subagents_next_offset", subagents_limit="Children/page",
                claims_offset="workspace_claims_next_offset", claims_limit="Claims/page",
                turn_id="Result turn, default current", result_id="Pin revision across pages", artifact_id="Evidence ref",
                offset="Next record or byte", limit="Artifact bytes or result/permissions records"),
    "events": dict(view="Journal, headers or outcome", task_id="Omit for all", task_ids="Bridge id batch",
                   after="Journal cursor", wait_seconds="Long poll seconds", include_descendants="Track children",
                   event_seq="Keep fragment sequence", event_offset="Follow next_event_offset",
                   cursors="Reuse outcome tokens per task", tasks_cursor="Global tasks_next_cursor",
                   tasks_offset="Global tasks skipped", limit="Events or outcomes/page"),
    "send": dict(prompt="Next instruction", mode="follow_up idle, steer active", expected_turn_id="Steer on {get} turn_id"),
    "history": dict(kind="Turns for IDs, items for text", turn_id="Native id for items", cursor="Native nextCursor", limit="Turns or items/page"),
    "requests": dict(task_id="Family or omit for all", cursor="Inbox next_cursor", limit="Requests/page"),
    "respond": dict(proposal_hash="Reviewed file hash. Human if redacted", response="ask_parent uses text"),
    "review_request": dict(mode="details passive, prompt asks human", offset="Character index, details default 0", limit="Characters/page"),
    "settings": dict(scope="get reads, current running, next future", budget="Root family caps now. {{}} clears"),
    "subagents": dict(task_id="Parent via {list}", cursor="Same scope nextCursor", limit="Children/page",
                      refresh="May adopt/resume", archived="Archived only", offset="Skip local rows"),
    "delegate": dict(task_id="Parent via {list}", prompt="Parent instructions", expected_turn_id="If active, {get} turn_id",
                     contract="Guidance only, no authority"),
    "fork": dict(last_turn_id="Through {history} id"),
    "archive": dict(action="Unarchive restores"),
    "delete": dict(confirm_thread_id="Exact {get} thread_id"),
    "revert": dict(before_turn_id="{history} logical_turn_id inclusive", confirm_history_only="Confirm history removal"),
    "queue": dict(action="Attach on add/update", prompt="New or replacement", cursor="Queue nextCursor",
                  limit="Prompts/page", queued_id="Listed id, optional for start", ordered_ids="Listed IDs in new order"),
    "review": dict(target="Changes to inspect", branch="Comparison base", commit="Revision SHA", instructions="Custom focus"),
    "terminals": dict(action="terminate one, clean all", process_id="Listed process", cursor="Process nextCursor", limit="Processes/page"),
    "goal": dict(action="get reads, clear removes", user_requested="Explicit human request",
                 objective="Target to pursue", status="Pause or resume", token_budget="Native goal tokens"),
    "skills": dict(force_reload="Refresh native project catalog"),
    "sessions": dict(action="Import takes ownership", thread_id="Listed native root", access="Import only. Match prior or default write",
                     approval_mode="Import only. Match reviewer or inherit", cursor="Project nextCursor", limit="Threads/page",
                     archived="Archived only", confirm_stopped="Stopped in all other clients"),
}


def parameter(name, field, profile="full"):
    if field == "skills" and not available("codex_skills", profile):
        return "Enabled names. Discovery needs full profile"
    specific = _FIELDS.get(name.removeprefix("codex_"), {})
    guidance = specific[field] if field in specific else _COMMON[field]
    return guidance.format_map(ToolNames(profile))
