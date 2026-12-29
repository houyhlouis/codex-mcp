"""Project the next read from a completed page and its verified request scope.

Only positions owned by the named operation are considered. Native objects,
prompts, decision arguments and stored next_steps are never copied into a
continuation. An unavailable scope or a partial observation is not a license
to restart a scan, select a newer revision, or change an effectful selector.
"""

from functools import lru_cache

from .catalog_routes import public_route, task_snapshot, without_guidance
from .security import BridgeError, redact
from .trusted_inputs import validate


def _fields(values, *keys):
    return {key: values[key] for key in keys if key in values}


@lru_cache(maxsize=None)
def _schema(profile, name):
    """Validate the rendered list against the same detailed contract clients can check."""
    from .result_contracts import output_schema

    success = output_schema(name, profile=profile, expanded=True)["anyOf"][0]
    return success["properties"].get("next_reads", False)


class _InvalidPage(Exception):
    pass


def _require(condition):
    if not condition:
        raise _InvalidPage


def _read(name, selector, profile, unit, arguments):
    op, selected = public_route(name, selector, profile)
    if selected is not None:
        arguments[op.field] = selected
    return {"tool": op.name, "arguments": arguments, "unit": unit}


def _offset(position, args, key="offset"):
    _require(type(position) is int and position > args.get(key, 0))
    return position


def _cursor(position, args, key="cursor"):
    _require(isinstance(position, str) and position and "[REDACTED]" not in position and position != args.get(key))
    return position


def _requests(page, args):
    after = page.get("pending_requests_next_cursor")
    if after is not None:
        return _cursor(after, args, "requests_cursor")
    _require(not page.get("pending_requests_has_more"))
    if page.get("pending_requests"):
        # Before this checkpoint was stored, a receipt with a nonempty
        # final inbox could not continue its sibling stream without repeats.
        return _cursor(page["_requests_tail"], args, "requests_cursor")
    return args.get("requests_cursor")


def _snapshot(page, args, profile):
    inbox = page.get("pending_requests_next_cursor")
    children, claims = page.get("subagents_next_offset"), page.get("workspace_claims_next_offset")
    if children is None and claims is None and inbox is None:
        return
    task = page.get("id")
    _require(task and args.get("task_id", task) == task)
    if children is None and claims is None:
        return _read("codex_requests", None, profile, "cursor", {
            "task_id": task, "cursor": _cursor(inbox, args, "requests_cursor"),
            "limit": args.get("requests_limit", 50)})
    # Advance both windows together. Also skip already delivered records in
    # the shorter window when only its sibling has further pages.
    following = {"task_id": task, **_fields(args, "subagents_limit", "claims_limit", "requests_limit")}
    for key, rows, more in (("subagents_offset", "subagents", children), ("claims_offset", "workspace_claims", claims)):
        previous = args.get(key, 0)
        _require(isinstance(page[rows], list))
        count = len(page[rows])
        _require(more is None or more == previous + count)
        if more is not None:
            _offset(more, args, key)
        following[key] = previous + count
    if (cursor := _requests(page, args)) is not None:
        following["requests_cursor"] = cursor
    return _read("codex_get", page["view"], profile, "records", following)


def _events(page, args, profile):
    if not (page.get("has_more") or page.get("pending_requests_has_more")):
        return
    view = page["view"]
    _require(view == args.get("view", "default"))
    following = _fields(args, "task_id", "include_descendants", "limit", "requests_limit")
    if (cursor := _requests(page, args)) is not None:
        following["requests_cursor"] = cursor
    if view == "outcome":
        if page.get("cursors_partial"):
            # Only the client has the rest of the previous map. Echoing its
            # arguments here would bypass the visibility checks for later rows.
            return
        following.update(_fields(args, "task_ids", "tasks_cursor"))
        if (scan := page.get("tasks_next_cursor")) is not None:
            following["tasks_cursor"] = _cursor(scan, args, "tasks_cursor")
        tokens = page["cursors"]
        _require(isinstance(tokens, dict))
        selected = args.get("task_ids") or ([args["task_id"]] if "task_id" in args else None)
        _require(selected is None or not tokens.keys() - set(selected))
        if tokens:
            following["cursors"] = tokens
        _require(scan is not None or tokens != args.get("cursors", {}) or
                 following.get("requests_cursor") != args.get("requests_cursor"))
        unit = "outcome"
    else:
        after = page["cursor"]
        _require(type(after) is int and after >= args.get("after", 0))
        following["after"] = after
        fragment = page.get("next_event_offset", 0)
        if fragment:
            _require(view == "default" and after == args.get("after", 0))
            seq = page["event_seq"]
            _require(type(seq) is int and seq > after and args.get("event_seq", 0) in (0, seq))
            following.update(event_seq=seq, event_offset=_offset(fragment, args, "event_offset"))
            unit = "characters"
        else:
            _require(page.get("event_seq") is None and
                     (after > args.get("after", 0) or following.get("requests_cursor") != args.get("requests_cursor")))
            unit = "sequence"
    return _read("codex_events", view, profile, unit, following)


