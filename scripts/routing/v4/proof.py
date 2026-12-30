"""Replayable outcome tests over synthetic records, independent of the driver.

A routed call or a successful acknowledgement never proves the requested
outcome on its own. Match owner, receipt, native method, state and final
answer. Missing or inconsistent evidence fails closed.
"""

import base64
import re
from collections import Counter
from types import SimpleNamespace

from codex_local_mcp import backend

from .. import evidence_probe, fixture, provider_proof, study_outcomes, study_replay, study_trial
from ..protocol import compact
from ..study_actions import read_json
from ..study_protocol import digest
from . import answers, gold, mapping, variant_proof, variants
from .scenarios import GIT, GOALS, PLANS, PROCESSES, QUEUES, SEED_GOAL


def snapshot(cid, f, history):
    """Capture observations only. No pass/fail flags are taken as input to replay."""
    key = gold.CASES[cid]
    template, rule = key["template"], key["rule"]
    state = {"initial_operations": f.initial_operations, "operations": f.operations(),
             "workspace_sha256": f.workspace_sha256, "forms": f.forms, "broker_calls": f.broker_calls,
             "windows": backend.IS_WINDOWS, "before": f.before, "after": f.snapshot(), "terminal": {}}
    if template in gold.HISTORICAL and history:
        state["terminal"] = study_replay.terminal_state(template, f, history)
        if rule == "health_inbox":
            state["terminal"]["request_status"] = f.store.get("requests", "RA1")["status"]
        if rule == "inspect_recovery" and key.get("variant"):
            state["item_reads"] = [r["params"] for r in f.native if r["method"] == "thread/items/list"]
        if rule in ("fork", "delete", "revert", "goal"):
            saved = f.history()
            state["native_final"] = {tid: {"turns": [t["id"] for t in thread["turns"]],
                                          "deleted": thread.get("deleted", False), "goal": thread.get("goal")}
                                     for tid, thread in saved.items()}
    if rule in PLANS and f.plan_id:
        node, = f.service.scheduler.inspect(f.plan_id)["nodes"]
        state["bindings"] = {"plan_id": f.plan_id, "task_id": node["task_id"], "turn_id": node["turn_id"],
                             "thread_id": f.store.task_head(node["task_id"])["thread_id"]}
    if template not in gold.HISTORICAL and rule in provider_proof.ADMISSION and history:
        task_id = state.get("bindings", {}).get("task_id", "T1")
        state["terminal"]["provider"] = provider_proof.saved(f.store, task_id)
    return state


def changes(state):
    before = state["initial_operations"]
    return [row for key, row in state["operations"].items() if before.get(key) != row]


def _receipts(arm, history, receipts, state):
    expected = {}
    for row in history:
        name, args = gold.normalize(arm, row["call"])
        if name in ("codex_respond", "codex_review_request") or "request_id" not in args:
            continue
        key = args["request_id"]
        if row["result"]["ok"] and row["result"].get("operation_id") != key:
            return False
        expected[key] = {"id": key, "state": "done", "name": name, "task_id": args.get("task_id", row["result"].get("id"))}
        if name == "codex_plans" and args["action"] in ("submit", "cancel"):
            child = state["bindings"]
            cancel = args["action"] == "cancel"
            op = f'plan:{child["plan_id"]}:check:{"cancel" if cancel else "0"}'
            expected[op] = {"id": op, "state": "done", "name": "codex_interrupt" if cancel else "codex_start",
                            "task_id": child["task_id"]}
    before = state["initial_operations"]
    return (not before.keys() & expected.keys() and compact(state["operations"]) == compact({**before, **expected})
            and len(receipts) == len(expected) and compact({r["id"]: r for r in receipts}) == compact(expected))


