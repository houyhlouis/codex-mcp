"""Session identity, effective scope and ordering at the native write boundary."""

import asyncio
import copy
import json
from contextlib import contextmanager
from unittest.mock import patch

from codex_local_mcp.contract import codex_compatibility
from codex_local_mcp.protocol_tasks import ProtocolTasks
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer, wait_for
from tests.test_service import ServiceHarness


PINS = ("0.167.0", "0.180.0")
FOREIGN = "00000000-0000-4000-8000-000000000000"
TRUSTED_FIELDS = ("thread_id", "session_id", "native_cwd", "native_permission_profile",
                  "verified_generation", "approval_mode", "approvals_reviewer", "native_approval_policy")


class SessionTrustTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    def view(self, task):
        return self.service.get(task["id"], view="permissions")["permission_view"]

    def writes(self, method):
        return [entry["message"] for entry in self.service.backend.frames
                if entry["direction"] == "outbound" and entry["message"].get("method") == method]

    async def notify(self, task, method="thread/closed", **fields):
        await self.service.on_message({"method": method, "params": {"threadId": task["thread_id"], **fields}})

    @contextmanager
    def substitute(self, method, mutate):
        original = self.service.backend.call

        async def invoke(name, params, **kwargs):
            result = await original(name, params, **kwargs)
            if name == method:
                mutate(result)
            return result

        with patch.object(self.service.backend, "call", invoke):
            yield

    def settings_event(self, task, *, complete=True):
        settings = {"model": task["model"], "modelProvider": "test", "cwd": task["project"],
            "approvalPolicy": "on-request", "approvalsReviewer": "user",
            "activePermissionProfile": {"id": task["native_permission_profile"]},
            "collaborationMode": {"mode": "default", "settings": {"model": task["model"]}},
            "sandboxPolicy": {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False,
                              "excludeTmpdirEnvVar": True, "excludeSlashTmp": True}}
        if complete:
            settings["environments"] = [{"environmentId": "local", "cwd": task["project"],
                                         "runtimeWorkspaceRoots": [task["project"]]}]
        return settings

    async def idle(self):
        task = await self.start_task()
        task = await self.until(task["id"], ("completed",))
        await self.service.reconcile_claims(task["id"])
        self.service.backend.frames.clear()
        return task

    async def test_creation_checks_the_entire_identity_before_attaching(self):
        for index, fault in enumerate(({"sessionId": FOREIGN}, {"id": True}, {"id": ""},
                                       {"parentThreadId": FOREIGN}, {"forkedFromId": FOREIGN})):
            with self.subTest(fault=fault):
                key = f"invalid-root-{index}"
                with self.substitute("thread/start", lambda result: result["thread"].update(fault)):
                    with self.assertRaises(BridgeError):
                        await self.start_task(path=key, key=key)
                task = next(task for task in self.store.all("tasks") if task["project"].endswith(key))
                self.assertIsNone(task["thread_id"])
                self.assertNotIn("session_id", task)
                self.assertNotIn("verified_generation", task)
                self.assertNotIn(task["id"], self.service.loaded)
                self.assertFalse(self.view(task)["effective"]["verified"])
                self.assertTrue(self.store.claims(task_id=task["id"]))
                await self.service.resume(task["id"])  # Durable evidence that no turn was attached.
        self.assertEqual(self.writes("turn/start"), [])

    async def test_no_network_default_can_authorize_a_missing_native_acknowledgement(self):
        self.service.backend.reported_version = "codex-cli 0.181.0"
        for access in ("read", "write"):
            with self.subTest(access=access):
                project = self.root / ("missing-network-" + access)
                self.service.projects("create", str(project))
                with self.substitute("thread/start", lambda result: result["sandbox"].pop("networkAccess")):
                    with self.assertRaises(BridgeError) as failure:
                        await dispatch(self.service, "codex_start", {"workdir": str(project), "access": access,
                            "prompt": "hold", "operation_id": "missing-network-" + access})
                self.assertEqual(failure.exception.code, "scope_unverified")
                task = next(task for task in self.store.all("tasks") if task["project"] == str(project))
                self.assertFalse(self.view(task)["effective"]["verified"])
                self.assertNotIn(task["id"], self.service.loaded)
                await self.service.resume(task["id"])
        self.assertEqual(self.writes("turn/start"), [])

    async def test_start_cannot_alias_an_existing_owner(self):
        first = await self.idle()
        identity = first["thread_id"]
        with self.substitute("thread/start", lambda result: result["thread"].update(id=identity, sessionId=identity)):
            with self.assertRaises(BridgeError):
                await self.start_task(path="other", key="other")
        self.assertEqual(self.service.task_for_thread(identity)["id"], first["id"])
        self.assertTrue(self.view(first)["effective"]["verified"])
        self.assertEqual(self.writes("turn/start"), [])

    async def test_resume_quarantines_identity_and_environment_mismatches(self):
        task = await self.idle()
        faults = ({"id": None}, {"id": " "}, {"id": FOREIGN}, {"sessionId": None}, {"sessionId": FOREIGN},
            {"sessionId": []}, {"parentThreadId": FOREIGN}, {"rootThreadId": FOREIGN},
            {"source": {"subAgent": {"thread_spawn": {"parent_thread_id": FOREIGN}}}},
            {"environments": None}, {"environments": []}, {"environments": [{}]},
            {"environments": [{"environmentId": "remote", "cwd": task["project"], "runtimeWorkspaceRoots": [task["project"]]}]},
            {"environments": [{"environmentId": "local", "cwd": task["project"], "runtimeWorkspaceRoots": [str(self.root)]}]},
            {"status": {"type": "notLoaded"}}, {"cwd": str(self.root)})
        for fault in faults:
            with self.subTest(fault=fault):
                self.service.loaded.discard(task["id"])
                with self.substitute("thread/resume", lambda result: result["thread"].update(fault)):
                    with self.assertRaises(BridgeError) as failure:
                        await self.service.resume(task["id"])
                self.assertEqual(failure.exception.code, "scope_unverified")
                stored = self.service.task(task["id"])
                self.assertEqual([stored[k] for k in TRUSTED_FIELDS], [task[k] for k in TRUSTED_FIELDS])
                self.assertIn(task["id"], self.service.protocol_quarantine)
                self.assertNotIn(task["id"], self.service.loaded)
                self.assertTrue(self.store.claims(task_id=task["id"]))
                with self.assertRaises(BridgeError):
                    await self.service.send(task["id"], "never sent")
                await self.service.resume(task["id"])
                self.assertTrue(self.view(task)["effective"]["verified"])
        self.assertEqual(self.writes("turn/start"), [])

    async def test_fork_requires_new_root_and_exact_source_in_both_projections(self):
        task = await self.idle()
        for fault in ({"id": task["thread_id"], "sessionId": task["thread_id"]}, {"forkedFromId": None},
                      {"forkedFromId": FOREIGN}, {"parentThreadId": FOREIGN}, {"sessionId": FOREIGN}):
            with self.subTest(fault=fault):
                with self.substitute("thread/fork", lambda result: result["thread"].update(fault)):
                    with self.assertRaises(BridgeError):
                        await self.service.fork(task["id"])
                self.assertEqual(len(self.store.all("tasks")), 1)
                self.assertTrue(self.store.claims(task_id=task["id"]))
                await self.service.resume(task["id"])
        for version in PINS:
            self.service.backend.version = "codex-cli " + version
            self.service.backend.compatibility = codex_compatibility(self.service.backend.version)
            fork = await self.service.fork(task["id"])
            self.assertNotEqual(fork["thread_id"], task["thread_id"])
            self.assertEqual(fork["native_forked_from_id"], task["thread_id"])
            self.assertEqual(fork["session_id"], fork["thread_id"])
            await self.notify(fork)
            self.assertEqual((await self.service.resume(fork["id"]))["session_id"], fork["session_id"])

    async def test_child_identity_validated_before_new_and_existing_adoption(self):
        parent = await self.start_task("native_children")
        await wait_for(self.service, lambda: self.service.requests(parent["id"]))
        request, = self.service.requests(parent["id"])
        child = self.service.task(request["task_id"])
        backend = self.service.backend
        params = {"threadId": child["thread_id"], "excludeTurns": True}
        source = await backend.call("thread/resume", params)
        thread = source["thread"]
        self.assertEqual(thread["sessionId"], parent["thread_id"])
        for existing in (False, True):
            target = thread if existing else {**thread, "id": "new-child"}
            for fault in ({"parentThreadId": FOREIGN}, {"id": FOREIGN}, {"sessionId": FOREIGN},
                          {"attachedToThreadId": FOREIGN},
                          {"source": {"subAgent": {"thread_spawn": {"parent_thread_id": FOREIGN}}}},
                          {"rootThreadId": FOREIGN}, {"parentThreadId": None, "source": "appServer"}):
                with self.subTest(existing=existing, fault=fault):
                    if existing:
                        self.service.loaded.discard(child["id"])
                    bad = {**source, "thread": {**target, **fault}}
                    with patch.object(backend, "call", return_value=bad) as rpc:
                        with self.assertRaises(BridgeError):
                            await self.service.adopt_thread(target, set())
                        self.assertEqual([call.args[0] for call in rpc.await_args_list], ["thread/resume"])
                    self.assertEqual(len(self.store.all("tasks")), 2)
                    self.assertTrue(self.store.claims(task_id=parent["id"]))
                    if existing:
                        self.assertFalse(self.view(child)["effective"]["verified"])
                        self.assertEqual(self.service.task(child["id"])["session_id"], parent["thread_id"])
                        self.assertEqual(self.store.get("requests", request["id"])["status"], "expired")
                        await self.service.resume(child["id"])
        self.assertEqual(len(self.writes("turn/start")), 1)

    async def test_manual_automatic_alias_and_managed_reviewer(self):
        task = await self.idle()
        for version in PINS:
            self.service.backend.version = "codex-cli " + version
            self.service.backend.compatibility = codex_compatibility(self.service.backend.version)
            for native, mode in (("guardian_subagent", "approve_for_me"), ("auto_review", "approve_for_me"),
                                 ("user", "ask")):
                with self.subTest(version=version, native=native):
                    await self.notify(task)
                    with self.substitute("thread/resume", lambda result: result.update(approvalsReviewer=native)):
                        await self.service.resume(task["id"])
                    self.assertNotIn("approvalsReviewer", self.writes("thread/resume")[-1]["params"])
                    view = self.view(task)
                    self.assertEqual(view["requested"]["approval_mode"], "inherit")
                    self.assertEqual(view["inherited"]["approval_mode"], mode)
                    self.assertEqual(view["effective"]["approval_mode"], mode)
                    self.assertEqual(view["effective"]["approvals_reviewer"], "user" if mode == "ask" else "auto_review")
                    self.assertTrue(view["effective"]["verified"])
            for bad in (None, "", [], "future", 7):
                with self.subTest(version=version, bad=bad):
                    await self.notify(task)
                    with self.substitute("thread/resume", lambda result: result.update(approvalsReviewer=bad)):
                        with self.assertRaises(BridgeError):
                            await self.service.resume(task["id"])
                    self.assertFalse(self.view(task)["effective"]["verified"])
                    await self.service.resume(task["id"])
        await self.service.settings(task["id"], "next", approval_mode="ask")
        await self.notify(task)
        with self.substitute("thread/resume", lambda result: result.update(approvalsReviewer="auto_review")):
            with self.assertRaises(BridgeError):
                await self.service.resume(task["id"])
        self.assertEqual(self.writes("thread/resume")[-1]["params"]["approvalsReviewer"], "user")
        self.assertEqual(self.view(task)["requested"]["approval_mode"], "ask")
        self.assertFalse(self.view(task)["effective"]["verified"])
        self.assertEqual(self.writes("turn/start"), [])

    async def test_settings_require_complete_consistent_scope_and_cannot_restore_trust(self):
        task = await self.idle()
        good = self.settings_event(task)
        await self.notify(task, "thread/settings/updated", threadSettings=good)
        self.assertTrue(self.view(task)["effective"]["verified"])
        other = copy.deepcopy(good["environments"])
        other[0]["runtimeWorkspaceRoots"] = [str(self.root)]
        missing_network = copy.deepcopy(good)
        del missing_network["sandboxPolicy"]["networkAccess"]
        for fault in (missing_network, self.settings_event(task, complete=False), {**good, "environments": None},
                      {**good, "environments": other}, {**good, "environments": good["environments"] * 2},
                      {**good, "cwd": str(self.root)}, {**good, "runtimeWorkspaceRoots": [str(self.root)]},
                      {**good, "modelProvider": "other"}, {**good, "model": "other"},
                      {**good, "serviceTier": "other"}, {**good, "effort": "low"},
                      {**good, "approvalsReviewer": "auto_review"}, {**good, "approvalsReviewer": "future"},
                      {**good, "activePermissionProfile": {"id": "other"}}, {**good, "approvalPolicy": "never"},
                      {**good, "sandboxPolicy": {"type": "readOnly"}}, {**good, "sandboxPolicy": {"type": "dangerFullAccess"}}):
            with self.subTest(fault=fault):
                await self.notify(task, "thread/settings/updated", threadSettings=fault)
                await self.notify(task, "thread/settings/updated", threadSettings=good)
                self.assertFalse(self.view(task)["effective"]["verified"])
                self.assertNotIn(task["id"], self.service.loaded)
                await self.service.resume(task["id"])
                self.assertTrue(self.view(task)["effective"]["verified"])

    async def test_close_expires_only_its_request_form_and_file_proposal(self):
        first = await self.start_task("file_approval")
        second = await self.start_task("approval", path="other", key="other")
        request, = (await self.until(first["id"], ("waiting",)))["pending_requests"]
        other, = (await self.until(second["id"], ("waiting",)))["pending_requests"]
        manager = ProtocolTasks(self.service)
        form = await manager.review_begin(request["id"], form=True)
        key, = form["inputRequests"]
        generation = self.service.backend.generation
        await self.notify(first)
        self.assertTrue(self.store.claims(task_id=first["id"]))
        self.assertNotIn(request["id"], self.service.raw_requests)
        self.assertFalse(self.service.file_proposals)
        self.assertEqual(self.store.get("requests", request["id"])["status"], "expired")
        await self.service.resume(first["id"])
        with self.assertRaises(BridgeError) as stale:
            await manager.review_answer(form["requestState"], request["id"],
                {key: {"action": "accept", "content": {"decision": "accept"}}}, form=True)
        self.assertEqual(stale.exception.code, "stale_request")
        self.assertFalse(self.writes(None))
        self.assertTrue(self.view(second)["effective"]["verified"])
        await self.service.respond(other["id"], {"decision": "accept"}, human=True)
        await self.until(second["id"], ("completed",))
        self.assertEqual(self.service.backend.generation, generation)
        self.assertEqual(len(self.writes(None)), 1)

    async def test_close_during_positive_response_cannot_write_after_reverification(self):
        task = await self.start_task("approval")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        backend = self.service.backend
        entered, release = asyncio.Event(), asyncio.Event()
        original = backend.respond
        async def pause(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        with patch.object(backend, "respond", pause):
            response = asyncio.create_task(self.service.respond(request["id"], {"decision": "accept"}, human=True))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await self.notify(task, "thread/status/changed", status={"type": "notLoaded"})
                await self.service.resume(task["id"])
            finally:
                release.set()
            with self.assertRaises(BridgeError):
                await response
        self.assertFalse(self.writes(None))
        self.assertEqual(self.store.get("requests", request["id"])["status"], "expired")
        self.assertFalse(self.service.get(task["id"], view="permissions")["decision_receipts"])

    async def test_late_resume_and_settings_ack_cannot_restore_authority(self):
        task = await self.idle()
        gate = self.gate_call("settings_ack", "thread/settings/update")
        updating = asyncio.create_task(self.service.settings(task["id"], "next", approval_mode="approve_for_me"))
        await gate.wait()
        await self.notify(task)
        gate.release.set()
        with self.assertRaises(BridgeError):
            await updating
        self.assertFalse(self.view(task)["effective"]["verified"])
        self.assertEqual(self.service.task(task["id"])["approval_mode"], "ask")
        gate = self.gate_call("resume_ack", "thread/resume")
        resuming = asyncio.create_task(self.service.resume(task["id"]))
        await gate.wait()
        await self.notify(task, "thread/settings/updated", threadSettings=self.settings_event(task, complete=False))
        gate.release.set()
        with self.assertRaises(BridgeError):
            await resuming
        self.assertFalse(self.view(task)["effective"]["verified"])
        self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_old_execution_cannot_use_a_new_grant_during_preparation(self):
        for index, method in enumerate(("turn/steer", "turn/start", "thread/queue/add", "thread/goal/set", "review/start")):
            with self.subTest(method=method):
                key = f"fence-{index}"
                task = await self.start_task("hold" if not index else "echo", path=key, key=key)
                if index:
                    await self.until(task["id"], ("completed",))
                backend = self.service.backend
                backend.frames.clear()
                gate = self.gate_call(key, method, before=True)
                if method == "turn/steer":
                    call = self.service.send(task["id"], "hold", mode="steer", expected_turn_id=task["turn_id"])
                elif method == "turn/start":
                    call = self.service.send(task["id"], "hold")
                elif method == "thread/queue/add":
                    call = self.service.queue(task["id"], "add", "hold")
                elif method == "thread/goal/set":
                    call = self.service.goal(task["id"], "set", objective="hold", user_requested=True)
                else:
                    call = self.service.review(task["id"])
                pending = asyncio.create_task(call)
                await gate.wait()
                await self.notify(task)
                # A later independent verification restores the current authority,
                # never the checkpoint captured before the interrupted operation.
                self.service.trust.grant(self.service.task(task["id"]))
                gate.release.set()
                with self.assertRaises(BridgeError):
                    await pending
                self.assertFalse(self.writes(method))
                await self.service.resume(task["id"])

    async def test_notification_ingress_fences_the_writer_ahead_of_event_callbacks(self):
        task = await self.start_task("hold")
        backend = self.service.backend
        entered = asyncio.Event()
        capture = backend.write_guard
        def prepare(message):
            guard = capture(message)
            if message.get("method") == "turn/steer":
                entered.set()
            return guard
        # Let the read-only model preflight drain before holding the writer.
        gate = self.gate_call("model", "model/list")
        with patch.object(backend, "write_guard", prepare):
            pending = asyncio.create_task(self.service.send(task["id"], "hold", "steer", task["turn_id"]))
            await gate.wait()
            async with backend.write_lock:
                gate.release.set()
                await asyncio.wait_for(entered.wait(), 5)
                notice = {"method": "thread/closed", "params": {"threadId": task["thread_id"]}}
                backend.on_ingress(notice)
                self.assertFalse(self.view(task)["effective"]["verified"])
                self.service.trust.grant(self.service.task(task["id"]))
        with self.assertRaises(BridgeError):
            await pending
        await self.service.on_message(notice)
        self.assertFalse(self.writes("turn/steer"))
        self.assertEqual(self.service.trust.incoming, {})

    async def test_not_loaded_read_and_budgeted_unknown_notifications(self):
        task = await self.idle()
        before = self.service.trust.snapshot()
        for index in range(1050):
            await self.notify({"thread_id": f"unknown-{index}"})
        self.assertLessEqual(len(self.service.trust.unowned), 1024)
        self.assertEqual(self.service.trust.incoming, {})
        self.assertFalse(self.service.trust.current("unknown-0", before))
        self.assertTrue(self.service.trust.current(task["thread_id"], before))
        self.assertTrue(self.view(task)["effective"]["verified"])
        with self.substitute("thread/read", lambda result: result["thread"].update(status={"type": "notLoaded"})):
            await self.service.read_reconciliation_thread(task["thread_id"])
        self.assertFalse(self.view(task)["effective"]["verified"])
        await self.service.send(task["id"], "hold")
        self.assertEqual(len(self.writes("thread/resume")), 1)

    async def test_read_cannot_substitute_a_fork_lineage_during_followup(self):
        task = await self.idle()
        with self.substitute("thread/read", lambda result: result["thread"].update(forkedFromId=FOREIGN)):
            with self.assertRaises(BridgeError):
                await self.service.send(task["id"], "hold")
        self.assertFalse(self.writes("turn/start"))
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_missing_parent_with_conflicting_lineage_cannot_delete_child(self):
        parent = await self.start_task("native_children")
        await wait_for(self.service, lambda: self.service.requests(parent["id"]))
        request, = self.service.requests(parent["id"])
        await self.service.respond(request["id"], {"decision": "decline"})
        await self.until(parent["id"], ("completed",))
        await self.service.backend.call("thread/delete", {"threadId": parent["thread_id"]})
        self.store.update("tasks", parent["id"], {"thread_id": "missing-parent"})
        self.store.claim(parent["id"], "uncertain", "uncertain", {"reason": "stored_state_unavailable"})
        self.service.backend.frames.clear()
        with self.assertRaises(BridgeError):
            await self.service.delete(parent["id"], "missing-parent")
        self.assertFalse(self.writes("thread/delete"))
        self.assertFalse(self.service.task(request["task_id"]).get("deleted", False))
        self.assertTrue(self.store.claims(task_id=parent["id"]))

    async def test_legacy_external_fork_requires_listing_read_and_resume_agreement(self):
        task = await self.idle()
        params = await self.service.thread_options(task)
        reply = await self.service.backend.call("thread/fork", {**params, "threadId": task["thread_id"],
            "excludeTurns": True, "ephemeral": False, "deferGoalContinuation": True})
        imported = await self.service.sessions(workdir=task["project"], thread_id=reply["thread"]["id"],
                                               action="import", confirm_stopped=True)
        await self.service.close()
        # These fields were absent from v0.4.0 imported tasks. Neither is an
        # indexed selector. Preserve the historical bridge/imported evidence.
        self.store.db.execute("""UPDATE tasks SET data=json_remove(data, '$.native_forked_from_id', '$.requested_settings')
                                 WHERE id=?""", (imported["id"],))
        self.service = self.new_service()
        for method in ("thread/list", "thread/read", "thread/resume"):
            def wrong_source(result):
                thread = (next(t for t in result["data"] if t["id"] == imported["thread_id"])
                          if "data" in result else result["thread"])
                thread["forkedFromId"] = FOREIGN
            with self.subTest(method=method), self.substitute(method, wrong_source):
                with self.assertRaises(BridgeError):
                    await self.service.resume(imported["id"])
                self.assertNotIn("native_forked_from_id", self.service.task(imported["id"]))
                self.assertNotIn(imported["id"], self.service.loaded)
        restored = await self.service.resume(imported["id"])
        self.assertEqual(restored["native_forked_from_id"], task["thread_id"])
        self.assertEqual(restored["thread_id"], imported["thread_id"])
        self.assertTrue(self.view(restored)["effective"]["verified"])
        self.assertFalse(self.writes("turn/start"))

    async def test_unverified_question_is_observable_without_ever_gaining_authority(self):
        task = await self.start_task("hold")
        self.service.trust.reset()
        await self.service.on_message({"method": "item/tool/call", "id": 7788, "params": {
            "threadId": task["thread_id"], "turnId": task["turn_id"], "callId": "context",
            "tool": "ask_parent", "arguments": {"question": "Which fixture?"}}})
        request, = self.service.requests(task["id"])
        self.assertNotIn("session_revision", request)
        self.assertNotIn("session_revision", self.service.get(task["id"])["pending_requests"][0])
        await self.service.resume(task["id"])
        with self.assertRaises(BridgeError):
            await self.service.respond(request["id"], {"text": "stale answer"})
        self.assertFalse(self.writes(None))

    async def test_empty_settings_ack_cannot_confirm_a_new_effective_scope(self):
        task = await self.idle()
        changed = await self.service.settings(task["id"], "next", approval_mode="approve_for_me", access="read")
        self.assertEqual(changed["requested_settings"]["approval_mode"], "approve_for_me")
        self.assertFalse(self.view(task)["effective"]["verified"])
        self.assertEqual(changed["native_permission_profile"], task["native_permission_profile"])
        await self.service.resume(task["id"])
        effective = self.view(task)["effective"]
        self.assertTrue(effective["verified"])
        self.assertEqual(effective["approval_mode"], "approve_for_me")
        self.assertEqual(effective["permission_profile"], self.service.backend.profile("read"))

    async def test_previous_reviewer_snapshot_before_settings_ack_is_a_conflict(self):
        task = await self.idle()
        gate = self.gate_call("settings_ack", "thread/settings/update")
        updating = asyncio.create_task(self.service.settings(task["id"], "next", approval_mode="approve_for_me"))
        await gate.wait()
        await self.notify(task, "thread/settings/updated", threadSettings=self.settings_event(task))
        gate.release.set()
        with self.assertRaises(BridgeError):
            await updating
        self.assertFalse(self.view(task)["effective"]["verified"])
        self.assertEqual(self.service.task(task["id"])["approval_mode"], "ask")

    async def test_close_keeps_queue_claim_and_forces_reverification_before_start(self):
        task = await self.idle()
        await self.service.queue(task["id"], "add", prompt="hold")
        queued = self.service.task(task["id"])
        self.assertEqual(queued["status"], "queued")
        await self.notify(task)
        self.assertEqual(self.service.task(task["id"])["queue_reservation"], queued["queue_reservation"])
        self.assertIn("queue", [c["kind"] for c in self.store.claims(task_id=task["id"])])
        self.assertFalse(self.view(task)["effective"]["verified"])
        await self.service.queue(task["id"], "start")
        sent = [entry["message"]["method"] for entry in self.service.backend.frames if entry["direction"] == "outbound"]
        self.assertLess(sent.index("thread/resume"), sent.index("thread/queue/start"))

    async def rejected_acknowledgement(self, method, tool, task, reply, **args):
        backend = self.service.backend
        original = backend.process.stdin.write
        seen = []
        def inject(data):
            frame = json.loads(data)
            if frame.get("method") != method:
                return original(data)
            seen.append(frame)
            backend.process.stdout.feed_data((json.dumps({"id": frame["id"], "result": reply}) + "\n").encode())
        with patch.object(backend.process.stdin, "write", inject):
            for _ in range(2):
                with self.assertRaises(BridgeError) as failure:
                    await dispatch(self.service, tool, {"operation_id": "bad-ack", "task_id": task["id"], **args})
                self.assertEqual(failure.exception.code, "native_protocol_incompatible")
                self.assertTrue(failure.exception.uncertain)
        self.assertEqual(len(seen), 1)
        stored = self.store.db.execute("""SELECT state, operation_details.data FROM operations
            JOIN operation_details USING(id) WHERE id='bad-ack'""").fetchone()
        self.assertEqual(stored["state"], "uncertain")
        self.assertNotIn("acknowledged_turn", json.loads(stored["data"]))
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertTrue(self.store.claims(task_id=task["id"]))
        self.assertFalse(self.view(task)["effective"]["verified"])

    async def test_revert_cannot_acknowledge_a_foreign_session(self):
        task = await self.idle()
        result = await self.service.backend.call("thread/read", {"threadId": task["thread_id"]})
        result["thread"]["sessionId"] = FOREIGN
        await self.rejected_acknowledgement("thread/revert", "codex_revert", task, result,
                                            before_turn_id=task["turn_id"], confirm_history_only=True)
        self.assertEqual(self.service.task(task["id"])["turn_id"], task["turn_id"])

    async def test_unarchive_cannot_acknowledge_a_foreign_session(self):
        task = await self.idle()
        await self.service.archive(task["id"])
        result = await self.service.backend.call("thread/read", {"threadId": task["thread_id"]})
        result["thread"]["sessionId"] = FOREIGN
        await self.rejected_acknowledgement("thread/unarchive", "codex_archive", task, result, action="unarchive")
        self.assertTrue(self.service.task(task["id"])["archived"])

    async def test_start_cannot_acknowledge_a_turn_from_before_this_call(self):
        task = await self.idle()
        reply = {"turn": {"id": task["turn_id"], "status": "inProgress", "items": []}}
        await self.rejected_acknowledgement("turn/start", "codex_send", task, reply, prompt="hold")
        self.assertEqual(self.service.lifecycle.turn(task["id"], task["turn_id"])["status"], "completed")

    async def test_turn_reviewer_override_is_not_reused_after_reverification(self):
        task = await self.start_task("hold")
        await self.service.settings(task["id"], "current", task["turn_id"], approval_mode="approve_for_me")
        self.assertEqual(self.view(task)["effective"]["approvals_reviewer"], "auto_review")
        await self.notify(task)
        with self.substitute("thread/resume", lambda result: result.update(approvalsReviewer="user")):
            await self.service.resume(task["id"])
        view = self.view(task)
        self.assertTrue(view["effective"]["verified"])
        self.assertEqual(view["effective"]["approvals_reviewer"], "user")
        self.assertEqual(view["current_turn_overrides"], {})

    async def test_ingress_during_revocation_cannot_create_a_proposal_after_resume(self):
        task = await self.start_task("hold")
        await self.notify(task)
        common = {"threadId": task["thread_id"], "turnId": task["turn_id"], "itemId": "patch"}
        patch_event = {"method": "item/fileChange/patchUpdated", "params": {**common,
            "changes": [{"kind": {"type": "add"}, "path": "a.txt", "diff": "+ old"}]}}
        approval = {"id": 7788, "method": "item/fileChange/requestApproval", "params": common}
        for event in (patch_event, approval):
            self.service.backend.on_ingress(event)
        await self.service.resume(task["id"])
        for event in (patch_event, approval):
            await self.service.on_message(event)
        self.assertEqual(self.service.file_proposals, {})
        self.assertEqual(self.service.requests(task["id"]), [])
        response, = self.writes(None)
        self.assertIn("error", response)
        self.assertNotIn("result", response)

    async def test_unverified_ingress_cannot_answer_after_later_verification(self):
        task = await self.start_task("hold")
        backend = self.service.backend
        common = {"threadId": task["thread_id"], "turnId": task["turn_id"]}
        for index, (method, fields, answer) in enumerate((
            ("item/commandExecution/requestApproval", {"itemId": "cmd", "command": "printf fixture",
                "cwd": task["project"], "availableDecisions": ["accept", "decline"]}, {"decision": "accept"}),
            ("item/tool/call", {"callId": "context", "tool": "ask_parent",
                "arguments": {"question": "Which fixture?"}}, {"text": "stale answer"}),
            ("item/fileChange/requestApproval", {"itemId": "change"}, None),
        )):
            with self.subTest(method=method):
                self.service.trust.reset()
                msg = {"id": 8240 + index, "method": method, "params": {**common, **fields}}
                backend.frames.clear()
                backend.on_ingress(msg)
                await self.service.resume(task["id"])
                self.assertTrue(self.view(task)["effective"]["verified"])
                await self.service.on_message(msg)
                requests = self.service.requests(task["id"])
                if requests and answer:
                    with self.assertRaises(BridgeError):
                        await self.service.respond(requests[0]["id"], answer, human=True)
                self.assertFalse(requests)
                response, = self.writes(None)
                self.assertEqual(response["id"], msg["id"])
                self.assertIn("error", response)
                self.assertNotIn("result", response)
        self.assertFalse(self.service.get(task["id"], view="permissions")["decision_receipts"])
        # A new request on the same turn after verification remains usable.
        fresh = {"id": 8250, "method": "item/commandExecution/requestApproval", "params": {
            **common, "itemId": "new-cmd", "command": "printf fixture", "cwd": task["project"]}}
        backend.on_ingress(fresh)
        await self.service.on_message(fresh)
        request, = self.service.requests(task["id"])
        await self.service.respond(request["id"], {"decision": "accept"}, human=True)
        self.assertEqual(self.writes(None)[-1], {"id": fresh["id"], "result": {"decision": "accept"}})

    async def test_unverified_file_events_cannot_replace_a_new_verified_proposal(self):
        task = await self.start_task("hold")
        common = {"threadId": task["thread_id"], "turnId": task["turn_id"]}
        old = [{"kind": {"type": "add"}, "path": "old.txt", "diff": "+ old"}]
        fresh = [{"kind": {"type": "add"}, "path": "fresh.txt", "diff": "+ fresh"}]
        for index, method in enumerate(("item/started", "item/fileChange/patchUpdated")):
            with self.subTest(method=method):
                item = f"change-{index}"
                fields = {"item": {"type": "fileChange", "id": item, "changes": old}} if method == "item/started" else {
                    "itemId": item, "changes": old}
                delayed = {"method": method, "params": {**common, **fields}}
                self.service.trust.reset()
                self.service.backend.on_ingress(delayed)
                await self.service.resume(task["id"])
                await self.service.on_message({"method": "item/started", "params": {**common,
                    "item": {"type": "fileChange", "id": item, "changes": fresh}}})
                key = self.service.proposal_key({**common, "itemId": item})
                verified = self.service.file_proposals[key]
                await self.service.on_message(delayed)
                self.assertEqual(self.service.file_proposals[key], verified)
                self.assertEqual(verified["changes"], fresh)

    async def test_request_from_a_new_child_can_follow_its_verified_adoption(self):
        gate = self.gate_callback("before_adoption", "thread/started")
        arrived = asyncio.Event()
        backend = self.service.backend
        receive = backend.on_ingress
        child_id = None
        def capture(message):
            nonlocal child_id
            receive(message)
            if message.get("method") == "item/commandExecution/requestApproval":
                child_id = message["params"]["threadId"]
                arrived.set()
        with patch.object(backend, "on_ingress", capture):
            parent = await self.start_task("native_children")
            try:
                await gate.wait()
                await asyncio.wait_for(arrived.wait(), 5)
                self.assertIsNone(self.service.task_for_thread(child_id))
            finally:
                gate.release.set()
            await wait_for(self.service, lambda: self.service.requests(parent["id"]))
        request, = self.service.requests(parent["id"])
        self.assertEqual(request["task_id"], self.service.task_for_thread(child_id)["id"])
        await self.service.respond(request["id"], {"decision": "accept"}, human=True)
        await self.until(parent["id"], ("completed",))
        response, = self.writes(None)
        self.assertEqual(response["result"], {"decision": "accept"})

    async def external_thread(self):
        await self.service.ensure_backend()
        backend = self.service.backend
        result = await backend.call("thread/start", {"cwd": str(self.root), "runtimeWorkspaceRoots": [str(self.root)],
            "config": {'mcp_servers."unrelated".enabled': False}, "model": "test-model",
            "permissions": backend.profile("write"), "approvalPolicy": "on-request", "ephemeral": False})
        return result["thread"]["id"]

    async def test_reader_cannot_retarget_pre_registration_requests_to_an_imported_root(self):
        thread_id = await self.external_thread()
        backend = self.service.backend
        gate = self.gate_callback("before_registration", "item/commandExecution/requestApproval")
        delivered = asyncio.Event()
        callback = backend.on_message
        common = {"threadId": thread_id, "turnId": "old-turn"}
        changes = [{"kind": {"type": "add"}, "path": "old.txt", "diff": "+ old"}]
        frames = [
            {"id": 7331, "method": "item/commandExecution/requestApproval", "params": {**common,
                "itemId": "old-command", "command": "printf fixture", "cwd": str(self.root), "startedAtMs": 0}},
            {"method": "item/started", "params": {**common, "startedAtMs": 0, "item": {
                "type": "fileChange", "id": "old-patch", "status": "inProgress", "changes": changes}}},
            {"method": "item/fileChange/patchUpdated", "params": {**common, "itemId": "old-patch", "changes": changes}},
            {"id": 7332, "method": "item/fileChange/requestApproval", "params": {**common,
                "itemId": "old-patch", "startedAtMs": 0}},
            {"id": 7333, "method": "item/tool/call", "params": {**common,
                "callId": "context", "tool": "ask_parent", "arguments": {"question": "Old question?"}}},
        ]
        async def observed(message):
            await callback(message)
            if message.get("id") == 7333:
                delivered.set()
        with patch.object(backend, "on_message", observed):
            backend.process.stdout.feed_data(b"".join((json.dumps(frame) + "\n").encode() for frame in frames))
            try:
                await gate.wait()
                # The reply is a reader barrier while callback dispatch is held.
                await backend.call("thread/loaded/list", {"limit": 100})
                self.assertIsNone(self.service.task_for_thread(thread_id))
                imported = await self.service.sessions(workdir=str(self.root), action="import", thread_id=thread_id,
                                                       confirm_stopped=True)
                self.assertTrue(self.view(imported)["effective"]["verified"])
            finally:
                gate.release.set()
            await asyncio.wait_for(delivered.wait(), 5)
        pending = self.service.requests(imported["id"])
        if pending:
            with self.assertRaises(BridgeError):
                await self.service.respond(pending[0]["id"], {"decision": "accept"}, human=True)
        self.assertEqual(pending, [])
        self.assertEqual(self.service.raw_requests, {})
        self.assertEqual(self.service.file_proposals, {})
        self.assertIsNone(self.service.lifecycle.turn(imported["id"], "old-turn"))
        current = self.service.task(imported["id"])
        self.assertEqual((current["status"], current["turn_id"]), (imported["status"], imported["turn_id"]))
        replies = self.writes(None)
        self.assertEqual([reply["id"] for reply in replies], [7331, 7332, 7333])
        self.assertTrue(all("error" in reply and "result" not in reply for reply in replies))
        self.assertFalse(self.service.get(imported["id"], view="permissions")["decision_receipts"])
        await self.service.send(imported["id"], "approval")
        fresh, = (await self.until(imported["id"], ("waiting",)))["pending_requests"]
        await self.service.respond(fresh["id"], {"decision": "accept"}, human=True)
        await self.until(imported["id"], ("completed",))
        self.assertEqual(self.writes(None)[-1]["result"], {"decision": "accept"})

    async def test_import_during_child_discovery_cannot_bind_an_old_root_question(self):
        thread_id = await self.external_thread()
        gate = self.gate_call("discovery", "thread/read", before=True)
        message = {"id": 7334, "method": "item/tool/call", "params": {"threadId": thread_id,
            "turnId": "old-turn", "callId": "context", "tool": "ask_parent", "arguments": {"question": "Old?"}}}
        pending = asyncio.create_task(self.service.on_message(message))
        try:
            await gate.wait()
            imported = await self.service.sessions(workdir=str(self.root), action="import", thread_id=thread_id,
                                                   confirm_stopped=True)
        finally:
            gate.release.set()
        await asyncio.wait_for(pending, 5)
        self.assertEqual(self.service.requests(imported["id"]), [])
        self.assertIsNone(self.service.lifecycle.turn(imported["id"], "old-turn"))
        refusal, = self.writes(None)
        self.assertIn("error", refusal)
        self.assertNotIn("result", refusal)

    async def test_unseen_child_handoff_requires_the_adopted_turn(self):
        gate = self.gate_callback("child_registration", "thread/started")
        backend = self.service.backend
        parent = await self.start_task("native_children")
        try:
            await gate.wait()
            thread, = [e["message"]["params"]["thread"] for e in backend.frames
                       if e["message"].get("method") == "thread/started"]
            self.assertIsNone(self.service.task_for_thread(thread["id"]))
            common = {"threadId": thread["id"], "turnId": "old-turn", "itemId": "old-patch"}
            delayed = [
                {"method": "item/fileChange/patchUpdated", "params": {**common,
                    "changes": [{"kind": {"type": "add"}, "path": "old.txt", "diff": "+ old"}]}},
                {"id": 7335, "method": "item/commandExecution/requestApproval",
                 "params": {**common, "command": "printf fixture", "cwd": parent["project"]}},
            ]
            for msg in delayed:
                backend.on_ingress(msg)
        finally:
            gate.release.set()
        await wait_for(self.service, lambda: self.service.requests(parent["id"]))
        request, = self.service.requests(parent["id"])
        for msg in delayed:
            await self.service.on_message(msg)
        child = self.service.task(request["task_id"])
        self.assertEqual(child["turn_id"], request["params"]["turnId"])
        self.assertIsNone(self.service.lifecycle.turn(child["id"], "old-turn"))
        self.assertFalse(self.service.file_proposals)
        self.assertEqual(self.service.requests(parent["id"]), [request])
        await self.service.respond(request["id"], {"decision": "accept"}, human=True)
        await self.until(parent["id"], ("completed",))
