"""v0.4.0 discovery and frontend compatibility for pinned clients.

The descriptions, hints, schemas and instructions come from v0.4.0
(55498873463dc6eb97123da183c8c443ac9b612a). The core handoff names the
explicit compatibility profile. These hints never authorize a call.
Current contracts, receipts and safety checks still run in the shared broker.
"""

from copy import deepcopy

from .security import BridgeError
from .trusted_inputs import validate


def tool_catalog(version, profile):
    tools = deepcopy(list(_CATALOGS[profile].values()))
    if version < "2025-06-18":
        for tool in tools:
            del tool["outputSchema"]
    return tools


def instructions_for(profile):
    return _INSTRUCTIONS[profile]


def check_arguments(name, values, profile):
    """Limit old clients to their release vocabulary before normalizing."""
    descriptor = _CATALOGS[profile].get(name)
    if descriptor is None:
        raise BridgeError("Unknown tool", code="invalid_arguments")
    validate(values, descriptor["inputSchema"])


def present_result(name, result):
    """Expose only continuations that the old input schemas can resume."""
    cursor = {"codex_list": "next_cursor", "codex_events": "tasks_next_cursor"}.get(name)
    if cursor in result:
        return {key: value for key, value in result.items() if key != cursor}
    return result


def child_page(task_id, refresh, archived, limit, offset, records, cursor, next_offset):
    """Keep the two v0.4 phases over the shared scoped child scan.

    Only discovery tokens go back to an old client. Once native discovery
    finishes it starts the cached pass at offset zero, just as in v0.4.
    The broker checks every opaque token and still owns scope and adoption.
    """
    steps = []
    if refresh or next_offset is not None:
        follow = {"task_id": task_id, "archived": archived, "limit": limit}
        if cursor is not None:
            follow.update(refresh=True, cursor=cursor, offset=offset)
        else:
            follow.update(refresh=False, offset=0 if refresh else next_offset)
        steps.append({"tool": "codex_subagents", "arguments": follow})
    return {"subagents": records, "next_offset": next_offset, "nextCursor": cursor, "next_steps": steps,
            "refresh": refresh, "discovery_complete": cursor is None,
            "note": "Discovery pages show a local snapshot and can repeat children. Finish discovery via nextCursor, "
                    "then page locally with refresh=false, offset=0 and next_offset. Inspect a child with codex_get. "
                    "Parent events include child requests."}


# Frozen release descriptors, including the original annotation defaults.
def string(description="", **kw):
    return {"type": "string", **({"description": description} if description else {}), "minLength": 1, "maxLength": 100000, **kw}


def integer(default, minimum=0, maximum=100):
    return {"type": "integer", "default": default, "minimum": minimum, "maximum": maximum}


def tool(name, description, properties, required=(), read_only=False):
    return {"name": name, "description": description,
        "inputSchema": {"type": "object", "properties": properties,
                        "required": list(required), "additionalProperties": False},
        "annotations": {"readOnlyHint": read_only, "destructiveHint": not read_only,
                        "idempotentHint": read_only, "openWorldHint": True}}


TASK = string("Task ID")
KEY = string("Retry key", maxLength=200)

BUDGET_LIMITS = {"max_turns": 1000000, "max_active_seconds": 31536000, "max_tokens": 10**12,
                 "max_output_bytes": 10**12, "max_children": 10000}
CURSOR = string("nextCursor")
BUDGET = {"type": "object", "properties": {name: {"type": "integer", "minimum": 1, "maximum": maximum}
    for name, maximum in BUDGET_LIMITS.items()}, "additionalProperties": False,
    "description": "Root-only family lifetime caps apply now. Native children and continuations may exceed admission caps. Seconds/tokens/bytes may overshoot. {} clears."}
