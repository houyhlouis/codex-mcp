"""MCP execution handles over existing operations/turns; no parallel executor."""
import hashlib
import json
import math
import re
import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from . import approval_routes, approvals, authority, decisions, execution_recovery, forms, tool_progress
from .execution_results import acknowledged_turn, check_receipt, terminal_projection
from .lifecycle import TERMINAL
from .mcp_presentation import review_form, review_notice
from .operation_contracts import REVIEW_OPERATION
from .profiles import ToolProfile
from .security import BridgeError
from .tools import (arguments, dispatch, result_envelope, error_envelope, tool_result, encoded_size, RESULT_BUDGET,
                    pending_review, request_summary)

PREFIX = "mcp_execution:"
EXECUTION_LIMIT, TERMINAL_AGE_SECONDS, POLL_INTERVAL_MS, INPUT_LIMIT = 1024, 86400, 1000, 32
REVIEW_AGE_SECONDS, INPUT_HISTORY_LIMIT, RECORD_BYTES = 300, 128, 65536
# Two parameters per turn. Stay below the older SQLite limit of 999.
EXECUTION_BATCH = 400
FINAL = frozenset({"completed", "cancelled", "failed"})
TURN_TO_TASK = {"completed": "completed", "failed": "completed", "interrupted": "cancelled"}
TASK_TOOLS = frozenset({"codex_start", "codex_send", "codex_review", "codex_compact", "codex_delegate"})
BINDING_FIELDS = frozenset({"operation_id", "tool_name", "bridge_task_id", "thread_id", "turn_id", "generation",
    "cancel_requested", "native_status", "expires_at"})
FIELDS = BINDING_FIELDS | {"id", "state", "revision", "created_at", "updated_at", "terminal_at", "inputs"}
# Only consulted when answering an active form. Terminal inputs are always
# stale. Keep the request, proposal, generation, revision and one-shot flags.
LIVE_INPUT_FIELDS = ("item_id", "form_hash", "expires_at", "deny_only")


def _valid_binding(value):
    review = value.get("tool_name") == REVIEW_OPERATION
    if not review and value.get("tool_name") not in TASK_TOOLS:
        return False
    # Older records can omit this field. When present it must describe the
    # exact terminal transition used by refresh and background maintenance.
    if "native_status" in value:
        status = value["native_status"]
        if review or not isinstance(status, str) or TURN_TO_TASK.get(status) != value["state"]:
            return False
    if (type(value.get("generation")) not in (str, int) or value["generation"] == ""
            or type(value.get("cancel_requested")) is not bool
            or not all(isinstance(binding, dict) for binding in value["inputs"].values())):
        return False
    for field in ("operation_id", "bridge_task_id", "thread_id", "turn_id"):
        if review and field in ("thread_id", "turn_id") and field in value and value[field] is None:
            continue
        if not isinstance(value.get(field), str) or not value[field].encode():
            return False
    if review:
        return type(value.get("expires_at")) in (int, float) and math.isfinite(value["expires_at"])
    return "expires_at" not in value


def _unique_fields(pairs):
    # Python and SQLite can choose different occurrences of a duplicate key.
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("Duplicate execution field")
    return value


def _invalid_number(number):
    raise ValueError("Non-finite execution number")


def _decode(raw):
    try:
        if not isinstance(raw, str) or len(raw) > RECORD_BYTES or len(raw.encode()) > RECORD_BYTES:
            raise ValueError("Invalid execution metadata")
        value = json.loads(raw, object_pairs_hook=_unique_fields, parse_constant=_invalid_number)
        if (not isinstance(value, dict) or set(value) - FIELDS or not re.fullmatch(r"[a-f0-9]{32}", value.get("id", ""))
                or value.get("state") not in {"working", "input_required", *FINAL}
                or type(value.get("revision")) is not int or value["revision"] < 1
                or not all(type(value.get(key)) in (int, float) and math.isfinite(value[key]) for key in ("created_at", "updated_at"))
                or (value["state"] in FINAL and (type(value.get("terminal_at")) not in (int, float) or not math.isfinite(value["terminal_at"])))
                or not isinstance(value.get("inputs"), dict) or len(value["inputs"]) > INPUT_HISTORY_LIMIT
                or (not BINDING_FIELDS.isdisjoint(value) and not _valid_binding(value))):
            raise ValueError("Invalid execution")
        return value
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise BridgeError("Stored MCP execution is invalid", code="state_invalid") from exc


def read_execution(store, execution_id, *, now=None):
    if not isinstance(execution_id, str) or not re.fullmatch(r"[a-f0-9]{32}", execution_id):
        raise BridgeError("MCP task not found or expired", code="not_found")
    row = store.db.execute("SELECT value FROM metadata WHERE key=?", (PREFIX + execution_id,)).fetchone()
    value = _decode(row[0]) if row else None
    if value is not None and value["id"] != execution_id:
        raise BridgeError("Stored MCP execution identity changed", code="state_invalid")
    clock = time.time() if now is None else now
    if value is None or _expired(value, clock):
        raise BridgeError("MCP task not found or expired", code="not_found", ids={"mcp_task_id": execution_id})
    return value


def _expired(value, clock):
    return ((value["state"] in FINAL and clock >= value["terminal_at"] + TERMINAL_AGE_SECONDS)
            or ("expires_at" in value and clock >= value["expires_at"]))


def _expiry_clock(now):
    try:
        if type(now) in (int, float) and math.isfinite(now):
            return now
    except OverflowError:
        pass
    raise ValueError("Execution expiry time must be finite")


def execution_retention(key, raw, now):
    """Classify one execution for read-only diagnostics and offline expiry."""
    # A future or damaged layout is not ours to delete during offline cleanup.
    if not isinstance(key, str) or not re.fullmatch(PREFIX + r"[a-f0-9]{32}", key) or not isinstance(raw, str):
        return "unknown", None
    try:
        value = _decode(raw)
        if key != PREFIX + value["id"] or not value.get("thread_id"):
            return "unknown", None
        if _expired(value, now):
            return "expired", None
        if value["state"] in FINAL:
            return "terminal", value["terminal_at"]
        return ("review" if value["tool_name"] == REVIEW_OPERATION else "active"), value["created_at"]
    except (BridgeError, ValueError, TypeError, OverflowError, RecursionError, UnicodeError):
        return "unknown", None


def _expired_metadata(key, raw, now):
    return execution_retention(key, raw, now)[0] == "expired"