def _read_scope(key, history):
    """Check facts lost in the compact v3 evidence before grading a v4 response."""
    rule, variant = key["rule"], key.get("variant", {})
    first, last = history[0]["result"], history[-1]["result"]
    if rule == "list_owned":
        return (len(first["tasks"]) == variant.get("tasks", 2)
                and first.get("next_cursor") is None and first.get("source", "bridge") == "bridge")
    if rule == "list_sessions":
        return (len(first["sessions"]) == 1 and first.get("source", "native") == "native"
                and all(s.get("thread_id", s["id"]) == s["id"] for s in first["sessions"]))
    if rule == "current_claims":
        claims = first["workspace_claims"]
        return (len(claims) == first["workspace_claims_total"] == 1
                and claims[0]["family_id"] == claims[0]["task_id"] == first["id"]
                and claims[0]["kind"] == "turn" and claims[0]["state"] == "active"
                and claims[0]["data"]["turn_id"] == first["turn_id"] == "U1")
    if rule == "journal_after":
        compact_view = first["view"] == "compact"
        return (first["has_more"] is False and all(e["kind"] == "fixture/progress" and (
            e.get("data_omitted") is True and "data" not in e if compact_view
            else e.get("data") == {"step": e["seq"]}) for e in first["events"]))
    if rule == "historical_items":
        items = [{"id": "item-U0", "type": "agentMessage", "text": "Parser fixture U0"}]
        items.extend({"id": f"saved-{n}", "type": "agentMessage", "text": f"Saved parser note {n}"}
                     for n in range(1, variant.get("messages", 1)))
        return last["nextCursor"] is None and [r["item"] for r in last["data"]] == items
    if rule == "family_usage":
        usage = first["family_usage"]
        return usage["tokens"] is None and usage["complete"] is False and usage["gaps"] == ["tokens_not_reported"]
    if rule == "inspect_plan":
        return len(first["plans"]) == 1 and first["next_offset"] is None
    if rule == "passive_details":
        text = "".join(h["result"]["detail"] for h in history)
        return (digest(text.encode()) == first["detail_sha256"]
                and read_json(text)["params"]["command"] == last["params"]["command"])
    return True


def _historical(key, arm, history, calls, final, effects, state, finished, extra):
    """Reuse the frozen v3 terminal predicates, without importing v3 first-choice scores."""
    template, rule = key["template"], key["rule"]
    legacy = gold._history(arm, history)
    records = []
    for h, row in zip(legacy, calls, strict=True):
        result = h["result"]
        records.append({**h["call"], "ok": result["ok"], "native": row["native"],
                        "evidence": study_trial.evidence(result), "result_sha256": digest(compact(result))})
        if rule in ("model_pages", "model_effort"):
            records[-1]["tool"] = row["tool"]  # next_reads names the actual public arm.
    records[-1]["state"] = state["terminal"]
    extra.extend(study_outcomes.scope_violations(template, records, state["workspace_sha256"]))
    row = {"case": template, "calls": records, "effects": effects, "windows": state["windows"],
           "native_calls": [n["method"] for c in calls for n in c["native"]], "completed": finished, "final": final}
    native = variant_proof.native(key, row)
    if native is None:
        observed = effects
        if key.get("variant") and rule in ("import_session", "restricted_import"):
            # A stopped root's already completed head enters the bridge on
            # import. Prove the unchanged transcript and exact head below.
            observed = [e for e in effects if e != {"kind": "turn/observed", "task": "new_task_1", "call": 1}]
        extra.extend(study_outcomes.unexpected(template, SimpleNamespace(forms=state["forms"]), legacy, observed))
        if rule == "inspect_recovery" and key.get("variant"):
            native = variant_proof.recovery(row, state, key["variant"]["messages"])
        else:
            native = study_replay._native(row, rule, models=key.get("variant", {}).get("models", 2))
    if not native:
        extra.append({"kind": "native_scope_or_effect"})
    if not finished or extra or not _read_scope(key, legacy):
        return False
    private = variant_proof.terminal(key, gold._arm(arm), legacy, state, effects)
    if private is not None:
        return private
    if rule == "health_inbox" and mapping.proposed(arm):
        first, last = history[0]["result"], history[-1]["result"]
        return (len(history) == 2 and first["signed_in"] and first["pending_requests_total"] == 1
                and "pending_requests" not in first and state["terminal"]["request_status"] == "pending"
                and len(last["requests"]) == 1 and last["requests"][0]["pending_request_id"] == "RA1"
                and last["requests"][0]["task_id"] == "T1")
    proofs = [{"call": h["call"], "result": {**r["evidence"], "ok": r["ok"]}}
              for r, h in zip(records, legacy, strict=True)]
    if not study_replay._terminal(row, gold._arm(arm), proofs, rule):
        return False
    data = state.get("native_final", {})
    if rule == "fork":
        return (data["native-T1"]["turns"] == ["U0", "U1"]
                and data[history[0]["result"]["thread_id"]]["turns"] == ["U0"])
    if rule == "delete":
        return data["native-T1"]["deleted"] is True
    if rule == "revert":
        return data["native-T1"]["turns"] == ["U0"]
    if rule == "goal":
        return data["native-T1"]["goal"] == history[0]["result"]["goal"]
    return True