APPROVAL_MODE = string("approve_for_me uses native auto_review in sandbox.", enum=["inherit", "ask", "approve_for_me"])
INPUTS = {"images": {"type": "array", "items": string(), "maxItems": 10,
                     "description": "Project-relative PNG/JPEG/WebP/GIF paths"},
          "context_files": {"type": "array", "items": string(), "maxItems": 20,
                            "description": "Project-relative UTF-8 context files"},
          "skills": {"type": "array", "items": string(), "maxItems": 10,
                     "description": "Enabled codex_skills names"},
          "output_schema": {"type": "object", "additionalProperties": True, "description": "Final answer's JSON Schema."}}
PROJECT = {"workdir": string("Absolute project path"),
           "project_id": string("Instead of workdir")}
REQUEST_PAGING = {"requests_cursor": string("Inbox cursor"),
                  "requests_limit": integer(50, 1, 200)}
TOOLS = [
    tool("codex_plans", "Submit (spec/key) can start work on admission. "
         "Cancel (plan_id/key) stops new steps and asks running steps to interrupt. Inspect by plan_id, list by offset/limit. "
         "Resume uncertain tasks.",
         {"action": string(enum=["submit", "inspect", "list", "cancel"]),
          "spec": {"type": "object", "description": '{"version":1,"name":"p","nodes":[{"id":"a","action":"start","target":{"project_id":"P"},"prompt":"Go"}]}. '
                   '1-16 nodes. max_parallel 1-4 (default 2). after lists dependency IDs. start takes project_id or absolute workdir. '
                   'send/review target {"node":"a"} for start ancestor a. Only review may omit prompt.'},
          "plan_id": string(minLength=64, maxLength=64), "request_id": KEY,
          "offset": integer(0, maximum=1000000), "limit": integer(20, 1, 100)}, ["action"]),
    tool("codex_status", "Check broker health, Codex version, sign-in type and pending request summaries. For one task use codex_get.", REQUEST_PAGING, read_only=True),
    tool("codex_projects", "List projects by offset/limit. select registers an existing directory. create also makes it on disk. Stable ID. No key.",
         {"action": string(enum=["list", "select", "create"], default="list"),
          "path": string("Required absolute path for select/create."),
          "offset": integer(0, maximum=1000000), "limit": integer(100, 1, 200)}),
    tool("codex_worktrees", "Plan a Git checkout (repo, name). Repeat with plan_id and key to create. Inspect by path. "
         "Handoff by finished task_id returns a patch artifact. Cleanup by project_id and key removes checkout. "
         "All but inspect need worktrees=true. Never merges/pushes.",
         {"action": string(enum=["plan", "create", "inspect", "handoff", "cleanup"]),
          "repo": string("Absolute repository"), "project_id": string("Instead of repo/path. Needed for cleanup."), "name": string(maxLength=64),
          "base": string(default="HEAD", maxLength=1024), "plan_id": string("Plan receipt for create.", minLength=64, maxLength=64),
          "path": string(), "task_id": TASK, "request_id": KEY,
          "keep_branch": {"type": "boolean", "default": False, "description": "Keep the branch cleanup would delete."},
          "offset": integer(0, maximum=1000000), "limit": integer(50, 1, 200)}, ["action"]),
    tool("codex_models", "List model ids, reasoning efforts and defaults. Visibility does not guarantee access.",
         {"cursor": CURSOR, "limit": integer(100, 1, 200)}, read_only=True),
    tool("codex_start", "Start a new persistent conversation (default write) and return its task ID for codex_send. "
         "Retry with identical arguments and key.",
         {**PROJECT, "prompt": string(), "request_id": KEY,
          "model": string(), "effort": string(), "access": string("Project access", enum=["read", "write"], default="write"),
          "approval_mode": {**APPROVAL_MODE, "default": "inherit"},
          "collaboration_mode": string(enum=["default", "plan"], default="default"),
          "service_tier": string(), "name": string(maxLength=200), **INPUTS},
         ["prompt", "request_id"]),
    tool("codex_list", "Find bridge task ids newest first (offset/limit). Inspect via codex_get. See truncated_fields.",
         {"offset": integer(0, maximum=1000000), "limit": integer(50, 1, 200)}, read_only=True),
    tool("codex_get", "Read task state, usage and workspace claims (view=compact) or turn evidence (view=result). See truncated_fields. "
         "Poll codex_events.",
         {"task_id": TASK, **REQUEST_PAGING, "subagents_offset": integer(0, maximum=1000000),
          "subagents_limit": integer(50, 1, 200), "claims_offset": integer(0, maximum=1000000),
          "claims_limit": integer(100, 1, 200)}, ["task_id"], read_only=True),
    tool("codex_events", "Wait up to 25 seconds for bridge changes. Includes descendants by default. Replay journal from after. "
         "Finish fragments then use cursor as after. Drain has_more.",
         {"task_id": TASK, "after": integer(0, maximum=2**53-1), "limit": integer(100, 1, 200),
          "wait_seconds": integer(0, maximum=25), "include_descendants": {"type": "boolean", "default": True},
          **REQUEST_PAGING,
          "event_offset": {**integer(0, maximum=2**53-1), "description": "Use next_event_offset until fragment_complete."},
          "event_seq": {**integer(0, maximum=2**53-1), "description": "Keep after and this sequence for fragments."}}, read_only=True),
    tool("codex_send", "follow_up starts an idle task's turn. Only follow_up takes model/effort/output_schema. "
         "steer adds input to the active turn. Answer requests via codex_respond. Queue later work via codex_queue.",
         {"task_id": TASK, "prompt": string(), "mode": string(enum=["follow_up", "steer"], default="follow_up"),
          "expected_turn_id": string("Required for steer. Ignored on follow_up."),
          "model": string(), "effort": string(), "request_id": KEY, **INPUTS},
         ["task_id", "prompt", "request_id"]),
    tool("codex_resume", "On reconnect after restart, reconcile local task state, execution intent and workspace claims. "
         "No prompt or command replay. Check codex_history before idle follow-up.",
         {"task_id": TASK, "request_id": KEY}, ["task_id", "request_id"]),
    tool("codex_interrupt", "Request interruption of the active turn. Poll for interrupted/completed after acknowledgement.",
         {"task_id": TASK, "expected_turn_id": string(), "request_id": KEY}, ["task_id", "expected_turn_id", "request_id"]),
    tool("codex_history", "Page native history across outages (owned turns/items). See truncated_fields. Journal via codex_events. "
         "Proposals via codex_review_request.",
         {"task_id": TASK, "kind": string(enum=["turns", "items"], default="turns"),
          "cursor": string("Native nextCursor"), "limit": integer(50, 1, 200), "turn_id": string()}, ["task_id"], True),
    tool("codex_requests", "List pending IDs and kinds. Read proposals via codex_review_request before approval. Silence never grants consent.",
         {"task_id": TASK, "cursor": string("Next inbox page."), "limit": integer(50, 1, 200)}, read_only=True),
    tool("codex_respond", "Answer one pending ID from codex_requests. Use response.text for ask_parent. "
         "Approvals need human/relay, as does user_input. Denials need no human.",
         {"request_id": string("Pending ID only."),
          "proposal_hash": string("Accept file_approval with reviewed hash. If redacted, human only.", maxLength=64),
          "response": {"type": "object", "description": "Match request kind.",
              "additionalProperties": True, "properties": {"decision": {"anyOf": [{"type": "string"}, {"type": "object"}],
              "description": "Approval string or ask_parent object (version,id,context_hash,option_id,rationale). No form grants authority."}}}}, ["request_id", "response"]),
    tool("codex_review_request", "Read a pending proposal or relay a human decision. Without mode, pass offset to read or omit it for a form. "
         "Without forms it stays pending. Run server.py review REQUEST_ID. Follow next_offset to null. "
         "Verify complete assembled text with detail_total_chars and detail_sha256 before accepting. "
         "Start code reviews via codex_review.",
         {"request_id": string("Pending ID from codex_requests/codex_events/codex_status."),
          "mode": {"type": "string", "enum": ["details", "prompt"],
                   "description": "details never prompts. prompt asks a human and forbids offset."},
          "offset": {"type": "integer", "minimum": 0, "maximum": 2**53-1, "description": "Character index, default 0 for details."},
          "limit": {**integer(65536, 1, 262144), "description": "Characters per page."}}, ["request_id"]),
    tool("codex_capabilities", "Check task support for direct input, collaboration and permissions. "
         "For models, health or children see codex_models, codex_status or codex_subagents.",
         {"task_id": TASK}, ["task_id"], True),
    tool("codex_settings", "get reads settings. Set current (running turn only, expected_turn_id) or next (future turns) with a key. "
         "Both take approval_mode and model/effort/service_tier from codex_models. next adds access/collaboration_mode/budget. "
         "Pending approvals keep their reviewer.",
         {"task_id": TASK, "scope": string(enum=["get", "next", "current"], default="get"),
          "expected_turn_id": string(), "model": string(), "effort": string(),
          "approval_mode": string(enum=["ask", "approve_for_me"]),
          "collaboration_mode": string(enum=["default", "plan"]), "service_tier": string(),
          "access": string(enum=["read", "write"]), "budget": BUDGET, "request_id": KEY}, ["task_id"]),
    tool("codex_subagents", "Discover native descendants (refresh=true, cursor=nextCursor until null). "
         "Page locally (refresh=false, offset=0 then next_offset until null). "
         "For can_accept_direct_input=false use codex_delegate on parent.",
         {"task_id": TASK, "cursor": CURSOR, "limit": integer(50, 1, 200),
          "refresh": {"type": "boolean", "default": True}, "archived": {"type": "boolean", "default": False},
          "offset": integer(0, maximum=1000000)}, ["task_id"], True),
    tool("codex_delegate", "Prompt an existing parent to delegate. Starts a turn if idle or steers with expected_turn_id if active. May use quota. "
         "No child guaranteed. Check codex_subagents.",
         {"task_id": TASK, "prompt": string(), "expected_turn_id": string(), "request_id": KEY,
          "contract": {"type": "object", "description": "Guidance, no authority. Needs version=1,id. "
                       "Optional goal,constraints,deliverables,verification,options,evidence,ttl_seconds (60..604800)."}},
         ["task_id", "prompt", "request_id"]),
    tool("codex_fork", "Fork an idle conversation through an optional turn. Same project. Starts no work or goal.",
         {"task_id": TASK, "name": string(maxLength=200), "last_turn_id": string(), "request_id": KEY}, ["task_id", "request_id"]),
    tool("codex_rename", "Rename an owned native conversation. Updates local metadata, keeps IDs. Reuse key on exact retry. Copy via codex_fork.",
         {"task_id": TASK, "name": string("Display name (1-200 characters).", maxLength=200), "request_id": KEY}, ["task_id", "name", "request_id"]),
    tool("codex_archive", "Archive or restore an idle native family. Keeps transcripts.",
         {"task_id": TASK, "action": string(enum=["archive", "unarchive"], default="archive"), "request_id": KEY}, ["task_id", "request_id"]),
    tool("codex_delete", "Permanently delete an idle owned conversation and descendants. Local audit remains.",
         {"task_id": TASK, "confirm_thread_id": string("Exact native thread_id."), "request_id": KEY},
         ["task_id", "confirm_thread_id", "request_id"]),
    tool("codex_compact", "Compact idle native history. May use quota. Poll for completion.",
         {"task_id": TASK, "request_id": KEY}, ["task_id", "request_id"]),
    tool("codex_revert", "Trim native history. Files and local audit stay.",
         {"task_id": TASK, "before_turn_id": string("codex_history logical_turn_id to remove with all later turns."),
          "confirm_history_only": {"type": "boolean", "description": "Set true for history only."}, "request_id": KEY},
         ["task_id", "before_turn_id", "confirm_history_only", "request_id"]),
    tool("codex_queue", "Queue prompts. Use codex_send to steer or follow up now. list(cursor,limit). add(prompt) may run immediately. "
         "update needs prompt. Only add/update take images/context_files/skills. start uses conversation settings. "
         "Changes need a key.",
         {"task_id": TASK, "action": string(enum=["list", "add", "update", "delete", "reorder", "start"], default="list"),
          "prompt": string(), "queued_id": string("Listed ID for update/delete, optional for start."),
          "ordered_ids": {"type": "array", "items": string(), "maxItems": 100, "description": "Reorder by distinct IDs, at least one."},
          "cursor": CURSOR, "limit": integer(50, 1, 200), "request_id": KEY,
          **{k: v for k, v in INPUTS.items() if k != "output_schema"}}, ["task_id"]),
    tool("codex_review", "Start a native code review turn on an idle task. May use quota. Poll codex_events. Read findings via codex_get. "
         "For approvals use codex_review_request.",
         {"task_id": TASK, "target": string("Only branch for baseBranch, commit SHA for commit or instructions for custom.",
              enum=["uncommittedChanges", "baseBranch", "commit", "custom"], default="uncommittedChanges"),
          "branch": string(), "commit": string(), "instructions": string(), "request_id": KEY}, ["task_id", "request_id"]),
    tool("codex_terminals", "List this task's native background processes. terminate(process_id,key) stops one. clean(key) stops all. "
         "No shell or stdin.",
         {"task_id": TASK, "action": string(enum=["list", "terminate", "clean"], default="list"),
          "process_id": string(), "cursor": CURSOR, "limit": integer(50, 1, 200), "request_id": KEY}, ["task_id"]),
    tool("codex_goal", "get reads a goal. clear removes it. "
         "set takes objective, status or native token_budget separate from codex_settings family budget. "
         "Active goals can continue work and consume usage. "
         "set/clear need explicit human instruction, user_requested=true and an operation key.",
         {"task_id": TASK, "action": string(enum=["get", "set", "clear"], default="get"), "objective": string(),
          "status": string(enum=["active", "paused", "blocked", "complete"]), "token_budget": {"type": "integer", "minimum": 1, "maximum": 10000000},
          "user_requested": {"type": "boolean", "default": False}, "request_id": KEY}, ["task_id"]),
    tool("codex_skills", "List native project skills for start/send. No global changes.",
         {"task_id": TASK, "force_reload": {"type": "boolean", "default": False}}, ["task_id"], True),
    tool("codex_diff", "Read current native turn diff and reported file changes. Old diffs via codex_get. Runs no Git hooks or shell.", {"task_id": TASK}, ["task_id"], True),
    tool("codex_usage", "Read account rate limits and allowance. No billing changes.", {}, read_only=True),
    tool("codex_sessions", "List native project sessions beyond codex_list, including Codex CLI. "
         "Import a stopped root thread_id with a key to register or reuse a task. Native scope checked before work.",
         {**PROJECT, "action": string(enum=["list", "import"], default="list"),
          "thread_id": string(), "cursor": CURSOR, "limit": integer(50, 1, 200),
          "archived": {"type": "boolean", "default": False}, "confirm_stopped": {"type": "boolean", "default": False,
              "description": "Import needs true (stopped in all other Codex clients)."}, "request_id": KEY}),
]

