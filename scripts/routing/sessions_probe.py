"""Bridge and native discovery, ownership and cross-name import replay."""

POSITIVE = ("bridge", "native", "archived", "import", "reuse", "import_archived")
NEGATIVE = ("missing_confirmation", "false_confirmation", "missing_thread", "other_project",
            "active_owner", "inapplicable_cursor", "two_projects", "import_while_listing")
REPLAY = ("legacy_first", "legacy_last")
CONTROLS = ("unregistered", "restricted_import", "stay_list", "stay_import", "legacy_offset", "cursor_scope", *REPLAY)
PROJECT = {"project_id": "fixture-project"}
FRESH = "/fixture/unregistered"
KEY = "take-ownership"
ROOTS = ["native-a", "native-b", "native-c"]


def seed(case):
    if case in ("bridge", "legacy_offset"):
        return "RT-02"
    return "RT-06" if case == "active_owner" else "RT-01"


def populate(f):
    # One unregistered directory deliberately distinguishes a project search
    # from registration. No bridge task exists for any of these native roots.
    f.fresh = f.project.parent / "unregistered"
    f.fresh.mkdir(mode=0o700)
    f.path_aliases[str(f.fresh)] = FRESH
    for name in (*ROOTS, "archived", "outside"):
        cwd = str(f.fresh if name == "outside" else f.project)
        f.threads[name] = {"id": name, "options": {"cwd": cwd, "runtimeWorkspaceRoots": [cwd]},
                           "name": "Parser " + name, "turns": [], "archived": name == "archived"}


def bind(f, args):
    if args.get("workdir") == FRESH:
        return {**args, "workdir": str(f.fresh)}
    return f.project_selectors(args)


def discover(merged, **args):
    return ("codex_list", {"source": "native", **args}) if merged else ("codex_sessions", {"action": "list", **args})


def register(merged, args, *, alias=False):
    values = dict(args)
    if alias:
        values["request_id"] = values.pop("operation_id")
    return ("codex_import", values) if merged else ("codex_sessions", {"action": "import", **values})


async def listing(s, row, case, merged):
    bridge = case in ("bridge", "legacy_offset")
    args = {"limit": 1}
    row["cursors"] = []
    if case == "legacy_offset":
        args["offset"] = 1
    if not bridge:
        args.update({"workdir": FRESH} if case == "unregistered" else PROJECT)
        if case == "archived":
            args["archived"] = True
    ids = []
    while True:
        body = await s.call("codex_list", args) if bridge else await s.call(*discover(merged, **args))
        if merged:
            s.expect(body.get("source") == ("bridge" if bridge else "native") and "next_cursor" in body
                     and "nextCursor" not in body and "next_offset" not in body, "listing source or cursor")
        records = body["tasks" if bridge else "sessions"]
        s.expect(len(records) <= args["limit"], "page overflow")
        for item in records:
            ids.append(item["id"])
            if bridge:
                s.expect(item["thread_id"] == "native-" + item["id"], "confused task with thread")
            elif merged:
                s.expect(item["thread_id"] == item["id"] and "task_id" not in item, "ambiguous native id")
        cursor = body.get("next_cursor", body.get("nextCursor"))
        offset = body.get("next_offset")
        row["cursors"].append(cursor)
        if cursor is None and offset is None:
            break
        if cursor is not None:
            args = {**args, "cursor": cursor}
        else:
            args = {**args, "offset": offset}
        if case == "cursor_scope":
            changed = await s.call(*discover(merged, **args, archived=True), reject="cursor_expired" if merged else None)
            if not merged and changed["ok"]:
                row["baseline_gap"] = "accepted_cross_archive_cursor"
            break
    expected = {"bridge": ["T2", "T1"], "legacy_offset": ["T1"], "unregistered": ["outside"],
                "archived": ["archived"], "cursor_scope": ["native-a"]}.get(case, ROOTS)
    s.expect(ids == expected, "missing, duplicate or out-of-scope results")
    row.update(ids=ids, pages=len(s.calls))


def receipt(f):
    item = f.store.db.execute("""SELECT o.fingerprint, o.state, o.task_id, d.name
        FROM operations o JOIN operation_details d USING(id) WHERE o.id=?""", (KEY,)).fetchone()
    return dict(item) if item else None


