"""Small, closed MCP surface. There is deliberately no raw RPC or shell tool."""

import hashlib
from dataclasses import dataclass
from typing import Literal

from . import forms
from .security import BridgeError, redact
from .authority import review_markers, validate_settings_reviewer
from .resources import LIMITS as BUDGET_LIMITS
from .results import (RESULT_BUDGET, FRAME_LIMIT, REQUEST_PAGE_BUDGET, DETAIL_CHARS, RESULT_VERSION,
                      result_envelope, error_envelope, json_text, encoded_size, tool_result, result_size, bounded_result)

IDENTITY_FIELDS = ("task_id", "project_id", "thread_id", "turn_id", "expected_turn_id", "queued_id", "before_turn_id", "last_turn_id", "confirm_thread_id")


def request_summary(request):
    request = forms.public(request)
    request = {**request, **review_markers(request)}
    request.pop("session_revision", None)
    text = json_text(request)
    small = len(text.encode("utf-8")) <= 4096
    keys = ("id", "kind", "task_id", "parent_task_id", "root_task_id", "blocking", "requires_human",
            "proposal_revision", "proposal_hash", "status", "created_at", "revision", "content_redacted", "redaction_count",
            "person_review_required", "review_warning", "permission_summary", "decision_summary")
    summary = dict(request) if small else {k: request.get(k) for k in keys}
    params = json_text(request.get("params", {}))
    summary.update(content_bytes=len(text.encode("utf-8")),
        proposal_bytes=len(json_text(request.get("params", {}).get("proposedChanges", [])).encode("utf-8")),
        preview=params[:512], preview_truncated=len(params) > 512,
        details_truncated=not small, detail_tool="codex_review_request")
    if request.get("id"):
        summary.update(pending_request_id=request["id"], request_id_kind="pending_request")
    return summary


def pending_review(request):
    """A frontend without a human form can only leave the proposal pending."""
    summary = request_summary(request)
    reason = summary.get("review_warning") if summary.get("kind") in forms.KINDS else None
    return {"status": "pending", "request": summary,
            "next_step": reason or "Client has no form elicitation. Run the local review command, or relay a denial with codex_respond."}