for descriptor in TOOLS:
    name, schema = descriptor["name"], descriptor["inputSchema"]
    if "request_id" in schema["properties"]:
        alias = "pending_request_id" if name in ("codex_respond", "codex_review_request") else "operation_id"
        schema["properties"][alias] = {**schema["properties"]["request_id"], "description": "Or request_id"}
        if "request_id" in schema["required"]:
            schema["required"].remove("request_id")
            schema["anyOf"] = [{"required": ["request_id"]}, {"required": [alias]}]
    if name in ("codex_get", "codex_list", "codex_events"):
        schema["properties"]["view"] = string("Details or summary.", enum=["default", "compact"], default="default")
    if name == "codex_get":
        schema["properties"]["view"]["enum"] += ["result", "artifact", "reconciliation", "permissions"]
        schema["properties"]["view"]["description"] = (
            "default details or compact summary. Page via requests_cursor, subagents_offset/subagents_limit, claims_offset/claims_limit. "
            "reconciliation for recovery report. permissions for receipts and scope. offset/limit in artifact bytes or result/permissions records.")
        schema["properties"].update({"turn_id": string("Result evidence by turn (default current)."),
            "artifact_id": string("Required for artifact."), "result_id": string("Reuse to pin revision across pages."),
            "offset": integer(0, maximum=2**53-1), "limit": {"type": "integer", "minimum": 1, "maximum": 262144}})
    if name == "codex_events":
        schema["properties"]["view"]["enum"].append("outcome")
        schema["properties"].update({"task_ids": {"type": "array", "items": TASK, "minItems": 1, "maxItems": 50},
            "cursors": {"type": "object", "additionalProperties": string(maxLength=2048),
                        "description": "Reuse opaque outcome tokens unchanged per task and scope."},
            "tasks_offset": integer(0, maximum=1000000)})
        schema["properties"]["view"]["description"] = "Journal, compact headers or coalesced state for task_ids (view=outcome)."


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


