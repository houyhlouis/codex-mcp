"""Native and legacy MCP compatibility policy; no version replaces safety checks."""

import re
from dataclasses import dataclass

CODEX_MIN_VERSION = "0.167.0"
CODEX_TESTED_VERSIONS = ("0.167.0", "0.180.0")
NATIVE_HUMAN_APPROVAL = "disabled"
MCP_TOOL_PROGRESS = "item/mcpToolCall/progress"
# Native initialize accepts literal method names only. Never suppress a
# lifecycle, accounting, permission, proposal, or tool-progress signal.
OPT_OUT_NOTIFICATIONS = ("item/reasoning/textDelta", "thread/realtime/outputAudio/delta")
MCP_LEGACY_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
MCP_MODERN_VERSION = "2026-07-28"
MCP_VERSIONS = (*MCP_LEGACY_VERSIONS, MCP_MODERN_VERSION)
MCP_TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
# One compact tools/list result. Tests keep 400 bytes free after modern
# metadata and check complete frames against a 64 KiB client reader.
# The 0.6 repair increased local o200k_base estimates for Codex 0.180.0
# tools + instructions from 7565 to 7847 (full) and 4348 to 4427 (core).
# Real workflow token costs require separate provider measurements.
MCP_LEGACY_CATALOG_BUDGET = 45056  # Revisions without outputSchema
MCP_MODERN_CATALOG_BUDGET = 61440
REQUIRED, OPTIONAL = "required", "optional"

# Required failures must never trigger a fallback to weaker scope enforcement.
NATIVE_METHODS = dict.fromkeys((
    "initialize", "config/read", "configRequirements/read", "model/list", "thread/start", "thread/resume",
    "thread/read", "thread/turns/list", "thread/items/list", "turn/start",
    "turn/steer", "turn/interrupt",
), REQUIRED)
NATIVE_METHODS.update(dict.fromkeys((
    "account/read", "account/rateLimits/read", "collaborationMode/list",
    "permissionProfile/list", "skills/list", "thread/list", "thread/loaded/list", "thread/fork",
    "thread/name/set", "thread/archive", "thread/unarchive", "thread/delete",
    "thread/settings/update", "turn/settings/update", "thread/compact/start",
    "thread/revert", "review/start", "thread/queue/add", "thread/queue/list",
    "thread/queue/update", "thread/queue/delete", "thread/queue/reorder",
    "thread/queue/start", "thread/backgroundTerminals/list",
    "thread/backgroundTerminals/terminate", "thread/backgroundTerminals/clean",
    "thread/goal/set", "thread/goal/get", "thread/goal/clear",
    "thread/items/read", "thread/images/read", "thread/metadata/list",
), OPTIONAL))

REVIEWED_METHOD_LIMITS = {
    "0.167.0": ("thread/images/read", "thread/metadata/list"),
    "0.180.0": (),
}
OPTIONAL_METHOD_GUIDANCE = {
    "thread/items/read": "Read a smaller item page or restart the broker with a tested Codex build",
    "thread/images/read": "Read inline images or upgrade to Codex 0.180.0 and restart the broker",
    "thread/metadata/list": "Read the original items or upgrade to Codex 0.180.0 and restart the broker",
}

# Only these calls can be dismissed as observations for operation delivery.
# Unknown methods, server responses and new controls default to writes.
NATIVE_OBSERVATIONS = frozenset({
    "initialize", "initialized", "config/read", "configRequirements/read", "account/read", "account/rateLimits/read",
    "model/list", "collaborationMode/list", "permissionProfile/list", "skills/list",
    "thread/list", "thread/loaded/list", "thread/read", "thread/turns/list", "thread/items/list",
    "thread/items/read", "thread/images/read", "thread/metadata/list",
    "thread/goal/get", "thread/queue/list", "thread/backgroundTerminals/list",
})

# A rejected field does not establish that the method is absent. These
# limitations are reported without retrying a broader read or a write.
_HISTORY_GUIDANCE = "Use a smaller history page or upgrade Codex and restart the broker"
_SCOPE_GUIDANCE = "Keep the requested scope and upgrade Codex before restarting the broker"
OPTIONAL_NATIVE_PARAMETERS = {
    "model/list": {"modelProvider": ("string", "Use Codex 0.180.0 for provider selection and restart the broker")},
    "thread/list": {
        "currentAccountOnly": ("boolean", "Upgrade to Codex 0.180.0 for account filtering and restart the broker"),
        "includedThreadIds": ("array", "Upgrade to Codex 0.180.0 for filtered session verification and restart the broker"),
        "ancestorThreadId": ("string", _SCOPE_GUIDANCE),
        "sourceKinds": ("array", _SCOPE_GUIDANCE),
        "archived": ("boolean", _SCOPE_GUIDANCE),
    },
    "thread/items/list": {"deferImages": ("boolean", _HISTORY_GUIDANCE),
                          "deferOutput": ("object", _HISTORY_GUIDANCE),
                          "cursor": ("string", "Restart the history query on a tested Codex build")},
    "thread/items/read": {"deferImages": ("boolean", _HISTORY_GUIDANCE),
                           "deferOutput": ("object", _HISTORY_GUIDANCE)},
    "thread/turns/list": {"deferImages": ("boolean", _HISTORY_GUIDANCE),
                          "itemsView": ("string", "Upgrade Codex for turn summaries and restart the broker")},
    "skills/list": {"forceReload": ("boolean", "Use a tested Codex build with skill discovery and restart the broker")},
    "review/start": {"delivery": ("string", "Upgrade Codex for inline review and restart the broker")},
}

