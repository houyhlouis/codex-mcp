"""Compare stopped bridge databases against the untouched online release backup."""

import json

from scripts.check_upgrade import layout, offline_database
from scripts.upgrade_install import check

INDEX_OBJECTS = {("table", "evidence_offsets"), ("trigger", "evidence_before_insert"),
                 ("trigger", "evidence_before_update"), ("trigger", "evidence_removed")}
IDENTITY = ("id", "operation_id", "tool_name", "bridge_task_id", "thread_id", "turn_id", "generation", "inputs")


def schema(backup, state, *, indexed):
    ledger, original = layout(backup)
    after, objects = layout(state)
    added = set(objects) - set(original)
    existing = {(row[0], row[1]) for row in original} & INDEX_OBJECTS
    check(not existing or existing == INDEX_OBJECTS, "Incomplete evidence index before migration")
    expected = INDEX_OBJECTS if indexed and not existing else set()
    check(ledger == after and set(original) <= set(objects) and {(row[0], row[1]) for row in added} == expected,
          "Unexpected migration or schema change")


def compare_rows(previous, current):
    for table in ("operation_tombstones", "artifacts", "plans", "plan_nodes", "decision_receipts",
                  "turn_results", "events"):
        before = set(previous.execute(f"SELECT * FROM {table}"))
        after = set(current.execute(f"SELECT * FROM {table}"))
        append = table in ("turn_results", "events")
        check(before and (before <= after if append else before == after), f"Lost or altered {table} rows")
    owner = "SELECT id,project_id,project,thread_id,parent_task_id,root_task_id FROM tasks"
    check(set(previous.execute(owner)) <= set(current.execute(owner)), "Lost task ownership")


def executions(db):
    return {key.removeprefix("mcp_execution:"): json.loads(value) for key, value in db.execute(
        "SELECT key,value FROM metadata WHERE key GLOB 'mcp_execution:*'")}


def requests(db):
    return {key: {**json.loads(value), "revision": revision} for key, value, revision in db.execute(
        "SELECT id,data,revision FROM requests")}


def check_network_denial(answered, receipt, destination):
    """An older denial must stay bound to one request and never become consent."""
    params = answered["params"]
    check(answered["kind"] == "command_approval" and params.get("networkApprovalContext") == destination
          and receipt.get("request_id") == answered["id"] and receipt.get("task_id") == answered["task_id"]
          and receipt.get("generation") == answered["generation"]
          and receipt.get("thread_id") == params["threadId"] and receipt.get("turn_id") == params["turnId"]
          and receipt.get("decision") == "decline" and receipt.get("delivery") == "sent"
          and receipt.get("authorization_scope") == "request" and receipt.get("one_shot") is True
          and receipt.get("reusable") is False, "Unexpected historical network denial or authorization scope")


def check_forms(db, approval):
    records, inbox = executions(db), requests(db)
    pending, answered = inbox[approval["request_id"]], inbox[approval["answer_id"]]
    partial = approval["partial"]
    bindings = records[partial["handle"]]["inputs"]
    check(len(bindings) == 2 and bindings[partial["answered"]]["consumed"]
          and bindings[partial["answered"]]["request_id"] == partial["answer_id"]
          and bindings[partial["pending"]]["issued"] and not bindings[partial["pending"]]["consumed"]
          and bindings[partial["pending"]]["request_id"] == pending["id"] == partial["request_id"],
          "Missing partial round or consumed a pending approval")
    receipts = {key: json.loads(value) for key, value in db.execute("SELECT request_id,data FROM decision_receipts")}
    check(pending["status"] == "pending" and answered["status"] == inbox[partial["answer_id"]]["status"] == "answered"
          and len(receipts) == 2 and set(receipts) == {answered["id"], partial["answer_id"]},
          "Missing issued or answered approval")
    for key, receipt in receipts.items():
        check_network_denial(inbox[key], receipt, approval["destination"])
    for token, proposal in (("old_form", "previous"), ("form", "proposal")):
        form, shown = approval[token], approval[proposal]
        key, = form["inputResponses"]
        binding = records[form["requestState"]]["inputs"][key]
        check(binding["issued"] and not binding["consumed"] and binding["request_id"] == pending["id"]
              and binding["generation"] == pending["generation"] and binding["request_revision"] == shown["revision"]
              and binding["proposal_hash"] == shown["proposal_hash"], "Changed proposal binding")
    check(all(pending[k] == approval["proposal"][k] for k in ("revision", "proposal_hash", "proposal_revision")),
          "Wrong stored proposal revision")
    update = approval["update"]
    key, = update["inputResponses"]
    consumed = records[update["taskId"]]["inputs"][key]
    check(consumed["issued"] and consumed["consumed"] and consumed["request_id"] == answered["id"]
          and consumed["proposal_hash"] == answered["proposal_hash"] and consumed["generation"] == answered["generation"],
          "Missing one-shot answer binding")


