"""Explicit recovery observations. An acknowledgement is not completed work."""

import asyncio
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from itertools import chain
from types import MappingProxyType
from typing import Literal

from .catalog_routes import step
from .evidence import message_projection
from .execution_recovery import Recovery, UnresolvedHead
from .history_text import hidden
from .lifecycle import TERMINAL
from .security import BridgeError, redact
from .supervision import touch
from . import processes, workspace_processes, native_turns
from .results import bounded_result

JOURNAL_LIMIT = 150
ITEM_LIMIT = 100
SUMMARY_PAGE_LIMIT = 2
OPERATION_LIMIT = 20
OPERATION_ROW_BYTES = 65536
OPERATION_BYTES = 256 * 1024
RECOVERY_SECONDS = 5


def _freeze(value):
    """Detach JSON values from the backend before another await."""
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(map(_freeze, value))
    return value


def _json_value(value):
    if isinstance(value, MappingProxyType):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return list(map(_json_value, value))
    return value


@dataclass(frozen=True)
class ClaimDecision:
    native_status: str
    goal_status: str | None
    states: Mapping[str, bool]


@dataclass(frozen=True)
class ClaimObservation:
    """One native read pass, including the revisions it can safely replace."""
    task: Mapping
    generation: int
    protocol_epoch: int
    revisions: Mapping[str, int]
    native: Mapping
    goal: object
    turn: Mapping | None
    queue: tuple
    terminals: tuple
    observed_at: float
    thread_changed: bool
    bound: Recovery | None = None

    @classmethod
    def capture(cls, task, generation, protocol_epoch, revisions, native, final, goal, turn, queue, terminals, bound=None):
        changed = (final["id"] != native["id"] or final["cwd"] != native["cwd"]
                   or final["status"]["type"] != native["status"]["type"])
        # Keep only the fields used by classification, reporting and reservation reconciliation.
        thread = {"id": native["id"], "cwd": native["cwd"], "status": {"type": native["status"]["type"]}}
        submissions = [{k: entry.get(k) for k in ("id", "queuedSubmissionId", "clientUserMessageId")}
                       for entry in queue]
        commands = [{"command": entry.get("command")} if isinstance(entry, dict) else None for entry in terminals]
        return cls(_freeze(task), generation, protocol_epoch, _freeze(revisions), _freeze(thread),
                   _freeze(goal), _freeze(turn), _freeze(submissions), _freeze(commands), time.time(), changed, bound)

    def current(self, service):
        task_id = self.task["id"]
        return (service.backend.alive and self.generation == service.backend.generation
                and task_id not in service.protocol_quarantine
                and self.protocol_epoch == service.protocol_epochs.get(task_id, 0)
                and service.task(task_id, allow_deleted=True, light=True)["revision"] == self.task["revision"]
                and (self.bound is None or self.bound.current()))

    def classify(self, same_path) -> ClaimDecision | Literal["invalid_shape", "invalid_state"]:
        result = classify_native_claims(self.task, self.native, self.goal, self.turn, self.queue,
            self.terminals, self.native["status"]["type"] == "notLoaded", same_path)
        if isinstance(result, str):
            return result
        native_status, goal_status, states = result
        return ClaimDecision(native_status, goal_status, MappingProxyType(states))

    def report(self, decision):
        turn = self.turn
        loaded = decision.native_status != "notLoaded"
        checked = loaded and not processes.relevant(self.task)
        return {"generation": self.generation, "observed_at": self.observed_at,
            "thread_status": decision.native_status, "latest_turn": {"id": turn["id"], "status": turn["status"],
                **({"source": "journal", "event_seq": turn["_source_event_seq"]} if "_source_event_seq" in turn else {})} if turn else None,
            "goal_status": decision.goal_status, "queue": _json_value(self.queue[:200]),
            "queue_total": len(self.queue), "background_terminals": len(self.terminals) if checked else None,
            "background_terminals_checked": checked, "current_backend_background_terminals": len(self.terminals) if loaded else None}


