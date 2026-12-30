"""Content-free evidence of provider selection against the pinned 0.167 fake.

Every public arm runs on the same broker and fake. The floor cannot scope
model/list on the wire. Its configured provider must match the saved one.
A new peer or different fixture needs an independently reviewed transcript.
"""

from .protocol import compact


WORKDIR = "/fixture/parser"
PROVIDER = "test"
CONFIG = {"includeLayers": False}
PROJECT = {**CONFIG, "cwd": WORKDIR}
EFFECTIVE = {"model_provider": PROVIDER, "mcp_servers": {"unrelated": {"enabled": True}}}
SOURCES = ["cli", "vscode", "exec", "appServer"]
CHILDREN = ["subAgent", "subAgentThreadSpawn", "subAgentReview", "subAgentCompact", "subAgentOther"]
READS = {"config/read", "configRequirements/read", "model/list"}
THREADS = {"thread/start", "thread/resume", "thread/fork"}
SETTINGS = {"turn/start", "turn/settings/update", "thread/settings/update"}
MODEL_FIELDS = {"model", "modelProvider", "allowProviderModelFallback", "config", "effort",
                "serviceTier", "serviceTierForTurn", "collaborationMode", "modelProviders",
                "model_provider", "service_tier"}
# These fields belong to the existing identity, input, and grant observations.
# Compare every other parameter on a settings-bearing request. A new native
# override must never be discarded merely because the fixture ignores it.
GRANT_FIELDS = {"approvalPolicy", "approvalsReviewer", "permissions", "runtimeWorkspaceRoots", "cwd"}
CONTEXT_FIELDS = {
    "thread/start": GRANT_FIELDS | {"developerInstructions", "dynamicTools", "ephemeral", "historyMode"},
    "thread/resume": GRANT_FIELDS | {"developerInstructions", "excludeTurns", "threadId"},
    "thread/fork": GRANT_FIELDS | {"developerInstructions", "excludeTurns", "threadId", "ephemeral",
                                  "deferGoalContinuation", "lastTurnId"},
    "turn/start": GRANT_FIELDS | {"input", "threadId"},
    "thread/settings/update": {"threadId"},
    "turn/settings/update": {"threadId", "turnId"},
}
IMPORTS = {"import_session", "restricted_import"}
STARTUP = {"broker_status", "preflight", "preflight_start", "start_read_only", "submit"}
ADMISSION = {
    "start_read_only": "thread/start", "preflight_start": "thread/start", "submit": "thread/start",
    "fork": "thread/fork", "inspect_recovery": "thread/resume", **dict.fromkeys(IMPORTS, "thread/resume"),
    "steer": "turn/steer", "delegate_parent": "turn/steer", "active_delegate": "turn/steer",
    "follow_up": "turn/start", "idle_delegate": "turn/start", "native_review": "review/start",
    "goal": "thread/goal/set", "compact": "thread/compact/start", "queue_after": "thread/queue/add",
    "queue_update": "thread/queue/update", "queue_start": "thread/queue/start",
    "current": "turn/settings/update", "next": "thread/settings/update",
}


def saved(store, task_id):
    """Never copy an unexpected provider or model from durable state."""
    task = store.get("tasks", task_id) or {}
    if (task.get("native_model_provider") == PROVIDER and task.get("model") == "test-model"
            and task.get("service_tier") is None and (task.get("active_settings") or {}).get("service_tier") is None):
        return PROVIDER
    return None


def owner(store, rule, dispatch):
    target = dispatch["call"]["arguments"].get("task_id")
    if ADMISSION[rule] in THREADS:
        target = dispatch["result"].get("id", target)
    return saved(store, target)


def _page(params):
    cursor = params.get("cursor")
    return (type(params.get("limit")) is int and 1 <= params["limit"] <= 200
            and (cursor is None or isinstance(cursor, str) and cursor.isascii() and cursor.isdigit() and len(cursor) <= 3))


def _listing(params, project):
    if not _page(params) or type(params.get("archived")) is not bool:
        return None
    page = {k: params[k] for k in ("archived", "cursor", "limit") if k in params}
    if "ancestorThreadId" in params:
        parent = params["ancestorThreadId"]
        if parent not in ("native-T1", "native-P1", "native-root"):
            return None
        expected = {**page, "ancestorThreadId": parent, "sourceKinds": list(CHILDREN)}
    else:
        expected = {**page, "cwd": str(project), "modelProviders": [], "sourceKinds": list(SOURCES)}
    if "cursor" not in page or compact(params) != compact(expected):
        return None
    return {**expected, "cwd": WORKDIR} if "cwd" in expected else expected


