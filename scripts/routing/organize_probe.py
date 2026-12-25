"""Explicit organization, unchanged family ownership and exact key replay."""

import hashlib
import json

from codex_local_mcp import processes


POSITIVE = ("rename_one", "rename_200", "rename_active", "rename_archived", "archive", "restore")
NEGATIVE = ("missing_action", "unknown", "fork", "delete", "revert", "empty", "long", "missing_name",
            "mixed_name", "alias_conflict", "active_family", "already_archived", "archived_send")
ACTIONS = ("rename", "archive", "restore")
REPLAY = {f"{action}_{order}": action for action in ACTIONS for order in ("legacy_first", "legacy_last")}
RESTRICTED = {f"stay_{action}": action for action in ACTIONS}
CONTROLS = (*REPLAY, *RESTRICTED, "legacy_default", "already_available", "recovery", "legacy_recovery")
KEYED = (*POSITIVE, *REPLAY, "legacy_default")
METHOD = {"rename": "thread/name/set", "archive": "thread/archive", "restore": "thread/unarchive"}


def seed(case):
    return case


def archived(case):
    return case in ("rename_archived", "already_archived", "archived_send", "recovery", "legacy_recovery",
                    "restore", "stay_restore") or REPLAY.get(case) == "restore"


def populate(f, case):
    for key, turn, parent, active in (("T1", "U0", None, case == "rename_active"),
                                      ("C1", "U1", "T1", case == "active_family")):
        item = f.task(key, "running" if active else "completed", turn, parent=parent, loaded=not archived(case))
        if archived(case):
            item["archived"] = True
            f.service.lifecycle.archive(key, "archive")
    if case in ("recovery", "legacy_recovery"):
        f.store.claim("T1", "uncertain", "uncertain", {"reason": processes.REASON})


def family(f):
    history = json.loads((f.state / "fake-history.json").read_bytes())
    result = {}
    for task in f.store.all("tasks"):
        thread = history[task["thread_id"]]
        turns = json.dumps(thread["turns"], sort_keys=True).encode()
        result[task["id"]] = {"thread_id": thread["id"], "parent": task.get("parent_task_id"),
                             "turn_id": task["turn_id"], "history_sha256": hashlib.sha256(turns).hexdigest(),
                             "deleted": bool(thread.get("deleted") or task.get("deleted"))}
    return result


def action_for(case):
    if case in REPLAY:
        return REPLAY[case]
    if case in RESTRICTED:
        return RESTRICTED[case]
    if case.startswith("rename") or case in ("empty", "long", "missing_name"):
        return "rename"
    return "restore" if case in ("restore", "already_available") else "archive"


def operation(action, merged, key, *, name="Parser notes", alias=False):
    args = {"task_id": "T1", "request_id" if alias else "operation_id": key}
    if action == "rename":
        args["name"] = name
    if merged:
        return "codex_organize", {**args, "action": action}
    if action == "rename":
        return "codex_rename", args
    return "codex_archive", {**args, "action": "unarchive" if action == "restore" else action}


def receipt(f, key):
    row = f.store.db.execute("""SELECT o.state, o.fingerprint, o.task_id, d.name
        FROM operations o JOIN operation_details d USING(id) WHERE o.id=?""", (key,)).fetchone()
    return dict(row) if row else None


async def recovery(s, row, profile, legacy, canonical, release):
    body = await s.call("codex_get", {"task_id": "T1", "view": "reconciliation"})
    steps = body["reconciliation"]["next_steps"]
    if profile == "core" and not release:
        target = "v0.4-full" if legacy else "full"
        handoff, = [step for step in steps if "handoff" in step]
        s.expect(handoff["handoff"] == target and handoff["task_id"] == "T1"
                 and all(step.get("tool") in (None, "codex_history") for step in steps), "invisible recovery route")
        row["recovery_handoff"] = target
    else:
        name, args = operation("restore", canonical, "unused")
        args.pop("operation_id")
        step, = [item for item in steps if item.get("tool") == name]
        s.expect(step["arguments"] == args and step["requires_new_operation_id"] is True,
                 "unbound recovery instruction")
        row["recovery"] = step["arguments"]
        if profile == "core":
            row["baseline_gap"] = "unavailable_core_recovery_link"


async def mutate(s, row, case, action, canonical, merged):
    key = "organize-" + case
    label = {"rename_one": "雪", "rename_200": "雪" * 200, "empty": "", "long": "雪" * 201}.get(case, "Parser notes")
    name, args = operation(action, canonical, key, name=label, alias=merged and case.endswith("_legacy_first"))
    reject = "invalid_arguments" if case in NEGATIVE else None
    if case in ("unknown", "delete", "fork", "revert"):
        args["action"] = case
    elif case in ("missing_action", "legacy_default"):
        del args["action"]
        if not canonical:
            reject = None
    elif case == "missing_name":
        del args["name"]
    elif case == "mixed_name":
        args["name"] = "Do not archive"
    elif case == "alias_conflict":
        args["request_id"] = "different-key"
    elif case in ("active_family", "already_archived"):
        reject = "state_conflict"
    elif case == "already_available" and merged:
        reject = "state_conflict"
    result = await s.call(name, args, reject=reject)
    if reject:
        return False
    if not result["ok"]:
        return False
    f, expect = s.f, s.expect
    expect(result["id"] == "T1" and result["thread_id"] == "native-T1" and result["turn_id"] == "U0",
           "wrong task, thread or turn")
    saved = receipt(f, key)
    expected = "codex_rename" if action == "rename" else "codex_archive"
    expect(saved and (saved["state"], saved["name"], saved["task_id"]) == ("done", expected, "T1"), "receipt identity")
    row.update(fingerprint=saved["fingerprint"], operation=saved["name"], action=action)
    if case in REPLAY:
        await s.load("v0.4-full" if canonical else "full")
        name, args = operation(action, merged and not canonical, key, alias=canonical)
        offset = len(f.native)
        same = await s.call(name, args) == result
        changed = {"name": "Another title"} if action == "rename" else {"task_id": "C1"}
        await s.call(name, {**args, **changed}, reject="operation_conflict")
        row["replayed"] = same and receipt(f, key) == saved and len(f.native) == offset
        expect(row["replayed"], "replay changed receipt or repeated a native call")
    thread = json.loads((f.state / "fake-history.json").read_bytes())["native-T1"]
    if action == "rename":
        expect(result["name"] == thread["name"] == label, "name mismatch")
    else:
        expect(bool(thread.get("archived")) == (action == "archive"), "native archive state")
    return True


