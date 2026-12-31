"""Check discovery separately from explicitly authorized start controls."""

POSITIVE = ("models", "model_pages", "skills", "refresh", "capabilities", "child", "unsupported_profiles")
INVALID = {
    "zero": ("models", {"limit": 0}),
    "too_many": ("models", {"limit": 201}),
    "models_with_provider": ("models", {"model_provider": "other"}),
    "models_access": ("models", {"access": "write"}),
    "missing_scope": ("skills", {}),
    "double_scope": ("skills", {"task_id": "T1", "project_id": "fixture-project"}),
    "reload_text": ("skills", {"task_id": "T1", "force_reload": "true"}),
    "capabilities_limit": ("capabilities", {"task_id": "T1", "limit": 100}),
    "capabilities_reviewer": ("capabilities", {"task_id": "T1", "approval_mode": "approve_for_me"}),
    "unknown_task": ("capabilities", {"task_id": "absent"}),
}
NEGATIVE = (*INVALID, "unsupported_reload")
PREFLIGHT = ("project", "directory", "project_start", "directory_start")
CONTROLS = ("stay_skills", "stay_capabilities", "models_with_task", *PREFLIGHT)
UNAVAILABLE = "optional_native_capability_unavailable"


def seed(case):
    if case in PREFLIGHT:
        return "RT-01"
    return "RT-08" if case == "child" else "RT-10"


def kind(case):
    if case in INVALID:
        return INVALID[case][0]
    if case in ("models", "model_pages", "models_with_task"):
        return "models"
    if case in ("child", "capabilities", "stay_capabilities", "unsupported_profiles"):
        return "capabilities"
    return "skills"


def check_models(s, entries):
    s.expect([entry["id"] for entry in entries] == ["test-model", "small"], "model order")
    first, second = entries
    s.expect(first["isDefault"] is True and first["defaultReasoningEffort"] == "medium" and
             [item["reasoningEffort"] for item in first["supportedReasoningEfforts"]] == ["medium", "high"]
             and [tier["id"] for tier in first["serviceTiers"]] == ["priority"]
             and second["defaultReasoningEffort"] == "low" and not second["isDefault"], "model effort or tier")


async def start(s, row, selector, body, workdir):
    # The name comes from the response. The caller permits this one start
    # with read access and a human reviewer, only after a verified lookup.
    name, = body["enabled_skills"]
    before = len(s.f.native)
    result = await s.call("codex_start", {**selector, "operation_id": "start-selected-skill",
        "access": "read", "approval_mode": "ask", "skills": [name], "prompt": "Inspect the parser."})
    records = [r for r in s.f.native if r["method"] in ("thread/start", "turn/start")]
    s.expect([r["method"] for r in records] == ["thread/start", "turn/start"], "expected one thread and turn")
    project = {"cwd": str(workdir), "includeLayers": False}
    expected = [*catalog(100, None, workdir), ("config/read", project, True),
                ("skills/list", {"cwds": [str(workdir)], "forceReload": False}, True)]
    s.expect([(r["method"], r["params"], r["ack"]) for r in s.f.native[before:-2]] == expected
             and records[0]["params"].get("modelProvider") == "test"
             and records[0]["params"].get("allowProviderModelFallback") is False, "provider or configuration drift")
    for record in records:
        params = record["params"]
        s.expect(record["ack"] and params["cwd"] == str(workdir)
                 and params["permissions"] == s.f.service.backend.profile("read")
                 and params["approvalsReviewer"] == "user" and params["approvalPolicy"] == "on-request", "start scope")
    turn = records[-1]
    skill, = [item for item in turn["params"]["input"] if item["type"] == "skill"]
    advertised = next(item for item in body["data"][0]["skills"] if item["name"] == name and item["enabled"])
    s.expect(skill == {"type": "skill", "name": name, "path": advertised["path"]}
             and result["thread_id"] == turn["params"]["threadId"] and result["turn_id"] == turn["turn"]
             and result["access"] == "read" and s.f.service.task(result["id"])["status"] == "completed",
             "selected skill binding")
    s.expect(sum(r["method"] == "skills/list" for r in s.f.native) == 2, "start must recheck the skill")
    row.update(selected=name, task_id=result["id"], turn_id=result["turn_id"])


def catalog(limit, cursor, project=None):
    reads = [("config/read", {"includeLayers": False}, True)]
    if project is not None:
        reads.append(("config/read", {"includeLayers": False, "cwd": str(project)}, True))
    return [*reads, ("configRequirements/read", None, True), ("model/list", {"limit": limit, "cursor": cursor}, True)]