def request_detail(request, offset=None, limit=DETAIL_CHARS):
    if offset is None and result_size(request) <= RESULT_BUDGET:
        return {**request, "detail_complete": True}
    text = json_text(request)
    offset = offset or 0
    if offset > len(text):
        raise BridgeError("Request detail offset is beyond this request; restart at offset 0", code='invalid_arguments')
    end = min(len(text), offset + limit)
    return {**request_summary(request), "detail": text[offset:end], "detail_offset": offset,
        "next_offset": end if end < len(text) else None, "detail_total_chars": len(text),
        "detail_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "detail_complete": offset == 0 and end == len(text)}


def string(description="", **kw):
    # A closed enum already enforces these implicit bounds. Keep explicit
    # bounds, and retain the defaults if any choice would exceed them.
    limits = {"minLength": 1, "maxLength": 100000}
    if kw.get("enum") and all(isinstance(s, str) and 1 <= len(s) <= 100000 for s in kw["enum"]):
        limits = {}
    return {"type": "string", **({"description": description} if description else {}), **limits, **kw}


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


@dataclass(frozen=True)
class Choice:
    effect: Literal["read", "register", "create_and_register", "start_turn"]
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    missing_message: str | None = None

    @property
    def fields(self):
        return set(self.required + self.optional)


@dataclass(frozen=True)
class Selector:
    """Common fields are required for every choice. Only keyed tools use operation receipts."""

    field: str
    default: str
    operation_key: bool
    common: dict[str, dict]
    properties: dict[str, dict]
    choices: dict[str, Choice]
    description: str = ""

    def inputs(self):
        key = {"request_id": KEY} if self.operation_key else {}
        selector = string(self.description, enum=list(self.choices), default=self.default)
        return {"properties": {**self.common, self.field: selector, **self.properties, **key},
                "required": (*self.common, *key),
                "read_only": all(choice.effect == "read" for choice in self.choices.values())}


PROJECT_ACTIONS = Selector(
    "action", "list", operation_key=False, common={},
    properties={"path": string("Required absolute path for select/create."),
                "offset": integer(0, maximum=1000000), "limit": integer(100, 1, 200)},
    choices={
        "list": Choice("read", optional=("offset", "limit")),
        "select": Choice("register", required=("path",)),
        "create": Choice("create_and_register", required=("path",)),
    })
REVIEW_TARGETS = Selector(
    "target", "uncommittedChanges", operation_key=True, common={"task_id": TASK},
    description="Only branch for baseBranch, commit SHA for commit or instructions for custom.",
    properties={"branch": string(), "commit": string(), "instructions": string()},
    choices={
        "uncommittedChanges": Choice("start_turn"),
        "baseBranch": Choice("start_turn", ("branch",), missing_message="Base branch is required"),
        "commit": Choice("start_turn", ("commit",), missing_message="Commit is required"),
        "custom": Choice("start_turn", ("instructions",), missing_message="Review instructions are required"),
    })
SELECTORS = {"codex_projects": PROJECT_ACTIONS, "codex_review": REVIEW_TARGETS}


CURSOR = string("nextCursor")
BUDGET = {"type": "object", "properties": {name: {"type": "integer", "minimum": 1, "maximum": maximum}
    for name, maximum in BUDGET_LIMITS.items()}, "additionalProperties": False,
    "description": "Root-only family lifetime caps apply now. Native children and continuations may exceed admission caps. Seconds/tokens/bytes may overshoot. {} clears."}
APPROVAL_MODE = string("approve_for_me uses native auto_review in sandbox.", enum=["inherit", "ask", "approve_for_me"])
IMPORT_SETTINGS = {
    "access": string("Import only. New tasks default to write. Must match existing access.", enum=["read", "write"]),
    "approval_mode": string("Import only. New tasks inherit by default. Use ask for human review or approve_for_me "
                            "for native auto_review. Must match the registered preference.", enum=APPROVAL_MODE["enum"]),
}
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
         **PROJECT_ACTIONS.inputs()),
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
    tool("codex_list", "Find bridge task ids newest first (cursor or offset/limit). Inspect via codex_get.",
         {"offset": integer(0, maximum=1000000), "cursor": string("next_cursor", maxLength=2048),
          "limit": integer(50, 1, 200)}, read_only=True),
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
          "limit": {**integer(DETAIL_CHARS, 1, 262144), "description": "Characters per page."}}, ["request_id"]),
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
    tool("codex_subagents", "Discover native descendants (refresh=true) or cached (refresh=false). "
         "Use cursor=nextCursor until null. For can_accept_direct_input=false use codex_delegate on parent.",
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
         **REVIEW_TARGETS.inputs()),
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
          "thread_id": string(), **IMPORT_SETTINGS, "cursor": CURSOR, "limit": integer(50, 1, 200),
          "archived": {"type": "boolean", "default": False}, "confirm_stopped": {"type": "boolean", "default": False,
              "description": "Import needs true (stopped in all other Codex clients)."}, "request_id": KEY}),
]
ACTION_FIELDS = {
    "codex_plans": ("action", None, set(), {"submit": {"spec", "request_id"}, "inspect": {"plan_id"}, "list": {"offset", "limit"}, "cancel": {"plan_id", "request_id"}}),
    "codex_worktrees": ("action", "inspect", set(), {"plan": {"repo", "project_id", "name", "base"},
        "create": {"repo", "project_id", "name", "base", "plan_id", "request_id"},
        "inspect": {"project_id", "path", "offset", "limit"}, "handoff": {"task_id"},
        "cleanup": {"project_id", "keep_branch", "request_id"}}),
    "codex_projects": (PROJECT_ACTIONS.field, PROJECT_ACTIONS.default, set(PROJECT_ACTIONS.common),
                       {action: choice.fields for action, choice in PROJECT_ACTIONS.choices.items()}),
    "codex_settings": ("scope", "get", {"task_id"}, {"get": set(),
        "next": {"model", "effort", "approval_mode", "collaboration_mode", "service_tier", "access", "budget", "request_id"},
        "current": {"model", "effort", "approval_mode", "service_tier", "expected_turn_id", "request_id"}}),
    "codex_queue": ("action", "list", {"task_id"}, {"list": {"cursor", "limit"},
        "add": {"prompt", "images", "context_files", "skills", "request_id"},
        "update": {"queued_id", "prompt", "images", "context_files", "skills", "request_id"},
        "delete": {"queued_id", "request_id"}, "reorder": {"ordered_ids", "request_id"}, "start": {"queued_id", "request_id"}}),
    "codex_terminals": ("action", "list", {"task_id"}, {"list": {"cursor", "limit"}, "terminate": {"process_id", "request_id"}, "clean": {"request_id"}}),
    "codex_goal": ("action", "get", {"task_id"}, {"get": set(), "set": {"objective", "status", "token_budget", "user_requested", "request_id"}, "clear": {"user_requested", "request_id"}}),
    "codex_sessions": ("action", "list", {"workdir", "project_id"}, {"list": {"cursor", "limit", "archived"},
        "import": {"thread_id", "archived", "confirm_stopped", "request_id", *IMPORT_SETTINGS}}),
}
ACTION_REQUIRED = {
    ("codex_plans", "submit"): ("spec", "request_id"), ("codex_plans", "inspect"): ("plan_id",),
    ("codex_plans", "cancel"): ("plan_id", "request_id"),
    ("codex_worktrees", "plan"): ("name",), ("codex_worktrees", "create"): ("name", "plan_id", "request_id"),
    ("codex_worktrees", "cleanup"): ("project_id", "request_id"), ("codex_worktrees", "handoff"): ("task_id",),
    **{("codex_projects", action): choice.required for action, choice in PROJECT_ACTIONS.choices.items() if choice.required},
    ("codex_settings", "current"): ("expected_turn_id",),
    ("codex_queue", "add"): ("prompt",), ("codex_queue", "update"): ("prompt", "queued_id"),
    ("codex_queue", "delete"): ("queued_id",), ("codex_queue", "reorder"): ("ordered_ids",),
    ("codex_terminals", "terminate"): ("process_id",), ("codex_sessions", "import"): ("thread_id", "confirm_stopped"),
}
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
    if name == "codex_sessions":
        schema["anyOf"] = [{"required": ["action"], "properties": {"action": {"const": "import"}}},
                           {"properties": dict.fromkeys(IMPORT_SETTINGS, False)}]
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
            "tasks_cursor": string("Global tasks_next_cursor", maxLength=2048),
            "tasks_offset": integer(0, maximum=1000000)})
        schema["properties"]["view"]["description"] = "Journal, compact headers or coalesced state for task_ids (view=outcome)."