def classify_native_claims(
    task, native, goal, turn, queue, terminals, not_loaded, same_path
) -> tuple[str, str | None, dict[str, bool]] | Literal["invalid_shape", "invalid_state"]:
    """Return (native_status, goal_status, states) or the validation branch that failed."""
    if (not isinstance(native, Mapping) or not isinstance(native.get("status"), Mapping)
            or not isinstance(goal, Mapping) or any(not isinstance(t, Mapping) for t in terminals)):
        return "invalid_shape"
    native_status = native.get("status", {}).get("type")
    goal_value = goal.get("goal")
    goal_status = goal_value.get("status") if isinstance(goal_value, Mapping) else None
    if (native_status not in ("active", "idle", "notLoaded") or "goal" not in goal
            or native.get("id") != task["thread_id"]
            or (task.get("turn_id") is not None and not turn)
            or (turn is not None and (not isinstance(turn, Mapping) or not turn.get("id")
                or not isinstance(turn.get("status"), str) or turn["status"] not in TERMINAL | {"inProgress"}))
            or not native.get("cwd") or not same_path(native["cwd"], task.get("native_cwd", task["project"]))
            or (goal_value is not None and goal_status not in ("active", "paused", "blocked", "complete"))):
        return "invalid_state"
    running = bool(turn and turn.get("status") == "inProgress")
    # The native list has no portable completion-status field.
    background = bool(terminals)
    # A consumed queue entry can be between removal and turn/started. An
    # active thread with no current running turn remains a background claim.
    active_thread = native_status == "active" and not running
    states = {"goal": bool(goal_value and goal_status == "active"), "queue": bool(queue),
              "turn": running, "background": background or active_thread,
              "uncertain": not_loaded and (not turn or turn["status"] not in TERMINAL)}
    return native_status, goal_status, states


class _RecoveryConflict(Exception):
    """Abort the transaction if recovery cannot commit as a whole."""


def _recover_projection(service, observation, decision, turn):
    task_id = observation.task["id"]
    current = service.task(task_id, light=True)
    service.assert_writable_session(current, allow_recovery=True)
    newer_terminal = (turn and current.get("turn_id") == turn["id"]
        and current.get("turn_status") in TERMINAL and turn["status"] == "inProgress")
    if newer_terminal:
        service.lifecycle.gap(task_id, "history_mismatch")
    if current["status"] in ("needs_resume", "uncertain", "starting") or (turn and
            (current.get("turn_id") != turn["id"] or current.get("turn_status") != turn["status"]) and not newer_terminal):
        current = service.task(task_id, light=True)
        recovered_turn = {**turn, "status": current["turn_status"]} if newer_terminal else turn
        current = service.lifecycle.recover(task_id, recovered_turn, decision.native_status == "active",
                                            expected_revision=current["revision"], bound=observation.bound)
    if current["status"] == "needs_resume" or (turn and (current.get("turn_id") != turn["id"] or
            current.get("turn_status") != turn["status"] and not newer_terminal)):
        raise _RecoveryConflict()
    if observation.queue and not decision.states["turn"] and current["status"] != "queued":
        service.lifecycle.queued(task_id, {"status": "queued"})
    if current.get("verified_generation") != observation.generation:
        service.lifecycle.metadata(task_id, {"verified_generation": observation.generation})
    if observation.bound:
        observation.bound.apply()
    processes.acknowledge(service, task_id)


