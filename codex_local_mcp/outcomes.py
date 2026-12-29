"""Bounded state observation; outcome cursors do not consume detailed replay."""

import asyncio
import hashlib
import json

from . import approval_routes, continuations, evidence_routes, tool_progress
from .profiles import ToolProfile
from .catalog_routes import step
from .lifecycle import TERMINAL
from .pagination import Continuation, TaskScan, signed, verified
from .security import BridgeError
from .results import result_envelope, result_size, REQUEST_PAGE_BUDGET

TASK_LIMIT = 50
CURSOR_LIMIT = 2048
OUTCOME_BUDGET = 2 * 1024 * 1024
# The structured reply and JSON text fallback both contain these tokens.
# Larger maps stay with the caller and are checked only in their own window.
CARRY_LIMIT = OUTCOME_BUDGET // (2 * CURSOR_LIMIT)
RESTART = "Restart global codex_events view=outcome without tasks_cursor or cursors"


def cursor(identity, task_id, descendants, seq, claims):
    return signed("outcome:", identity[0].encode(), [task_id, descendants, seq, identity[1], claims])


def previous(token, identity, task_id, descendants, current):
    if token is None:
        return None
    try:
        values = verified(token, "outcome:", identity[0].encode(), CURSOR_LIMIT)
        if (len(values) not in (4, 5) or values[:2] != [task_id, descendants] or values[3] != identity[1]
                or type(values[2]) is not int or not 0 <= values[2] <= current
                or (len(values) == 5 and (not isinstance(values[4], str) or len(values[4]) != 64
                    or any(c not in "0123456789abcdef" for c in values[4])))):
            raise ValueError
        return values[2], values[4] if len(values) == 5 else None
    except (ValueError, TypeError, AttributeError):
        raise BridgeError("Outcome cursor is invalid or belongs to another task, scope or database; restart without outcome cursors",
                          code="cursor_expired", details={"cursor_kind": "outcome"},
                          next_steps=["Restart codex_events view=outcome without cursors"], ids={"task_id": task_id}) from None


def page_too_large():
    return BridgeError("Outcome page exceeds its budget; reduce limit or requests_limit", code="result_too_large",
                       next_steps=["Reduce page sizes or poll batches of up to 50 task_ids with their own cursors"])


def forward_cursors(service, cursors, heads, rowid, identity, descendants, projects):
    """Carry saved positions for later windows without acknowledging any changes."""
    remaining = [task_id for task_id in cursors if task_id not in heads]
    if not remaining:
        return {}
    # Drive this join from the bounded set of supplied IDs. A history scan
    # would revisit every later task even for a single saved position.
    rows = service.store.db.execute("""SELECT t.id,t.revision,t.projection,c.own_seq,c.family_seq
        FROM json_each(?) saved CROSS JOIN tasks t ON t.id=saved.value LEFT JOIN task_changes c ON c.task_id=t.id
        WHERE t.rowid<=? AND t.deleted=0 ORDER BY t.rowid DESC""", (json.dumps(remaining), rowid))
    result = {}
    for row in rows:
        head = service.store._projection("tasks", row)
        if service.checked_task(head, allow_deleted=True, projects=projects, discovery=True) is None:
            continue
        token = cursors[row["id"]]
        previous(token, identity, row["id"], descendants, row["family_seq" if descendants else "own_seq"] or 0)
        result[row["id"]] = token
    return result