def _settings(method, params, result):
    # No unrecognized provider, service tier, raw configuration, or instructions
    # belong in the record. Preserve only exact settings for these tiny fixtures.
    actual = {k: v for k, v in params.items() if k not in CONTEXT_FIELDS[method]}
    if method in THREADS:
        if (result.get("modelProvider") != PROVIDER or result.get("thread", {}).get("modelProvider") != PROVIDER
                or result.get("model") != "test-model" or result.get("serviceTier") is not None):
            return None
        if method == "thread/resume" and not actual:
            # Verifying stale child metadata does not select a new model.
            return {"saved": PROVIDER}
        expected = {"modelProvider": PROVIDER, "model": "test-model",
                    "config": {"model_reasoning_effort": "medium", 'mcp_servers."unrelated".enabled': False}}
        if method == "thread/start":
            expected["allowProviderModelFallback"] = False
        if compact(actual) != compact(expected) or result.get("reasoningEffort") != "medium":
            return None
        del expected["config"]
        return {**expected, "effort": "medium", "saved": PROVIDER}
    effort = "medium" if method == "turn/start" else "high"
    expected = {"model": "test-model", "effort": effort}
    if method != "turn/settings/update":
        expected["collaborationMode"] = {"mode": "default", "settings": {
            "model": "test-model", "reasoning_effort": effort, "developer_instructions": None}}
    return {"model": "test-model", "effort": effort} if compact(actual) == compact(expected) else None


def observe(method, params, result, project):
    """Project acknowledged requests and replies. Never record arbitrary native data."""
    if method == "config/read":
        if compact(result.get("config")) == compact(EFFECTIVE):
            for scope in (CONFIG, PROJECT):
                expected = {**scope, "cwd": str(project)} if "cwd" in scope else scope
                if compact(params) == compact(expected):
                    return {"config": dict(scope), "provider": PROVIDER}
        return {"config": None}
    if method == "configRequirements/read":
        if params is None and "requirements" in result and result["requirements"] is None:
            return {"requirements": {"params": None, "policy": None}}
        return {"requirements": None}
    if method == "model/list":
        return {"models": dict(params) if params.keys() == {"limit", "cursor"} and _page(params) else None}
    if method == "thread/list":
        valid = all(r.get("modelProvider") == PROVIDER for r in result["data"])
        return {"listing": _listing(params, project) if valid else None}
    if method == "skills/list":
        for reload in (True, False):
            if compact(params) == compact({"cwds": [str(project)], "forceReload": reload}):
                return {"skills": {"cwds": [WORKDIR], "forceReload": reload}}
        return {"skills": None}
    if method == "thread/read":
        thread = result.get("thread", {})
        valid = (params.keys() == {"threadId", "includeTurns"} and params["includeTurns"] is False
                 and thread.get("id") == params["threadId"] and thread.get("modelProvider") == PROVIDER)
        return {"provider": PROVIDER if valid else None}
    if method in THREADS | SETTINGS:
        return {"settings": _settings(method, params, result)}
    if isinstance(params, dict) and params.keys() & MODEL_FIELDS:
        return {"provider": None}
    return {}


FIELDS = {"config", "provider", "requirements", "models", "listing", "settings", "skills"}
PUBLIC = {"method", "ack", "rejection", "grant"} | FIELDS
IDENTITIES = {"thread", "turn", "request", "task", "threadId", "turnId", "expectedTurnId"}


def native_calls(records, *, stable=False):
    """Keep native scope and explicit rejections without arbitrary parameters."""
    trace = []
    keys = PUBLIC if stable else PUBLIC | IDENTITIES
    for record in records:
        entry = {k: v for k, v in record.items() if k in keys}
        if not stable:
            params = record.get("params") or {}
            entry.update({k: params[k] for k in ("threadId", "turnId", "expectedTurnId") if k in params})
        trace.append(entry)
    return trace


def _config(scope):
    return {"method": "config/read", "config": scope, "provider": PROVIDER, "ack": True}


def catalog(limit=100, cursor=None, *, project=True):
    return [_config(CONFIG), *([_config(PROJECT)] if project else []),
            {"method": "configRequirements/read", "requirements": {"params": None, "policy": None}, "ack": True},
            {"method": "model/list", "models": {"limit": limit, "cursor": cursor}, "ack": True}]


def pages(calls, rule, count, completed):
    """Public positions are opaque. Check the chain and each advertised continuation."""
    names = ["test-model", "small", *(f"model-{i}" for i in range(2, count))]
    size = 1 if rule == "model_pages" else 2
    cursor, seen = None, set()
    for i, call in enumerate(calls):
        args, result, tool = call["arguments"], call["evidence"], call["tool"]
        if (not call["ok"] or args.get("cursor") != cursor or args.get("limit") != size
                or [m["id"] for m in result["data"]] != names[i * size:(i + 1) * size]):
            return False
        cursor = result["nextCursor"]
        more = (i + 1) * size < count
        if more:
            if not isinstance(cursor, str) or not cursor or cursor.isdigit() or cursor in seen:
                return False
            seen.add(cursor)
        elif cursor is not None or i + 1 != len(calls):
            return False
        if more and tool != "codex_models":
            link = {"tool": tool, "arguments": {**args, "cursor": cursor}, "unit": "cursor"}
            if compact(result.get("next_reads")) != compact([link]):
                return False
        elif "next_reads" in result:
            return False
    return not completed or len(calls) * size == count


