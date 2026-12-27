"""Durable operation admission, execution and replay.

Admission owns the short reservation and cleanup transactions. It never spans
native I/O or the family lock. A worker owns the family lock only while running
the control. Its receipt and resource settlement commit together afterwards.
"""

import asyncio
import hashlib
import json
import time
from collections import Counter
from contextlib import asynccontextmanager

from . import decisions, forms, processes, reconciliation, workspace_processes
from .backend import OptionalCapabilityUnavailable, RpcError
from .catalog_routes import recovery_guidance, tool_name
from .operation_context import Delivery, OperationContext
from .security import BridgeError, exception_code, redact
from .supervision import request_description, touch


class FamilyLocks(dict):
    """One lock per live family on the broker's event loop."""

    def __init__(self):
        super().__init__()
        self._users = Counter()

    @asynccontextmanager
    async def hold(self, family):
        lock = self.get(family)
        if lock is None:
            lock = self[family] = asyncio.Lock()
        # Include waiters before the first suspension. Lock.locked() can be
        # false during the handoff from a holder to its first queued waiter.
        self._users[lock] += 1
        try:
            async with lock:
                yield
        finally:
            self._users[lock] -= 1
            if not self._users[lock]:
                del self._users[lock]
                if self.get(family) is lock:
                    del self[family]


class WorkspaceBusy(BridgeError):
    def __init__(self, message, reconcile_ids=(), *, blocking_claims=(), pending_admissions=False, admissions=()):
        previous_processes = {c["task_id"] for c in blocking_claims if c["data"].get("reason") == processes.REASON}
        unavailable = sorted({c["data"]["unavailable_method"] for c in blocking_claims if c["data"].get("unavailable_method")})
        steps = [f"Inspect {tool_name('codex_get')} workspace_claims"]
        if unavailable:
            steps += list(self.CODES["workspace_read_unavailable"][3])
        handoff = {}
        for kind, target, instruction in (
                ("background", "codex_terminals", "list, then terminate process_id or clean"),
                ("goal", "codex_goal", "get; pause or clear only on the user's request"),
                ("queue", "codex_queue", "list, then delete selected queued_id")):
            for task_id in sorted({c["task_id"] for c in blocking_claims if c["kind"] == kind
                    and (kind != "background" or c["task_id"] not in previous_processes and not workspace_processes.held(c))})[:8]:
                steps.append(f"{tool_name(target)}: {instruction}; task_id={task_id}")
                handoff.update(recovery_guidance(target, f"Workspace retained. Inspect {tool_name('codex_get')} workspace_claims "
                    "and check running processes before changing any blockers. Only change goals on explicit user request."))
        if blocking_claims:
            steps.append(f"Use {tool_name('codex_resume')} with a new operation_id to re-check native state")
        steps += [workspace_processes.message(c) for c in blocking_claims if workspace_processes.held(c)][:8]
        if admissions:
            steps.append(f"Wait for the listed admission operation_id; inspect {tool_name('codex_list')}")
            if any(row["family_id"].startswith("worktree:") for row in admissions):
                handoff.update(recovery_guidance("codex_worktrees",
                    "Workspace retained. Inspect the pending checkout before starting any new work."))
        super().__init__(message, code="workspace_read_unavailable" if unavailable else "workspace_busy",
            uncertain=any(c["state"] == "uncertain" for c in blocking_claims),
            next_steps=steps,
            ids={"task_ids": sorted({c["task_id"] for c in blocking_claims})[:32],
                 "family_ids": sorted({a["family_id"] for a in admissions})[:32],
                 "operation_ids": [a["operation_id"] for a in admissions[:32]]},
            details={"blocking_claims": [{k: c.get(k) for k in ("task_id", "kind", "state", "revision")} for c in blocking_claims[:32]],
                     "blocking_claims_total": len(blocking_claims), "unavailable_methods": unavailable,
                     "pending_admissions": bool(pending_admissions), "admissions_total": len(admissions), **handoff})
        self.reconcile_ids = tuple(reconcile_ids)
        self.blocking_claims = tuple(blocking_claims)
        self.pending_admissions = pending_admissions