TEXT, FLAG, NUMBER, OBJECT, ARRAY = ({"type": t} for t in ("string", "boolean", "integer", "object", "array"))
NULLABLE_TEXT = {"anyOf": [TEXT, {"type": "null"}]}
NULLABLE_NUMBER = {"anyOf": [NUMBER, {"type": "null"}]}
TASK_RESULT = object_schema({"id": TEXT, "status": TEXT}, ("id", "status"))
# Output schemas describe stable top-level fields. Native and paged content
# stays open, so compatible fields do not expand every host's tool catalog.
SUCCESS_SCHEMAS = {
    "codex_plans": object_schema({"action": TEXT}, ("action",)),
    "codex_worktrees": object_schema({"action": TEXT}, ("action",)),
    "codex_status": object_schema({"codex_version": TEXT, "state_schema_version": NUMBER, "pending_requests": ARRAY, "os_process_check": OBJECT}, ("codex_version", "state_schema_version", "pending_requests", "os_process_check")),
    "codex_projects": {"anyOf": [object_schema({"projects": ARRAY}, ("projects",)), object_schema({"id": TEXT, "path": TEXT}, ("id", "path"))]},
    "codex_list": object_schema({"tasks": ARRAY, "next_offset": NULLABLE_NUMBER}, ("tasks", "next_offset")),
    "codex_events": object_schema({"events": ARRAY, "cursor": NUMBER, "has_more": FLAG, "pending_requests": ARRAY}, ("events", "cursor", "has_more", "pending_requests")),
    "codex_requests": object_schema({"requests": ARRAY, "has_more": FLAG, "total": NUMBER, "next_cursor": NULLABLE_TEXT}, ("requests", "next_cursor", "has_more", "total")),
    "codex_respond": object_schema({"request_id": TEXT, "status": TEXT}, ("request_id", "status")),
    "codex_review_request": {"anyOf": [object_schema({"id": TEXT, "kind": TEXT, "task_id": TEXT}, ("id", "kind", "task_id")),
        object_schema({"status": TEXT, "request": OBJECT}, ("status", "request")),
        object_schema({"request_id": TEXT, "status": TEXT}, ("request_id", "status"))]},
    "codex_settings": object_schema({"id": TEXT}, ("id",)),
    "codex_subagents": object_schema({"subagents": ARRAY, "nextCursor": NULLABLE_TEXT, "next_offset": NULLABLE_NUMBER,
        "next_steps": ARRAY}, ("subagents", "nextCursor", "next_offset", "next_steps")),
    "codex_delete": object_schema({"task_id": TEXT, "deleted": FLAG, "audit_retained": FLAG}, ("task_id", "deleted", "audit_retained")),
    "codex_revert": object_schema({"task_id": TEXT, "history": OBJECT, "files_changed": FLAG}, ("task_id", "history", "files_changed")),
    "codex_diff": object_schema({"task_id": TEXT, "turn_id": NULLABLE_TEXT, "diff": TEXT, "files": ARRAY}, ("task_id", "turn_id", "diff", "files")),
    "codex_capabilities": object_schema({"native_methods": OBJECT, "compatibility": OBJECT, "os_process_check": OBJECT}, ("native_methods", "compatibility", "os_process_check")),
    "codex_sessions": {"anyOf": [TASK_RESULT, object_schema({"sessions": ARRAY, "nextCursor": NULLABLE_TEXT}, ("sessions", "nextCursor"))]},
}
for name in ("codex_start", "codex_send", "codex_resume", "codex_interrupt", "codex_delegate", "codex_fork", "codex_rename", "codex_archive", "codex_review", "codex_compact"):
    SUCCESS_SCHEMAS[name] = TASK_RESULT
