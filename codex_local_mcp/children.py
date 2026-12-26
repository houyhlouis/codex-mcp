"""Synchronize native descendants, then page the verified local ownership tree.

One call reads at most one discovery page. No transaction or family lock spans
native I/O. The adoption owner verifies each join under its existing lock.
The local watermark is taken after the final join so duplicate native rows
and descendants adopted between pages cannot move the delivery position.
"""

import hashlib
from pathlib import Path

from . import evidence_routes, native_sessions
from .catalog_routes import step
from .backend import OptionalCapabilityUnavailable
from .pagination import Continuation
from .results import bounded_result, result_size
from .security import BridgeError, redact

PAGE_BUDGET = 6 * 1024 * 1024
RESTART = "Restart codex_subagents on the available parent without cursor"
SOURCE_KINDS = ["subAgent", "subAgentThreadSpawn", "subAgentReview", "subAgentCompact", "subAgentOther"]


def _parent(service, task_id, continuing):
    try:
        parent = service.checked_task(service.store.child_parent(task_id))
        project = Path(parent["project"]).stat()
        return {**parent, "directory_identity": (project.st_dev, project.st_ino)}
    except (BridgeError, OSError) as exc:
        if not continuing or (isinstance(exc, BridgeError) and exc.code == "state_invalid"):
            raise
        raise BridgeError(f"Child listing scope is unavailable. {RESTART}", code="cursor_expired",
                          next_steps=[RESTART], details={"cursor_kind": "subagents", "resume_cursor": None}) from exc


def _scope(parent):
    return tuple(parent.get(k) for k in ("id", "thread_id", "session_id", "parent_task_id", "root_task_id",
                                         "project_id", "project", "directory_identity", "archived"))


def _reader(service):
    return service.resources.connection, service.backend.generation, service.backend.version, service.trust.account_epoch


def _confirm_scope(service, parent, reader):
    if (not service.backend.alive or _reader(service) != reader
            or _scope(_parent(service, parent["id"], True)) != _scope(parent)):
        raise BridgeError(RESTART, code="cursor_expired", next_steps=[RESTART],
                          details={"cursor_kind": "subagents", "resume_cursor": None})


async def discover(service, parent, native, limit, archived):
    """Fetch one native page without broadening a rejected scope."""
    if not parent.get("thread_id"):
        raise BridgeError("Native discovery requires a bound parent thread", code="scope_unverified",
                          next_steps=["Wait for the parent thread or use refresh=false for cached descendants"])
    reader = _reader(service)
    def guard():
        _confirm_scope(service, parent, reader)

    try:
        page = await service.backend.call("thread/list", {"ancestorThreadId": parent["thread_id"],
            "cursor": native, "limit": limit, "archived": archived, "sourceKinds": SOURCE_KINDS,
            **native_sessions.discovery_filters(service.backend)})
    except OptionalCapabilityUnavailable as exc:
        exc.next_steps.append("Restart codex_subagents with refresh=false and no cursor for cached descendants only")
        raise
    except BridgeError:
        guard()
        raise
    guard()
    if not archived:
        for thread in page["data"]:
            if thread["id"] == parent["thread_id"] or thread.get("archived"):
                continue
            known = service.task_for_thread(thread["id"])
            if known and (known["id"] in service.loaded or known.get("archived") or known.get("deleted")
                          or not service.store.has_ancestor(known["id"], parent["id"])):
                continue
            await service.adopt_message_thread({"thread": thread}, ancestor_id=parent["id"], scope_guard=guard)
            # A join awaits native I/O. A later row must not be joined in
            # another connection or after losing access to this branch.
            guard()
    return page.get("nextCursor")