# Discovery only. Schema support never authorizes sending a capability or
# trusting a particular settings snapshot.
OPTIONAL_NATIVE_FIELDS = {
    **{f"outbound:request:{method}": fields for method, fields in OPTIONAL_NATIVE_PARAMETERS.items()},
    "outbound:request:thread/items/list": {
        **OPTIONAL_NATIVE_PARAMETERS["thread/items/list"],
        "cursor.itemId": ("string", "Use the opaque item continuation instead of an item anchor")},
    "outbound:request:initialize": {
        "capabilities.requiredHumanApproval": ("boolean", "Keep human-only checkpoints disabled and use an interactive Codex client"),
        "capabilities.optOutNotificationMethods": ("array", "Keep filtering redundant streams locally"),
    },
    "inbound:notification:thread/settings/updated": {
        "threadSettings.environments": ("array", "Resume to reverify scope after a partial settings update")},
    "inbound:notification:account/updated": {
        "reason": ("string", "Refresh account-scoped discovery after every account update")},
    "inbound:response:configRequirements/read": {
        "requirements.allowLocal": ("boolean", "Check local-session requirements with an administrator"),
        "requirements.allowedModelProviders": ("array", "Check provider restrictions with an administrator")},
    "inbound:response:thread/turns/list": {
        "data.*.metadata": ("object", "Read the original items for turns without saved metadata"),
        "data.*.itemsView": ("string", "Read the original items before treating a turn as complete")},
    **{f"inbound:response:{method}": {
        "data.*.outputDeferred": ("boolean", "Use smaller history pages and check the original output")}
       for method in ("thread/items/list", "thread/items/read")},
}
OPTIONAL_FIELD_GUIDANCE = {f"{key.split(':')[2]}.{field}": advice
                           for key, fields in OPTIONAL_NATIVE_FIELDS.items()
                           for field, (_, advice) in fields.items()}

# The checker compares these lists with generated declarations on every
# pinned run. Observed field refusals are tracked separately per connection.
REVIEWED_FIELD_LIMITS = {
    "0.167.0": ("account/updated.reason", "configRequirements/read.requirements.allowLocal",
                "configRequirements/read.requirements.allowedModelProviders", "model/list.modelProvider",
                "thread/items/list.data.*.outputDeferred", "thread/items/list.deferImages",
                "thread/items/list.deferOutput", "thread/items/read.data.*.outputDeferred", "thread/items/read.deferImages",
                "thread/items/read.deferOutput", "thread/list.currentAccountOnly", "thread/list.includedThreadIds",
                "thread/settings/updated.threadSettings.environments", "thread/turns/list.data.*.metadata",
                "thread/turns/list.deferImages"),
    "0.180.0": (),
}


NATIVE_NOTIFICATIONS = dict.fromkeys((
    "initialized", "thread/started", "turn/started", "turn/completed",
    "thread/status/changed", "thread/closed", "thread/settings/updated",
    "item/started", "item/completed", "item/fileChange/patchUpdated", "serverRequest/resolved", "error",
), REQUIRED)
NATIVE_NOTIFICATIONS.update(dict.fromkeys((
    "account/updated", "account/login/completed", MCP_TOOL_PROGRESS,
    "thread/archived", "thread/unarchived", "thread/deleted",
    "thread/queue/changed", "thread/goal/updated", "thread/goal/cleared",
    "thread/tokenUsage/updated", "turn/diff/updated",
    "turn/plan/updated", "item/agentMessage/delta", "item/reasoning/textDelta",
    "item/commandExecution/outputDelta", "item/reasoning/summaryTextDelta",
    "item/autoApprovalReview/started", "item/autoApprovalReview/completed",
    "autoApprovalReview/strictReviewRequired", "warning", "configWarning",
    "deprecationNotice",
), OPTIONAL))
NATIVE_NOTIFICATION_PREFIXES = {"codex/event/": OPTIONAL, "item/autoApprovalReview/": OPTIONAL,
                                "autoApprovalReview/": OPTIONAL}

# Unknown notifications and every server request are protected by default.
# Item/proposal updates, diffs, plans and lifecycle events are never replaceable.
REPLACEABLE_PROGRESS = frozenset({
    "item/agentMessage/delta", "item/commandExecution/outputDelta",
    "item/reasoning/textDelta", "item/reasoning/summaryTextDelta",
    "thread/tokenUsage/updated",
})

# Unknown server requests still receive an error and never grant permission.
NATIVE_SERVER_REQUESTS = dict.fromkeys((
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval",
    "item/permissions/requestApproval", "item/tool/requestUserInput", "item/tool/call",
), REQUIRED)
NATIVE_SERVER_REQUESTS["mcpServer/elicitation/request"] = OPTIONAL
NATIVE_FORM_REQUESTS = {
    "item/tool/requestUserInput": "user_input",
    "mcpServer/elicitation/request": "elicitation",
}
SERVER_RESPONSE_SCHEMAS = {
    "item/commandExecution/requestApproval": "CommandExecutionRequestApprovalResponse",
    "item/fileChange/requestApproval": "FileChangeRequestApprovalResponse",
    "item/permissions/requestApproval": "PermissionsRequestApprovalResponse",
    "item/tool/requestUserInput": "ToolRequestUserInputResponse",
    "item/tool/call": "DynamicToolCallResponse",
    "mcpServer/elicitation/request": "McpServerElicitationRequestResponse",
}

NATIVE_RESPONSE_SCHEMAS = {
    "initialize": "InitializeResponse", "config/read": "ConfigReadResponse", "model/list": "ModelListResponse",
    "configRequirements/read": "ConfigRequirementsReadResponse",
    "account/read": "GetAccountResponse", "account/rateLimits/read": "GetAccountRateLimitsResponse",
    "collaborationMode/list": "CollaborationModeListResponse", "permissionProfile/list": "PermissionProfileListResponse",
    "skills/list": "SkillsListResponse", "thread/start": "ThreadStartResponse", "thread/resume": "ThreadResumeResponse",
    "thread/read": "ThreadReadResponse", "thread/list": "ThreadListResponse", "thread/loaded/list": "ThreadLoadedListResponse", "thread/fork": "ThreadForkResponse",
    "thread/name/set": "ThreadSetNameResponse", "thread/archive": "ThreadArchiveResponse", "thread/unarchive": "ThreadUnarchiveResponse",
    "thread/delete": "ThreadDeleteResponse", "thread/settings/update": "ThreadSettingsUpdateResponse",
    "turn/settings/update": "TurnSettingsUpdateResponse", "thread/compact/start": "ThreadCompactStartResponse",
    "thread/revert": "ThreadRevertResponse", "review/start": "ReviewStartResponse",
    "thread/turns/list": "ThreadTurnsListResponse", "thread/items/list": "ThreadItemsListResponse",
    "thread/items/read": "ThreadItemsReadResponse", "thread/images/read": "ThreadImageReadResponse",
    "thread/metadata/list": "ThreadMetadataListResponse",
    "turn/start": "TurnStartResponse", "turn/steer": "TurnSteerResponse", "turn/interrupt": "TurnInterruptResponse",
    "thread/queue/add": "ThreadQueueAddResponse", "thread/queue/list": "ThreadQueueListResponse",
    "thread/queue/update": "ThreadQueueUpdateResponse", "thread/queue/delete": "ThreadQueueDeleteResponse",
    "thread/queue/reorder": "ThreadQueueReorderResponse", "thread/queue/start": "ThreadQueueStartResponse",
    "thread/backgroundTerminals/list": "ThreadBackgroundTerminalsListResponse",
    "thread/backgroundTerminals/terminate": "ThreadBackgroundTerminalsTerminateResponse",
    "thread/backgroundTerminals/clean": "ThreadBackgroundTerminalsCleanResponse",
    "thread/goal/set": "ThreadGoalSetResponse", "thread/goal/get": "ThreadGoalGetResponse", "thread/goal/clear": "ThreadGoalClearResponse",
}

