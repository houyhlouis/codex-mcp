"""Apply ordered native messages and disconnects on the broker event loop.

AppServer owns the reader, event queue and worker. SessionTrust revokes authority
at ingress. Dispatch checks the captured generation and session revision before
using a request or proposal and rechecks ownership after child discovery.
Adoption owns its lock. Dispatch takes no admission or family lock, so events
can precede or follow a control's acknowledgement.

Child discovery, queue reads and deletion scans run outside SQLite transactions.
A notification commits its logical turn, journal entry and projections together.
Lifecycle owns turn revisions, claims and request expiry. Resources accounts for
usage and approvals handles intake and proposal binding. Completion also serves
a late acknowledgement and clears only the matching review and proposal state.
Service owns the live maps and background jobs. A progress gap marks evidence
incomplete. A protocol error revokes the affected task's session. Disconnect
clears session state and expires outstanding requests before waking observers.
"""

from . import approvals, authority, native_turns, processes, tool_progress
from .backend import NativeCompatibilityError, OptionalCapabilityUnavailable
from .contract import MCP_TOOL_PROGRESS, OPT_OUT_NOTIFICATIONS, REPLACEABLE_PROGRESS, native_message_error
from .lifecycle import ACTIVE, TERMINAL
from .security import BridgeError


async def on_exit(service, reason):
    service.cancel_budget_timers()
    service.resources.disconnect()
    service.trust.reset()
    service.dependencies.turns.clear()
    service.deletion_requests.clear()
    service.raw_requests.clear()
    service.file_proposals.clear()
    with service.store.transaction():
        for _, task in service.store.records("tasks", light=True, recovery=True):
            processes.capture(service, task)
            if processes.pending(service.store.task_head(task["id"])):
                processes.hold(service, task["id"])
            elif service.store.claims(task_id=task["id"]) and task["id"] not in service.protocol_quarantine:
                service.store.claim(task["id"], "uncertain", "uncertain", {"reason": "backend_disconnected"})
            if task["status"] in ACTIVE:
                service.lifecycle.gap(task["id"], "backend_disconnected", disconnected=True)
                service.store.event(task["id"], "bridge/disconnected", {"reason": reason,
                    "event_gap_possible": True, "recovery": "Resume, then page through codex_history"})
        for _, req in service.store.records("requests", statuses=("pending", "answering"), light=True):
            if req["status"] in ("pending", "answering"):
                service.store.update("requests", req["id"], {"status": "expired"})
    await service.wake()


async def on_message(service, msg):
    ingress = service.trust.receive(msg) if isinstance(msg, dict) else None
    if service.trust.account_stale(ingress):
        if "id" in msg:
            await service.backend.respond(msg["id"], error={"code": -32601,
                "message": "Native account changed before request delivery. No permission granted"})
        return
    if isinstance(msg, dict) and "id" not in msg and isinstance(msg.get("method"), str) and (
            msg["method"] in OPT_OUT_NOTIFICATIONS or msg["method"].startswith("codex/event/")):
        # Ignored opt-outs must not reach adoption, quarantine or the journal.
        return
    account = (isinstance(msg, dict) and isinstance(msg.get("method"), str)
               and msg["method"].startswith("account/"))
    task = None if account else service.protocol_task(msg)
    error = native_message_error(msg)
    if error:
        await service.protocol_error(msg, task, error)
        return
    if msg["method"] == MCP_TOOL_PROGRESS and "id" not in msg:
        if tool_progress.observe(service, task, msg["method"], msg["params"], ingress):
            await service.wake()
        return
    if task and task["id"] in service.protocol_quarantine and msg["method"] != "thread/deleted":
        if "id" in msg:
            await service.protocol_error(msg, task, "task requires verified resume after a protocol error", new_error=False)
        else:
            with service.store.transaction():
                service.store.event(task["id"], msg["method"], service.safe_payload(msg.get("params", {})))
            await service.wake()
        return
    if "id" in msg:
        duplicates = [req for _, req in service.store.records("requests", rpc_id=msg["id"],
            generation=service.backend.generation, statuses=("pending", "answering"))]
        if duplicates:
            for task_id in {req["task_id"] for req in duplicates} - ({task["id"]} if task else set()):
                await service.protocol_error({"method": msg["method"]}, service.task(task_id),
                                             "duplicate active native request id")
            await service.protocol_error(msg, task, "duplicate active native request id")
            return
    if account:
        # Preserve duplicate-request checks above. Account metadata,
        # including unknown extensions, never belongs to a thread.
        if "id" in msg:
            await service.backend.respond(msg["id"], error={"code": -32601,
                "message": "Unsupported account request"})
        await service.wake()
        return
    try:
        await service._on_message(msg, task, ingress)
    except OptionalCapabilityUnavailable as exc:
        await service.protocol_error(msg, task, str(exc))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        await service.protocol_error(msg, task, f"invalid native fields ({type(exc).__name__})")
    except BridgeError as exc:
        raise NativeCompatibilityError(msg["method"], service.backend.version, str(exc)) from exc


