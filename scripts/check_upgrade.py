#!/usr/bin/env python3
"""Exercise upgrade and rollback offline. Requires a Git checkout with
the pinned local objects, Python 3.11+ and private broker IPC. All state,
projects, homes, bridge installations and fake native processes are disposable.
"""

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager, closing, suppress
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(REPO))

from codex_local_mcp import __version__, broker
from codex_local_mcp.config import load_config
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION
from codex_local_mcp.probe_environment import probe_environment
from codex_local_mcp.security import BridgeError
from scripts.upgrade_install import BASE, REVISIONS, CheckFailed, Installation, archive_sources, check
from tests import test_mcp
from tests.helpers import temp_root, write_config

FIXTURE = REPO / "tests" / "fixtures" / "audit-v0.3.0"
META = {META_VERSION: MCP_MODERN_VERSION, META_CAPABILITIES: {"extensions": {MCP_TASKS_EXTENSION: {}}}}
TURNS = 51
HISTORICAL_PROFILES = ("full", "core")
BRIDGE_PROFILES = tuple(f"v0.4-{name}" for name in HISTORICAL_PROFILES)
CANDIDATE_PROFILES = ("full", "core")


def snapshot(old, fake, version="0.3.0"):
    archive_sources(old, version)
    # Instrument only a disposable copy of the test double. Record method and
    # target, never input. Withhold a steering reply after the native read.
    fixture = (old / "tests" / "fake_codex.py").read_text(encoding="utf-8")
    # The archived double omitted environment and sandbox fields required
    # by the pinned protocol. Complete only the disposable native reply.
    if version != "0.5.0":
        fixture = fixture.replace('"cliVersion": "0.167.0"', '''"cliVersion": "0.167.0",
            "environments": [{"environmentId": "local", "cwd": thread["options"]["cwd"],
                "runtimeWorkspaceRoots": thread["options"]["runtimeWorkspaceRoots"]}]
                if thread["id"] in loaded else None''')
        fixture = fixture.replace('"sandbox": {"type": "readOnly"}', '''"sandbox": (
                {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
                 "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}
                if p["permissions"].startswith("local_mcp_write_")
                else {"type": "readOnly", "networkAccess": False})''')
    # The historical doubles identify their sessions as provider "test".
    # Supply the matching 0.167 configuration and explicit absence of managed
    # policy in the disposable reader, leaving old tasks and receipts intact.
    settings = '                result = {"config": {"mcp_servers": {"unrelated": {"enabled": True}}}, "origins": {}}'
    check(fixture.count(settings) == 1, "Missing archived provider configuration boundary")
    fixture = fixture.replace(settings, '''                result = {"config": {"model_provider": "test",
                    "mcp_servers": {"unrelated": {"enabled": True}}}, "origins": {}}
            elif method == "configRequirements/read":
                assert p is None
                result = {"requirements": None}''')
    anchor = '            if method == "initialized":'
    check(fixture.count(anchor) == 1, "Missing fake native message boundary")
    fake.write_text(fixture.replace(anchor, '''
            if method in ("thread/start", "turn/start", "review/start", "turn/steer", "turn/interrupt"):
                with Path("writes").open("a", encoding="utf-8") as log:
                    print(json.dumps([method, p.get("threadId"), p.get("turnId", p.get("expectedTurnId"))]), file=log)
            if method == "turn/steer":
                continue
''' + anchor), encoding="utf-8")


def writes(state):
    log = state / "writes"
    return [json.loads(line) for line in log.read_bytes().splitlines()] if log.exists() else []


def launch(source, config):
    cli = source.command if isinstance(source, Installation) else [sys.executable, str(source / "server.py")]
    return [*cli, "--config", str(config)]


def command(source, config, action, *options):
    run = subprocess.run([*launch(source, config), action, *options],
        cwd=config.parent, stdin=subprocess.DEVNULL, capture_output=True, timeout=25)
    check(run.returncode == 0, f"Operator command failed ({action})")
    return json.loads(run.stdout)