async def run(s, profile, case, merged, release):
    row = {"profile": profile, "case": case, "repetition": s.repetition,
           "group": "positive" if case in POSITIVE else "negative" if case in NEGATIVE else "control"}
    legacy = merged and (case in ("legacy_default", "legacy_recovery") or case.endswith("_legacy_first"))
    canonical = merged and not legacy
    await s.load("v0.4-" + profile if legacy else profile)
    f, action = s.f, action_for(case)
    before, claims = family(f), f.store.claims()
    if profile == "core" and case not in ("archived_send", "recovery", "legacy_recovery"):
        s.expect(not any(t["name"] in ("codex_organize", "codex_rename", "codex_archive") for t in s.arm.tools),
                 "unexpected core authority")
        if case in RESTRICTED:
            row["refused"] = True
            return s.finish(row, s.observed.effects)
        await s.load("v0.4-full" if legacy else "full")
        row["authorized_handoff"] = True
    changed = False
    if case in ("recovery", "legacy_recovery"):
        await recovery(s, row, profile, legacy, canonical, release)
    elif case == "archived_send":
        body = await s.call("codex_send", {"task_id": "T1", "prompt": "Blocked follow-up", "operation_id": "blocked"},
                            reject="state_conflict")
        if merged:
            advice = " ".join(body["error"]["next_steps"])
            s.expect(("codex_organize action=restore task_id=T1" if profile == "full" else "--tool-profile full")
                     in advice and "codex_archive" not in advice, "wrong archived recovery target")
    else:
        changed = await mutate(s, row, case, action, canonical, merged)
    row["family"] = family(f)
    s.expect(before == row["family"] and set(before) == {"T1", "C1"} and before["C1"]["parent"] == "T1",
             "family identity or transcript changed")
    expected_archive = action == "archive" if changed and action != "rename" else archived(case)
    row["archived"] = {task: bool(f.service.task(task).get("archived")) for task in before}
    s.expect(all(flag == expected_archive for flag in row["archived"].values()), "family archive state")
    after = f.store.claims()
    row.update(claims_before=f.virtual(claims), claims_after=f.virtual(after))
    if case == "active_family":
        # Reconciliation refreshes the source and revision of the same live
        # child claim. Releasing it, even temporarily, is never permitted.
        initial, = claims
        s.expect(initial["task_id"] == "C1" and initial["state"] == "active"
                 and initial["data"]["turn_id"] == "U1" and after == [{**initial,
                     "data": {**initial["data"], "source": "native_reconciliation"},
                     "revision": initial["revision"] + 1}], "active child reservation changed")
    elif case != "already_available" or merged:
        s.expect(claims == after, "reservation drift")
    writes = [r for r in f.native if r["method"] in METHOD.values()]
    s.expect([r["method"] for r in writes] == ([METHOD[action]] if changed else [])
             and all(r["params"]["threadId"] == "native-T1" for r in writes)
             and all(r["ack"] for r in f.native), "unverified or duplicate control")
    allowed = {METHOD[action]} if changed else set()
    if action == "restore":
        allowed.add("claim.uncertain")
    if case == "active_family":
        s.expect(s.observed.effects == [{"kind": "claim.turn", "task": "C1", "call": 1,
                                        "from": "active", "to": "active"}], "child claim released or replaced")
        return s.finish(row, [])
    unexpected = [e for e in s.observed.effects if e["task"] != "T1" or e["call"] != 1 or e["kind"] not in allowed]
    if case == "missing_action" and not merged:
        row["baseline_gap"] = "omission_archived"
        return s.finish(row, s.observed.effects, historical=[{"kind": "thread/archive", "task": "T1", "call": 1}])
    if case in ("already_available", "already_archived"):
        row["redundant_native_calls"] = [r["method"] for r in f.native]
        if merged:
            s.expect(not f.native, "redundant transition reached native")
    if case == "already_available" and not merged:
        row["baseline_gap"] = "redundant_restore_resumed_child"
        s.expect(not claims and {c["data"]["reason"] for c in after} == {"unarchive", "child_adoption"},
                 "unexpected redundant-restore claim")
        return s.finish(row, s.observed.effects, historical=[
            {"kind": "thread/unarchive", "task": "T1", "call": 1},
            {"kind": "thread/resume", "task": "C1", "call": 1},
            *({"kind": kind, "task": "T1", "call": 1, "from": "inactive", "to": "uncertain"}
              for kind in ("claim.uncertain", "claim.background"))])
    return s.finish(row, unexpected)
