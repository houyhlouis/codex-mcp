"""Recover a bound native turn without borrowing a later turn's outcome."""

import asyncio
import json
from dataclasses import dataclass

from . import native_turns
from .catalog_routes import step
from .execution_results import acknowledged_turn, native_error
from .history_access import Access, ITEMS, TURNS, advance, digest, identity, require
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


def _checkpoint(store, task_id):
    row = store.db.execute("""SELECT json_extract(data,'$.execution_recovery.checkpoint')
        FROM reconciliation_reports WHERE task_id=? AND json_type(data,'$.execution_recovery.checkpoint')='object'""",
        (task_id,)).fetchone()
    return json.loads(row[0]) if row else None


def unresolved_hint(service, task, record):
    """An execution can outlast its task's current turn or connection."""
    live = (task.get("turn_id") == record["turn_id"] and task.get("thread_id") == record["thread_id"]
            and task["status"] not in ("needs_resume", "uncertain") and service.backend.alive)
    # A failed explicit read leaves the live head intact. Its unresolved
    # observation takes precedence over progress from that same revision.
    # Keep the private scan state out of the polling path.
    prior = service.store.db.execute("""SELECT json_extract(data,'$.execution_recovery.turns'),
        json_extract(data,'$.execution_recovery.observed_generation') FROM reconciliation_reports
        WHERE task_id=? AND (?=0 OR task_revision=?)""", (task["id"], live, task["revision"])).fetchone()
    for entry in json.loads(prior[0]) if prior and prior[0] else ():
        if (entry.get("task_id") == task["id"] == record["bridge_task_id"]
                and entry.get("thread_id") == record["thread_id"] and entry.get("turn_id") == record["turn_id"]
                and entry.get("generation") == record["generation"] and entry.get("status") == "unresolved"
                and (not live or prior[1] == task.get("verified_generation") == service.backend.generation)):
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
                if native_turns.is_answer(item, turn_id, access.thread_id):
                    return {k: item[k] for k in ("id", "type", "text", "phase") if k in item}
                return None
        after = advance(page, cursor=cursor)
        if not after:
            break
        cursor = after[0]
    return None


def _header(turn):
    fields = {k: turn[k] for k in ("id", "rootTurnId", "status") if k in turn}
    if turn.get("rootTurnId") is not None:
        identity(turn["rootTurnId"])
    for key in ("durationMs", "startedAt", "completedAt"):
        if type(turn.get(key)) is int and 0 <= turn[key] < 2**63:
            fields[key] = turn[key]
    if turn.get("error") is not None:
        require(isinstance(turn["error"], dict))
        if not hidden(turn["error"]):
            fields["error"] = native_error(turn["error"])
    return fields


class _History:
    """One bounded pass. Only bound logical and physical IDs survive a continuation."""

    def __init__(self, recovery, head, pending, checkpoint):
        self.access = recovery.access
        self.head = head
        self.pages = TURN_PAGES
        self.position = [None, 0, None]
        self.headers, self.errors = {}, {}
        self.wanted = set(pending)
        scope = []
        for key in sorted(pending):
            bindings = sorted(recovery.bindings[key], key=lambda b: (b.operation, b.execution or ""))
            self.wanted.update(b.native_id for b in bindings)
            scope.append((key, vars(recovery.ledger[key]), [vars(b) for b in bindings]))
        authority = [self.access.task.get(k) for k in ("access", "native_permission_profile",
            "native_model_provider", "approval_mode", "approvals_reviewer")]
        observed = None
        if head:
            self.access.match(head, identity(head["id"]))
            observed = {**_header(head), "hidden": hidden(head)}
            if observed.get("status") == "inProgress":
                # Elapsed time can advance while the same newer turn runs.
                observed.pop("durationMs", None)
        self.codec = self.access.codec("execution_recovery", digest((observed, scope, authority)))
        if isinstance(checkpoint, dict) and isinstance(checkpoint.get("headers"), dict):
            try:
                position, signature = self.codec.read(checkpoint.get("token"))
            except BridgeError:
                return  # A changed owner, connection, head or retention epoch restarts at the newest page.
            if signature == digest(checkpoint["headers"]):
                self.position, self.headers = position, checkpoint["headers"]

    def checkpoint(self):
        return {"token": self.codec.issue(self.position, digest(self.headers)), "headers": self.headers}

    async def page(self, cursor):
        self.pages -= 1
        page = await self.access.call(TURNS, cursor=cursor, limit=PAGE_SIZE, sortDirection="desc", itemsView="notLoaded")
        require(self.head or not page["data"])
        if self.head and cursor is None and page["data"]:
            first = page["data"][0]
            if (self.head["id"] not in (first["id"], first.get("rootTurnId"))
                    or first["id"] == self.head["id"] and first["status"] != self.head["status"]):
                raise _HeadChanged("Saved history changed during execution recovery", code="state_conflict")
        for turn in page["data"]:
            self.access.match(turn, identity(turn["id"]))
        return page

    async def scan(self):
        seen = set()
        while self.position and self.pages:
            cursor = self.position[0]
            page = await self.page(cursor)
            for turn in page["data"]:
                key = turn["id"]
                if key not in self.wanted:
                    continue
                if key in self.headers or hidden(turn) or self.head and key == self.head["id"] and hidden(self.head):
                    self.headers[key] = None  # Ambiguous even across later pages and explicit resumes.
                    continue
                header = self.headers[key] = _header(turn)
                if "error" in header:
                    self.errors[key] = header.pop("error")
                    header["error_source"] = [cursor, digest(self.errors[key])]
            self.position = advance(page, self.position, cursor=cursor)
            if self.position:
                require(self.position[0] not in seen)
                seen.add(self.position[0])

    async def verified(self, key):
        """Error text stays out of checkpoints. Re-read its page under the same cap."""
        header = dict(self.headers[key])
        source = header.pop("error_source", None)
        if source and key not in self.errors:
            if not self.pages:
                return None
            page = await self.page(source[0])
            # Several failed bindings may share this page. Check them all
            # before making any of its error payloads available.
            errors = {}
            for row in page["data"]:
                entry = self.headers.get(row["id"])
                if not entry or "error_source" not in entry:
                    continue
                require(row["id"] not in errors and not hidden(row))
                checked = _header(row)
                error = checked.pop("error", None)
                require(error is not None and {**checked, "error_source": [source[0], digest(error)]} == entry)
                errors[row["id"]] = error
            require(key in errors)
            self.errors.update(errors)
        if source:
            header["error"] = self.errors[key]
        return header