@asynccontextmanager
async def owner(source, config, version):
    # Own the actual broker process even if the first frontend fails to start.
    process = await asyncio.create_subprocess_exec(*launch(source, config), "broker",
        cwd=config.parent, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    ready = False
    try:
        settings = load_config(config)
        async with asyncio.timeout(15):
            while True:
                check(process.returncode is None, "Broker exited during startup")
                try:
                    health = await broker.read_health(settings)
                    break
                except (FileNotFoundError, ConnectionRefusedError):
                    await asyncio.sleep(0.05)
        check(health["pid"] == process.pid and health["bridge_version"] == version
              and health["schema_version"] == 11, "Unexpected broker identity")
        ready = True
        yield
    finally:
        try:
            stopped = command(source, config, "stop")
            if ready or stopped.get("stopped"):
                check(stopped.get("stopped") and stopped["pid"] == process.pid, "Original broker did not stop")
                check(await asyncio.wait_for(process.wait(), 10) == 0, "Broker shutdown failed")
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await asyncio.wait_for(process.wait(), 10)


async def close_frontend(client):
    try:
        await client.close()
    finally:
        if client.process.returncode is None:
            await client.close(kill=True)


@asynccontextmanager
async def connections(source, state):
    config = state.with_suffix(".toml")
    write_config(config, state, state.parent / "fake.py")
    version = __version__ if source == REPO else "0.3.0"
    baseline = json.loads((FIXTURE / "measurements.json").read_bytes())
    clients = []
    async with owner(source, config, version), AsyncExitStack() as stack:
        with patch.object(test_mcp, "server_script", return_value=str(source / "server.py")):
            selected = CANDIDATE_PROFILES if source == REPO else HISTORICAL_PROFILES
            for profile, advertised in zip(HISTORICAL_PROFILES, selected, strict=True):
                client = test_mcp.Client(config)
                clients.append(client)
                try:
                    hello = await client.start(tool_profile=advertised)
                finally:
                    if hasattr(client, "process"):
                        stack.push_async_callback(close_frontend, client)
                check(hello["result"]["serverInfo"]["version"] == version, "Unexpected frontend version")
                tools = (await client.request("tools/list"))["result"]["tools"]
                if source == REPO:
                    from scripts.upgrade_v040 import check_catalog
                    check_catalog(profile, tools, old=False)
                else:
                    expected = list(baseline["tool_bytes"]) if profile == "full" else baseline["core_names"]
                    check([tool["name"] for tool in tools] == expected, f"Changed {profile} profile")
        yield (*clients, config)


async def task(client, action, **params):
    return await client.request(action, {**params, "_meta": META})


async def failure(client, name, args, expected):
    reply = await client.request("tools/call", {"name": name, "arguments": args})
    if expected == "tool_not_in_profile":
        error = reply["error"]["data"]["error"]
    else:
        result = reply["result"]
        check(result["isError"], f"Expected {name} failure")
        error = result["structuredContent"]["error"]
    check(error["code"] == expected, f"Expected {expected} from {name}")
    return error


async def wait_status(client, task_id, status, *, released=False):
    async with asyncio.timeout(10):
        while True:
            current = await client.tool("codex_get", task_id=task_id)
            if current["status"] == status and (not released or not current["workspace_reserved"]):
                return current
            await client.tool("codex_events", task_id=task_id, after=current["event_cursor"], wait_seconds=1)


def active_fixture(history, running):
    # Model a native owner still serving exactly the original turn on reconnect.
    threads = json.loads(history.read_bytes())
    thread = threads[running["thread_id"]]
    check("modelProvider" not in thread["options"], "Baseline unexpectedly pinned a provider")
    turn = thread["turns"][-1]
    check(turn["id"] == running["turn_id"] and turn["status"] == "inProgress", "Lost the original native turn")
    thread.update(fixture_stale_in_progress=True, fixture_loaded=True, fixture_drive="hold")
    history.write_text(json.dumps(threads), encoding="utf-8")


async def create_handle(full, core, path, prompt, *, key="request_id"):
    work = await core.tool("codex_projects", action="create", path=str(path))
    args = {"project_id": work["id"], "prompt": prompt, key: path.name}
    created = (await task(full, "tools/call", name="codex_start", arguments=args))["result"]
    check(created["resultType"] == "task", "Expected a baseline execution handle")
    return created["taskId"], args, await core.tool("codex_start", **args)


async def prepare(old, base, backup, *, connect=connections, enrich=None):
    state = base / "original"
    canonical = isinstance(old, Installation) and old.version == "0.5.0"
    key = "operation_id" if canonical else "request_id"
    async with connect(old, state) as (full, core, config):
        project = await full.tool("codex_projects", action="create", path=str(base / "expired"))
        expired = {"project_id": project["id"], "operation_id": "expired", "prompt": "echo"}
        completed = await core.tool("codex_start", **expired)
        await wait_status(core, completed["id"], "completed", released=True)
    # Age just this fixture receipt, then use the baseline offline prune path.
    with closing(sqlite3.connect(state / "state.sqlite3")) as db, db:
        db.execute("UPDATE operation_times SET updated_at=1 WHERE id='expired'")
    plan = command(old, config, "prune", "--older-than", "1d", "--json")
    check(plan["counts"]["operations"] == 1, "Missing prune candidate")
    command(old, config, "prune", "--apply", "--plan-id", plan["plan_id"], "--json")

    async with connect(old, state) as (full, core, config):
        try:
            await broker.rpc(load_config(config), "ping")
        except BridgeError as exc:
            check(exc.code == "broker_identity_mismatch", "Unexpected mismatch error")
        else:
            raise CheckFailed("Candidate attached to old broker")
        terminal, _, first = await create_handle(full, core, base / "history", "echo", key=key)
        history_id = first["id"]
        await wait_status(core, history_id, "completed")
        result = (await task(core, "tasks/get", taskId=terminal))["result"]
        check(result["status"] == "completed", "Old execution did not complete")
        review_args = {"task_id": history_id, "commit": "a" * 40}
        if isinstance(old, Installation):
            review_args["target"] = "commit"  # v0.3 accepted the redundant field without the selector.
        review = await full.tool("codex_review", **{key: "review"}, **review_args)
        turns = [first["turn_id"], review["turn_id"]]
        await wait_status(core, history_id, "completed")
        for index in range(2, TURNS):
            sent = await core.tool("codex_send", task_id=history_id, prompt="echo", operation_id=f"send-{index}")
            if index == 2:
                follow_up = sent
            turns.append(sent["turn_id"])
            await wait_status(core, history_id, "completed")
        page = await core.tool("codex_history", task_id=history_id, limit=7)
        check([turn["id"] for turn in page["data"]] == turns[:7], "Old history page differs")
        journal = await full.tool("codex_events", task_id=history_id, limit=7, view="compact")

        working, args, running = await create_handle(full, core, base / "active", "hold", key=key)
        project = await full.tool("codex_projects", action="create", path=str(base / "unknown"))
        unknown = {"project_id": project["id"], "operation_id": "lost", "prompt": "disconnect"}
        lost = await failure(core, "codex_start", unknown, "transport_unavailable")
        check(lost["uncertain"], "Lost native write was treated as rejected")
        await wait_status(full, running["id"], "needs_resume")
        refused = (await task(core, "tasks/cancel", taskId=working))["error"]["data"]["error"]
        check(not refused["uncertain"] and refused["code"] in ("state_conflict", "stale_turn")
              and not any(row[0] == "turn/interrupt" for row in writes(state)), "Expected pre-write refusal")
        history = state / "fake-history.json"
        active_fixture(history, running)
        recovered = await full.tool("codex_resume", task_id=running["id"], operation_id="old-resume")
        check(recovered["turn_id"] == running["turn_id"] and recovered["status"] == "running", "Old turn changed")
        extra = await enrich(full, core, base, state, history_id, canonical=canonical) if enrich else {}
        steering = {"task_id": running["id"], "operation_id": "inflight", "prompt": "steer", "mode": "steer",
                    "expected_turn_id": running["turn_id"]}
        steering_name = "codex_send"
        if isinstance(old, Installation):
            # A delegation on the live turn reserves a child until resolved.
            if canonical:
                steering["mode"] = "delegate"
            else:
                steering_name = "codex_delegate"
                del steering["mode"]
        pending = asyncio.create_task(core.request("tools/call", {"name": steering_name, "arguments": steering}))
        try:
            async with asyncio.timeout(10):
                while writes(state)[-1][0] != "turn/steer":
                    check(not pending.done(), "Steering operation finished before backup")
                    await asyncio.sleep(0.02)
            check(writes(state)[-1] == ["turn/steer", running["thread_id"], running["turn_id"]],
                  "In-flight operation targeted a different turn")
            saved = command(old, config, "backup", "--destination", str(backup / "state.sqlite3"), "--json")
            check(saved["integrity_check"] == "ok" and not pending.done(), "Missing in-flight backup")
            shutil.copyfile(history, backup / history.name)
            (backup / history.name).chmod(0o600)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    active_fixture(backup / "fake-history.json", running)
    with offline_database(backup) as db:
        events = [row[0] for row in db.execute("SELECT seq FROM events WHERE task_id=? ORDER BY seq", (history_id,))]
        pin = db.execute("""SELECT id,revision FROM turn_results WHERE task_id=? AND turn_id=?
            AND json_extract(data,'$.status')='completed' ORDER BY revision LIMIT 1""", (history_id, turns[0])).fetchone()
    check(pin, "First terminal evidence missing from the backup")
    check(journal["has_more"] and len(events) > 200, "Missing long baseline event history")
    return dict(canonical=canonical, terminal=terminal, result=result["result"], pin=pin, working=working, args=args,
                running=running, events=events, follow_up=follow_up,
                expired=expired, review_args=review_args, review=review, unknown=unknown,
                steering=steering, steering_name=steering_name, history_id=history_id, turns=turns,
                cursor=page["nextCursor"], journal=journal, **extra)


def offline_database(state):
    wal = state / "state.sqlite3-wal"
    check(not wal.exists() or not wal.stat().st_size, "Uncheckpointed WAL in stopped state")
    return closing(sqlite3.connect((state / "state.sqlite3").as_uri() + "?mode=ro&immutable=1", uri=True))


def layout(state):
    with offline_database(state) as db:
        check(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite integrity failure")
        check(db.execute("PRAGMA user_version").fetchone() == (11,), "Unexpected SQL schema version")
        return (db.execute("SELECT * FROM schema_migrations ORDER BY version").fetchall(),
                db.execute("SELECT * FROM sqlite_master ORDER BY name").fetchall())


def verify_receipts(state, before, upgraded):
    with offline_database(state) as db:
        receipts = {row[0]: row[1:] for row in db.execute("SELECT id,state,fingerprint,result,task_id FROM operations")}
        check(db.execute("SELECT id FROM operation_tombstones").fetchall() == [("expired",)], "Missing tombstone")
        if before is None:
            check(receipts["inflight"][0] == "running" and receipts["lost"][0] == "uncertain", "Missing crash receipts")
            return receipts
        for key, row in before.items():
            expected = ("uncertain", *row[1:]) if key == "inflight" else row
            check(receipts.get(key) == expected, "Prior receipt was changed or lost")
        check(not db.execute("SELECT 1 FROM admissions").fetchall(), "Stale admission after reopen")
        if upgraded:
            key, = (key for key in before if key.startswith("mcp-cancel-"))
            outcome = json.loads(db.execute("SELECT data FROM operation_details WHERE id=?", (key,)).fetchone()[0])
            check(outcome["operation_outcome"]["cancel_attempt"] == 1 and receipts[key + "-1"][0] == "done",
                  "Missing explicit cancellation retry")


async def check_history(client, data, *, restart=False):
    cursor, turns = data["cursor"], data["turns"][:7]
    if restart:
        # The old server handed out raw native offsets. Current history
        # cursors bind the broker, owner and query, including in v0.4 profiles.
        error = await failure(client, "codex_history", {"task_id": data["history_id"], "cursor": cursor, "limit": 7},
                              "cursor_expired")
        check(error["cursor_kind"] == "history" and error["next_steps"], "No history restart guidance")
        first = await client.tool("codex_history", task_id=data["history_id"], limit=7)
        check([turn["id"] for turn in first["data"]] == turns, "History restart skipped the first page")
        cursor = first["nextCursor"]
    while cursor and len(turns) <= len(data["turns"]):
        page = await client.tool("codex_history", task_id=data["history_id"], cursor=cursor, limit=7)
        check(page["data"], "History cursor stopped advancing")
        turns.extend(turn["id"] for turn in page["data"])
        cursor = page["nextCursor"]
    check(not cursor and turns == data["turns"], "History continuation changed")
    page = data["journal"]
    seen = [event["seq"] for event in page["events"]]
    while page["has_more"] and len(seen) < len(data["events"]):
        page = await client.tool("codex_events", task_id=data["history_id"], after=page["cursor"], view="compact", limit=100)
        check(page["events"], "Journal cursor stopped advancing")
        seen.extend(event["seq"] for event in page["events"])
    check(seen[:len(data["events"])] == data["events"], "Journal continuation changed")


def check_terminal(terminal, data, *, upgraded):
    check(terminal["taskId"] == data["terminal"] and terminal["status"] == "completed",
          "Terminal handle lost its identity or completion")
    prior = data["result"]
    result = terminal["result"]
    if not upgraded:
        check(result == prior, "Terminal result changed")
        return
    # v0.3/0.4 returned the original start acknowledgement (often running).
    # v0.5 returns the actual outcome of this handle's immutable first turn.
    old, body = prior["structuredContent"], result["structuredContent"]
    check(not result["isError"] and json.loads(result["content"][0]["text"]) == body
          and all(body[field] == old[field] for field in ("id", "thread_id", "turn_id", "operation_id"))
          and body["status"] == body["turn_status"] == "completed" and body["summary"] == "Fixture summary: echo"
          and (body["result_id"], body["result_revision"]) == data["pin"], "Wrong terminal turn or outcome")


async def check_reopen(source, state, data, *, cancelled=False, bridge=False):
    if bridge:
        # Exercise the original spellings at the last supported boundary.
        from scripts.upgrade_v040 import clients
        archive_sources(source, "0.5.0")
        async with clients(source, state, profiles=BRIDGE_PROFILES) as (full, core, _):
            await replay_legacy(full, core, state, data, upgraded=True)
        return
    async with connections(source, state) as (full, core, _):
        await replay_legacy(full, core, state, data, upgraded=source == REPO, canonical=source == REPO,
                            cancelled=cancelled)
        if source == REPO:
            await recover_active(full, core, state, data)


async def replay_legacy(full, core, state, data, *, upgraded, canonical=False, cancelled=False):
    terminal = (await task(core, "tasks/get", taskId=data["terminal"]))["result"]
    check_terminal(terminal, data, upgraded=upgraded)
    working = (await task(full, "tasks/get", taskId=data["working"]))["result"]
    check(working["status"] == ("cancelled" if cancelled else "working"), "Old working handle changed")
    active = dict(data["args"])
    if canonical and "request_id" in active:
        active["operation_id"] = active.pop("request_id")
    restored = (await task(core, "tools/call", name="codex_start", arguments=active))["result"]
    check(restored["taskId"] == data["working"], "Replay created another handle")
    replay = await core.tool("codex_start", **{**active, "operation_id": "active"})
    check(replay == data["running"], "Start acknowledgement changed")
    if canonical:
        for change in ({"access": "read"}, {"project_id": data["expired"]["project_id"]}, {"prompt": "changed"}):
            await failure(core, "codex_start", {**active, **change}, "operation_conflict")
        follow_up = {"task_id": data["history_id"], "prompt": "echo", "operation_id": "send-2"}
        for selector in ({}, {"mode": "follow_up"}):
            check(await core.tool("codex_send", **follow_up, **selector) == data["follow_up"],
                  "Omitted send mode changed the original receipt")
        await failure(core, "codex_send", {**follow_up, "mode": "delegate"}, "operation_conflict")
    hidden = await core.request("tools/call", {"name": "codex_review", "arguments": data["review_args"]})
    check(hidden["error"]["data"]["error"]["code"] == "tool_not_in_profile", "Core accepted a full-only tool")
    for alias in ({"request_id": "review"}, {"operation_id": "review"}, {"request_id": "review", "operation_id": "review"}):
        if canonical and "request_id" in alias:
            await failure(full, "codex_review", {**data["review_args"], **alias}, "invalid_arguments")
            continue
        check(await full.tool("codex_review", **data["review_args"], **alias) == data["review"], "Review replay changed")
    await failure(full, "codex_review", {**data["review_args"], "operation_id": "review", "commit": "b" * 40},
                  "operation_conflict")
    await failure(core, "codex_start", data["expired"], "operation_expired")
    name, steering = data["steering_name"], data["steering"]
    if canonical and name == "codex_delegate":
        name, steering = "codex_send", {**steering, "mode": "delegate"}
    for client, name, args, code in ((full, "codex_start", data["unknown"], "transport_unavailable"),
                                     (core, name, steering, "operation_uncertain")):
        error = await failure(client, name, args, code)
        check(error["uncertain"] and error["ids"]["operation_id"] == args["operation_id"], "Lost uncertain identity")
        await failure(client, name, {**args, "prompt": "different"}, "operation_conflict")
    await check_history(core, data, restart=upgraded or data["canonical"])
    check(not writes(state), "Receipt replay performed native work")


async def recover_active(full, core, state, data, *, key="operation_id", others=()):
    current = data["running"]
    args = {"project_id": current["project_id"], "prompt": data["args"]["prompt"]}
    blocked = await failure(core, "codex_start", {**args, key: "competing"}, "workspace_busy")
    check(current["id"] in blocked["ids"]["task_ids"], "Lost workspace ownership")
    resumed = await full.tool("codex_resume", task_id=current["id"], operation_id="new-resume")
    check(resumed["status"] == "running" and all(resumed[k] == current[k] for k in ("id", "thread_id", "turn_id")),
          "Wrong task after resume")
    check({claim["family_id"] for claim in resumed["workspace_claims"]} == {current["id"]},
          "Wrong family after resume")
    check(not writes(state), "Recovery replayed a write")
    for client in (full, core, *others):
        reply = await task(client, "tasks/cancel", taskId=data["working"])
        check(reply["result"]["resultType"] == "complete", "Explicit cancellation failed")
    await wait_status(core, current["id"], "interrupted")
    check((await task(core, "tasks/get", taskId=data["working"]))["result"]["status"] == "cancelled",
          "Old handle never observed completion")
    check(writes(state) == [["turn/interrupt", current["thread_id"], current["turn_id"]]], "Wrong interrupt target or count")
    fresh = await core.tool("codex_start", **{**args, key: "fresh", "prompt": "echo"})
    await wait_status(full, fresh["id"], "completed")
    check(fresh["thread_id"] != current["thread_id"] and writes(state)[1:] == [
        ["thread/start", None, None], ["turn/start", fresh["thread_id"], None]], "Fresh work did not start exactly once")
    check_providers(json.loads((state / "fake-history.json").read_bytes()), current["thread_id"], fresh["thread_id"])


def check_providers(threads, resumed, fresh):
    """Require explicit native scope for both a historical owner and a new start."""
    check(all(threads[key]["options"].get("modelProvider") == "test" for key in (resumed, fresh))
          and threads[fresh]["options"].get("allowProviderModelFallback") is False,
          "Missing verified provider or unexpected model fallback")


def digest(state):
    return {name: hashlib.sha256((state / name).read_bytes()).digest() for name in ("state.sqlite3", "fake-history.json")}


def verified_backup(backup):
    check(backup.is_dir() and not backup.is_symlink(), "Unsafe backup directory")
    for path in (backup, backup / "state.sqlite3", backup / "fake-history.json"):
        check(not path.is_symlink() and (path == backup or path.is_file()), "Unsafe backup entry")
        if os.name != "nt":
            check(path.stat().st_uid == os.getuid() and not path.stat().st_mode & 0o077, "Backup is not private")
    layout(backup)
    return digest(backup)


async def exercise(base):
    old, backup = base / "v030", base / "backup"
    snapshot(old, base / "fake.py")
    backup.mkdir(mode=0o700)
    data = await prepare(old, base, backup)
    original = verified_backup(backup)
    schema = layout(backup)
    before = verify_receipts(backup, None, False)
    for label, binary in (("bridge", base / "v050"), ("upgrade", REPO), ("rollback", old), ("readback", old)):
        state = base / label
        source = base / "upgrade" if label == "readback" else backup
        state.mkdir(mode=0o700)
        for name in original:
            shutil.copy(source / name, state)
        check(digest(state) == digest(source), "State copy differs")
        await check_reopen(binary, state, data, cancelled=label == "readback", bridge=label == "bridge")
        check(schema == layout(state), "Changed SQLite layout or migration ledger")
        verify_receipts(state, before, label in ("upgrade", "readback"))
        check(digest(backup) == original, "Backup changed")
    return {"status": "passed", "baseline": BASE, "candidate": __version__, "schema": 11,
            "profiles": list(HISTORICAL_PROFILES), "candidate_profiles": list(CANDIDATE_PROFILES),
            "bridge_profiles": list(BRIDGE_PROFILES), "private_backup": "verified",
            "native": "fixture", "broker_mismatch": "refused", "history_turns": len(data["turns"]),
            "journal_continuation": "passed", "upgrade_history_cursor": "restart", "inflight_after_restart": "uncertain",
            "replayed_writes": 0, "explicit_interrupts": 1, "fresh_turns": 1,
            "rollback_from_backup": "passed", "old_reader_after_cancel": "passed"}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-version", choices=tuple(REVISIONS), default="0.3.0",
                        help="0.3.0 uses source. Installed paths require build, setuptools>=77.0.3, wheel and pip>=22.3.")
    parser.add_argument("--candidate-wheel", type=Path, help="Local candidate wheel matching this checkout (0.4.0 or 0.5.0)")
    args = parser.parse_args(argv)
    if args.candidate_wheel and args.from_version == "0.3.0":
        parser.error("--candidate-wheel requires --from-version 0.4.0 or 0.5.0")
    try:
        with tempfile.TemporaryDirectory(prefix="upgrade-", dir=temp_root()) as directory:
            base = Path(directory).resolve()
            env = dict(probe_environment(base), LANG="C.UTF-8", PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
            with patch.dict(os.environ, env, clear=True), patch.object(tempfile, "tempdir", env["TMPDIR"]):
                if args.from_version != "0.3.0":
                    from scripts.upgrade_v040 import rehearsal
                    report = asyncio.run(asyncio.wait_for(rehearsal(base, args.candidate_wheel, args.from_version), 300))
                else:
                    report = asyncio.run(asyncio.wait_for(exercise(base), 180))
        print(json.dumps(report, sort_keys=True))
        return 0
    except Exception as exc:
        reason = str(exc) if isinstance(exc, CheckFailed) else type(exc).__name__
        print(json.dumps({"status": "failed", "reason": reason}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