def fingerprint(name, args):
    return hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()


def _stored_error(data):
    if data["code"] == OptionalCapabilityUnavailable.code:
        return OptionalCapabilityUnavailable.from_dict(data)
    return BridgeError.from_dict(data)


# v0.4.0 denied direct input in send and again in start_turn after resume.
# Only its two complete bridge messages identify this action on old receipts.
_CHILD_REFUSALS = (
    "This native child does not accept direct input; use codex_delegate on its parent",
    "Codex owns this child lifecycle; send instructions through its parent using codex_delegate",
)
_OPTION_REFUSALS = {
    "Skill must uniquely identify an enabled entry from codex_skills":
        ("Skill must uniquely identify an enabled entry in this project.", "discover_skills"),
    "Model is not in the visible Codex catalog; call codex_models":
        ("Model is not in the visible Codex catalog.", "discover_models"),
    "Unsupported reasoning effort for this model; call codex_models":
        ("Unsupported reasoning effort for this model.", "discover_models"),
}


def _read_receipt(row):
    result = json.loads(row["result"], object_hook=forms.public_receipt_object)
    if row["state"] == "done" and result.get("operation_rejected") is not True:
        return result
    data = result.get("error_data")
    # Match only the old broker's complete refusal in both recorded slots.
    # Never interpret embedded paths, user strings or native errors as advice.
    if (isinstance(data, dict) and data.get("code") == "invalid_arguments"
            and isinstance(data.get("message"), str) and result.get("error") == data["message"]
            and data["message"] in _OPTION_REFUSALS):
        reason, action = _OPTION_REFUSALS[data["message"]]
        result["error"] = reason
        result["error_data"] = {**data, "message": reason, "recovery_action": action}
        for field in ("recovery_summary", "recovery_profile"):
            result["error_data"].pop(field, None)
        if row["state"] == "uncertain":
            result["error_data"].update(uncertain=True, retryable=False)
    if (isinstance(data, dict) and data.get("code") == "state_conflict"
            and data.get("message") in _CHILD_REFUSALS):
        reason = "This native child does not accept direct input."
        if result.get("error") == data["message"]:
            result["error"] = reason
        result["error_data"] = {**data, "message": reason, "recovery_action": "delegate_to_parent"}
        if row["state"] == "uncertain":
            # A v0.4 resume could write before start_turn refused. Its row
            # records that uncertainty even when the old error flag did not.
            result["error_data"].update(uncertain=True, retryable=False)
    return result


def _previous_error(row, name):
    from . import organize_routes

    previous = _read_receipt(row) if row["result"] else {}
    data = previous.get("error_data")
    if data and data.get("code") == OptionalCapabilityUnavailable.code:
        return _stored_error(data)
    error = previous.get("error")
    if data and (archive := organize_routes.prepare(data)) is not data:
        data = {**archive, "retryable": False, "uncertain": True}
        error = data["message"]
    elif (name in ("codex_archive", "codex_rename") and row["state"] == "uncertain"
          and data and data.get("code") == "state_conflict"):
        # A v0.4 family check could record an uncertain operation even
        # though its local conflict carried uncertain=False. An old message
        # cannot prove where the native writer stopped.
        data = {**data, "retryable": False, "uncertain": True, "next_steps": [
            "Inspect codex_get view=reconciliation and codex_events before any new action",
            *data.get("next_steps", [])]}
    detail = f" (it failed with: {error})" if error else ""
    target = f"task {row['task_id']}" if row["task_id"] else tool_name("codex_list")
    status = f"Previous operation with this operation_id is {row['state']}"
    advice = f"Inspect {target} and its events, then use a new operation_id if more work is needed"
    message = f"{status}{detail}. {advice}"
    if data and data.get("code") in BridgeError.CODES:
        if data.get("recovery_profile") == "full" and data.get("recovery_summary"):
            # A projected handoff must retain the same delivery warning as
            # the full response. The serialized receipt remains unchanged.
            data = {**data, "recovery_summary": f"{status}. {advice}. {data['recovery_summary']}"}
        return _stored_error({**data, "message": message})
    return BridgeError(message, code="operation_uncertain",
                       ids={"operation_id": row["id"], "task_id": row["task_id"]})