def apply_claims(service, observation: ClaimObservation, decision: ClaimDecision, scanned, release_snapshot,
                 *, explicit, recovery) -> Literal["stale", "conflict", "rolled_back", "applied"]:
    """Validate after the process read and commit synchronously, with no intervening await."""
    task = observation.task
    task_id = task["id"]
    # A new command can invalidate a scan without changing an existing background claim.
    if (scanned is False or not observation.current(service)
            or scanned and scanned.get("_activity") != service.process_activity.get(task["project"], 0)
            or service.workspace_snapshot(task.get("root_task_id", task_id)) != release_snapshot):
        return "stale"
    states = decision.states
    running = states["turn"]
    turn = _json_value(observation.turn)
    conflicted = False
    try:
        with service.store.transaction():
            for kind, active in states.items():
                current = service.claim_snapshot(task_id, kind)
                if kind == "background" and not active and current and workspace_processes.held(current):
                    continue
                if kind == "uncertain" and active:
                    continue
                operation_id = (current or {}).get("data", {}).get("operation_id")
                if ((task_id, kind) in service.intent_inflight or
                        operation_id in service.operation_tasks and operation_id != service.current_operation.get()):
                    conflicted |= recovery
                    continue
                if (kind == "turn" and current and current["data"].get("start_token")
                        and not explicit and not running
                        and current["data"]["start_token"] == task.get("turn_start")
                        and (not turn or turn["id"] == task.get("turn_id"))):
                    continue
                data = {"source": "native_reconciliation"}
                if kind == "goal":
                    data["status"] = decision.goal_status
                if kind == "background" and observation.terminals:
                    commands, truncated = processes.preview([entry.get("command") for entry in observation.terminals])
                    data = {"source": "native_terminal_observation", "commands_preview": commands, "commands_truncated": truncated}
                if kind == "turn" and turn:
                    data["turn_id"] = turn["id"]
                if not service.store.claim(task_id, kind, "active" if active else "inactive", data,
                                           expected_revision=observation.revisions.get(kind, 0), if_changed=True):
                    conflicted = True
                    service.schedule_reconciliation(task_id)
            if recovery:
                if conflicted or states["uncertain"]:
                    raise _RecoveryConflict()
                _recover_projection(service, observation, decision, turn)
            service.apply_release_scan(task_id, scanned)
            if not conflicted:
                service.resources.reconcile(task_id, turn, idle=not running and decision.native_status != "active"
                    and not states["goal"], queue=observation.queue, goal_active=states["goal"],
                    before_queue=observation.task.get("turn_id"))
    except _RecoveryConflict:
        return "rolled_back"
    return "conflict" if conflicted else "applied"


def operation_outcome(store, key, acknowledgement, error_code=None):
    row = store.db.execute("SELECT data FROM operation_details WHERE id=?", (key,)).fetchone()
    if row:
        details = {**json.loads(row[0]), "operation_outcome": {"acknowledgement": acknowledgement, "error_code": error_code}}
        store.db.execute("UPDATE operation_details SET data=? WHERE id=?", (json.dumps(details), key))


def projection_item(item):
    kind = item.get("type")
    fields = {"commandExecution": ("id", "type", "command", "cwd", "status", "exitCode", "durationMs"),
              "agentMessage": ("id", "type", "text"), "fileChange": ("id", "type", "status")}.get(kind)
    if fields is None or not isinstance(item.get("id"), str):
        return None
    result = {k: item[k] for k in fields if k in item}
    if kind == "agentMessage":
        return message_projection(item)
    if kind == "fileChange":
        changes = item.get("changes") or []
        result["changes"] = [{k: c[k] for k in ("path", "kind") if k in c} for c in changes[:200] if isinstance(c, dict)]
        result["changes_truncated"] = len(changes) > 200
    result["projection_only"] = True
    return redact(result)


def page_items(page, head):
    turn_id = head["turn_id"]
    def matches(record):
        return (isinstance(record, dict) and not hidden(record)
                and record.get("turnId", turn_id) == turn_id
                and record.get("threadId", head["thread_id"]) == head["thread_id"]
                and record.get("sessionId", head.get("session_id")) == head.get("session_id"))
    if not matches(page):
        return [], True
    data = page["data"]
    if not isinstance(data, list):
        raise TypeError("Expected a list of native items")
    items, skipped = [], len(data) > ITEM_LIMIT
    for entry in data[:ITEM_LIMIT]:
        if not matches(entry):
            skipped = True
            continue
        raw = entry.get("item", entry)
        if not matches(raw) or not isinstance(raw.get("type"), str) or not isinstance(raw.get("id"), str):
            skipped = True
            continue
        if raw["type"] == "agentMessage" and not isinstance(raw.get("text"), str):
            skipped = True
            continue
        items.append(raw)
    return items, skipped


