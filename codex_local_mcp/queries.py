"""Page live task projections, pending requests and journal observations.

All SQLite and filesystem checks are synchronous on the broker event loop.
Verification caches last one page. Journal waits release the change condition
before sleeping, then evaluate both event and inbox state again.
"""

import asyncio
import os
import stat
from pathlib import Path

from . import approval_routes, decisions, outcomes, tool_progress
from .pagination import TaskScan
from .results import appended_size, bounded_result, result_size, REQUEST_PAGE_BUDGET
from .security import BridgeError, project_boundaries

PAGE_BUDGET = 6 * 1024 * 1024


def _listing_identity(parts):
    identity = []
    for part in parts:
        try:
            info = os.lstat(part)
        except FileNotFoundError:
            identity.append(None)
            continue
        # A protected link can stay unchanged while its target moves.
        linked = stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        identity.append((info.st_dev, info.st_ino, info.st_mode, Path(part).resolve() if linked else None))
    return identity


def listed_project(service, task, projects, verified):
    key, path = task["project_id"], task["project"]
    if key not in projects:
        # Keep at most one maximum page of descriptors, even when a deep
        # offset traverses a different project for every historical task.
        if len(projects) == 200:
            oldest = next(iter(projects))
            del projects[oldest]
            verified.pop(oldest, None)
        projects[key] = service.store.get("projects", key)
    descriptor = projects[key]
    # Aliases and potentially missing worktrees need the ordinary checks.
    if path != descriptor["path"] or descriptor.get("worktree"):
        service.checked_task(task, allow_deleted=True, projects=projects)
        return descriptor
    if key in verified and verified[key][0] == Path.home():
        home, parts, previous = verified[key]
    else:
        directory = Path(path)
        if not directory.is_absolute() or ".." in directory.parts or directory.drive.startswith("\\\\"):
            return None
        home, private_dirs, protected_files = project_boundaries(service.config)
        paths = (directory, home, *private_dirs, *protected_files)
        parts = tuple(dict.fromkeys(str(p) for end in paths for p in (*reversed(end.parents), end)))
        previous = None
    # Either the project or a protected path can change independently.
    # Bind the full check to the same chains on both sides.
    identity = _listing_identity(parts)
    if identity != previous:
        service.checked_task(task, allow_deleted=True, projects=projects)
        if home != Path.home() or identity != _listing_identity(parts):
            return None
        verified[key] = home, parts, identity
    return descriptor


def list_tasks(service, offset=0, limit=50, view="default", cursor=None):
    scan = TaskScan.start(service.store, "tasks", "Restart codex_list source=bridge without cursor",
                          cursor, offset, view)
    records, projects, verified = [], {}, {}
    visible, size, last = 0, 0, None
    for position, task in service.store.records("tasks", light=True, visible=True, reverse=True, through=scan.through):
        try:
            project = listed_project(service, task, projects, verified)
        except (BridgeError, OSError):
            continue
        if project is None:
            continue
        visible += 1
        if visible <= offset:
            continue
        if len(records) == limit:
            break
        if view == "compact":
            task = {k: v for k, v in task.items() if k not in ("process_scan", "workspace_execution_project")}
        else:
            task = service.lifecycle.view(service.store.get("tasks", task["id"]))
            task["active_settings"] = service.trust.current_settings(task)
        if project.get("removed"):
            task["project_removed"] = True
        record = bounded_result(decisions.task_view(task), 128 * 1024)
        # The sum of single-record frames conservatively bounds both copies
        # without serializing a growing page on every insertion or removal.
        size += result_size(record)
        if records and size > PAGE_BUDGET:
            break
        records.append(record)
        last = position
    more = offset + len(records) < visible
    consumed = scan.offset + len(records)
    return {"tasks": records, "view": view,
            "next_offset": consumed if more else None,
            "next_cursor": scan.advance(last, consumed) if more else None}


