"""Shared fake-backed stdio environment for the two isolated SDK clients."""

import asyncio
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
from codex_local_mcp.profiles import CORE_TOOLS, catalog_for
from codex_local_mcp.security import private_dir
from codex_local_mcp.tools import BY_NAME
from tests.helpers import install_fake_codex, write_config, stop_test_broker, temp_root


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
        try:
            yield base / "projects" / "test", config, params
        finally:
            await stop_test_broker(config)


async def check_lazy_start(client, config):
    """Run after listing tools, while the absolute test executable is still absent."""
    assert not Path(config.codex).exists() and not config.state_dir.exists()
    missing = body(await client.call_tool("codex_status", {}), failed=True)["error"]
    assert "executable not found" in missing["message"] and "codex_binary" in missing["next_steps"][0]
    assert not config.state_dir.exists()
    fixture = install_fake_codex(config.path.parent)
    assert fixture.samefile(config.codex)
    status = body(await client.call_tool("codex_status", {}))
    assert status["backend"] == "app-server/stdio" and not status["approval_relay"] and not status["allow_external_tools"]
    assert (config.state_dir / "fake-history.json").is_file()


async def start_shared_broker(server):
    # On Windows the SDK closes a Job Object containing the stdio frontend
    # and all its children. Give the persistent broker its own lifetime.
    command = [server.command, *server.args[:server.args.index("serve")], "start"]
    result = await asyncio.to_thread(subprocess.run, command, env=get_default_environment() | server.env,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, check=True, timeout=30)
    return json.loads(result.stdout)["pid"]


def check_catalog(response, protocol, profile):
    tools = [tool.model_dump(by_alias=True, mode="json", exclude_unset=True) for tool in response.tools]
    assert {tool["name"] for tool in tools} == set(CORE_TOOLS if profile == "core" else BY_NAME)
    assert tools == catalog_for(protocol, profile)
    for tool in tools:
        Draft202012Validator.check_schema(tool["inputSchema"])
        Draft202012Validator.check_schema(tool["outputSchema"])


def body(result, *, failed=False):
    """Use wire aliases across SDK releases and require matching JSON and text."""
    wire = result.model_dump(by_alias=True, mode="json", exclude_unset=True)
    assert wire["isError"] is failed, wire
    content, = wire["content"]
    value = wire["structuredContent"]
    assert content["type"] == "text" and value == json.loads(content["text"])
    assert value["ok"] is (not failed) and value["result_version"] == 1
    return value


async def wait_status(client, task_id, status):
    async with asyncio.timeout(25):
        while True:
            current = body(await client.call_tool("codex_get", {"task_id": task_id}))
            assert current["id"] == task_id
            if current["status"] == status:
                return current
            await asyncio.sleep(0.05)
