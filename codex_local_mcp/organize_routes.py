"""Serve recovery choices without changing claim revisions or operation receipts."""

import re

from . import processes
from .catalog_routes import available, public_route, task_snapshot
from .results import tool_result
from .security import BridgeError


# v0.4 listed up to eight archived owners independently of its 32-claim
# window. Recognize a complete, standalone bridge step without capturing
# either identifier. The prose cannot supply a missing owner or authority.
_OLD_ARCHIVE_STEP = re.compile(
    r"For archived task \S+, use codex_archive action=unarchive, then codex_resume; "
    r"or use codex_delete with confirm_thread_id=\S+")


def _handoff(profile):
    return "v0.4-full" if profile.legacy else "full"


def _matches(text, key, thread_id=None, *, warning=False):
    """Match the complete v0.4 bridge template only in a typed recovery slot.

    Old family claims and workspace failures can lack a structured thread id.
    Recognize the final display token in that case, but never take a deletion
    confirmation, task identity or any other argument from the text.
    """
    message = processes.archived_guidance({"id": key, "thread_id": thread_id or ""})
    if warning:
        message = processes.MESSAGE + ". " + message
    if thread_id:
        return text == message
    if not isinstance(text, str) or not text.startswith(message):
        return False
    tail = text[len(message):]
    return bool(tail and tail.isprintable() and not any(c.isspace() for c in tail))


def _guidance(key, thread_id, profile):
    if profile.base == "core":
        return f"Check for surviving processes and stop what remains. Leave archived task {key} pending. {profile.restart}"
    op, choice = public_route("codex_archive", "unarchive", profile)
    confirmation = (f"confirm_thread_id={thread_id}" if thread_id
                    else "confirm_thread_id equal to the thread_id verified with codex_get")
    return (f"Check for surviving processes and stop what remains before restoring archived task {key}. "
            f"Use {op.name} {op.field}={choice} task_id={key}, then codex_resume task_id={key}. "
            f"Only for explicit permanent deletion of an idle family, use codex_delete task_id={key} with {confirmation}. "
            "Supply a new operation_id for each action.")


def prepare(error):
    """Separate historical advice before adding any delivery uncertainty prefix."""
    code, ids = error.get("code"), error.get("ids") or {}
    steps = error.get("next_steps")
    if not isinstance(steps, list) or not isinstance(ids, dict):
        return error
    if code == "state_conflict":
        key, thread = ids.get("task_id"), ids.get("thread_id")
        if not key or "thread_id" not in ids:
            return error
        old = processes.archived_guidance({"id": key, "thread_id": thread})
        if error.get("message") not in ("This conversation is archived. " + old, processes.MESSAGE + ". " + old):
            return error
        message = f"Task {key} is archived. Check for surviving processes before continuing."
        owners = [{"task_id": key, "thread_id": thread}]
        steps = []
    elif code in ("workspace_busy", "workspace_read_unavailable") and isinstance(error.get("blocking_claims"), list):
        owners = list(error.get("archived_owners") or [])
        # Release receipts identified the blocking task in the claims and
        # described the archive choice in its own dedicated next_steps entry.
        if not owners:
            keys = ids.get("task_ids", [])
            owners = [{"task_id": key} for key in keys if any(_matches(step, key) for step in steps)]
            total = error.get("blocking_claims_total")
            if (type(total) is int and total > len(error["blocking_claims"])
                    and any(isinstance(step, str) and _OLD_ARCHIVE_STEP.fullmatch(step)
                            and not any(_matches(step, o["task_id"]) for o in owners) for step in steps)):
                inspect = "Inspect codex_list and codex_get view=reconciliation to verify all owners and surviving processes."
                return {**error, "message": "Workspace retained. This receipt omitted an archived owner. " + inspect,
                        "next_steps": [inspect], "recovery_action": "inspect_archived"}
        if not owners:
            return error
        # Historical prose can contain arbitrary paths and nested claim errors.
        # Render this branch from typed metadata without editing those strings.
        message = "Workspace retained. Inspect codex_get workspace_claims and check for surviving processes."
        if code == "workspace_read_unavailable":
            message += " Native activity could not be verified. Install a tested Codex version and restart."
            # The generic retry would try to resume an owner before it has
            # been restored. Only this exact bridge instruction is obsolete.
            steps = [s for s in steps if s not in BridgeError.CODES[code][3]]
        steps = [s for s in steps if s not in (processes.MESSAGE,
                 "Use codex_resume with a new operation_id to re-check native state")
                 and not any(_matches(s, o["task_id"], o.get("thread_id")) for o in owners)]
    else:
        return error
    return {**error, "message": message, "next_steps": steps, "archived_owners": owners,
            "recovery_action": "restore_archived"}


