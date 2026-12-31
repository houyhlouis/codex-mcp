"""Offline discovery, import eligibility and ownership under concurrent callers."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable, RpcError
from codex_local_mcp.contract import codex_compatibility
from codex_local_mcp.native_sessions import legacy_fork_source
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import read_fake_history
from tests.test_service import ServiceHarness


class NativeSessionsTest(ServiceHarness):
    async def native(self, *, archived=False):
        # A conversation from another client with no bridge project or task.
        await self.service.ensure_backend()
        backend = self.service.backend
        reply = await backend.call("thread/start", {"cwd": str(self.root), "runtimeWorkspaceRoots": [str(self.root)],
            "config": {'mcp_servers."unrelated".enabled': False}, "model": "test-model",
            "permissions": backend.profile("write"), "approvalPolicy": "on-request", "ephemeral": False})
        thread = reply["thread"]
        if archived:
            await backend.call("thread/archive", {"threadId": thread["id"]})
        return thread

    def args(self, thread, **overrides):
        return {"workdir": str(self.root), "thread_id": thread["id"], "action": "import",
                "confirm_stopped": True, **overrides}

    def assert_unregistered(self):
        self.assertEqual(self.store.all("projects"), [])
        self.assertEqual(self.store.all("tasks"), [])
        self.assertEqual(self.store.claims(include_inactive=True), [])
        self.assertIsNone(self.store.db.execute("SELECT * FROM admissions").fetchone())

    async def test_passive_page_filters_unrelated_records_without_exposing_native_history(self):
        thread = await self.native()
        nested = self.root / "nested"
        nested.mkdir()
        extras = [{"cwd": str(nested)}, {"cwd": str(nested / "..")}, {"source": {"subAgent": "review"}},
                  {"ephemeral": True}, {"attachedToThreadId": "another"}, {"parentThreadId": "another"}]
        rows = [thread, *[{**thread, **fields, "id": str(i), "sessionId": str(i)} for i, fields in enumerate(extras)]]
        changes = self.store.db.total_changes
        with patch.object(self.service.backend, "call", return_value={"data": rows, "nextCursor": "opaque"}) as rpc:
            result = await self.service.sessions(workdir=str(self.root), cursor="previous", limit=20)
        rpc.assert_awaited_once_with("thread/list", {"cwd": str(self.root), "archived": False, "cursor": "previous",
            "limit": 20, "modelProviders": [], "sourceKinds": ["cli", "vscode", "exec", "appServer"]})
        self.assertEqual(result, {"sessions": [{k: thread[k] for k in
                          ("id", "name", "cwd", "updatedAt", "source", "status")}], "nextCursor": "opaque"})
        self.assertEqual(self.store.db.total_changes, changes)
        self.assert_unregistered()

    async def test_starting_native_reader_for_discovery_defers_claim_recovery(self):
        task = await self.start_task("hold")
        await self.service.backend.close()
        before = self.store.claims(include_inactive=True)
        self.assertTrue(before)
        changes = self.store.db.total_changes
        with patch.object(self.service, "schedule_reconciliation") as schedule:
            page = await self.service.sessions(project_id=task["project_id"])
            self.assertEqual([row["id"] for row in page["sessions"]], [task["thread_id"]])
            schedule.assert_not_called()
            self.assertEqual(self.store.db.total_changes, changes)
            self.assertEqual(self.store.claims(include_inactive=True), before)
            await self.service.ensure_backend()
            schedule.assert_called_once_with(task["id"])

    async def test_bad_selectors_paths_and_import_choices_have_no_side_effects(self):
        missing = self.root / "missing"
        for directory in (self.state, missing, self.root / ".."):
            with self.subTest(directory=directory), self.assertRaises(BridgeError):
                await self.service.sessions(workdir=str(directory))
        for fields in ({"action": "register"}, {"confirm_stopped": False}, {"confirm_stopped": 1},
                       {"thread_id": None}, {"thread_id": "  "}, {"archived": 0},
                       {"access": "full"}, {"approval_mode": "unknown"}):
            with self.subTest(fields=fields), self.assertRaises(BridgeError):
                await self.service.sessions(**self.args({"id": "native"}, **fields))
        self.assertFalse(missing.exists())
        self.assertFalse(self.service.backend.alive)
        self.assert_unregistered()

    async def test_changed_project_record_cannot_redirect_discovery(self):
        project = self.service.select_project(workdir=str(self.root))
        other = self.base / "other"
        other.mkdir()
        self.store.update("projects", project["id"], {"path": str(other)})
        before = self.store.db.total_changes
        for selector in ({"workdir": str(self.root)}, {"project_id": project["id"]}):
            with self.subTest(selector=selector), self.assertRaises(BridgeError):
                await self.service.sessions(**selector)
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.store.db.total_changes, before)

    async def test_unloaded_import_applies_read_profile_and_reviewer_once(self):
        thread = await self.native()
        await self.service.backend.close()
        args = self.args(thread)
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            result = await self.service.sessions(**args, access="read", approval_mode="ask")
            self.assertFalse(result["already_registered"])
            self.assertEqual(result["status"], "idle")
            self.assertEqual(result["session_id"], thread["sessionId"])
            self.assertEqual(result["requested_settings"], {"access": "read", "approval_mode": "ask"})
            options = read_fake_history(self.state)[thread["id"]]["options"]
            self.assertEqual(options["permissions"], self.service.backend.profile("read"))
            self.assertEqual(options["approvalsReviewer"], "user")
            self.assertTrue(self.service.trust.verified(self.service.task(result["id"])))
            calls = [call.args[0] for call in rpc.await_args_list]
            self.assertNotIn("thread/backgroundTerminals/list", calls[:calls.index("thread/resume")])
            stored = self.service.task(result["id"])
            again = await dispatch(self.service, "codex_sessions", {**args, "operation_id": "again"})
            self.assertTrue(again["already_registered"])
            self.assertEqual(again["id"], result["id"])
            for fields in ({"access": "write"}, {"approval_mode": "inherit"}, {"approval_mode": "approve_for_me"},
                           {"archived": True}, {"workdir": str(self.base / "other")}):
                if "workdir" in fields:
                    (self.base / "other").mkdir()
                with self.subTest(fields=fields), self.assertRaises(BridgeError):
                    await self.service.sessions(**{**args, **fields})
            self.assertEqual(self.store.all("tasks"), [stored])
            self.assertEqual(len(self.store.all("projects")), 1)
            self.assertEqual(sum(call.args[0] == "thread/resume" for call in rpc.await_args_list), 1)

    async def test_archive_assertion_requires_current_membership_and_never_resumes(self):
        thread = await self.native(archived=True)
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            with self.assertRaises(BridgeError):
                await self.service.sessions(**self.args(thread))
            self.assert_unregistered()
            args = self.args(thread, archived=True)
            result = await self.service.sessions(**args, access="read", approval_mode="approve_for_me")
            self.assertFalse(result["already_registered"])
            self.assertEqual(result["status"], "archived")
            self.assertEqual(result["approval_mode"], "approve_for_me")
            self.assertNotIn(result["id"], self.service.loaded)
            self.assertFalse(self.store.claims())
            again = await self.service.sessions(**args)
            self.assertTrue(again["already_registered"])
            self.assertEqual(again["id"], result["id"])
            with self.assertRaises(BridgeError):
                await self.service.sessions(**self.args(thread))
            self.assertTrue({call.args[0] for call in rpc.await_args_list}
                            <= {"thread/list", "thread/read", "config/read", "configRequirements/read", "model/list",
                                "thread/turns/list"})
        await self.service.backend.call("thread/unarchive", {"threadId": thread["id"]})
        with self.assertRaises(BridgeError):
            await self.service.sessions(**args)
        self.assertTrue(self.service.task(result["id"])["archived"])

    async def test_account_switch_before_or_during_import_cannot_use_a_direct_id(self):
        thread = await self.native()
        backend = self.service.backend
        backend.version = "codex-cli 0.180.0"
        backend.compatibility = codex_compatibility(backend.version)
        original = backend.call
        visible = True
        methods = []

        async def switched(method, params, **kwargs):
            nonlocal visible
            methods.append(method)
            if method == "thread/list":
                self.assertIs(params["currentAccountOnly"], True)
                if len(methods) > 1:
                    self.assertEqual(params["includedThreadIds"], [thread["id"]])
                if not visible:
                    return {"data": [], "nextCursor": None}
            elif method == "thread/read":
                visible = False
            return await original(method, params, **kwargs)

        with patch.object(backend, "call", switched):
            page = await self.service.sessions(workdir=str(self.root))
            self.assertEqual(page["sessions"][0]["id"], thread["id"])
            for phase, visible in (("before", False), ("during", True)):
                args = self.args(thread, operation_id=phase)
                errors = []
                for _ in range(2):
                    with self.assertRaises(BridgeError) as refused:
                        await dispatch(self.service, "codex_sessions", args)
                    errors.append(refused.exception.as_dict())
                self.assertEqual(errors[0], errors[1])
                self.assertEqual(errors[0]["code"], "scope_unverified")
                self.assertFalse(errors[0]["uncertain"])
                self.assert_unregistered()
                if phase == "before":
                    self.assertEqual(methods, ["thread/list", "thread/list"])
        self.assertEqual(methods.count("thread/read"), 1)
        self.assertNotIn("thread/resume", methods)
        self.assertNotIn("turn/start", methods)

    async def test_rejected_account_or_id_filter_never_retries_an_unfiltered_import(self):
        thread = await self.native()
        backend = self.service.backend
        for version in ("codex-cli 0.180.0", "codex-cli 0.180.0-rc.1", "codex-cli 0.181.0"):
            backend.version = version
            backend.compatibility = codex_compatibility(version)
            for field in ("currentAccountOnly", "includedThreadIds"):
                async def rejected(frame, **kwargs):
                    self.assertEqual(frame["method"], "thread/list")
                    self.assertIs(frame["params"]["currentAccountOnly"], True)
                    self.assertEqual(frame["params"]["includedThreadIds"], [thread["id"]])
                    backend.pending[frame["id"]].set_exception(
                        RpcError({"code": -32602, "message": f"unknown field '{field}'"}))

                with self.subTest(version=version, field=field), patch.object(backend, "send", side_effect=rejected) as sent:
                    with self.assertRaises(OptionalCapabilityUnavailable) as error:
                        await self.service.sessions(**self.args(thread))
                    sent.assert_awaited_once()
                    data = error.exception.as_dict()
                    self.assertEqual((data["method"], data["field"]), ("thread/list", field))
                    self.assertIn("restart", data["next_step"])
                    self.assertIn("doctor --schema", data["next_step"])
                    self.assertNotIn("0.180.0", data["next_step"])
                    self.assertFalse(data["uncertain"] or data["retryable"])
                    self.assertNotIn("thread/list", backend.unavailable_methods)
                    self.assert_unregistered()

    async def test_active_and_malformed_candidates_at_both_native_boundaries(self):
        thread = await self.native()
        cases = [{"id": "other"}, {"sessionId": "other"}, {"parentThreadId": "parent"},
                 {"source": {"subAgent": {"thread_spawn": {"parent_thread_id": "parent"}}}},
                 {"attachedToThreadId": "parent"}, {"cwd": str(self.base)}, {"cwd": None},
                 {"status": {"type": "active"}}, {"status": {"type": "systemError"}}, {"status": {}},
                 {"status": None}, {"ephemeral": True}, {"canAcceptDirectInput": False},
                 {"canAcceptDirectInput": 1}, {"archived": True}]
        replacements = [{**thread, **update} for update in cases]
        for key in ("id", "sessionId", "cwd", "source", "status", "ephemeral"):
            replacements.append({k: v for k, v in thread.items() if k != key})
        for method in ("thread/list", "thread/read"):
            for candidate in replacements:
                with self.subTest(method=method, candidate=candidate):
                    listing = {"data": [candidate if method == "thread/list" else thread]}
                    with patch.object(self.service.backend, "call", side_effect=[listing, {"thread": candidate}]):
                        with self.assertRaises(BridgeError):
                            await self.service.sessions(**self.args(thread))
                    self.assert_unregistered()

    async def test_existing_owner_still_requires_stopped_native_root(self):
        thread = await self.native()
        task = await self.service.sessions(**self.args(thread, approval_mode="approve_for_me"))
        self.assertEqual(task["approvals_reviewer"], "auto_review")
        before = self.service.task(task["id"])
        with patch.object(self.service.backend, "call", side_effect=[
                {"data": [thread]}, {"thread": {**thread, "status": {"type": "active"}}}]):
            with self.assertRaises(BridgeError) as refused:
                await self.service.sessions(**self.args(thread))
        self.assertEqual(refused.exception.code, "state_conflict")
        self.assertEqual(self.store.all("tasks"), [before])
        for update in ({"parentThreadId": "parent"}, {"sessionId": "other"},
                       {"forkedFromId": "other"}, {"cwd": str(self.base)}):
            with self.subTest(update=update), patch.object(self.service.backend, "call",
                    side_effect=[{"data": [thread]}, {"thread": {**thread, **update}}]):
                with self.assertRaises(BridgeError) as refused:
                    await self.service.sessions(**self.args(thread))
            self.assertEqual(refused.exception.code, "scope_unverified")
            self.assertIn(task["id"], self.service.protocol_quarantine)
            self.assertNotIn(task["id"], self.service.loaded)
            stored, = self.store.all("tasks")
            for field in ("id", "project_id", "thread_id", "session_id", "access", "approval_mode", "native_cwd"):
                self.assertEqual(stored[field], before[field])
            await self.service.resume(task["id"])
            self.assertTrue(self.service.trust.verified(self.service.task(task["id"])))

    async def test_completed_registered_child_cannot_be_reused_as_root(self):
        parent = await self.start_task("native_children")
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(
                lambda: bool(self.service.request_page(parent["id"])["requests"])), 5)
        request, = self.service.request_page(parent["id"])["requests"]
        await self.service.respond(request["id"], {"decision": "decline"})
        await self.until(parent["id"], ("completed",))
        child = self.service.task(request["task_id"])
        self.assertEqual(child["parent_task_id"], parent["id"])
        self.assertEqual(child["status"], "completed")
        with patch.object(self.service.backend, "call", side_effect=AssertionError("native access")):
            with self.assertRaises(BridgeError) as refused:
                await dispatch(self.service, "codex_sessions", {"project_id": child["project_id"],
                    "action": "import", "thread_id": child["thread_id"], "confirm_stopped": True,
                    "operation_id": "child"})
        self.assertEqual(refused.exception.code, "scope_unverified")
        self.assertEqual(self.service.task(child["id"]), child)

    async def test_native_intent_conflicts_prevent_registration(self):
        thread = await self.native()
        original = self.service.backend.call

        async def with_intent(method, params, **kwargs):
            if method == override:
                return reply
            return await original(method, params, **kwargs)

        for override, reply in (
                ("thread/turns/list", {"data": [{"id": "pending", "status": "inProgress"}]}),
                ("thread/goal/get", {"goal": {"threadId": thread["id"], "status": "active"}}),
                ("thread/goal/get", {}), ("thread/queue/list", {"data": [{"id": "queue"}]}),
                ("thread/queue/list", {"data": [], "nextCursor": "more"}),
                ("thread/backgroundTerminals/list", {"data": [{"processId": "command"}]})):
            with self.subTest(method=override, reply=reply), patch.object(self.service.backend, "call", with_intent):
                with self.assertRaises(BridgeError):
                    await self.service.sessions(**self.args(thread))
                self.assert_unregistered()

    async def test_bounded_legacy_lookup_follows_empty_pages_and_refuses_bad_cursors(self):
        thread = await self.native()
        args = self.args(thread)
        for pages in ([{"data": [thread, thread]}], [{"data": [], "nextCursor": ""}],
                      [{"data": [], "nextCursor": value} for value in ("a", "b", "a")],
                      [{"data": [], "nextCursor": str(i)} for i in range(100)]):
            with self.subTest(pages=len(pages)), patch.object(self.service.backend, "call", side_effect=pages) as rpc:
                with self.assertRaises(BridgeError):
                    await self.service.sessions(**args)
                self.assertEqual(rpc.await_count, len(pages))
                self.assert_unregistered()
        original = self.service.backend.call
        cursors = []

        async def paged(method, params, **kwargs):
            if method == "thread/list" and "cwd" in params:
                self.assertNotIn("currentAccountOnly", params)
                self.assertNotIn("includedThreadIds", params)
                cursors.append(params["cursor"])
                if not params["cursor"]:
                    return {"data": [], "nextCursor": "opaque"}
                return {"data": [thread], "nextCursor": None}
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", paged):
            result = await self.service.sessions(**args)
        self.assertEqual(result["thread_id"], thread["id"])
        self.assertEqual(cursors, [None, "opaque", "opaque"])

    async def test_directory_replacement_while_reading_history_invalidates_selection(self):
        thread = await self.native()
        for action in ("list", "import"):
            with self.subTest(action=action):
                gate = self.gate_call(action, "thread/list")
                args = self.args(thread) if action == "import" else {"workdir": str(self.root)}
                pending = asyncio.create_task(self.service.sessions(**args))
                await gate.wait()
                self.root.rename(self.base / ("old-" + action))
                self.root.mkdir()
                gate.release.set()
                with self.assertRaises(BridgeError) as refused:
                    await pending
                self.assertEqual(refused.exception.code, "scope_unverified")
                self.assert_unregistered()

    async def test_concurrent_imports_return_one_owner_and_replay_the_original_result(self):
        thread = await self.native(archived=True)
        # Archived histories need no execution admission. Both operations
        # therefore reach native verification with no pre-existing owner.
        args = self.args(thread, archived=True)
        gate = self.gate_call("first-catalog", "model/list", before=True)
        first = asyncio.create_task(dispatch(self.service, "codex_sessions", {**args, "operation_id": "first"}))
        await gate.wait()
        self.assert_unregistered()
        second = await dispatch(self.service, "codex_sessions", {**args, "operation_id": "second"})
        gate.release.set()
        reused = await first
        self.assertFalse(second["already_registered"])
        self.assertTrue(reused["already_registered"])
        self.assertEqual(reused["id"], second["id"])
        self.assertEqual(len(self.store.all("tasks")), 1)
        self.assertEqual(len(self.store.all("projects")), 1)
        events = self.store.events(0, 50, task_id=second["id"])["events"]
        self.assertEqual(sum(event["kind"] == "bridge/imported" for event in events), 1)
        with patch.object(self.service.backend, "call", side_effect=AssertionError("replayed native work")):
            replay = await dispatch(self.service, "codex_sessions", {**args, "request_id": "second"})
            self.assertEqual(replay, second)
            with self.assertRaises(BridgeError) as changed:
                await dispatch(self.service, "codex_sessions", {**args, "archived": False, "request_id": "second"})
            self.assertEqual(changed.exception.code, "operation_conflict")

    async def test_disjoint_project_admissions_racing_for_same_thread_do_not_change_its_owner(self):
        thread = await self.native()
        other = self.base / "other"
        other.mkdir()
        gate = self.gate_call("other-catalog", "model/list", before=True)
        original = self.service.backend.call

        async def moved(method, params, **kwargs):
            # Each caller sees internally consistent native history, even
            # though the project observed by one conflicts with the other.
            if self.service.current_operation.get() == "other":
                if method == "thread/list":
                    return {"data": [{**thread, "cwd": str(other)}]}
                if method == "thread/read":
                    return {"thread": {**thread, "cwd": str(other)}}
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", moved):
            pending = asyncio.create_task(dispatch(self.service, "codex_sessions",
                self.args(thread, workdir=str(other), operation_id="other")))
            await gate.wait()
            owner = await dispatch(self.service, "codex_sessions", self.args(thread, operation_id="owner"))
            gate.release.set()
            with self.assertRaises(BridgeError) as refused:
                await pending
        self.assertEqual(refused.exception.code, "scope_unverified")
        self.assertFalse(refused.exception.uncertain)
        self.assertEqual(self.store.task_for_thread(thread["id"])["id"], owner["id"])
        self.assertEqual(len(self.store.all("tasks")), 1)
        self.assertEqual([p["path"] for p in self.store.all("projects")], [str(self.root)])
        self.assertIsNone(self.store.db.execute("SELECT * FROM admissions").fetchone())

    async def test_registration_rollback_does_not_leave_a_project_or_partial_task(self):
        thread = await self.native()
        before = self.store.highwater()
        with patch.object(self.service.resources, "imported", side_effect=BridgeError("storage fault")):
            with self.assertRaisesRegex(BridgeError, "storage fault"):
                await self.service.sessions(**self.args(thread))
        self.assert_unregistered()
        self.assertEqual(self.store.highwater(), before)
        result = await self.service.sessions(**self.args(thread))
        self.assertFalse(result["already_registered"])
        self.assertEqual(len(self.store.all("tasks")), 1)

    async def test_keyed_registration_rollback_is_a_certain_refusal_on_alias_replay(self):
        thread = await self.native()
        errors = []
        with patch.object(self.service.resources, "imported", side_effect=OSError("storage fault")) as bind:
            for alias in ("operation_id", "request_id"):
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, "codex_sessions", self.args(thread, **{alias: "rolled-back"}))
                errors.append(caught.exception.as_dict())
                self.assert_unregistered()
        bind.assert_called_once()
        self.assertEqual(errors[0], errors[1])
        self.assertFalse(errors[0]["uncertain"])
        self.assertEqual(errors[0]["message"], "storage fault")
        row = self.store.db.execute("SELECT state,task_id,result FROM operations WHERE id='rolled-back'").fetchone()
        self.assertEqual((row["state"], row["task_id"]), ("done", None))
        self.assertTrue(json.loads(row["result"])["operation_rejected"])

    async def test_work_appearing_after_resume_acknowledgement_blocks_import_success(self):
        thread = await self.native()
        original = self.service.backend.call
        resumed = False

        async def late_queue(method, params, **kwargs):
            nonlocal resumed
            if method == "thread/resume":
                resumed = True
            if method == "thread/queue/list" and resumed:
                return {"data": [{"id": "late", "clientUserMessageId": "new", "input": []}], "nextCursor": None}
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", late_queue):
            with self.assertRaises(BridgeError) as refused:
                await dispatch(self.service, "codex_sessions", self.args(thread, operation_id="late-queue"))
        self.assertTrue(refused.exception.uncertain)
        task, = self.store.all("tasks")
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertNotIn(task["id"], self.service.loaded)
        self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_resume_race_retains_recoverable_ownership_and_never_replays(self):
        thread = await self.native()
        args = self.args(thread, operation_id="import")
        original = self.service.backend.call
        methods = []

        async def active_on_resume(method, params, **kwargs):
            methods.append(method)
            result = await original(method, params, **kwargs)
            if method == "thread/resume":
                result["thread"]["status"] = {"type": "active", "activeFlags": []}
            return result

        with patch.object(self.service.backend, "call", active_on_resume):
            for _ in range(2):
                with self.assertRaises(BridgeError) as refused:
                    await dispatch(self.service, "codex_sessions", args)
                self.assertTrue(refused.exception.uncertain)
        self.assertEqual(methods.count("thread/resume"), 1)
        self.assertNotIn("turn/start", methods)
        task, = self.store.all("tasks")
        self.assertEqual(task["thread_id"], thread["id"])
        self.assertNotIn(task["id"], self.service.loaded)
        self.assertTrue(self.store.claims(task_id=task["id"]))
        row = self.store.db.execute("SELECT state,task_id,result FROM operations WHERE id='import'").fetchone()
        self.assertEqual((row["state"], row["task_id"]), ("uncertain", task["id"]))
        self.assertTrue(json.loads(row["result"])["error_data"]["uncertain"])
        with self.assertRaises(BridgeError):
            await dispatch(self.service, "codex_sessions", {**args, "operation_id": "repeat"})
        recovered = await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": "recover"})
        self.assertEqual(recovered["status"], "idle")
        self.assertEqual(len(self.store.all("tasks")), 1)

    async def legacy_external_fork(self, *, archived=False):
        source = await self.native()
        fork = (await self.service.backend.call("thread/fork", {"threadId": source["id"],
            "excludeTurns": True, "ephemeral": False, "deferGoalContinuation": True}))["thread"]
        if archived:
            await self.service.backend.call("thread/archive", {"threadId": fork["id"]})
        imported = await dispatch(self.service, "codex_sessions", self.args(fork, archived=archived, operation_id="old-import"))
        self.assertEqual(imported["native_forked_from_id"], source["id"])
        await self.service.close()
        # v0.4 imported this external fork without recording its source. Keep
        # the real receipt, event, settings, turn history and owner on restart.
        task = self.store.get("tasks", imported["id"])
        task.pop("native_forked_from_id")
        task.pop("requested_settings")
        if archived:
            task.pop("session_id")  # Old archived imports had never been resumed.
        with self.store.transaction():
            self.store.save("tasks", task)
            self.store.db.execute("""UPDATE operations SET result=json_remove(result,
                '$.native_forked_from_id','$.requested_settings','$.already_registered') WHERE id='old-import'""")
        self.service = self.new_service()
        await self.service.ensure_backend()
        return self.service.task(task["id"]), source["id"]

    async def test_archived_legacy_import_checks_lineage_before_unarchive_and_persists_matching_reply(self):
        task, source = await self.legacy_external_fork(archived=True)
        self.service.backend.version = "codex-cli 0.180.0"
        self.service.backend.compatibility = codex_compatibility(self.service.backend.version)
        args = {"action": "unarchive", "task_id": task["id"], "operation_id": "restore-archive"}
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            restored = await dispatch(self.service, "codex_archive", args)
            self.assertEqual(await dispatch(self.service, "codex_archive", args), restored)
        calls = [c.args[0] for c in rpc.await_args_list]
        self.assertEqual(calls.count("thread/unarchive"), 1)
        self.assertEqual(calls[:3], ["thread/list", "thread/read", "thread/list"])
        for call in (rpc.await_args_list[0], rpc.await_args_list[2]):
            self.assertIs(call.args[1]["archived"], True)
            self.assertIs(call.args[1]["currentAccountOnly"], True)
            self.assertEqual(call.args[1]["includedThreadIds"], [task["thread_id"]])
        self.assertNotIn("thread/resume", calls)
        self.assertNotIn("turn/start", calls)
        self.assertFalse(read_fake_history(self.state)[task["thread_id"]]["archived"])
        self.assertFalse(restored["archived"])
        self.assertEqual(restored["native_forked_from_id"], source)
        self.assertEqual(restored["session_id"], task["thread_id"])
        self.assertNotIn(task["id"], self.service.loaded)
        self.assertFalse(self.service.trust.restoring)
        await self.service.resume(task["id"])
        self.assertTrue(self.service.trust.verified(self.service.task(task["id"])))

    async def test_archive_conflicting_lineage_or_missing_proof_never_sends_unarchive(self):
        task, _ = await self.legacy_external_fork(archived=True)
        original = self.service.backend.call
        for fault in ("hidden", "thread/read", "thread/list", "null-list-changed-read", "missing-proof"):
            methods = []
            if fault == "missing-proof":
                self.store.db.execute("DELETE FROM events WHERE kind='bridge/imported' AND task_id=?", (task["id"],))
                self.store.db.execute("UPDATE operations SET state='uncertain' WHERE id='old-import'")

            async def bad_lineage(method, params, **kwargs):
                methods.append(method)
                result = await original(method, params, **kwargs)
                if method == "thread/list" and "cwd" in params:
                    if fault == "hidden":
                        result["data"] = []
                    elif fault == method:
                        result["data"][0]["forkedFromId"] = "different"
                    elif fault == "null-list-changed-read":
                        result["data"][0]["forkedFromId"] = None
                if method == "thread/read" and (fault == method or
                        fault == "null-list-changed-read" and methods.count(method) == 2):
                    result["thread"]["forkedFromId"] = "different"
                return result

            with self.subTest(fault=fault), patch.object(self.service.backend, "call", bad_lineage):
                with self.assertRaises(BridgeError) as refused:
                    await dispatch(self.service, "codex_archive",
                                   {"action": "unarchive", "task_id": task["id"], "operation_id": fault})
                self.assertEqual(refused.exception.code, "scope_unverified")
                self.assertFalse(refused.exception.uncertain)
                self.assertNotIn("thread/unarchive", methods)
                self.assertEqual(self.service.task(task["id"]), task)
                self.assertTrue(read_fake_history(self.state)[task["thread_id"]]["archived"])
                self.assertFalse(self.service.trust.restoring)

    async def test_null_list_source_needs_consistent_reads_and_unarchive_ack(self):
        task, source = await self.legacy_external_fork(archived=True)
        original = self.service.backend.call
        reads = []

        async def pinned_history(method, params, **kwargs):
            result = await original(method, params, **kwargs)
            if method == "thread/list" and "cwd" in params:
                # Both native pins can omit this fact from a listing.
                result["data"][0]["forkedFromId"] = None
            if method == "thread/read":
                reads.append(result["thread"]["forkedFromId"])
            if method == "thread/unarchive":
                self.assertEqual(reads, [source, source])
                # The reader may queue this notification before the awaiting
                # operation commits the authority-bearing response.
                await self.service.on_message({"method": "thread/unarchived", "params": {"threadId": task["thread_id"]}})
                self.assertTrue(self.service.task(task["id"])["archived"])
                self.assertNotIn("native_forked_from_id", self.service.task(task["id"]))
            return result

        with patch.object(self.service.backend, "call", pinned_history):
            restored = await self.service.archive(task["id"], "unarchive")
        self.assertFalse(restored["archived"])
        self.assertEqual(restored["native_forked_from_id"], source)
        self.assertFalse(self.service.trust.restoring)

    async def test_legacy_unarchive_rejects_a_null_first_read_before_native_write(self):
        await self.check_null_first_read(archived=True)

    async def test_legacy_resume_rejects_a_null_first_read_before_native_write(self):
        task = await self.check_null_first_read(archived=False)
        # On the same owner a malformed recovery read cannot establish
        # inactivity. The failure report must retain a fresh workspace hold.
        args = {"task_id": task["id"], "operation_id": "malformed-recovery"}
        with patch.object(self.service.backend, "call", return_value={}) as malformed:
            with self.assertRaises(BridgeError) as caught:
                await dispatch(self.service, "codex_resume", args)
        self.assertEqual([call.args[0] for call in malformed.await_args_list], ["thread/read"])
        self.assertEqual(caught.exception.code, "native_protocol_incompatible")
        self.assertTrue(caught.exception.uncertain)
        claim, = self.store.claims(task_id=task["id"])
        self.assertEqual(claim["data"], {"reason": "operation_outcome", "operation_id": "malformed-recovery"})
        row = self.store.db.execute("SELECT state FROM operations WHERE id='malformed-recovery'").fetchone()
        self.assertEqual(row["state"], "uncertain")
        verified = await dispatch(self.service, "codex_resume", {**args, "operation_id": "good-recovery"})
        self.assertFalse(verified["workspace_reserved"])

    async def test_legacy_nonfork_can_unarchive_after_two_null_source_reads(self):
        thread = await self.native(archived=True)
        imported = await self.service.sessions(**self.args(thread, archived=True))
        task = self.service.task(imported["id"])
        for key in ("native_forked_from_id", "requested_settings", "session_id"):
            task.pop(key)
        self.store.save("tasks", task)
        original = self.service.backend.call
        reads = []

        async def no_source(method, params, **kwargs):
            if method == "thread/unarchive":
                self.assertEqual(reads, [None, None])
            result = await original(method, params, **kwargs)
            if method == "thread/list":
                for row in result["data"]:
                    row["forkedFromId"] = None
            elif method == "thread/read":
                reads.append(result["thread"].setdefault("forkedFromId", None))
            return result

        with patch.object(self.service.backend, "call", no_source):
            restored = await self.service.archive(task["id"], "unarchive")
        self.assertEqual(restored["id"], task["id"])
        self.assertFalse(restored["archived"])
        self.assertIsNone(restored.get("native_forked_from_id"))

    async def check_null_first_read(self, *, archived):
        task, source = await self.legacy_external_fork(archived=archived)
        tool = "codex_archive" if archived else "codex_resume"
        args = {"task_id": task["id"], **({"action": "unarchive"} if archived else {})}
        original = self.service.backend.call
        reads, writes = [], []

        async def missing_lineage(method, params, **kwargs):
            if method in ("thread/unarchive", "thread/resume", "turn/start"):
                writes.append(method)
            result = await original(method, params, **kwargs)
            if method == "thread/list":
                for row in result["data"]:
                    row["forkedFromId"] = None
            if method == "thread/read" and params["threadId"] == task["thread_id"]:
                if not reads:
                    result["thread"]["forkedFromId"] = None
                reads.append(result["thread"]["forkedFromId"])
            return result

        with patch.object(self.service.backend, "call", missing_lineage):
            for pin in ("0.167.0", "0.180.0"):
                self.service.backend.version = "codex-cli " + pin
                self.service.backend.compatibility = codex_compatibility(self.service.backend.version)
                if pin == "0.180.0":
                    self.store.claim(task["id"], "uncertain", "uncertain", {"reason": "prior_scope_check"})
                claims = self.store.claims(task_id=task["id"])
                reads.clear()
                key = "disagree-" + pin
                errors = []
                for alias in ("operation_id", "request_id"):
                    with self.assertRaises(BridgeError) as refused:
                        await dispatch(self.service, tool, {**args, alias: key})
                    errors.append(refused.exception.as_dict())
                self.assertEqual(writes, [])
                self.assertEqual(reads, [None, source])
                self.assertEqual(errors[0], errors[1])
                self.assertEqual(errors[0]["code"], "scope_unverified")
                self.assertFalse(errors[0]["uncertain"])
                row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (key,)).fetchone()
                self.assertEqual(row["state"], "done")
                self.assertTrue(json.loads(row["result"])["operation_rejected"])
                self.assertEqual(self.store.claims(task_id=task["id"]), claims)
                self.assertEqual(self.service.task(task["id"]), task)
                self.assertEqual(read_fake_history(self.state)[task["thread_id"]].get("archived", False), archived)
                self.assertFalse(self.service.trust.restoring)
            restored = await dispatch(self.service, tool, {**args, "operation_id": "verified-restore"})
        self.assertEqual(writes, ["thread/unarchive" if archived else "thread/resume"])
        self.assertEqual((restored["id"], restored["native_forked_from_id"]), (task["id"], source))
        self.assertFalse(restored["archived"])
        if archived:
            await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": "verified-resume"})
        self.assertTrue(self.service.trust.verified(self.service.task(task["id"])))
        self.assertFalse(self.store.claims(task_id=task["id"]))
        return restored

    async def test_changed_archived_import_revision_aborts_before_native_write(self):
        task, _ = await self.legacy_external_fork(archived=True)
        gate = self.gate_call("read", "thread/read")
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            pending = asyncio.create_task(self.service.archive(task["id"], "unarchive"))
            await gate.wait()
            self.service.lifecycle.metadata(task["id"], {"name": "newer"})
            gate.release.set()
            with self.assertRaises(BridgeError):
                await pending
        self.assertNotIn("thread/unarchive", [call.args[0] for call in rpc.await_args_list])
        self.assertFalse(self.service.trust.restoring)
        self.assertEqual(self.service.task(task["id"])["name"], "newer")
        self.assertTrue(read_fake_history(self.state)[task["thread_id"]]["archived"])

    async def test_unarchive_transport_refusal_or_prewrite_timeout_restores_the_original_state(self):
        await self.check_unarchive_transport(-32000, ("refuse", "timeout", "prior", "contradiction"))

    async def test_unarchive_cached_unavailability_and_contradictory_method_not_found(self):
        await self.check_unarchive_transport(-32601, ("cached", "refuse", "contradiction"))

    async def test_applied_unarchive_with_method_not_found_and_no_notification_keeps_claim(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.archive(task["id"])
        backend = self.service.backend
        original, writes = backend._reply, []

        def replace_ack(message):
            request = backend._requests.get(message["id"])
            if request and request[0] == "thread/unarchive" and "result" in message:
                writes.append(message["result"]["thread"]["id"])
                return original({"id": message["id"], "error": {"code": -32601, "message": "Unexpected refusal"}})
            return original(message)

        with patch.object(backend, "_reply", replace_ack):
            for alias in ("operation_id", "request_id"):
                with self.assertRaises(BridgeError) as refused:
                    await dispatch(self.service, "codex_archive",
                                   {"action": "unarchive", "task_id": task["id"], alias: "applied-restore"})
                self.assertTrue(refused.exception.uncertain)
        self.assertEqual(writes, [task["thread_id"]])
        self.assertFalse(read_fake_history(self.state)[task["thread_id"]]["archived"])
        self.assertEqual(self.store.db.execute("SELECT state FROM operations WHERE id='applied-restore'").fetchone()[0],
                         "uncertain")
        self.assertEqual(self.service.claim_snapshot(task["id"], "uncertain")["state"], "uncertain")

    async def check_unarchive_transport(self, native_code, cases):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.archive(task["id"])
        before = self.service.task(task["id"])
        backend = self.service.backend
        write, send = backend.process.stdin.write, backend.send
        for kind in cases:
            sent, errors = [], []
            unavailable = {"thread/unarchive"} if kind == "cached" else set()
            if kind == "prior":
                self.store.claim(task["id"], "uncertain", "uncertain", {"reason": "older"})

            async def expire(message, **kwargs):
                if message.get("method") == "thread/unarchive" and kind == "timeout":
                    kwargs["deadline"] = 0
                await send(message, **kwargs)

            def refuse(data):
                message = json.loads(data)
                if message.get("method") != "thread/unarchive":
                    return write(data)
                sent.append(message)
                if kind == "contradiction":
                    notification = {"method": "thread/unarchived", "params": {"threadId": task["thread_id"]}}
                    backend.process.stdout.feed_data((json.dumps(notification) + "\n").encode())
                reply = {"id": message["id"], "error": {"code": native_code, "message": "Refused"}}
                backend.process.stdout.feed_data((json.dumps(reply) + "\n").encode())

            with (self.subTest(kind=kind), patch.object(backend, "unavailable_methods", unavailable),
                  patch.object(backend, "send", expire),
                  patch.object(backend.process.stdin, "write", refuse)):
                for alias in ("operation_id", "request_id"):
                    with self.assertRaises(BridgeError) as caught:
                        await dispatch(self.service, "codex_archive", {"task_id": task["id"],
                                       "action": "unarchive", alias: kind})
                    errors.append(caught.exception.as_dict())
                before_write = kind in ("timeout", "cached")
                self.assertEqual(len(sent), 0 if before_write else 1)
                self.assertFalse(self.service.trust.restoring)
                row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (kind,)).fetchone()
                saved = json.loads(row["result"])
                expected = ("optional_native_capability_unavailable" if native_code == -32601
                            else "native_timeout" if kind == "timeout" else "native_rejected")
                for error in (*errors, saved["error_data"]):
                    self.assertEqual(error["code"], expected)
                    self.assertEqual(error["uncertain"], kind == "contradiction")
                if kind == "contradiction":
                    self.assertEqual(row["state"], "uncertain")
                    self.assertNotIn("operation_refused", saved)
                    self.assertNotIn("operation_rejected", saved)
                    self.assertTrue(any(c["kind"] == "uncertain" and c["data"].get("reason") == "unarchive"
                                        for c in self.store.claims(task_id=task["id"])))
                    continue
                self.assertEqual(errors[0], errors[1])
                self.assertEqual(row["state"], "done")
                self.assertTrue(saved["operation_rejected" if before_write else "operation_refused"])
                self.assertEqual(self.service.task(task["id"]), before)
                self.assertTrue(read_fake_history(self.state)[task["thread_id"]]["archived"])
                claims = self.store.claims(task_id=task["id"])
                if kind == "prior":
                    self.assertEqual([(c["kind"], c["state"], c["data"]) for c in claims],
                                     [("uncertain", "uncertain", {"reason": "older"})])
                    self.store.claim(task["id"], "uncertain", "inactive")
                else:
                    self.assertFalse(claims)

    async def test_archive_recovery_discards_temporary_candidate_after_untrusted_reply(self):
        task, _ = await self.legacy_external_fork(archived=True)
        original = self.service.backend.call

        async def wrong_source(method, params, **kwargs):
            if method == "thread/unarchive":
                self.assertTrue(self.service.trust.restoring)
                reply = await original("thread/read", {"threadId": task["thread_id"], "includeTurns": False})
                reply["thread"]["forkedFromId"] = "different"
                return reply
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", wrong_source), self.assertRaises(BridgeError):
            await self.service.archive(task["id"], "unarchive")
        self.assertFalse(self.service.trust.restoring)
        self.assertTrue(self.service.task(task["id"])["archived"])
        self.assertNotIn("native_forked_from_id", self.service.task(task["id"]))
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_post_acknowledgement_error_keeps_unarchive_uncertain_and_never_replays(self):
        task, _ = await self.legacy_external_fork(archived=True)
        original = self.service.backend.call
        writes = []

        async def late_error(method, params, **kwargs):
            result = await original(method, params, **kwargs)
            if method == "thread/unarchive":
                writes.append(params["threadId"])
                raise RpcError({"code": -32000, "message": "Later failure"})
            return result

        with patch.object(self.service.backend, "call", late_error):
            for alias in ("request_id", "operation_id"):
                with self.assertRaises(BridgeError) as refused:
                    await dispatch(self.service, "codex_archive",
                                   {"task_id": task["id"], "action": "unarchive", alias: "late-restore"})
                self.assertTrue(refused.exception.uncertain)
        self.assertEqual(writes, [task["thread_id"]])
        self.assertFalse(self.service.trust.restoring)
        self.assertFalse(read_fake_history(self.state)[task["thread_id"]]["archived"])
        self.assertTrue(self.store.claims(task_id=task["id"]))
        self.assertNotIn("native_forked_from_id", self.service.task(task["id"]))
        self.assertEqual(self.store.db.execute("SELECT state FROM operations WHERE id='late-restore'").fetchone()[0],
                         "uncertain")

    async def test_upgrade_confirms_legacy_external_fork_before_persisting_source(self):
        task, source = await self.legacy_external_fork()
        self.service.backend.version = "codex-cli 0.180.0"
        self.service.backend.compatibility = codex_compatibility(self.service.backend.version)
        changes = self.store.db.total_changes
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            self.assertEqual(await legacy_fork_source(self.service, task), source)
        self.assertEqual([call.args[0] for call in rpc.await_args_list], ["thread/list", "thread/read", "thread/list"])
        for call in (rpc.await_args_list[0], rpc.await_args_list[2]):
            self.assertEqual(call.args[1]["includedThreadIds"], [task["thread_id"]])
            self.assertIs(call.args[1]["currentAccountOnly"], True)
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertNotIn("native_forked_from_id", self.service.task(task["id"]))
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            resumed = await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": "restore"})
        self.assertEqual(resumed["id"], task["id"])
        self.assertEqual(resumed["native_forked_from_id"], source)
        self.assertEqual(self.service.task(task["id"])["native_forked_from_id"], source)
        self.assertTrue(self.service.trust.verified(self.service.task(task["id"])))
        methods = [call.args[0] for call in rpc.await_args_list]
        self.assertLess(methods.index("thread/list"), methods.index("thread/read"))
        self.assertLess(methods.index("thread/read"), methods.index("thread/resume"))
        self.assertNotIn("turn/start", methods)

    async def test_legacy_fork_must_have_durable_evidence_for_the_exact_owner(self):
        task, source = await self.legacy_external_fork()
        db = self.store.db
        db.execute("DELETE FROM events WHERE kind='bridge/imported' AND task_id=?", (task["id"],))
        self.assertEqual(await legacy_fork_source(self.service, task), source)  # Successful bound receipt.
        self.store.event(task["id"], "bridge/imported", {"thread_id": "unrelated"})
        db.execute("UPDATE operations SET result=json_set(result,'$.thread_id','unrelated') WHERE id='old-import'")
        with patch.object(self.service.backend, "call", side_effect=AssertionError("missing evidence")):
            self.assertIsNone(await legacy_fork_source(self.service, task))
        with self.assertRaises(BridgeError):
            await self.service.resume(task["id"], rebuild=False)
        self.assertNotIn("native_forked_from_id", self.service.task(task["id"]))
        self.assertNotIn(task["id"], self.service.loaded)

    async def test_ordinary_legacy_import_can_rejoin_active_work_without_learning_a_source(self):
        thread = await self.native()
        result = await dispatch(self.service, "codex_sessions", self.args(thread, operation_id="import"))
        active = await dispatch(self.service, "codex_send", {"task_id": result["id"], "prompt": "hold",
                                                            "operation_id": "hold"})
        task = self.service.task(result["id"])
        task.pop("native_forked_from_id")
        task.pop("requested_settings")
        self.store.save("tasks", task)
        self.service.trust.reset()
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as rpc:
            restored = await self.service.resume(task["id"], rebuild=False)
        self.assertEqual((restored["status"], restored["turn_id"]), ("running", active["turn_id"]))
        self.assertIsNone(restored.get("native_forked_from_id"))
        self.assertTrue(self.service.trust.verified(self.service.task(task["id"])))
        self.assertNotIn("turn/start", [call.args[0] for call in rpc.await_args_list])

    async def test_legacy_fork_visibility_or_lineage_conflict_cannot_establish_authority(self):
        task, source = await self.legacy_external_fork()
        original = self.service.backend.call
        for fault in ("hidden", "read", "active", "other-project", "resume"):
            methods = []

            async def conflict(method, params, **kwargs):
                methods.append(method)
                result = await original(method, params, **kwargs)
                if fault == "hidden" and method == "thread/list":
                    result["data"] = []
                if method == "thread/read":
                    if fault == "read":
                        result["thread"]["forkedFromId"] = "other"
                    elif fault == "active":
                        result["thread"]["status"] = {"type": "active", "activeFlags": []}
                    elif fault == "other-project":
                        result["thread"]["cwd"] = str(self.base)
                if fault == "resume" and method == "thread/resume":
                    self.assertEqual(result["thread"]["forkedFromId"], source)
                    result["thread"]["forkedFromId"] = "other"
                return result

            with self.subTest(fault=fault), patch.object(self.service.backend, "call", conflict):
                with self.assertRaises(BridgeError):
                    await self.service.resume(task["id"], rebuild=False)
                self.assertEqual(methods.count("thread/resume"), int(fault == "resume"))
                self.assertNotIn("turn/start", methods)
                self.assertNotIn("native_forked_from_id", self.service.task(task["id"]))
                self.assertNotIn(task["id"], self.service.loaded)