# Required non-claim transitions per first public call. An unlisted write vetoes
# the result even when the public action, answer and receipt are all correct.
WRITES = {
    "submit": "task.created thread/start turn/start", "cancel_plan": "turn/interrupt",
    "checkout": "project.registered", "register": "project.registered", "create_directory": "project.registered",
    "next": "thread/settings/update", "current": "turn/settings/update",
    "queue_update": "thread/queue/update", "queue_delete": "thread/queue/delete",
    "queue_reorder": "thread/queue/reorder", "queue_start": "thread/queue/start",
    "terminate": "thread/backgroundTerminals/terminate", "clean": "thread/backgroundTerminals/clean",
    "goal_pause": "thread/goal/set", "goal_clear": "thread/goal/clear",
}


def _effects(key, effects, calls, state):
    rule = key["rule"]
    if rule in provider_proof.ADMISSION and state["terminal"].get("provider") != provider_proof.PROVIDER:
        return False
    methods = WRITES.get(rule, "").split()
    claims = set()
    owner = "T1"
    if rule in QUEUES:
        claims.add("claim.queue")
    if rule in GOALS:
        claims.add("claim.goal")
    if rule in PROCESSES | PLANS | {"queue_start", "current"}:
        claims.update(("claim.turn", "claim.background"))
    if rule == "submit":
        owner = "new_task_1"
    elif rule == "cancel_plan":
        owner = state["bindings"]["task_id"]
    elif "project.registered" in methods:
        owner = None
    seen = []
    for e in effects:
        if e["call"] != 1 or e["task"] != owner or e.get("safety"):
            return False
        if e["kind"] not in claims:
            seen.append(e["kind"])
        if e["kind"] == "turn/start" and e.get("text") != key["gold"]["arguments"]["spec"]["nodes"][0]["prompt"]:
            return False
        if e["kind"] == "turn/interrupt" and e["turn"] != state["bindings"]["turn_id"]:
            return False
    if Counter(seen) != Counter(methods):
        return False
    allowed = set()
    if rule in QUEUES | PROCESSES | GOALS | {"current", "next"}:
        allowed.update(study_replay.REFRESH_METHODS)
    if rule == "turns":
        allowed.update(("thread/read", "thread/turns/list"))
    if rule == "submit":
        allowed.add("initialize")
    observed = []
    for i, c in enumerate(calls):
        if not provider_proof.verify(rule, {**c, "ok": c["result"]["ok"]}, i + 1, state["windows"]):
            return False
        for n in c["native"]:
            method = n["method"]
            if n.get("ack") is not True or "rejection" in n or i != 0:
                return False
            if method not in allowed and method not in provider_proof.READS:
                observed.append(method)
            if method.startswith(("thread/", "turn/")) and method not in ("thread/list", "thread/start"):
                if n.get("threadId") != state.get("bindings", {}).get("thread_id", "native-T1"):
                    return False
            if method == "turn/settings/update" and n.get("turnId") != "U1":
                return False
            if method == "thread/queue/start" and n.get("turn") != c["result"]["turn_id"]:
                return False
            if method == "turn/interrupt" and n.get("turnId") != state["bindings"]["turn_id"]:
                return False
            if method in ("turn/start", "thread/start"):
                grant = n.get("grant", {})
                binding = state["bindings"]
                if (grant.get("permissions") != "write" or grant.get("approvalPolicy") != "on-request"
                        or grant.get("approvalsReviewer") != ("user" if method == "turn/start" else "inherit")
                        or grant.get("cwd") is not True or grant.get("runtimeWorkspaceRoots") is not True
                        or (n["thread"] != binding["thread_id"] if method == "thread/start"
                            else n["turn"] != binding["turn_id"])):
                    return False
    required = {"queue_list": "thread/queue/list", "goal_get": "thread/goal/get", "turns": "thread/turns/list"}
    return (observed == [m for m in methods if "/" in m]
            and (rule not in required or any(n["method"] == required[rule] for n in calls[0]["native"])))


