"""Exercise native catalog ownership, preflight and the final input guard."""

import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import tools
from codex_local_mcp.backend import OptionalCapabilityUnavailable
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.security import BridgeError
from tests.helpers import ControlledService, link_or_skip
from tests.native_wire import RecordingAppServer
from tests.test_mcp_errors import call
from tests.test_service import ServiceHarness


class SkillPreflightTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    def outbound(self, method):
        return [entry["message"]["params"] for entry in self.service.backend.frames
                if entry["direction"] == "outbound" and entry["message"].get("method") == method]

    def global_skill(self):
        source = self.base / "fixture-skill" / "SKILL.md"
        source.parent.mkdir()
        source.write_text("Private global instructions must never be copied.", encoding="utf-8")
        return source

    async def test_cold_directory_and_project_lookup_leave_storage_unmodified(self):
        source = self.global_skill()
        changes = self.store.db.total_changes
        self.assertFalse(self.service.backend.alive)
        with patch.object(self.service, "register_project", side_effect=AssertionError("registered")):
            first = await self.service.skills(workdir=str(self.root), force_reload=True)
        self.assertEqual(first["enabled_skills"], ["fixture-skill"])
        self.assertEqual(first["scope"], {"workdir": str(self.root)})
        self.assertEqual(first["data"][0]["skills"][0]["path"], str(source))
        self.assertNotIn("Private global instructions", str(first))
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertFalse(self.store.all("projects"))
        registered = self.service.projects("select", str(self.root))
        changes = self.store.db.total_changes
        second = await self.service.skills(project_id=registered["id"])
        self.assertEqual(second["scope"], {**first["scope"], "project_id": registered["id"]})
        self.assertEqual(second["enabled_skills"], first["enabled_skills"])
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertFalse(self.store.all("tasks"))
        self.assertFalse(self.store.claims(include_inactive=True))
        self.assertFalse(self.store.db.execute("SELECT * FROM operations").fetchall())
        self.assertEqual(self.outbound("skills/list"), [{"cwds": [str(self.root)], "forceReload": refresh}
                                                        for refresh in (True, False)])
        for method in ("thread/start", "thread/resume", "turn/start", "account/read", "model/list"):
            self.assertFalse(self.outbound(method))

    async def test_invalid_selection_and_private_boundaries_fail_before_startup(self):
        missing = self.root / "missing"
        other = self.service.projects("create", str(self.base / "other"))
        self.store.update("projects", other["id"], {"path": str(self.root)})
        for fields in ({}, {"workdir": "relative"}, {"workdir": str(missing)}, {"workdir": str(self.state)},
                       {"workdir": str(self.base)}, {"workdir": str(self.root), "force_reload": 1},
                       {"workdir": str(self.root), "task_id": "unknown"}, {"project_id": other["id"]}):
            with self.subTest(fields=fields), self.assertRaises(BridgeError):
                await self.service.skills(**fields)
        self.assertFalse(missing.exists())
        self.assertFalse(self.service.backend.alive)
        self.assertFalse(self.store.all("tasks"))

    async def test_project_directory_rechecked_at_writer_and_after_reply(self):
        await self.service.ensure_backend(passive=True)
        for before in (True, False):
            gate = self.gate_call(str(before), "skills/list", before=before)
            count = len(self.outbound("skills/list"))
            pending = asyncio.create_task(self.service.skills(workdir=str(self.root)))
            await gate.wait()
            held = self.base / "held"
            self.root.rename(held)
            self.root.mkdir()
            gate.release.set()
            with self.assertRaises(BridgeError) as stale:
                await pending
            self.assertEqual(stale.exception.code, "scope_unverified")
            self.assertEqual(len(self.outbound("skills/list")), count + int(not before))
            self.root.rmdir()
            held.rename(self.root)
        self.assertFalse(self.store.all("projects"))

    async def test_permission_and_task_owner_drift_invalidate_replies(self):
        task = await self.start_task("hold")
        for change in ("access", "cwd", "mode"):
            gate = self.gate_call(change, "skills/list")
            pending = asyncio.create_task(self.service.skills(task_id=task["id"]))
            await gate.wait()
            directory = Path(task["project"])
            old = directory.stat().st_mode
            try:
                if change == "access":
                    self.service.lifecycle.metadata(task["id"], {"access": "read"})
                elif change == "cwd":
                    (directory / "child").mkdir()
                    self.service.lifecycle.metadata(task["id"], {"native_cwd": str(directory / "child")})
                else:
                    directory.chmod(0o700 if old & 0o077 else 0o755)
                    if os.name == "nt":
                        self.service.lifecycle.metadata(task["id"], {"can_accept_direct_input": False})
                gate.release.set()
                with self.assertRaises(BridgeError) as stale:
                    await pending
                self.assertEqual(stale.exception.code, "scope_unverified")
            finally:
                directory.chmod(old)
        self.assertEqual(len(self.outbound("turn/start")), 1)
        self.assertEqual(self.outbound("thread/resume"), [])

    async def test_native_reviewer_permissions_and_revocation_reject_stale_replies(self):
        task = await self.start_task("hold")
        original = self.service.task(task["id"])
        for key in ("native_permission_profile", "approvals_reviewer", "native_approval_policy",
                    "session_id", "revoked"):
            with self.subTest(key=key):
                gate = self.gate_call(key, "skills/list")
                pending = asyncio.create_task(self.service.skills(task_id=task["id"]))
                await gate.wait()
                if key == "revoked":
                    self.service.trust.invalidate(task["thread_id"], "stale", quarantine=True)
                else:
                    self.service.lifecycle.metadata(task["id"], {key: "changed"})
                gate.release.set()
                with self.assertRaises(BridgeError) as stale:
                    await pending
                self.assertEqual(stale.exception.code, "scope_unverified")
                if key != "revoked":
                    self.service.lifecycle.metadata(task["id"], {key: original[key]})
        self.assertEqual(len(self.outbound("skills/list")), 5)
        self.assertFalse(self.outbound("thread/resume"))

    async def test_capabilities_recheck_each_writer_reply_and_final_process_observation(self):
        task = await self.start_task("hold")
        project_id = task["project_id"]
        for method in ("collaborationMode/list", "permissionProfile/list"):
            for before in (True, False):
                with self.subTest(method=method, before=before):
                    gate = self.gate_call(method + str(before), method, before=before)
                    count = len(self.outbound(method))
                    following = len(self.outbound("permissionProfile/list"))
                    pending = asyncio.create_task(self.service.capabilities(task["id"]))
                    await gate.wait()
                    self.store.update("projects", project_id, {"worktree_state": "incomplete"})
                    gate.release.set()
                    with self.assertRaises(BridgeError) as stale:
                        await pending
                    self.assertEqual(stale.exception.code, "scope_unverified")
                    self.assertEqual(len(self.outbound(method)), count + int(not before))
                    if method == "collaborationMode/list":
                        self.assertEqual(len(self.outbound("permissionProfile/list")), following)
                    self.store.update("projects", project_id, {"worktree_state": None})

        async def observation():
            self.store.update("projects", project_id, {"removed": True})
            return {"available": True}

        with patch.object(self.service, "os_process_status", observation), self.assertRaises(BridgeError) as changed:
            await self.service.capabilities(task["id"])
        self.assertEqual(changed.exception.code, "scope_unverified")
        self.assertFalse(self.outbound("thread/resume"))
        self.assertFalse(self.outbound("account/read"))

    async def test_changed_account_or_protected_alias_fails_without_disclosing_settings(self):
        task = await self.start_task("hold")
        gate = self.gate_call("home", "permissionProfile/list", before=True)
        pending = asyncio.create_task(self.service.capabilities(task["id"]))
        await gate.wait()
        with patch.object(Path, "home", return_value=self.base / "other-account"):
            gate.release.set()
            with self.assertRaises(BridgeError) as changed:
                await pending
        self.assertEqual(changed.exception.code, "scope_unverified")
        self.assertFalse(self.outbound("permissionProfile/list"))
        home = self.base / "credentials"
        home.mkdir()
        redirected = self.base / "redirected"
        link_or_skip(self, redirected, home)
        with patch.object(self.service, "config", replace(self.cfg, codex_home=str(redirected))):
            gate = self.gate_call("credentials", "skills/list")
            pending = asyncio.create_task(self.service.skills(task_id=task["id"]))
            await gate.wait()
            redirected.unlink()
            link_or_skip(self, redirected, Path(task["project"]))
            gate.release.set()
            with self.assertRaises(BridgeError) as error:
                await pending
        self.assertEqual(error.exception.code, "scope_unverified")
        self.assertNotIn(str(redirected), str(error.exception))
        self.assertFalse(self.outbound("account/read"))

    async def test_incorrect_native_directory_never_exposes_or_selects_foreign_rows(self):
        await self.service.ensure_backend(passive=True)
        item = {"name": "never-leak", "path": str(self.base / "global" / "SKILL.md"), "enabled": True}
        current = {"cwd": str(self.root), "skills": [item]}
        for wrong in (str(self.state), str(self.root / ".."), "", "relative", None):
            foreign = {"cwd": wrong, "skills": [item]}
            with (self.subTest(wrong=wrong), patch.object(self.service.backend, "call",
                  return_value={"data": [current, foreign]}), self.assertRaises(BridgeError) as invalid):
                await self.service.skills(workdir=str(self.root))
            self.assertEqual(invalid.exception.code, "scope_unverified")
            self.assertNotIn("never-leak", json.dumps(invalid.exception.as_dict()))
        self.assertFalse(self.store.all("projects"))

    async def test_child_directory_is_checked_inside_its_owning_project(self):
        task = await self.start_task("hold")
        parent = self.service.task(task["id"])
        child = Path(task["project"]) / "nested"
        child.mkdir()
        self.service.lifecycle.create({**parent, "id": "child", "thread_id": "child-thread",
            "parent_task_id": task["id"], "root_task_id": task["id"], "native_child": True,
            "native_cwd": str(child), "turn_id": None, "status": "idle"})
        offered = await self.service.skills(task_id="child")
        self.assertEqual(offered["scope"], {"workdir": str(child), "project_id": task["project_id"], "task_id": "child"})
        self.assertEqual(self.outbound("skills/list")[-1]["cwds"], [str(child)])
        self.service.lifecycle.metadata("child", {"native_cwd": str(self.base)})
        with self.assertRaises(BridgeError) as rejected:
            await self.service.skills(task_id="child")
        self.assertEqual(rejected.exception.code, "scope_unverified")
        self.assertEqual(len(self.outbound("skills/list")), 1)
        self.assertEqual(self.outbound("thread/resume"), [])

    async def test_symlinks_and_private_skill_targets_never_become_attachments(self):
        link = self.root / "link"
        link_or_skip(self, link, self.state)
        with self.assertRaises(BridgeError):
            await self.service.skills(workdir=str(link))
        self.assertFalse(self.service.backend.alive)
        await self.service.ensure_backend(passive=True)
        source = self.global_skill()
        alias = self.root / "SKILL.md"
        link_or_skip(self, alias, source)
        for path in (self.config_file, self.state / "SKILL.md", link / "SKILL.md", alias):
            response = {"data": [{"cwd": str(self.root), "skills": [
                {"name": "bad", "path": str(path), "enabled": True}]}]}
            with patch.object(self.service.backend, "call", return_value=response), self.assertRaises(BridgeError) as error:
                await self.service.skills(workdir=str(self.root))
            self.assertEqual(error.exception.code, "scope_unverified")
            self.assertNotIn(str(path), str(error.exception))

    async def test_malformed_and_inaccessible_paths_never_become_inputs(self):
        active = await self.start_task("hold")
        task = self.service.task(active["id"])
        root = Path(task["project"])
        remote = root / "native-only" / "SKILL.md"
        blocked = root / "denied" / "SKILL.md"
        lstat = Path.lstat

        def accessible(path):
            if path == blocked:
                raise PermissionError("denied")
            return lstat(path)

        for path in (root / "bad\nname" / "SKILL.md", root / ("x" * 257) / "SKILL.md",
                     remote.parent / ("x" * 257), blocked, remote):
            response = {"data": [{"cwd": str(root), "skills": [
                {"name": "test", "path": str(path), "enabled": True}]}]}
            inputs = []
            with (self.subTest(path=path), patch.object(self.service.backend, "call", return_value=response),
                  patch.object(Path, "lstat", accessible)):
                if path == remote:
                    self.assertEqual((await self.service.skills(task["id"]))["enabled_skills"], ["test"])
                    guard = await self.service.add_input_attachments(task, inputs, None, ["test"])
                    guard()
                    self.assertEqual(inputs, [{"type": "skill", "name": "test", "path": str(remote)}])
                    remote.parent.mkdir()
                    remote.write_text("appeared", encoding="utf-8")
                    with self.assertRaises(BridgeError):
                        guard()
                else:
                    if "\n" in str(path):
                        self.assertFalse((await self.service.skills(task["id"]))["enabled_skills"])
                    else:
                        with self.assertRaises(BridgeError) as error:
                            await self.service.skills(task["id"])
                        self.assertEqual(error.exception.code, "scope_unverified")
                    with self.assertRaises(BridgeError):
                        await self.service.add_input_attachments(task, inputs, None, ["test"])
                    self.assertFalse(inputs)
        self.assertEqual(len(self.outbound("turn/start")), 1)
        self.assertFalse(self.outbound("turn/steer"))

    async def test_exact_enabled_names_are_rechecked_before_start_and_reused_only_by_receipt(self):
        source = self.global_skill()
        entry = {"name": "Exact", "path": str(source), "scope": "user", "enabled": True}
        rows = [entry, {**entry, "enabled": False}, {**entry, "name": "disabled", "enabled": False},
                {**entry, "name": "twice"}, {**entry, "name": "twice"},
                {**entry, "name": "password=PRIVATE_SKILL"}, {**entry, "name": "redacted-path",
                 "path": str(self.root / "api_key=PRIVATE_LOCATION")}, {**entry, "name": "Case"}]
        read = self.service.backend.call
        calls = []

        async def catalog(method, params, **kwargs):
            if method == "skills/list":
                calls.append(params)
                kwargs["before_send"]()
                return {"data": [{"cwd": str(self.root), "skills": rows, "errors": []}]}
            return await read(method, params, **kwargs)

        async def start(name, key):
            return await tools.dispatch(self.service, "codex_start", {"workdir": str(self.root), "skills": [name],
                "prompt": "hold", "operation_id": key, "access": "read", "approval_mode": "ask"})

        with patch.object(self.service.backend, "call", catalog):
            page = await self.service.skills(workdir=str(self.root))
            self.assertEqual(page["enabled_skills"], ["Exact", "Case"])
            self.assertNotIn("PRIVATE_", json.dumps(page))
            for unknown in ("missing", "disabled", "twice", "exact", "Exact ", "redacted-path", "[REDACTED]"):
                with self.subTest(unknown=unknown), self.assertRaises(BridgeError) as refused:
                    await start(unknown, "bad-" + unknown)
                self.assertEqual(refused.exception.code, "invalid_arguments")
            entry["enabled"] = False
            with self.assertRaises(BridgeError):
                await start("Exact", "disabled-later")
            self.assertFalse(self.outbound("thread/start"))
            self.assertFalse(self.outbound("turn/start"))
            self.assertFalse(self.store.all("tasks"))
            entry["enabled"] = True
            count = len(calls)
            result = await start("Exact", "accepted")
            self.assertEqual(await start("Exact", "accepted"), result)
            self.assertEqual(len(calls), count + 1)
        turn, = self.outbound("turn/start")
        self.assertEqual(turn["input"][-1], {"type": "skill", "name": "Exact", "path": str(source)})
        self.assertEqual(turn["runtimeWorkspaceRoots"], [str(self.root)])
        self.assertEqual(turn["permissions"], self.service.backend.profile("read"))
        self.assertEqual(turn["approvalsReviewer"], "user")
        self.assertNotIn("Private global instructions", str(turn))

    async def test_changed_skill_identity_at_steer_writer_blocks_the_control(self):
        source = self.global_skill()
        task = await self.start_task("hold")
        gate = self.gate_call("steer", "turn/steer", before=True)
        steering = asyncio.create_task(self.service.send(task["id"], "change", mode="steer",
            expected_turn_id=task["turn_id"], skills=["fixture-skill"]))
        await gate.wait()
        source.rename(source.with_suffix(".old"))
        source.write_text("changed")
        gate.release.set()
        with self.assertRaises(BridgeError) as refused:
            await steering
        self.assertEqual(refused.exception.code, "scope_unverified")
        self.assertFalse(self.outbound("turn/steer"))

    async def test_followup_and_queue_selection_reread_exact_skill_paths(self):
        source = self.global_skill()
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        names = (await self.service.skills(task_id=task["id"]))["enabled_skills"]
        await tools.dispatch(self.service, "codex_send", {"task_id": task["id"], "prompt": "hold",
            "operation_id": "next", "skills": names})
        await tools.dispatch(self.service, "codex_queue", {"task_id": task["id"], "action": "add",
            "prompt": "later", "operation_id": "queued", "skills": names})
        self.assertEqual(len(self.outbound("skills/list")), 3)
        for method in ("turn/start", "thread/queue/add"):
            self.assertEqual(self.outbound(method)[-1]["input"][-1],
                             {"type": "skill", "name": names[0], "path": str(source)})

    async def test_directory_swap_between_lookup_and_thread_start_sends_nothing(self):
        project = self.root / "pending"
        project.mkdir()
        gate = self.gate_call("thread", "thread/start", before=True)
        start = asyncio.create_task(tools.dispatch(self.service, "codex_start", {"workdir": str(project),
            "prompt": "never", "skills": ["fixture-skill"], "operation_id": "swapped"}))
        await gate.wait()
        project.rename(self.root / "saved")
        project.mkdir()
        gate.release.set()
        with self.assertRaises(BridgeError) as refused:
            await start
        self.assertEqual(refused.exception.code, "scope_unverified")
        self.assertEqual(len(self.outbound("skills/list")), 1)
        self.assertFalse(self.outbound("thread/start"))
        self.assertFalse(self.outbound("turn/start"))

    async def test_reload_unsupported_does_not_disable_models_health_or_controls(self):
        (self.state / "fixture-no-reload").touch()
        with self.assertRaises(OptionalCapabilityUnavailable) as blocked:
            await self.service.skills(workdir=str(self.root), force_reload=True)
        self.assertEqual(blocked.exception.as_dict()["field"], "forceReload")
        self.assertEqual(len(self.outbound("skills/list")), 1)
        self.assertFalse(self.outbound("model/list"))
        self.assertFalse(self.outbound("account/read"))
        task = await self.start_task("hold")
        (self.state / "fixture-no-profiles").touch()
        controls = await self.service.capabilities(task["id"])
        self.assertEqual(controls["permission_profiles"]["error"]["code"], "optional_native_capability_unavailable")
        self.assertTrue(controls["collaboration_modes"]["data"])
        self.assertTrue((await self.service.models())["data"])
        self.assertTrue((await self.service.status())["signed_in"])
        self.assertEqual((await self.service.skills(task_id=task["id"]))["enabled_skills"], ["fixture-skill"])

    async def test_historical_discovery_refusals_route_only_authoritative_advice(self):
        async def exchange(config, method, *, name, args):
            self.assertEqual((method, name), ("tool", "codex_send"))
            return await tools.dispatch(self.service, name, args)

        cases = (("skills", "Skill must uniquely identify an enabled entry from codex_skills"),
                 ("models", "Model is not in the visible Codex catalog; call codex_models"),
                 ("models", "Unsupported reasoning effort for this model; call codex_models"))
        for index, (kind, message) in enumerate(cases):
            for state in ("done", "uncertain"):
                key = f"historical-{index}-{state}"
                values = {"task_id": "T", "prompt": "No native work", "operation_id": key}
                digest = self.service.operation_fingerprint("codex_send", tools.arguments("codex_send", values))
                old = BridgeError(message, code="invalid_arguments").as_dict()
                if kind == "skills":
                    old.update(recovery_profile="full", recovery_summary="Discovery needs the full profile.")
                raw = json.dumps({"error": message, "error_data": old, "operation_rejected": state == "done"})
                with self.store.transaction():
                    self.store.db.execute("INSERT INTO operations VALUES (?,?,?,?,'T')", (key, digest, state, raw))
                changes = self.store.db.total_changes
                for version in MCP_VERSIONS:
                    for profile in ToolProfile:
                        with self.subTest(profile=profile, version=version, state=state, message=message):
                            frame, starts, sends = await call(version, {"name": "codex_send", "arguments": values},
                                                             profile=profile, exchange=exchange)
                            self.assertEqual((starts, sends), (1, 1))
                            result = frame["result"]
                            self.assertTrue(result["isError"])
                            error = json.loads(result["content"][0]["text"])["error"]
                            self.assertIs(error["uncertain"], state == "uncertain")
                            self.assertEqual(error["ids"]["operation_id"], key)
                            expected = "codex_" + kind if profile.legacy else "codex_options kind=" + kind
                            if kind == "skills" and profile is ToolProfile.V04_CORE:
                                expected = profile.restart
                                self.assertNotIn("codex_skills", json.dumps(error))
                            self.assertIn(expected, error["next_steps"][-1])
                            if not profile.legacy:
                                self.assertNotIn("codex_" + kind, json.dumps(error))
                                self.assertNotIn("needs the full profile", json.dumps(error))
                            if state == "uncertain":
                                self.assertIn("uncertain", error["message"])
                                self.assertIn("codex_events", error["next_steps"][0])
                self.assertEqual(self.store.db.total_changes, changes)
                receipt, = self.store.db.execute("SELECT result FROM operations WHERE id=?", (key,))
                self.assertEqual(receipt[0], raw)
        self.assertFalse(self.service.backend.alive)
