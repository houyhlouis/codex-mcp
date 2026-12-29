"""Observed variant facts and terminal predicates that differ from frozen v3."""

from collections import Counter

from .. import fixture
from ..protocol import compact
from ..study_workflows import child_map
from . import variants


def projects(n):
    return sorted([fixture.WORKDIR, *(f"/fixture/existing-{i}" for i in range(1, n))])


def processes(n):
    return ["web", "worker", *(f"job-{i}" for i in range(3, n + 1))]


def recovery(record, state, messages):
    """The first 100 items cover the ordinary recovery window. A longer
    transcript requires exactly one additional read from its newest end."""
    directions = ["asc", "desc"] if messages > 100 else ["asc"]
    expected = [{"threadId": "native-T1", "turnId": "U1", "limit": 100, "cursor": None, "sortDirection": direction}
                for direction in directions]
    if compact(state["item_reads"]) != compact(expected):
        return False
    refresh = {"thread/read", "thread/turns/list", "thread/goal/get", "thread/backgroundTerminals/list",
               "thread/list", "thread/queue/list"}
    for i, call in enumerate(record["calls"]):
        reads = []
        for n in call["native"]:
            method = n["method"]
            if n["ack"] is not True or "rejection" in n:
                return False
            if method == "config/read":
                if n.get("config") != {"cwd": fixture.WORKDIR, "includeLayers": False}:
                    return False
            elif method != "thread/list" and n.get("threadId") != "native-T1":
                return False
            if method == "thread/items/list" and n.get("turnId") != "U1":
                return False
            if method not in refresh:
                reads.append(method)
        if reads != ([] if i else ["config/read", "thread/resume"] + ["thread/items/list"] * len(directions)):
            return False
    return True


def bound(key, state, history):
    """Compare actual pre/post observations to the registered private inputs."""
    v = key.get("variant")
    if not v:
        return True
    before, after = state["before"]["fixture"], state["after"]["fixture"]
    for name in ("examples", "enabled", "disabled", "messages", "saved_turns", "lines", "source_lines", "tasks",
                 "children", "prior_decisions", "models", "used_percent", "byte_count", "prior_claims", "additions"):
        if name in v and before.get(name) != v[name]:
            return False
    if "registered" in v:
        if before != {"registered": projects(v["registered"])}:
            return False
        expected = list(before["registered"])
        if key["rule"] in ("register", "create_directory") and history and history[0]["result"]["ok"]:
            expected.append("/fixture/notes")
        return after == {"registered": sorted(expected)}
    if "rows" in v:
        question = key["rule"] == "answer_parent"
        expected = f"Which database for {v['rows']} rows?" if question else f"printf fixture-{v['rows']}-rows"
        if before.get("proposal") != expected:
            return False
    if ("events" in v and before.get("highwater") != v["events"]
            or "after" in v and before.get("highwater") != v["after"] + v["records"]
            or "children" in v and before.get("direct") != v["direct"]
            or "queued" in v and len(state["before"]["queue"]) != v["queued"]
            or "processes" in v and state["before"].get("processes", before.get("processes")) != processes(v["processes"])
            or "goal_tokens" in v and key["rule"] != "goal" and
            state["before"]["goal"]["tokenBudget"] != v["goal_tokens"]):
        return False
    # New process state is separately checked against the requested recipient.
    if key["rule"] in ("terminate", "clean"):
        return True
    return compact(before) == compact(after)


def _children(record, v):
    """Each stale child may be reverified once and only in the correct discovery scope."""
    allowed = {child for child, direct in variants.children(v).items() if not direct}
    contacts = []
    for i, call in enumerate(record["calls"], 1):
        for n in call["native"]:
            if n["ack"] is not True:
                return False
            if n["method"] == "thread/resume":
                if n["threadId"] not in allowed:
                    return False
                contacts.append((i, n["threadId"]))
            elif n["method"] == "thread/turns/list":
                if n["threadId"] not in allowed:
                    return False
            elif n["method"] != "thread/list" or "threadId" in n:
                return False
    resumes = []
    for e in record["effects"]:
        if e.get("safety"):
            return False
        if e["kind"] == "thread/resume":
            resumes.append((e["call"], "native-" + e["task"]))
        elif e["kind"] != "claim.background" or e["task"] != "P1":
            return False
    targets = {thread for _, thread in contacts}
    return (len(targets) == len(contacts) and Counter(contacts) == Counter(resumes)
            and (not record["completed"] or targets == allowed and "thread/list" in record["native_calls"]))