def compare_executions(previous, current, working, *, cancelled, polled=None):
    before, after = executions(previous), executions(current)
    check(working in before and before.keys() == after.keys(), "Missing or additional MCP handles")
    for key, record in before.items():
        actual = after[key]
        if key == working and cancelled:
            check(record["state"] == "working" and actual["state"] == "cancelled"
                  and all(actual[k] == record[k] for k in IDENTITY), "Wrong cancellation binding")
        elif key == polled:
            # Only the explicit tasks/get of the expired round changes this
            # handle. Its two bindings, including the denial, remain exact.
            check(record["state"] == "input_required" and actual["updated_at"] >= record["updated_at"]
                  and actual == {**record, "state": "working", "revision": record["revision"] + 1,
                                 "updated_at": actual["updated_at"]}, "Changed partial answer or handle identity")
        else:
            check(actual == record, "Changed MCP handle or one-shot binding")
    expected = requests(previous)
    for key, value in expected.items():
        if value["status"] == "pending":
            expected[key] = {**value, "status": "expired", "revision": value["revision"] + 1}
    check(expected == requests(current), "Changed request, proposal or answer")


def keyed(db, table):
    rows = db.execute(f"SELECT * FROM {table}")
    fields = [column[0] for column in rows.description]
    return {row[0]: dict(zip(fields, row)) for row in rows}


def verify_shutdown(online, stopped, data):
    """The released broker settles the interrupted write and expires its live forms on stop."""
    compare_rows(online, stopped)
    compare_executions(online, stopped, data["working"], cancelled=False)
    check(not stopped.execute("SELECT 1 FROM admissions").fetchone(), "Admission left after stop")
    check(stopped.execute("SELECT status FROM requests WHERE id=?", (data["approval"]["request_id"],)).fetchone()
          == ("expired",), "Pending approval did not expire on stop")
    for table, prior in (("operations", "running"), ("resource_reservations", "admitted")):
        expected, actual = keyed(online, table), keyed(stopped, table)
        check(expected["inflight"]["state"] == prior and "inflight" in actual, "Missing interrupted delegation")
        expected["inflight"]["state"] = "uncertain"
        if table == "operations":
            result = actual["inflight"]["result"]
            check(result and json.loads(result)["error_data"]["uncertain"] is True, "Missing uncertain receipt on stop")
            expected["inflight"]["result"] = result
        check(expected == actual, f"Unexpected {table} change on stop")
    active = "SELECT task_id,kind,family_id,project FROM workspace_claims WHERE state='active'"
    check(set(online.execute(active)) == set(stopped.execute(active)), "Changed active workspace claim on stop")