def protocol_task(service, msg):
    params = msg.get("params") if isinstance(msg, dict) else None
    if not isinstance(params, dict):
        return None
    thread = params.get("thread")
    nested_id = thread.get("id") if isinstance(thread, dict) else None
    thread_id = params.get("threadId")
    if thread_id and nested_id and thread_id != nested_id:
        return None
    identity = thread_id or nested_id
    return service.task_for_thread(identity) if isinstance(identity, str) and identity else None


def record_protocol_error(service, method, task, reason, *, request, new_error):
    data = {"code": NativeCompatibilityError.code, "method": method, "codex_version": service.backend.version,
            "reason": reason, "scope": "task" if task else ("request" if request else "backend"),
            "event_gap_possible": True, "recovery": "Resume, then page through codex_history"}
    with service.store.transaction():
        if task and new_error:
            service.trust.invalidate(task["thread_id"], "native_protocol_error", quarantine=True)
        service.store.event(task["id"] if task else None, "bridge/protocol_error", data)


async def protocol_error(service, msg, task, reason, *, new_error=True):
    request = isinstance(msg, dict) and "id" in msg
    method = msg.get("method") if isinstance(msg, dict) and isinstance(msg.get("method"), str) else ""
    service._record_protocol_error(method, task, reason, request=request, new_error=new_error)
    if request:
        request_id = msg["id"] if type(msg["id"]) in (str, int) else None
        await service.backend.respond(request_id, error={"code": -32602,
            "message": "Malformed native request; no permission granted. " + reason})
    await service.wake()
    if not task and not request:
        raise NativeCompatibilityError(method, service.backend.version, reason)