BY_NAME = {t["name"]: t for t in TOOLS}
_TOOL_FIELDS = frozenset(key for tool in TOOLS for key in tool["inputSchema"]["properties"])


def object_schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required)}


TEXT, FLAG, NUMBER, OBJECT, ARRAY = ({"type": t} for t in ("string", "boolean", "integer", "object", "array"))
NULLABLE_TEXT = {"anyOf": [TEXT, {"type": "null"}]}
NULLABLE_NUMBER = {"anyOf": [NUMBER, {"type": "null"}]}
TASK_RESULT = object_schema({"id": TEXT, "status": TEXT}, ("id", "status"))
ERROR_RESULT = object_schema({"code": TEXT, "message": TEXT, "retryable": FLAG, "uncertain": FLAG,
    "next_steps": {"type": "array", "items": TEXT}, "ids": OBJECT}, ("code", "message", "retryable", "uncertain", "next_steps", "ids"))
# Output schemas describe stable top-level fields. Native and paged content
# stays open, so compatible fields do not expand every host's tool catalog.
SUCCESS_SCHEMAS = {
    "codex_plans": object_schema({"action": TEXT}, ("action",)),
    "codex_worktrees": object_schema({"action": TEXT}, ("action",)),
    "codex_status": object_schema({"codex_version": TEXT, "state_schema_version": NUMBER, "pending_requests": ARRAY, "os_process_check": OBJECT}, ("codex_version", "state_schema_version", "pending_requests", "os_process_check")),
    "codex_projects": {"anyOf": [object_schema({"projects": ARRAY}, ("projects",)), object_schema({"id": TEXT, "path": TEXT}, ("id", "path"))]},
    "codex_list": object_schema({"tasks": ARRAY, "next_offset": NULLABLE_NUMBER,
        "next_cursor": NULLABLE_TEXT}, ("tasks", "next_offset")),
    "codex_events": object_schema({"events": ARRAY, "cursor": NUMBER, "has_more": FLAG, "pending_requests": ARRAY,
        "tasks_next_cursor": NULLABLE_TEXT}, ("events", "cursor", "has_more", "pending_requests")),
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
for name in ("codex_start", "codex_get", "codex_send", "codex_resume", "codex_interrupt", "codex_delegate", "codex_fork", "codex_rename", "codex_archive", "codex_review", "codex_compact"):
    SUCCESS_SCHEMAS[name] = TASK_RESULT
SUCCESS_SCHEMAS["codex_get"] = object_schema({"id": TEXT, "status": TEXT, "family_usage": OBJECT, "budget": OBJECT,
    "budget_stop": {"anyOf": [OBJECT, {"type": "null"}]}}, ("id", "status"))
for name in ("codex_models", "codex_history", "codex_skills"):
    SUCCESS_SCHEMAS[name] = object_schema({"data": ARRAY}, ("data",))
for name in ("codex_queue", "codex_terminals", "codex_goal", "codex_usage"):
    SUCCESS_SCHEMAS[name] = OBJECT
for descriptor in TOOLS:
    success = SUCCESS_SCHEMAS[descriptor["name"]]
    descriptor["outputSchema"] = object_schema({"result_version": {"type": "integer", "const": RESULT_VERSION}, "ok": FLAG}, ("result_version", "ok"))
    descriptor["outputSchema"]["anyOf"] = [
        {**success, "properties": {**success.get("properties", {}), "ok": {"const": True}}},
        object_schema({"ok": {"const": False}, "error": OBJECT}, ("error",))]


def tool_catalog(version):
    return TOOLS if version >= "2025-06-18" else [{k: v for k, v in t.items() if k != "outputSchema"} for t in TOOLS]


def validate(value, schema, path="arguments"):
    """Validate the JSON Schema subset used here and by primitive MCP forms.

    Unknown validation keywords fail closed; this is not a general JSON Schema
    implementation. External forms requiring advanced schemas use native Codex.
    """
    if schema is True:
        return
    if schema is False or not isinstance(schema, dict):
        raise BridgeError(f"{path}: unsupported schema", code='invalid_arguments')
    supported = {"type", "properties", "required", "additionalProperties", "items", "enum",
                 "default", "description", "title", "minimum", "maximum", "minLength",
                 "maxLength", "minItems", "maxItems", "$schema", "format", "anyOf", "const"}
    if set(schema) - supported:
        raise BridgeError(f"{path}: unsupported form schema; use native Codex for this request", code='invalid_arguments')
    for keyword in ("anyOf",):
        if keyword in schema:
            matches = 0
            for candidate in schema[keyword]:
                try:
                    validate(value, candidate, path)
                except BridgeError:
                    continue
                matches += 1
            if not matches:
                raise BridgeError(f"{path}: no supported {keyword} shape", code="invalid_arguments")
    if "const" in schema and (value != schema["const"] or type(value) is not type(schema["const"])):
        raise BridgeError(f"{path}: unexpected constant", code="invalid_arguments")
    expected = schema.get("type")
    types = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool,
             "number": (int, float), "null": type(None)}
    if expected:
        if not isinstance(expected, str) or expected not in types or not isinstance(value, types[expected]) or (expected in ("integer", "number") and isinstance(value, bool)):
            raise BridgeError(f"{path}: expected {expected}", code='invalid_arguments')
    if "enum" in schema and value not in schema["enum"]:
        raise BridgeError(f"{path}: value not in allowed choices", code='invalid_arguments')
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        if set(schema.get("required", [])) - set(value):
            raise BridgeError(f"{path}: missing required fields", code='invalid_arguments')
        for key, child in value.items():
            child_schema = properties.get(key, schema.get("additionalProperties", True))
            if child_schema is False:
                # A misplaced tool field is useful context. Arbitrary caller
                # keys (including cursor map keys) may contain private data.
                field = f" {key}" if key in _TOOL_FIELDS else ""
                raise BridgeError(f"{path}: unknown field{field}", code='invalid_arguments')
            if child_schema is not True:
                validate(child, child_schema, f"{path}.{key}" if key in properties else f"{path}.*")
    if isinstance(value, list):
        for child in value:
            validate(child, schema.get("items", True), path + "[]")
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10000):
            raise BridgeError(f"{path}: array length outside bounds", code='invalid_arguments')
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1000000):
            raise BridgeError(f"{path}: string length outside bounds", code='invalid_arguments')
        if schema.get("format") not in (None, "date", "date-time", "email", "uri"):
            raise BridgeError(f"{path}: unsupported form format", code='invalid_arguments')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema.get("minimum", float("-inf")) or value > schema.get("maximum", float("inf")):
            raise BridgeError(f"{path}: number outside bounds", code='invalid_arguments')