def journal(service, task_id, turn_id, *, native_order=(), prior_summary=None):
    result, omitted, size = [], False, 0
    scope = native_turns.for_task(service.store, task_id)
    rows = service.store.db.execute("SELECT seq,kind,LENGTH(CAST(data AS BLOB)) bytes FROM events WHERE task_id=? ORDER BY seq DESC LIMIT ?", (task_id, JOURNAL_LIMIT + 1)).fetchall()
    # Give the latest message's completed observation a slot in this same
    # budget, even if it predates the window. Older databases can also have a
    # citation from an earlier rebuild when the item has no indexed completion.
    for item in native_order:
        if item["type"] != "agentMessage":
            continue
        saved = service.store.db.execute("""SELECT e.seq,e.kind,LENGTH(CAST(e.data AS BLOB)) bytes
            FROM evidence_entries x JOIN events e ON e.seq=x.source_seq AND e.task_id=x.task_id
            WHERE x.task_id=? AND x.turn_id=? AND x.category='agent_claims' AND x.item_key=?
                AND e.kind='item/completed'""", (task_id, turn_id, item["id"])).fetchone()
        if saved is None and not item.get("text"):
            continue
        if saved is None and prior_summary and prior_summary.get("source") == "journal" and prior_summary.get("turn_id") == turn_id:
            saved = service.store.db.execute("""SELECT seq,kind,LENGTH(CAST(data AS BLOB)) bytes FROM events
                WHERE task_id=? AND seq=? AND kind='item/completed' AND json_extract(data,'$.item.id')=?""",
                (task_id, prior_summary.get("event_seq"), item["id"])).fetchone()
        if saved and saved["bytes"] <= 65536:
            rows = [saved, *(row for row in rows if row["seq"] != saved["seq"])]
        break
    for row in rows[:JOURNAL_LIMIT]:
        if row["bytes"] > 65536 or size + row["bytes"] > 2 * 1024 * 1024:
            omitted = True
            continue
        size += row["bytes"]
        data = json.loads(service.store.db.execute("SELECT data FROM events WHERE seq=?", (row["seq"],)).fetchone()[0])
        if not isinstance(data, dict) or native_turns.event_id(data, scope) != turn_id:
            continue
        result.append({"event_seq": row["seq"], "method": row["kind"], "data": data})
    return sorted(result, key=lambda entry: entry["event_seq"]), omitted or len(rows) > JOURNAL_LIMIT


def operations(service, task_id):
    rows = service.store.db.execute("""SELECT o.id,o.state,o.task_id,d.name,d.created_at,
        LENGTH(CAST(COALESCE(o.result,'') AS BLOB)) result_bytes,LENGTH(CAST(COALESCE(d.data,'') AS BLOB)) description_bytes FROM operations o
        LEFT JOIN operation_details d ON d.id=o.id WHERE o.id IN
        (SELECT id FROM operations WHERE task_id=? UNION SELECT id FROM operation_details WHERE task_id=?)
        ORDER BY o.rowid DESC LIMIT ?""",
        (task_id, task_id, OPERATION_LIMIT + 1)).fetchall()
    result, remaining = [], OPERATION_BYTES
    def payload(table, column, key, size):
        nonlocal remaining
        if size > min(OPERATION_ROW_BYTES, remaining):
            return {}, True
        remaining -= size
        value = service.store.db.execute(f"SELECT {column} FROM {table} WHERE id=?", (key,)).fetchone()
        return json.loads(value[0]) if value and value[0] else {}, False
    for row in rows[:OPERATION_LIMIT]:
        if row["id"] == service.current_operation.get():
            continue
        details, requested_omitted = payload("operation_details", "data", row["id"], row["description_bytes"])
        stored, cached_omitted = payload("operations", "result", row["id"], row["result_bytes"])
        turn = details.pop("acknowledged_turn", None)
        outcome = details.pop("operation_outcome", {})
        error = stored.get("error_data") or {}
        acknowledgement = outcome.get("acknowledgement") or ("acknowledged" if row["state"] == "done" and not cached_omitted else "pending" if row["state"] == "running" else "unknown")
        if stored.get("operation_rejected") is True or stored.get("operation_refused") is True:
            acknowledgement = "rejected"
        elif turn:
            acknowledgement = "acknowledged"
        elif (row["state"] != "done" and error.get("uncertain") is False
                and error.get("code") in ("native_rejected", "optional_native_capability_unavailable")):
            acknowledgement = "rejected"
        result.append({"operation_id": row["id"], "tool": row["name"], "state": row["state"],
            "requested": details, "acknowledgement": acknowledgement,
            "acknowledgement_proves_completion": False,
            "acknowledged_turn_id": turn.get("turn_id") if turn else stored.get("turn_id"),
            "acknowledged_task_id": turn.get("task_id") if turn else stored.get("id", row["task_id"]),
            "acknowledged_thread_id": turn.get("thread_id") if turn else stored.get("thread_id"),
            "turn_link_source": "native_acknowledgement" if turn else "cached_acknowledgement" if stored.get("turn_id") else None,
            "cached_result_omitted": cached_omitted, "requested_omitted": requested_omitted,
            "result_bytes": row["result_bytes"], "error_code": error.get("code", outcome.get("error_code")),
            "source": "operation_record", "automatic_retry": False})
    return result, len(rows) > OPERATION_LIMIT


