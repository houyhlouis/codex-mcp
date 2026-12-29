"""Synthetic native messages for cases the captured fake flows do not emit.

These are validated against both generated experimental bundles. They are
kept separate from native-wire.json so they cannot be mistaken for a capture.
"""


from codex_local_mcp.contract import MCP_TOOL_PROGRESS


# Existing requests must still be exercised by the captured bridge flows.
# These three readers also need pin-specific shapes outside the shared wire.
HISTORY_READS = ("thread/items/read", "thread/images/read", "thread/metadata/list")


def native_samples(*, settings_environments, declared_fields=()):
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
    tool = {"type": "mcpToolCall", "id": "item", "server": "offline", "tool": "test", "arguments": {}}
    account = {"authMode": None, "planType": None}
    if "account/updated.reason" in declared_fields:
        account["reason"] = "workspaceRoutingReady"
    review = {**turn, "reviewId": "review", "targetItemId": "item", "startedAtMs": 1,
              "action": {"type": "applyPatch", "cwd": "/project", "files": ["file"]}}
    notifications = {
        "account/updated": account,
        "account/login/completed": {"success": False, "error": None, "loginId": None},
        "item/started": {**turn, "item": {**tool, "status": "inProgress"}, "startedAtMs": 1},
        MCP_TOOL_PROGRESS: {**item, "message": "Processing input"},
        "item/completed": {**turn, "item": {**tool, "status": "completed"}, "completedAtMs": 2},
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
    policy = {"modelProvider": "offline", "allowedApprovalPolicies": ["on-request"],
              "allowedApprovalsReviewers": ["user"], "allowedSandboxModes": ["read-only"]}
    if "configRequirements/read.requirements.allowedModelProviders" in declared_fields:
        policy.update(allowedModelProviders=["offline"], allowLocal=True)
    params = {"cursor": "1", "limit": 1}
    if "model/list.modelProvider" in declared_fields:
        params.update(modelProvider="offline")
    catalog = {"data": [{"id": "offline", "model": "offline", "displayName": "Offline", "hidden": False,
        "description": "Synthetic model", "isDefault": True, "inputModalities": ["text"],
        "defaultReasoningEffort": "low", "supportedReasoningEfforts": [
            {"reasoningEffort": "low", "description": "Fixture effort"}]}], "nextCursor": None}
    for number, (method, request, reply) in enumerate((
            ("configRequirements/read", None, {"requirements": policy}), ("model/list", params, catalog)), 103):
        frames.extend([
            {"direction": "outbound", "message": {"id": number, "method": method, "params": request}},
            {"direction": "inbound", "reply_to": method, "message": {"id": number, "result": reply}},
        ])
    frames.extend(history_samples(declared_fields))
    return {"messages": frames}


def history_samples(declared):
    """Paired, scoped requests and replies. Use flags only where declared."""
    thread = {"threadId": "thread"}
    turn = {**thread, "turnId": "turn"}
    saved = [
        {"type": "commandExecution", "id": "command", "status": "completed", "command": "echo saved",
         "cwd": "/project", "commandActions": [], "exitCode": 0, "aggregatedOutput": "saved"},
        {"type": "mcpToolCall", "id": "tool", "server": "offline", "tool": "test", "status": "completed",
         "arguments": {}, "result": {"content": [{"type": "text", "text": "saved"}]}},
    ]
    original = [{"turnId": "turn", "item": item} for item in saved]
    frames = []

    def exchange(method, params, result=None):
        number = 200 + len(frames)
        reply = {"result": result} if result is not None else {"error": {"code": -32602, "message": "Invalid params"}}
        frames.extend([
            {"direction": "outbound", "message": {"id": number, "method": method, "params": params}},
            {"direction": "inbound", "reply_to": method, "message": {"id": number, **reply}},
        ])

    ref = {"turnId": "turn", "itemId": "user", "index": 1, "sourceKey": "message:0"}
    for method in ("thread/items/list", "thread/items/read"):
        params = dict(turn)
        if method == "thread/items/list":
            params.update(limit=3, sortDirection="asc")
            if method + ".cursor.itemId" in declared:
                params["cursor"] = {"type": "item", "itemId": "earlier"}
        else:
            params["itemIds"] = ["user", "command", "tool"]
        rows = list(original)
        if method + ".deferOutput" in declared:
            params["deferOutput"] = {"commandExecution": True, "mcpToolCall": True}
            if method + ".data.*.outputDeferred" in declared:
                rows = [{"turnId": "turn", "item": {**item, field: None}, "outputDeferred": True}
                        for item, field in zip(saved, ("aggregatedOutput", "result"))]
        if method + ".deferImages" in declared:
            params["deferImages"] = True
            rows.append({"turnId": "turn", "item": {"id": "user", "type": "userMessage", "content": [
                {"type": "text", "text": "input", "text_elements": []}, {"type": "image", "imageRef": ref}]}})
        exchange(method, params, {"data": rows})
    exchange("thread/items/read", {**turn, "itemIds": ["tool", "command"]}, {"data": original})
    exchange("thread/items/read", {**turn, "itemIds": ["missing"]}, {"data": []})
    exchange("thread/items/read", {**turn, "itemIds": ["unknown"]})
    image = {**thread, **ref}
    exchange("thread/images/read", image, {"url": "data:image/png;base64,AA=="})
    exchange("thread/images/read", {**turn, "itemId": "generated", "index": 0}, {"result": "AA=="})
    exchange("thread/images/read", image)
    fact = {"turnId": "turn", "sourceItemId": "command", "firstSeenOrdinal": 1, "record": {"type": "command"}}
    query = {**turn, "limit": 1}
    exchange("thread/metadata/list", query, {"data": [fact], "nextCursor": "more", "unavailableTurnIds": []})
    exchange("thread/metadata/list", {**query, "cursor": "more"}, {"data": [], "unavailableTurnIds": ["turn"]})
    exchange("thread/metadata/list", query)
    for view in ("summary", "notLoaded"):
        options = {"deferImages": True} if view == "summary" and "thread/turns/list.deferImages" in declared else {}
        header = {"id": "turn", "status": "completed", "items": []}
        if "thread/turns/list.data.*.itemsView" in declared:
            header["itemsView"] = view
        pages = [{}]
        if "thread/turns/list.data.*.metadata" in declared:
            pages = [{"metadata": data} for data in (None, {"data": []}, {"data": [fact], "nextCursor": "more"})]
        for page in pages:
            exchange("thread/turns/list", {**thread, "limit": 1, "itemsView": view, **options},
                     {"data": [{**header, **page}]})
    return frames
