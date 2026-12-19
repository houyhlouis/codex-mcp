"""Account-free Codex app-server handshake and local config check."""

import asyncio
import json
import os
import signal
import tempfile
from pathlib import Path

from codex_local_mcp import __version__
from codex_local_mcp.probe_environment import probe_environment


MAX_LINE = 1024 * 1024
MAX_NOTIFICATIONS = 32
TIMEOUT = 15
CLEANUP_TIMEOUT = 3
# Supply synthetic overrides on the command line so CODEX_HOME starts empty.
OVERRIDES = ('cli_auth_credentials_store="file"', "analytics.enabled=false",
             "check_for_update_on_startup=false", "features.apps=false",
             "features.plugins=false", 'web_search="disabled"', 'sandbox_mode="read-only"')


def smoke_report(requested):
    return {"status": "not_run" if requested else "not_requested",
            "initialize": "not_run", "initialized": "not_sent", "config/read": "not_run",
            "notifications": 0, "failure": None}


class ProbeFailure(Exception):
    """Only fixed reason codes may be reported. Never include a native payload."""


def unique_fields(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ProbeFailure("invalid_frame")
    return data


def invalid_number(_):
    raise ProbeFailure("invalid_frame")


async def read_until_reply_or_eof(stream, validate, report, request_id=None, method=None):
    """After the final request, allow only declared notifications before EOF."""
    while True:
        try:
            line = await stream.readline()
            if not line:
                if request_id is None:
                    return
                raise ProbeFailure("unexpected_eof")
            if not line.endswith(b"\n"):
                raise ProbeFailure("invalid_frame")
            frame = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields, parse_constant=invalid_number)
        except (ValueError, RecursionError):
            raise ProbeFailure("invalid_frame") from None
        if not isinstance(frame, dict) or frame.get("jsonrpc", "2.0") != "2.0":
            raise ProbeFailure("invalid_frame")
        if "method" in frame:
            name = frame["method"]
            if ("id" in frame or "result" in frame or "error" in frame
                    or not isinstance(name, str) or not name or name == "error"):
                raise ProbeFailure("unexpected_message")
            if report["notifications"] >= MAX_NOTIFICATIONS:
                raise ProbeFailure("too_many_notifications")
            validate(f"inbound:notification:{name}", frame)
            report["notifications"] += 1
            continue
        if request_id is None or type(frame.get("id")) is not int or frame["id"] != request_id:
            raise ProbeFailure("unexpected_id")
        if "error" in frame:
            raise ProbeFailure("rpc_error")
        if not isinstance(frame.get("result"), dict):
            raise ProbeFailure("invalid_result")
        validate(f"inbound:response:{method}", frame)
        return frame["result"]


async def exchange(process, env, validate, report):
    async def send(method, params, request_id=None):
        frame = {"method": method, "params": params}
        if request_id is not None:
            frame["id"] = request_id
        kind = "request" if request_id is not None else "notification"
        validate(f"outbound:{kind}:{method}", frame)
        process.stdin.write(json.dumps(frame).encode() + b"\n")
        await process.stdin.drain()
        report[method] = "sent"
        if request_id is not None:
            return await read_until_reply_or_eof(process.stdout, validate, report, request_id, method)

    result = await send("initialize", {
        "clientInfo": {"name": "codex_local_mcp", "title": "Codex Local MCP", "version": __version__},
        "capabilities": {"experimentalApi": True}}, 1)
    if result.get("codexHome") != env["CODEX_HOME"]:
        raise ProbeFailure("home_mismatch")
    report["initialize"] = "passed"
    await send("initialized", {})
    result = await send("config/read", {"includeLayers": False}, 2)
    config = result.get("config")
    if (not isinstance(config, dict) or config.get("sandbox_mode") != "read-only"
            or not isinstance(config.get("analytics"), dict) or config["analytics"].get("enabled") is not False):
        raise ProbeFailure("config_mismatch")
    report["config/read"] = "passed"


async def stop_process(process):
    # npm launchers may have started a child which still holds a pipe open.
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        elif process.returncode is None:
            process.kill()
    except ProcessLookupError:
        pass
    process.stdin.close()
    async with asyncio.timeout(CLEANUP_TIMEOUT):
        # Allow the subprocess transport to finish even after oversized output.
        while await process.stdout.read(65536):
            pass
        await process.wait()


async def run_stdio_smoke(command, validate, report):
    """Perform only initialize, initialized and config/read within one deadline."""
    args = [*command, "app-server", "--listen", "stdio://"]
    for override in OVERRIDES:
        args.extend(("-c", override))
    report["status"] = "failed"
    with tempfile.TemporaryDirectory(prefix="cdp-") as directory:
        env = probe_environment(Path(directory))
        process = None
        try:
            async with asyncio.timeout(TIMEOUT):
                process = await asyncio.create_subprocess_exec(
                    *args, cwd=directory, env=env, start_new_session=os.name == "posix",
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL, limit=MAX_LINE)
                await exchange(process, env, validate, report)
                process.stdin.close()
                await read_until_reply_or_eof(process.stdout, validate, report)
                if await process.wait():
                    raise ProbeFailure("process_exit")
                report["status"] = "passed"
        except ProbeFailure as exc:
            report["failure"] = str(exc)
        except TimeoutError:
            report["failure"] = "timeout"
        except OSError:
            report["failure"] = "transport_error"
        finally:
            if process is not None and report["status"] != "passed":
                try:
                    await stop_process(process)
                except (TimeoutError, OSError):
                    report["failure"] = "cleanup_failed"