def failure(error, profile):
    current = error if error.get("recovery_action") == "restore_archived" else prepare(error)
    if current.get("recovery_action") not in ("restore_archived", "inspect_archived"):
        return error
    message = current["message"]
    if current.get("uncertain"):
        message += " Outcome uncertain. Inspect the task and its events before any new action."
    advice = [_guidance(o["task_id"], o.get("thread_id"), profile) for o in current.get("archived_owners", [])]
    steps = [profile.restart] if profile.base == "core" else [*current["next_steps"], *advice]
    if profile.base == "core":
        advice = [profile.restart]
    return {**current, "message": " ".join([message, *advice]), "next_steps": steps,
            "recovery_profile": _handoff(profile)}


def _claims(owner, profile, threads):
    claims = owner.get("workspace_claims")
    if not isinstance(claims, list):
        return owner
    visible = []
    for claim in claims:
        data = claim.get("data") if isinstance(claim, dict) else None
        if (isinstance(data, dict) and claim.get("kind") == claim.get("state") == "uncertain"
                and data.get("reason") == processes.REASON and isinstance(claim.get("task_id"), str)):
            key = claim["task_id"]
            thread = threads.get(key)
            if _matches(data.get("error"), key, thread, warning=True):
                claim = {**claim, "data": {**data, "error": _guidance(key, thread, profile)}}
        visible.append(claim)
    return owner if all(a is b for a, b in zip(visible, claims)) else {**owner, "workspace_claims": visible}


def _recovery(owner, profile):
    steps = owner.get("next_steps")
    if not isinstance(steps, list):
        return owner
    threads = {s["arguments"]["task_id"]: s["arguments"]["confirm_thread_id"] for s in steps
               if s.get("tool") == "codex_delete" and s.get("arguments", {}).get("confirm_thread_id")}
    owner = _claims(owner, profile, threads)
    archived = {s["arguments"]["task_id"] for s in steps if s.get("tool") == "codex_archive"
                and s.get("arguments", {}).get("action") == "unarchive"}
    handoffs, visible = set(), []
    for item in steps:
        name, args = item.get("tool"), item.get("arguments", {})
        key = args.get("task_id")
        if name in ("codex_archive", "codex_rename") and profile.base == "full":
            selection = args.get("action", "archive") if name == "codex_archive" else None
            op, choice = public_route(name, selection, profile)
            if not profile.legacy:
                item = {**item, "tool": op.name, "arguments": {**args, op.field: choice}}
        elif profile.base == "core" and name and (not available(name, profile) or name == "codex_resume" and key in archived):
            if key not in handoffs:
                visible.append({"handoff": _handoff(profile), "task_id": key,
                                "reason": _guidance(key, None, profile)})
                handoffs.add(key)
            continue
        if name in ("codex_archive", "codex_resume") and key in archived:
            thread = threads.get(key)
            if _matches(item.get("reason"), key, thread, warning=name == "codex_resume"):
                item = {**item, "reason": _guidance(key, thread, profile)}
        visible.append(item)
    if not handoffs and all(a is b for a, b in zip(visible, steps)):
        return owner
    return {**owner, "next_steps": visible}


def result(name, value, profile, args=None):
    if task_snapshot(name, value, args):
        value = _claims(value, profile, {value.get("id"): value.get("thread_id")})
    if name == "codex_resume" or name == "codex_get" and value.get("view") == "reconciliation":
        report = value.get("reconciliation")
        if isinstance(report, dict):
            shown = _recovery(report, profile)
            if shown is not report:
                value = {**value, "reconciliation": shown}
    elif name == "codex_worktrees" and args and args.get("action") == "inspect":
        value = _claims(value, profile, {})
        error = value.get("working_tree_error")
        if isinstance(error, dict) and (shown := failure(error, profile)) is not error:
            value = {**value, "working_tree_error": shown, "working_tree_reason": shown["message"]}
    elif name == "codex_plans" and isinstance(value.get("nodes"), list):
        value = _recovery(value, profile)
        nodes = []
        for node in value["nodes"]:
            node = _recovery(node, profile)
            error = node.get("error")
            if isinstance(error, dict) and (shown := failure(error, profile)) is not error:
                node = {**node, "error": shown}
            nodes.append(node)
        if any(a is not b for a, b in zip(value["nodes"], nodes)):
            value = {**value, "nodes": nodes}
    return value


def protocol(value, profile):
    # A Tasks create fallback can carry an ordinary operation acknowledgement.
    body = value.get("structuredContent")
    if (value.get("resultType") != "complete" or not isinstance(body, dict)
            or body.get("request_id_kind") != "operation" or body.get("view") not in ("default", "compact")):
        return value
    shown = _claims(body, profile, {body.get("id"): body.get("thread_id")})
    return value if shown is body else {**value, "structuredContent": shown, "content": tool_result(shown)["content"]}
