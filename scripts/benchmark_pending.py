"""Equal live inboxes with different project fan-out. Run benchmark_pages.py --pending."""

from functools import partial
from unittest.mock import patch

from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch

if __package__ in (None, ""):
    from benchmark_metrics import measure
else:
    from .benchmark_metrics import measure


def seed(service, directory, projects, copies):
    """Each family owns a root, two children and one grandchild."""
    paths = [directory / f"p{i}" for i in range(projects)]
    for path in paths:
        path.mkdir()
    with service.store.transaction():
        for index in range(256):
            root = index - index % 4
            parent = (None, root, root + 1, root)[index % 4]
            service.store.save("tasks", {"id": f"T{index}", "thread_id": f"H{index}",
                "project": str(paths[(root // 4) % projects]), "status": "waiting",
                "root_task_id": f"T{root}", "parent_task_id": None if parent is None else f"T{parent}"})
        for i in range(256 * copies):
            service.store.save("requests", {"id": f"R{i}", "task_id": f"T{i % 256}",
                "status": "pending", "kind": "parent_question", "params": {"question": f"Question {i}"}})
    return paths


async def dense(service, directory, projects, samples, *, copies=16):
    paths = seed(service, directory, projects, copies)
    report = {"pending": 256 * copies, "projects": projects, "tasks": 256, "requests_limit": 5}

    async def probe(name, owners, *, prepare=None, **scope):
        call = partial(dispatch, service, "codex_events",
                       {"view": "outcome", "limit": 1, "requests_limit": 5, **scope})
        ids = [f"R{i}" for i in range(256 * copies) if i % 256 in owners]
        def verify(page):
            if (page["pending_requests_total"] != len(ids)
                    or [row["id"] for row in page["pending_requests"]] != ids[:5]
                    or page["pending_requests_has_more"] != (len(ids) > 5)):
                raise ValueError(f"Inconsistent pending scope or order in {name}")
        with patch.object(service, "checked_task", wraps=service.checked_task) as check:
            first = await call()
            verify(first)
        report[name] = {"ids": ids[:5], "total": len(ids), "access_checks": check.call_count,
                        **await measure(service, call, samples, prepare=prepare, verify=verify)}
        return first

    async def change():
        # Advance the revision outside the timed poll, without changing the
        # number, scope or order of questions it must count.
        service.store.update("requests", f"R{256 * copies - 1}", {"params": {"question": "Updated"}})

    all_owners = range(256)
    await probe("global", all_owners)
    await probe("global_exact", all_owners, include_descendants=False)
    await probe("exact", {0}, task_id="T0", include_descendants=False)
    await probe("exact_batch", {0, 5}, task_ids=["T0", "T5"], include_descendants=False)
    await probe("root", range(4), task_id="T0")
    await probe("subtree", {1, 2}, task_id="T1")
    await probe("overlapping_batch", {0, 1, 2, 3, 5, 6}, task_ids=["T0", "T1", "T5"])
    first = await probe("after_write", all_owners, prepare=change)

    async def resume(owners):
        page = await dispatch(service, "codex_events", {"view": "outcome", "limit": 1, "requests_limit": 5,
                              "requests_cursor": first["pending_requests_next_cursor"]})
        expected = [f"R{i}" for i in range(5, 256 * copies) if i % 256 in owners][:5]
        if (page["pending_requests_total"] != len(owners) * copies
                or [r["id"] for r in page["pending_requests"]] != expected):
            raise ValueError("A continuation reused an earlier access decision")

    # No database write distinguishes these polls. An access decision kept
    # across polls would contaminate both the page and the global total.
    hidden = paths[::4]
    for path in hidden:
        path.rmdir()
    visible = {i for i in all_owners if paths[(i // 4) % projects] not in hidden}
    if visible:
        await probe("inaccessible", visible)
    await resume(visible)
    try:
        await dispatch(service, "codex_events", {"view": "outcome", "task_id": "T0"})
    except BridgeError as exc:
        if exc.code != "bridge_error":
            raise
    else:
        raise ValueError("An inaccessible explicit owner was returned")
    for path in hidden:
        path.mkdir()
    await resume(all_owners)
    return report