def arguments(name, values):
    descriptor = BY_NAME.get(name)
    if not descriptor:
        raise BridgeError("Unknown tool", code='invalid_arguments')
    if name == "codex_settings" and isinstance(values, dict):
        validate_settings_reviewer(values.get("approval_mode"))
    if name == "codex_sessions" and isinstance(values, dict) and values.get("action", "list") == "list":
        for field in IMPORT_SETTINGS:
            if field in values:
                raise BridgeError(f"codex_sessions action=list: argument {field} does not apply", code="invalid_arguments")
    validate(values, descriptor["inputSchema"])
    result = dict(values)
    for alias in ("operation_id", "pending_request_id"):
        if alias in result:
            if "request_id" in result and result["request_id"] != result[alias]:
                raise BridgeError(f"{alias} and request_id must match when both are supplied", code="invalid_arguments")
            result["request_id"] = result.pop(alias)
    if name == "codex_review_request":
        # Preserve the legacy distinction between zero (passive) and omission (interactive).
        if result.get("mode") == "details":
            result.setdefault("offset", 0)
        elif result.get("mode") == "prompt" and "offset" in result:
            raise BridgeError("codex_review_request mode=prompt: argument offset does not apply", code="invalid_arguments")
    allowed = None
    if name in ACTION_FIELDS:
        selector, default, common, actions = ACTION_FIELDS[name]
        action = result.get(selector, default)
        allowed = common | actions[action] | {selector}
        for field in sorted(set(result) - allowed):
            prop = descriptor["inputSchema"]["properties"][field]
            if "default" not in prop or result[field] != prop["default"]:
                raise BridgeError(f"{name} {selector}={action}: argument {field} does not apply", code="invalid_arguments")
            del result[field]
        for required in ACTION_REQUIRED.get((name, action), ()):
            if required not in result:
                raise BridgeError(f"{name} {selector}={action}: argument {required} is required", code="invalid_arguments")
        if name == "codex_goal" and action != "get" and result.get("user_requested") is not True:
            raise BridgeError("Goal mutations require an explicit user request; do not infer one from a coding task", code="user_request_required")
        settings = actions[action] - {"request_id", "expected_turn_id"}
        if name == "codex_settings" and action != "get" and not (settings & result.keys()):
            raise BridgeError("Provide at least one setting to change", code="invalid_arguments")
        if name == "codex_goal" and action == "set" and not ({"objective", "status", "token_budget"} & result.keys()):
            raise BridgeError("Provide an objective, status or budget", code="invalid_arguments")
        if name == "codex_worktrees" and action in ("plan", "create", "inspect"):
            choices = ("project_id", "path") if action == "inspect" else ("repo", "project_id")
            if sum(field in result for field in choices) != 1:
                raise BridgeError(f"codex_worktrees action={action}: supply exactly one {choices[0]} or {choices[1]}", code="invalid_arguments")
    if name == "codex_events" and result.get("view") == "compact" and (result.get("event_offset") or result.get("event_seq")):
        raise BridgeError("codex_events view=compact does not accept event_offset or event_seq", code="invalid_arguments")
    if name in ("codex_list", "codex_subagents") and result.get("cursor") and result.get("offset"):
        raise BridgeError(f"{name}: use cursor or offset separately", code="invalid_arguments")
    if name == "codex_events":
        outcome = result.get("view") == "outcome"
        for field in ("task_ids", "cursors", "tasks_offset", "tasks_cursor"):
            if field in result and not outcome:
                if field == "tasks_offset" and result[field] == 0:
                    result.pop(field)
                else:
                    raise BridgeError(f"codex_events view={result.get('view', 'default')}: argument {field} does not apply", code="invalid_arguments")
        if outcome and any(result.get(k) for k in ("after", "event_offset", "event_seq")):
            raise BridgeError("codex_events view=outcome uses cursors; after, event_offset and event_seq must be zero", code="invalid_arguments")
        if result.get("tasks_cursor") and result.get("tasks_offset"):
            raise BridgeError("Use tasks_cursor or tasks_offset separately", code="invalid_arguments")
    if name == "codex_get":
        view = result.get("view", "default")
        for field in ("turn_id", "artifact_id", "result_id", "offset", "limit"):
            applies = view == "artifact" if field == "artifact_id" else view == "result" if field in ("turn_id", "result_id") else view in ("result", "artifact", "permissions")
            if field in result and not applies:
                if field == "offset" and result[field] == 0:
                    result.pop(field)
                else:
                    raise BridgeError(f"codex_get view={view}: argument {field} does not apply", code="invalid_arguments")
        if view == "artifact" and "artifact_id" not in result:
            raise BridgeError("codex_get view=artifact: argument artifact_id is required", code="invalid_arguments")
    for key, schema in descriptor["inputSchema"]["properties"].items():
        if name == "codex_get" and key == "offset" and result.get("view", "default") not in ("result", "artifact", "permissions"):
            continue
        if name == "codex_events" and key == "tasks_offset" and result.get("view", "default") != "outcome":
            continue
        if key not in result and "default" in schema and (allowed is None or key in allowed):
            result[key] = schema["default"]
    return result


