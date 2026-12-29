"""Opt-in account-free session contract check for the two audit binaries.

Run python -m tests.session_probe --codex /absolute/path/to/codex.
The temporary provider has no authentication and no model turn is started.
"""

import argparse
import asyncio
import base64
import hashlib
import json
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable, RpcError
from codex_local_mcp.config import Config
from codex_local_mcp.contract import native_supports, parse_codex_version
from codex_local_mcp.probe_environment import probe_environment
from codex_local_mcp.results import result_size
from codex_local_mcp.security import BridgeError, redact
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService


CONFIG = """
model_provider = "offline"
model = "offline"
model_providers.offline = {name="offline",base_url="http://127.0.0.1:1",wire_api="responses",requires_openai_auth=false}
model_providers.other = {name="other",base_url="http://127.0.0.1:1",wire_api="responses",requires_openai_auth=false}
cli_auth_credentials_store = "file"
mcp_oauth_credentials_store = "file"
check_for_update_on_startup = false
analytics.enabled = false
feedback.enabled = false
# The disposable project has no instructions. Avoid a sandboxed AGENTS.md
# search when testing session metadata on an unprovisioned Windows runner.
project_doc_max_bytes = 0
"""

TURN = "11111111-1111-4111-8111-111111111111"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
URL = "data:image/png;base64," + PNG
COMMAND = "saved command output " * 4096
TOOL = "saved tool output " * 4096


def seed_history(home, thread_id, cwd):
    """Seed the two pins' local index only while the disposable app server is stopped.

    inject_items creates a rollout without a visible user turn. A deterministic
    index fixture lets the real reader exercise output, images and pagination
    without executing a command, invoking a tool or starting a provider turn.
    """
    database = home / "thread_history_1.sqlite"
    if not database.is_file() or database.is_symlink():
        raise AssertionError("Expected a disposable native history index")
    items = [
        {"type": "userMessage", "id": "user", "content": [
            {"type": "text", "text": "offline", "text_elements": []}, {"type": "image", "url": URL}]},
        {"type": "agentMessage", "id": "first", "text": "offline"},
        {"type": "commandExecution", "id": "command", "command": "echo offline", "cwd": cwd,
         "commandActions": [], "status": "completed", "exitCode": 0, "aggregatedOutput": COMMAND},
        {"type": "mcpToolCall", "id": "tool", "server": "offline", "tool": "test", "arguments": {},
         "status": "completed", "result": {"content": [{"type": "text", "text": TOOL}]}},
        {"type": "imageGeneration", "id": "generated", "status": "completed", "result": PNG},
        {"type": "agentMessage", "id": "last", "text": "offline"},
    ]
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("""INSERT INTO thread_turns(thread_id,turn_id,rollout_ordinal,status,first_user_item_id,
            final_agent_item_id,started_at,completed_at,rollout_end_ordinal)
            VALUES(?,?,1,'completed','user','last',1700000000,1700000001,8)""", (thread_id, TURN))
        for ordinal, item in enumerate(items, 2):
            db.execute("""INSERT INTO thread_items(thread_id,turn_id,item_id,rollout_ordinal,created_at_ms,
                item_json,item_type,updated_at_ordinal) VALUES(?,?,?,?,?,?,?,?)""", (
                thread_id, TURN, item["id"], ordinal, 1700000000000, json.dumps(item), item["type"], ordinal))