def _evidence(page, args, profile):
    view = page["view"]
    body = page[view]
    _require(isinstance(body, dict))
    if body.get("next_offset") is None:
        return
    _require(view == args.get("view") and page["id"] == body["task_id"] == args["task_id"])
    position = _offset(body["next_offset"], args)
    following = {"task_id": page["id"], "offset": position, **_fields(args, "limit")}
    if view == "result":
        for key in ("result_id", "turn_id"):
            _require(body[key] and args.get(key, body[key]) == body[key])
            following[key] = body[key]
        unit = "records"
    else:
        _require(body["artifact_id"] == args["artifact_id"])
        following["artifact_id"] = body["artifact_id"]
        unit = "bytes"
    return _read("codex_get", view, profile, unit, following)


def _page(name, page, args, profile):
    if task_snapshot(name, page, args):
        # Only a fork deliberately returns another task's snapshot. All
        # other task-targeted receipts must still name the addressed task.
        if name != "codex_fork" and "task_id" in args:
            _require(page.get("id") == args["task_id"])
        return _snapshot(page, args if name == "codex_get" else {}, profile)
    if name == "codex_events":
        return _events(page, args, profile)
    if name == "codex_status":
        if page.get("pending_requests_next_cursor") is not None:
            return _read(name, None, profile, "cursor", {
                "requests_cursor": _cursor(page["pending_requests_next_cursor"], args, "requests_cursor"),
                **_fields(args, "requests_limit")})
        return
    if name == "codex_get" and page.get("view") in ("result", "artifact"):
        return _evidence(page, args, profile)
    if name == "codex_get" and args.get("view") == "permissions":
        if page.get("receipts_next_offset") is not None:
            _require(page["id"] == args["task_id"])
            return _read(name, "permissions", profile, "records", {
                "offset": _offset(page["receipts_next_offset"], args), **_fields(args, "task_id", "limit")})
        return
    if name == "codex_review_request" and args.get("mode") == "details" and page.get("next_offset") is not None:
        _require(page["pending_request_id"] == page["id"] == args["request_id"])
        return _read(name, "details", profile, "characters", {
            "pending_request_id": page["id"], "offset": _offset(page["next_offset"], args), **_fields(args, "limit")})
    if ((name in ("codex_projects", "codex_plans") and args.get("action") == "list")
            or (name == "codex_worktrees" and args.get("action") == "inspect")):
        if page.get("next_offset") is not None:
            return _read(name, args["action"], profile, "records", {
                "offset": _offset(page["next_offset"], args), **_fields(args, "limit", "project_id", "path")})
        return
    position = page.get("next_cursor" if name in ("codex_requests", "codex_list") else "nextCursor")
    if position is None:
        return
    if name == "codex_list":
        selector, fields = None, ("view",)
    elif name == "codex_requests":
        selector, fields = None, ("task_id",)
    elif name == "codex_models":
        selector, fields = None, ("task_id",)
    elif name == "codex_history":
        selector, fields = args["kind"], ("task_id", "turn_id")
    elif name == "codex_subagents":
        selector, fields = args["refresh"], ("task_id", "archived")
    elif name == "codex_sessions" and args.get("action") == "list":
        selector, fields = "list", ("workdir", "project_id", "archived")
    elif name in ("codex_queue", "codex_terminals") and args.get("action") == "list":
        selector, fields = "list", ("task_id",)
    else:
        return
    return _read(name, selector, profile, "cursor", {
        "cursor": _cursor(position, args), **_fields(args, "limit", *fields)})


def _reads(name, page, profile, args):
    following = _page(name, page, args, profile)
    reads = [following] if following is not None else []
    if name == "codex_plans" and page.get("action") in ("inspect", "submit", "cancel"):
        for node in page.get("nodes", []):
            _require(isinstance(node, dict))
            if node.get("pending_requests_next_cursor") is not None:
                reads.append(_read("codex_requests", None, profile, "cursor", {
                    "task_id": node["task_id"], "cursor": _cursor(node["pending_requests_next_cursor"], {}), "limit": 20}))
    return reads or None


def present(name, page, profile, args):
    """Strip supplied advice even on terminal, malformed and historical replies."""
    from .operation_contracts import OPERATIONS

    shown = without_guidance(page, profile)
    if profile.legacy or page.get("ok") is False:
        return shown
    if name == "codex_diff" and "diff" in page:
        return {**shown, "view": "diff"}
    if args is None and name != "codex_status":
        return shown
    try:
        reads = _reads(name, page, profile, args or {})
        if reads is None:
            return shown
        owner, _ = public_route(name, OPERATIONS[name].select(args or {}), profile)
        validate(reads, _schema(profile, owner.name), "next_reads")
        # The stdio adapter redacts the entire reply. A redacted cursor
        # cannot resume a page and a changed path may name another owner.
        _require(redact(reads) == reads)
        return {**shown, "next_reads": reads}
    except (_InvalidPage, BridgeError, KeyError, TypeError, ValueError):
        # A historical or malformed response cannot make a completed write
        # look like a failed admission. Preserve it without guessing a target.
        return {**shown, "continuation_warning": "Incomplete page. Verify the original scope and position before reading more."}