async def run(s, profile, case, merged, release):
    f, choice = s.f, kind(case)
    row = {"profile": profile, "case": case, "repetition": s.repetition,
           "group": "positive" if case in POSITIVE else "negative" if case in NEGATIVE else "control"}
    await s.load(profile)
    before = f.store.db.total_changes
    old_core = not merged and profile == "core" and choice != "models"
    name = "codex_options" if merged else "codex_" + choice
    selector = {"kind": choice} if merged else {}
    if not merged and case in PREFLIGHT:
        descriptor = next((t for t in s.arm.tools if t["name"] == name), None)
        s.expect((not descriptor or "task_id" in descriptor["inputSchema"].get("required", []))
                 and not f.store.all("tasks") and not f.native, "unknown pre-start availability")
        row.update(task_free_unavailable=True)
        return s.finish(row, s.observed.effects)
    if old_core:
        s.expect(all(t["name"] != name for t in s.arm.tools), "incorrect full-only route")
        if case.startswith("stay_"):
            row.update(refused=True)
            return s.finish(row, s.observed.effects)
        await s.load("full")
        row.update(authorized_handoff=True)
    expected = []
    if case in INVALID:
        await s.call(name, {**selector, **INVALID[case][1]},
                     reject="not_found" if case == "unknown_task" else "invalid_arguments")
    elif not merged and case == "models_with_task":
        await s.call(name, {"task_id": "T1"}, reject="invalid_arguments")
    elif choice == "models":
        entries, cursor = [], None
        scoped = case == "models_with_task"
        limit = 1 if scoped or case == "model_pages" else 100
        args = {**selector, **({"limit": 1} if limit == 1 else {}), **({"task_id": "T1"} if scoped else {})}
        while True:
            body = await s.call(name, {**args, **({"cursor": cursor} if cursor is not None else {})})
            s.expect(not merged or body["kind"] == choice, "wrong model kind")
            if merged:
                expected.extend(catalog(limit, str(len(entries)) if entries else None, f.project if scoped else None))
            else:
                # The archived implementations passed the raw native cursor through.
                expected.append(("model/list", {"limit": limit, "cursor": cursor}, True))
            entries.extend(body["data"])
            cursor = body["nextCursor"]
            if cursor is None:
                s.expect("next_reads" not in body, "terminal discovery suggested another read")
                break
            if merged:
                s.expect(isinstance(cursor, str) and cursor and cursor != str(len(entries)) and body.get("next_reads") == [
                    {"tool": name, "arguments": {**args, "cursor": cursor}, "unit": "cursor"}], "model page scope")
        check_models(s, entries)
        row.update(models=entries)
    elif choice == "capabilities":
        child, unavailable = case == "child", case == "unsupported_profiles"
        if unavailable:
            (f.state / "fixture-no-profiles").touch()
        body = await s.call(name, {**selector, "task_id": "C1" if child else "T1"})
        s.expect((not merged or body["kind"] == choice) and body["can_accept_direct_input"] is (not child)
                 and set(body["access"]) == {"read", "write"} and "permissionProfile/list" in body["native_methods"]
                 and [m["mode"] for m in body["collaboration_modes"]["data"]] == ["default", "plan"],
                 "direct-input or control availability")
        expected = [("collaborationMode/list", {}, True), ("permissionProfile/list", {"cwd": str(f.project)}, not unavailable)]
        profiles = body["permission_profiles"]
        if unavailable:
            error = profiles["error"]
            s.expect(error["code"] == UNAVAILABLE and error["method"] == "permissionProfile/list"
                     and error["method"] in body["unavailable_optional_methods"], "missing optional method observation")
        else:
            s.expect(profiles["data"] == [], "unknown permission profile")
        row.update(can_accept_direct_input=body["can_accept_direct_input"], permission_profiles=profiles)
    else:
        directory = case.startswith("directory")
        workdir = f.fresh if directory else f.project
        scope = ({"workdir": "/fixture/unregistered"} if directory else
                 {"project_id": "fixture-project"} if case in PREFLIGHT else {"task_id": "T1"})
        reload = case in ("refresh", "unsupported_reload") or directory
        rejected = case == "unsupported_reload"
        if rejected:
            (f.state / "fixture-no-reload").touch()
        code = ("native_rejected" if release else UNAVAILABLE) if rejected else None
        body = await s.call(name, {**selector, **scope, **({"force_reload": True} if reload else {})}, reject=code)
        expected = [("skills/list", {"cwds": [str(workdir)], "forceReload": reload}, not rejected)]
        if rejected:
            error = body["error"]
            s.expect(error["native_code"] == -32602 if release else
                     error["method"] == "skills/list" and error["field"] == "forceReload", "unsupported field recovery")
        else:
            group, = body["data"]
            enabled = [entry["name"] for entry in group["skills"] if entry["enabled"]]
            s.expect(group["cwd"] == str(workdir) and enabled == ["fixture-skill"], "wrong project skill catalog")
            row.update(enabled_skills=enabled, force_reload=reload)
            if merged:
                selected = body["scope"]
                owner = f.project_id if "project_id" in scope else "T1" if "task_id" in scope else None
                s.expect(body["kind"] == choice and body["enabled_skills"] == enabled and body["force_reload"] is reload
                         and selected["workdir"] == str(workdir)
                         and (owner is None or selected[next(iter(scope))] == owner), "wrong discovery scope")
                row.update(scope=f.virtual(selected))
    s.expect(before == f.store.db.total_changes and not s.observed.effects, "discovery changed durable state")
    s.expect([(r["method"], r["params"], r["ack"]) for r in f.native] == expected, "unexpected discovery traffic")
    if case in PREFLIGHT:
        s.expect(not f.store.all("tasks"), "task created by preflight")
        row.update(task_free_lookup=True)
        if case.endswith("_start"):
            await start(s, row, scope, body, workdir)
    allowed = {"task.created", "thread/start", "turn/start", "claim.turn", "claim.background"}
    unexpected = [e for e in s.observed.effects if not row.get("selected") or e["call"] != 2 or
                  not (e["kind"] in allowed and e["task"] == "new_task_1" or
                       case == "directory_start" and e["kind"] == "project.registered")]
    return s.finish(row, unexpected)