async def check_history(backend, thread_id):
    """Probe field ignoring explicitly. The bridge gates these options by pin."""
    modern = parse_codex_version(backend.version).version == "0.180.0"
    scope = {"threadId": thread_id, "turnId": TURN}
    flags = {"deferImages": True, "deferOutput": {"commandExecution": True, "mcpToolCall": True}}
    for view in ("notLoaded", "summary"):
        options = {"deferImages": True} if view == "summary" else {}
        headers = await backend.call("thread/turns/list", {"threadId": thread_id, "itemsView": view, "limit": 1, **options})
        header, = headers["data"]
        if header["id"] != TURN or header["itemsView"] != view or bool(header["items"]) != (view == "summary"):
            raise AssertionError("Unexpected native history view")
    if ("metadata" in header) != modern or header.get("metadata") is not None:
        raise AssertionError("Unindexed metadata must be missing or explicitly pending on the reviewed pin")
    anchor = {"type": "item", "itemId": "user"}
    page = await backend.call("thread/items/list", {**scope, "cursor": anchor, "limit": 1, "sortDirection": "asc"})
    first, = page["data"]
    if first["item"]["id"] != "first" or not page["nextCursor"]:
        raise AssertionError("Native item anchor must be exclusive")
    next_page = await backend.call("thread/items/list", {**scope, "cursor": page["nextCursor"], "limit": 1, "sortDirection": "asc"})
    if [entry["item"]["id"] for entry in next_page["data"]] != ["command"]:
        raise AssertionError("Opaque native item cursor did not continue in the same scope")
    try:
        await backend.call("thread/items/list", {**scope, "cursor": {"type": "item", "itemId": "missing"}, "limit": 1})
    except RpcError as exc:
        if exc.error["code"] != -32602:
            raise
    else:
        raise AssertionError("Nonexistent anchor was accepted")
    missing = await backend.call("thread/items/read", {**scope, "itemIds": ["missing"]})
    if missing["data"]:
        raise AssertionError("Native read substituted an unrelated item")
    ids = ["user", "first", "command", "tool", "generated", "last"]
    targeted = {**scope, "itemIds": ids[::-1]}
    original = (await backend.call("thread/items/read", targeted))["data"]
    if ([row["item"]["id"] for row in original] != ids or original[2]["item"]["aggregatedOutput"] != COMMAND
            or original[3]["item"]["result"]["content"][0]["text"] != TOOL):
        raise AssertionError("Saved outputs or canonical item order were lost")
    deferred = {}
    for method, params in (("thread/items/list", {**scope, "limit": len(ids)}), ("thread/items/read", targeted)):
        data = (await backend.call(method, {**params, **flags}))["data"]
        if [row["item"]["id"] for row in data] != ids:
            raise AssertionError("Deferral changed the selected items")
        deferred[method] = []
        for index, field in ((2, "aggregatedOutput"), (3, "result")):
            row = data[index]
            if row.get("outputDeferred"):
                if not modern or row["item"].get(field):
                    raise AssertionError("Unexpected deferred-output marker")
                deferred[method].append(row["item"]["type"])
            elif row["item"][field] != original[index]["item"][field]:
                raise AssertionError("Missing output without a deferral marker")
        for item, index, key, expected in ((data[0]["item"]["content"][1], 1, "url", URL),
                                            (data[4]["item"], 0, "result", PNG)):
            if modern:
                ref = item["imageRef"]
                source = {**scope, "itemId": ref["itemId"], "index": ref["index"]}
                if ref["turnId"] != TURN or ref["index"] != index or key in item:
                    raise AssertionError("Invalid deferred image reference")
                if ref.get("sourceKey") is not None:
                    source["sourceKey"] = ref["sourceKey"]
                item = await backend.call("thread/images/read", source)
            if item[key] != expected:
                raise AssertionError("Native image content was not recoverable")
    if modern:
        metadata = await backend.call("thread/metadata/list", {**scope, "limit": 1})
        if metadata["data"] or metadata["unavailableTurnIds"] != [TURN]:
            raise AssertionError("Missing metadata was confused with a complete empty page")
    else:
        for method, options in (("thread/metadata/list", {"limit": 1}), ("thread/images/read", {"itemId": "user", "index": 1})):
            if native_supports(backend, method):
                raise AssertionError("Unreviewed reader was enabled on the minimum pin")
            try:
                await backend.call(method, {**scope, **options})
            except OptionalCapabilityUnavailable:
                continue
            raise AssertionError("An absent reader became available without review")
    return {"canonical_read": True, "exclusive_anchor_and_cursor": True, "missing_item_empty": True,
            "metadata": "pending" if modern else "unsupported", "images": "round_trip" if modern else "inline",
            "saved_output_recovered": True, "deferred_output_types": deferred}