def legacy_operation_arguments(name, args):
    legacy_args = dict(args)
    for field, schema in BY_NAME[name]["inputSchema"]["properties"].items():
        if "default" in schema:
            legacy_args.setdefault(field, schema["default"])
    return legacy_args


def _annotate_tool_error(name, args, ids, code, retryable):
    """Fill missing identities and return the retry flag for this tool."""
    for key in IDENTITY_FIELDS:
        if args.get(key):
            ids.setdefault(key, args[key])
    if args.get("request_id"):
        ids.setdefault("pending_request_id" if name in ("codex_respond", "codex_review_request") else "operation_id", args["request_id"])
    if BY_NAME[name]["annotations"]["readOnlyHint"] and code in ("transport_unavailable", "native_timeout"):
        return True
    return retryable


def tool_failure(exc, name, args):
    failure = error_envelope(exc)
    error = failure["error"]
    error["retryable"] = _annotate_tool_error(name, args, error["ids"], error["code"], error["retryable"])
    error["ids"] = redact(error["ids"])  # Fallback ids came from args after exception serialization.
    return failure


def _check_selectors(name, args):
    """Check relationships that previously failed inside service methods."""
    if name in ("codex_start", "codex_sessions") and ("workdir" in args) == ("project_id" in args):
        raise BridgeError("Supply exactly one existing workdir or selected project_id", code="invalid_arguments")
    if name == "codex_sessions" and args["action"] == "import" and not args["confirm_stopped"]:
        raise BridgeError("Confirm that this conversation is stopped in other Codex clients before importing it", code="invalid_arguments")
    if name == "codex_send" and args["mode"] == "steer":
        if "expected_turn_id" not in args:
            raise BridgeError("Steering requires the current active expected_turn_id", code="stale_turn")
        # An empty output_schema has always been accepted on a steer.
        if args.get("model") or args.get("effort") or args.get("output_schema"):
            raise BridgeError("Change model/effort on a follow-up turn, not during steering", code="state_conflict")
    if name == "codex_events" and args["view"] == "outcome":
        if "task_id" in args and "task_ids" in args:
            raise BridgeError("Use task_id or between 1 and 50 task_ids for outcome observation", code="invalid_arguments")
        selected = [args["task_id"]] if "task_id" in args else args.get("task_ids")
        if selected and args["tasks_offset"]:
            raise BridgeError("tasks_offset applies only to outcome observation without task_id or task_ids", code="invalid_arguments")
        if selected and set(args.get("cursors", {})).difference(selected):
            raise BridgeError("Outcome cursors must name only the selected task_ids", code="invalid_arguments")
    if name == "codex_get" and args.get("limit", 0) > 200:
        if args["view"] == "result":
            raise BridgeError("codex_get view=result limit must be between 1 and 200", code="invalid_arguments")
        if args["view"] == "permissions":
            raise BridgeError("Permission receipt limit must be between 1 and 200", code="invalid_arguments")
    if name == "codex_review":
        # Keep target checks here so dispatch can still replay earlier receipts
        # for combinations a new operation would reject.
        target = args[REVIEW_TARGETS.field]
        choice = REVIEW_TARGETS.choices[target]
        if set(choice.required) - args.keys():
            raise BridgeError(choice.missing_message, code="invalid_arguments")
        for field in REVIEW_TARGETS.properties:
            if field in args and field not in choice.fields:
                raise BridgeError(f"{name} {REVIEW_TARGETS.field}={target}: argument {field} does not apply", code="invalid_arguments")
    if name == "codex_queue" and args["action"] == "reorder":
        ordered = args["ordered_ids"]
        if not ordered or len(set(ordered)) != len(ordered):
            raise BridgeError("Provide a nonempty list of unique ordered_ids", code="invalid_arguments")