def _failure(service, context, name, exc, *, synchronous=False):
    """Persist and publish the same decision, including for raw admission errors."""
    delivery = context.finish(exc)
    message = str(exc) or type(exc).__name__
    if isinstance(exc, BridgeError):
        error = exc
    else:
        # Synchronous admission is a local transaction. Preserve its historical
        # public code. A worker can also encounter transport and deadline errors.
        error = BridgeError(message, code="internal_error" if synchronous else exception_code(exc))
    error.uncertain = delivery.uncertain
    if delivery.uncertain:
        # A transient error on a later step cannot make the mutation safe
        # to repeat. A pre-write rejection retains its own retry guidance.
        error.retryable = False
    failure = {"error": redact(message), "error_data": error.as_dict()}
    store, key = service.store, context.key
    if not delivery.uncertain:
        # Only the original pre-write marker can authorize a fresh cancellation
        # attempt or a scheduler retry. A sent refusal is final for this key.
        failure["operation_rejected" if delivery is Delivery.REJECTED else "operation_refused"] = True
        reconciliation.operation_outcome(store, key, "rejected", error.code)
    uncertain_execution = delivery.uncertain and context.execution_write
    service.resources.finish(key, rejected=not uncertain_execution, uncertain=uncertain_execution)
    store.db.execute("UPDATE operations SET state=?,result=? WHERE id=?",
                     ("uncertain" if delivery.uncertain else "done", json.dumps(failure), key))
    row = store.db.execute("SELECT task_id FROM operations WHERE id=?", (key,)).fetchone()
    task_id = row[0] if row else None
    if task_id and delivery.uncertain and not isinstance(exc, RpcError) and name in (
            "codex_start", "codex_send", "codex_resume", "codex_delegate", "codex_queue",
            "codex_goal", "codex_review", "codex_compact"):
        store.claim(task_id, "uncertain", "uncertain", {"operation_id": key, "reason": "operation_outcome"})
    return task_id, failure["error_data"]


def _reserve(service, key, digest, name, args):
    """Reserve the key before domain checks, including when reconciliation defers them."""
    failure, family, blocked = None, None, None
    store = service.store
    with store.transaction():
        store.db.execute("INSERT INTO operations(id,fingerprint,state,task_id) VALUES (?,?,'running',?)",
                         (key, digest, args.get("task_id")))
        try:
            family = service._admit(key, name, args)
        except WorkspaceBusy as exc:
            if exc.reconcile_ids:
                blocked = tuple(exc.reconcile_ids)
            else:
                failure = exc
        except Exception as exc:
            failure = exc
        store.db.execute("INSERT INTO operation_details VALUES (?,?,?,?,?)",
            (key, args.get("task_id") or (family if name == "codex_start" else None), name, time.time(),
             json.dumps(redact(request_description(name, args)))))
        touch(store, args.get("task_id"))
        if failure is not None:
            task_id, data = _failure(service, OperationContext(key), name, failure, synchronous=True)
            store.db.execute("DELETE FROM admissions WHERE operation_id=?", (key,))
    if failure is not None:
        try:
            if data["code"] == "budget_exceeded" and task_id:
                service.schedule_budget_check(task_id)
            if isinstance(failure, BridgeError):
                raise failure
            raise _stored_error(data) from failure
        finally:
            failure = None
    return family, blocked