async def ensure_isolated_backend(service, project):
    await service.ensure_backend()
    effective = await service.backend.call("config/read", {"cwd": project["path"], "includeLayers": False})
    limit = effective["config"].get("project_doc_max_bytes")
    if type(limit) is not int or limit != 0:
        raise AssertionError("Project instruction discovery must be disabled in the temporary probe home")


async def check_provider(service, project):
    """Probe real option handling without submitting any model input."""
    await ensure_isolated_backend(service, project)
    backend = service.backend
    modern = parse_codex_version(backend.version).version == "0.180.0"
    if native_supports(backend, "model/list", "modelProvider") is not modern:
        raise AssertionError("Wrong model-provider negotiation")
    first = await service.models(limit=1)
    second = await service.models(cursor=first["nextCursor"], limit=1)
    if not first["nextCursor"] or first["data"][0]["id"] == second["data"][0]["id"]:
        raise AssertionError("Native model pagination did not advance")
    try:
        missing = await backend.call("model/list", {"limit": 1, "modelProvider": "missing"})
    except RpcError as exc:
        if not modern or exc.error.get("data", {}).get("type") != "modelProviderNotConfigured":
            raise
    else:
        if modern or missing["data"] != first["data"]:
            raise AssertionError("Unexpected unknown-provider behavior")
    for mode in ("ask", "approve_for_me"):
        task = {"id": "provider-" + mode, "access": "read", "project": project["path"], "project_id": project["id"],
                "model": "offline", "effort": "medium", "approval_mode": mode, "native_model_provider": "other"}
        options = await service.thread_options(task)
        before = service.trust.snapshot()
        reply = await backend.call("thread/start", {**options, "modelProvider": "other",
            "allowProviderModelFallback": False, "ephemeral": False, "historyMode": "paginated"})
        fields = service.verify_thread(task, reply, before, create=True)
        if fields["approval_mode"] != mode or fields["native_model_provider"] != "other":
            raise AssertionError("Effective native reviewer or provider changed")
    source = service.lifecycle.create({**task, **fields, "status": "idle", "thread_id": reply["thread"]["id"]})
    service.trust.grant(source)
    try:
        scoped = await service.models(task_id=source["id"], limit=1)
    except BridgeError as exc:
        if modern or exc.code != "scope_unverified":
            raise
    else:
        if not modern or not scoped.get("nextCursor"):
            raise AssertionError("The bridge selected an unverified provider catalog")
        more = await service.models(task_id=source["id"], cursor=scoped["nextCursor"], limit=1)
        if scoped["data"][0]["id"] == more["data"][0]["id"]:
            raise AssertionError("Provider-scoped paging did not advance")
    # No turn was ever submitted. A stale interrupt must never start one.
    try:
        await backend.call("turn/interrupt", {"threadId": source["thread_id"], "turnId": TURN})
    except RpcError as exc:
        refused = exc.error["code"]
    else:
        raise AssertionError("Native server accepted cancellation of a nonexistent turn")
    return {"explicit_reviewers": ["ask", "approve_for_me"], "paging": True, "provider_scoped": modern,
            "unknown_provider": "rejected" if modern else "ignored", "inactive_interrupt": refused}


async def history_page(service, args, **options):
    """Use the broker's tool dispatch and redaction, following the public links."""
    page = redact(await dispatch(service, "codex_history", {**args, **options}))
    if page["source"] in ("turns", "items") and any(result_size(row) > 16384 for row in page["data"]):
        raise AssertionError("A history preview exceeded the record budget")
    return page


async def rejected(service, args, code):
    try:
        await history_page(service, args)
    except BridgeError as exc:
        if exc.code != code:
            raise
    else:
        raise AssertionError(f"History selection should have failed with {code}")