def _nested_fields(prefix, fields):
    return {("?" if name.startswith("?") else "") + prefix + "." + name.lstrip("?"): kinds
            for name, kinds in fields.items()}


_THREAD_FIELDS = {
    "id": "string", "sessionId": "string", "cwd": "string", "status.type": "string", "ephemeral": "boolean",
    "?modelProvider": "string", "?model": "string|null", "?reasoningEffort": "string|null",
    "source": "string|object", "?source.custom": "string", "?source.subAgent": "string|object",
    "?source.subAgent.thread_spawn.parent_thread_id": "string", "?parentThreadId": "string|null",
    "?forkedFromId": "string|null", "?canAcceptDirectInput": "boolean|null", "?name": "string|null",
    "?environments": "array|null", "?environments.*.environmentId": "string", "?environments.*.cwd": "string",
    "?environments.*.runtimeWorkspaceRoots": "array", "?environments.*.runtimeWorkspaceRoots.*": "string",
}
_PERMISSION_FIELDS = {
    "?network": "object|null", "?network.enabled": "boolean|null", "?fileSystem": "object|null",
    "?fileSystem.read": "array|null", "?fileSystem.write": "array|null", "?fileSystem.entries": "array|null",
    "?fileSystem.read.*": "string", "?fileSystem.write.*": "string", "?fileSystem.entries.*": "object",
    "?fileSystem.entries.*.access": "string", "?fileSystem.entries.*.path.type": "string",
    "?fileSystem.entries.*.path.path": "string",
}


# Canonical native fields read by the event/request handlers. A '?' prefix
# means the handler accepts an absent value. Generic fallback aliases and
# bridge-derived fields (for example proposedChanges) are not native inputs.
INBOUND_FIELDS = {
    "account/updated": {"?authMode": "string|null", "?planType": "string|null"},
    "account/login/completed": {"success": "boolean", "?error": "string|null", "?loginId": "string|null",
                                "?onboardingEntrypoint": "string|null"},
    MCP_TOOL_PROGRESS: {"threadId": "string", "turnId": "string", "itemId": "string", "message": "string"},
    "thread/started": {**_nested_fields("thread", _THREAD_FIELDS), "thread.status": "object",
                       "?thread.agentNickname": "string|null", "?thread.agentRole": "string|null"},
    "thread/status/changed": {"threadId": "string", "status.type": "string"},
    "thread/closed": {"threadId": "string"},
    "thread/settings/updated": {"threadId": "string", "threadSettings": "object",
        "threadSettings.cwd": "string", "threadSettings.approvalPolicy": "string|object",
        "threadSettings.approvalsReviewer": "string", "?threadSettings.activePermissionProfile": "object|null",
        "?threadSettings.activePermissionProfile.id": "string", "?threadSettings.activePermissionProfile.extends": "string|null",
        "threadSettings.sandboxPolicy.type": "string", "?threadSettings.sandboxPolicy.networkAccess": "boolean|string",
        "?threadSettings.sandboxPolicy.writableRoots": "array", "?threadSettings.sandboxPolicy.writableRoots.*": "string",
        "?threadSettings.sandboxPolicy.excludeTmpdirEnvVar": "boolean", "?threadSettings.sandboxPolicy.excludeSlashTmp": "boolean",
        "threadSettings.model": "string", "threadSettings.modelProvider": "string",
        "?threadSettings.serviceTier": "string|null", "?threadSettings.effort": "string|null",
        "threadSettings.collaborationMode.mode": "string", "threadSettings.collaborationMode.settings": "object"},
    "thread/archived": {"threadId": "string"},
    "thread/unarchived": {"threadId": "string"},
    "thread/deleted": {"threadId": "string"},
    "thread/queue/changed": {"threadId": "string"},
    "thread/goal/updated": {"threadId": "string", "?turnId": "string|null", "goal.threadId": "string"},
    "thread/goal/cleared": {"threadId": "string"},
    "thread/tokenUsage/updated": {"threadId": "string", "?turnId": "string", "tokenUsage": "object",
                                  "?tokenUsage.total.totalTokens": "integer"},
    "turn/started": {"threadId": "string", "turn.id": "string", "?turn.rootTurnId": "string|null"},
    "turn/completed": {"threadId": "string", "turn.id": "string", "?turn.rootTurnId": "string|null", "turn.status": "string", "?turn.error": "object|null"},
    "turn/plan/updated": {"threadId": "string", "turnId": "string", "plan": "array",
                          "plan.*.step": "string", "plan.*.status": "string"},
    "turn/diff/updated": {"threadId": "string", "turnId": "string", "diff": "string"},
    "item/started": {"threadId": "string", "turnId": "string", "item.id": "string", "item.type": "string"},
    "item/completed": {"threadId": "string", "turnId": "string", "item.id": "string", "item.type": "string"},
    "item/fileChange/patchUpdated": {"threadId": "string", "turnId": "string", "itemId": "string", "changes": "array",
        "changes.*.path": "string", "changes.*.kind.type": "string", "?changes.*.kind.move_path": "string|null",
        "changes.*.diff": "string"},
    "item/agentMessage/delta": {"threadId": "string", "turnId": "string", "itemId": "string", "delta": "string"},
    "item/reasoning/textDelta": {"threadId": "string", "turnId": "string"},
    "item/commandExecution/outputDelta": {"threadId": "string", "turnId": "string", "itemId": "string", "delta": "string"},
    "item/reasoning/summaryTextDelta": {"threadId": "string", "turnId": "string", "itemId": "string", "delta": "string"},
    "item/autoApprovalReview/started": {"threadId": "string", "turnId": "string", "reviewId": "string",
        "action.type": "string", "review.status": "string", "?targetItemId": "string|null"},
    "item/autoApprovalReview/completed": {"threadId": "string", "turnId": "string", "reviewId": "string",
        "action.type": "string", "review.status": "string", "?targetItemId": "string|null", "decisionSource": "string"},
    "autoApprovalReview/strictReviewRequired": {"threadId": "string", "turnId": "string"},
    "warning": {"?threadId": "string|null", "message": "string"},
    "configWarning": {"summary": "string", "?details": "string|null"},
    "deprecationNotice": {"summary": "string", "?details": "string|null"},
    "serverRequest/resolved": {"threadId": "string", "requestId": "string|integer"},
    "item/commandExecution/requestApproval": {"threadId": "string", "turnId": "string", "itemId": "string",
        "?kind": "string", "?approvalId": "string|null", "?environmentId": "string|null",
        "?networkApprovalContext": "object|null", "?networkApprovalContext.host": "string",
        "?networkApprovalContext.protocol": "string", "?additionalPermissions": "object|null",
        **_nested_fields("additionalPermissions", _PERMISSION_FIELDS),
        "?command": "string|null", "?cwd": "string|null", "?availableDecisions": "array|null"},
    "item/fileChange/requestApproval": {"threadId": "string", "turnId": "string", "itemId": "string", "?grantRoot": "string|null"},
    "item/permissions/requestApproval": {"threadId": "string", "turnId": "string", "?itemId": "string",
        "?cwd": "string", "?environmentId": "string|null", "permissions": "object",
        **_nested_fields("permissions", _PERMISSION_FIELDS)},
    "item/tool/requestUserInput": {"threadId": "string", "turnId": "string", "itemId": "string", "isBlocking": "boolean",
        "questions": "array", "questions.*.id": "string", "questions.*.header": "string",
        "questions.*.question": "string", "?questions.*.options": "array|null", "?questions.*.isSecret": "boolean"},
    "item/tool/call": {"threadId": "string", "turnId": "string", "callId": "string", "tool": "string", "arguments": "object"},
    "mcpServer/elicitation/request": {"threadId": "string", "serverName": "string", "?mode": "string",
        "?requestedSchema": "object", "?message": "string"},
    "error": {"threadId": "string", "turnId": "string", "error.message": "string", "willRetry": "boolean"},
}
INBOUND_ITEM_FIELDS = {
    "agentMessage": {"text": "string"},
    "mcpToolCall": {"status": "string"},
    "commandExecution": {"command": "string", "cwd": "string", "status": "string",
                         "?exitCode": "integer|null", "?durationMs": "integer|null"},
    "fileChange": {"changes": "array", "changes.*.path": "string", "changes.*.kind": "object",
                   "changes.*.kind.type": "string", "?changes.*.kind.move_path": "string|null", "changes.*.diff": "string"},
}
INBOUND_OPTIONAL_EXTENSIONS = {"item/fileChange/requestApproval": {"availableDecisions": "array|null"}}


