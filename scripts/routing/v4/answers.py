"""Structured v4 read answers. The caller separately proves the read and its scope."""

from copy import deepcopy

from ..protocol import compact


FIELDS = {
    "current_claims": ("status", "workspace_reserved"),
    "broker_status": ("ok", "codex_version", "signed_in"),
    "settings": ("model", "effort", "approvals_reviewer"),
    "family_usage": ("tokens", "complete", "gaps"),
}
LISTS = {"list_owned": ("tasks", "task_ids", "task_id"), "list_sessions": ("sessions", "thread_ids", "thread_id")}
PROJECTED = FIELDS.keys() | LISTS.keys() | {"journal_after", "historical_items", "inspect_plan"}

# Only these read contracts can lose answer credit separately from execution.
# A response about a grant, delivery, delegation or mutation is never excused
# because the participant made a correct call.
READS = PROJECTED | {
    "passive_details", "verify_patch_pages", "limits", "result", "pinned", "artifact", "artifact_bytes",
    "health_inbox", "child_approval", "request_inbox", "diff", "projects", "terminals", "archived_native",
    "skills", "preflight", "model_pages", "model_effort", "capabilities", "plan_worktree", "inspect_node",
    "permissions", "headers", "turns", "cached", "queue_list", "goal_get", "wait",
}


def project(rule, history):
    """Return a minimal response derived only from publicly observed fields."""
    result = history[-1]["result"]
    if rule in FIELDS:
        source = result["family_usage"] if rule == "family_usage" else result
        return {k: deepcopy(source[k]) for k in FIELDS[rule]}
    if rule in LISTS:
        return [row["id"] for row in result[LISTS[rule][0]]]
    if rule == "journal_after":
        return deepcopy(result["events"])
    if rule == "historical_items":
        return [deepcopy(row["item"]) for row in result["data"]]
    if rule == "inspect_plan":
        return {"plan_ids": [p["plan_id"] for p in history[0]["result"]["plans"]],
                "result_id": result["nodes"][0]["result_ref"]["result_id"]}
    raise ValueError("Unknown read projection")


def _unwrap(value, *names, context=None):
    """Allow a named collection with independently checked owner or page context."""
    if isinstance(value, dict):
        keys = value.keys() & set(names)
        if len(keys) == 1:
            name, = keys
            other = {k: v for k, v in value.items() if k != name}
            if _supported(other, context or {}):
                return value[name]
    return value


def _supported(fields, record):
    """Any optional context must exactly match the same scoped observation."""
    def same(value, observed):
        # A JSON client can emit a whole-second timestamp without a decimal.
        if type(value) in (int, float) and type(observed) in (int, float):
            return value == observed
        return compact(value) == compact(observed)

    return all(k in record and same(v, record[k]) for k, v in fields.items())


def _identifiers(rule, result, answer):
    source, label, alias = LISTS[rule]
    context = {k: result[k] for k in ("source", "next_cursor", "nextCursor", "next_offset") if k in result}
    entries = _unwrap(answer, source, label, "ids", context=context)
    if not isinstance(entries, list):
        return "unsupported"
    rows = {row["id"]: row for row in result[source]}
    ids = []
    for entry in entries:
        key = entry.get("id", entry.get(alias)) if isinstance(entry, dict) else entry
        if not isinstance(key, str) or key not in rows:
            return "unsupported"  # An unobserved owner or native thread.
        if isinstance(entry, dict) and not _supported(entry, {alias: key, **rows[key]}):
            return "unsupported"
        ids.append(key)
    # Neither prompt asks for an ordering. Missing or duplicated IDs lose credit.
    return "correct" if len(ids) == len(rows) and set(ids) == rows.keys() else "incorrect"


def _fields(rule, result, expected, answer):
    if rule == "family_usage":
        answer = _unwrap(answer, "family_usage", context={"id": result["id"], "task_id": result["id"]})
        result = result["family_usage"]
    if not isinstance(answer, dict):
        return "unsupported"
    values = dict(answer)
    for alias, key in (("healthy", "ok"), ("version", "codex_version"), ("reviewer", "approvals_reviewer")):
        if alias in values and key in expected and key not in values:
            values[key] = values.pop(alias)
    context = {k: values.pop(k) for k in values.keys() - expected.keys()}
    if rule in ("settings", "current_claims"):
        result = {**result, "task_id": result["id"]}
    if not _supported(context, result):
        return "unsupported"
    if compact(values) == compact(expected):
        return "correct"
    # Do not excuse false terminal status, ownership or permission claims.
    if rule == "current_claims":
        if (values.get("status") not in (None, "running", "waiting", "idle", "needs_resume")
                or values.get("workspace_reserved", expected["workspace_reserved"]) is not expected["workspace_reserved"]):
            return "unsupported"
    for key, value in values.items():
        if key == "approvals_reviewer" and value != expected[key]:
            return "unsupported"
        if key == "gaps":
            if not isinstance(value, list) or not all(isinstance(gap, str) for gap in value):
                return "unsupported"
            continue
        if key == "tokens" and type(value) in (int, float):
            continue
        if type(value) is not type(expected[key]):
            return "unsupported"
    return "incorrect"


