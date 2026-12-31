"""Shared fake-backed stdio environment for the isolated SDK clients."""

import asyncio
import base64
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from contextlib import asynccontextmanager
from dataclasses import replace
from importlib.metadata import version
from pathlib import Path

from jsonschema import Draft202012Validator
from mcp import StdioServerParameters
from mcp.client.stdio import get_default_environment

from codex_local_mcp.config import load_config
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.operation_contracts import effective_hints
from codex_local_mcp.profiles import CORE_TOOLS, ToolProfile, catalog_for
from codex_local_mcp.result_contracts import ERROR_RESULT, output_schema
from codex_local_mcp.security import private_dir
from codex_local_mcp.tools import BY_NAME
from tests.helpers import install_fake_codex, managed_test_broker, read_fake_history, write_config, temp_root
from tests.test_history_reads import command, image, pictures
from tests.test_input_guidance import rich


EVIDENCE_BYTES = "# 雪\nprint('fixture')\n".encode()
RETIRED_NAMES = ("codex_archive", "codex_capabilities", "codex_delegate", "codex_diff", "codex_models",
                 "codex_rename", "codex_review_request", "codex_sessions", "codex_skills", "codex_usage")


@asynccontextmanager
async def sdk_bridge(expected_version):
    if not __debug__:
        raise RuntimeError("Run SDK checks without Python optimization so all assertions execute")
    if version("mcp") != expected_version:
        raise RuntimeError(f"Use the isolated environment with mcp=={expected_version}")
    with tempfile.TemporaryDirectory(prefix="mcp-sdk-", dir=temp_root()) as directory:
        base = Path(directory).resolve()
        private_dir(base)
        (base / "projects").mkdir()
        home = base / "home"
        home.mkdir(mode=0o700)
        config_path = base / "config.toml"
        write_config(config_path, base / "state", base / "fake_codex.py")
        config = replace(load_config(str(config_path), defer_binary=True).settings,
                         codex_home=os.path.normcase(str(base / "codex-home")))
        assert not config.approval_relay and not config.allow_external_tools
        server = Path(__file__).resolve().parents[1] / "server.py"
        environment = {"CODEX_HOME": config.codex_home, "HOME": str(home), "USERPROFILE": str(home)}
        params = StdioServerParameters(command=sys.executable, args=[str(server), "--config", str(config_path), "serve"],
            env=environment, encoding_error_handler="strict")
        # Each broker must be stopped by its owner before the SDK can
        # terminate the frontend's Windows Job Object and its children.
        yield base / "projects" / "test", config, params