def _field_values(value, path):
    if not path:
        yield value
    elif path[0] == "*" and isinstance(value, list):
        for item in value:
            yield from _field_values(item, path[1:])
    elif isinstance(value, dict) and path[0] in value:
        yield from _field_values(value[path[0]], path[1:])
    else:
        yield _MISSING


_MISSING = object()
_JSON_TYPES = {str: "string", int: "integer", float: "number", bool: "boolean",
               dict: "object", list: "array", type(None): "null"}


def _fields_error(value, fields, prefix="params"):
    for field, expected in fields.items():
        optional, field = field.startswith("?"), field.lstrip("?")
        for item in _field_values(value, field.split(".")):
            if item is _MISSING and optional:
                continue
            if item is _MISSING or _JSON_TYPES.get(type(item)) not in expected.split("|"):
                return f"{prefix}.{field} must be {expected}"
    return None


# Check the response fields consumed by the bridge before any caller can
# interpret the result. Additional native metadata is forward-compatible.
_TURN_FIELDS = {"id": "string", "status": "string", "items": "array", "items.*": "object",
                "?rootTurnId": "string|null", "?error": "object|null"}
_QUEUE_FIELDS = {"id": "string", "clientUserMessageId": "string", "input": "array", "input.*": "object"}
_ITEM_ENTRY_FIELDS = {"turnId": "string", "item.id": "string", "item.type": "string",
                      "?startedAtMs": "integer|null", "?completedAtMs": "integer|null"}
_METADATA_FIELDS = {"data": "array", "?nextCursor": "string|null", "data.*.turnId": "string",
                    "data.*.firstSeenOrdinal": "integer", "data.*.record.type": "string",
                    "?data.*.sourceItemId": "string|null"}