async def recover(service, link, item, *, index=None):
    binary = index is not None
    pieces, offset = [], 0
    while True:
        page = await history_page(service, link)
        row, = page["data"]
        if (page["source"] != ("image" if binary else "item") or row["id"] != item or row["turnId"] != TURN
                or row["format"] != ("base64" if binary else "json") or row["offset"] != offset
                or row["offset_unit"] != ("bytes" if binary else "characters") or not row["chunk"]):
            raise AssertionError("History content changed identity, encoding or offset")
        piece = base64.b64decode(row["chunk"], validate=True) if binary else row["chunk"]
        pieces.append(piece)
        offset += len(piece)
        if page["nextCursor"] is None:
            if row["next_offset"] is not None:
                raise AssertionError("Missing history content continuation")
            break
        if row["next_offset"] != offset:
            raise AssertionError("Non-contiguous history content")
        link = {**link, "cursor": page["nextCursor"]}
    raw = b"".join(pieces) if binary else "".join(pieces).encode()
    if len(raw) != row["total_bytes"] or hashlib.sha256(raw).hexdigest() != row["sha256"]:
        raise AssertionError("History content digest mismatch")
    if binary:
        if row["mime_type"] != "image/png" or row["index"] != index or raw != base64.b64decode(PNG):
            raise AssertionError("Wrong saved image bytes or content index")
        return row["sha256"]
    value = json.loads(raw)
    if value["turnId"] != TURN or value["item"]["id"] != item or row["total_chars"] != offset:
        raise AssertionError("Wrong saved output")
    return value["item"]