def expired_execution_keys(store, now: float) -> dict[str, str]:
    """Read-only key -> SHA-256 snapshot of expired execution metadata, in key order.

    Persist the returned mapping with a prune plan. Unknown or malformed records
    are retained; expired forms within a live task do not expire that task.
    """
    clock = _expiry_clock(now)
    return {row["key"]: hashlib.sha256(row["value"].encode()).hexdigest()
            for row in store.db.execute("SELECT key,value FROM metadata WHERE key GLOB 'mcp_execution:*' ORDER BY key")
            if _expired_metadata(row["key"], row["value"], clock)}


def delete_expired_execution_keys(store, keys: Sequence[str], now: float, *, expected: Mapping[str, str]) -> list[str]:
    """Delete only selected, unchanged, still-expired rows in the caller's transaction.

    `expected` is the persisted snapshot from expired_execution_keys. This function
    neither begins nor commits a transaction; rollback remains the caller's choice.
    """
    clock = _expiry_clock(now)
    if not store.db.in_transaction:
        raise ValueError("Execution expiry deletion requires the caller's transaction")
    deleted = []
    for key in dict.fromkeys(keys):
        row = store.db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
        if (row and _expired_metadata(key, row[0], clock)
                and expected.get(key) == hashlib.sha256(row[0].encode()).hexdigest()):
            if store.db.execute("DELETE FROM metadata WHERE key=? AND value=?", (key, row[0])).rowcount:
                deleted.append(key)
    return deleted


def _executions(store):
    rows = store.db.execute("""SELECT key,CASE WHEN length(CAST(value AS BLOB))<=? THEN value END AS value
        FROM metadata WHERE key GLOB 'mcp_execution:*' LIMIT ?""", (RECORD_BYTES, EXECUTION_LIMIT + 1))
    for index, row in enumerate(rows):
        value = _decode(row["value"])
        if index == EXECUTION_LIMIT or row["key"] != PREFIX + value["id"]:
            raise BridgeError("Stored MCP execution namespace is invalid", code="state_invalid")
        yield value


def _terminal_updates(store, pending, clock):
    # Drive the existing (task_id, turn_id) unique index from this batch.
    # Multiple handles can name the same turn. Check the thread as well.
    pairs = {identity[:2] for _, _, identity in pending}
    rows = store.db.execute("WITH wanted(task_id,turn_id) AS (VALUES " + ",".join("(?,?)" for _ in pairs) + """)
        SELECT t.task_id,t.turn_id,t.thread_id,t.status FROM wanted w
        JOIN turns t ON t.task_id=w.task_id AND t.turn_id=w.turn_id""",
        [item for pair in pairs for item in pair])
    terminals = {(task, turn, thread): status for task, turn, thread, status in rows if status in TERMINAL}
    for execution_id, revision, identity in pending:
        status = terminals.get(identity)
        if status:
            yield PREFIX + execution_id, {"state": TURN_TO_TASK[status], "native_status": status,
                "terminal_at": clock, "updated_at": clock, "revision": revision + 1}


