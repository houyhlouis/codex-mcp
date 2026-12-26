"""Account updates fence discovery and grants without proving native identity."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp.backend import NativeCompatibilityError, OptionalCapabilityUnavailable
from codex_local_mcp.contract import codex_compatibility
from codex_local_mcp.native_sessions import LEGACY_RESTART, RESTART, NativeSessions
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import read_fake_history
from tests.native_wire import wait_for
from tests.test_service import ServiceHarness
from tests.test_tool_progress import frame


class AccountScopeTest(ServiceHarness):
    def pin(self, version="0.180.0"):
        backend = self.service.backend
        backend.version = "codex-cli " + version
        backend.compatibility = codex_compatibility(backend.version)

    async def seed(self, version="0.180.0"):
        options = {"cwd": str(self.root), "runtimeWorkspaceRoots": [str(self.root)]}
        threads = {tid: {"id": tid, "options": options, "turns": []} for tid in ("one", "two")}
        (self.state / "fake-history.json").write_text(json.dumps(threads), encoding="utf-8")
        await self.service.ensure_backend(passive=True)
        self.pin(version)

    async def switch(self, method="account/updated", **params):
        await self.service.on_message({"method": method, "params": params})

    async def page(self, cursor=None, *, modern=True):
        return await self.service.sessions(workdir=str(self.root), scoped_discovery=modern, limit=1, cursor=cursor)

    async def register(self, **values):
        return await self.service.sessions(workdir=str(self.root), action="import", thread_id="one",
                                           confirm_stopped=True, **values)

    def unregistered(self):
        self.assertEqual(self.store.all("projects"), [])
        self.assertEqual(self.store.all("tasks"), [])
        self.assertFalse(self.store.claims(include_inactive=True))

    async def test_ingress_is_once_only_and_no_account_payload_reaches_a_task(self):
        task = await self.start_task("hold")
        self.pin()
        service, trust = self.service, self.service.trust
        secret = "DO-NOT-EXPOSE-ACCOUNT"
        login = {"method": "account/login/completed", "params": {"success": True, "loginId": secret,
                 "error": secret, "threadId": task["thread_id"]}}
        checkpoint = trust.snapshot()
        old = trust.write_guard({"method": "thread/list", "params": {"cursor": "previous"}})
        service.backend.on_ingress(login)
        self.assertEqual(trust.account_epoch, 1)
        self.assertFalse(trust.current("not-yet-known", checkpoint))
        self.assertFalse(trust.verified(service.task(task["id"])))
        with self.assertRaises(BridgeError):
            old()
        await service.resume(task["id"])
        await service.on_message(login)
        self.assertEqual(trust.account_epoch, 1)
        self.assertTrue(trust.verified(service.task(task["id"])))
        await self.switch("account/login/completed", success=False, error=secret, loginId=secret)
        await self.switch(reason="workspaceRoutingReady")
        await self.switch("account/future", threadId=task["thread_id"], metadata=secret)
        self.assertEqual(trust.account_epoch, 1)
        self.assertTrue(trust.verified(service.task(task["id"])))
        await self.switch(reason="unknown", authMode="chatgpt", planType="plus", credential=secret)
        await self.switch(authMode="chatgpt", planType="plus", credential=secret)
        self.assertEqual(trust.account_epoch, 3)
        with self.assertRaises(NativeCompatibilityError) as malformed:
            await self.switch("account/login/completed", success=1, error=secret, loginId=secret)
        self.assertEqual(trust.account_epoch, 4)
        self.assertNotIn(secret, str(malformed.exception))
        self.assertNotIn(secret, json.dumps(service.get(task["id"])))
        self.assertNotIn(secret, "\n".join(self.store.db.iterdump()))
        self.assertFalse(trust.incoming)

    async def test_only_reviewed_same_owner_routing_can_preserve_an_account(self):
        await self.seed()
        trust = self.service.trust
        for version in ("0.167.0", "0.180.0-rc.1", "0.181.0", "0.180.0"):
            self.pin(version)
            if version == "0.180.0":
                self.service.backend.compatibility["optional_fields_missing"] = ["account/updated.reason"]
            previous = trust.account_epoch
            await self.switch(reason="workspaceRoutingReady")
            self.assertEqual(trust.account_epoch, previous + 1, version)
        self.unregistered()

    async def test_legacy_restart_and_modern_continuations_reject_cross_role_or_old_positions(self):
        await self.seed()
        changes = self.store.db.total_changes
        first = await self.page()
        raw = await self.page(modern=False)
        self.assertEqual(raw["nextCursor"], "1")
        self.assertEqual(raw["sessions"], first["sessions"])
        await self.switch(reason="workspaceRoutingReady")
        self.assertEqual((await self.page(first["nextCursor"]))["sessions"][0]["id"], "two")
        await self.switch()

        async def expired(token, modern):
            with patch.object(self.service.backend, "call", side_effect=AssertionError("old position sent")):
                with self.assertRaises(BridgeError) as invalid:
                    await self.page(token, modern=modern)
                self.assertEqual(invalid.exception.code, "cursor_expired")
                self.assertEqual(invalid.exception.next_steps, [RESTART if modern else LEGACY_RESTART])

        await expired(raw["nextCursor"], False)
        await expired(first["nextCursor"], True)
        modern = (await self.page())["nextCursor"]
        legacy = (await self.page(modern=False))["nextCursor"]
        self.assertNotIn(legacy, (modern, "1"))
        await expired(legacy, True)
        await expired(modern, False)
        for role, token in ((False, legacy), (True, modern)):
            self.assertEqual((await self.page(token, modern=role))["sessions"][0]["id"], "two")
        await self.switch("account/login/completed", success=True)
        await expired(legacy, False)
        await expired(modern, True)
        renewed = (await self.page(modern=False))["nextCursor"]
        self.assertEqual(self.store.db.total_changes, changes)
        await self.service.backend.close()
        await expired(renewed, False)
        self.assertFalse(self.service.backend.alive)
        await self.service.ensure_backend(passive=True)
        await expired(renewed, False)
        self.unregistered()

    async def test_switch_while_page_waits_or_between_import_reads_never_binds_a_direct_id(self):
        await self.seed()
        original = self.service.backend.call
        for target, action in (("thread/list", "list"), ("thread/list", "import"), ("thread/read", "import"),
                               ("thread/goal/get", "import"), ("thread/queue/list", "import"), ("confirm", "import")):
            methods = []

            async def switching(method, params, **kwargs):
                if method == "thread/list":
                    self.assertIs(params["currentAccountOnly"], True)
                    if action == "import":
                        self.assertEqual(params["includedThreadIds"], ["one"])
                result = await original(method, params, **kwargs)
                methods.append(method)
                if method == target or target == "confirm" and methods.count("thread/list") == 2:
                    await self.switch(authMode="chatgpt")
                return result

            with self.subTest(target=target, action=action), patch.object(self.service.backend, "call", switching):
                with self.assertRaises(BridgeError) as changed:
                    await (self.page() if action == "list" else self.register())
                self.assertEqual(changed.exception.code, "cursor_expired" if action == "list" else "scope_unverified")
                self.assertEqual(methods[-1], "thread/list" if target == "confirm" else target)
                self.unregistered()

        confirm = NativeSessions._confirm_page
        async def after_confirm(history, *args, **kwargs):
            await confirm(history, *args, **kwargs)
            await self.switch()
        with patch.object(NativeSessions, "_confirm_page", after_confirm), self.assertRaises(BridgeError):
            await self.register()
        self.unregistered()

    async def test_minimum_pin_can_relist_import_and_resume_without_new_parameters(self):
        await self.seed("0.167.0")
        backend = self.service.backend
        with patch.object(backend, "call", wraps=backend.call) as native:
            await self.switch()
            page = await self.page()
            self.assertEqual((await self.page(page["nextCursor"]))["sessions"][0]["id"], "two")
            imported = await self.register(access="read", approval_mode="ask")
            self.assertFalse(imported["already_registered"])
            await self.switch("account/login/completed", success=True)
            again = await self.register()
            self.assertEqual(again["id"], imported["id"])
            self.assertTrue(again["already_registered"])
            await self.service.resume(again["id"])
            self.assertTrue(self.service.trust.verified(self.service.task(again["id"])))
            for call in native.await_args_list:
                method, params = call.args
                self.assertFalse(method.startswith("account/"))
                if method == "thread/list":
                    self.assertNotIn("currentAccountOnly", params)
                    self.assertNotIn("includedThreadIds", params)

    async def test_registered_import_survives_switch_before_write_but_requires_visible_owner(self):
        await self.seed()
        backend = self.service.backend
        gate = self.gate_call("resume", "thread/resume", before=True)
        with patch.object(backend, "on_write", wraps=backend.on_write) as writes:
            pending = asyncio.create_task(self.register())
            await gate.wait()
            owner = self.service.task_for_thread("one")
            self.assertIsNotNone(owner)
            await self.switch()
            gate.release.set()
            with self.assertRaises(BridgeError):
                await pending
            self.assertNotIn("thread/resume", [call.args[0] for call in writes.call_args_list])
        self.assertTrue(self.store.claims(task_id=owner["id"]))
        self.assertFalse(self.service.trust.verified(owner))
        self.assertIn(owner["id"], self.service.protocol_quarantine)
        original = backend.call
        for fault in ("hidden", "unsupported", "wrong-session", "another-project"):
            calls = []

            async def changed(method, params, **kwargs):
                calls.append(method)
                if method == "thread/list" and "cwd" in params:
                    self.assertEqual(params["includedThreadIds"], ["one"])
                    self.assertTrue(params["currentAccountOnly"])
                    if fault == "hidden":
                        return {"data": [], "nextCursor": None}
                    if fault == "unsupported":
                        raise OptionalCapabilityUnavailable(method, backend.version, {}, field="currentAccountOnly")
                    result = await original(method, params, **kwargs)
                    result["data"][0].update({"sessionId": "two"} if fault == "wrong-session" else {"cwd": str(self.base)})
                    return result
                return await original(method, params, **kwargs)

            with self.subTest(fault=fault), patch.object(backend, "call", changed):
                with self.assertRaises(BridgeError):
                    await self.service.resume(owner["id"])
                self.assertNotIn("thread/resume", calls)
                self.assertEqual(calls.count("thread/list"), 1)
                self.assertTrue(self.store.claims(task_id=owner["id"]))
                self.assertFalse(self.service.trust.verified(owner))
        await self.service.resume(owner["id"])
        self.assertTrue(self.service.trust.verified(self.service.task(owner["id"])))
        self.assertEqual(len(self.store.all("tasks")), 1)

    async def test_existing_owner_and_ignored_filters_never_select_another_root(self):
        await self.seed()
        owner = await self.register()
        backend = self.service.backend
        original = backend.call
        rows = (await original("thread/list", {"cwd": str(self.root)}))["data"]
        other = rows[1]
        for update in ({"sessionId": "other"}, {"archived": True}, {"cwd": str(self.base)},
                       {"parentThreadId": "two"}, {"attachedToThreadId": "two"}):
            with self.subTest(update=update), patch.object(backend, "call", return_value={
                    "data": [{**rows[0], **update}, other], "nextCursor": None}) as rpc:
                page = await self.service.sessions(workdir=str(self.root))
                self.assertEqual([row["id"] for row in page["sessions"]], ["two"])
                with self.assertRaises(BridgeError):
                    await self.register()
                self.assertTrue(all(c.args[0] == "thread/list" for c in rpc.await_args_list))
        self.assertTrue(self.service.trust.verified(self.service.task(owner["id"])))
        gate = self.gate_call("read", "thread/read")
        pending = asyncio.create_task(self.register())
        await gate.wait()
        await self.switch()
        gate.release.set()
        with self.assertRaises(BridgeError):
            await pending
        self.assertEqual(self.service.task_for_thread("one")["id"], owner["id"])
        self.assertFalse(self.service.trust.verified(self.service.task(owner["id"])))
        self.store.claim(owner["id"], "queue", "uncertain", {"reason": "unresolved"})
        with patch.object(backend, "call", side_effect=AssertionError("native access")):
            with self.assertRaises(BridgeError):
                await self.register()
        self.assertTrue(self.store.claims(task_id=owner["id"]))

    async def test_switch_with_child_approval_preserves_claims_and_blocks_stale_response(self):
        parent = await self.start_task("native_children")
        await wait_for(self.service, lambda: self.service.requests(parent["id"]))
        self.pin()
        request, = self.service.requests(parent["id"])
        child = self.service.task(request["task_id"])
        backend = self.service.backend
        generation = backend.generation
        entered, release = asyncio.Event(), asyncio.Event()
        original = backend.respond

        async def pause(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        with patch.object(backend, "respond", pause), patch.object(backend, "on_write", wraps=backend.on_write) as writes:
            answer = asyncio.create_task(self.service.respond(request["id"], {"decision": "accept"}, human=True))
            try:
                await asyncio.wait_for(entered.wait(), 5)
                await self.switch("account/login/completed", success=True, loginId="PRIVATE-ID")
            finally:
                release.set()
            with self.assertRaises(BridgeError):
                await answer
            self.assertNotIn(None, [call.args[0] for call in writes.call_args_list])
        self.assertEqual(backend.generation, generation)
        self.assertFalse(self.service.requests(parent["id"]))
        self.assertEqual(self.store.get("requests", request["id"])["status"], "expired")
        self.assertFalse(self.service.raw_requests)
        for task in (parent, child):
            stored = self.service.task(task["id"])
            self.assertFalse(self.service.trust.verified(stored))
            self.assertEqual(stored["status"], "needs_resume")
            self.assertIn("native_account_changed", stored["evidence_gaps"])
            self.assertTrue(self.store.claims(task_id=task["id"]))
        with patch.object(backend, "call", side_effect=AssertionError("unattended activity")):
            await self.service.reconcile_claims(parent["id"], explicit=True)
            await self.service.reconcile_claims(child["id"], explicit=True)
        self.assertTrue(self.store.claims(family_id=parent["id"]))
        original = backend.call
        async def hidden_root(method, params, **kwargs):
            if method == "thread/list":
                self.assertEqual(params["includedThreadIds"], [parent["thread_id"]])
                self.assertTrue(params["currentAccountOnly"])
                return {"data": [], "nextCursor": None}
            self.assertNotEqual(method, "thread/resume")
            return await original(method, params, **kwargs)
        with patch.object(backend, "call", hidden_root), self.assertRaises(BridgeError):
            await self.service.resume(child["id"])
        self.assertTrue(self.store.claims(task_id=child["id"]))

    async def test_history_cursor_and_delayed_progress_cannot_follow_new_grant(self):
        task = await self.start_task("hold")
        self.pin()
        service = self.service
        await service.on_message(frame(task, "item/started"))
        await service.on_message(frame(task, message="72%"))
        self.assertIn("72%", service.get(task["id"])["progress_message"])
        late = frame(task, message="91%")
        service.backend.on_ingress(late)
        args = {"task_id": task["id"], "kind": "items", "turn_id": task["turn_id"]}
        saved = {"id": task["turn_id"], "status": "inProgress",
                 "items": [{"id": "reply", "type": "agentMessage", "text": "saved"}]}
        (self.state / "fixture-history.json").write_text(json.dumps({
            task["thread_id"]: {"turns": [saved]}}), encoding="utf-8")
        link = (await service.history(**args))["data"][0]["read"]
        self.assertIn("cursor", link)
        gate = self.gate_call("history", "thread/read")
        pending = asyncio.create_task(service.history(**args))
        await gate.wait()
        await self.switch()
        gate.release.set()
        with self.assertRaises(BridgeError):
            await pending
        self.assertNotIn("progress_message", service.get(task["id"]))
        await service.resume(task["id"])
        await service.on_message(frame(task, "item/started"))
        await service.on_message(late)
        self.assertNotIn("progress_message", service.get(task["id"]))
        with patch.object(service.backend, "call", side_effect=AssertionError("old history cursor sent")):
            with self.assertRaises(BridgeError) as old:
                await service.history(**link)
            self.assertEqual(old.exception.code, "cursor_expired")
        await service.on_message(frame(task, message="30%"))
        self.assertIn("30%", service.get(task["id"])["progress_message"])

    async def seed_children(self):
        await self.seed()
        parent = await self.register()
        await self.service.backend.close()
        history = read_fake_history(self.state)
        for name in ("child-a", "child-b"):
            history[name] = {"id": name, "parent_id": "one", "session_id": "one",
                             "options": history["one"]["options"], "turns": [], "direct": False}
        (self.state / "fake-history.json").write_text(json.dumps(history), encoding="utf-8")
        await self.service.ensure_backend()
        self.pin()
        return parent

    async def test_explicit_child_refresh_is_scoped_and_cached_delivery_stays_local(self):
        parent = await self.seed_children()
        service, backend = self.service, self.service.backend
        with patch.object(backend, "call", wraps=backend.call) as native:
            first = await service.subagents(parent["id"], limit=1)
            self.assertEqual(native.await_args_list[0].args[0], "thread/list")
            params = native.await_args_list[0].args[1]
            self.assertIs(params["currentAccountOnly"], True)
            self.assertEqual(params["ancestorThreadId"], "one")
            self.assertNotIn("includedThreadIds", params)
            self.assertFalse(first["discovery_complete"])
        await self.switch()
        with patch.object(backend, "call", side_effect=AssertionError("stale continuation reached backend")):
            with self.assertRaises(BridgeError) as expired:
                await service.subagents(parent["id"], cursor=first["nextCursor"], limit=1)
            self.assertEqual(expired.exception.code, "cursor_expired")
            local = await service.subagents(parent["id"], refresh=False)
            self.assertEqual([t["thread_id"] for t in local["subagents"]], ["child-a"])
            self.assertIsNone(service.task_for_thread("child-b"))
        for field in (None, "currentAccountOnly", "ancestorThreadId"):
            error = OptionalCapabilityUnavailable("thread/list", backend.version, {}, field=field)
            with self.subTest(field=field), patch.object(backend, "call", side_effect=error) as denied:
                with self.assertRaises(OptionalCapabilityUnavailable) as blocked:
                    await service.subagents(parent["id"])
                denied.assert_awaited_once()
                self.assertTrue(denied.await_args.args[1]["currentAccountOnly"])
                self.assertIn("refresh=false", str(blocked.exception.next_steps))

    async def test_child_join_cannot_cross_account_during_listing_or_while_waiting_to_write(self):
        parent = await self.seed_children()
        for method in ("thread/list", "thread/resume"):
            gate = self.gate_call(method, method, before=method == "thread/resume")
            with self.subTest(method=method), patch.object(self.service.backend, "on_write") as writes:
                pending = asyncio.create_task(self.service.subagents(parent["id"]))
                await gate.wait()
                await self.switch()
                gate.release.set()
                with self.assertRaises(BridgeError) as stale:
                    await pending
                self.assertEqual(stale.exception.code, "cursor_expired")
                self.assertNotIn("thread/resume", [call.args[0] for call in writes.call_args_list])
                self.assertIsNone(self.service.task_for_thread("child-a"))
                self.assertIsNone(self.service.task_for_thread("child-b"))

    async def test_family_safety_scans_must_see_non_discoverable_active_children(self):
        parent = await self.seed_children()
        backend = self.service.backend
        original = backend.call
        scans = []

        async def active_child(method, params, **kwargs):
            if method != "thread/list":
                return await original(method, params, **kwargs)
            scans.append(params)
            self.assertNotIn("currentAccountOnly", params)
            self.assertNotIn("includedThreadIds", params)
            self.assertEqual(params["ancestorThreadId"], "one")
            result = await original(method, params, **kwargs)
            result["data"][0]["status"] = {"type": "active", "activeFlags": []}
            return result

        with patch.object(backend, "call", active_child):
            with self.assertRaisesRegex(BridgeError, "active"):
                await self.service.verify_native_family(parent)
            self.assertEqual(len(await self.service.native_pages("thread/list", "one")), 2)
        self.assertEqual(len(scans), 2)

    async def test_queued_child_start_cannot_discover_under_a_different_account(self):
        await self.seed_children()
        message = {"method": "turn/started", "params": {"threadId": "child-a", "turn": {"id": "old"}}}
        self.service.backend.on_ingress(message)
        await self.switch()
        with patch.object(self.service.backend, "call", side_effect=AssertionError("stale child adoption")):
            await self.service.on_message(message)
        self.assertIsNone(self.service.task_for_thread("child-a"))

    async def test_replaced_directory_before_child_join_does_not_send_or_register(self):
        parent = await self.seed_children()
        gate = self.gate_call("child", "thread/resume", before=True)
        with patch.object(self.service.backend, "on_write") as writes:
            pending = asyncio.create_task(self.service.subagents(parent["id"]))
            await gate.wait()
            self.root.rename(self.base / "old")
            self.root.mkdir()
            gate.release.set()
            with self.assertRaises(BridgeError) as changed:
                await pending
            self.assertEqual(changed.exception.code, "cursor_expired")
            self.assertNotIn("thread/resume", [call.args[0] for call in writes.call_args_list])
            self.assertIsNone(self.service.task_for_thread("child-a"))

    async def test_reconciliation_does_not_release_on_a_mixed_account_observation(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        self.pin()
        self.store.claim(task["id"], "queue", "uncertain", {"reason": "awaiting_observation"})
        gate = self.gate_call("scan", "thread/list")
        pending = asyncio.create_task(self.service.reconcile_claims(task["id"], explicit=True))
        await gate.wait()
        await self.switch()
        gate.release.set()
        self.assertIsNone(await pending)
        self.assertTrue(self.store.claims(task_id=task["id"]))
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertNotIn(task["id"], self.service.native_observations)

    async def test_stale_live_owner_is_not_a_new_import_candidate(self):
        await self.seed()
        imported = await self.register()
        self.assertTrue(self.service.trust.verified(self.service.task(imported["id"])))
        self.store.update("tasks", imported["id"], {"thread_id": "obsolete"})
        with patch.object(self.service.backend, "call", side_effect=AssertionError("unowned direct read")):
            with self.assertRaises(BridgeError) as invalid:
                await self.register()
        self.assertEqual(invalid.exception.code, "scope_unverified")
        self.assertEqual(len(self.store.all("tasks")), 1)
        self.assertIsNone(self.service.task_for_thread("one"))

    async def test_unknown_account_callback_cannot_alias_an_approval_or_disclose_payload(self):
        task = await self.start_task("approval")
        pending, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        request = self.store.get("requests", pending["id"])
        message = {"method": "account/future", "params": {"threadId": task["thread_id"],
                   "accessToken": "PRIVATE-ACCOUNT-CALLBACK"}}
        with patch.object(self.service.backend, "respond") as response:
            await self.service.on_message({**message, "id": "different"})
            self.assertEqual(response.await_args.kwargs["error"]["code"], -32601)
            self.assertTrue(self.service.trust.verified(self.service.task(task["id"])))
            await self.service.on_message({**message, "id": request["rpc_id"]})
            self.assertEqual(response.await_args.kwargs["error"]["code"], -32602)
        self.assertIn(task["id"], self.service.protocol_quarantine)
        self.assertFalse(self.service.requests(task["id"]))
        self.assertNotIn("PRIVATE-ACCOUNT-CALLBACK", "\n".join(self.store.db.iterdump()))

    async def test_closed_and_restarted_claims_require_root_visibility_before_resume(self):
        task = await self.start_task("hold")
        await self.service.on_message({"method": "thread/closed", "params": {"threadId": task["thread_id"]}})
        for stage in ("closed", "reconnected", "restarted"):
            if stage == "reconnected":
                await self.service.backend.close()
            if stage == "restarted":
                await self.service.close()
                self.service = self.new_service()
            await self.service.ensure_backend()
            self.pin()
            await self.switch()
            self.assertIn(task["id"], self.service.trust.account_checks)
            self.assertIn(task["id"], self.service.protocol_quarantine)
            backend = self.service.backend
            original = backend.call
            seen = []

            async def hidden(method, params, **kwargs):
                seen.append(method)
                if method == "thread/list" and "cwd" in params:
                    self.assertTrue(params["currentAccountOnly"])
                    self.assertEqual(params["includedThreadIds"], [task["thread_id"]])
                    return {"data": [], "nextCursor": None}
                return await original(method, params, **kwargs)

            with self.subTest(stage=stage), patch.object(backend, "call", hidden):
                with self.assertRaises(BridgeError):
                    await self.service.resume(task["id"])
                self.assertIn("thread/list", seen)
                self.assertNotIn("thread/resume", seen)
                self.assertFalse(self.service.trust.verified(self.service.task(task["id"])))
                self.assertTrue(self.store.claims(task_id=task["id"]))

    async def test_reconnected_idle_source_cannot_fork_or_change_a_hidden_owner(self):
        await self.seed()
        owner = await self.register()
        service, backend = self.service, self.service.backend
        await backend.close()
        await service.ensure_backend()
        self.pin()
        await self.switch()
        original = backend.call
        verified = []

        async def hidden(method, params, **kwargs):
            if method == "thread/list" and "cwd" in params:
                self.assertEqual(params["includedThreadIds"], ["one"])
                self.assertTrue(params["currentAccountOnly"])
                verified.append(method)
                return {"data": [], "nextCursor": None}
            self.assertNotIn(method, ("thread/fork", "thread/resume", "thread/delete", "thread/archive",
                                      "thread/name/set", "thread/revert", "thread/queue/delete", "thread/goal/clear"))
            return await original(method, params, **kwargs)

        with patch.object(backend, "call", hidden):
            key = owner["id"]
            for method, args in ((service.fork, ()), (service.rename, ("unsafe",)), (service.delete, ("one",)),
                                 (service.archive, ()), (service.revert, ("unverified", True)),
                                 (service.queue, ("delete", None, "queued"))):
                verified.clear()
                with self.subTest(method=method.__name__), self.assertRaises(BridgeError):
                    await method(key, *args)
                self.assertEqual(verified, ["thread/list"])
                self.assertFalse(service.trust.verified(service.task(key)))
                self.assertEqual(len(self.store.all("tasks")), 1)
        result = await service.fork(owner["id"])
        self.assertTrue(service.trust.verified(service.task(result["id"])))

    async def test_pre_switch_deltas_and_compacted_gaps_cannot_adopt_an_unknown_child(self):
        await self.seed_children()
        service, backend = self.service, self.service.backend

        def delta():
            return {"method": "item/agentMessage/delta", "params": {"threadId": "child-a", "turnId": "old",
                    "itemId": "old-item", "delta": "late"}}

        old = delta()
        backend.on_ingress(old)
        await self.switch()
        with patch.object(backend, "call", side_effect=AssertionError("queued delta caused discovery")):
            await service.on_message(old)
        self.assertIsNone(service.task_for_thread("child-a"))
        # Exercise the real reader and buffer. Pause the worker until the
        # account notification has overtaken the synthesized gap.
        gate = self.gate_callback("worker", "warning")
        def feed(message):
            backend.process.stdout.feed_data(json.dumps(message).encode() + b"\n")

        backend.events.maxsize = 5
        feed({"method": "warning", "params": {"message": "test"}})
        await gate.wait()
        for _ in range(300):
            feed(delta())
        feed({"method": "account/updated", "params": {}})
        await backend.call("model/list", {})
        self.assertGreater(backend.backlog["dropped_events"], 0)
        self.assertLessEqual(len(service.trust.incoming), backend.events.maxsize)
        with patch.object(service, "adopt_message_thread", side_effect=AssertionError("old gap caused a join")):
            gate.release.set()
            await wait_for(service, lambda: not backend.events.qsize() and not service.trust.incoming)
        self.assertTrue(backend.alive)
        self.assertIsNone(service.task_for_thread("child-a"))

    async def test_gap_transfer_keeps_account_boundaries_and_discards_every_replaced_entry(self):
        await self.seed_children()
        backend, trust = self.service.backend, self.service.trust
        from codex_local_mcp.backend import EventBuffer
        queue = EventBuffer(3, 1024, discard=backend.on_discard, transfer=backend.on_transfer)
        def send():
            message = {"method": "item/agentMessage/delta", "params": {"threadId": "child-a",
                       "turnId": "same", "itemId": "item", "delta": "x" * 2048}}
            backend.on_ingress(message)
            queue.put_nowait(message)

        for _ in range(5):
            send()
        await self.switch()
        for _ in range(4):
            send()
        self.assertEqual(queue.qsize(), 2)
        self.assertEqual(len(trust.incoming), 2)
        old = await queue.get()
        self.assertEqual(old["params"]["dropped_events"], 5)
        self.assertTrue(trust.account_stale(trust.receive(old)))
        queue.close()
        self.assertFalse(trust.incoming)

    async def test_account_change_during_deletion_notification_cannot_retire_active_work(self):
        task = await self.start_task("hold")
        self.pin()
        service = self.service
        original = service.prepare_release_scan

        async def switched(*args, **kwargs):
            result = await original(*args, **kwargs)
            await self.switch()
            return result

        notice = {"method": "thread/deleted", "params": {"threadId": task["thread_id"]}}
        with patch.object(service, "prepare_release_scan", switched):
            await service.on_message(notice)
        await service.on_message(notice)
        self.assertEqual(service.task(task["id"])["status"], "needs_resume")
        self.assertTrue(self.store.claims(task_id=task["id"]))
        self.assertFalse(service.trust.verified(service.task(task["id"])))

    async def test_switch_after_loaded_list_stops_deletion_before_the_native_write(self):
        await self.seed()
        owner = await self.register()
        backend = self.service.backend
        gate = self.gate_call("loaded", "thread/loaded/list")
        with patch.object(backend, "on_write", wraps=backend.on_write) as writes:
            pending = asyncio.create_task(self.service.delete(owner["id"], owner["thread_id"]))
            await gate.wait()
            await self.switch()
            gate.release.set()
            with self.assertRaises(BridgeError) as blocked:
                await pending
            self.assertEqual(blocked.exception.code, "scope_unverified")
            self.assertNotIn("thread/delete", [c.args[0] for c in writes.call_args_list])
        self.assertFalse(self.service.task(owner["id"]).get("deleted"))
        self.assertFalse(self.service.deletion_requests)

    async def test_start_scope_precedes_model_selection_and_replay_stays_rejected(self):
        await self.service.ensure_backend()
        self.pin()
        gate = self.gate_call("model", "model/list")
        backend = self.service.backend
        with patch.object(backend, "on_write", wraps=backend.on_write) as writes:
            pending = asyncio.create_task(self.start_task("hold"))
            await gate.wait()
            await self.switch()
            gate.release.set()
            with self.assertRaises(BridgeError) as blocked:
                await pending
            self.assertEqual(blocked.exception.code, "scope_unverified")
            self.assertFalse(blocked.exception.uncertain)
            self.assertEqual(self.store.all("tasks"), [])
            self.assertFalse({"thread/start", "turn/start"} & {c.args[0] for c in writes.call_args_list})
        with patch.object(backend, "call", side_effect=AssertionError("replayed rejected start")):
            with self.assertRaises(BridgeError) as replay:
                await dispatch(self.service, "codex_start", {"workdir": str(self.root / "a"),
                               "prompt": "hold", "operation_id": "start"})
            self.assertEqual(replay.exception.code, blocked.exception.code)
            self.assertFalse(replay.exception.uncertain)

    async def test_family_lock_wait_cannot_move_an_admitted_control_to_another_account(self):
        await self.seed()
        owner = await self.register()
        service = self.service
        request = {"operation_id": "pending-rename", "task_id": owner["id"], "name": "unchanged"}
        async with service.family_locks.hold(owner["id"]):
            pending = asyncio.create_task(dispatch(service, "codex_rename", request))
            async with asyncio.timeout(5):
                while "pending-rename" not in service.operation_tasks:
                    await asyncio.sleep(0)
            await self.switch()
        with patch.object(service.backend, "call", side_effect=AssertionError("stale control entered")):
            with self.assertRaises(BridgeError) as stale:
                await pending
            self.assertFalse(stale.exception.uncertain)
            with self.assertRaises(BridgeError) as replay:
                await dispatch(service, "codex_rename", request)
            self.assertEqual(replay.exception.code, "scope_unverified")
            with self.assertRaises(BridgeError) as conflict:
                await dispatch(service, "codex_rename", {**request, "name": "other"})
            self.assertEqual(conflict.exception.code, "operation_conflict")
        self.assertNotEqual(service.task(owner["id"]).get("name"), "unchanged")

    async def test_switched_delete_reply_is_uncertain_and_cannot_replay_even_if_late_refusal(self):
        await self.seed()
        owner = await self.register()
        service = self.service
        process = service.backend.process
        write = process.stdin.write
        attempts = []
        for result in ({"result": {}}, {"error": {"code": -32000, "message": "late refusal"}}):
            key = next(iter(result))
            request = {"operation_id": key, "task_id": owner["id"], "confirm_thread_id": "one"}
            def switched(data):
                message = json.loads(data)
                if message["method"] != "thread/delete":
                    return write(data)
                attempts.append(key)
                for response in ({"method": "account/updated", "params": {}}, {"id": message["id"], **result}):
                    process.stdout.feed_data(json.dumps(response).encode() + b"\n")

            with self.subTest(key=key), patch.object(process.stdin, "write", switched):
                for _ in range(2):
                    with self.assertRaises(BridgeError) as lost:
                        await dispatch(service, "codex_delete", request)
                    self.assertTrue(lost.exception.uncertain)
                    self.assertFalse(lost.exception.retryable)
                self.assertEqual(attempts.count(key), 1)
                row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (key,)).fetchone()
                self.assertEqual(row["state"], "uncertain")
                self.assertNotIn("operation_rejected", json.loads(row["result"]))
                self.assertFalse(service.deletion_requests)
                self.assertFalse(service.task(owner["id"]).get("deleted"))
                self.assertFalse(service.trust.verified(service.task(owner["id"])))

    async def test_switch_during_response_drain_preserves_a_single_uncertain_receipt(self):
        task = await self.start_task("approval")
        pending, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        backend = self.service.backend
        original = backend.respond

        async def post_write(*args, **kwargs):
            await original(*args, **kwargs)
            await self.switch()

        with patch.object(backend, "respond", post_write), self.assertRaises(BridgeError) as changed:
            await self.service.respond(pending["id"], {"decision": "accept"}, human=True)
        self.assertTrue(changed.exception.uncertain)
        receipt, = self.service.get(task["id"], view="permissions")["decision_receipts"]
        self.assertEqual(receipt["delivery"], "uncertain")
        with self.assertRaises(BridgeError):
            await self.service.respond(pending["id"], {"decision": "accept"}, human=True)
        self.assertFalse(self.service.trust.verified(self.service.task(task["id"])))

    async def test_plan_dispatch_keeps_account_from_scheduling_across_job_start(self):
        from codex_local_mcp import execution_plans

        service = self.service
        await service.ensure_backend()
        self.pin()
        project = service.projects("create", str(self.root / "plan"))
        spec = {"version": 1, "name": "Offline plan", "nodes": [{"id": "first", "action": "start",
                "target": {"project_id": project["id"]}, "prompt": "never run", "after": []}]}
        ready, launch = asyncio.Event(), asyncio.Event()

        async def queued(current, tool, args):
            ready.set()
            await launch.wait()
            return await dispatch(current, tool, args)

        with patch.object(execution_plans, "dispatch", queued), patch.object(
                service.backend, "call", side_effect=AssertionError("scheduled under stale account")):
            result = await dispatch(service, "codex_plans", {"action": "submit", "spec": spec, "operation_id": "plan"})
            await asyncio.wait_for(ready.wait(), 5)
            await self.switch()
            launch.set()
            await asyncio.wait_for(service.scheduler.idle(), 5)
        node, = service.scheduler.inspect(result["plan_id"])["nodes"]
        self.assertEqual(node["status"], "failed")
        self.assertEqual(node["reason"], "scope_unverified")
        self.assertEqual(self.store.all("tasks"), [])