def request_page(service, task_id=None, cursor=None, limit=50, *, include_descendants=True, checkpoint=False):
    if task_id:
        service.task(task_id, allow_deleted=True, light=True)
    exact = task_id is not None and not include_descendants
    scope = {"task_id": task_id} if exact else {"family_id": task_id}
    # Keep the family prefix (including pre-retention cursors) for all
    # standalone readers. A family position cannot resume an exact page.
    prefix = f"exact_requests:{task_id}:" if exact else f"requests:{task_id or '*'}:"
    epoch = service.store.db.execute("SELECT request_epoch FROM retention_state WHERE id=1").fetchone()[0]
    try:
        if cursor is not None and not cursor.startswith(prefix):
            if cursor.startswith(("requests:", "exact_requests:", "outcome_requests:", "page:")):
                raise BridgeError("Pending-request scope changed; restart without a cursor", code="cursor_expired",
                                  next_steps=["Restart codex_events without requests_cursor or codex_requests without cursor"],
                                  details={"resume_cursor": None, "cursor_kind": "requests"})
            raise ValueError
        parts = cursor[len(prefix):].split(":") if cursor is not None else ["0"]
        if len(parts) not in (1, 2):
            raise ValueError
        cursor_epoch, after = (0, int(parts[0])) if len(parts) == 1 else (int(parts[0]), int(parts[1]))
        if min(cursor_epoch, after) < 0:
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise BridgeError("Invalid pending-request cursor", code='invalid_arguments') from exc
    if cursor is not None and cursor_epoch != epoch:
        raise BridgeError("Pending-request cursor has expired; restart without a cursor", code="cursor_expired",
                          next_steps=["Restart codex_requests or the embedded requests page without its cursor"],
                          details={"resume_cursor": None, "cursor_kind": "requests"})
    if epoch:
        prefix += f"{epoch}:"
    if after > service.store.db.execute("SELECT COALESCE(MAX(rowid),0) FROM requests").fetchone()[0]:
        raise BridgeError("Pending-request cursor is ahead of this request list; restart without a cursor", code='invalid_arguments')
    pending = list(service.store.records("requests", statuses=("pending",), **scope, light=True, after=after, limit=limit + 1))
    summaries, last = [], after
    size = result_size({"requests": []})
    for seq, request in pending[:limit]:
        # Commit the cursor only after the largest served link fits. Never
        # store the profile-specific arguments on a request or a receipt.
        size += appended_size(approval_routes.largest_link(request), first=not summaries)
        if size > REQUEST_PAGE_BUDGET:
            if not summaries:
                raise BridgeError("Pending request metadata exceeds its budget", code="result_too_large")
            break
        summaries.append(request)
        last = seq
    more = any(seq > last for seq, _ in pending)
    return {"requests": summaries, "next_cursor": prefix + str(last) if more else None,
            "has_more": more, "total": service.store.request_count(**scope),
            **({"_requests_tail": prefix + str(last)} if checkpoint and summaries and not more else {})}


async def events(service, after=0, limit=100, wait_seconds=0, task_id=None, include_descendants=True,
                 requests_cursor=None, requests_limit=50, event_offset=0, event_seq=0, view="default",
                 task_ids=None, cursors=None, tasks_offset=0, tasks_cursor=None):
    if view == "outcome":
        return await outcomes.wait(service, task_ids=task_ids, task_id=task_id, cursors=cursors,
            include_descendants=include_descendants, wait_seconds=wait_seconds, tasks_offset=tasks_offset, tasks_cursor=tasks_cursor,
            limit=limit, requests_cursor=requests_cursor, requests_limit=requests_limit)
    if tasks_cursor is not None:
        raise BridgeError(f"codex_events view={view}: argument tasks_cursor does not apply", code="invalid_arguments",
                          next_steps=[outcomes.RESTART])
    initial = None
    if task_id:
        initial = tool_progress.current(service, service.task(task_id, allow_deleted=True, light=True))
    family_root = task_id if task_id and include_descendants else None
    clock = asyncio.get_running_loop().time
    deadline = clock() + min(wait_seconds, 25)
    async with service.changed:
        while True:
            result = service.store.events(after, limit, task_id, family_root=family_root, event_offset=event_offset, event_seq=event_seq, compact=view == "compact")
            page = service.request_page(task_id, requests_cursor, requests_limit,
                                        include_descendants=include_descendants, checkpoint=result["has_more"])
            remaining = deadline - clock()
            if result["events"] or page["total"] or remaining <= 0:
                break
            if task_id and tool_progress.current(service, service.store.task_head(task_id)) != initial:
                break
            try:
                await asyncio.wait_for(service.changed.wait(), remaining)
            except TimeoutError:
                break
    result.update(service.pending_fields(page))
    result["view"] = view
    if task_id:
        task = service.task(task_id, allow_deleted=True, light=True)
        result.update(task_status=task["status"], turn_id=task.get("turn_id"))
        # Completion or revocation can coincide with a timeout. Read the
        # display from the same freshly checked head as status and turn_id.
        if progress := tool_progress.current(service, task):
            result["progress_message"] = progress
        if view == "compact":
            result.update(counts=task["counts"], evidence_complete=task.get("evidence_complete"),
                          workspace_reserved=bool(service.store.claim_count(task.get("root_task_id", task_id))))
    return result