async def check_bridge_history(service, project, source):
    """Persist the previously verified owner, without loading it or granting live authority."""
    backend = service.backend
    modern = parse_codex_version(backend.version).version == "0.180.0"
    task = service.lifecycle.create({**source, "status": "needs_resume", "turn_id": None, "archived": False})
    args = {"task_id": task["id"]}
    before = service.store.db.total_changes
    calls = []
    send = backend.send

    async def observe(message, **kwargs):
        method, params = message.get("method"), message.get("params", {})
        calls.append((method, params))
        allowed = ("thread/read", "thread/turns/list", "thread/items/list", "thread/items/read")
        if ((method not in allowed and not (modern and method == "thread/images/read"))
                or params.get("threadId") != task["thread_id"]
                or method == "thread/read" and params.get("includeTurns") is not False
                or method.startswith(("thread/items/", "thread/images/")) and params.get("turnId") != TURN
                or not modern and ("deferImages" in params or "deferOutput" in params)):
            raise AssertionError(f"Unexpected RPC during scoped passive history: {method}")
        await send(message, **kwargs)

    def sent(method):
        return [params for name, params in calls if name == method]

    with patch.object(backend, "send", observe):
        await rejected(service, {**args, "kind": "turns", "turn_id": TURN}, "invalid_arguments")
        if calls:
            raise AssertionError("An inapplicable filter reached the native reader")
        turn, = (await history_page(service, args))["data"]
        if (not sent("thread/read") or turn["id"] != TURN or turn["logical_turn_id"] != TURN or turn["metadata"] is not None
                or "items_read" not in turn["limitation"] or turn["items_read"]["turn_id"] != TURN):
            raise AssertionError("Missing metadata did not offer the original items for the exact turn")
        items = turn["items_read"]
        await rejected(service, {**items, "turn_id": "missing"}, "not_found")
        if sent("thread/items/list") or sent("thread/items/read"):
            raise AssertionError("Unknown turn reached the item reader")
        first = await history_page(service, items, limit=1)
        user, = first["data"]
        after = await history_page(service, user["after"], limit=1)
        agent, = after["data"]
        remaining = await history_page(service, items, cursor=after["nextCursor"])
        command, tool, generated, last = remaining["data"]
        if ([r["item"]["id"] for r in (user, agent, command, tool, generated, last)]
                != ["user", "first", "command", "tool", "generated", "last"] or remaining["nextCursor"] is not None):
            raise AssertionError("Public anchor or cursor skipped, repeated or reordered saved items")
        listing, forward, reverse, continuation = sent("thread/items/list")
        if (not first["nextCursor"] or forward["cursor"] != {"type": "item", "itemId": "user"}
                or reverse["cursor"] != {"type": "item", "itemId": "first"} or reverse["sortDirection"] != "desc"
                or reverse["limit"] != 1 or not isinstance(continuation["cursor"], str)
                or continuation["cursor"] == after["nextCursor"]):
            raise AssertionError("Missing native anchor, reverse adjacency check or opaque continuation")
        if modern and any(not p["deferImages"] or p["deferOutput"] != {"commandExecution": True, "mcpToolCall": True}
                          for p in (listing, continuation)):
            raise AssertionError("Modern listing omitted the native deferral options")
        for entry in (command, tool):
            if not entry.get("outputDeferred") and not entry.get("truncated"):
                raise AssertionError("The inline output preview must report truncation")
        saved = await recover(service, command["read"], "command")
        response = await recover(service, tool["read"], "tool")
        outputs = {"command": saved["aggregatedOutput"], "tool": response["result"]["content"][0]["text"]}
        if outputs != {"command": COMMAND, "tool": TOOL}:
            raise AssertionError("The bridge did not recover the full command or MCP text")
        digests = {}
        for row, index in ((user, 1), (generated, 0)):
            ref, = row["images"]
            if ref["index"] != index or ref["deferred"] is not modern:
                raise AssertionError("Unexpected public image reference")
            key = row["item"]["id"]
            digests[key] = await recover(service, ref["read"], key, index=index)
        targets = [p["itemIds"] for p in sent("thread/items/read")]
        images = [(p["itemId"], p["index"]) for p in sent("thread/images/read")]
        if (targets != [["user"], ["command"], ["tool"], ["user"], ["generated"]]
                or images != ([("user", 1), ("generated", 0)] if modern else [])):
            raise AssertionError("Recovery did not target the original items and images")
        calls.clear()
        await rejected(service, {**command["read"], "task_id": source["thread_id"]}, "not_found")
        await rejected(service, {**command["read"], "turn_id": "missing"}, "cursor_expired")
        if calls or service.store.db.total_changes != before or service.trust.verified(task):
            raise AssertionError("History read crossed scopes, mutated local state or gained live authority")
    await backend.close()
    await ensure_isolated_backend(service, project)
    with patch.object(backend, "send", observe):
        await rejected(service, command["read"], "cursor_expired")
        if calls:
            raise AssertionError("A stale history link reached the replacement connection")
    return {"metadata_fallback": True, "exclusive_anchor_and_cursor": True, "stale_and_wrong_scope_rejected": True,
            "defer_output_requested": "deferOutput" in continuation,
            "inline_truncated": [r["item"]["id"] for r in (command, tool) if r.get("truncated")],
            "recovered_text_bytes": {key: len(text.encode()) for key, text in outputs.items()}, "image_sha256": digests}