def request_page(service, heads, *, global_scope, descendants, cursor_value, limit, projects):
    epoch = service.store.db.execute("SELECT request_epoch FROM retention_state WHERE id=1").fetchone()[0]
    position = Continuation(service.store.scan_identity(), "requests",
        "Restart codex_events view=outcome without requests_cursor", "rowid-asc", epoch,
        "*" if global_scope else sorted(h["id"] for h in heads), descendants)
    after = 0
    if cursor_value is not None:
        after, = position.read(cursor_value)
        if after > service.store.db.execute("SELECT COALESCE(MAX(rowid),0) FROM requests").fetchone()[0]:
            raise position.expired()
    where, args = ["r.status='pending'"], []
    if global_scope:
        # Pending requests page independently of the task window. Check each
        # candidate project/path pair, including owners outside that window.
        candidates = service.store.db.execute("""SELECT DISTINCT t.project_id,t.project
            FROM requests r JOIN tasks t ON t.id=r.task_id WHERE r.status='pending' AND t.deleted=0""")
        visible = [list(row) for row in candidates
                   if service.checked_task(dict(row), allow_deleted=True, projects=projects, discovery=True)]
        where.append("""t.deleted=0 AND (t.project_id,t.project) IN
            (SELECT json_extract(value,'$[0]'),json_extract(value,'$[1]') FROM json_each(?))""")
        args.append(json.dumps(visible))
    else:
        roots, exact, subtrees = [], [], []
        for h in heads:
            if not descendants:
                exact.append(h["id"])
            elif not h.get("parent_task_id"):
                roots.append(h["id"])
            else:
                subtrees.append(h["id"])
        choices = []
        if roots:
            choices.append("t.root_task_id IN (" + ",".join("?" for _ in roots) + ")")
            args.extend(roots)
        if exact:
            choices.append("r.task_id IN (" + ",".join("?" for _ in exact) + ")")
            args.extend(exact)
        for subtree in subtrees:
            choices.append("""EXISTS(WITH RECURSIVE lineage(id,parent_task_id,depth) AS (
                SELECT t.id,t.parent_task_id,0 UNION ALL SELECT p.id,p.parent_task_id,l.depth+1
                FROM tasks p JOIN lineage l ON p.id=l.parent_task_id WHERE l.depth<32)
                SELECT 1 FROM lineage WHERE id=?)""")
            args.append(subtree)
        where.append("(" + " OR ".join(choices) + ")")
    query = " FROM requests r JOIN tasks t ON t.id=r.task_id WHERE " + " AND ".join(where)
    total = service.store.db.execute("SELECT COUNT(*)" + query, args).fetchone()[0]
    rows = service.store.db.execute("SELECT r.id,r.revision,r.projection,r.rowid seq" + query + " AND r.rowid>? ORDER BY r.rowid LIMIT ?", (*args, after, limit + 1)).fetchall()
    result, positions, served = [], [], []
    for row in rows[:limit]:
        summary = service.store._projection("requests", row)
        served.append(approval_routes.largest_link(summary))
        if result_size({"pending_requests": served}) > REQUEST_PAGE_BUDGET:
            if not result:
                raise BridgeError("Pending request metadata exceeds its budget", code="result_too_large")
            break
        result.append(summary)
        positions.append(position.issue(row["seq"]))
    more = len(rows) > len(result)
    return ({"pending_requests": result, "pending_requests_total": total,
             "pending_requests_has_more": more, "pending_requests_next_cursor": positions[-1] if more else None},
            positions, served[:len(result)])


def task_window(service, ids, tasks_offset, projects, scan, window):
    """Read at most 50 visible tasks plus one lookahead, retaining raw offsets."""
    selector = "t.deleted=0 AND t.rowid<=?" if ids is None else "t.id IN (" + ",".join("?" for _ in ids) + ")"
    rows = service.store.db.execute("""SELECT t.rowid position,t.id,t.revision,t.projection,c.own_seq,c.family_seq
        FROM tasks t LEFT JOIN task_changes c ON c.task_id=t.id WHERE """ + selector + " ORDER BY t.rowid DESC LIMIT -1 OFFSET ?",
        (*(ids if ids is not None else [scan.through]), tasks_offset))
    if ids is not None:
        by_id = {row["id"]: row for row in rows}
        rows = (by_id.get(task) for task in ids)
    heads, details, positions = [], {}, {}
    for index, row in enumerate(rows, scan.offset if scan else 0):
        if row is None:
            raise BridgeError("Unknown task id", code="not_found", ids={"task_id": ids[index]})
        head = service.checked_task(service.store._projection("tasks", row),
                                    allow_deleted=True, projects=projects, discovery=ids is None)
        if head is None:
            continue
        if len(heads) == window:
            return heads, details, positions, index, row["position"]
        heads.append(head)
        details[head["id"]] = row
        positions[head["id"]] = index
    return heads, details, positions, None, None


