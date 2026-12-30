"""Offline broker behavior removed with the 0.4 client profiles."""

import hashlib

from codex_local_mcp import children, tools
from codex_local_mcp.operation_contracts import OPERATIONS
from codex_local_mcp.pagination import Continuation
from codex_local_mcp.security import BridgeError, redact

from . import LEGACY_PLANS, check


def child_page(task_id, refresh, archived, limit, offset, records, cursor, next_offset):
    """Keep the two v0.4 phases over the shared scoped child scan.

    Only discovery tokens go back to an old client. Once native discovery
    finishes it starts the cached pass at offset zero, just as in v0.4.
    The broker checks every opaque token and still owns scope and adoption.
    """
    steps = []
    if refresh or next_offset is not None:
        follow = {"task_id": task_id, "archived": archived, "limit": limit}
        if cursor is not None:
            follow.update(refresh=True, cursor=cursor, offset=offset)
        else:
            follow.update(refresh=False, offset=0 if refresh else next_offset)
        steps.append({"tool": "codex_subagents", "arguments": follow})
    return {"subagents": records, "next_offset": next_offset, "nextCursor": cursor, "next_steps": steps,
            "refresh": refresh, "discovery_complete": cursor is None,
            "note": "Discovery pages show a local snapshot and can repeat children. Finish discovery via nextCursor, "
                    "then page locally with refresh=false, offset=0 and next_offset. Inspect a child with codex_get. "
                    "Parent events include child requests."}


async def snapshot(service, task_id, cursor=None, limit=50, refresh=True, archived=False, offset=0,
                   *, asserted_offset=None):
    """The archived discovery token and local offset were independent."""
    parent = children._parent(service, task_id, cursor is not None)
    if refresh and cursor is None:
        await service.ensure_backend()
        children._confirm_scope(service, parent, children._reader(service))
    codec = Continuation(service.store.scan_identity(), "subagents", children.RESTART, "id-asc-v04",
                         children._scope(parent), refresh, archived, children._reader(service) if refresh else None,
                         limit=100000)
    native, count, checkpoint, token = None, 0, None, None
    if cursor is not None:
        phase, state = codec.read(cursor)
        if phase != "discover" or not service.backend.alive:
            raise codec.expired()
        native, offset, count, checkpoint = state
        if asserted_offset is not None and asserted_offset != offset:
            raise codec.expired()
    if refresh:
        after = await children.discover(service, parent, native, limit, archived)
        if after is not None:
            if not isinstance(after, str) or not after or after == native or redact(after) != after:
                raise codec.expired()
            digest = hashlib.sha256(after.encode()).hexdigest()
            if digest == checkpoint:
                raise codec.expired()
            count += 1
            if count & (count - 1) == 0:
                checkpoint = digest
            token = codec.issue("discover", [after, offset, count, checkpoint])
    heads = service.store.child_heads(parent, archived, service.store.task_watermark(), "", offset, limit + 1)
    records, size = [], 0
    for record in children.summaries(service, parent, heads[:limit]):
        size += tools.result_size(record)
        if size > children.PAGE_BUDGET:
            if not records:
                raise BridgeError("Child metadata exceeds the page budget", code="result_too_large")
            break
        records.append(record)
    next_offset = offset + len(records) if len(records) < len(heads) else None
    return child_page(task_id, refresh, archived, limit, offset, records, token, next_offset)


async def dispatch(service, name, values, *, child_snapshots=False, legacy_plan=False, **kwargs):
    if child_snapshots:
        if name != "codex_subagents":
            raise BridgeError("Child snapshots require codex_subagents", code="invalid_arguments")
        args = tools.arguments(name, values)
        if "cursor" in args and args["refresh"]:
            args.pop("offset")
        check(OPERATIONS[name], args)
        result = await snapshot(service, **args, asserted_offset=values.get("offset"))
        if tools.result_size(result) > tools.RESULT_BUDGET:
            raise BridgeError("Result exceeds the response budget; request a smaller page", code="result_too_large")
        return tools.result_envelope(result)
    if legacy_plan:
        args = tools.arguments(name, values)
        if name != "codex_plans" or args["action"] != "submit":
            raise BridgeError("The v0.4 plan route only accepts submit", code="invalid_arguments")
        if not known_operation(service.store.db, args.get("request_id")):
            check(LEGACY_PLANS, args)
    return await tools.dispatch(service, name, values, **kwargs)


def known_operation(db, key):
    return key and db.execute(
        "SELECT 1 FROM operations WHERE id=? UNION ALL SELECT 1 FROM operation_tombstones WHERE id=? LIMIT 1",
        (key, key)).fetchone()