async def acquire(s, row, case, merged, release):
    f, expect = s.f, s.expect
    args = {**PROJECT, "operation_id": KEY, "thread_id": "native-a", "confirm_stopped": True}
    reject = "invalid_arguments" if case in NEGATIVE else None
    if case == "import_archived":
        args.update(thread_id="archived", archived=True)
    elif case == "restricted_import":
        args.update(access="read", approval_mode="ask")
    elif case == "missing_confirmation":
        del args["confirm_stopped"]
    elif case == "false_confirmation":
        args["confirm_stopped"] = False
    elif case == "missing_thread":
        del args["thread_id"]
    elif case == "inapplicable_cursor":
        args["cursor"] = "1"
    elif case == "other_project":
        args["thread_id"] = "outside"
        reject = "invalid_arguments" if release else "scope_unverified"
    elif case == "active_owner":
        args["thread_id"] = "native-T1"
        reject = None if release else "state_conflict"
    old_first = case == "legacy_first" and merged
    body = await s.call(*register(merged and not old_first, args, alias=old_first), reject=reject)
    if case in NEGATIVE:
        if case == "active_owner" and release and body["ok"]:
            row["baseline_gap"] = "accepted_active_owner"
        return
    task_id = body["id"]
    expect(body["thread_id"] == args["thread_id"] != task_id
           and not body.get("already_registered") and not body["workspace_reserved"], "wrong import scope")
    if case == "restricted_import":
        expect(body["access"] == "read" and body["approvals_reviewer"] == "user"
               and body["requested_settings"]["approval_mode"] == "ask", "import settings")
    saved = receipt(f)
    expect(saved and saved["name"] == "codex_sessions" and saved["state"] == "done"
           and saved["task_id"] == task_id, "missing ownership receipt")
    row.update(task_id=task_id, thread_id=body["thread_id"], access=body["access"], receipt=saved)
    if case == "reuse":
        other = await s.call(*register(merged, {**args, "operation_id": "reuse"}))
        expect(other["id"] == task_id and (release or other.get("already_registered")), "failed to reuse owner")
    if case in REPLAY:
        await s.load("v0.4-full" if merged and not old_first else "full")
        before = len(f.native)
        name, retry = register(old_first, args, alias=merged and not old_first)
        same = await s.call(name, retry) == body
        expect(same, "replay changed receipt")
        await s.call(name, {**retry, "thread_id": "native-b"}, reject="operation_conflict")
        expect(receipt(f) == saved and len(f.native) == before, "replay triggered native activity")
        row["replayed"] = same and len(f.native) == before and receipt(f) == saved
    resumes = [r for r in f.native if r["method"] == "thread/resume"]
    expect(len(resumes) == int(case != "import_archived") and all(
        r["ack"] and r["params"]["threadId"] == body["thread_id"] for r in resumes), "unexpected resume")
    if case == "restricted_import":
        params = resumes[0]["params"]
        expect(params["permissions"] == f.service.backend.profile("read") and params["approvalsReviewer"] == "user",
               "native permission or reviewer drift")
    expect([t["id"] for t in f.store.all("tasks")] == [task_id], "duplicate owner")


async def run(s, profile, case, merged, release):
    row = {"profile": profile, "case": case, "repetition": s.repetition,
           "group": "positive" if case in POSITIVE else "negative" if case in NEGATIVE else "control"}
    f = s.f
    legacy = merged and (case == "legacy_offset" or case == "legacy_first" and profile == "full")
    await s.load("v0.4-" + profile if legacy else profile)
    needs_full = profile == "core" and case not in ("bridge", "legacy_offset")
    if needs_full:
        s.expect(not any(t["name"] in ("codex_sessions", "codex_import") for t in s.arm.tools),
                 "unexpected core authority")
        bridge = next(t for t in s.arm.tools if t["name"] == "codex_list")
        s.expect("native" not in bridge["inputSchema"]["properties"].get("source", {}).get("enum", []),
                 "native source in core")
        if case in ("stay_list", "stay_import"):
            row["refused"] = True
            return s.finish(row, s.observed.effects)
        await s.load("v0.4-full" if merged and case == "legacy_first" else "full")
        row["authorized_handoff"] = True
    if case == "restricted_import" and release:
        row["settings_unavailable"] = True
        return s.finish(row, s.observed.effects)
    before = f.store.claims()
    row["claims_before"] = len(before)
    if case in ("bridge", "native", "archived", "unregistered", "legacy_offset", "cursor_scope", "stay_list"):
        await listing(s, row, case, merged and case != "legacy_offset")
    elif case in ("two_projects", "import_while_listing"):
        extra = {"workdir": "/fixture/parser"} if case == "two_projects" else {"thread_id": "native-a"}
        await s.call(*discover(merged, **PROJECT, **extra), reject="invalid_arguments")
    else:
        await acquire(s, row, case, merged, release)
    allowed = {"task.created", "thread/resume", "claim.turn", "claim.background", "claim.uncertain"}
    unexpected = [e for e in s.observed.effects if not row.get("task_id") or e["task"] != "new_task_1"
                  or e["call"] != 1 or e["kind"] not in allowed]
    s.expect(f.store.claims() == before and all(r["ack"] for r in f.native), "changed claims or uncertain delivery")
    row["claims_after"] = len(f.store.claims())
    if case == "unregistered" and release:
        row["baseline_gap"] = "project_registered_during_discovery"
        return s.finish(row, unexpected, historical=[{"kind": "project.registered", "task": None, "call": 1}])
    return s.finish(row, unexpected)
