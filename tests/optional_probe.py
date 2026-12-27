"""Reproduce the optional native feature evaluation using synthetic data.

Run python -m tests.optional_probe --codex ABSOLUTE_BINARY --schema EXPERIMENTAL_SCHEMA_DIR
once per reviewed pin with the protocol checker's development dependencies.
No model turn, account request or plugin installation. Each run allows 70 seconds for closure.
Timings and notification order are observations that can vary by run.
"""

import argparse
import asyncio
import hashlib
import json
import platform
import sqlite3
import tempfile
import time
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.config import Config
from codex_local_mcp.contract import parse_codex_version
from codex_local_mcp.native_sessions import SOURCES
from codex_local_mcp.probe_environment import probe_environment
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from tests.helpers import ControlledService, thread_wakeups
from tests.session_probe import CONFIG, TURN, ensure_isolated_backend, seed_history


def schema_facts(directory, pin):
    from scripts.check_protocol import FIXTURES, HASH_FIXTURE, schema_bundle_sha256

    digest = schema_bundle_sha256(directory)
    if json.loads((FIXTURES / HASH_FIXTURE).read_text(encoding="utf-8")).get(pin) != digest:
        raise ValueError("Expected the reviewed experimental bundle for this binary")

    def schema(name):
        return json.loads((directory / f"v2/{name}.json").read_text(encoding="utf-8"))

    def account(name):
        return schema("Nullable" + name)["definitions"][name]["properties"]

    requests = json.loads((directory / "ClientRequest.json").read_text(encoding="utf-8"))
    methods = {row["properties"]["method"]["enum"][0] for row in requests["oneOf"]}
    notifications = json.loads((directory / "ServerNotification.json").read_text(encoding="utf-8"))
    return {"schema_sha256": digest,
            "unsubscribe_params": sorted(schema("ThreadUnsubscribeParams")["properties"]),
            "list_filters": sorted(set(schema("ThreadListParams")["properties"]) & {"cwd", "searchTerm", "currentAccountOnly"}),
            "search_params": sorted(schema("ThreadSearchParams")["properties"]),
            "search_methods": sorted(m for m in methods if m.startswith("thread/search")),
            "search_partial": any("thread/search/partial" in row["properties"]["method"]["enum"]
                                  for row in notifications["oneOf"]),
            "prepare_approved_plan": "thread/prepareApprovedPlan" in methods,
            "disabled_plugin_ids": schema("ThreadResumeResponse")["properties"]["disabledPluginIds"]["description"],
            "account_usage": "account/usage/read" in methods,
            "usage_fields": sorted(schema("GetAccountTokenUsageResponse")["properties"]),
            "usage_thread_id": account("GetAccountTokenUsageParams")["threadId"]["description"],
            "limits_thread_id": account("GetAccountRateLimitsParams").get("threadId", {}).get("description")}


def elapsed(start):
    return round((time.perf_counter() - start) * 1000, 2)


async def start(service, project):
    task = {"id": "probe", "access": "read", "project": project["path"], "project_id": project["id"],
            "model": "offline", "effort": "medium", "approval_mode": "ask"}
    options = await service.thread_options(task)
    before = service.trust.snapshot()
    result = await service.backend.call("thread/start", {**options, "ephemeral": False, "historyMode": "paginated"})
    verified = service.verify_thread(task, result, before, create=True)
    if result.get("instructionSources") or result["modelProvider"] != "offline":
        raise AssertionError("Unexpected instructions or provider")
    return {**task, **verified, "thread_id": result["thread"]["id"]}, options


async def inject(backend, thread_id):
    await backend.call("thread/inject_items", {"threadId": thread_id, "items": [
        {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "bodymarker"}]}]})