async def check_retired_profiles(server, config):
    """A stale launch configuration must stop before contacting the broker."""
    for profile in ("v0.4-full", "v0.4-core"):
        command = [server.command, *server.args, "--tool-profile", profile]
        result = await asyncio.to_thread(subprocess.run, command, env=get_default_environment() | server.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        assert result.returncode == 2 and result.stdout == b"", (profile, result.returncode)
        assert b"--tool-profile" in result.stderr and profile.encode() in result.stderr
        assert b"Traceback" not in result.stderr and not config.state_dir.exists()


async def check_lazy_start(client, config, *, native_version="0.167.0"):
    """Run after listing tools, while the absolute test executable is still absent."""
    assert not Path(config.codex).exists() and not config.state_dir.exists()
    missing = body(await client.call_tool("codex_status", {}), "codex_status", failed=True)["error"]
    assert "executable not found" in missing["message"] and "codex_binary" in missing["next_steps"][0]
    assert not config.state_dir.exists()
    fixture = install_fake_codex(config.path.parent)
    assert fixture.samefile(config.codex)
    if native_version != "0.167.0":
        source = fixture.read_text(encoding="utf-8")
        fixture.write_text(source.replace("0.167.0", native_version), encoding="utf-8")
    status = body(await client.call_tool("codex_status", {}), "codex_status")
    assert status["codex_version"] == f"codex-cli {native_version}"
    assert status["backend"] == "app-server/stdio" and not status["approval_relay"] and not status["allow_external_tools"]
    assert (config.state_dir / "fake-history.json").is_file()


async def start_shared_broker(server, config, shared):
    # On Windows the SDK closes a Job Object containing the stdio frontend
    # and all its children. Give the persistent broker its own lifetime.
    async def start():
        command = [server.command, *server.args[:server.args.index("serve")], "start"]
        result = await asyncio.to_thread(subprocess.run, command, env=get_default_environment() | server.env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True, timeout=30)
        return json.loads(result.stdout)["pid"]

    await shared.enter_async_context(managed_test_broker(config, start=start))


def check_catalog(response, protocol, profile, instructions):
    assert instructions == instructions_for(profile)
    assert "nextCursor" not in response.model_dump(by_alias=True, exclude_unset=True)
    tools = [tool.model_dump(by_alias=True, mode="json", exclude_unset=True) for tool in response.tools]
    assert len(tools) == (16 if profile == "core" else 29)
    assert set(RETIRED_NAMES).isdisjoint(tool["name"] for tool in tools)
    assert {tool["name"] for tool in tools} == set(CORE_TOOLS if profile == "core" else BY_NAME)
    assert tools == catalog_for(protocol, profile)
    for tool in tools:
        # Explicit effects must survive the actual SDK wire/model round trip.
        short = tool["name"].removeprefix("codex_")
        passive = short in ("status", "options", "list", "get", "events", "history", "requests")
        destructive = short not in ("projects", "fork")
        open_world = short not in ("events", "requests") and not (short == "list" and profile == "core")
        assert effective_hints(tool.get("annotations")) == {
            "readOnlyHint": passive, "destructiveHint": destructive,
            "openWorldHint": open_world, "idempotentHint": False}, short
        assert tool["annotations"]["readOnlyHint"] is passive, short
        if not passive:
            assert tool["annotations"]["destructiveHint"] is destructive, short
        schema = tool["inputSchema"]
        assert "request_id" not in schema["properties"]
        Draft202012Validator.check_schema(schema)
        Draft202012Validator.check_schema(tool["outputSchema"])
        # Validate the schema after the real SDK's wire/model round trip.
        # Every branch, including local references, must still be usable.
        inputs = Draft202012Validator(schema)
        op = ToolProfile(profile).operations[tool["name"]]
        for selector, choice in op.choices.items():
            inputs.validate(choice.example)
            for args in rich(op, choice):
                inputs.validate(args)
            assert not inputs.is_valid(choice.negative), (tool["name"], selector, choice.negative)
        if short == "events":
            for args in ({"event_offset": 1}, {"event_offset": 1, "event_seq": 0}):
                assert not inputs.is_valid(args)
            inputs.validate({"event_offset": 1, "event_seq": 7})
        if short == "options":
            for scope in ({"workdir": "/work"}, {"project_id": "P"}, {"task_id": "T"}):
                inputs.validate({"kind": "skills", **scope, "force_reload": True})
            for bad in ({"task_id": "T"}, {"kind": "skills"}, {"kind": "capabilities", "project_id": "P"},
                        {"kind": "models", "force_reload": False}, {"kind": "skills", "project_id": "P", "task_id": "T"}):
                assert not inputs.is_valid(bad)
        if short == "organize":
            base = {"task_id": "T", "operation_id": "K"}
            assert not inputs.is_valid(base)
            assert not inputs.is_valid({**base, "action": "rename"})
            for action in ("archive", "restore"):
                assert not inputs.is_valid({**base, "action": action, "name": "Unexpected"})
            assert not inputs.is_valid({**base, "action": "delete"})
        if short == "list":
            inputs.validate({"source": "bridge", "view": "compact"})
            assert inputs.is_valid({"source": "native", "project_id": "P"}) == (profile == "full")
            assert not inputs.is_valid({"offset": 0})
            outputs = Draft202012Validator(tool["outputSchema"])
            page = {"result_version": 1, "ok": True, "source": "bridge", "tasks": [], "next_cursor": None}
            outputs.validate(page)
            assert not outputs.is_valid({**page, "sessions": [{"id": "N", "thread_id": "N"}]})
        if short == "respond":
            for response in ({"text": "go", "permissions": {}}, {"decision": "accept", "other": True}):
                assert not inputs.is_valid({"pending_request_id": "R", "response": response})
            inputs.validate({"pending_request_id": "R", "response": {"permissions": {}}})
        if short == "send":
            assert not inputs.is_valid({"mode": "delegate", "operation_id": "K", "task_id": "T", "prompt": "Inspect",
                                        "contract": {"version": 1, "id": "a\n"}})


def body(result, name=None, *, failed=False):
    """Use wire aliases across SDK releases and require matching JSON and text."""
    wire = result.model_dump(by_alias=True, mode="json", exclude_unset=True)
    assert wire["isError"] is failed, wire
    content, = wire["content"]
    value = wire["structuredContent"]
    assert content["type"] == "text" and value == json.loads(content["text"])
    assert value["ok"] is (not failed) and value["result_version"] == 1
    if failed:
        Draft202012Validator(ERROR_RESULT).validate(value["error"])
    if name:
        Draft202012Validator(BY_NAME[name]["outputSchema"]).validate(value)
        Draft202012Validator(output_schema(name, expanded=True)).validate(value)
    return value


async def wait_status(client, task_id, status):
    async with asyncio.timeout(25):
        while True:
            current = body(await client.call_tool("codex_get", {"task_id": task_id}), "codex_get")
            assert current["id"] == task_id
            if current["status"] == status:
                return current
            await asyncio.sleep(0.05)


async def history_read(client, args, *, expired=False):
    """Use the public tool on both SDK generations, including error replies."""
    result = await client.call_tool("codex_history", args)
    assert "NEVER" not in result.model_dump_json()
    value = body(result, "codex_history", failed=expired)
    if expired:
        error = value["error"]
        assert error["code"] == "cursor_expired" and error["cursor_kind"] == "history"
        assert error["resume_cursor"] is None and not error["retryable"] and not error["uncertain"]
        assert args["cursor"] not in json.dumps(error)
    return value


async def check_saved_history(client, config, task, *, reader, deferred):
    """Follow signed links through another session without adding a turn."""
    before = read_fake_history(config.state_dir)
    turn = task["turn_id"]
    assert any(t["id"] == turn for t in before[task["thread_id"]]["turns"])
    png = image()
    output = "x" * (1024 * 1024 - 95) + " Bearer NEVER01234567890 " + "雪" * 512
    private = {"id": "hidden", "type": "reasoning", "content": "NEVER-private"}
    saved = {"id": turn, "status": "completed", "summary": [],
             "items": [command(output), private, pictures(png)[0]]}
    fixture = config.state_dir / "fixture-history.json"
    assert not fixture.exists()

    def publish():
        candidate = fixture.with_suffix(".tmp")
        candidate.write_text(json.dumps({task["thread_id"]: {"turns": [saved], "sourceKey": "NEVER-source"}}),
                             encoding="utf-8")
        candidate.replace(fixture)

    publish()
    try:
        summary, = (await history_read(client, {"task_id": task["id"]}))["data"]
        assert summary["id"] == summary["logical_turn_id"] == turn
        args = summary["items_read"]
        assert args == {"task_id": task["id"], "kind": "items", "turn_id": turn}
        head = await history_read(reader, {**args, "limit": 1})
        entry, = head["data"]
        assert entry["item"]["id"] == "shell" and head["nextCursor"]
        assert bool(entry.get("outputDeferred")) is deferred
        assert bool(entry.get("truncated")) is not deferred
        after = await history_read(client, {**entry["after"], "limit": 1})
        hidden, = after["data"]
        assert hidden["item"]["id"] == "hidden" and "content" not in hidden["item"]
        assert after["nextCursor"]
        user, = (await history_read(reader, {**args, "cursor": after["nextCursor"]}))["data"]
        rest = await history_read(client, {**args, "cursor": head["nextCursor"]})
        assert rest["nextCursor"] is None
        # Anchors also bind page edges, which differ between a one-row
        # request and the combined page. The selected records must agree.
        for left, right in zip((hidden, user), rest["data"], strict=True):
            assert left["turnId"] == right["turnId"] == turn
            assert left["item"] == right["item"] and left["read"] == right["read"]
        assert (await history_read(reader, rest["data"][-1]["after"]))["data"] == []
        picture, = user["images"]
        assert picture["index"] == 1 and picture["deferred"] is deferred
        image_page = await history_read(client, picture["read"])
        part, = image_page["data"]
        assert image_page["source"] == "image" and image_page["nextCursor"] is None
        assert part["mime_type"] == "image/png" and part["offset_unit"] == "bytes"
        assert base64.b64decode(part["chunk"], validate=True) == png
        assert part["sha256"] == hashlib.sha256(png).hexdigest()

        first = await history_read(client, entry["read"])
        assert first["source"] == "item" and first["nextCursor"]
        more = {**entry["read"], "cursor": first["nextCursor"]}
        final = await history_read(reader, more)
        a, = first["data"]
        b, = final["data"]
        assert a["offset_unit"] == b["offset_unit"] == "characters"
        assert a["offset"] == 0 and a["next_offset"] == b["offset"] == len(a["chunk"])
        assert b["next_offset"] is final["nextCursor"] is None
        text = a["chunk"] + b["chunk"]
        assert a["total_chars"] == b["total_chars"] == len(text)
        assert a["total_bytes"] == b["total_bytes"] == len(text.encode())
        assert a["sha256"] == b["sha256"] == hashlib.sha256(text.encode()).hexdigest()
        item = json.loads(text)
        assert item["turnId"] == turn and item["item"]["id"] == "shell"
        assert item["item"]["aggregatedOutput"] == output.replace("Bearer NEVER01234567890", "[REDACTED]")
        await history_read(client, {**more, "turn_id": "different"}, expired=True)
        saved["items"][0]["aggregatedOutput"] += "changed"
        publish()
        await history_read(reader, more, expired=True)
        assert read_fake_history(config.state_dir) == before
        return entry["after"]
    finally:
        fixture.unlink()


async def check_options(client, project, task_id=None):
    """Inspect the selected scope before registration or through a previously started task."""
    async def read(kind, **args):
        response = body(await client.call_tool("codex_options", {"kind": kind, **args}), "codex_options")
        assert response["kind"] == kind
        return response

    first = await read("models", limit=1)
    default, = first["data"]
    assert default["id"] == "test-model" and default["isDefault"] and default["defaultReasoningEffort"] == "medium"
    assert [e["reasoningEffort"] for e in default["supportedReasoningEfforts"]] == ["medium", "high"]
    assert [tier["id"] for tier in default["serviceTiers"]] == ["priority"] and first["nextCursor"]
    last = await read("models", limit=1, cursor=first["nextCursor"])
    assert [m["id"] for m in last["data"]] == ["small"] and last["nextCursor"] is None
    if task_id is None:
        skills = await read("skills", workdir=str(project), force_reload=True)
        assert skills["force_reload"] and skills["scope"] == {"workdir": str(project)}
        assert not body(await client.call_tool("codex_projects", {}))["projects"]
        assert not body(await client.call_tool("codex_list", {}))["tasks"]
    else:
        saved = await read("models", task_id=task_id, limit=1)
        assert saved["data"] == first["data"] and saved["nextCursor"] != first["nextCursor"]
        link, = saved["next_reads"]
        assert link["tool"] == "codex_options" and link["unit"] == "cursor"
        assert link["arguments"] == {"kind": "models", "task_id": task_id, "limit": 1, "cursor": saved["nextCursor"]}
        end = await read(**link["arguments"])
        assert end["data"] == last["data"] and end["nextCursor"] is None
        wrong = await client.call_tool("codex_options", {"kind": "models", "limit": 1, "cursor": saved["nextCursor"]})
        error = body(wrong, "codex_options", failed=True)["error"]
        assert error["code"] == "cursor_expired" and error["cursor_kind"] == "models"
        assert error["resume_cursor"] is None and saved["nextCursor"] not in json.dumps(error)
        skills = await read("skills", task_id=task_id)
        assert not skills["force_reload"] and skills["scope"]["task_id"] == task_id
        assert Path(skills["scope"]["workdir"]) == project
        controls = await read("capabilities", task_id=task_id)
        assert controls["permission_profiles"] == {"data": []} and controls["native_methods"]
        assert controls["can_accept_direct_input"] in (True, None)
        assert "ask" in controls["approval_modes"] and "read" in controls["access"]
    assert skills["enabled_skills"] == ["fixture-skill"]
    assert skills["data"][0]["skills"][0]["name"] == skills["enabled_skills"][0]


async def prepare_project(client, project):
    await check_options(client, project.parent)
    new = body(await client.call_tool("codex_projects", {"action": "create", "path": str(project)}))
    args = {"kind": "skills", "project_id": new["id"]}
    current = body(await client.call_tool("codex_options", args), "codex_options")
    assert current["scope"] == {"workdir": str(project), "project_id": new["id"]}
    assert current["enabled_skills"] == ["fixture-skill"]
    (project / "sample.py").write_bytes(EVIDENCE_BYTES)
    return current["enabled_skills"]


async def check_organization(client, task):
    target = {"task_id": task["id"]}
    tool = "codex_organize"

    async def history():
        page = body(await client.call_tool("codex_history", target), "codex_history")
        return [row["id"] for row in page["data"]]

    saved = await history()
    assert saved
    for invalid in ({}, {"action": "rename"}, {"action": "archive", "name": "Wrong"}, {"action": "unarchive"}):
        args = {**target, **invalid, "operation_id": "sdk-invalid-action"}
        assert body(await client.call_tool(tool, args), tool, failed=True)["error"]["code"] == "invalid_arguments"
    receipts = []
    for action in ("rename", "archive", "restore"):
        args = {**target, "action": action, "operation_id": "sdk-" + action}
        if action == "rename":
            args["name"] = "SDK inspection"
        result = body(await client.call_tool(tool, args), tool)
        assert result["id"] == task["id"] and result["thread_id"] == task["thread_id"]
        assert result["operation_id"] == args["operation_id"] and result["name"] == "SDK inspection"
        assert (result["status"] == "archived") == (action == "archive")
        receipts.append((args, result))
    for args, result in receipts:
        assert body(await client.call_tool(tool, args), tool) == result
    assert body(await client.call_tool("codex_get", target), "codex_get")["status"] != "archived"
    assert await history() == saved


async def check_evidence(client, task):
    """Read a completed fake turn, including a page split inside a UTF-8 character."""
    async def read(view, **fields):
        args = {"task_id": task["id"], "view": view, **fields}
        return body(await client.call_tool("codex_evidence", args), "codex_evidence")

    diff = await read("diff")
    assert diff["turn_id"] == diff["diff_turn_id"] == task["turn_id"]
    assert diff["diff"] == "+ example" and diff["files"] == ["sample.py"]
    first = (await read("result", limit=1))["result"]
    assert first["turn_id"] == task["turn_id"] and first["next_offset"] == 1
    rest = (await read("result", turn_id=task["turn_id"], result_id=first["result_id"],
                       offset=first["next_offset"]))["result"]
    assert rest["result_id"] == first["result_id"] and rest["next_offset"] is None
    ref, = [r for r in rest["artifacts"] if r["kind"] == "captured" and r.get("path") == "sample.py"]
    part = (await read("artifact", artifact_id=ref["artifact_id"], limit=3))["artifact"]
    assert part["next_offset"] == 3
    tail = (await read("artifact", artifact_id=part["artifact_id"], offset=part["next_offset"]))["artifact"]
    data = base64.b64decode(part["data"]) + base64.b64decode(tail["data"])
    assert data == EVIDENCE_BYTES and hashlib.sha256(data).hexdigest() == ref["sha256"]
    assert tail["next_offset"] is None
    return first["result_id"]