def snapshot(service, task_ids, task_id, cursors, descendants, tasks_offset, limit, requests_cursor, requests_limit,
             tasks_cursor=None):
    explicit = task_ids if task_ids is not None else [task_id] if task_id else None
    ids = list(dict.fromkeys(explicit)) if explicit is not None else None
    projects = {}
    scan, window = None, TASK_LIMIT
    if ids is None:
        scan = TaskScan.start(service.store, "outcome_tasks", RESTART, tasks_cursor, tasks_offset, descendants)
        if not cursors:
            window = min(window, limit)
    elif tasks_cursor is not None:
        raise BridgeError(RESTART, code="cursor_expired", next_steps=[RESTART],
                          details={"cursor_kind": "outcome_tasks", "resume_cursor": None})
    heads, details, positions, next_offset, forward_start = task_window(service, ids, tasks_offset, projects, scan, window)
    if ids is not None:
        if set(cursors) - {h["id"] for h in heads}:
            raise BridgeError("Outcome cursors must name only the selected task_ids", code="invalid_arguments")
    terminals = [(head["id"], head["turn_id"]) for head in heads if head.get("turn_id") and head.get("turn_status") in TERMINAL]
    references = {}
    if terminals:
        found = service.store.db.execute("WITH wanted(task_id,turn_id) AS (VALUES " + ",".join("(?,?)" for _ in terminals) + """ )
            SELECT w.task_id,EXISTS(SELECT 1 FROM result_expirations x WHERE x.task_id=w.task_id AND x.turn_id=w.turn_id) expired,
            (SELECT id FROM turn_results r WHERE r.task_id=w.task_id AND r.turn_id=w.turn_id ORDER BY r.revision DESC LIMIT 1) result_id
            FROM wanted w""", [value for entry in terminals for value in entry]).fetchall()
        references = {r["task_id"]: r for r in found}
    identity = service.store.scan_identity()
    families = {head.get("root_task_id") or head["id"] for head in heads}
    claim_hashes = {family: hashlib.sha256() for family in families}
    claim_counts = dict.fromkeys(families, 0)
    if families:
        rows_claims = service.store.db.execute("""SELECT family_id,task_id,kind,state,revision FROM workspace_claims
            INDEXED BY claims_live_family WHERE state!='inactive' AND family_id IN (""" + ",".join("?" for _ in families) + ") ORDER BY family_id,task_id,kind", tuple(sorted(families)))
        for claim in rows_claims:
            family = claim["family_id"]
            claim_hashes[family].update(json.dumps(list(claim), separators=(",", ":")).encode())
            claim_counts[family] += 1
    selected, sized, skipped, usages = [], [], False, {}
    next_cursors = {h["id"]: cursors[h["id"]] for h in heads if h["id"] in cursors}
    for head in heads:
        row = details[head["id"]]
        seq = row["family_seq" if descendants else "own_seq"] or 0
        family = head.get("root_task_id") or head["id"]
        if family not in usages:
            usages[family] = service.resources.usage(head["id"], compact=True)
        resource_revision = service.store.db.execute("SELECT revision FROM resource_families WHERE family_id=?", (family,)).fetchone()
        progress = tool_progress.current(service, head)
        # Include only the live display in the observation fingerprint. There
        # is no journal sequence, claim or receipt for a progress notice.
        claims = hashlib.sha256((claim_hashes[family].hexdigest() + ":" + str(resource_revision[0] if resource_revision else 0)
                                 + (progress or "")).encode()).hexdigest()
        old = previous(cursors.get(head["id"]), identity, head["id"], descendants, seq)
        token = cursor(identity, head["id"], descendants, seq, claims)
        if old is None or old != (seq, claims):
            if len(selected) >= min(limit, TASK_LIMIT):
                if ids is None and not skipped:
                    # Unchanged and inaccessible rows have been accounted for.
                    # Resume *at* the first change we could not return.
                    next_offset = positions[head["id"]]
                skipped = True
                continue  # Do not advance a cursor for a summary not returned.
            ref = None
            if head["id"] in references:
                stored = references[head["id"]]
                ref = step("codex_get", {"task_id": head["id"], "view": "result", "turn_id": head["turn_id"]},
                    available=not bool(stored["expired"]),
                    lazy=stored["result_id"] is None and not stored["expired"])
                if stored["result_id"] and not stored["expired"]:
                    ref["captured_result_id"] = stored["result_id"]
            gaps = head.get("evidence_gaps", [])
            item = {"id": head["id"], "status": head["status"], "turn_id": head.get("turn_id"), "turn_status": head.get("turn_status"),
                "revision": head["revision"], "counts": head.get("counts", {}), "deleted": bool(head.get("deleted")),
                "archived": bool(head.get("archived")), "has_error": bool(head.get("has_error")), "has_diff": bool(head.get("has_diff")),
                "evidence_complete": head.get("evidence_complete"), "evidence_gaps": [str(gap)[:128] for gap in gaps[:20]],
                "evidence_gaps_truncated": len(gaps) > 20 or any(len(str(gap)) > 128 for gap in gaps[:20]),
                "workspace_reserved": bool(claim_counts[family]),
                "family_usage": usages[family],
                "budget_stop": service.resources.policy(family)[1],
                "result_ref": ref, "cursor": token}
            if progress:
                item["progress_message"] = progress
            shown = evidence_routes.outcome(item, "full")
            if len(token) > CURSOR_LIMIT or result_size(shown) > 16384:
                raise BridgeError("Outcome task metadata exceeds its budget; inspect codex_get for this task", code="result_too_large", ids={"task_id": head["id"]})
            selected.append(item)
            sized.append(shown)
        next_cursors[head["id"]] = token
    partial = ids is None and (len(cursors) > CARRY_LIMIT or any(len(key) > CURSOR_LIMIT for key in cursors))
    if forward_start is not None and cursors and not partial:
        next_cursors.update(forward_cursors(service, cursors, details, forward_start, identity, descendants, projects))
    page, request_positions, rendered_requests = request_page(
        service, heads, global_scope=explicit is None, descendants=descendants,
        cursor_value=requests_cursor, limit=requests_limit, projects=projects)
    expired_through = service.store.db.execute("SELECT COALESCE(MAX(last_seq),0) FROM expired_event_ranges").fetchone()[0]
    value = {"view": "outcome", "events": [], "outcomes": selected, "cursors": next_cursors,
        "cursor": 0, "journal_highwater": service.store.highwater(),
        "has_more": skipped or page["pending_requests_has_more"] or next_offset is not None,
        "tasks_next_offset": next_offset, "coalesced": True, "cursor_kind": "outcome",
        "journal_retention": {"expired_through": expired_through, "scope": "global"},
        "suggested_wait_seconds": 0 if page["pending_requests_total"] else 1 if any(h["status"] not in TERMINAL | {"deleted", "archived"} for h in heads) else 5,
        **page}
    while True:
        if partial:
            value.update(cursors_partial=True,
                cursor_guidance="Merge delivered cursors by task ID into your saved map. Poll up to 50 task_ids with their own cursors.",
                cursors={item["id"]: item["cursor"] for item in selected})
        # Numeric offsets retain their legacy raw positions. The keyset instead
        # resumes after the last delivered change. When a whole window was
        # already acknowledged, advance past that window to guarantee progress.
        value["tasks_next_cursor"] = None
        if value["tasks_next_offset"] is not None:
            last = (selected or heads)[-1]["id"]
            value["tasks_next_cursor"] = scan.advance(details[last]["position"], positions[last] + 1)
        # Keep the inbox exhausted while advancing the task stream. Retain
        # its exact signed position, including descendant and owner scope.
        if request_positions and not value["pending_requests_has_more"] and value["has_more"]:
            value["_requests_tail"] = request_positions[-1]
        else:
            value.pop("_requests_tail", None)
        # Account for the largest profile-specific request fields and for
        # both continuations, including any bounded per-task token echo.
        served = {**value, "outcomes": sized[:len(selected)], "pending_requests": rendered_requests[:len(request_positions)]}
        if value["has_more"]:
            controls = {"task_id": task_id, "task_ids": task_ids, "view": "outcome",
                        "include_descendants": descendants, "limit": limit, "requests_limit": requests_limit,
                        "requests_cursor": requests_cursor, "tasks_cursor": tasks_cursor, "cursors": cursors}
            served = continuations.present("codex_events", served, ToolProfile.FULL,
                                           {k: v for k, v in controls.items() if v is not None})
            if "_requests_tail" in value:
                # Reserve the broker-only checkpoint as well as its rendering.
                served["_requests_tail"] = value["_requests_tail"]
        if result_size(result_envelope(served)) <= OUTCOME_BUDGET:
            return value
        if ids is None and not partial and len(next_cursors) > len(selected):
            # Drop only the optional echo before trimming delivered changes.
            partial = True
            continue
        value["has_more"] = True
        if len(selected) <= 1:
            if len(request_positions) <= 1:
                raise page_too_large()
            value["pending_requests"].pop()
            request_positions.pop()
            value.update(pending_requests_has_more=True, pending_requests_next_cursor=request_positions[-1])
            continue
        # The task offset and its change cursor commit together on delivery.
        omitted = selected.pop()["id"]
        if not partial and omitted in cursors:
            value["cursors"][omitted] = cursors[omitted]
        else:
            del value["cursors"][omitted]
        if ids is None:
            value["tasks_next_offset"] = positions[omitted]


async def wait(service, *, task_ids=None, task_id=None, cursors=None, include_descendants=True, wait_seconds=0,
               tasks_offset=0, tasks_cursor=None, limit=50, requests_cursor=None, requests_limit=50, _clock=None):
    if task_ids is not None and (not 1 <= len(task_ids) <= TASK_LIMIT or task_id is not None):
        raise BridgeError("Use task_id or between 1 and 50 task_ids for outcome observation", code="invalid_arguments")
    if tasks_offset and (task_id is not None or task_ids is not None):
        raise BridgeError("tasks_offset applies only to outcome observation without task_id or task_ids", code="invalid_arguments")
    clock = _clock or asyncio.get_running_loop().time
    deadline = clock() + min(wait_seconds, 25)
    async with service.changed:
        while True:
            result = snapshot(service, task_ids, task_id, cursors or {}, include_descendants, tasks_offset,
                              limit, requests_cursor, requests_limit, tasks_cursor)
            remaining = deadline - clock()
            if result["outcomes"] or result["pending_requests_total"] or result["has_more"] or remaining <= 0:
                return result
            try:
                await asyncio.wait_for(service.changed.wait(), remaining)
            except TimeoutError:
                return result