async def dispatch(service, msg, task, ingress):
    method, params = msg.get("method", ""), msg.get("params") or {}
    if ingress and (service.trust.stale(ingress) or method == "thread/unarchived" and ingress.observation_only):
        # Verification or revocation overtook a queued observation.
        if "id" in msg:
            await approvals.intake(service, msg, None, method, params, None)
        elif task and not ingress.needs_child_adoption:
            service.store.event(task["id"], method, service.safe_payload(params))
            await service.wake()
        return
    if task and task.get("deleted") and method != "thread/deleted":
        if "id" in msg:
            await service.backend.respond(msg["id"], error={"code": -32601,
                "message": "Unsupported or unowned request; no permission granted"})
            with service.store.transaction():
                service.store.event(task["id"], "bridge/request_rejected", {"method": method, "reason": "deleted_conversation"})
        else:
            with service.store.transaction():
                service.store.event(task["id"], method, service.safe_payload(params))
        await service.wake()
        return
    if (not (ingress and ingress.observation_only)
            and (not task or task.get("native_child") and task["id"] not in service.loaded)
            and (params.get("threadId") or method == "thread/started")
            and method not in ("thread/deleted", "thread/archived", "thread/unarchived",
                               "thread/closed", "thread/settings/updated")
            and not (method == "thread/status/changed" and params.get("status", {}).get("type") == "notLoaded")):
        task = await service.adopt_message_thread(params)
        if service.trust.account_stale(ingress):
            if "id" in msg:
                await approvals.intake(service, msg, None, method, params, None)
            return
    if task and method == "thread/queue/changed":
        service.mark_native_intent(task["id"], "queue", "native_queue_changed")
        service.schedule_reconciliation(task["id"])
        await service.sync_queue(task["id"])
        if service.trust.account_stale(ingress):
            return
        task = service.task(task["id"])
    if task:
        # Adoption and queue reconciliation may await native I/O.
        stream = "id" not in msg and method.startswith("item/") and method in REPLACEABLE_PROGRESS
        task = service.store.task_head(task["id"]) if stream else service.store.get("tasks", task["id"])
        review = service.inline_reviews.get(task["id"])
        if review and (not review["sent"] or review["generation"] != service.backend.generation):
            review = None
        observed = service.lifecycle.observe_turn(task, method, params, review)
        turn_id = observed.turn_id
        # A root may have been imported while discovery waited for I/O.
        # Only hand off an unowned request or proposal to a verified child
        # whose active turn was established independently of this message.
        if ingress and ingress.needs_child_adoption and not (
                task.get("native_child") and task.get("thread_id") == ingress.thread_id
                and service.trust.verified(task) and not service.trust.stale(ingress)
                and turn_id and turn_id == params.get("turnId") == service.lifecycle.active_turn(task)):
            if "id" in msg:
                await approvals.intake(service, msg, None, method, params, None)
            return
        if observed.error:
            await service.protocol_error(msg, task, observed.error)
            return
        if observed.deferred_root:
            if review:
                review["deferred"][turn_id] = observed.deferred_root
            with service.store.transaction():
                service.mark_native_intent(task["id"], "turn", "unresolved_turn_identity")
                service.store.event(task["id"], method, service.safe_payload(params))
            service.schedule_reconciliation(task["id"])
            await service.wake()
            return
    if method == "bridge/event_gap" and "id" not in msg:
        with service.store.transaction():
            if task:
                if params.get("turnId"):
                    service.begin_turn(task["id"], params["turnId"], source="implicit")
                service.lifecycle.gap(task["id"], "event_ingress_budget", progress_turn_id=params.get("turnId"))
            service.store.event(task["id"] if task else None, "bridge/event_gap", service.safe_payload(params))
        if task:
            service.schedule_budget_check(task["id"])
        await service.wake()
        return
    if "id" in msg:
        return await approvals.intake(service, msg, task, method, params, turn_id if task else None)
    if not task:
        if method in ("warning", "configWarning", "error", "deprecationNotice"):
            with service.store.transaction():
                service.store.event(None, method, service.safe_payload(params))
            await service.wake()
        return
    deletion_check = None
    deleting = (task["id"],)
    if method == "thread/deleted":
        request = service.deletion_requests.get(task["id"])
        if request and request[0] == service.backend.generation:
            deleting = tuple(key for key, value in service.deletion_requests.items() if value == request)
        elif task["id"] in service.trust.account_checks:
            return  # Unverified deletion cannot release another account's claims.
        for _ in range(3):
            deletion_check, _ = await service.prepare_release_scan(task["id"], deleting=deleting)
            if service.trust.account_stale(ingress):
                return
            if deletion_check is not False:
                break
    previous_turn = task.get("turn_id")
    task = _project_notification(service, task, observed, method, params, deletion_check, deleting)
    if (method in ("item/started", "item/completed") and params["item"]["type"] == "mcpToolCall"
            and previous_turn == params["turnId"]):
        tool_progress.observe(service, task, method, params, ingress)
    if method == "error":
        service.lifecycle.retire_tool_progress(task, params["turnId"])
    if method in ("turn/started", "item/started", "item/completed"):
        service.dependencies.observe(task, method, params)
    service.schedule_budget_check(task["id"])
    if method in ("turn/completed", "item/completed", "thread/queue/changed", "thread/status/changed",
                  "thread/closed", "thread/settings/updated", "thread/goal/updated", "thread/goal/cleared",
                  "thread/archived", "thread/unarchived", "thread/deleted"):
        service.schedule_reconciliation(task["id"])
        if task.get("root_task_id"):
            service.schedule_reconciliation(task["root_task_id"])
    await service.wake()