_PAGE_FIELDS = {
    "model/list": {"id": "string", "model": "string", "isDefault": "boolean",
                   "defaultReasoningEffort": "string", "supportedReasoningEfforts": "array",
                   "supportedReasoningEfforts.*.reasoningEffort": "string", "?serviceTiers": "array",
                   "?serviceTiers.*.id": "string", "?inputModalities": "array", "?inputModalities.*": "string"},
    "thread/items/list": _ITEM_ENTRY_FIELDS,
    "thread/backgroundTerminals/list": {"processId": "string", "?osPid": "integer|null"},
    "skills/list": {"cwd": "string", "skills": "array", "skills.*.name": "string",
                    "skills.*.path": "string", "skills.*.enabled": "boolean"},
}
_RESULT_FIELDS = {
    "initialize": {"userAgent": "string", "codexHome": "string", "platformFamily": "string", "platformOs": "string"},
    "config/read": {"config": "object", "?config.mcp_servers": "object", "?config.windows": "object|null",
                    "?config.model_provider": "string|null", "?config.model": "string|null",
                    "?config.model_reasoning_effort": "string|null", "?config.service_tier": "string|null",
                    "?config.windows.sandbox": "string|null"},
    "configRequirements/read": {"requirements": "object|null", "?requirements.modelProvider": "string|null",
        "?requirements.allowedApprovalsReviewers": "array|null", "?requirements.allowedApprovalsReviewers.*": "string",
        "?requirements.allowedApprovalPolicies": "array|null", "?requirements.allowedSandboxModes": "array|null",
        "?requirements.allowedSandboxModes.*": "string", "?requirements.allowedPermissionProfiles": "object|null",
        "?requirements.autoReview": "object|null", "?requirements.autoReview.requiredOnModels": "array|null",
        "?requirements.autoReview.requiredOnModels.*": "string",
        "?requirements.models": "object|null", "?requirements.models.newThread": "object|null",
        "?requirements.models.newThread.model": "string|null", "?requirements.models.newThread.serviceTier": "string|null",
        "?requirements.models.newThread.modelReasoningEffort": "string|null"},
    "account/read": {"requiresOpenaiAuth": "boolean", "?account": "object|null", "?account.type": "string"},
    "account/rateLimits/read": {"rateLimits": "object"},
    "turn/settings/update": {"status": "string"},
    "turn/steer": {"turnId": "string"},
    "thread/queue/delete": {"deleted": "boolean"},
    "thread/backgroundTerminals/terminate": {"terminated": "boolean"},
    "thread/goal/clear": {"cleared": "boolean"},
    "thread/items/read": {"data": "array", **_nested_fields("data.*", _ITEM_ENTRY_FIELDS)},
    "thread/images/read": {"?url": "string", "?result": "string"},
    "thread/metadata/list": {**_METADATA_FIELDS, "unavailableTurnIds": "array", "unavailableTurnIds.*": "string"},
}
_SESSION_FIELDS = {
    "cwd": "string", "runtimeWorkspaceRoots": "array", "runtimeWorkspaceRoots.*": "string",
    "activePermissionProfile.id": "string", "?activePermissionProfile.extends": "string|null",
    "approvalPolicy": "string|object", "approvalsReviewer": "string",
    "model": "string", "modelProvider": "string", "?reasoningEffort": "string|null", "?serviceTier": "string|null",
    "sandbox.type": "string", "sandbox.networkAccess": "boolean", "?sandbox.writableRoots": "array",
    "?sandbox.writableRoots.*": "string", "?sandbox.excludeTmpdirEnvVar": "boolean", "?sandbox.excludeSlashTmp": "boolean",
    "thread.environments": "array", "thread.environments.*.environmentId": "string",
    "thread.environments.*.cwd": "string", "thread.environments.*.runtimeWorkspaceRoots": "array",
    "thread.environments.*.runtimeWorkspaceRoots.*": "string",
}


# The schema gate checks the same paths used at runtime, including paths in
# empty pages. Explicit empty acknowledgements have no fields to inspect.
NATIVE_RESPONSE_FIELDS = {
    **_RESULT_FIELDS,
    **dict.fromkeys(("thread/archive", "thread/delete", "thread/name/set", "thread/settings/update",
                     "thread/queue/reorder", "thread/compact/start", "thread/backgroundTerminals/clean",
                     "turn/interrupt"), {}),
    **{method: {"data": "array", "data.*": "string" if method == "thread/loaded/list" else "object",
                **({} if method in ("collaborationMode/list", "skills/list") else {"?nextCursor": "string|null"}),
                **_nested_fields("data.*", fields)}
       for method, fields in {**_PAGE_FIELDS, "thread/list": _THREAD_FIELDS, "thread/turns/list": _TURN_FIELDS,
                              "thread/queue/list": _QUEUE_FIELDS, "thread/loaded/list": {},
                              "collaborationMode/list": {}, "permissionProfile/list": {}}.items()},
    **{method: {**_nested_fields("thread", _THREAD_FIELDS),
                **(_SESSION_FIELDS if method in ("thread/start", "thread/resume", "thread/fork") else {})}
       for method in ("thread/start", "thread/resume", "thread/fork", "thread/read", "thread/unarchive", "thread/revert")},
    **dict.fromkeys(("thread/queue/add", "thread/queue/update"), _nested_fields("queuedSubmission", _QUEUE_FIELDS)),
    **dict.fromkeys(("turn/start", "thread/queue/start"), _nested_fields("turn", _TURN_FIELDS)),
    "review/start": {"reviewThreadId": "string", **_nested_fields("turn", _TURN_FIELDS)},
    "thread/goal/get": {"?goal": "object|null", "?goal.threadId": "string", "?goal.status": "string"},
    "thread/goal/set": {"goal.threadId": "string", "goal.status": "string"},
}


def _identity(value):
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


_HISTORY_PARAMS = {
    "thread/turns/list": {"threadId", "cursor", "sortDirection", "limit", "itemsView", "deferImages"},
    "thread/items/list": {"threadId", "turnId", "cursor", "sortDirection", "limit", "deferImages", "deferOutput"},
    "thread/items/read": {"threadId", "turnId", "itemIds", "deferImages", "deferOutput"},
    "thread/images/read": {"threadId", "turnId", "itemId", "index", "sourceKey"},
    "thread/metadata/list": {"threadId", "turnId", "cursor", "limit"},
}


def native_history_request_error(method, params):
    """Check bridge history scope and bounds before constructing a native frame."""
    if method not in _HISTORY_PARAMS:
        return None
    if not isinstance(params, dict) or params.keys() - _HISTORY_PARAMS[method] or not _identity(params.get("threadId")):
        return "invalid native history request or missing thread identity"
    cursor = params.get("cursor")
    anchor = isinstance(cursor, dict)
    scoped = (method in ("thread/items/read", "thread/images/read", "thread/metadata/list")
              or anchor or "deferOutput" in params or params.get("turnId") is not None)
    if scoped and not _identity(params.get("turnId")):
        return "native history requires a nonempty turn identity"
    if anchor:
        if (method != "thread/items/list" or set(cursor) != {"type", "itemId"}
                or cursor["type"] != "item" or not _identity(cursor["itemId"])):
            return "invalid item history anchor"
    elif cursor is not None and not _identity(cursor):
        return "invalid native history cursor"
    if "limit" in params:
        cap = 128 if method == "thread/metadata/list" else 2**32 - 1
        if type(params["limit"]) is not int or not 1 <= params["limit"] <= cap:
            return "invalid native history page size"
    if params.get("sortDirection", "asc") not in ("asc", "desc"):
        return "invalid native history sort direction"
    if params.get("itemsView", "summary") not in ("notLoaded", "summary", "full"):
        return "invalid native history view"
    if method == "thread/items/read":
        ids = params.get("itemIds")
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 100
                or not all(map(_identity, ids)) or len(set(ids)) != len(ids)):
            return "native item reads require 1 to 100 distinct item identities"
    if method == "thread/images/read":
        index = params.get("index")
        if (not _identity(params.get("itemId")) or type(index) is not int or not 0 <= index < 2**32
                or params.get("sourceKey") is not None and not _identity(params["sourceKey"])):
            return "invalid native image reference"
    if "deferImages" in params and type(params["deferImages"]) is not bool:
        return "deferImages must be a boolean"
    if "deferOutput" in params:
        flags = params["deferOutput"]
        if (not isinstance(flags, dict) or not flags or flags.keys() - {"commandExecution", "mcpToolCall"}
                or not all(type(value) is bool for value in flags.values())):
            return "invalid saved-output deferral options"
    return None