def report(service, task_id):
    task = service.task(task_id, allow_deleted=True, light=True)
    row = service.store.db.execute("SELECT * FROM reconciliation_reports WHERE task_id=?", (task_id,)).fetchone()
    previous = json.loads(row["data"]) if row else {}
    ops, more = operations(service, task_id)
    unknown = list(previous.get("unknown", []))
    binding_report = previous.get("execution_recovery")
    if binding_report and binding_report["unresolved"]:
        unknown.append("bound_turn_unresolved")
    native = previous.get("native")
    if not native:
        unknown.append("native_state_not_checked")
    elif native.get("generation") != service.backend.generation or not service.backend.alive or task_id not in service.loaded:
        unknown.append("native_connection_changed")
        native = {**native, "background_terminals": None, "background_terminals_checked": False,
            "current_backend_background_terminals": None}
    stale = bool(row and row["task_revision"] != task["revision"])
    if stale:
        unknown.append("task_changed_since_report")
    claims = service.store.claims(family_id=task.get("root_task_id", task_id), limit=100)
    if service.store.db.execute("SELECT 1 FROM resource_interrupts WHERE family_id=? AND state!='acknowledged' LIMIT 1", (service.resources.family(task_id),)).fetchone():
        unknown.append("budget_interrupt_unverified")
    process_claims = [c for c in claims if c["data"].get("reason") == processes.REASON]
    if processes.relevant(task) or process_claims:
        unknown.append(processes.REASON)
        if native:
            native = {**native, "background_terminals": None, "background_terminals_checked": False}
    if any(c["state"] == "uncertain" for c in claims):
        unknown.append("execution_intent_uncertain")
    if any(o["acknowledgement"] in ("unknown", "pending") for o in ops):
        unknown.append("operation_acknowledgement_unknown")
    for op in ops:
        args = op["requested"].get("arguments", {})
        execution = op["tool"] in ("codex_start", "codex_send", "codex_delegate", "codex_review", "codex_compact")
        linked = op["turn_link_source"] == "native_acknowledgement" or (execution and args.get("mode") != "steer"
            and not (op["tool"] == "codex_delegate" and args.get("expected_turn_id")))
        op["effect_observed"] = bool(native and any(q.get("clientUserMessageId") == op["operation_id"] for q in native.get("queue", [])))
        if op["effect_observed"]:
            op["effect_source"] = "native_queue"
        elif (linked and op["acknowledgement"] == "acknowledged" and op["acknowledged_turn_id"] and op["acknowledged_thread_id"]):
            observed = service.store.db.execute("SELECT status FROM turns WHERE task_id=? AND thread_id=? AND turn_id=?",
                (op["acknowledged_task_id"], op["acknowledged_thread_id"], op["acknowledged_turn_id"])).fetchone()
            if observed and observed[0] in TERMINAL | {"inProgress"}:
                op.update(effect_observed=True, effect_source="turn_record", effect_turn_status=observed[0])
        op["effect_observation"] = "observed" if op["effect_observed"] else "not_established"
        if not op["effect_observed"]:
            op["effect_observation_note"] = "No linked native effect has been established; this does not mean no work happened"
    if any(op["cached_result_omitted"] or op["requested_omitted"] for op in ops):
        unknown.append("operation_record_budget")
    expired = service.store.db.execute("SELECT COUNT(*) FROM requests WHERE task_id=? AND status='expired'", (task_id,)).fetchone()[0]
    actions = [step("codex_events" if task.get("deleted") else "codex_history", {"task_id": task_id},
        reason="Inspect the retained audit journal" if task.get("deleted") else "Inspect retained native history before new work")]
    if not task.get("deleted") and not task.get("archived"):
        actions.append(step("codex_resume", {"task_id": task_id},
            reason="Re-check and rebuild available evidence; no prompt is replayed"))
    for claim in claims:
        owner = service.store.task_head(claim["task_id"])
        if workspace_processes.held(claim):
            actions.append({"action": "stop_processes", "task_id": owner["id"], "pids": claim["data"]["pids"],
                "reason": workspace_processes.message(claim)})
        elif (claim["data"].get("reason") in ("stored_state_unavailable", "native_state_unavailable")
                and owner["id"] != task_id and not owner.get("deleted")):
            actions.append(step("codex_history", {"task_id": owner["id"]},
                reason="Inspect the family member whose native state could not be verified"))
            if not owner.get("archived"):
                actions.append(step("codex_resume", {"task_id": owner["id"]},
                    reason="Re-check this family member before continuing"))
        elif claim["data"].get("reason") == processes.REASON:
            if owner.get("archived"):
                actions += [step("codex_archive", {"task_id": owner["id"], "action": "unarchive"},
                    reason=processes.archived_guidance(owner)),
                    step("codex_delete", {"task_id": owner["id"], "confirm_thread_id": owner["thread_id"]},
                        reason="Explicitly delete this archived conversation to free its project; its audit is retained")]
            actions.append(step("codex_resume", {"task_id": owner["id"]}, reason=processes.warning(owner)))
    return {"format_version": 1, "task_id": task_id, "thread_id": task.get("thread_id"), "turn_id": task.get("turn_id"),
        "status": task["status"], "checked_at": row["created_at"] if row else None,
        **({"execution_recovery": {k: v for k, v in binding_report.items() if k != "checkpoint"}} if binding_report else {}),
        "report_revision": row["revision"] if row else 0, "report_stale": stale,
        "native": native, "operations": [bounded_result(o, 8192) for o in ops], "operations_has_more": more,
        "workspace_claims": claims, "expired_requests": expired,
        "projection_sources": previous.get("projection_sources", {}), "rebuilt": previous.get("rebuilt", False),
        "unknown": list(dict.fromkeys([*unknown, *task.get("evidence_gaps", [])])),
        "evidence_complete": bool(task.get("evidence_complete")), "process_state": service.process_view(task),
        "os_process_check": service.process_check_view(task),
        "family_usage": service.resources.usage(task_id), "budget": service.resources.policy(service.resources.family(task_id))[0],
        "budget_stop": service.resources.policy(service.resources.family(task_id))[1],
        "next_steps": actions, "automatic_retry": False, "replay_permitted": False}