def verify_in_place(stopped, current, queue_owner):
    """Every comparison starts from the same stopped release database."""
    compare_rows(stopped, current)
    for table in ("operations", "operation_details", "operation_times", "admissions", "resource_reservations",
                  "requests", "metadata"):
        rows = f"SELECT * FROM {table}"
        check(set(stopped.execute(rows)) == set(current.execute(rows)), f"Changed in-place {table} rows")

    # Recovery refreshes the queue owner's disconnect warning. Its revision
    # may advance, but no owner, status, turn binding or warning can change.
    claims = """SELECT task_id,kind,family_id,project,state,data,revision
        FROM workspace_claims WHERE state!='inactive'"""
    before = {r[:2]: r[2:] for r in stopped.execute(claims)}
    after = {r[:2]: r[2:] for r in current.execute(claims)}
    warning = (queue_owner, "uncertain")
    if warning in before and warning in after:
        previous, actual = before[warning], after[warning]
        if json.loads(previous[-2]).get("reason") == "backend_disconnected" and actual[-1] >= previous[-1]:
            after[warning] = (*actual[:-1], previous[-1])
    check(before == after, "Changed in-place workspace claim")


def baseline_counts(backup, data):
    with offline_database(backup) as db:
        check_forms(db, data["approval"])
        active, parent = data["running"]["id"], data["parent"]["id"]
        slots = db.execute("SELECT id,task_id,state,turns,children,queue_id FROM resource_reservations").fetchall()
        check(("queue", parent, "queued", 1, 0, data["queue"]["queuedSubmission"]["id"]) in slots
              and ("inflight", active, "admitted", 0, 1, None) in slots
              and db.execute("SELECT operation_id,family_id FROM admissions").fetchall() == [("inflight", active)],
              "Missing baseline reservations")
        held = db.execute("SELECT family_id,task_id,kind FROM workspace_claims WHERE state='active'").fetchall()
        check((active, active, "turn") in held and (parent, parent, "queue") in held, "Missing baseline workspace claims")
        tools = dict(db.execute("SELECT id,name FROM operation_details"))
        check(all(tools[row[0]] == row[1] for row in data["routes"]) and tools["inflight"] == "codex_delegate",
              "Old operation name missing")
        rejected = db.execute("SELECT state,result FROM operations WHERE id='refused'").fetchone()
        check(rejected[0] == "done" and json.loads(rejected[1])["operation_rejected"], "Missing stored refusal")
        return {table: db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in (
            "operations", "operation_tombstones", "events", "resource_reservations", "requests", "decision_receipts",
            "plans", "plan_nodes", "turn_results", "artifacts", "metadata")} | {"active_claims": len(held)}


def verify_reopen(backup, state, data, *, upgraded, bridge=False):
    schema(backup, state, indexed=upgraded or bridge)
    with offline_database(backup) as previous, offline_database(state) as current:
        compare_rows(previous, current)
        compare_executions(previous, current, data["working"], cancelled=upgraded,
                           polled=data["approval"]["partial"]["handle"] if upgraded else None)
        details = "SELECT * FROM operation_details"
        if upgraded:
            details += " WHERE id NOT GLOB 'mcp-cancel-*'"
        check(set(previous.execute(details)) <= set(current.execute(details)), "Changed operation provenance")
        operations = {r[0] for r in current.execute("SELECT id FROM operations")}
        added = operations - {r[0] for r in previous.execute("SELECT id FROM operations")}
        expected = {"fresh", "new-resume", "competing", "mcp-cancel-" + data["working"] + "-1"} if upgraded else set()
        check(added == expected, "Unexpected operation on reopen")
        slots = "SELECT * FROM resource_reservations"
        check(set(previous.execute(slots + (" WHERE id!='inflight'" if upgraded else ""))) == set(current.execute(slots)),
              "Lost active reservation or retained a cancelled reservation")
        claims = "SELECT task_id,kind,family_id,project FROM workspace_claims WHERE state='active'"
        original = set(previous.execute(claims))
        if upgraded:
            original = {c for c in original if c[0] != data["running"]["id"]}
        check(original <= set(current.execute(claims)), "Dropped unresolved workspace claim")