async def submit(service, key, name, args, function, *, legacy_args=None):
    digest = service.operation_fingerprint(name, args)
    db = service.store.db
    async with service.admission_lock:
        expired = db.execute("SELECT task_id FROM operation_tombstones WHERE id=?", (key,)).fetchone()
        if expired:
            raise BridgeError("Operation key has expired; its result was pruned and the key cannot be executed again",
                              code="operation_expired", ids={"operation_id": key, "task_id": expired["task_id"]})
        row = db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
        if row:
            legacy = service.operation_fingerprint(name, legacy_args) if legacy_args is not None else digest
            if row["fingerprint"] not in (digest, legacy):
                raise BridgeError("operation_id was already used with different arguments", code="operation_conflict")
            if row["state"] == "done":
                result = _read_receipt(row)
                if result.get("operation_rejected") is True or result.get("operation_refused") is True:
                    raise _stored_error(result["error_data"])
                return decisions.task_view(result)
            running = service.operation_tasks.get(key)
            if row["state"] != "running" or running is None:
                raise _previous_error(row, name)
        else:
            if service.shutting_down:
                raise BridgeError("Broker is stopping; reconnect before starting another operation", code="state_conflict")
            if db.execute("SELECT 1 FROM admissions WHERE operation_id=?", (key,)).fetchone():
                raise BridgeError("operation_id is reserved by a worktree helper; use a new operation_id",
                                  code="operation_conflict")
            family, blocked = _reserve(service, key, digest, name, args)
    # No suspension between releasing admission and registering the worker.
    # An eager task factory may execute it immediately.
    if not row:
        running = asyncio.create_task(service._run_operation(key, name, family, function, admission=(args, blocked)))
        service.operation_tasks[key] = running
        running.add_done_callback(lambda task: service._finish_task(service.operation_tasks, key, task))
    try:
        return await asyncio.shield(running)
    finally:
        running = None  # A failed task owns the caller's traceback.


async def _control(service, context, name, family, function, admission):
    key = context.key
    if admission is not None:
        args, blocked = admission
        if blocked is not None:
            await service.wait_for_reconciliation(blocked)
            async with service.admission_lock:
                with service.store.transaction():
                    if service.shutting_down:
                        raise BridgeError("Broker is stopping; reconnect before starting another operation",
                                          code="state_conflict")
                    family = service._admit(key, name, args)
        await service.check_new_family(key, family)
        if name == "codex_delete":
            await service.prepare_deletion(args["task_id"], args["confirm_thread_id"])
            context.delete_preflight = args["task_id"]
            family = service.store.task_head(args["task_id"]).get("root_task_id", args["task_id"])
    if family is None or name in ("codex_interrupt", "codex_worktrees"):
        context.phase = "control"
        return await function()
    async with service.family_locks.hold(family):
        context.phase = "control"
        return await function()


def _acknowledge(service, key, result, *, queued):
    store = service.store
    with store.transaction():
        reconciliation.operation_outcome(store, key, "acknowledged")
        service.resources.finish(key, queued=queued)
        store.db.execute("UPDATE operations SET state='done',result=? WHERE id=?", (json.dumps(redact(result)), key))
        row = store.db.execute("SELECT task_id FROM operations WHERE id=?", (key,)).fetchone()
        if row:
            touch(store, row[0])


async def run(service, key, name, family, function, admission):
    token = service.current_operation.set(key)
    context = OperationContext(key)
    context_token = service.operation_context.set(context)
    try:
        result = await _control(service, context, name, family, function, admission)
        _acknowledge(service, key, result, queued=(
            name == "codex_queue" and admission is not None and admission[0].get("action") == "add"))
        context.finish()
        return result
    except BaseException as exc:
        cache_context = service.operation_context.set(None)
        try:
            with service.store.transaction():
                task_id, data = _failure(service, context, name, exc)
                touch(service.store, task_id)
        finally:
            service.operation_context.reset(cache_context)
        if data["code"] == "budget_exceeded" and task_id:
            service.schedule_budget_check(task_id)
        if isinstance(exc, Exception) and not isinstance(exc, BridgeError):
            raise _stored_error(data) from exc
        raise
    finally:
        service.operation_context.reset(context_token)
        service.current_operation.reset(token)
        async with service.admission_lock:
            with service.store.transaction():
                if not service.managed_worktrees.retained(key):
                    service.store.db.execute("DELETE FROM admissions WHERE operation_id=?", (key,))
                    service.project_operations.pop(key, None)
