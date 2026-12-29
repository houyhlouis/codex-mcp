"""Decision guidance for the operation registry, independent of wire versions."""

from . import decisions, plans
from .catalog_routes import ToolNames, available


# A selective client can see just these summaries. Keep the action, decisive
# prerequisite, consequence and nearest alternative together at that point.
_DESCRIPTIONS = {
    "settings": (
        "Read task settings (get), change an active turn by ID (current) or save defaults (next). "
        "Root budgets apply immediately even on next. Pending approvals keep their reviewer."
    ),
    "events": (
        "Wait up to 25s for task completion or blockers (view=outcome, reuse per-task tokens). "
        "For journal replay, finish fragments before after=cursor. Includes children by default."
    ),
    "goal": (
        "Get a task's persistent objective. Set, pause or clear only on explicit user request. "
        "Active goals may start more work and spend quota. Family caps via {settings}."
    ),
    "options": (
        "List models, efforts and tiers (kind=models), enabled project skills (skills) "
        "or task input, collaboration and permissions (capabilities). Visibility does not guarantee access."
    ),
    "terminals": (
        "List a task's background processes. Terminate one process_id or clean all on explicit request. "
        "File changes stay. Stop turns via {interrupt}."
    ),
    "resume": (
        "Reconnect an owned task after restart. Check for surviving OS processes first. "
        "Reconciles turns and claims without replay. New work via {send}."
    ),
    "get": (
        "Inspect task state, usage and claims (default/compact), recovery (reconciliation) or receipts "
        "(permissions). Wait via {events}. Output via {evidence}."
    ),
    "send": (
        "Prompt a task. Use follow_up when idle, steer by active turn ID. "
        "Delegate asks the parent (turn ID if active) without targeting or promising a child. "
        "All may spend quota and write if allowed. Check {subagents}."
    ),
    "worktrees": (
        "Plan a Git worktree, create by plan_id. Inspect may register or reconcile. Handoff saves a patch. "
        "Dirty or ignored files block cleanup. Cleanup removes checkout and branch by default, no prompt. No merge/push."
    ),
    "compact": (
        "Summarize an idle chat's context to free space. May use quota. No undo. "
        "Poll {events}. To trim history use {revert}."
    ),
    "plans": (
        "Validate dependencies without saving or running. Submit may start paid work now. "
        "List plans, inspect by ID or cancel to block new steps and request interrupts. One chat via {queue}."
    ),
    "projects": (
        "List registered projects. Select registers an existing directory. Create also makes it. "
        "Use project_id with {start}. No key."
    ),
    "respond": (
        "Answer a pending request by ID. Use response.text for ask_parent. Approvals and user_input need a human "
        "or enabled relay. Denials exempt. File acceptance needs the reviewed hash. Check the receipt. Form via {prompt_human}."
    ),
    "queue": (
        "List queued prompts by chat. Update, delete or start by ID, or reorder. "
        "Add may run now and spend quota. No hold option. Steer via {send}."
    ),
    "fork": (
        "Copy chat history to a new task in the same project. "
        "Requires an idle family. No work or copied goal. Rename via {organize}."
    ),
    "evidence": (
        "Read turn output (result, pin result_id), artifact bytes or current Codex diff and reported files. No Git audit. "
        "Result budget checks may stop work. Check gaps. State via {get}."
    ),
    "import": (
        "Take ownership of a native root from {list} in its project after all clients stop. "
        "May reopen with write access. Returns a bridge task ID. For owned tasks use {resume}."
    ),
    "interrupt": (
        "Request a stop for the active turn ID from {get}. Verify via {events} "
        "after acknowledgement. File changes stay."
    ),
    "requests": (
        "List pending IDs and kinds or read proposal details without prompting. "
        "Page inbox by cursor and details by character. Ask via {prompt_human}."
    ),
    "start": (
        "Start a new persistent chat with one project, prompt and fresh operation_id. "
        "Uses quota. Can write by default. Poll the task ID via {events}. Continue via {send}."
    ),
    "subagents": (
        "List cached descendants with refresh=false. Default refresh=true may adopt/resume. "
        "Set cursor=nextCursor until null. If can_accept_direct_input=false use {send} mode=delegate on parent."
    ),
    "status": (
        "Check broker version, sign-in and inbox (health) or account limits (limits). "
        "Task/family usage via {get}."
    ),
    "delete": (
        "Permanently delete an idle chat and its descendants with owner confirmation. Audit stays. "
        "Hide via {organize} action=archive."
    ),
    "history": (
        "Read saved native history. Use turns for IDs and items for messages or commands by turn. "
        "Follow scoped read links. Live via {events}."
    ),
    "list": "Find bridge tasks newest first. Pass tasks[].id to {get}. Follow next_cursor.",
    "prompt_human": (
        "Ask a human to review a pending request. Submission sends the decision. "
        "Missing, dismissed or expired forms leave it pending. Read via {requests}."
    ),
    "review": (
        "Run a code review on an idle task using quota. Poll {events}. Read findings by turn via {evidence}. "
        "Approvals via {prompt_human}."
    ),
    "revert": (
        "Remove a logical turn and all later chat history. Confirm on an idle family using {history} logical_turn_id. "
        "Files and audit stay. Copy first via {fork}."
    ),
    "organize": (
        "Rename a chat, archive or restore an idle family. Keeps history and IDs. "
        "Copy via {fork}. Permanent removal via {delete}."
    ),
}