def _record_error(kind, record):
    fields = {"thread": _THREAD_FIELDS, "turn": _TURN_FIELDS, "queuedSubmission": _QUEUE_FIELDS}[kind]
    error = _fields_error(record, fields, kind)
    if error:
        return error
    if not _identity(record["id"]):
        return f"{kind}.id must be a nonempty string"
    if kind == "thread":
        if not _identity(record["sessionId"]) or not _identity(record["cwd"]):
            return "thread session identity or working directory is missing"
        if record["status"]["type"] not in ("notLoaded", "idle", "active", "systemError"):
            return "unknown thread status"
    elif kind == "turn":
        if record["status"] not in ("inProgress", "completed", "failed", "interrupted"):
            return "unknown turn status"
        if record.get("rootTurnId") is not None and not _identity(record["rootTurnId"]):
            return "turn.rootTurnId must be a nonempty string or null"
    elif not _identity(record["clientUserMessageId"]):
        return "queuedSubmission.clientUserMessageId must be a nonempty string"
    return None


def _page_error(method, result):
    error = _fields_error(result, {"data": "array", "?nextCursor": "string|null"}, "result")
    if error:
        return error
    kind = {"thread/list": "thread", "thread/turns/list": "turn", "thread/queue/list": "queuedSubmission"}.get(method)
    for entry in result["data"]:
        if method == "thread/loaded/list":
            if not _identity(entry):
                return "loaded thread id must be a nonempty string"
        elif not isinstance(entry, dict):
            return "result.data must contain objects"
        elif kind:
            error = _record_error(kind, entry)
        else:
            error = _fields_error(entry, _PAGE_FIELDS.get(method, {}), "result.data.*")
        if error:
            return error
    return None


def _history_source_conflict(record, thread, turn=None, item=None):
    # The native shapes omit many identity echoes. If supplied, an echo must
    # agree with the verified request and its containing turn or item.
    return any(name in record and (not _identity(expected) or record[name] != expected)
               for name, expected in (("threadId", thread), ("turnId", turn), ("itemId", item)))


def _history_item_conflict(item, thread, turn):
    item_id = item.get("id")
    if _history_source_conflict(item, thread, turn, item_id):
        return True
    if item.get("type") == "imageGeneration":
        parts = [item]
    elif item.get("type") == "userMessage" and isinstance(item.get("content"), list):
        parts = item["content"]
    else:
        return False
    for index, part in enumerate(parts):
        if not isinstance(part, dict) or "imageRef" not in part:
            continue
        ref = part["imageRef"]
        if (not isinstance(ref, dict) or not _identity(item_id) or ref.get("turnId") != turn
                or ref.get("itemId") != item_id or ref.get("threadId", thread) != thread
                or type(ref.get("index")) is not int or ref["index"] != index
                or ref.get("sourceKey") is not None and not _identity(ref["sourceKey"])):
            return True
    return False


def _metadata_error(page, thread, turn):
    error = _fields_error(page, _METADATA_FIELDS, "metadata")
    if error:
        return error
    if _history_source_conflict(page, thread, turn):
        return "metadata page identifies another source"
    for row in page["data"]:
        # There can be several facts from the same source item, including
        # completion facts with no source item at all.
        source = row.get("sourceItemId")
        if (source is not None and not _identity(source) or not _identity(row["record"]["type"])
                or _history_source_conflict(row, thread, turn, source)
                or _history_source_conflict(row["record"], thread, turn, source)):
            return "invalid metadata identity"
    return None


def _history_reply_error(method, params, result):
    error = native_history_request_error(method, params)
    if error:
        return error
    thread = params["threadId"]
    target = params.get("itemId")
    if method == "thread/items/read" and len(params["itemIds"]) == 1:
        target = params["itemIds"][0]
    if _history_source_conflict(result, thread, params.get("turnId"), target):
        return "history result identifies another source"
    if method == "thread/images/read":
        if len({"url", "result"} & result.keys()) != 1:
            return "image result requires exactly one of url or result"
        if (type(result.get("index", 0)) is not int or result.get("index", params["index"]) != params["index"]
                or "sourceKey" in result and result["sourceKey"] != params.get("sourceKey")):
            return "image result identifies another source"
        return None
    if method == "thread/metadata/list":
        if result["unavailableTurnIds"] not in ([], [params["turnId"]]):
            return "invalid unavailable metadata turn identities"
        return _metadata_error(result, thread, params["turnId"])
    if method == "thread/turns/list":
        for turn in result["data"]:
            if (_history_source_conflict(turn, thread, turn["id"])
                    or any(_history_item_conflict(item, thread, turn["id"]) for item in turn["items"])):
                return "turn history identifies another source"
            if turn.get("itemsView", "full") not in ("notLoaded", "summary", "full"):
                return "invalid turn itemsView"
            if turn.get("metadata") is not None:
                error = _metadata_error(turn["metadata"], thread, turn["id"])
                if error:
                    return error
        return None
    if method == "thread/items/read" and result.get("nextCursor") is not None:
        return "targeted item reads cannot have a continuation"
    seen = set()
    for row in result["data"]:
        turn, item = row["turnId"], row["item"]
        key = turn, item["id"]
        if (not _identity(turn) or not _identity(item["id"]) or not _identity(item["type"]) or key in seen
                or params.get("turnId") is not None and turn != params["turnId"]
                or _history_source_conflict(row, thread, turn, item["id"])
                or _history_item_conflict(item, thread, turn)
                or method == "thread/items/read" and item["id"] not in params["itemIds"]):
            return "unexpected or duplicate item identity"
        seen.add(key)
        if type(row.get("outputDeferred", False)) is not bool or (
                row.get("outputDeferred") and item["type"] not in ("commandExecution", "mcpToolCall")):
            return "invalid item output deferral"
    return None