def summaries(service, parent, heads):
    """One projection page, one subtree aggregation, one family accounting snapshot."""
    if not heads:
        return
    family = parent.get("root_task_id") or parent["id"]
    stats = service.store.child_stats(parent, [head["id"] for head in heads])
    usage = service.resources.usage(parent["id"], compact=True)
    budget, stop = service.resources.policy(family)
    reserved = bool(service.store.claim_count(family))
    for head in heads:
        count, status = stats[head["id"]]
        capability = head.get("can_accept_direct_input")
        summary = {k: head.get(k) for k in ("id", "thread_id", "parent_task_id", "root_task_id", "status",
            "turn_id", "turn_status", "revision", "counts", "evidence_complete")}
        summary.update(archived=bool(head.get("archived")),
            can_accept_direct_input=capability if type(capability) is bool else None,
            family_status=status, pending_requests_total=count, family_usage=usage,
            workspace_reserved=reserved, budget=budget, budget_stop=stop)
        # Limit display text separately. A truncated ID is never actionable.
        summary.update(bounded_result({k: head.get(k) for k in ("nickname", "name", "agent_role")}, 8192))
        yield summary


async def page(service, task_id, cursor=None, limit=50, refresh=True, archived=False, offset=0,
               *, snapshots=False, asserted_offset=None):
    if cursor is not None and offset:
        raise BridgeError("Use cursor or offset separately", code="invalid_arguments")
    parent = _parent(service, task_id, cursor is not None)
    if refresh and cursor is None:
        await service.ensure_backend()
        _confirm_scope(service, parent, _reader(service))
    codec = Continuation(service.store.scan_identity(), "subagents", RESTART,
                         "id-asc-v04" if snapshots else "id-asc", _scope(parent), refresh, archived,
                         _reader(service) if refresh else None, limit=100000)
    phase, state = codec.read(cursor) if cursor is not None else ("discover" if refresh else "deliver", None)
    records, token, next_offset = [], None, None
    if phase == "discover":
        native, count, checkpoint = None, 0, None
        if state:
            native, offset, count, checkpoint = state
            if (asserted_offset is not None and asserted_offset != offset) or not service.backend.alive:
                raise codec.expired()
        after = await discover(service, parent, native, limit, archived)
        if after is not None:
            # Checkpoint powers of two to catch cycles with constant token size.
            if not isinstance(after, str) or not after or after == native or redact(after) != after:
                raise codec.expired()
            digest = hashlib.sha256(after.encode()).hexdigest()
            if digest == checkpoint:
                raise codec.expired()
            count += 1
            if count & (count - 1) == 0:
                checkpoint = digest
            token = codec.issue("discover", [after, offset, count, checkpoint])
        else:
            phase, state = "deliver", None

    if phase == "deliver" or snapshots:
        # v0.4 clients see this verified local window on each discovery
        # response. Only the canonical delivery phase advances a keyset.
        watermark, last, consumed = state if state and not snapshots else (service.store.task_watermark(), "", offset)
        heads = service.store.child_heads(parent, archived, watermark, last, offset, limit + 1)
        size = 0
        for record in summaries(service, parent, heads[:limit]):
            size += result_size(record if snapshots else evidence_routes.budget(record, "full"))
            if size > PAGE_BUDGET:
                if not records:
                    raise BridgeError("Child metadata exceeds the page budget", code="result_too_large")
                break
            records.append(record)
        if len(records) < len(heads):
            next_offset = consumed + len(records)
            if not snapshots:
                token = codec.issue("deliver", [watermark, records[-1]["id"], next_offset])

    if snapshots:
        from .legacy_catalog import child_page
        return child_page(task_id, refresh, archived, limit, offset, records, token, next_offset)

    steps = []
    if token is not None:
        steps.append(step("codex_subagents", {
            "task_id": task_id, "cursor": token, "refresh": refresh, "archived": archived, "limit": limit}))
    return {"subagents": records, "nextCursor": token, "next_offset": next_offset, "next_steps": steps,
            "refresh": refresh, "discovery_complete": phase == "deliver",
            "note": "Follow nextCursor until null. Inspect a child with codex_get. Parent events include child requests."}
