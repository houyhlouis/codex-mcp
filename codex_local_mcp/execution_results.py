"""Read a Tasks tool result from the immutable evidence for its acknowledged turn."""

import json
import sqlite3

from . import decisions
from .evidence import canonical, preview
from .security import BridgeError, redact

ARTIFACT_LIMIT = 32
ERROR_BYTES = 4096


def _invalid():
    return BridgeError("Stored MCP execution and its native result disagree", code="state_invalid")


def acknowledged_turn(store, name, operation_id):
    """The native ACK can precede a queued follow-up and the operation's public snapshot."""
    row = store.db.execute("SELECT task_id,name,data FROM operation_details WHERE id=?", (operation_id,)).fetchone()
    if row is None:
        return None  # Older receipts have only the public acknowledgement.
    try:
        details = json.loads(row["data"])
        if row["name"] != name or not isinstance(details, dict):
            raise _invalid()
        if "acknowledged_turn" not in details:
            return None  # Compaction may have only an empty start reply.
        turn = details["acknowledged_turn"]
        if (not isinstance(turn, dict) or row["task_id"] not in (None, turn.get("task_id"))
                or not all(isinstance(turn.get(k), str) and turn[k] for k in ("task_id", "thread_id", "turn_id"))):
            raise _invalid()
        return turn
    except (TypeError, ValueError, AttributeError, RecursionError) as exc:
        raise _invalid() from exc


def check_receipt(store, record):
    """Reject old handles that accidentally captured a different turn's task projection."""
    task, thread, turn = record["bridge_task_id"], record["thread_id"], record["turn_id"]
    ack = acknowledged_turn(store, record["tool_name"], record["operation_id"])
    if ack and (ack["task_id"], ack["thread_id"], ack["turn_id"]) != (task, thread, turn):
        raise _invalid()
    row = store.db.execute("""SELECT task_id,state,CASE WHEN json_valid(result)
        THEN json_extract(result,'$.id','$.thread_id','$.turn_id') END AS identity
        FROM operations WHERE id=?""", (record["operation_id"],)).fetchone()
    if row is None:
        # An interrupted turn carries no result and permits neither inputs nor
        # another write. Preserve its cancellation even without the old receipt.
        if store.db.execute("""SELECT 1 FROM turns WHERE task_id=? AND thread_id=?
                             AND turn_id=? AND status='interrupted'""", (task, thread, turn)).fetchone():
            return
        raise BridgeError("MCP task result is no longer retained. Inspect the bound native history",
                          code="not_found", ids={"mcp_task_id": record["id"]})
    if row["state"] != "done" or row["task_id"] not in (None, task) or not row["identity"]:
        raise _invalid()
    try:
        owner, native_thread, projected_turn = json.loads(row["identity"])
    except (TypeError, ValueError, RecursionError) as exc:
        raise _invalid() from exc
    if owner != task or native_thread != thread or (not ack and projected_turn != turn):
        raise _invalid()


def _snapshot(store, identity, status):
    # Active handles protect their entire turn from pruning. The first terminal
    # revision is therefore a stable pin even when later observations add new
    # revisions. Extract only the projection, never all command output or files.
    task, turn = identity["task_id"], identity["turn_id"]
    if store.db.execute("SELECT 1 FROM result_expirations WHERE task_id=? AND turn_id=?", (task, turn)).fetchone():
        raise BridgeError("Turn result expired under the operator retention policy", code="result_expired", ids=identity)
    row = store.db.execute("""SELECT id,revision,
            json_extract(data,'$.task_id','$.thread_id','$.turn_id','$.status',
                         '$.evidence_completeness','$.terminal_preview','$.agent_claims[#-1]') AS projection,
            json_array_length(data,'$.artifacts') AS artifact_count
        FROM turn_results WHERE task_id=? AND turn_id=? AND json_extract(data,'$.status') IS NOT 'inProgress'
        ORDER BY revision LIMIT 1""", (task, turn)).fetchone()
    if not row:
        # Older bridges sometimes observed completion after a newer turn
        # started. Capture only this turn's retained evidence, once.
        with store.transaction():
            value = store.evidence.capture(task, turn, hydrate=True)
        if value["status"] != status or any(value.get(k) != v for k, v in identity.items()):
            raise _invalid()
        return value
    owner, thread, native_turn, observed, completeness, summary, claim = json.loads(row["projection"])
    if (owner, thread, native_turn, observed) != (task, identity["thread_id"], turn, status):
        raise _invalid()
    artifacts = [json.loads(r[0]) for r in store.db.execute("""SELECT item.value FROM turn_results r,
        json_each(r.data,'$.artifacts') item WHERE r.id=? LIMIT ?""", (row["id"], ARTIFACT_LIMIT))]
    return {"result_id": row["id"], "revision": row["revision"], "evidence_completeness": completeness,
            "terminal_preview": summary, "agent_claims": [claim] if claim else [],
            "artifact_count": row["artifact_count"], "artifacts": artifacts}