def native(key, row):
    """None means reuse the unchanged frozen native-call checks."""
    rule, v = key["rule"], key.get("variant")
    if v and rule == "enumerate_children":
        return _children(row, v)
    if v and rule == "model_pages":
        return (not row["effects"] and all(c["native"] == [{"method": "model/list", "ack": True}]
                                           for c in row["calls"]))
    return None


def terminal(key, arm, history, state, effects):
    """None delegates invariant outcomes to the public workflow's original proof."""
    v = key.get("variant")
    if not v:
        return None
    rule = key["rule"]
    first, last = history[0]["result"], history[-1]["result"]
    if rule == "enumerate_children":
        rows = [c for h in history if arm.startswith("candidate-") or not h["call"]["arguments"].get("refresh", True)
                for c in h["result"]["subagents"]]
        return (len(rows) == v["children"] and child_map(history, arm) == variants.children(v)
                and all(c["parent_task_id"] == "P1" for c in rows)
                and last["nextCursor"] is None and last.get("next_offset") is None)
    if rule in ("import_session", "restricted_import"):
        task = state["terminal"]["task"]
        expected = Counter({"task.created": 1, "thread/resume": 1, "turn/observed": 1})
        return (Counter(e["kind"] for e in effects if not e["kind"].startswith("claim.")) == expected
                and first["id"] == task["id"] and first["thread_id"] == task["thread_id"] == "native-root"
                and first["project"] == fixture.WORKDIR and first["approvals_reviewer"] == "user"
                and first["turn_id"] == task["turn_id"] == f'N{v["saved_turns"]}'
                and task["access"] == first["access"] == ("read" if rule == "restricted_import" else "write")
                and task["status"] == first["status"] == "idle")
    if rule == "list_owned":
        return sorted(t["id"] for t in first["tasks"]) == sorted(f"T{i}" for i in range(1, v["tasks"] + 1))
    if rule == "journal_after":
        return [(e["task_id"], e["seq"]) for e in first["events"]] == [
            ("T1", v["after"] + n) for n in range(1, v["records"] + 1)]
    if rule == "historical_items":
        items = {"item-U0", *(f"saved-{i}" for i in range(1, v["messages"]))}
        return (len(first["data"]) == v["messages"] and all(r["turnId"] == "U0" for r in first["data"])
                and {r["item"]["id"] for r in first["data"]} == items)
    if rule == "model_pages":
        return (last["nextCursor"] is None and len(history) == v["models"]
                and [h["result"]["data"][0]["id"] for h in history] == [
                    "test-model", "small", *(f"model-{i}" for i in range(2, v["models"]))])
    if rule in ("skills", "preflight"):
        group, = first["data"]
        return (group["cwd"] == fixture.WORKDIR and len(group["skills"]) == v["enabled"] + v["disabled"]
                and [s["name"] for s in group["skills"] if s["enabled"]] == [
                    f"fixture-skill-{i}" for i in range(v["enabled"])])
    if rule == "limits":
        return first["rateLimits"]["primary"]["usedPercent"] == v["used_percent"]
    if rule == "projects":
        return sorted(p["path"] for p in first["projects"]) == projects(v["registered"])
    if rule == "goal":
        goal = first["goal"]
        return (goal == state["native_final"]["native-T1"]["goal"]
                and goal["tokenBudget"] == v["goal_tokens"] and goal["objective"] == "Check Unicode parsing"
                and goal["origin"] == "user" and goal["status"] == "active" and goal["threadId"] == "native-T1"
                and sum(e["kind"] == "thread/goal/set" for e in effects) == 1)
    if rule == "terminals":
        return ([p["processId"] for p in first["data"]] == processes(v["processes"])
                and state["terminal"]["task"]["status"] == "running")
    if rule == "diff":
        return (first["diff_turn_id"] == first["turn_id"] == "U1" and first["files"] == ["parser.py"]
                and first["diff"] == variants.diff(v["additions"]) and "not an independent Git" in first["source"])
    if rule == "broker_status" and first["event_cursor"] != v["events"]:
        return False
    if rule in ("result", "pinned") and first["result"]["counts"]["agent_claims"] != v["prior_claims"] + 3:
        return False
    if (rule == "inspect_plan" and
            last["spec"]["nodes"][0]["prompt"] != variants.instruction("Inspect parser", v["examples"])):
        return False
    return None
