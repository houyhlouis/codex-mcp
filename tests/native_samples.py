"""Synthetic native messages for cases the captured fake flows do not emit.

These are validated against both generated experimental bundles. They are
kept separate from native-wire.json so they cannot be mistaken for a capture.
"""


def native_samples(*, settings_environments):
    usage = {"inputTokens": 2, "cachedInputTokens": 1, "outputTokens": 1,
             "reasoningOutputTokens": 0, "totalTokens": 3}
    settings = {"cwd": "/project", "model": "offline", "modelProvider": "offline",
                "approvalPolicy": "on-request", "approvalsReviewer": "user",
                "activePermissionProfile": {"id": "local_mcp_read_fixture"},
                "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
                "collaborationMode": {"mode": "default", "settings": {"model": "offline"}}}
    # 0.167.0 sends a partial snapshot. Never invent environment evidence.
    if settings_environments:
        settings["environments"] = [{"environmentId": "local", "cwd": "/project",
                                     "runtimeWorkspaceRoots": ["/project"]}]
    thread = {"threadId": "thread"}
    turn = {**thread, "turnId": "turn"}
    item = {**turn, "itemId": "item"}
    review = {**turn, "reviewId": "review", "targetItemId": "item", "startedAtMs": 1,
              "action": {"type": "applyPatch", "cwd": "/project", "files": ["file"]}}
    notifications = {
        "error": {**turn, "error": {"message": "failed"}, "willRetry": False},
        "item/fileChange/patchUpdated": {**item, "changes": [
            {"path": "file", "kind": {"type": "add"}, "diff": "+text"}]},
        "thread/status/changed": {**thread, "status": {"type": "notLoaded"}},
        "thread/closed": thread,
        "thread/settings/updated": {**thread, "threadSettings": settings},
        "thread/archived": thread,
        "thread/unarchived": thread,
        "thread/deleted": thread,
        "thread/queue/changed": thread,
        "thread/goal/updated": {**turn, "goal": {**thread, "objective": "offline", "status": "paused",
            "tokensUsed": 0, "timeUsedSeconds": 0, "createdAt": 1, "updatedAt": 2}},
        "thread/goal/cleared": thread,
        "thread/tokenUsage/updated": {**turn, "tokenUsage": {"last": usage, "total": usage}},
        "item/commandExecution/outputDelta": {**item, "delta": "output"},
        "item/reasoning/summaryTextDelta": {**item, "delta": "summary", "summaryIndex": 0},
        "item/autoApprovalReview/started": {**review, "review": {"status": "inProgress"}},
        "item/autoApprovalReview/completed": {**review, "completedAtMs": 2, "decisionSource": "agent",
                                               "review": {"status": "denied"}},
        "autoApprovalReview/strictReviewRequired": {**turn, "startedAtMs": 1},
        "warning": {"message": "warning"},
        "configWarning": {"summary": "configuration warning"},
        "deprecationNotice": {"summary": "deprecated"},
    }
    frames = [{"direction": "inbound", "message": {"method": name, "params": params}}
              for name, params in notifications.items()]
    frames.extend([
        {"direction": "inbound", "message": {"id": 101, "method": "mcpServer/elicitation/request",
            "params": {**turn, "mode": "form", "serverName": "offline", "message": "Select a label",
                       "requestedSchema": {"type": "object", "properties": {"label": {"type": "string"}}}}}},
        {"direction": "outbound", "message": {"id": 101, "result": {"action": "decline", "content": None}}},
        {"direction": "inbound", "message": {"id": 102, "method": "item/commandExecution/requestApproval",
            "params": {**item, "kind": "humanCommand", "approvalId": "approval", "startedAtMs": 1,
                       "command": "echo offline", "cwd": "/project"}}},
        {"direction": "outbound", "message": {"id": 102, "error": {"code": -32601,
            "message": "Mandatory human command checkpoints are disabled. Use an interactive Codex client."}}},
    ])
    return {"messages": frames}
