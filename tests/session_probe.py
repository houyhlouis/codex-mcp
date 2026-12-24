"""Opt-in account-free session contract check for the two audit binaries.

Run python -m tests.session_probe --codex /absolute/path/to/codex.
The temporary provider has no authentication and no model turn is started.
"""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.config import Config
from codex_local_mcp.probe_environment import probe_environment
from codex_local_mcp.store import Store
from tests.helpers import ControlledService


CONFIG = """
model_provider = "offline"
model = "offline"
model_providers.offline = {name="offline",base_url="http://127.0.0.1:1",wire_api="responses",requires_openai_auth=false}
analytics.enabled = false
feedback.enabled = false
# The disposable project has no instructions. Avoid a sandboxed AGENTS.md
# search when testing session metadata on an unprovisioned Windows runner.
project_doc_max_bytes = 0
"""


async def ensure_isolated_backend(service, project):
    await service.ensure_backend()
    effective = await service.backend.call("config/read", {"cwd": project["path"], "includeLayers": False})
    limit = effective["config"].get("project_doc_max_bytes")
    if type(limit) is not int or limit != 0:
        raise AssertionError("Project instruction discovery must be disabled in the temporary probe home")


async def probe(service, project, access):
    backend = service.backend
    notifications = asyncio.Queue()
    receive = backend.on_message

    async def observe(message):
        if message.get("method") == "thread/settings/updated":
            notifications.put_nowait(message["params"])
        await receive(message)

    with patch.object(backend, "on_message", observe):
        await ensure_isolated_backend(service, project)
        task = {"id": "source", "access": access, "project": project["path"], "project_id": project["id"],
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
        await ensure_isolated_backend(service, project)
        read = await backend.call("thread/read", {"threadId": fork["thread_id"], "includeTurns": False})
        service.trust.validate_owned(fork, read["thread"])
        if read["thread"]["status"]["type"] != "notLoaded":
            raise AssertionError("Unexpected load state after a clean restart")
        before = service.trust.snapshot()
        restored = await backend.call("thread/resume", {**options, "threadId": fork["thread_id"], "excludeTurns": True})
        service.verify_thread(fork, restored, before)
        return {"profile": access, "default_reviewer": fields["approvals_reviewer"],
                "alias_reviewer": selected["approvals_reviewer"], "detached_fork_own_session": True,
                "restored_after_restart": True, "settings_expose_environments": "environments" in settings["threadSettings"]}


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
        with patch("codex_local_mcp.backend.codex_environment", return_value=env):
            try:
                project = service.select_project(str(root / "project"), create=True)
                profiles = [await probe(service, project, access) for access in ("read", "write")]
                return {"version": service.backend.version, "provider": "offline", "profiles": profiles}
            finally:
                await service.close()
                store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--codex", required=True, type=Path)
    print(json.dumps(asyncio.run(run(parser.parse_args().codex)), indent=2))