def _project_notification(service, task, observed, method, params, deletion_check, deleting):
    """Persist turn identity before journaling, then project only onto the owning turn."""
    turn_id = observed.turn_id
    with service.store.transaction():
        task = service._apply_observed_turn(task, observed, method, params)
        if (method in ("turn/started", "turn/completed") or method in ("item/started", "item/completed")
                and params.get("item", {}).get("type") == "commandExecution" or method == "thread/status/changed"):
            service.invalidate_process_check(task["project"])
        if method == "item/started" and params.get("item", {}).get("type") == "fileChange":
            service.update_proposal(task, params, params["item"].get("id"), params["item"].get("changes"))
        elif method == "item/started" and params.get("item", {}).get("type") == "commandExecution":
            if turn_id == task.get("turn_id") and not any(
                    command.get("id") == params["item"].get("id") for command in task.get("commands", [])):
                service.mark_native_intent(task["id"], "background", "native_activity")
        elif method == "item/fileChange/patchUpdated":
            service.update_proposal(task, params, params.get("itemId"), params.get("changes"))
        safe = service.safe_payload(params)
        service.store.event(task["id"], method, safe, content_redacted=safe != params)
        if method.startswith(("item/autoApprovalReview/", "autoApprovalReview/")) and method.endswith("/completed"):
            # A late decision still belongs in the audit trail of its turn.
            authority.native_receipt(service, task, params)
        if turn_id and method.startswith(("item/", "turn/")) and turn_id != task.get("turn_id") and method != "turn/completed":
            pass
        elif method == "turn/started":
            pass  # begin_turn also handles duplicate notifications after completion.
        elif method == "thread/archived":
            service.lifecycle.archive(task["id"], "archive")
        elif method == "thread/unarchived":
            service.mark_native_intent(task["id"], "background", "unarchive")
            service.lifecycle.archive(task["id"], "unarchive")
        elif method == "thread/deleted":
            requested = service.deletion_requests.get(task["id"], (None,))[0] == service.backend.generation
            service.record_deletion(task["id"], requested=requested, native_conversation="deleted",
                                    process_check=deletion_check, deleting=deleting)
        elif method == "thread/status/changed":
            service.lifecycle.metadata(task["id"], {"native_status": params.get("status")})
            if params.get("status", {}).get("type") == "active":
                service.mark_native_intent(task["id"], "background", "native_activity")
        elif method in ("thread/goal/updated", "thread/goal/cleared"):
            service.mark_native_intent(task["id"], "goal", "native_goal_changed")
        elif method == "turn/diff/updated":
            service.lifecycle.project(task["id"], turn_id, {"diff": safe.get("diff", ""), "diff_turn_id": turn_id})
        elif method.startswith("item/autoApprovalReview/") or method.startswith("autoApprovalReview/"):
            service.lifecycle.project(task["id"], turn_id or task.get("turn_id"),
                                      {"last_automatic_review": {"method": method, "data": safe}})
        elif method == "turn/completed" and not observed.nested:
            service.complete_turn(task["id"], turn_id, params["turn"])
        elif method == "serverRequest/resolved":
            for _, req in service.store.records("requests", task_id=task["id"], rpc_id=params.get("requestId"),
                                                 statuses=("pending", "answering")):
                if (req["task_id"] == task["id"] and req["rpc_id"] == params.get("requestId")
                        and req["status"] in ("pending", "answering")):
                    service.store.update("requests", req["id"], {"status": "resolved"})
                    service.raw_requests.pop(req["id"], None)
            service.lifecycle.answered(task["id"], task.get("turn_id"), service.blocking_requests(task["id"]))
        elif method == "item/completed":
            service.lifecycle.item(task["id"], turn_id or task.get("turn_id"), safe["item"])
        elif method == "turn/plan/updated":
            service.lifecycle.project(task["id"], turn_id, {"plan": safe.get("plan", [])})
        elif method == "thread/tokenUsage/updated":
            service.resources.tokens(task, params)
            service.lifecycle.metadata(task["id"], {"usage": safe.get("tokenUsage"), "usage_scope": "cumulative"})
    return task


def begin_turn(service, task_id, turn_id, source="event", *, review_entry=False):
    current = service.store.task_head(task_id)
    if (turn_id and current.get("turn_id") != turn_id
            and native_turns.recorded_root(service.store, current, known=(turn_id,)) == turn_id):
        # A later root event can resolve an otherwise unknown native start.
        service.resources.merge_nested(task_id, current["turn_id"], turn_id)
    review = service.inline_reviews.get(task_id)
    if turn_id and not (review and review["sent"] and review["turn_id"] is None and source == "implicit" and not review_entry):
        service.scheduler.observed_turn(task_id, turn_id)
    reservation = service.store.task_head(task_id).get("queue_reservation") or {}
    task = service.lifecycle.begin(task_id, turn_id, source=source)
    if (turn_id and task.get("turn_id") == turn_id and reservation.get("outcome") == "accepted"
            and turn_id != reservation.get("after_turn_id")):
        service.record_execution(task_id, service.backend.generation)
    return task


def apply_observed_turn(service, task, observed, method, params):
    """Called inside the notification transaction, before journaling and evidence."""
    if not observed.turn_id or not method.startswith(("item/", "turn/")):
        return task
    entry = (params.get("item", {}).get("type") == "enteredReviewMode"
             or method == "turn/completed" and not observed.nested)
    if method in REPLACEABLE_PROGRESS and service.lifecycle.tracked_progress(task, observed.turn_id):
        return task
    source = "event" if method == "turn/started" else "implicit"
    return service.begin_turn(task["id"], observed.turn_id, source=source, review_entry=entry)


def complete_turn(service, task_id, turn_id, native):
    task = service.task(task_id, light=True)
    turn = service.lifecycle.turn(task_id, turn_id)
    if turn_id == task.get("turn_id") and turn and turn["status"] not in TERMINAL:
        service.mark_native_intent(task_id, "background", "turn_completion")
    service.lifecycle.complete(task_id, turn_id, native["status"], service.safe_payload(native.get("error")), native=native)
    if task.get("turn_id") == turn_id:
        service.dependencies.turns.pop(task_id, None)
    review = service.inline_reviews.get(task_id)
    if review and review["turn_id"] == turn_id:
        service.inline_reviews.pop(task_id, None)
    for key in list(service.file_proposals):
        if key[1:3] == (task["thread_id"], turn_id):
            service.file_proposals.pop(key, None)