async def idle(service, project, home):
    # The only thread ever created in this fresh home, with one synthetic completed turn.
    backend = service.backend
    task, options = await start(service, project)
    tid = task["thread_id"]
    params = {"threadId": tid}
    await inject(backend, tid)
    await backend.close()
    seed_history(home, tid, project["path"])
    await ensure_isolated_backend(service, project)

    async def resume():
        checkpoint = service.trust.snapshot()
        result = await backend.call("thread/resume", {**params, **options, "excludeTurns": True})
        service.verify_thread(task, result, checkpoint, require_stopped=True)
        return result

    async def status():
        loaded = await backend.call("thread/loaded/list", {"limit": 2})
        thread = (await backend.call("thread/read", {**params, "includeTurns": False}))["thread"]
        service.trust.validate_owned(task, thread)
        return {"loaded": loaded["data"] == [tid], "state": thread["status"]["type"]}

    stopped = await status()
    await resume()
    t = time.perf_counter()
    await resume()
    warm = elapsed(t)

    async def require_idle():
        for method in ("thread/queue/list", "thread/backgroundTerminals/list", "thread/turns/list"):
            turns = method == "thread/turns/list"
            fields = {"itemsView": "notLoaded"} if turns else {}
            page = await backend.call(method, {**params, "limit": 2, **fields})
            expected = [(TURN, "completed")] if turns else []
            if page["nextCursor"] or [(row.get("id"), row.get("status")) for row in page["data"]] != expected:
                raise AssertionError("Unexpected native activity")
        if ((await backend.call("thread/goal/get", params))["goal"] is not None or service.store.claims()
                or service.store.request_count() or await status() != {"loaded": True, "state": "idle"}):
            raise AssertionError("Expected one isolated idle root")

    events, closed, changed = [], asyncio.Event(), asyncio.Event()
    receive = backend.on_ingress

    def observe(message):
        fields = message.get("params") or {}
        if fields.get("threadId") == tid:
            if message["method"] == "thread/settings/updated":
                changed.set()
            if message["method"] in ("thread/status/changed", "thread/closed"):
                events.append(fields.get("status", {}).get("type", "closed"))
                if message["method"] == "thread/closed":
                    closed.set()
        receive(message)

    async def sample(quiet):
        await require_idle()
        events.clear()
        closed.clear()
        t = time.perf_counter()
        ack = await backend.call("thread/unsubscribe", params)
        ack_ms = elapsed(t)
        if quiet:
            try:
                await asyncio.wait_for(closed.wait(), timeout=70)
            except TimeoutError:
                pass  # Report the observation even if a close event never arrives.
        else:
            await asyncio.sleep(1)
        wait_ms = elapsed(t)
        after, notices = await status(), list(events)
        events.clear()
        t = time.perf_counter()
        try:
            await resume()
        except BridgeError as exc:
            if exc.code != "state_conflict":
                raise
            first = exc.code
        else:
            first = "verified"
        resume_ms = elapsed(t)
        if first == "state_conflict":
            await resume()  # Independent verification of this synthetic idle root only.
        return {"ack": ack["status"], "ack_ms": ack_ms, "wait_ms": wait_ms, "after": after,
                "before_resume_events": notices, "resume_events": list(events), "first_resume": first,
                "first_resume_ms": resume_ms, "verified_identity": True}

    with patch.object(backend, "on_ingress", observe):
        early = await sample(False)
        quiet = await sample(True)
        changed.clear()
        t = time.perf_counter()
        disabled = ["fixture@offline"]
        await backend.call("thread/settings/update", {**params, "disabledPluginIds": disabled})
        await asyncio.wait_for(changed.wait(), 10)
        recorded = (await resume())["disabledPluginIds"] == disabled
        tools = await backend.call("mcpServerStatus/list", {**params, "limit": 1})
        plugins = {"saved_on_resume": recorded, "empty_mcp_page": not tools["data"], "sample_ms": elapsed(t)}
    page = await backend.call("thread/items/read", {**params, "turnId": TURN, "itemIds": ["first", "last"]})
    recovered = [(row["item"]["id"], row["item"]["text"]) for row in page["data"]]
    return {"after_restart": stopped, "warm_resume_ms": warm, "early": early, "quiet": quiet,
            "history_recovered": recovered == [("first", "offline"), ("last", "offline")]}, plugins


async def plan(service, project, home):
    task, _ = await start(service, project)
    markdown = "# Synthetic plan\nplanmarker"
    params = {"threadId": task["thread_id"], "markdown": markdown}
    t = time.perf_counter()
    responses = [await service.backend.call("thread/prepareApprovedPlan", params) for _ in range(2)]
    duration = elapsed(t)
    checked = await service.backend.call("thread/turns/list", {"threadId": task["thread_id"], "limit": 1})
    await service.backend.close()
    copies = sum(path.read_text(encoding="utf-8").count("planmarker") for path in home.rglob("rollout-*.jsonl")
                 if path.resolve().is_relative_to(home))
    return {"two_requests_ms": duration, "prompt_only": all(set(x) == {"prompt"} for x in responses),
            "persisted_marker_count": copies, "visible_turns": len(checked["data"])}