async def dispatch(service, name, values, *, human=False, guard=None):
    review_source = None
    if human and name == "codex_respond" and "review_source" in values:
        values = dict(values)
        review_source = values.pop("review_source")
    args = arguments(name, values)
    try:
        result = await _dispatch(service, name, args, human=human, review_source=review_source, guard=guard)
    except BridgeError as exc:
        exc.retryable = _annotate_tool_error(name, args, exc.ids, exc.code, exc.retryable)
        raise
    identity = {}
    if args.get("request_id"):
        pending = name in ("codex_respond", "codex_review_request")
        identity = {"pending_request_id" if pending else "operation_id": args["request_id"], "request_id_kind": "pending_request" if pending else "operation"}
    result = result_envelope(result, **identity)
    # These owners have already committed a position to the returned rows.
    # Never truncate an opaque token or remove a row after that decision.
    if name in ("codex_list", "codex_subagents", "codex_events", "codex_requests", "codex_review_request"):
        if result_size(result) > RESULT_BUDGET:
            raise BridgeError("Result exceeds the response budget; request a smaller page", code='result_too_large')
        return result
    return bounded_result(result)


async def _dispatch(service, name, values, *, human=False, review_source=None, guard=None):
    args = dict(values)
    mutations = {"codex_start", "codex_send", "codex_resume", "codex_interrupt", "codex_delegate", "codex_fork",
                 "codex_rename", "codex_archive", "codex_delete", "codex_compact", "codex_revert"}
    needs_operation = (name in SELECTORS and SELECTORS[name].operation_key) or name in mutations or (
        name == "codex_settings" and args["scope"] != "get") or (
        name in ("codex_queue", "codex_terminals", "codex_sessions") and args["action"] != "list") or (
        name == "codex_goal" and args["action"] != "get") or (
        name == "codex_worktrees" and args["action"] in ("create", "cleanup")) or (
        name == "codex_plans" and args["action"] in ("submit", "cancel"))
    key = args.get("request_id")
    if needs_operation and not key:
        raise BridgeError("This mutation requires a unique request_id", code="invalid_arguments")
    try:
        _check_selectors(name, args)
    except BridgeError:
        # Older brokers could store an uncertain outcome for these arguments.
        # Let operation() serve existing receipts, conflicts and tombstones.
        if not needs_operation or not service.store.db.execute(
                "SELECT 1 FROM operations WHERE id=? UNION ALL SELECT 1 FROM operation_tombstones WHERE id=? LIMIT 1",
                (key, key)).fetchone():
            raise
    if name == "codex_projects":
        return service.projects(**args)
    if name == "codex_get":
        return service.get(**args)
    if name == "codex_list":
        return service.list_tasks(**args)
    if name == "codex_requests":
        return service.request_page(**args)
    if name == "codex_respond":
        # An in-process check for issued forms. No tool argument can supply it.
        return await service.respond(**args, human=human, review_source=review_source, **({"guard": guard} if guard else {}))
    if name == "codex_review_request":
        request = service.public_request(service.review_request(args["request_id"]))
        # MCP frontends handle prompts. Direct calls have no form capability.
        if args.get("mode") == "prompt":
            return pending_review(request)
        return request_detail(request, args.get("offset"), args["limit"])
    method = getattr(service, name.removeprefix("codex_"))
    if needs_operation:
        call_args = dict(args)
        if name != "codex_start":
            call_args.pop("request_id")
        if name == "codex_queue":
            call_args["operation_id"] = key
        if name == "codex_interrupt" and guard is not None:
            # A Tasks write guard stays outside the public arguments and fingerprint.
            call_args["guard"] = guard
        # Only existing keys may use the old fingerprint with unused defaults.
        legacy_args = legacy_operation_arguments(name, args)
        return await service.operation(key, name, args, lambda: method(**call_args), legacy_args=legacy_args)
    args.pop("request_id", None)
    return await method(**args)