def transcript(rule, calls, windows, *, models=2, completed=False):
    """Apply the same checks during live scoring and replay, including early stops."""
    if rule in ("model_pages", "model_effort") and not pages(calls, rule, models, completed):
        return False
    if rule in ADMISSION:
        index = 1 if rule == "preflight_start" else 0
        if len(calls) > index and calls[index]["ok"] and calls[-1]["state"].get("provider") != PROVIDER:
            return False
    return all(verify(rule, c, i, windows) for i, c in enumerate(calls, 1))


def _scope(record, rule, args, number):
    method = record["method"]
    if record.keys() - PUBLIC - IDENTITIES:
        return False
    if method in READS:
        return True  # Compared byte-for-byte, in order, by verify().
    expected = {}
    if method in THREADS:
        settings = {"saved": PROVIDER}
        if rule != "enumerate_children":
            settings.update(modelProvider=PROVIDER, model="test-model", effort="medium")
        if method == "thread/start":
            settings["allowProviderModelFallback"] = False
        expected["settings"] = settings
    if method in SETTINGS:
        expected["settings"] = {"model": "test-model", "effort": "medium" if method == "turn/start" else "high"}
    if method == "thread/read":
        expected["provider"] = PROVIDER
    if method == "skills/list" and record["ack"]:
        expected["skills"] = {"cwds": [WORKDIR], "forceReload": args.get("force_reload", False)}
    if method == "thread/list":
        if not isinstance(record.get("listing"), dict):
            return False
        if rule in ("list_sessions", "archived_native") or rule in IMPORTS and "cwd" in record["listing"]:
            listing = {"cwd": WORKDIR, "archived": rule == "archived_native", "sourceKinds": SOURCES,
                       "limit": 100 if rule in IMPORTS else args.get("limit", 50), "cursor": None, "modelProviders": []}
        else:
            children = rule == "enumerate_children"
            parent = "native-P1" if children else "native-root" if rule in IMPORTS else "native-T1"
            archived = False
            if rule in ("archive", "restore", "delete"):
                archived = record["listing"].get("archived")
            if type(archived) is not bool:
                return False
            limit = args.get("limit", 50) if children else 200
            listing = {"ancestorThreadId": parent, "archived": archived, "sourceKinds": CHILDREN,
                       "limit": limit, "cursor": str((number - 1) * limit) if children and number > 1 else None}
        expected["listing"] = listing
    return compact({k: record[k] for k in FIELDS if k in record}) == compact(expected)


def verify(rule, call, number, windows, *, initialized=False):
    """Bind all checks to the dispatch that spends, stages or observes the model."""
    native, args = call["native"], call["arguments"]
    if type(windows) is not bool or not all(_scope(n, rule, args, number) for n in native):
        return False
    checks = [i for i, n in enumerate(native) if n["method"] in READS]
    startup = number == 1 and rule in STARTUP and not initialized
    if startup and windows and native:
        if (checks[:1] != [1] or native[0]["method"] != "initialize"
                or compact(native[1]) != compact(_config(CONFIG))):
            return False
        checks.pop(0)
    if rule in ("model_pages", "model_effort"):
        if "task_id" in args:
            return False  # The registered discovery scenarios ask for the broker's catalog.
        expected = catalog(args["limit"], str(number - 1) if number > 1 else None, project=False)
        return compact(native) == compact(expected)
    write = ADMISSION.get(rule)
    if not write or number != (2 if rule == "preflight_start" else 1):
        return not checks
    methods = [n["method"] for n in native]
    if not checks:
        return not call["ok"] and write not in methods
    first = checks[0]
    block = catalog()
    if rule in IMPORTS:
        # Import verifies the stopped root once before taking ownership and
        # again before the fresh resume. Neither check can stand in for both.
        owner = ["thread/list", "thread/read"]
        refresh = ["thread/turns/list", "thread/goal/get", "thread/queue/list"]
        end = first + len(block)
        if (methods[:first] != owner or compact(native[first:end]) != compact(block)
                or methods[end:end + len(refresh + owner)] != refresh + owner
                or [i for i, n in enumerate(native) if "cwd" in n.get("listing", {})] != [0, end + len(refresh)]):
            return False
        first = end + len(refresh + owner)
        checks = checks[len(block):]
    if rule == "inspect_recovery" and (first != 1 or methods[0] != "thread/read"):
        return False
    if write in THREADS:
        block.append(_config(PROJECT))
    end = first + len(block)
    if checks != list(range(first, end)) or compact(native[first:end]) != compact(block):
        return False
    if write == "thread/start":
        prefix = ["initialize"] + (["config/read"] if windows else []) if startup else []
        if methods[:first] != prefix:
            return False
    # A queue start must recheck its selection after model resolution, even
    # for an explicit ID. No write may precede admission.
    gap = {"preflight_start": ["skills/list"], "queue_after": ["thread/turns/list"],
           "queue_start": ["thread/queue/list"], "goal": ["thread/goal/get"]}
    position = end + len(gap.get(rule, []))
    if write == "thread/start" and methods[position:] != ["thread/start", "turn/start"]:
        return False
    return (methods[end:position] == gap.get(rule, []) and methods[position:position + 1] == [write]
            and methods.count(write) == 1)