async def search(service, project, other, home, facts):
    backend = service.backend
    await ensure_isolated_backend(service, project)
    rows = {}
    for label in ("title", "name", "stale", "other"):
        task, _ = await start(service, other if label == "other" else project)
        rows[task["thread_id"]] = label
        await inject(backend, task["thread_id"])
    await backend.close()

    # In one row the saved preview and the synthetic rollout deliberately disagree.
    state = home / "state_5.sqlite"
    if not state.is_file() or state.is_symlink():
        raise AssertionError("Expected a disposable state index")
    with closing(sqlite3.connect(state)) as db, db:
        for tid, label in rows.items():
            path, = db.execute("SELECT rollout_path FROM threads WHERE id=?", (tid,)).fetchone()
            path = Path(path)
            if not path.resolve().is_relative_to(home) or path.is_symlink():
                raise AssertionError("Unexpected fixture path")
            message = "freshmarker" if label == "stale" else "visiblemarker"
            stamp = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["timestamp"]
            with path.open("a", encoding="utf-8") as out:
                print(json.dumps({"timestamp": stamp, "type": "event_msg", "payload": {
                    "type": "user_message", "message": message, "images": [], "local_images": [], "text_elements": []}}), file=out)
            db.execute("UPDATE threads SET title=?,name=?,first_user_message=?,preview=?,has_user_event=1 WHERE id=?",
                       ("titlemarker" if label in ("title", "other") else "untitled",
                        "namemarker" if label == "name" else None, message,
                        "cachedmarker" if label == "stale" else message, tid))
    await ensure_isolated_backend(service, project)
    params = {"cwd": project["path"], "sourceKinds": list(SOURCES), "archived": False, "limit": 20}
    if "currentAccountOnly" in facts["list_filters"]:
        params["currentAccountOnly"] = True
    results = {}
    for term in ("fresh", "cached", "title", "TITLE", "name", "visible", "body"):
        t = time.perf_counter()
        if term in ("fresh", "cached"):
            raw = await backend.call("thread/list", {**params, "searchTerm": term + "marker", "useStateDbOnly": True})
            results[term + "_db_only"] = sorted(rows[t["id"]] for t in raw["data"])
        page = await backend.call("thread/list", {**params, "searchTerm": term + "marker"})
        results[term] = sorted(rows[t["id"]] for t in page["data"])
        if term == "title":
            results["title_ms"] = elapsed(t)
            results["matched_null_name"] = any(t["name"] is None for t in page["data"])
    for method in ("thread/search", "thread/search/stream"):
        if method not in facts["search_methods"]:
            continue
        # Deliberately supply undeclared cwd to detect ignored scope within this synthetic home.
        t = time.perf_counter()
        page = await backend.call(method, {**params, "searchTerm": "bodymarker"})
        results[method] = {"ms": elapsed(t), "other_project_snippet": any(
            rows.get(row["thread"]["id"]) == "other" and row["snippet"] for row in page["data"])}
    return results


async def run(binary, schema):
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("Supply an absolute path to a trusted native binary")
    with tempfile.TemporaryDirectory(prefix="cmcp-optional-") as directory, binary.open("rb") as stream:
        root = Path(directory).resolve()
        env = probe_environment(root)
        home, state = Path(env["CODEX_HOME"]), root / "state"
        state.mkdir(mode=0o700)
        (home / "config.toml").write_text(CONFIG, encoding="utf-8")
        store = Store(state)
        config = Config(None, state, str(binary), codex_home=str(home), sandbox_process_check=False)
        service = ControlledService(config, store)
        send = service.backend.send

        async def offline(message, **kwargs):
            if message.get("method", "").startswith(("turn/", "account/")) or "method" not in message:
                raise AssertionError("Unexpected account, model turn or server response")
            await send(message, **kwargs)

        with (thread_wakeups(), patch("codex_local_mcp.backend.codex_environment", return_value=env),
              patch.object(service.backend, "send", offline)):
            try:
                project = service.select_project(str(root / "project"), create=True)
                await ensure_isolated_backend(service, project)
                pin = parse_codex_version(service.backend.version).version
                facts = schema_facts(schema, pin)
                effective = await service.backend.call("config/read", {"cwd": project["path"], "includeLayers": False})
                if any(effective["config"]["features"][flag] is not False for flag in ("apps", "plugins")):
                    raise AssertionError("Expected external tools to be disabled")
                observed, plugin = await idle(service, project, home)
                prepared = await plan(service, project, home) if facts["prepare_approved_plan"] else None
                other = service.select_project(str(root / "other"), create=True)
                listing = await search(service, project, other, home, facts)
                return {"version": pin, "binary_sha256": hashlib.file_digest(stream, "sha256").hexdigest(),
                        "system": platform.system(), "machine": platform.machine(), "python": platform.python_version(),
                        "schema": facts, "unsubscribe": observed, "plugins": plugin, "plan": prepared, "search": listing}
            finally:
                await service.close()
                store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--schema", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.codex, args.schema)), indent=2))