SUCCESS_SCHEMAS["codex_get"] = object_schema({"id": TEXT, "status": TEXT, "family_usage": OBJECT, "budget": OBJECT,
    "budget_stop": {"anyOf": [OBJECT, {"type": "null"}]}}, ("id", "status"))
for name in ("codex_models", "codex_history", "codex_skills"):
    SUCCESS_SCHEMAS[name] = object_schema({"data": ARRAY}, ("data",))
for name in ("codex_queue", "codex_terminals", "codex_goal", "codex_usage"):
    SUCCESS_SCHEMAS[name] = OBJECT
for descriptor in TOOLS:
    success = SUCCESS_SCHEMAS[descriptor["name"]]
    descriptor["outputSchema"] = object_schema({"result_version": {"type": "integer", "const": 1}, "ok": FLAG}, ("result_version", "ok"))
    descriptor["outputSchema"]["anyOf"] = [
        {**success, "properties": {**success.get("properties", {}), "ok": {"const": True}}},
        object_schema({"ok": {"const": False}, "error": OBJECT}, ("error",))]


CORE_TOOLS = (
    "codex_status", "codex_projects", "codex_models", "codex_start",
    "codex_list", "codex_get", "codex_events", "codex_send", "codex_resume",
    "codex_interrupt", "codex_history", "codex_requests", "codex_respond",
    "codex_review_request", "codex_subagents", "codex_delegate", "codex_diff",
)