def native_reply_error(method, params, message):
    """Validate a matched native reply. Neither malformed branch proves delivery."""
    if "method" in message or "params" in message or message.get("jsonrpc", "2.0") != "2.0":
        return "invalid response envelope"
    if ("result" in message) == ("error" in message):
        return "response must contain exactly one of result or error"
    if "error" in message:
        error = message["error"]
        if (not isinstance(error, dict) or type(error.get("code")) is not int
                or not -(2**63) <= error["code"] < 2**63 or not isinstance(error.get("message"), str)):
            return "error must contain an integer code and a string message"
        return None
    result = message["result"]
    if not isinstance(result, dict):
        return "result must be an object"
    if method.endswith("/list") and method != "thread/metadata/list":
        error = _page_error(method, result)
    else:
        error = _fields_error(result, _RESULT_FIELDS.get(method, {}), "result")
    if error:
        return error
    if method in _HISTORY_PARAMS:
        return _history_reply_error(method, params, result)
    if method in ("thread/start", "thread/resume", "thread/fork", "thread/read", "thread/unarchive", "thread/revert"):
        error = _record_error("thread", result.get("thread"))
        if error:
            return error
        if method not in ("thread/start", "thread/fork") and result["thread"]["id"] != params.get("threadId"):
            return "response identifies another thread"
        if method in ("thread/start", "thread/resume", "thread/fork"):
            return _fields_error(result, _SESSION_FIELDS, "result")
    elif method in ("turn/start", "review/start", "thread/queue/start") or (
            method == "thread/compact/start" and "turn" in result):
        if method == "review/start" and (not _identity(result.get("reviewThreadId"))
                or params.get("delivery") == "inline" and result["reviewThreadId"] != params.get("threadId")):
            return "missing or mismatched review thread identity"
        return _record_error("turn", result.get("turn"))
    elif method == "turn/steer":
        if not _identity(result["turnId"]) or result["turnId"] != params.get("expectedTurnId"):
            return "steering response identifies another turn"
    elif method == "turn/settings/update" and result["status"] not in ("applied", "targetUnavailable"):
        return "unknown turn settings status"
    elif method in ("thread/queue/add", "thread/queue/update"):
        record = result.get("queuedSubmission")
        error = _record_error("queuedSubmission", record)
        if error:
            return error
        if ((method.endswith("/add") and record["clientUserMessageId"] != params.get("clientUserMessageId"))
                or (method.endswith("/update") and record["id"] != params.get("queuedSubmissionId"))):
            return "queue response identifies another submission"
    elif method in ("thread/goal/get", "thread/goal/set"):
        goal = result.get("goal")
        if goal is None and method == "thread/goal/get":
            return None
        if (not isinstance(goal, dict) or goal.get("status") not in (
                "active", "paused", "blocked", "usageLimited", "budgetLimited", "complete")
                or not _identity(goal.get("threadId")) or goal["threadId"] != params.get("threadId")):
            return "invalid goal identity or status"
    return None


def native_message_error(message):
    """Check fields before handlers mutate state, without a schema dependency."""
    if not isinstance(message, dict) or not isinstance(message.get("method"), str) or not message["method"]:
        return "frame must contain a method string"
    method, params = message["method"], message.get("params", {})
    if not isinstance(params, dict):
        return "params must be an object"
    if method in NATIVE_FORM_REQUESTS and "id" not in message:
        # A callback without a reply target must not reach the notification journal.
        return "native form request is missing its request id"
    if "id" in message and type(message["id"]) not in (str, int):
        return "request id must be a string or integer"
    for field in ("threadId", "turnId"):
        if field in params and params[field] is not None and (not isinstance(params[field], str) or not params[field]):
            return f"params.{field} must be a nonempty string"
    for field in ("thread", "turn"):
        if field in params and not isinstance(params[field], dict):
            return f"params.{field} must be an object"
        if field in params and "id" in params[field] and (not isinstance(params[field]["id"], str) or not params[field]["id"]):
            return f"params.{field}.id must be a nonempty string"
    thread_id = params.get("threadId")
    nested_id = params.get("thread", {}).get("id")
    if thread_id and nested_id and thread_id != nested_id:
        return "thread identities disagree"
    turn = params.get("turn", {})
    if "rootTurnId" in turn and turn["rootTurnId"] is not None and (not isinstance(turn["rootTurnId"], str) or not turn["rootTurnId"]):
        return "params.turn.rootTurnId must be a nonempty string or null"
    if params.get("turnId") and turn.get("id") and params["turnId"] not in (turn["id"], turn.get("rootTurnId")):
        return "turn identities disagree"
    fields = INBOUND_FIELDS.get(method, {})
    # An owned thread/started notification needs only identity; adoption verifies
    # full scope through thread/resume. No fake-only metadata is invented here.
    if method == "thread/started":
        fields = {"thread.id": "string"}
    elif method == "mcpServer/elicitation/request":
        # serverName is display metadata; legacy relays may omit it.
        fields = {key: value for key, value in fields.items() if key != "serverName"}
    error = _fields_error(params, fields)
    if error:
        return error
    if method in (MCP_TOOL_PROGRESS, "account/updated", "account/login/completed") and "id" in message:
        return "notification cannot be a server request"
    if method == MCP_TOOL_PROGRESS and not all(_identity(params[k]) for k in ("threadId", "turnId", "itemId")):
        return "progress requires nonempty thread, turn and item identities"
    if method == "account/updated":
        return _fields_error(params, {"?reason": "string|null"})
    if "id" in message and method in NATIVE_SERVER_REQUESTS:
        error = _fields_error(params, {"?isBlocking": "boolean", **{
            "?" + field: expected for field, expected in INBOUND_OPTIONAL_EXTENSIONS.get(method, {}).items()}})
        if error:
            return error
        if method == "item/commandExecution/requestApproval" and params.get("networkApprovalContext") is not None:
            context = params["networkApprovalContext"]
            if not _identity(context.get("host")) or context.get("protocol") not in ("http", "https", "socks5Tcp", "socks5Udp"):
                return "invalid network approval context"
        if method == "mcpServer/elicitation/request" and params.get("mode") in ("form", "openai/form"):
            error = _fields_error(params, {"requestedSchema": "object"})
            if error:
                return error
    if method in ("turn/started", "turn/completed") and not params["turn"]["id"]:
        return "params.turn.id must be a nonempty string"
    if method == "turn/completed" and params["turn"]["status"] not in ("completed", "failed", "interrupted"):
        return "params.turn.status must be completed, failed or interrupted"
    if method in ("item/started", "item/completed"):
        item = params["item"]
        item_fields = INBOUND_ITEM_FIELDS.get(item["type"], {})
        if method == "item/completed" or item["type"] in ("fileChange", "mcpToolCall"):
            error = _fields_error(item, item_fields, "params.item")
            if error:
                return error
    if method == "thread/status/changed" and params["status"]["type"] not in ("notLoaded", "idle", "active", "systemError"):
        return "unknown thread status"
    if method == "thread/goal/updated" and params["goal"]["threadId"] != params["threadId"]:
        return "goal identifies another thread"
    if "id" in message and method == "item/tool/call" and params.get("tool") == "ask_parent":
        return _fields_error(params["arguments"], {"question": "string"}, "params.arguments")
    return None