_SIBLINGS = {
    "send": ("queue", " Queue via {queue}.", " Queueing needs full profile."),
    "prompt_human": ("review", " Code review via {review}.", " Code review needs full profile."),
    "list": ("import", " Find one project's roots (source=native) without registering. Adopt via {import}.",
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
    "response.decision": "Approval choice or ask_parent guidance",
    "task_ids[]": "{list} id",
    "task_id": "{list} id",
    "operation_id": "Fresh. Check before exact retry",
    "pending_request_id": "{requests} live ID",
    "project_id": "{projects} id",
    "workdir": "Absolute project dir",
    "requests_cursor": "pending_requests_next_cursor",
    "requests_limit": "Inbox rows/page",
    "model": "{options} model id",
    "effort": "Reasoning level",
    "access": "Project sandbox",
    "approval_mode": "ask human, approve_for_me native",
    "collaboration_mode": "Plan first",
    "service_tier": "Model tier or default",
    "images": "Project-relative PNG/JPEG/WebP/GIF",
    "context_files": "Project-relative UTF-8 paths",
    "skills": "Exact {options} enabled_skills names",
    "output_schema": "Final answer JSON Schema",
    "expected_turn_id": "Active {get} turn_id",
    "name": "Display name",
}

_FIELDS = {
    "status": dict(view="Inbox only on health"),
    "projects": dict(action="select/create persist", path="Absolute target",
                     offset="Skip projects", limit="Projects/page"),
    "plans": dict(action="validate previews conflicts", plan_id="From submit/list",
                  offset="Skip plans", limit="Plans/page",
                  spec=f"{plans.SPEC_BYTES} UTF-8 bytes with defaults, compact JSON"),
    "worktrees": dict(action="All except inspect need worktrees=true", repo="Absolute Git root", name="Branch/folder",
                      project_id="Cleanup or replace repo/path", base="Local ref", plan_id="Repeat plan to create",
                      path="Absolute checkout", task_id="Finished task id", keep_branch="Preserve on cleanup",
                      offset="Skip tasks/claims", limit="Tasks/claims/page"),
    "options": dict(kind="Skills need one task_id, project_id or workdir", cursor="Model nextCursor",
                    limit="Models/page", task_id="{list} id for capabilities/skills",
                    force_reload="Refresh skills"),
    "start": dict(prompt="First instruction"),
    "list": dict(source="Bridge tasks or native roots", view="Bridge default or compact summary",
                 archived="Native archives", cursor="Same scope next_cursor", limit="Rows/page"),
    "get": dict(view="Compact skips details",
                subagents_offset="subagents_next_offset", subagents_limit="Children/page",
                claims_offset="workspace_claims_next_offset", claims_limit="Claims/page",
                offset="receipts_next_offset", limit="Receipts/page"),
    "evidence": dict(view="Result records, artifact bytes or latest diff",
                     turn_id="{get} turn_id, latest unless pinned", result_id="Pin revision across pages",
                     artifact_id="From result.artifacts", offset="Next record or byte",
                     limit="Default 50 records or 65536 bytes"),
    "events": dict(view="compact for headers. For outcome omit after, event_seq and event_offset",
                   task_id="{list} id or omit for all", task_ids="Outcome batch",
                   after="Last journal seq", wait_seconds="Long poll seconds", include_descendants="Include children",
                   event_seq="Keep fragment sequence", event_offset="next_event_offset chars",
                   cursors="Outcome tokens by task", tasks_cursor="Global tasks_next_cursor",
                   limit="Events or outcomes/page"),
    "send": dict(prompt="New instruction", mode="Only follow_up takes model overrides",
                 expected_turn_id="Active {get} turn_id, even for delegate",
                 contract=f"Guidance only. No grants. {decisions.ENVELOPE_BYTES} UTF-8 bytes, compact JSON"),
    "history": dict(kind="Turns give items_read", turn_id="Native id for items",
                    cursor="Scoped nextCursor", limit="Turns or items/page"),
    "requests": dict(view="Inbox or proposal", task_id="{list} family or omit for all", cursor="Inbox next_cursor",
                     offset="Character next_offset", limit="Default 50 rows or 65536 chars"),
    "respond": dict(proposal_hash="Reviewed file proposal hash. Human if redacted",
                    response="Follow response_template for kind"),
    "settings": dict(scope="current/next require changes",
                     access="next only, idle family", budget="Replace root family caps now. {{}} clears. Soft stops may overshoot"),
    "subagents": dict(task_id="{list} parent id", cursor="Same scope nextCursor", limit="Children/page",
                      refresh="Discover children", archived="Archived only"),
    "fork": dict(last_turn_id="Through {history} id"),
    "organize": dict(action="Archive hides, restore shows", name="Display name for rename only"),
    "delete": dict(confirm_thread_id="Exact {get} thread_id. Task id only if verified never started"),
    "revert": dict(before_turn_id="{history} logical_turn_id inclusive", confirm_history_only="Confirm removal"),
    "queue": dict(action="Attachments on add/update", prompt="Add or replace", cursor="Queue nextCursor",
                  limit="Prompts/page", queued_id="Listed ID. Start defaults to head", ordered_ids="Listed IDs in new order"),
    "review": dict(target="Changes to inspect", branch="Comparison base", commit="Revision SHA", instructions="Custom focus"),
    "terminals": dict(action="terminate one, clean all", process_id="From task process list",
                      cursor="Process nextCursor", limit="Processes/page"),
    "goal": dict(action="set changes at least one field", user_requested="Explicit human request",
                 objective="Desired outcome", status="Pause or resume", token_budget="Native goal tokens"),
    "import": dict(thread_id="sessions[].thread_id", access="Match prior or default write",
                   approval_mode="Match reviewer or inherit", archived="Archived only",
                   confirm_stopped="Stopped in all other clients"),
}


def parameter(name, field, profile="full", *, branch_defaults=None):
    if name == "codex_list" and field == "source" and not available("codex_import", profile):
        return "Bridge tasks"
    specific = _FIELDS.get(name.removeprefix("codex_"), {})
    guidance = specific[field] if field in specific else _COMMON[field]
    if branch_defaults is None:
        from .profiles import ToolProfile
        branch_defaults = ToolProfile(profile).operations[name].branch_defaults
    if field in branch_defaults:
        default = branch_defaults[field]
        rendered = str(default).lower() if isinstance(default, bool) else str(default)
        if field.endswith("limit"):
            guidance = f"Default {rendered} {guidance.lower().removesuffix('/page')}"
        elif default != "default":
            guidance += f", default {rendered}"
    return guidance.format_map(ToolNames(profile))
