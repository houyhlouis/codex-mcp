"""Recover a bound native turn without borrowing a later turn's outcome."""

import asyncio
import json
from dataclasses import dataclass

from . import native_turns
from .catalog_routes import step
from .execution_results import acknowledged_turn, native_error
from .history_access import Access, ITEMS, TURNS, advance, identity, require
from .history_text import hidden
from .lifecycle import TERMINAL
from .security import BridgeError

TURN_PAGES = 5
PAGE_SIZE = 100
ITEM_PAGES = 3
ITEM_READ_LIMIT = 24
SUMMARY_BYTES = 16 * 1024 * 1024
REPORT_LIMIT = 20
RECOVERY_SECONDS = 5


def history_step(task_id, turn_id):
    return step("codex_history", {"task_id": task_id, "kind": "turns", "limit": PAGE_SIZE},
        turn_id=turn_id, reason=f"Find turn {turn_id}. Follow nextCursor and use that turn's items_read.")


def _unresolved(task_id, thread_id, turn_id, generation, reason):
    return {"task_id": task_id, "thread_id": thread_id, "turn_id": turn_id, "generation": generation,
        "status": "unresolved", "reason": reason, "source": "native_history", "automatic_retry": False,
        "next_step": f"Turn {turn_id} is unresolved and needs recovery. Inspect codex_history for task_id {task_id} and "
                     "retry codex_resume with a new operation_id. Do not repeat the original action.",
        "next_steps": [history_step(task_id, turn_id), step("codex_resume", {"task_id": task_id})]}


def _prior(store, task_id, *, revision=None):
    row = store.db.execute("""SELECT json_extract(data,'$.execution_recovery') FROM reconciliation_reports
        WHERE task_id=? AND (? IS NULL OR task_revision=?)""", (task_id, revision, revision)).fetchone()
    return json.loads(row[0]) if row and row[0] else {}


def unresolved_hint(service, task, record):
    """An execution can outlast its task's current turn or connection."""
    live = (task.get("turn_id") == record["turn_id"] and task.get("thread_id") == record["thread_id"]
            and task["status"] not in ("needs_resume", "uncertain") and service.backend.alive)
    # A failed explicit read leaves the live head intact. Its unresolved
    # observation takes precedence over progress from that same revision.
    prior = _prior(service.store, task["id"], revision=task["revision"] if live else None)
    for entry in prior.get("turns", ()):
        if (entry.get("task_id") == task["id"] == record["bridge_task_id"]
                and entry.get("thread_id") == record["thread_id"] and entry.get("turn_id") == record["turn_id"]
                and entry.get("generation") == record["generation"] and entry.get("status") == "unresolved"
                and (not live or prior.get("observed_generation") == task.get("verified_generation") == service.backend.generation)):
            return _unresolved(task["id"], record["thread_id"], record["turn_id"], record["generation"], entry["reason"])
    if live:
        return None
    return _unresolved(record["bridge_task_id"], record["thread_id"], record["turn_id"],
                       record["generation"], "turn_not_verified")


@dataclass(frozen=True)
class Binding:
    operation: str
    generation: int | str | None
    execution: str | None
    native_id: str


@dataclass(frozen=True)
class TurnRevision:
    status: str
    ordinal: int
    revision: int


def _bindings(service, task):
    # Imported lazily because the Tasks adapter also calls unresolved_hint.
    from .protocol_tasks import recovery_handles

    store = service.store
    owner, thread = task["id"], task["thread_id"]
    groups = {}
    for record, ack in recovery_handles(store, owner, thread):
        turn = record["turn_id"]
        groups.setdefault(turn, set()).add(Binding(record["operation_id"], record["generation"],
            record["id"], (ack or {}).get("native_turn_id", turn)))
    rows = store.db.execute("""SELECT n.turn_id,n.operation_id,json_extract(n.data,'$.tool') tool,
            json_extract(n.data,'$.generation') generation,json_extract(o.result,'$.verified_generation') original
        FROM plan_nodes n JOIN operations o ON o.id=n.operation_id
        WHERE n.task_id=? AND json_extract(n.data,'$.thread_id')=? AND n.turn_id IS NOT NULL
          AND n.status IN ('dispatching','running','uncertain')""", (owner, thread))
    for row in rows:
        turn = row["turn_id"]
        ack = acknowledged_turn(store, row["tool"], row["operation_id"])
        if (ack and (ack["task_id"], ack["thread_id"], ack["turn_id"]) != (owner, thread, turn)
                or row["generation"] is not None and row["original"] is not None and row["generation"] != row["original"]):
            raise BridgeError("Stored plan and its turn acknowledgement disagree", code="state_invalid")
        groups.setdefault(turn, set()).add(Binding(row["operation_id"], row["generation"] or row["original"],
            None, (ack or {}).get("native_turn_id", turn)))
    return groups