# These acknowledgements are stricter than the generated schema's required list.
THREAD_SAFETY_FIELDS = ("activePermissionProfile", "cwd", "runtimeWorkspaceRoots", "approvalPolicy", "approvalsReviewer", "sandbox")
VERSION_REQUIRED = "Codex 0.167.0 or newer is required for the verified permission-profile protocol"
_VERSION = re.compile(
    r"(?:codex-cli[ \t]+)?(?P<version>"
    r"(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?)"
)


@dataclass(frozen=True)
class CodexVersion:
    version: str
    release: tuple[int, int, int]
    prerelease: tuple[str, ...]
    build: tuple[str, ...]


def parse_codex_version(value):
    match = _VERSION.fullmatch(value.strip()) if isinstance(value, str) else None
    if not match:
        raise ValueError(f"Unrecognised Codex version: {value!r}")
    prerelease = tuple(match["prerelease"].split(".")) if match["prerelease"] else ()
    if any(part.isdigit() and len(part) > 1 and part.startswith("0") for part in prerelease):
        raise ValueError(f"Unrecognised Codex version: {value!r}")
    build = tuple(match["build"].split(".")) if match["build"] else ()
    return CodexVersion(match["version"], tuple(int(match[key]) for key in ("major", "minor", "patch")),
                        prerelease, build)


def codex_compatibility(value):
    """Classify release families; prereleases of the minimum remain untested."""
    try:
        version = parse_codex_version(value)
    except ValueError as exc:
        return {"version": value, "status": "unsupported", "reason": f"{exc}. {VERSION_REQUIRED}"}
    if version.release < parse_codex_version(CODEX_MIN_VERSION).release:
        status, reason = "unsupported", VERSION_REQUIRED
    elif version.version in CODEX_TESTED_VERSIONS:
        status, reason = "tested", "Version is in the tested Codex set"
    elif version.prerelease:
        status, reason = "untested", "Prerelease; required thread safety acknowledgements must still pass"
    else:
        status, reason = "untested", "Version is outside the tested Codex set; required thread safety acknowledgements must still pass"
    result = {"version": value, "status": status, "reason": reason,
              "required_human_approval": NATIVE_HUMAN_APPROVAL}
    if status == "tested":
        absent = REVIEWED_METHOD_LIMITS[version.version]
        result["optional_methods_missing"] = list(absent)
        result["optional_method_guidance"] = {method: OPTIONAL_METHOD_GUIDANCE[method] for method in absent}
        missing = REVIEWED_FIELD_LIMITS[version.version]
        result["optional_fields_missing"] = list(missing)
        result["optional_field_guidance"] = {field: OPTIONAL_FIELD_GUIDANCE[field] for field in missing}
    return result


def native_supports(backend, method, field=None):
    """Allow a reviewed optional read or field unless this connection refused it."""
    try:
        pin = parse_codex_version(getattr(backend, "version", None)).version
    except ValueError:
        return False
    if (pin not in CODEX_TESTED_VERSIONS or method not in NATIVE_METHODS and method not in NATIVE_NOTIFICATIONS
            or method in REVIEWED_METHOD_LIMITS[pin] or method in getattr(backend, "unavailable_methods", ())):
        return False
    observed = getattr(backend, "compatibility", {}) or {}
    if method in observed.get("optional_methods_missing", ()):
        return False
    if field is None:
        return True
    name = f"{method}.{field}"
    missing = (*REVIEWED_FIELD_LIMITS[pin], *observed.get("optional_fields_missing", ()),
               *observed.get("unavailable_optional_fields", ()))
    return name in OPTIONAL_FIELD_GUIDANCE and not any(name == key or name.startswith(key + ".") for key in missing)


def method_unavailable(error, method=None):
    """Recognise method availability errors, never ordinary argument failures."""
    if not isinstance(error, dict):
        return False
    if error.get("code") == -32601:
        return True
    message = str(error.get("message", "")).strip()
    # Older native decoders can fail at the method discriminator. A rejected
    # parameter variant must never disable another call on this connection.
    if error.get("code") == -32600 and method in NATIVE_METHODS and message.startswith(
            f"Invalid request: unknown variant `{method}`, expected one of `initialize`,"):
        return True
    message = message.lower()
    if re.search(r"\b(?:method|request) (?:parameter|argument|field|id)\b", message):
        return False
    if message in ("unsupported", "not supported", "method not found"):
        return True
    return bool(re.search(r"\b(?:unsupported|unknown|unrecognised|unrecognized) (?:method|request)\b|"
                          r"\b(?:method|request|capability)(?: is)? (?:unsupported|not supported|unavailable|not available)\b",
                          message))


def unavailable_parameter(method, params, error):
    """Recognize only a named, supplied option in an explicit field refusal."""
    if not isinstance(error, dict) or error.get("code") not in (-32602, -32000):
        return None
    message = error.get("message")
    if not isinstance(message, str) or not isinstance(params, dict):
        return None
    # Match the entire named field. A nested name cannot disable its parent.
    key = r"""(?:[`'"]([\w.]+)[`'"]|(\w+(?:\.\w+)*))(?=$|[,;:\s]|\.$)"""
    for pattern in (r"\b(?:unsupported|unknown|unrecognised|unrecognized) (?:request )?"
                    r"(?:field|parameter|argument)\s*[:=]?\s*" + key,
                    r"\b(?:field|parameter|argument)\s+" + key + r"\s+(?:is )?(?:unsupported|not supported)\b"):
        match = re.search(pattern, message.strip(), re.I)
        if match:
            field = match.group(1) or match.group(2)
            if (method == "initialize" and field in ("optOutNotificationMethods", "capabilities.optOutNotificationMethods")
                    and isinstance(params.get("capabilities"), dict) and "optOutNotificationMethods" in params["capabilities"]):
                return "capabilities.optOutNotificationMethods"
            if field in params and field in OPTIONAL_NATIVE_PARAMETERS.get(method, {}):
                return field
    return None