def _core_tool(descriptor):
    """Keep inputs and dispatch identical, but route unavailable work to a full connection."""
    name = descriptor["name"]
    if name not in ("codex_start", "codex_send", "codex_review_request"):
        return descriptor
    tool = deepcopy(descriptor)
    if name in ("codex_start", "codex_send"):
        tool["inputSchema"]["properties"]["skills"]["description"] = (
            "Enabled project skill names. Discovery requires the full profile.")
    if name == "codex_send":
        tool["description"] = tool["description"].replace(
            "Queue later work via codex_queue.", "Queueing later work requires the full profile.")
    if name == "codex_review_request":
        tool["description"] = tool["description"].replace(
            "Start code reviews via codex_review.", "Starting code reviews requires the full profile.")
    return tool


_CATALOGS = {
    "v0.4-full": {t["name"]: t for t in TOOLS},
    "v0.4-core": {t["name"]: _core_tool(t) for t in TOOLS if t["name"] in CORE_TOOLS},
}

_INSTRUCTIONS = {
    "v0.4-full": """Use codex_status for broker health and sign-in. Find registered task ids with codex_list.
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
""",
    "v0.4-core": """Use codex_status for bridge health. Choose a project via codex_projects without a key.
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
codex_compact or codex_revert, restart the MCP server with --tool-profile v0.4-full,
reconnect the client and refresh its cached tools.
Leave the requested operation pending until the full profile is available.
""",
}