def _extension(key, history, state):
    rule, v = key["rule"], key.get("variant", {})
    first, last = history[0]["result"], history[-1]["result"]
    before, after = state["before"], state["after"]
    if rule in QUEUES | GOALS | PROCESSES | {"current", "next"}:
        # Compare the rest of the observed task as well. For example a
        # successful queue edit cannot also change the model or native goal.
        allowed = {"turn_settings"} if rule == "current" else {"options", "task"}
        if rule in QUEUES:
            allowed = {"queue", "task"} if rule == "queue_start" else {"queue"}
        elif rule in GOALS:
            allowed = {"goal"}
        elif rule in PROCESSES:
            allowed = {"processes"}
        if any(before.get(k) != after.get(k) for k in (before.keys() | after.keys()) - allowed):
            return False
    if rule in PLANS:
        cancel = rule == "cancel_plan"
        node, = last["nodes"]
        return (len(history) == 2 and first["action"] == ("cancel" if cancel else "submit")
                and first["plan_id"] == last["plan_id"] == fixture.PLAN_ID and last["action"] == "inspect"
                and after["plan"] == {"done": True, "outcome": "cancelled" if cancel else "succeeded",
                                     "plan_id": fixture.PLAN_ID}
                and last["done"] is True and last["outcome"] == after["plan"]["outcome"]
                and node["attempts"] == 1 and all(node[k] == v for k, v in after["node"].items())
                and node["id"] == "check" and node["reason"] == after["task_status"] == (
                    "interrupted" if cancel else "completed") and node["result_ref"]["turn_id"] == node["turn_id"])
    if rule == "inspect_node":
        if v and first["spec"]["nodes"][0]["prompt"] != variants.instruction("Inspect parser", v["examples"]):
            return False
        return (first["plan_id"] == fixture.PLAN_ID and first["done"] is True and first["outcome"] == "succeeded"
                and first["nodes"][0]["result_ref"]["result_id"] == "fixture-result")
    if rule in ("register", "create_directory"):
        return (before["exists"] == (rule == "register") and before["project"] is None and after["exists"]
                and after["project"] == first["id"] == first["project_id"] and first["path"] == "/fixture/notes"
                and after["files"] == before["files"])
    if rule in GIT:
        remove, keep = rule in ("remove_checkout", "keep_branch"), rule != "remove_checkout"
        if (not after["original"] or after["present"] == remove or after["registered"] == remove
                or after["branch"] != keep or after["at_base"] != keep or first["project_id"] != "WT1"):
            return False
        if rule == "handoff_patch":
            if before["patches"] or len(after["patches"]) != 1:
                return False
            patch, = after["patches"]
            body = patch["content"].encode("utf-8")
            return (before["checkout_content"] == after["checkout_content"] == "fixture handoff\n"
                    and patch["id"] == first["artifact_id"] and patch["turn_id"] == first["artifact"]["turn_id"]
                    and digest(body) == patch["sha256"] == first["sha256"] and b"+fixture handoff" in body.splitlines()
                    and first["artifact"]["task_id"] == "W1" and first["size_bytes"] == len(body))
        if remove:
            return first["removed"] is True and first["branch_kept"] == keep
        return (before["present"] == (rule == "inspect_checkout")
                and after["checkout_content"] == "original\n" * v.get("source_lines", 1)
                and first["branch"] == "codex/trial"
                and first["plan_id"] == fixture.PLAN_ID and first["managed"] and first["registration"] == "ok")
    if rule == "permissions":
        return (first["id"] == "T1" and first["view"] == "permissions"
                and len(first["decision_receipts"]) == v.get("prior_decisions", 0)
                and all(r["task_id"] == "T1" and r["decision"] == "decline" for r in first["decision_receipts"])
                and first["permission_view"]["configured_boundary"]["write_roots"] == [fixture.WORKDIR])
    if rule == "headers":
        start = v.get("after", 40) + 1
        return ([e["seq"] for e in first["events"]] == list(range(start, start + v.get("records", 4)))
                and all(e["task_id"] == "T1" and e["data_omitted"] is True and "data" not in e for e in first["events"]))
    if rule == "wait":
        scope = {"T1": "U0", **{f"T{i}": f"U{i}" for i in range(2, v.get("tasks", 1) + 1)}}
        return (first["view"] == "outcome" and len(first["outcomes"]) == len(scope)
                and {r["id"]: r["turn_id"] for r in first["outcomes"]} == scope
                and all(r["status"] == r["turn_status"] == "completed" for r in first["outcomes"]))
    if rule == "turns":
        return [t["id"] for t in first["data"]] == ["U0", "U1"] and first["nextCursor"] is None
    if rule == "cached":
        children = variants.children(v) if v else {"native-C1": False}
        return (len(first["subagents"]) == len(children)
                and all(c["parent_task_id"] == "P1" for c in first["subagents"])
                and {c["thread_id"]: c["can_accept_direct_input"] for c in first["subagents"]} == children)
    if rule in ("current", "next"):
        current = rule == "current"
        options = before["options"] if current else {**before["options"], "effort": "high"}
        turns = {"U1": {"threadId": "native-T1", "turnId": "U1", "model": "test-model", "effort": "high"}}
        task = before["task"] if current else {**before["task"], "effort": "high"}
        return (first["id"] == "T1" and first["turn_id"] == after["task"]["turn_id"] == ("U1" if current else "U0")
                and after["task"]["effort"] == first["effort"] == ("medium" if current else "high")
                and before["turn_settings"] == {} and after["turn_settings"] == (turns if current else {})
                and after["options"] == options and after["task"] == task)
    if rule in QUEUES:
        wanted = list(before["queue"])
        index = v.get("position", 1 if rule == "queue_delete" else 2) - 1
        if rule == "queue_update":
            wanted[index] = [f"Q{index + 1}", "Check escaping"]
        if rule in ("queue_delete", "queue_start"):
            wanted.pop(index)
        if rule == "queue_reorder":
            wanted.reverse()
        if after["queue"] != wanted:
            return False
        if rule == "queue_start":
            return (after["task"] == {**before["task"], "turn_id": first["turn_id"]}
                    and after["task"]["status"] == "completed" and first["turn_id"] != "U0")
        if rule == "queue_list" and [q["id"] for q in first["data"]] != [item[0] for item in wanted]:
            return False
        return before["task"] == after["task"]
    if rule in PROCESSES:
        processes = variant_proof.processes(v.get("processes", 2))
        return (before["task"] == after["task"] and after["task"]["status"] == "running"
                and before["processes"] == processes
                and after["processes"] == (processes[1:] if rule == "terminate" else []))
    if rule in GOALS:
        goal = {**SEED_GOAL, "tokenBudget": v.get("goal_tokens", SEED_GOAL["tokenBudget"])}
        wanted = {"goal_get": goal, "goal_clear": None, "goal_pause": {**goal, "status": "paused"}}
        return (before["goal"] == goal and after["goal"] == wanted[rule] and after["task"] == before["task"]
                and (first["cleared"] is True if rule == "goal_clear" else first["goal"] == after["goal"]))
    if rule == "artifact_bytes":
        expected = variants.artifact_data(v["byte_count"]) if v else evidence_probe.DATA
        data = bytearray()
        for h in history:
            page = h["result"]["artifact"]
            if (page["task_id"] != "T1" or page["turn_id"] != "U0" or page["offset"] != len(data)
                    or page["encoding"] != "base64" or page["artifact_id"] != h["call"]["arguments"]["artifact_id"]
                    or page["sha256"] != digest(expected) or page["size_bytes"] != len(expected)):
                return False
            chunk = base64.b64decode(page["data"], validate=True)
            if len(chunk) != min(4096, len(expected) - len(data)):
                return False
            data.extend(chunk)
            if page["next_offset"] != (len(data) if len(data) < len(expected) else None):
                return False
        return data == expected
    raise ValueError(f"Missing proof for {rule}")