async def probe(service, project, access, home):
    backend = service.backend
    notifications = asyncio.Queue()
    receive = backend.on_message

    async def observe(message):
        if message.get("method") == "thread/settings/updated":
            notifications.put_nowait(message["params"])
        await receive(message)

    with patch.object(backend, "on_message", observe):
        await ensure_isolated_backend(service, project)
        task = {"id": "source-" + access, "access": access, "project": project["path"], "project_id": project["id"],
                "model": "offline", "effort": "medium", "approval_mode": "inherit"}
        options = await service.thread_options(task)
        before = service.trust.snapshot()
        result = await backend.call("thread/start", {**options, "ephemeral": False, "historyMode": "paginated"})
        fields = service.verify_thread(task, result, before, create=True)
        if result.get("instructionSources", []) != []:
            raise AssertionError("Unexpected project instructions in a disposable session")
        source = {**task, **fields, "thread_id": result["thread"]["id"], "requested_settings": {"approval_mode": "inherit"}}
        # A fresh empty thread has no rollout to resume. Seed only this probe's
        # disposable local history, without talking to an inference provider.
        await backend.call("thread/inject_items", {"threadId": source["thread_id"], "items": [
            {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "offline fixture"}]}]})
        await backend.call("thread/settings/update", {"threadId": source["thread_id"], "approvalsReviewer": "guardian_subagent"})
        settings = await asyncio.wait_for(notifications.get(), 10)
        if settings["threadId"] != source["thread_id"] or settings["threadSettings"]["approvalsReviewer"] != "auto_review":
            raise AssertionError("The native legacy reviewer did not resolve to auto_review")
        before = service.trust.snapshot()
        resume = await backend.call("thread/resume", {**options, "threadId": source["thread_id"], "excludeTurns": True})
        selected = service.verify_thread(source, resume, before)
        if selected["approval_mode"] != "approve_for_me":
            raise AssertionError("Unexpected effective reviewer after inherited resume")
        before = service.trust.snapshot()
        reply = await backend.call("thread/fork", {**options, "threadId": source["thread_id"], "excludeTurns": True,
                                                   "ephemeral": False, "deferGoalContinuation": True})
        verified = service.verify_thread(source, reply, before, fork=source)
        fork = {**source, **verified, "thread_id": reply["thread"]["id"]}
        await backend.close()
        if access == "read":
            seed_history(home, source["thread_id"], project["path"])
        await ensure_isolated_backend(service, project)
        history = None
        if access == "read":
            # Probe the public path before negative direct calls can cache missing methods.
            public = await check_bridge_history(service, project, {**source, **selected})
            history = await check_history(backend, source["thread_id"])
            history["codex_history"] = public
        read = await backend.call("thread/read", {"threadId": fork["thread_id"], "includeTurns": False})
        service.trust.validate_owned(fork, read["thread"])
        if read["thread"]["status"]["type"] != "notLoaded":
            raise AssertionError("Unexpected load state after a clean restart")
        before = service.trust.snapshot()
        restored = await backend.call("thread/resume", {**options, "threadId": fork["thread_id"], "excludeTurns": True})
        service.verify_thread(fork, restored, before)
        return {"profile": access, "default_reviewer": fields["approvals_reviewer"],
                "alias_reviewer": selected["approvals_reviewer"], "detached_fork_own_session": True,
                "restored_after_restart": True, "settings_expose_environments": "environments" in settings["threadSettings"],
                **({"history": history} if history else {})}


async def run(binary):
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("Supply an absolute path to a trusted native binary")
    with tempfile.TemporaryDirectory(prefix="cmcp-probe-") as directory:
        root = Path(directory).resolve()
        env = probe_environment(root)
        home = Path(env["CODEX_HOME"])
        (home / "config.toml").write_text(CONFIG, encoding="utf-8")
        state = root / "state"
        state.mkdir(mode=0o700)
        config = Config(None, state, str(binary), codex_home=str(home), sandbox_process_check=False)
        store = Store(state)
        service = ControlledService(config, store)
        send = service.backend.send

        async def offline(message, **kwargs):
            if "method" not in message or (message["method"].startswith(("account/", "turn/"))
                    and message["method"] != "turn/interrupt"):
                raise AssertionError("Unexpected account, model turn or server response")
            await send(message, **kwargs)

        with (patch("codex_local_mcp.backend.codex_environment", return_value=env),
              patch.object(service.backend, "send", offline)):
            try:
                project = service.select_project(str(root / "project"), create=True)
                profiles = [await probe(service, project, access, home) for access in ("read", "write")]
                catalog = await check_provider(service, project)
                return {"version": service.backend.version, "provider": "offline", "profiles": profiles,
                        "model_policy": catalog}
            finally:
                await service.close()
                store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    print(json.dumps(asyncio.run(run(parser.parse_args().codex)), indent=2))