def _write_terminals(store, updates):
    # Patch in place so the broker need not retain every input history. Only
    # compact obsolete form data when even minified JSON would exceed 64 KiB.
    # Never truncate identity or evidence to fit. An unrepresentable row stays
    # unchanged without blocking other handles or their retention clocks.
    paths = ",".join("?" for _ in LIVE_INPUT_FIELDS)
    store.db.execute(f"""WITH finished AS (
            SELECT m.key,json_patch(m.value,patch.value) AS record
            FROM json_each(?) patch JOIN metadata m ON m.key=patch.key
        ), fitted AS (
            SELECT key,CASE WHEN length(CAST(record AS BLOB))<=? THEN record
                ELSE json_set(record,'$.inputs',json((SELECT json_group_object(i.key,json_remove(i.value,{paths}))
                    FROM json_each(record,'$.inputs') i))) END AS value
            FROM finished
        )
        INSERT INTO metadata(key,value) SELECT key,value FROM fitted WHERE length(CAST(value AS BLOB))<=?
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
        (json.dumps(updates), RECORD_BYTES, *("$." + field for field in LIVE_INPUT_FIELDS), RECORD_BYTES))


def recovery_handles(store, task_id, thread_id):
    """Validate receipts only for pending executions on the verified owner."""
    for record in _executions(store):
        if (record.get("bridge_task_id") == task_id and record.get("thread_id") == thread_id
                and record.get("tool_name") in TASK_TOOLS and record["state"] not in FINAL):
            yield record, check_receipt(store, record)


def settle_recovered(store, execution_ids):
    """Start these retention clocks in the same transaction as the recovered turns."""
    clock, pending = time.time(), []
    for execution_id in execution_ids:
        record = read_execution(store, execution_id, now=clock)
        if record["state"] not in FINAL:
            pending.append((execution_id, record["revision"], (record["bridge_task_id"], record["turn_id"], record["thread_id"])))
    for start in range(0, len(pending), EXECUTION_BATCH):
        updates = dict(_terminal_updates(store, pending[start:start + EXECUTION_BATCH], clock))
        if updates:
            _write_terminals(store, updates)


def _maintain_executions(store, clock, skip=None, *, receipt=None):
    # Commit observed completions even when a subsequent insertion hits quota.
    # Otherwise an unpolled finished handle could occupy its slot forever.
    with store.transaction():
        pending, expired, updates = [], [], {}
        for value in _executions(store):
            if value["id"] == skip:
                continue
            if _expired(value, clock):
                expired.append(PREFIX + value["id"])
            elif receipt and all(value.get(field) == expected for field, expected in receipt.items()):
                return value
            elif value["state"] not in FINAL and value.get("tool_name") in TASK_TOOLS:
                # Keep only the keys and revision, never the full input history.
                pending.append((value["id"], value["revision"], (value["bridge_task_id"], value["turn_id"], value["thread_id"])))
                if len(pending) == EXECUTION_BATCH:
                    updates.update(_terminal_updates(store, pending, clock))
                    pending.clear()
        if pending:
            updates.update(_terminal_updates(store, pending, clock))
        # Finish reading the namespace before modifying it. Replays leave the
        # whole snapshot untouched, and a corrupt row cannot cause partial work.
        if expired:
            store.db.execute("DELETE FROM metadata WHERE key IN (SELECT value FROM json_each(?))", (json.dumps(expired),))
        if updates:
            _write_terminals(store, updates)


def update_execution(store, execution_id, changes, *, expected=None, now=None):
    """Maintain the bounded namespace, then apply CAS and terminal immutability."""
    clock = time.time() if now is None else now
    _maintain_executions(store, clock, execution_id)
    return _write_execution(store, execution_id, changes, clock, expected=expected)


def _write_execution(store, execution_id, changes, clock, *, expected=None):
    with store.transaction():
        row = store.db.execute("SELECT value FROM metadata WHERE key=?", (PREFIX + execution_id,)).fetchone()
        previous = _decode(row[0]) if row else None
        if previous and previous["id"] != execution_id:
            raise BridgeError("Stored MCP execution identity changed", code="state_invalid")
        if previous and _expired(previous, clock):
            store.db.execute("DELETE FROM metadata WHERE key=?", (PREFIX + execution_id,))
            previous = None
        if previous is None and expected is not None:
            raise BridgeError("MCP task not found or expired", code="not_found", ids={"mcp_task_id": execution_id})
        if (previous["revision"] if previous else None) != expected:
            raise BridgeError("MCP task revision changed; poll again", code="state_conflict", ids={"mcp_task_id": execution_id})
        identities = {"id", "operation_id", "tool_name", "bridge_task_id", "thread_id", "turn_id", "generation", "created_at"}
        if ("id" in changes and changes["id"] != execution_id) or (previous and any(
                key in changes and previous.get(key) != changes[key] for key in identities)):
            raise BridgeError("MCP execution identity cannot change", code="state_conflict", ids={"mcp_task_id": execution_id})
        if previous and previous["state"] in FINAL:
            if any(previous.get(key) != value for key, value in changes.items()):
                raise BridgeError("Terminal MCP tasks cannot change", code="state_conflict", ids={"mcp_task_id": execution_id})
            return previous
        if previous is None:
            count = store.db.execute("SELECT COUNT(*) FROM metadata WHERE key GLOB 'mcp_execution:*'").fetchone()[0]
            if count >= EXECUTION_LIMIT:
                raise BridgeError("MCP execution record budget exhausted; wait for terminal retention expiry", code="result_too_large")
            previous = {"id": execution_id, "created_at": clock, "revision": 0}
        value = {**previous, **changes, "updated_at": clock, "revision": previous["revision"] + 1}
        if value["state"] in FINAL:
            value["terminal_at"] = clock
        raw = json.dumps(value)
        if len(raw) > RECORD_BYTES:
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if (len(raw.encode()) > RECORD_BYTES and value["state"] in FINAL and value.get("tool_name") in TASK_TOOLS
                and value.get("native_status") in TERMINAL):
            value["inputs"] = {key: {k: v for k, v in binding.items() if k not in LIVE_INPUT_FIELDS}
                               for key, binding in value["inputs"].items()}
            raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode()) > RECORD_BYTES:
            raise BridgeError("MCP execution metadata exceeds 64 KiB", code="result_too_large")
        _decode(raw)
        store.db.execute("INSERT INTO metadata(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (PREFIX + execution_id, raw))
    return value


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _form_hash(form):
    return hashlib.sha256(json.dumps(form, sort_keys=True).encode()).hexdigest()


def _valid_deadline(value):
    return type(value) is int or type(value) is float and math.isfinite(value)


class ProtocolTasks:
    def __init__(self, service):
        self.service, self.store = service, service.store

    async def handle(self, action, params):
        shapes = {"create": {"name", "arguments"}, "get": {"taskId"}, "update": {"taskId", "inputResponses"},
            "cancel": {"taskId"}, "review_begin": {"request_id", "mode"},
            "review_answer": {"request_id", "requestState", "inputResponses"}}
        if action not in shapes:
            raise BridgeError("Unsupported MCP task operation", code="unsupported_task_operation")
        optional = {"form", "mode"} if action == "review_answer" else {"form"}
        if (not isinstance(params, dict) or set(params) - (shapes[action] | optional) or not shapes[action] <= params.keys()
                or ("mode" in params and params["mode"] != "prompt")
                or type(params.get("form", False)) is not bool):
            raise BridgeError("Invalid MCP task operation parameters", code="invalid_arguments")
        form = params.get("form", False)
        if action == "create":
            return await self.create(params["name"], params["arguments"])
        if action == "get":
            return await self.get(params["taskId"], form=form)
        if action == "update":
            return await self.update(params["taskId"], params["inputResponses"], form=form)
        if action == "cancel":
            return await self.cancel(params["taskId"])
        if action == "review_begin":
            return await self.review_begin(params["request_id"], form=form, mode=params["mode"])
        return await self.review_answer(params["requestState"], params["request_id"], params["inputResponses"],
                                        form=form, mode=params.get("mode"))

    @staticmethod
    def eligible(name, args):
        return (name in TASK_TOOLS and not (name == "codex_send" and args.get("mode", "follow_up") != "follow_up")
                and not (name == "codex_delegate" and args.get("expected_turn_id")))

    def seed(self, record):
        return {"taskId": record["id"], "status": record["state"], "createdAt": timestamp(record["created_at"]),
            "lastUpdatedAt": timestamp(record["updated_at"]), "ttlMs":
                int((record["terminal_at"] - record["created_at"] + TERMINAL_AGE_SECONDS) * 1000) if record["state"] in FINAL else None,
            "pollIntervalMs": POLL_INTERVAL_MS}

    async def create(self, name, values):
        args = arguments(name, values)
        if not self.eligible(name, args):
            raise BridgeError("Tool does not create an MCP execution", code="unsupported_task_operation")
        # Invalid augmentation state must be rejected before accepting native
        # work, rather than reporting a definite rejection after starting it.
        if any("tool_name" not in record for record in _executions(self.store)):
            raise BridgeError("Stored MCP execution has no binding", code="state_invalid")
        # This is a comparison snapshot, not authorization. Dispatch retains
        # every execution check, while cached receipts stay readable after deletion.
        before = self.store.task_head(args["task_id"]).get("turn_id") if args.get("task_id") else None
        # The native acknowledgement snapshot binds the exact turn even if a
        # different frontend starts a follow-up before this coroutine resumes.
        result = await dispatch(self.service, name, values)
        ack = acknowledged_turn(self.store, name, args["request_id"])
        if not ack and not all(isinstance(result.get(field), str) and result[field] for field in ("id", "thread_id", "turn_id")):
            return {"resultType": "complete", **tool_result(result, structured=True)}
        if ack and (ack["task_id"] != result.get("id") or ack["thread_id"] != result.get("thread_id")):
            raise BridgeError("MCP execution acknowledgement changed owner", code="state_invalid")
        receipt = {"operation_id": args["request_id"], "tool_name": name, "bridge_task_id": result["id"],
                   "thread_id": result["thread_id"], "turn_id": (ack or result)["turn_id"]}
        clock = time.time()
        try:
            # Dispatch may yield to another creator. Recheck the exact receipt
            # in the maintenance pass, before deciding if a new turn started.
            record = _maintain_executions(self.store, clock, receipt=receipt)
            if record is None:
                if not ack and (result["turn_id"] == before or result.get("turn_start")):
                    return {"resultType": "complete", **tool_result(result, structured=True)}
                record = _write_execution(self.store, uuid.uuid4().hex, {**receipt, "state": "working",
                    "generation": result.get("verified_generation", self.service.backend.generation),
                    "cancel_requested": False, "inputs": {}}, clock)
        except BridgeError as exc:
            if exc.code != "result_too_large":
                raise
            # Task augmentation is optional. Accepted work still returns its
            # ordinary bounded acknowledgement when the handle budget is full.
            return {"resultType": "complete", **tool_result(result, structured=True)}
        # A replay can find an old input_required record. A handle carries
        # no forms. Only a fresh poll can offer a round for this client.
        handle = {"resultType": "task", **self.seed(record)}
        if handle["status"] == "input_required":
            handle["status"] = "working"
        return handle

    def pending(self, record):
        if record["cancel_requested"] or not self.service.backend.alive:
            return
        for _, request in self.store.records("requests", family_id=record["bridge_task_id"],
                generation=self.service.backend.generation, statuses=("pending", "answering")):
            scope = self.service.dependencies.scope(record, request)
            if scope is not None:
                yield request, scope

    @staticmethod
    def input_binding(request):
        binding = {"request_id": request["id"], "generation": request["generation"], "proposal_hash": request.get("proposal_hash"),
                   "turn_id": request["params"].get("turnId"), "item_id": request["params"].get("itemId"), "request_revision": request["revision"]}
        return binding

    def refresh(self, record):
        if record["state"] in FINAL:
            return record
        turn = self.service.lifecycle.turn(record["bridge_task_id"], record["turn_id"])
        if turn and turn["thread_id"] != record["thread_id"]:
            raise BridgeError("MCP execution native identity changed", code="scope_unverified")
        if not turn or turn["status"] not in TERMINAL:
            return record
        fields = {"state": TURN_TO_TASK[turn["status"]], "native_status": turn["status"]}
        return update_execution(self.store, record["id"], fields, expected=record["revision"])

    def final_result(self, record):
        result = terminal_projection(self.store, record)
        failure = result["status"] == "failed"
        payload = result_envelope(result, operation_id=record["operation_id"], request_id_kind="operation")
        if failure:
            payload.update(error_envelope(BridgeError("Native turn failed. Inspect native_error and the bound history", code="native_rejected",
                ids={"task_id": record["bridge_task_id"], "turn_id": record["turn_id"], "operation_id": record["operation_id"]})))
        response = tool_result(payload, structured=True)
        response["resultType"] = "complete"
        response["isError"] = failure
        return response

    def task_record(self, execution_id):
        record = read_execution(self.store, execution_id)
        if record.get("tool_name") not in TASK_TOOLS:
            raise BridgeError("MCP task not found or expired", code="not_found", ids={"mcp_task_id": execution_id})
        check_receipt(self.store, record)
        return record

    async def get(self, execution_id, *, form=False):
        record = self.refresh(self.task_record(execution_id))
        result = {"resultType": "complete", **self.seed(record)}
        if record["state"] == "completed":
            result["result"] = self.final_result(record)
        elif record["state"] not in FINAL:
            result = self.live_result(record, form)
        elif record["state"] == "failed":
            raise BridgeError("MCP task has no retained protocol failure", code="state_invalid")
        if encoded_size(result) > RESULT_BUDGET:
            raise BridgeError("MCP task result exceeds the response budget; use ordinary paged tools", code="result_too_large")
        return result

    def live_result(self, record, form):
        for deny_only in (False, True):
            issued, bindings, details, more = self.prepare_inputs(record, self.pending(record), form, deny_only=deny_only)
            status = "input_required" if issued else "working"
            result = {"resultType": "complete", **self.seed(record), "status": status}
            if not details:
                break
            result["_meta"] = {"codex-local-mcp/pendingRequests": details}
            if issued:
                result["inputRequests"] = issued
            result["statusMessage"] = self.waiting_message(record, details, issued, more)
            # Reserve the longest public proposal links plus server metadata.
            if all(encoded_size(approval_routes.protocol(result, profile)) <= RESULT_BUDGET - 2048
                   for profile in ToolProfile):
                break
        else:
            # The denial-only fallback still has to fit. Never spend a
            # form key or supersede an older binding for an unseen reply.
            raise BridgeError("MCP task result exceeds the response budget; use ordinary paged tools", code="result_too_large")
        if bindings != record["inputs"] or status != record["state"]:
            record = update_execution(self.store, record["id"], {"state": status, "inputs": bindings},
                                      expected=record["revision"])
            result.update(self.seed(record))
        if not details:
            task = self.service.task(record["bridge_task_id"], allow_deleted=True, light=True)
            if hint := execution_recovery.unresolved_hint(self.service, task, record):
                result["_meta"] = {"codex-local-mcp/recovery": hint}
                result["statusMessage"] = hint["next_step"]
            elif record["cancel_requested"]:
                result["statusMessage"] = "Interrupt acknowledged; native completion is not yet confirmed"
            elif (task.get("thread_id") == record["thread_id"] and task.get("turn_id") == record["turn_id"]
                    and task.get("verified_generation") == record["generation"]
                    and (progress := tool_progress.current(self.service, task))):
                result["statusMessage"] = progress
        return result

    @staticmethod
    def waiting_message(record, details, issued, more):
        child = any(d["task_id"] != record["bridge_task_id"] for d in details)
        parts = ["Waiting for input on a native subagent." if child else "Waiting for input on this turn."]
        if issued:
            parts.append("Review each issued form with a person.")
        if any(d["kind"] == "parent_question" and "codex_respond" in d.get("next_step", "") for d in details):
            parts.append("Answer parent questions with codex_respond using pending_request_id.")
        if any(d.get("scope_verified") is False for d in details):
            parts.append("A live request could not be verified. Inspect codex_requests and the native session.")
        if any(d.get("review_warning") and d["kind"] in ("user_input", "elicitation") for d in details):
            parts.append("Use native Codex or the provider for unsupported or sensitive input.")
        if more:
            parts.append(f"Showing 32 requests. Page through codex_requests for task_id {record['bridge_task_id']} for the rest.")
        if more or any(d.get("input_key") not in issued and d["kind"] != "parent_question" for d in details):
            parts.append("Inspect codex_requests. For local review of supported "
                         "requests, run server.py review REQUEST_ID.")
        return " ".join(parts)

    @staticmethod
    def denial_form(reason, request):
        guidance = (" No acceptance is available." if request["kind"] == "elicitation"
                    else " No acceptance is available; review in the terminal.")
        message = review_notice(request)
        if request.get("review_warning") != reason:
            message += "\n" + reason
        return {"mode": "form", "message": message + guidance,
            "requestedSchema": {"type": "object", "properties": {"decision": {"type": "string", "enum": ["decline", "cancel"]}}, "required": ["decision"]}}

    def plan(self, request, *, deny_only=False):
        if request["kind"] == "parent_question":
            return None, None, "Parent questions are answered through codex_respond"
        form, convert, reason = review_form(self.service.public_request(request))
        if request["kind"] == "file_approval" and form is not None:
            try:
                self.service.validate_proposal(request, request.get("proposal_hash"))
            except BridgeError:
                form, reason = None, "The current file proposal could not be verified."
        elif form is not None and request.get("method"):
            live = self.service.raw_requests.get(request["id"])
            if not live or request.get("proposal_hash") != approvals.proposal_hash(request["generation"], request["method"], live):
                form = None
                limitation = authority.command_approval_limitation(live, request["params"]) if (
                    live and request["kind"] == "command_approval") else None
                reason = limitation or "The current request differs from the recorded proposal."
        denied = deny_only or form is None
        if denied:
            form = self.denial_form(reason or "Combined proposals exceed the human UI budget", request) if request["kind"] in (
                "command_approval", "file_approval", "permissions", "elicitation") else None
            convert = None
        if form and request["kind"] in ("command_approval", "file_approval"):
            # A native callback may offer only session-wide or structured
            # decisions. Even a denial-only fallback needs a usable choice.
            choice = form["requestedSchema"]["properties"]["decision"]
            live = self.service.raw_requests.get(request["id"])
            if live is None:
                return None, None, True
            offered = live.get("availableDecisions")
            if offered is not None:
                choice["enum"] = [item for item in choice["enum"] if item in offered]
            if not choice["enum"]:
                form, convert = None, None
        return form, convert, denied

    def prepare_inputs(self, record, requests, form_capability, *, deny_only=False):
        # Give actual forms first use of both the visible page and the
        # one-shot ledger. A backlog of passive dependencies (including an
        # in-flight response) cannot hide a later direct or child approval.
        bindings, issued, details, passive = dict(record["inputs"]), {}, [], []
        total = 0
        for request, scope in requests:
            total += 1
            if len(issued) == INPUT_LIMIT or not form_capability and total > INPUT_LIMIT:
                break
            verified = scope is None or scope.verified
            available = verified and request["status"] == "pending" and request["kind"] != "parent_question"
            # A turnless elicitation may be reviewed independently, never
            # as a human answer authorized by this turn's execution.
            if available and form_capability and (scope is None or request["params"].get("turnId") is not None):
                form, _, denied = self.plan(request, deny_only=deny_only)
                if form:
                    detail = request_summary(self.service.public_request(request))
                    self.bind_input(record, request, scope, detail, bindings, issued, form, denied)
                    if "input_key" in detail:
                        details.append(detail)
                        continue
                    if len(passive) < INPUT_LIMIT:
                        passive.append((detail, None, None))
                    continue
            if len(passive) >= INPUT_LIMIT:
                continue
            if not verified:
                detail = {"id": request["id"], "task_id": request["task_id"], "pending_request_id": request["id"],
                    "kind": request["kind"], "status": request["status"], "scope_verified": False,
                    "next_step": "No verified live binding. Inspect codex_requests and the native session."}
            else:
                detail = request_summary(self.service.public_request(request))
                if request["status"] != "pending":
                    detail["next_step"] = "A response is in progress. Poll again before taking further action."
                elif request["kind"] == "parent_question":
                    detail["next_step"] = "Answer with codex_respond using pending_request_id and response.text."
            passive.append((detail, request if available else None, scope))

        for detail, request, scope in passive[:INPUT_LIMIT - len(details)]:
            # Preserve the existing explicit denial path without issuing a
            # form or deriving human authority from an input key.
            if request is not None:
                self.bind_input(record, request, scope, detail, bindings, issued, None, True)
            details.append(detail)
        return issued, bindings, details, total > INPUT_LIMIT

    def bind_input(self, record, request, scope, detail, bindings, issued, form, denied):
        identity = self.input_binding(request)
        if scope is not None:
            identity["scope_hash"] = scope.digest
        form_hash = _form_hash(form) if form else None
        key = None
        for previous, old in bindings.items():
            if old.get("request_id") != request["id"] or old.get("consumed") or old.get("superseded"):
                continue
            # Pre-upgrade direct forms never had authority over descendants.
            legacy = "scope_hash" not in old and request["task_id"] == record["bridge_task_id"]
            if (all(old.get(k) == v or k == "scope_hash" and legacy for k, v in identity.items())
                    and (not old.get("issued") or _valid_deadline(old.get("expires_at"))
                         and time.time() < old["expires_at"])
                    and (not form or old.get("issued") and old.get("form_hash") == form_hash)):
                key, binding = previous, old
            else:
                bindings[previous] = {**old, "superseded": True}
        if key is None:
            key, binding = uuid.uuid4().hex, {**identity, "consumed": False, "issued": False}
            if key in bindings:
                raise BridgeError("MCP form key collision. Poll again for a new key", code="state_conflict")
        if form:
            binding = {**binding, "issued": True, "deny_only": denied,
                "form_hash": form_hash, "expires_at": binding.get("expires_at", time.time() + REVIEW_AGE_SECONDS)}
        if key not in bindings:
            trial = {**record, "inputs": {**bindings, key: binding}}
            # Reserve room for future state and revision changes. Preserve
            # every spent key even if this request needs external review.
            if len(bindings) >= INPUT_HISTORY_LIMIT or len(json.dumps(
                    trial, ensure_ascii=False, separators=(",", ":")).encode()) > RECORD_BYTES - 128:
                detail["next_step"] = "Task form history is full. Inspect codex_requests for external review."
                return
        if form:
            issued[key] = {"method": "elicitation/create", "params": form}
        bindings[key] = binding
        detail["input_key"] = key

    def check_binding(self, record, binding, request, *, claimed=False):
        # A parallel poll without forms can show working while an earlier
        # form is still live. Recheck the exact binding and native authority.
        task = record["tool_name"] in TASK_TOOLS
        live = record["state"] not in FINAL if task else record["state"] == ("completed" if claimed else "input_required")
        if (not live or record["cancel_requested"]
                or request["status"] != ("answering" if claimed else "pending")
                or binding.get("request_id") != request["id"]):
            raise BridgeError("MCP elicitation is no longer pending", code="stale_request")
        if (type(binding.get("generation")) not in (int, str) or not
                request["generation"] == binding["generation"] == record["generation"] == self.service.backend.generation):
            raise BridgeError("MCP input belongs to an expired native generation", code="stale_request")
        if "proposal_hash" not in binding or request.get("proposal_hash") != binding["proposal_hash"]:
            raise BridgeError("MCP input proposal changed; poll again", code="stale_proposal")
        if type(binding.get("request_revision")) is not int or request["revision"] != binding["request_revision"] + int(claimed):
            raise BridgeError("MCP input request revision changed; review again", code="stale_request")
        params = request["params"]
        if ("turn_id" not in binding or binding["turn_id"] != params.get("turnId")
                or "item_id" not in binding or binding["item_id"] != params.get("itemId")):
            raise BridgeError("MCP input belongs to a different native request", code="stale_request")
        if task:
            scope = self.service.dependencies.scope(record, request)
            if not scope or not scope.verified or "scope_hash" in binding and binding["scope_hash"] != scope.digest:
                raise BridgeError("MCP execution or input owner changed. Refresh tasks/get", code="stale_request")
        if not task or "scope_hash" not in binding:
            # Inline review and legacy task bindings are strictly direct.
            if (request["task_id"] != record["bridge_task_id"] or params.get("threadId") != record["thread_id"]
                    or params.get("turnId") != record["turn_id"] and not (
                        task and request["kind"] == "elicitation" and params.get("turnId") is None)):
                raise BridgeError("MCP input belongs to a different native request", code="stale_request")

    def input_record(self, record):
        if record["tool_name"] in TASK_TOOLS:
            return self.task_record(record["id"])
        return self.review_record(record["id"])

    def bound_plan(self, request, binding):
        plan, convert, denied = self.plan(request, deny_only=binding["deny_only"])
        if (not plan or time.time() >= binding["expires_at"] or denied != binding["deny_only"]
                or _form_hash(plan) != binding.get("form_hash")):
            raise BridgeError("Human review expired or changed before delivery", code="stale_request")
        return plan, convert

    def check_write(self, record, key, current):
        # Called under the native writer lock. The expected single revision
        # change was the pending -> answering claim made by this delivery.
        latest = self.input_record(record)
        binding = record["inputs"][key]
        if (latest["inputs"].get(key) != binding or binding.get("consumed") is not True
                or record["tool_name"] == REVIEW_OPERATION and record != latest):
            raise BridgeError("MCP elicitation changed before delivery", code="stale_request")
        self.check_binding(latest, binding, current, claimed=True)
        if binding["issued"]:
            before = {**current, "status": "pending", "revision": binding["request_revision"]}
            self.bound_plan(before, binding)

    def input_plan(self, record, key, answer, *, form=False):
        binding = record["inputs"].get(key)
        if (not binding or binding.get("consumed") is not False or binding.get("superseded")
                or type(binding.get("issued")) is not bool or not binding.get("request_id")):
            raise BridgeError("No live elicitation matches this response", code="stale_request")
        request = self.store.get("requests", binding["request_id"])
        self.check_binding(record, binding, request)
        scoped = record["tool_name"] in TASK_TOOLS and request["params"].get("turnId") is None
        if (not isinstance(answer, dict) or answer.get("action") not in ("accept", "decline", "cancel")
                or set(answer) != ({"action", "content"} if answer["action"] == "accept" else {"action"})
                or answer["action"] == "accept" and not isinstance(answer["content"], dict)):
            raise BridgeError("Malformed MCP input response", code="invalid_arguments")
        if binding["issued"] and (type(binding.get("deny_only")) is not bool
                or not _valid_deadline(binding.get("expires_at"))
                or time.time() >= binding["expires_at"]):
            raise BridgeError("MCP elicitation expired; request a fresh human form", code="stale_request")
        if answer["action"] != "accept":
            response, human = None, False  # Dismissal never answers Codex.
        else:
            content, kind = answer.get("content"), request["kind"]
            if kind == "parent_question":
                raise BridgeError("Parent questions are answered through codex_respond", code="invalid_response")
            # External forms and native questions may themselves ask for a
            # field called "decision". Their answers are never bridge denials.
            controls = (kind in ("command_approval", "file_approval", "permissions")
                        or kind == "elicitation" and (not binding["issued"] or binding["deny_only"]))
            denial = controls and set(content) == {"decision"} and content["decision"] in ("decline", "cancel")
            if denial:
                decision = content["decision"]
                response = ({"permissions": {}, "scope": "turn"} if kind == "permissions" else
                    {"action": decision, "content": None} if kind == "elicitation" else {"decision": decision})
                if binding["issued"]:
                    self.bound_plan(request, binding)
                human = form and binding["issued"]
                if binding.get("review_mode") == "prompt" and not human:
                    raise BridgeError("The issued human form expired or changed", code="stale_request")
            else:
                if scoped:
                    raise BridgeError("Thread-scoped elicitation needs ordinary human review.", code="human_review_required")
                if not binding.get("issued"):
                    if not form:
                        raise BridgeError("Positive MCP input requires this request's issued human form", code="human_review_required")
                    raise BridgeError("No issued elicitation matches this response", code="stale_request")
                if not form or binding.get("deny_only"):
                    raise BridgeError("Positive MCP input requires this request's issued human form", code="human_review_required")
                plan, convert = self.bound_plan(request, binding)
                forms.validate_content(content, plan["requestedSchema"])
                response, human = convert(content), True
            if kind == "file_approval" and not self.service.is_denial(kind, response):
                self.service.validate_proposal(request, binding["proposal_hash"])
            if record["tool_name"] in TASK_TOOLS:
                # Enforce native choices and policy for the whole batch
                # before even its first form is consumed.
                result = self.service.validate_response(request, self.service.raw_requests[request["id"]], response)
                authority.decision_source(self.service, request, result, human=human,
                                          review_source="host_elicitation" if human else None)
        return request, response, human

    def outstanding(self, record, responses):
        if record["tool_name"] not in TASK_TOOLS:
            return responses  # Inline review always requires its one exact key.
        # Only deadlines already passed at receipt make a form obsolete.
        # Expiry during delivery is a live-input failure, not a silent skip.
        received, live, expired = time.time(), {}, False
        for key, answer in responses.items():
            binding = record["inputs"].get(key)
            if binding is None:
                if (isinstance(answer, dict) and answer.get("action") == "accept"
                        and not (isinstance(key, str) and re.fullmatch("[a-f0-9]{32}", key))):
                    raise BridgeError("Malformed MCP elicitation key", code="stale_request")
                continue
            if record["state"] in FINAL or binding.get("consumed") is True or binding.get("superseded") is True:
                continue
            if binding.get("request_id") and self.store.get("requests", binding["request_id"])["status"] in (
                    "answered", "expired", "resolved"):
                continue
            if (binding.get("issued") is True and binding.get("consumed") is False
                    and _valid_deadline(binding.get("expires_at")) and received >= binding["expires_at"]):
                expired = True
                continue
            live[key] = answer
        if not live and (expired or any(isinstance(a, dict) and a.get("action") == "accept" for a in responses.values())):
            raise BridgeError("No issued elicitation remains outstanding. Refresh tasks/get", code="stale_request")
        return live

    def consume_input(self, record, key):
        # Completing the one-shot form means only that it was consumed.
        # Delivery is recorded separately by approvals, under the request ID.
        # No write to expiring form state may follow a confirmed delivery.
        changes = {"inputs": {**record["inputs"], key: {**record["inputs"][key], "consumed": True}}}
        if record["tool_name"] == REVIEW_OPERATION:
            changes["state"] = "completed"
        return update_execution(self.store, record["id"], changes, expected=record["revision"])

    async def apply_inputs(self, record, responses, *, form=False):
        if not isinstance(responses, dict) or len(responses) > INPUT_LIMIT:
            raise BridgeError("tasks/update requires at most 32 inputResponses", code="invalid_arguments")
        responses = self.outstanding(record, responses)
        # Reject an invalid batch before consuming a form or sending any answer.
        for key, answer in responses.items():
            self.input_plan(record, key, answer, form=form)
        results, attempted = [], False
        def guard(current):
            nonlocal attempted
            self.check_write(record, key, current)
            attempted = True

        try:
            for key, answer in responses.items():
                latest = self.input_record(record)
                request, response, human = self.input_plan(latest, key, answer, form=form)
                record = self.consume_input(latest, key)
                if response is not None:
                    results.append(await dispatch(self.service, "codex_respond", {"pending_request_id": request["id"], "response": response,
                        **({"review_source": "host_elicitation"} if human else {}),
                        **({"proposal_hash": request["proposal_hash"]} if request["kind"] == "file_approval" and request.get("proposal_hash") else {})},
                        human=human, guard=guard))
        except Exception as exc:
            if not isinstance(exc, BridgeError):
                exc = BridgeError.from_dict(error_envelope(exc)["error"])
            if attempted or exc.uncertain:
                exc.uncertain, exc.retryable = True, False
                exc.ids.setdefault("task_id", record["bridge_task_id"])
                exc.next_steps = ["Inspect codex_requests and codex_events before retrying. Earlier input responses may already have been sent.", *exc.next_steps]
                if record["tool_name"] in TASK_TOOLS:
                    exc.ids["mcp_task_id"] = record["id"]
                    exc.next_steps.insert(0, "Use tasks/get for outstanding inputs. Do not resend the batch.")
            raise exc
        return results

    async def update(self, execution_id, responses, *, form=False):
        await self.apply_inputs(self.task_record(execution_id), responses, form=form)
        return {"resultType": "complete"}

    @staticmethod
    def _interrupt_args(record, attempt):
        # Attempt zero is the original key, including for pre-upgrade handles.
        key = "mcp-cancel-" + record["id"] + (f"-{attempt}" if attempt else "")
        return {"task_id": record["bridge_task_id"], "expected_turn_id": record["turn_id"], "request_id": key}

    def _cancel_receipt(self, args):
        key = args["request_id"]
        running = self.service.operation_tasks.get(key)
        if running and not running.done():
            return "replay"
        row = self.store.db.execute("""SELECT 'expired' state, fingerprint, task_id, NULL result FROM operation_tombstones WHERE id=?
            UNION ALL SELECT state,fingerprint,task_id,result FROM operations WHERE id=?
            UNION ALL SELECT 'orphaned',NULL,NULL,NULL FROM operation_details WHERE id=? LIMIT 1""", (key, key, key)).fetchone()
        if not row:
            return "missing"
        if row["state"] == "orphaned":
            raise BridgeError("Stored MCP cancellation receipt is missing", code="state_invalid")
        if (row["state"] != "done" or row["task_id"] != args["task_id"]
                or row["fingerprint"] != self.service.operation_fingerprint("codex_interrupt", args)):
            return "replay"  # Service.operation owns joins, conflicts, tombstones and uncertain outcomes.
        try:
            result = json.loads(row["result"])
            if result.get("operation_refused") is True:
                return "replay"  # Native refusal is final even after the original turn reconnects.
            if result.get("operation_rejected") is not True:
                if result.get("id") != args["task_id"]:
                    raise ValueError
                return "replay"
            error = result["error_data"]
            # For interrupts, only the service's durable pre-write rejection
            # qualifies. A native error reply can itself have uncertain=False.
            # Account changes can revoke the same turn before the writer
            # runs. A new attempt requires fresh authority for that turn.
            if error["uncertain"] is False and (error["code"] in ("state_conflict", "stale_turn", "scope_unverified") or (
                    error["code"] in ("transport_unavailable", "native_timeout") and error["retryable"] is True)):
                return "unsent"
            return "replay"
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise BridgeError("Stored MCP cancellation receipt is invalid", code="state_invalid") from exc

    def _check_cancel_binding(self, record):
        # Revalidate under the native writer lock, including recourse to the
        # original operation receipt for handles created before this upgrade.
        current = self.task_record(record["id"])
        if (current["cancel_requested"] or current["state"] in FINAL
                or any(current[k] != record[k] for k in ("operation_id", "tool_name", "bridge_task_id", "thread_id", "turn_id", "generation"))):
            raise BridgeError("Stored MCP cancellation binding is invalid", code="state_invalid")

    def _live_cancel_target(self, record):
        task = self.store.child_parent(record["bridge_task_id"])
        turn = self.service.lifecycle.turn(task["id"], record["turn_id"])
        return bool(self.service.trust.verified(task) and task.get("thread_id") == record["thread_id"]
                    and task.get("turn_id") == record["turn_id"] and task.get("turn_status") == "inProgress"
                    and task["status"] in ("running", "waiting", "interrupting")
                    and turn and turn["thread_id"] == record["thread_id"] and turn["status"] == "inProgress")

    def _cancel_attempt(self, record, base):
        # The first rejection's private outcome is retained with its task.
        # Keep the public receipt and the closed v0.3.0 handle layout intact.
        row = self.store.db.execute("SELECT data FROM operation_details WHERE id=? AND name='codex_interrupt' AND task_id=?",
            (base, record["bridge_task_id"])).fetchone()
        try:
            details = json.loads(row[0])
            outcome = details["operation_outcome"]
            attempt = outcome.get("cancel_attempt", 0)
            if (outcome["acknowledgement"] != "rejected" or type(attempt) is not int or not 0 <= attempt < 2**53
                    or details["arguments"]["expected_turn_id"] != record["turn_id"]):
                raise ValueError
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise BridgeError("Stored MCP cancellation attempt is invalid", code="state_invalid") from exc
        return row[0], details, attempt

    def _cancel_args(self, record):
        args = self._interrupt_args(record, 0)
        receipt = self._cancel_receipt(args)
        if receipt != "unsent":
            if receipt == "missing":
                self._check_cancel_binding(record)
            return args

        base = args["request_id"]
        raw, details, attempt = self._cancel_attempt(record, base)
        if attempt:
            args = self._interrupt_args(record, attempt)
            receipt = self._cancel_receipt(args)
            if receipt == "replay":
                return args
        self._check_cancel_binding(record)
        if receipt == "missing":
            # A caller reserved this attempt and may still be waiting for
            # admission. A second caller must dispatch the same key.
            previous = self._interrupt_args(record, attempt - 1)
            if self._cancel_receipt(previous) != "unsent":
                raise BridgeError("MCP cancellation attempt has no prior refusal", code="state_invalid")
            return args if self._live_cancel_target(record) else previous
        if not self._live_cancel_target(record):
            return args
        # Reserve only on this explicit call, before yielding to dispatch.
        details["operation_outcome"]["cancel_attempt"] = attempt + 1
        with self.store.transaction():
            if not self.store.db.execute("UPDATE operation_details SET data=? WHERE id=? AND data=?",
                    (json.dumps(details), base, raw)).rowcount:
                raise BridgeError("MCP cancellation attempt changed. Poll again", code="state_conflict")
        return self._interrupt_args(record, attempt + 1)

    async def cancel(self, execution_id):
        record = self.task_record(execution_id)
        if type(record.get("cancel_requested")) is not bool or not all(isinstance(record.get(k), str) and record[k]
                for k in ("operation_id", "bridge_task_id", "thread_id", "turn_id")):
            raise BridgeError("Stored MCP cancellation binding is invalid", code="state_invalid")
        record = self.refresh(record)
        if record["state"] not in FINAL:
            args = self._cancel_args(record)
            checkpoint = self.service.trust.snapshot()

            def guard():
                self._check_cancel_binding(record)
                original = self._interrupt_args(record, 0)
                if args == original:
                    return
                self.service.trust.check(checkpoint, record["thread_id"])
                if not self._live_cancel_target(record):
                    raise BridgeError("Resume the original active turn before retrying cancellation", code="scope_unverified")
                _, _, attempt = self._cancel_attempt(record, original["request_id"])
                if (not attempt or args != self._interrupt_args(record, attempt)
                        or self._cancel_receipt(original) != "unsent"
                        or attempt > 1 and self._cancel_receipt(self._interrupt_args(record, attempt - 1)) != "unsent"):
                    raise BridgeError("MCP cancellation retry lost its pre-write rejection", code="state_invalid")

            await dispatch(self.service, "codex_interrupt", args, guard=guard)
            latest = self.task_record(execution_id)
            if latest["state"] not in FINAL and not latest["cancel_requested"]:
                update_execution(self.store, execution_id, {"cancel_requested": True}, expected=latest["revision"])
        return {"resultType": "complete"}

    async def review_begin(self, request_id, *, form=False, mode="prompt"):
        if mode != "prompt":
            raise BridgeError("Review requires explicit prompt intent", code="invalid_arguments")
        request = self.service.review_request(request_id)
        if form:
            record = {"id": uuid.uuid4().hex, "state": "input_required", "tool_name": REVIEW_OPERATION,
                "operation_id": uuid.uuid4().hex, "bridge_task_id": request["task_id"], "thread_id": request["params"].get("threadId"),
                "turn_id": request["params"].get("turnId"), "generation": request["generation"], "cancel_requested": False,
                "expires_at": time.time() + REVIEW_AGE_SECONDS, "inputs": {}}
            for deny_only in (False, True):
                issued, bindings, _, _ = self.prepare_inputs(record, [(request, None)], True, deny_only=deny_only)
                if not issued:
                    break
                reply = {"resultType": "input_required", "requestState": record["id"], "inputRequests": issued}
                if encoded_size(reply) <= RESULT_BUDGET - 2048:
                    # Preserve the human prompt intent on this exact issuance.
                    for binding in bindings.values():
                        binding.update(review_mode=mode, expires_at=record["expires_at"])
                    update_execution(self.store, record["id"], {**record, "inputs": bindings})
                    return reply
        pending = pending_review(self.service.public_request(request))
        if form and request["kind"] not in forms.KINDS:
            pending["next_step"] = "Use codex_respond for parent questions; otherwise use the local review command"
        return {"resultType": "complete", **tool_result(result_envelope(pending, pending_request_id=request_id,
            request_id_kind="pending_request"), structured=True)}

    def review_record(self, request_state):
        try:
            return read_execution(self.store, request_state)
        except BridgeError as exc:
            if exc.code == "not_found":
                raise BridgeError("Review state expired or unknown. Refresh pending requests before asking again.",
                                  code="stale_request") from exc
            raise

    async def review_answer(self, request_state, request_id, responses, *, form=False, mode="prompt"):
        record = self.review_record(request_state)
        if (record.get("tool_name") != REVIEW_OPERATION or record["state"] != "input_required"
                or len(record["inputs"]) != 1):
            raise BridgeError("No active human review matches this state", code="stale_request")
        binding, = record["inputs"].values()
        if (binding.get("issued") is not True or binding.get("request_id") != request_id
                or binding.get("generation") != record["generation"] or binding.get("turn_id") != record["turn_id"]):
            raise BridgeError("Review state belongs to a different request", code="stale_request")
        if not isinstance(responses, dict) or set(responses) != set(record["inputs"]):
            raise BridgeError("Review response does not match the issued elicitation", code="stale_request")
        # A binding without explicit prompt intent is permanently stale.
        # Do not change the pending proposal or reinterpret a prior answer.
        if binding.get("review_mode") != "prompt" or mode != "prompt":
            raise BridgeError("This form has expired. Request a fresh human review.", code="stale_request",
                              next_steps=["Read codex_requests, then use codex_prompt_human for a fresh review"])
        if not form:
            raise BridgeError("Prompt responses require form elicitation on this request", code="human_review_required",
                next_steps=["Restore form support, run server.py review REQUEST_ID locally, or deny with codex_respond"])
        results = await self.apply_inputs(record, responses, form=form)
        result = results[0] if results else {"status": "pending", "request_id": request_id,
            "next_step": "Review was declined, dismissed, or unavailable; no Codex decision was sent"}
        return {"resultType": "complete", **tool_result(result_envelope(result, pending_request_id=request_id, request_id_kind="pending_request"), structured=True)}