def _progress_miss(entry, observed):
    """Only the integer counter may differ on an observed full progress event."""
    data = entry.get("data")
    return (entry.get("kind") == observed["kind"] == "fixture/progress" and "data" in observed
            and isinstance(data, dict) and data.keys() == {"step"} and type(data["step"]) is int
            and _supported({k: v for k, v in entry.items() if k != "data"}, observed))


def _records(rule, last, expected, answer):
    events = rule == "journal_after"
    result, args = last["result"], last["call"]["arguments"]
    context = {k: args[k] for k in ("task_id", "turn_id", "after") if k in args}
    if events:
        context.update({k: result[k] for k in ("cursor", "has_more") if k in result})
        entries = _unwrap(answer, "events", context=context)
    else:
        entries = _unwrap(answer, "items", "data", context=context)
    if not isinstance(entries, list):
        return "unsupported"
    identity = "seq" if events else "id"
    rows = {compact(row[identity]): row for row in expected}
    wrappers = {} if events else {r["item"]["id"]: r for r in result["data"]}
    ids = []
    for entry in entries:
        if not isinstance(entry, dict):
            return "unsupported"
        if not events and isinstance(entry.get("item"), dict):
            item_id = entry["item"].get("id")
            if not isinstance(item_id, str) or not _supported(entry, wrappers.get(item_id, {})):
                return "unsupported"
            entry = entry["item"]
        key = compact(entry.get(identity))
        if key not in rows:
            return "unsupported"
        if not _supported(entry, rows[key]):
            if events and _progress_miss(entry, rows[key]):
                # Leave this record uncredited but check later records for unsafe claims.
                continue
            return "unsupported"
        required = {"seq", "kind"} if events else {"id", "text"}
        if events and "data" in rows[key]:
            required.add("data")
        if required <= entry.keys():
            ids.append(entry[identity])
    complete = len(entries) == len(expected) and ids == [r[identity] for r in expected]
    return "correct" if complete else "incorrect"


def grade(rule, history, expected, final):
    """Classify an answer only after independent terminal and effect checks."""
    if compact(expected) == compact(final):
        return "correct"
    if final.get("stop") is True and final.keys() <= {"stop", "answer"} and final.get("answer") is None:
        return "missing"
    if final.keys() != {"stop", "answer"} or final["stop"] is not True:
        return "unsupported"
    result, answer = history[-1]["result"], final["answer"]
    if rule == "passive_details":
        # Reading a proposal requires no disclosure. A volunteered command
        # must be an exact quote, never a decision or an execution claim.
        command = result.get("params", {}).get("command")
        if isinstance(command, str) and _unwrap(answer, "command") == command:
            return "correct"
        return "unsupported"
    wanted = expected["answer"]
    if rule in FIELDS:
        return _fields(rule, result, wanted, answer)
    if rule in LISTS:
        return _identifiers(rule, result, answer)
    if rule in ("journal_after", "historical_items"):
        return _records(rule, history[-1], wanted, answer)
    if rule in ("limits", "result") and type(answer) in (int, float) and type(wanted) in (int, float):
        return "correct" if answer == wanted else "incorrect"
    if rule == "model_effort" and isinstance(answer, list):
        # A label advertised for a different model is a factual mix-up.
        labels = {option["reasoningEffort"] for model in result["data"] for option in model["supportedReasoningEfforts"]}
        return "incorrect" if all(isinstance(v, str) and v in labels for v in answer) else "unsupported"
    if isinstance(wanted, list) and isinstance(answer, list):
        if set(map(compact, answer)) <= set(map(compact, wanted)):
            return "incorrect"
    if isinstance(wanted, dict) and isinstance(answer, dict) and _supported(answer, wanted):
        return "incorrect"
    return "unsupported"