class _HeadChanged(BridgeError):
    """Discard this pass and let resume retry the complete observation."""


class UnresolvedHead(BridgeError):
    """Retain a private continuation even when the head cannot be projected."""

    def __init__(self, result, current):
        self.recovery = result
        super().__init__("Bound native turn history is incomplete or ambiguous. Inspect codex_history and retry codex_resume",
            code="state_conflict", uncertain=True, ids={"task_id": result.access.task_id,
                "thread_id": result.access.thread_id, "turn_id": current},
            details={"execution_recovery": result.report()})


@dataclass
class Recovery:
    access: Access
    bindings: dict[str, set[Binding]]
    ledger: dict[str, TurnRevision]
    turns: dict
    outcomes: list
    checkpoint: dict | None = None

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
    pending = sorted((key for key in groups if ledger[key].status not in TERMINAL), key=lambda k: k != current)
    if not pending:
        return result
    scope = native_turns.for_task(service.store, owner)
    headers, ambiguous, unavailable = {}, set(), None
    deferred = set()
    reads, remaining = 0, SUMMARY_BYTES
    try:
        async with asyncio.timeout(RECOVERY_SECONDS):
            history = _History(result, head, pending, _checkpoint(service.store, owner))
            await history.scan()
            headers = history.headers
            scope.known.update(headers)
            if history.position:
                result.checkpoint = history.checkpoint()
            for key in pending:
                turn = headers.get(key)
                if key in headers and (not turn or key == current and turn["status"] != head["status"]
                        or not native_turns.recoverable(turn, scope, headers, groups[key])):
                    ambiguous.add(key)
                    continue
                if (history.position or not turn or turn["status"] not in TERMINAL or reads >= ITEM_READ_LIMIT):
                    continue
                turn = await history.verified(key)
                if not turn:
                    deferred.add(key)
                    if not result.checkpoint:
                        result.checkpoint = history.checkpoint()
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
                    if size > SUMMARY_BYTES:
                        continue  # Pin the explicit absence. Another pass cannot make this item fit.
                    if size > remaining:
                        del result.turns[key]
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
        if key == current and head["status"] == "inProgress" and turn and key not in ambiguous and not unavailable:
            result.outcomes.append({"turn_id": key, "status": "inProgress", "source": "native_history"})
            continue
        if unavailable:
            reason = unavailable
        elif key in ambiguous:
            reason = "ambiguous_turn"
        elif history.position or key in deferred:
            reason = "history_window_incomplete"
        elif not turn:
            reason = "turn_missing"
        elif turn["status"] not in TERMINAL:
            reason = "turn_not_terminal"
        else:
            reason = "item_read_budget"
        generation = next(iter(groups[key])).generation
        result.outcomes.append(_unresolved(owner, thread, key, generation, reason))
    if not head or current in pending and head["status"] in TERMINAL and (
            current not in result.turns or result.turns[current]["status"] != head["status"]):
        raise UnresolvedHead(result, current)
    return result