def merge_native_item(store, task, known, item, unknown):
    """Return whether native history supplied the merged copy of this item."""
    previous = known.get(item["id"])
    if previous and previous[1].get("method") == "item/completed":
        if projection_item(previous[0]) != item:
            unknown.append("journal_native_disagreement")
        if not native_turns.supersedes_progress(previous[0].get("phase"), item):
            return False
    if previous and item["type"] == "commandExecution" and (previous[0].get("exitCode") is not None or previous[0].get("status") in ("completed", "failed", "declined")):
        if item.get("exitCode") not in (None, previous[0].get("exitCode")):
            unknown.append("journal_native_disagreement")
        return False
    seq = store.evidence.recover_item(task["id"], task["thread_id"], task["turn_id"], item)
    if previous and previous[1]["source"] == "journal" and previous[0].get("status") in ("completed", "failed", "declined"):
        return False
    known[item["id"]] = (item, {"source": "native_history", "event_seq": seq, "turn_id": task["turn_id"]})
    return True


async def reconcile(service, task_id, *, failure=None):
    head = service.task(task_id, allow_deleted=True, light=True)
    generation = service.backend.generation
    native = dict(service.native_observations.get(task_id) or {})
    binding_report = native.pop("execution_recovery", None)
    older = None
    if failure is not None:
        binding_report = (getattr(failure, "details", None) or {}).get("execution_recovery")
        if isinstance(failure, UnresolvedHead):
            bound = failure.recovery
            binding_report = {**binding_report, "checkpoint": bound.checkpoint}
            if (bound.turns and bound.access.task_id == task_id and head.get("turn_id") == failure.ids["turn_id"]
                    and bound.current()):
                older = bound
    unknown, native_items, recent_messages = [], [], []
    partial, recent_skipped, summary_verified = False, False, False
    if failure is not None:
        unknown.append("resume_failed:" + getattr(failure, "code", type(failure).__name__))
    elif head.get("turn_id") and head.get("verified_generation") == generation and service.backend.alive:
        try:
            async with asyncio.timeout(RECOVERY_SECONDS):
                params = {"threadId": head["thread_id"], "turnId": head["turn_id"], "limit": ITEM_LIMIT}
                page = await service.backend.call("thread/items/list", {**params, "cursor": None, "sortDirection": "asc"})
                items, skipped = page_items(page, head)
                native_items = [projected for item in items if (projected := projection_item(item))]
                partial = bool(page.get("nextCursor")) or skipped
                summary_verified = not partial
                if page.get("nextCursor"):
                    # Keep the command/file window. Look for the summary from
                    # the newest end, even when the middle of the turn is huge.
                    boundary = items[-1]["id"] if items and not skipped else None
                    cursor = None
                    for _ in range(SUMMARY_PAGE_LIMIT):
                        page = await service.backend.call("thread/items/list", {**params, "cursor": cursor, "sortDirection": "desc"})
                        items, skipped = page_items(page, head)
                        messages = [projection_item(item) for item in items if item["type"] == "agentMessage"]
                        recent_messages.extend(messages)
                        recent_skipped |= skipped
                        cursor = page.get("nextCursor")
                        if any(item["id"] == boundary for item in items):
                            summary_verified = not recent_skipped
                            break
                        if not cursor or any(item.get("text") for item in messages):
                            break
        except (BridgeError, OSError, TimeoutError, KeyError, TypeError, AttributeError) as exc:
            unknown.append("native_items_unavailable:" + getattr(exc, "code", type(exc).__name__))
    sources, fields, rebuilt = {}, {}, False
    native_supplied = False
    with service.store.transaction():
        current = service.task(task_id, allow_deleted=True)
        if current["revision"] != head["revision"] or generation != service.backend.generation:
            unknown.append("concurrent_update")
        elif failure is None and current.get("turn_id"):
            entries, journal_partial = journal(service, task_id, current["turn_id"],
                native_order=chain(recent_messages, reversed(native_items)),
                prior_summary=current.get("projection_sources", {}).get("summary"))
            if journal_partial:
                unknown.append("journal_window_incomplete")
            known = {}
            for entry in entries:
                if entry["method"] in ("item/started", "item/completed", "bridge/recovered_item"):
                    item = entry["data"].get("item") or {}
                    kind = item.get("type")
                    if kind in ("commandExecution", "fileChange", "agentMessage") and item.get("id"):
                        previous = known.get(item["id"])
                        final = (entry["method"] == "bridge/recovered_item" and previous
                                 and native_turns.supersedes_progress(previous[0].get("phase"), item))
                        if previous and previous[1].get("method") == "item/completed" and entry["method"] != "item/completed" and not final:
                            continue
                        if previous and entry["method"] == "item/started" and previous[0].get("status") in ("completed", "failed", "declined"):
                            continue
                        known[item["id"]] = (item, {"source": "native_history" if entry["method"] == "bridge/recovered_item" else "journal",
                            "event_seq": entry["event_seq"], "turn_id": current["turn_id"], "method": entry["method"]})
                elif entry["method"] == "turn/diff/updated":
                    fields.update(diff=entry["data"].get("diff", ""), diff_turn_id=current["turn_id"])
                    sources["diff"] = {"source": "journal", "event_seq": entry["event_seq"], "turn_id": current["turn_id"]}
                elif entry["method"] == "turn/plan/updated":
                    fields["plan"] = entry["data"].get("plan", [])
                    sources["plan"] = {"source": "journal", "event_seq": entry["event_seq"], "turn_id": current["turn_id"]}
            native_summary = None
            for item in native_items:
                native_supplied |= merge_native_item(service.store, current, known, item, unknown)
                merged = known[item["id"]]
                if item["type"] == merged[0]["type"] == "agentMessage" and merged[0].get("text"):
                    native_summary = merged
            for item in recent_messages:
                native_supplied |= merge_native_item(service.store, current, known, item, unknown)
                merged = known[item["id"]]
                if merged[0]["type"] == "agentMessage" and merged[0].get("text"):
                    native_summary = merged
                    summary_verified = not recent_skipped
                    break
            commands, files = {c.get("id"): c for c in current.get("commands", [])}, set(current.get("files", []))
            command_sources, file_sources = [], []
            summaries = []
            for item, source in known.values():
                if item["type"] == "commandExecution":
                    previous = commands.get(item["id"], {})
                    if previous.get("status") in ("completed", "failed", "declined") and item.get("status") not in ("completed", "failed", "declined"):
                        unknown.append("retained_native_disagreement")
                        continue
                    commands[item["id"]] = {k: item[k] for k in ("id", "command", "cwd", "status", "exitCode", "durationMs") if k in item}
                    command_sources.append(source)
                elif item["type"] == "fileChange":
                    files.update(c["path"] for c in item.get("changes", []) if isinstance(c, dict) and isinstance(c.get("path"), str))
                    file_sources.append(source)
                elif item["type"] == "agentMessage" and item.get("text"):
                    summaries.append((item, source))
                    if item.get("text_truncated"):
                        unknown.append("summary_truncated")
            if summaries:
                observed = [entry for entry in summaries if entry[1]["source"] == "journal"]
                item, source = native_summary or (observed or summaries)[-1]
                fields["summary"], sources["summary"] = item["text"], source
            provisional = any(t["turn_id"] == current["turn_id"] and t.get("summary_status") == "unavailable"
                              for t in (binding_report or {}).get("turns", ()))
            # The binding is settled after the first recovery. Subsequent
            # projection reads must still distinguish progress from an answer.
            newest = next((item for item in chain(recent_messages, reversed(native_items))
                           if item["type"] == "agentMessage"), {})
            provisional |= bool(newest) and (not newest.get("text") or newest.get("phase") not in (None, "final_answer"))
            if provisional or not summary_verified or (native_summary is None and (summaries or current.get("summary"))):
                unknown.append("summary_may_be_stale")
            fields.update(commands=list(commands.values())[-100:], files=sorted(files)[:200])
            if len(commands) > 100 or len(files) > 200 or partial:
                unknown.append("native_projection_incomplete")
            sources.update(commands=command_sources[:100], files=file_sources[:100])
            fields["projection_sources"] = sources
            service.lifecycle.project(task_id, current["turn_id"], fields)
            if native_supplied or unknown or not current.get("evidence_complete"):
                service.lifecycle.gap(task_id, "reconciliation_partial")
            rebuilt = True
        else:
            if older:
                # A conflicting bound head retains its projection and claims.
                # Publish independently verified earlier rows with the report.
                older.apply(before=older.ledger[current["turn_id"]].ordinal)
            unknown.append("projection_not_rebuilt")
        latest = service.store.task_head(task_id)
        data = {"native": native or None, "unknown": unknown,
                **({"execution_recovery": binding_report} if binding_report else {}),
                "projection_sources": sources, "rebuilt": rebuilt}
        row = service.store.db.execute("SELECT revision FROM reconciliation_reports WHERE task_id=?", (task_id,)).fetchone()
        service.store.db.execute("INSERT OR REPLACE INTO reconciliation_reports VALUES (?,?,?,?,?)",
            (task_id, row[0] + 1 if row else 1, latest["revision"], time.time(), json.dumps(redact(data))))
        service.store.event(task_id, "bridge/reconciliation", {"turnId": latest.get("turn_id"), "rebuilt": rebuilt,
            "unknown": unknown, "projection_sources": sources, "automatic_retry": False})
        touch(service.store, task_id)
    return report(service, task_id)