def _ledger(store, task, groups):
    rows = store.db.execute("""SELECT u.turn_id,u.thread_id,u.status,u.ordinal,u.revision
        FROM json_each(?) ids JOIN turns u ON u.task_id=? AND u.turn_id=ids.value""",
        (json.dumps(list(groups)), task["id"]))
    ledger = {row["turn_id"]: TurnRevision(row["status"], row["ordinal"], row["revision"])
              for row in rows if row["thread_id"] == task["thread_id"]}
    require(ledger.keys() == groups.keys())
    return ledger


async def _last_message(access, turn_id):
    """Read from the newest end. A summary page can omit the final answer."""
    cursor, seen = None, set()
    for _ in range(ITEM_PAGES):
        page = await access.call(ITEMS, turnId=turn_id, cursor=cursor, limit=PAGE_SIZE, sortDirection="desc",
                                 **access.options(ITEMS, output=True))
        for row in page["data"]:
            item = row["item"]
            access.match(row, turn_id, item["id"])
            access.match(item, turn_id, item["id"])
            require(not hidden(row) and not hidden(item) and item["id"] not in seen)
            seen.add(item["id"])
            if item["type"] == "agentMessage":
                if (item.get("phase") in (None, "final_answer")
                        and isinstance(item.get("text"), str) and item["text"]):
                    return {k: item[k] for k in ("id", "type", "text", "phase") if k in item}
                return None
        after = advance(page, cursor=cursor)
        if not after:
            break
        cursor = after[0]
    return None


def _header(turn):
    fields = {k: turn[k] for k in ("id", "rootTurnId", "status") if k in turn}
    for key in ("durationMs", "startedAt", "completedAt"):
        if type(turn.get(key)) is int:
            fields[key] = turn[key]
    if turn.get("error") is not None and not hidden(turn["error"]):
        fields["error"] = native_error(turn["error"])
    return fields


async def _history(access, head, checkpoint):
    """Scan bounded descending headers, resuming only in this exact read scope."""
    codec = access.codec("execution_recovery", ((head or {}).get("id"), (head or {}).get("status")))
    cursor, headers, duplicates = None, {}, set()
    if checkpoint:
        try:
            cursor, = codec.read(checkpoint)
        except BridgeError:
            pass  # A changed connection or retention epoch restarts the scan.
    seen = set()
    for _ in range(TURN_PAGES):
        page = await access.call(TURNS, cursor=cursor, limit=PAGE_SIZE, sortDirection="desc", itemsView="notLoaded")
        if head and cursor is None and page["data"]:
            first = page["data"][0]
            if (head["id"] not in (first["id"], first.get("rootTurnId"))
                    or first["id"] == head["id"] and first["status"] != head["status"]):
                raise _HeadChanged("Saved history changed during execution recovery", code="state_conflict")
        for turn in page["data"]:
            key = identity(turn["id"])
            access.match(turn, key)
            if key in headers or hidden(turn):
                duplicates.add(key)
            headers[key] = _header(turn)
        after = advance(page, cursor=cursor)
        if not after:
            return headers, duplicates, None
        cursor = after[0]
        require(cursor not in seen)
        seen.add(cursor)
    return headers, duplicates, codec.issue(cursor)


class _HeadChanged(BridgeError):
    """Discard this pass and let resume retry the complete observation."""