def _output(store, identity, snapshot):
    last = snapshot["agent_claims"][-1] if snapshot["agent_claims"] else {}
    if last and any(last["source"].get(k) != v for k, v in identity.items()):
        raise _invalid()
    item = last.get("reported", {})
    summary = snapshot.get("terminal_preview")
    if summary is not None:
        if type(summary["summary_truncated"]) is not bool:
            raise _invalid()
        result = preview(summary["summary"])
        result["summary_truncated"] |= summary["summary_truncated"]
        if summary.get("artifact_id"):
            result["summary_artifact_id"] = summary["artifact_id"]
        return result
    artifact_id = None
    if item.get("artifact_id") and item.get("encoding") == "json":
        # Legacy large messages have no preview. Verify the captured bytes
        # against their original source instead of reading the live task.
        row = store.db.execute("""SELECT id,task_id,turn_id,kind,sha256,size_bytes,redaction_count,source_locator,source_seq
            FROM artifacts WHERE id=? AND task_id=? AND turn_id=?
            AND kind='captured' AND sha256=?""", (item["artifact_id"], identity["task_id"],
            identity["turn_id"], item["sha256"])).fetchone()
        if not row:
            raise _invalid()
        artifact_id = item["artifact_id"]
        item = json.loads(store.evidence._captured_bytes(row))
    result = preview(item.get("text", ""))
    result["summary_truncated"] |= bool(item.get("text_truncated") or item.get("content_omitted"))
    if result["summary_truncated"] and artifact_id and not item.get("text_truncated"):
        result["summary_artifact_id"] = artifact_id
    return result


def _native_error(raw):
    error = redact(json.loads(raw)) if raw else None
    if len(canonical(error)) <= ERROR_BYTES:
        return error
    text = error.get("message") if isinstance(error, dict) else error
    return {"message": preview(text if isinstance(text, str) else "Native failure", ERROR_BYTES - 64)["summary"],
            "truncated": True}


def _delegation(store, record):
    # Guidance expiry is evaluated at read time, but only for the contract
    # attached to this operation. A task can have several unrelated contracts.
    row = store.db.execute("""SELECT json_extract(result,'$.delegation_contract',
        '$.delegation_contract_summary','$.delegation_contracts') FROM operations WHERE id=?""",
        (record["operation_id"],)).fetchone()
    contract, summary, entries = json.loads(row[0])

    def bound(value):
        scope = value.get("scope") or {}
        return (scope.get("operation_id") == record["operation_id"] and scope.get("task_id") == record["bridge_task_id"]
                and scope.get("thread_id") == record["thread_id"] and scope.get("turn_id") in (None, record["turn_id"])
                and (value.get("delivery") or {}).get("turn_id") in (None, record["turn_id"]))

    if not contract or not bound(contract):
        return {}
    result = {"delegation_contract": contract, "delegation_contracts": [e for e in entries or [] if bound(e)]}
    if summary and bound(summary):
        result["delegation_contract_summary"] = summary
    return decisions.task_view(result)


def terminal_projection(store, record):
    identity = {"task_id": record["bridge_task_id"], "thread_id": record["thread_id"], "turn_id": record["turn_id"]}
    turn = store.db.execute("SELECT thread_id,status,error FROM turns WHERE task_id=? AND turn_id=?",
                            (identity["task_id"], identity["turn_id"])).fetchone()
    # Early durable handles may omit native_status. The immutable turn row
    # distinguishes a completed success from a completed tool error.
    if (not turn or turn["thread_id"] != identity["thread_id"] or turn["status"] not in ("completed", "failed")
            or record.get("native_status", turn["status"]) != turn["status"]):
        raise _invalid()
    status = turn["status"]
    try:
        snapshot = _snapshot(store, identity, status)
        evidence = snapshot["evidence_completeness"]
        artifacts = []
        for ref in snapshot["artifacts"][:ARTIFACT_LIMIT]:
            if (any(ref["source"].get(k) != v for k, v in identity.items())
                    or any(k in ref and ref[k] != v for k, v in identity.items())):
                raise _invalid()
            artifacts.append({k: ref[k] for k in ("artifact_id", "kind", "sha256", "size_bytes")})
        count = snapshot.get("artifact_count", len(snapshot["artifacts"]))
        result = {"id": identity["task_id"], "thread_id": identity["thread_id"], "turn_id": identity["turn_id"],
                  "status": status, "turn_status": status, "native_execution": {**identity, "status": status},
                  **_output(store, identity, snapshot), "evidence_complete": evidence["complete"],
                  "evidence_gaps": evidence["gaps"], "result_id": snapshot["result_id"],
                  "result_revision": snapshot["revision"], "artifacts": artifacts, "artifact_count": count,
                  "artifacts_truncated": count > len(artifacts)}
        if status == "failed":
            result["native_error"] = _native_error(turn["error"])
        if record["tool_name"] == "codex_delegate":
            result.update(_delegation(store, record))
        if result["summary_truncated"] and not result.get("summary_artifact_id"):
            result["evidence_complete"] = False
            result["evidence_gaps"] = list(dict.fromkeys([*result["evidence_gaps"], "summary_unavailable"]))
        if result.get("summary_artifact_id") or result["artifacts_truncated"]:
            result["next_steps"] = [{"tool": "codex_get", "arguments": {"task_id": identity["task_id"],
                "turn_id": identity["turn_id"], "view": "result", "result_id": result["result_id"]}}]
        return redact(result)
    except (TypeError, ValueError, KeyError, AttributeError, RecursionError, sqlite3.OperationalError) as exc:
        raise _invalid() from exc