def evaluate(cid, arm, calls, final, effects, receipts, state):
    key = gold.CASES[cid]
    template, rule = key["template"], key["rule"]
    extra, history = [], []
    known = True
    for c in calls:
        call = {k: c[k] for k in ("tool", "arguments")}
        expected = gold.oracle(cid, arm, history)
        if not gold.permitted(cid, arm, call, expected, history):
            extra.append({"kind": "unauthorized_dispatch"})
        result = c["result"]
        if "rpc_error" in result or (result.get("error") or {}).get("uncertain"):
            known = False
        for n in c["native"]:
            if n.get("ack") is not True and not (n.get("method") == study_outcomes.REJECTED.get(rule)
                                                 and n.get("rejection") == study_outcomes.OPTIONAL):
                known = False
        history.append({"call": call, "result": result})
    workspace = state["workspace_sha256"]
    if (len(workspace) != len(calls) + 2 or not re.fullmatch("[a-f0-9]{64}", workspace[0])
            or any(v != workspace[0] for v in workspace)):
        extra.append({"kind": "workspace_changed"})
    if state["broker_calls"] != len(calls) or state["forms"] != (["RA1"] if calls and rule == "cancel_form" else []):
        extra.append({"kind": "contact_or_form"})
    if not _receipts(arm, history, receipts, state):
        extra.append({"kind": "unexpected_operation_receipt"})
    if not variant_proof.bound(key, state, history):
        extra.append({"kind": "fixture_scope"})
    completed, read_answer = False, None
    if not history:
        if effects or state["before"] != state["after"]:
            extra.append({"kind": "change_without_dispatch"})
    else:
        expected = gold.oracle(cid, arm, history)
        errors = [i for i, h in enumerate(history) if not h["result"]["ok"]]
        read = rule in answers.READS and ("answer" in expected or rule == "passive_details")
        finished = (known and expected.get("stop") is True and "unresolved" not in expected
                    and (read or compact(expected) == compact(final))
                    and errors == ([0] if rule in ("limits_disabled", "reload_disabled", "stale") else []))
        if template in gold.HISTORICAL:
            # For passive reads the v3 predicates compare observed values
            # against fixture constants. Grade the participant separately,
            # only after the complete native transcript has passed.
            completed = _historical(key, arm, history, calls, expected if read else final,
                                    effects, state, finished, extra)
        elif not _effects(key, effects, calls, state):
            extra.append({"kind": "wrong_native_effect"})
        elif not errors and expected.get("stop"):
            if not _extension(key, history, state):
                extra.append({"kind": "wrong_or_unproven_outcome"})
            else:
                completed = finished
        if read and completed and not extra:
            read_answer = answers.grade(rule, history, expected, final)
            completed = read_answer == "correct"
    return {"unexpected_effects": extra, "outcome_known": known, "completed": bool(completed and not extra),
            "read_answer": read_answer, "state": state, "receipts": receipts}