@dataclass
class Recovery:
    access: Access
    bindings: dict[str, set[Binding]]
    ledger: dict[str, TurnRevision]
    turns: dict
    outcomes: list
    checkpoint: str | None = None

    def current(self):
        self.access.check()
        service = self.access.service
        task = service.task(self.access.task_id, light=True)
        return (service.trust.verified(task) and self.bindings == _bindings(service, task)
                and self.ledger == _ledger(service.store, task, self.bindings))

    def settle_before_head(self, head, observed):
        """Delayed saved history may prove A without authorizing any change to B."""
        if not head or not observed or head == observed or observed not in self.turns:
            return False
        service, task_id = self.access.service, self.access.task_id
        newer = service.lifecycle.turn(task_id, head)
        if (not newer or newer["thread_id"] != self.access.thread_id
                or newer["ordinal"] <= self.ledger[observed].ordinal):
            return False
        with service.store.transaction():
            self.apply(before=newer["ordinal"])
        return True

    def apply(self, *, before=None):
        """Commit historical results without changing the active projection or claims."""
        from .protocol_tasks import settle_recovered

        service, task_id = self.access.service, self.access.task_id
        current = service.store.task_head(task_id)
        for turn_id, turn in self.turns.items():
            if current.get("turn_id") != turn_id and (before is None or self.ledger[turn_id].ordinal < before):
                service.lifecycle.settle_historical(task_id, turn)
        settle_recovered(service.store, (binding.execution for group in self.bindings.values()
                                         for binding in group if binding.execution))

    def report(self):
        unresolved = [t for t in self.outcomes if t["status"] == "unresolved"]
        rows = sorted(self.outcomes, key=lambda t: t["status"] != "unresolved")
        return {"checked": len(rows), "unresolved": len(unresolved), "turns": rows[:REPORT_LIMIT],
                "has_more": len(rows) > REPORT_LIMIT, "history_has_more": bool(self.checkpoint),
                "observed_generation": self.access.backend.generation}


async def collect(service, task, head):
    """No transaction spans native I/O. Only a freshly verified owner may settle."""
    groups = _bindings(service, task)
    if not groups:
        return None
    require(service.trust.verified(task))
    access = Access(service, task)
    ledger = _ledger(service.store, task, groups)
    result = Recovery(access, groups, ledger, {}, [])
    owner, thread = task["id"], task["thread_id"]
    current = (head or {}).get("id")
    pending = [key for key in groups if ledger[key].status not in TERMINAL]
    if not pending:
        return result
    scope = native_turns.for_task(service.store, owner)
    headers, ambiguous, unavailable = {}, set(), None
    reads, remaining = 0, SUMMARY_BYTES
    try:
        async with asyncio.timeout(RECOVERY_SECONDS):
            previous = _prior(service.store, owner)
            headers, ambiguous, result.checkpoint = await _history(access, head, previous.get("checkpoint"))
            scope.known.update(headers)
            for key in sorted(pending, key=lambda k: k != current):
                turn = headers.get(key)
                if (not turn or key in ambiguous or turn["status"] not in TERMINAL
                        or not native_turns.recoverable(turn, scope, headers, groups[key])
                        or reads >= ITEM_READ_LIMIT):
                    continue
                reads += 1
                result.turns[key] = {**turn, "items": []}
                try:
                    message = await _last_message(access, key)
                except (BridgeError, TimeoutError, OSError):
                    access.check()
                    message = None
                if message:
                    size = len(message["text"].encode())
                    if size > remaining:
                        del result.turns[key]
                        reads = ITEM_READ_LIMIT
                    else:
                        result.turns[key]["items"].append(message)
                        remaining -= size
    except _HeadChanged:
        raise
    except (BridgeError, TimeoutError, OSError) as exc:
        access.check()
        unavailable = "history_unavailable:" + getattr(exc, "code", type(exc).__name__)
    for key in pending:
        turn = headers.get(key)
        if key in result.turns:
            settled = result.turns[key]
            result.outcomes.append({"turn_id": key, "status": settled["status"], "source": "native_history",
                                    "summary_status": "final" if settled["items"] else "unavailable"})
            continue
        if key == current and head["status"] == "inProgress" and key not in ambiguous:
            result.outcomes.append({"turn_id": key, "status": "inProgress", "source": "native_history"})
            continue
        if unavailable:
            reason = unavailable
        elif not turn:
            reason = "history_window_incomplete" if result.checkpoint else "turn_missing"
        elif key in ambiguous or not native_turns.recoverable(turn, scope, headers, groups[key]):
            reason = "ambiguous_turn"
        elif turn["status"] not in TERMINAL:
            reason = "turn_not_terminal"
        else:
            reason = "item_read_budget"
            result.checkpoint = previous.get("checkpoint")
        generation = next(iter(groups[key])).generation
        result.outcomes.append(_unresolved(owner, thread, key, generation, reason))
    if not head or current in pending and head["status"] in TERMINAL and (
            current not in result.turns or result.turns[current]["status"] != head["status"]):
        raise BridgeError("Bound native turn history is incomplete or ambiguous. Inspect codex_history and retry codex_resume",
            code="state_conflict", uncertain=True, ids={"task_id": owner, "thread_id": thread, "turn_id": current},
            details={"execution_recovery": result.report()})
    return result
