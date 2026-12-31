"""Verified provider, reviewer and effective input settings at execution boundaries."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp import model_catalog
from codex_local_mcp.backend import RpcError
from codex_local_mcp.catalog_routes import frontend_call, present_failure, present_result
from codex_local_mcp.contract import codex_compatibility
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import read_fake_history
from tests.test_service import ServiceHarness


def row(slug, tier, *, modalities=None):
    return {"id": slug, "model": slug, "isDefault": slug == "shared",
            "defaultReasoningEffort": "medium", "supportedReasoningEfforts": [{"reasoningEffort": "medium"}],
            "description": "Offline model", "displayName": slug, "hidden": False,
            "serviceTiers": [{"id": tier, "name": tier, "description": "Offline tier"}],
            **({"inputModalities": modalities} if modalities is not None else {})}


class ProviderAdmissionTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.service.ensure_backend()
        self.backend = self.service.backend
        self.pin("0.180.0")
        self.config = {"model_provider": "first", "mcp_servers": {"unrelated": {"enabled": True}},
                       "model_providers": {"first": {"name": "PRIVATE_PROVIDER"}}}
        self.local = {}
        self.policy = {}
        self.models = {name: [row("shared", name), row("other", "basic", modalities=["text"])]
                       for name in ("first", "second")}
        self.calls = []
        self.original = self.backend.call
        self.enterContext(patch.object(self.backend, "call", self.respond))

    def pin(self, pin):
        self.backend.version = "codex-cli " + pin
        self.backend.compatibility = codex_compatibility(self.backend.version)

    async def restart_backend(self):
        # Match initial setup. Windows reads its sandbox configuration during
        # startup, before the provider fixture intercepts guarded catalog reads.
        with patch.object(self.backend, "call", self.original):
            await self.service.ensure_backend()

    async def respond(self, method, params, **kwargs):
        self.calls.append((method, params))
        if method in ("config/read", "configRequirements/read", "model/list"):
            kwargs["before_send"]()
        if method == "config/read":
            self.assertIs(params["includeLayers"], False)
            return {"config": {**self.config, **(self.local if "cwd" in params else {})}, "origins": {}}
        if method == "configRequirements/read":
            self.assertIsNone(params)
            return {"requirements": self.policy or None}
        if method == "model/list":
            selected = params.get("modelProvider", self.config["model_provider"])
            if selected not in self.models:
                raise RpcError({"code": -32600, "message": "PRIVATE_SECRET",
                                "data": {"type": "modelProviderNotConfigured", "modelProvider": selected}})
            rows = self.models[selected]
            index = 0 if params["cursor"] is None else int(params["cursor"].split("-")[1])
            # A short page is legal even when the caller requested 100 rows.
            after = "native-" + str(index + 1) if index + 1 < len(rows) else None
            return {"data": [rows[index]], "nextCursor": after}
        return await self.original(method, params, **kwargs)

    def sent(self, method):
        return [p for m, p in self.calls if m == method]

    async def start(self, *, prompt="echo", key="start", **kwargs):
        result = await dispatch(self.service, "codex_start",
            {"workdir": str(self.root), "prompt": prompt, "operation_id": key, **kwargs})
        if prompt != "hold":
            await self.until(result["id"], ("completed",))
        return result

    async def page(self, **args):
        name, values = frontend_call("codex_options", {"kind": "models", "limit": 1, **args}, "full")
        result = await dispatch(self.service, name, values)
        return present_result(name, result, "full", values)

    async def test_same_slug_project_default_saved_provider_scoped_continuations_and_receipts(self):
        self.local.update(model_provider="second", service_tier="second")
        task = await self.start()
        self.assertEqual(self.sent("thread/start")[0]["modelProvider"], "second")
        self.assertIs(self.sent("thread/start")[0]["allowProviderModelFallback"], False)
        self.assertEqual(self.sent("turn/start")[0]["serviceTier"], "second")
        self.assertNotIn("PRIVATE_", json.dumps(task))
        self.assertNotIn("native_model_provider", task)
        self.local.clear()
        self.calls.clear()
        public = await self.page()
        saved = await self.page(task_id=task["id"])
        self.assertEqual(public["data"][0]["serviceTiers"][0]["id"], "first")
        self.assertEqual(saved["data"][0]["serviceTiers"][0]["id"], "second")
        self.assertNotEqual(saved["nextCursor"], public["nextCursor"])
        self.assertNotIn("native-1", json.dumps(saved))
        link, = saved["next_reads"]
        self.assertEqual(link["arguments"], {"kind": "models", "task_id": task["id"],
                                              "limit": 1, "cursor": saved["nextCursor"]})
        self.assertEqual((await self.page(**link["arguments"]))["data"][0]["model"], "other")
        self.assertEqual([p["modelProvider"] for p in self.sent("model/list")], ["first", "second", "second"])
        self.assertEqual(self.sent("model/list")[-1]["cursor"], "native-1")
        self.assertFalse(self.sent("thread/resume"))
        with self.assertRaises(BridgeError) as mismatch:
            await self.page(cursor=saved["nextCursor"])
        self.assertEqual(mismatch.exception.code, "cursor_expired")
        self.assertEqual(len(self.sent("model/list")), 3)
        self.calls.clear()
        args = {"task_id": task["id"], "prompt": "no", "operation_id": "retained", "model": "other"}
        with self.assertRaisesRegex(BridgeError, "tier") as first:
            await dispatch(self.service, "codex_send", args)
        self.assertEqual([p["modelProvider"] for p in self.sent("model/list")], ["second", "second"])
        self.assertFalse(self.sent("turn/start"))
        self.calls.clear()
        self.models["second"][1]["serviceTiers"].append({"id": "second"})
        with self.assertRaises(BridgeError) as replay:
            await dispatch(self.service, "codex_send", args)
        self.assertEqual(first.exception.as_dict(), replay.exception.as_dict())
        self.assertFalse(self.calls)
        sent = await dispatch(self.service, "codex_send", {**args, "operation_id": "fresh"})
        await self.until(sent["id"], ("completed",))
        self.assertEqual(self.sent("turn/start")[0]["serviceTier"], "second")

    async def test_active_overrides_and_next_tier_are_validated_independently(self):
        task = await self.start(prompt="hold", service_tier="first")
        tid, turn = task["id"], task["turn_id"]
        self.calls.clear()
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, model="other")
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "next", model="other")
        self.assertFalse(self.sent("thread/settings/update") or self.sent("turn/settings/update"))
        await self.service.settings(tid, "current", turn, model="other", service_tier="default")
        self.assertIsNone(self.sent("turn/settings/update")[-1]["serviceTier"])
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, service_tier="first")
        await self.service.settings(tid, "current", turn, service_tier="basic")
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.service.send(tid, "x", mode="steer", expected_turn_id=turn, images=["missing.png"])
        self.assertFalse(self.sent("turn/steer"))
        self.assertEqual(self.service.task(tid)["service_tier"], "first")

    async def test_scope_account_provider_policy_limit_and_expiry_bound_model_positions(self):
        page = await self.page()
        cursor = page["nextCursor"]
        for source, key, changed in ((self.config, "model_provider", "second"),
                                     (self.config["model_providers"]["first"], "name", "CHANGED"),
                                     (self.policy, "allowedModelProviders", ["first"])):
            old = dict(source)
            source[key] = changed
            with self.assertRaises(BridgeError) as denied:
                await self.page(cursor=cursor)
            self.assertEqual(denied.exception.code, "cursor_expired")
            self.assertIn("without a cursor", denied.exception.next_steps[0])
            source.clear()
            source.update(old)
        for args in ({"cursor": cursor, "limit": 2}, {"cursor": "native-1"}):
            with self.assertRaises(BridgeError) as denied:
                await self.page(**args)
            self.assertEqual(denied.exception.code, "cursor_expired")
        await self.service.on_message({"method": "account/updated", "params": {}})
        with self.assertRaises(BridgeError) as denied:
            await self.page(cursor=cursor)
        self.assertEqual(denied.exception.code, "cursor_expired")
        self.assertEqual(len(self.sent("model/list")), 1)
        with patch.object(model_catalog.ModelPages, "TTL", 0):
            page = await self.page()
        with self.assertRaises(BridgeError) as denied:
            await self.page(cursor=page["nextCursor"])
        self.assertEqual(denied.exception.code, "cursor_expired")

    async def test_floor_never_sends_ignored_option_and_missing_scope_never_falls_back(self):
        self.pin("0.167.0")
        task = await self.start(prompt="hold")
        self.assertTrue(all("modelProvider" not in p for p in self.sent("model/list")))
        self.calls.clear()
        self.config["model_provider"] = "second"
        for attempt in (self.page(task_id=task["id"]), self.service.send(task["id"], "new", "steer", task["turn_id"])):
            with self.assertRaises(BridgeError) as blocked:
                await attempt
            self.assertEqual(blocked.exception.code, "scope_unverified")
            self.assertIn("0.180.0", blocked.exception.next_steps[0])
        self.assertFalse(self.sent("model/list"))
        self.assertFalse(self.sent("turn/steer"))
        self.assertEqual((await self.service.history(task["id"]))["data"][0]["id"], task["turn_id"])
        await self.service.interrupt(task["id"], task["turn_id"])
        self.assertEqual(self.sent("turn/interrupt"), [{"threadId": task["thread_id"], "turnId": task["turn_id"]}])
        self.assertFalse(self.sent("model/list"))

    async def test_no_unscoped_retry_after_runtime_field_refusal_or_missing_saved_provider(self):
        task = await self.start()
        self.config["model_provider"] = "second"
        del self.models["first"]
        self.calls.clear()
        with self.assertRaises(RpcError) as missing:
            await self.service.send(task["id"], "must fail")
        self.assertNotIn("PRIVATE_", str(missing.exception.as_dict()))
        self.assertIn("Restore", missing.exception.next_steps[0])
        self.assertEqual([p["modelProvider"] for p in self.sent("model/list")], ["first"])
        self.assertFalse(self.sent("turn/start"))
        self.backend.compatibility["unavailable_optional_fields"] = ["model/list.modelProvider"]
        with self.assertRaises(BridgeError):
            await self.page()
        self.assertEqual(len(self.sent("model/list")), 1)

    async def test_explicit_text_only_never_reads_or_stages_an_image_or_charges_a_turn(self):
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.start(key="blocked", images=["missing.png"], model="other")
        self.assertEqual(self.store.all("tasks"), [])
        self.assertFalse(self.sent("thread/start"))
        task = await self.start(model="other")
        tid = task["id"]
        self.calls.clear()
        for operation, args in (("codex_send", {}), ("codex_queue", {"action": "add"}),
                                ("codex_queue", {"action": "update", "queued_id": "unknown"})):
            key = operation + args.get("action", "")
            with self.assertRaisesRegex(BridgeError, "image") as refusal:
                await dispatch(self.service, operation, {"task_id": tid, "prompt": "blocked", "operation_id": key,
                                                        "images": ["missing.png"], **args})
            self.assertFalse(refusal.exception.uncertain)
        self.assertFalse(self.sent("turn/start") or self.sent("thread/queue/add") or self.sent("thread/queue/update"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM managed_images").fetchone())
        self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations").fetchone())
        self.assertEqual(self.service.resources.usage(tid)["turns"], 1)
        self.assertFalse((self.state / "images").exists())
        (self.root / "valid.png").write_bytes(b"fixture")
        await self.service.send(tid, "echo", images=["valid.png"], model="shared")
        self.assertEqual(self.sent("turn/start")[0]["input"][-1]["type"], "localImage")

    async def test_managed_conflicts_are_explained_without_config_and_reviewers_cannot_downgrade(self):
        cases = (("modelProvider", "second"), ("allowedModelProviders", []), ("allowLocal", False),
                 ("allowedApprovalsReviewers", ["auto_review"]), ("allowedApprovalPolicies", ["never"]),
                 ("allowedSandboxModes", ["workspace-write"]), ("allowedPermissionProfiles", {}),
                 ("autoReview", {"requiredOnModels": ["shared"]}))
        for key, value in cases:
            self.policy = {key: value, "additionalDeveloperInstructions": "PRIVATE_RULES"}
            with self.subTest(key=key), self.assertRaises(BridgeError) as denied:
                await self.start(key=key, approval_mode="ask", access="read")
            self.assertEqual(denied.exception.code, "scope_unverified")
            self.assertIn(key, str(denied.exception))
            self.assertNotIn("PRIVATE_", json.dumps(denied.exception.as_dict()))
        self.assertFalse(self.sent("thread/start") or self.sent("turn/start"))
        for mode, native in (("inherit", None), ("ask", "user"), ("approve_for_me", "auto_review")):
            self.policy = {"allowedApprovalsReviewers": [native or "user"]}
            result = await self.start(key=mode, access="read", approval_mode=mode)
            self.assertEqual(self.sent("thread/start")[-1].get("approvalsReviewer"), native)
            self.assertEqual(self.sent("turn/start")[-1]["approvalsReviewer"], native or "user")
            self.assertEqual(result["approval_mode"], mode if native else "ask")

    async def test_provider_change_between_catalog_and_creation_is_not_a_grant(self):
        gate = self.gate_call("catalog", "model/list")
        call = asyncio.create_task(self.start(images=["missing.png"]))
        await gate.wait()
        self.local["model_provider"] = "second"
        gate.release.set()
        with self.assertRaisesRegex(BridgeError, "configuration changed") as changed:
            await call
        self.assertFalse(changed.exception.uncertain)
        self.assertFalse(self.sent("thread/start") or self.sent("turn/start"))
        self.assertFalse(self.store.all("tasks"))

    async def test_each_public_page_and_all_internal_pages_use_a_single_policy_snapshot(self):
        self.models["first"] = [row(f"page-{i}", "basic") for i in range(20)]
        self.calls.clear()
        self.assertEqual(await self.service.choose_model("page-19"), ("page-19", "medium"))
        self.assertEqual([m for m, _ in self.calls], ["config/read", "configRequirements/read"] + ["model/list"] * 20)
        self.assertTrue(all(p["modelProvider"] == "first" for p in self.sent("model/list")))
        self.calls.clear()
        page = await self.page()
        await self.page(cursor=page["nextCursor"])
        self.assertEqual([m for m, _ in self.calls], ["config/read", "configRequirements/read", "model/list"] * 2)

    async def test_import_resume_and_fork_keep_the_native_provider_after_default_changes(self):
        started = await self.original("thread/start", {"cwd": str(self.root), "runtimeWorkspaceRoots": [str(self.root)],
            "config": {'mcp_servers."unrelated".enabled': False}, "model": "shared", "modelProvider": "second",
            "permissions": self.backend.profile("read"), "approvalPolicy": "on-request", "ephemeral": False})
        source = started["thread"]["id"]
        result = await dispatch(self.service, "codex_sessions", {"workdir": str(self.root), "thread_id": source,
            "action": "import", "confirm_stopped": True, "access": "read", "operation_id": "import"})
        tid = result["id"]
        self.assertEqual(self.service.task(tid)["native_model_provider"], "second")
        self.assertTrue(self.sent("thread/list"))
        self.assertTrue(all(p["modelProviders"] == [] for p in self.sent("thread/list") if "cwd" in p))
        self.assertTrue(all(p["modelProvider"] == "second" for p in self.sent("model/list")))
        self.assertEqual(self.sent("thread/resume")[-1]["modelProvider"], "second")
        await self.service.settings(tid, "next", service_tier="second")
        fork = await self.service.fork(tid)
        self.assertEqual(self.sent("thread/fork")[-1]["modelProvider"], "second")
        self.assertEqual(self.service.task(fork["id"])["native_model_provider"], "second")
        self.service.loaded.discard(tid)
        self.calls.clear()
        await self.service.resume(tid)
        self.assertEqual(self.sent("thread/resume")[-1]["modelProvider"], "second")
        self.assertEqual(self.sent("thread/resume")[-1]["serviceTier"], "second")
        self.assertEqual(self.sent("model/list")[0]["modelProvider"], "second")
        self.assertFalse(self.sent("turn/start"))

    async def test_new_task_cannot_gain_authority_from_mismatched_provider_or_model_ack(self):
        for key, change in (("provider", {"modelProvider": "second"}), ("model", {"model": "other"}),
                            ("effort", {"reasoningEffort": "high"}), ("tier", {"serviceTier": "other"})):
            async def substitute(method, params, **kwargs):
                result = await self.respond(method, params, **kwargs)
                return {**result, **change} if method == "thread/start" else result

            project = self.root / key
            project.mkdir()
            with self.subTest(key=key), patch.object(self.backend, "call", substitute), self.assertRaises(BridgeError):
                await dispatch(self.service, "codex_start", {"workdir": str(project), "prompt": "hold",
                                                             "operation_id": key, "service_tier": "first"})
            self.assertFalse(self.service.loaded)
            self.assertFalse(self.sent("turn/start"))
        self.assertEqual(len(self.sent("thread/start")), 4)
        self.assertFalse(any(task.get("thread_id") for task in self.store.all("tasks")))

    async def test_native_refusal_is_remembered_without_default_fallback(self):
        from codex_local_mcp.backend import OptionalCapabilityUnavailable
        send = self.backend.send
        attempted = []

        async def refuse(message, **kwargs):
            if message.get("method") == "model/list":
                attempted.append(message["params"])
                self.backend.pending[message["id"]].set_exception(
                    RpcError({"code": -32602, "message": "Unknown field 'modelProvider'"}))
                return
            await send(message, **kwargs)

        with patch.object(self.backend, "call", self.original), patch.object(self.backend, "send", refuse):
            with self.assertRaises(OptionalCapabilityUnavailable) as refusal:
                await self.page()
            self.assertEqual(refusal.exception.details["field"], "modelProvider")
            with self.assertRaisesRegex(BridgeError, "catalog"):
                await self.page()
        self.assertEqual(attempted, [{"modelProvider": "test", "limit": 1, "cursor": None}])

    async def test_next_settings_cannot_broaden_steering_on_the_current_model(self):
        task = await self.start(model="other", prompt="hold")
        tid = task["id"]
        await self.service.settings(tid, "next", model="shared")
        self.assertEqual(self.service.task(tid)["model"], "shared")
        self.assertEqual((await self.service.settings(tid))["permission_view"]["effective"]["model"], "other")
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.service.send(tid, "no", mode="steer", expected_turn_id=task["turn_id"], images=["missing.png"])
        self.assertFalse(self.sent("turn/steer"))
        await self.service.interrupt(tid, task["turn_id"])
        await self.until(tid, ("interrupted",))
        (self.root / "saved.png").write_bytes(b"fixture")
        next_turn = await self.service.send(tid, "echo", images=["saved.png"])
        await self.until(next_turn["id"], ("completed",))
        self.assertEqual(self.sent("turn/start")[-1]["model"], "shared")

    async def test_policy_change_during_active_work_blocks_input_but_never_history_or_interrupt(self):
        task = await self.start(prompt="hold")
        self.policy = {"allowedModelProviders": ["second"], "additionalDeveloperInstructions": "PRIVATE_RULE"}
        self.calls.clear()
        with self.assertRaises(BridgeError) as denied:
            await self.service.send(task["id"], "forbidden", mode="steer", expected_turn_id=task["turn_id"])
        self.assertEqual(denied.exception.code, "scope_unverified")
        self.assertNotIn("PRIVATE_", json.dumps(denied.exception.as_dict()))
        self.assertFalse(self.sent("turn/steer"))
        self.calls.clear()
        await self.service.history(task["id"])
        await self.service.interrupt(task["id"], task["turn_id"])
        self.assertEqual(self.sent("turn/interrupt"), [{"threadId": task["thread_id"], "turnId": task["turn_id"]}])
        self.assertFalse(self.sent("config/read") or self.sent("configRequirements/read") or self.sent("model/list"))

    async def test_missing_capability_fails_before_any_prepared_image_or_write(self):
        self.config.clear()
        with self.assertRaisesRegex(BridgeError, "provider"):
            await self.start(key="no-provider", images=["missing.png"])
        self.config.update(model_provider="first")
        self.policy = {"allowedModelProviders": "first"}
        with self.assertRaises(BridgeError):
            await self.start(key="invalid-policy", images=["missing.png"])
        self.assertFalse(self.sent("model/list") or self.sent("thread/start") or self.sent("turn/start"))
        self.assertFalse(self.store.all("projects"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations").fetchone())

    async def test_config_reads_overlap_and_an_account_change_blocks_the_catalog(self):
        for pin, expected in (("0.167.0", ["config/read", "config/read", "configRequirements/read"]),
                              ("0.180.0", ["config/read", "configRequirements/read"])):
            self.pin(pin)
            arrived, release = asyncio.Event(), asyncio.Event()
            reads = []

            async def paused(method, params, **kwargs):
                if method in ("config/read", "configRequirements/read"):
                    reads.append(method)
                    if len(reads) == len(expected):
                        arrived.set()
                    await release.wait()
                return await self.respond(method, params, **kwargs)

            with patch.object(self.backend, "call", paused):
                pending = asyncio.create_task(self.start(key=pin))
                try:
                    await asyncio.wait_for(arrived.wait(), 5)
                    self.assertEqual(reads, expected)
                    await self.service.on_message({"method": "account/updated", "params": {}})
                finally:
                    release.set()
                with self.assertRaises(BridgeError) as blocked:
                    await pending
                self.assertEqual(blocked.exception.code, "scope_unverified")
                self.assertFalse(blocked.exception.uncertain)
        self.assertFalse(self.sent("model/list") or self.sent("thread/start") or self.sent("turn/start"))

    async def test_cursor_eviction_expiry_and_connection_replacement_do_not_revive_positions(self):
        original = (await self.page())["nextCursor"]
        with patch.object(model_catalog.ModelPages, "LIMIT", 1):
            self.config["model_provider"] = "second"
            other = (await self.page())["nextCursor"]
        self.assertNotEqual(original, other)
        self.config["model_provider"] = "first"
        fresh = (await self.page())["nextCursor"]
        self.assertNotEqual(original, fresh)
        self.calls.clear()
        with self.assertRaises(BridgeError) as expired:
            await self.page(cursor=original)
        self.assertEqual(expired.exception.code, "cursor_expired")
        self.assertFalse(self.calls)
        await self.backend.close()
        with self.assertRaises(BridgeError) as expired:
            await self.page(cursor=fresh)
        self.assertEqual(expired.exception.code, "cursor_expired")
        self.assertFalse(self.backend.alive)
        self.assertFalse(self.calls)

    async def test_audio_metadata_does_not_grant_image_support(self):
        self.models["first"][0]["inputModalities"] = ["text", "audio"]
        self.assertEqual((await self.page())["data"][0]["inputModalities"], ["text", "audio"])
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.start(images=["missing.png"])
        self.assertFalse(self.sent("thread/start"))

    async def test_rejoined_turn_preserves_its_model_without_restoring_reviewer_authority(self):
        task = await self.start(prompt="hold", model="other", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]
        (self.root / "input.png").write_bytes(b"fixture")
        await self.service.settings(tid, "next", model="shared", approval_mode="approve_for_me")
        self.assertFalse(self.service.trust.verified(self.service.task(tid)))
        await self.service.resume(tid)
        settings = await self.service.settings(tid)
        self.assertEqual(settings["model"], "shared")
        self.assertEqual(settings["permission_view"]["effective"]["model"], "other")
        self.assertEqual(settings["permission_view"]["effective"]["approval_mode"], "approve_for_me")
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.service.send(tid, "never", "steer", turn, images=["input.png"])
        self.assertFalse(self.sent("turn/steer"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM managed_images").fetchone())

    async def test_current_turn_override_remains_bound_after_an_active_resume(self):
        task = await self.start(prompt="hold")
        tid, turn = task["id"], task["turn_id"]
        await self.service.settings(tid, "current", turn, model="other", service_tier="basic")
        self.service.loaded.discard(tid)
        await self.service.resume(tid)
        effective = (await self.service.settings(tid))["permission_view"]["effective"]
        self.assertEqual((effective["model"], effective["service_tier"]), ("other", "basic"))
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.service.send(tid, "never", "steer", turn, images=["missing.png"])
        self.assertFalse(self.sent("turn/steer"))
        await self.service.interrupt(tid, turn)
        await self.until(tid, ("interrupted",))
        active = await self.service.send(tid, "hold")
        self.assertNotEqual(active["turn_id"], turn)
        self.assertEqual((await self.service.settings(tid))["permission_view"]["effective"]["model"], "shared")

    async def test_unconfirmed_resumed_turn_never_infers_image_support_from_the_new_default(self):
        task = await self.start(prompt="hold")
        tid, turn = task["id"], task["turn_id"]
        self.service.trust.invalidate(task["thread_id"], "native_settings_changed")
        self.service.trust.turn_models.clear()  # Evidence was evicted before rejoining.
        await self.service.resume(tid)
        with self.assertRaisesRegex(BridgeError, "verify image support"):
            await self.service.send(tid, "never", "steer", turn, images=["missing.png"])
        self.assertFalse(self.sent("turn/steer"))

    async def test_account_change_requires_explicit_turn_settings_before_reusing_a_running_turn(self):
        task = await self.start(prompt="hold", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]
        current = {"task_id": tid, "scope": "current", "expected_turn_id": turn}
        await dispatch(self.service, "codex_settings", {**current, "operation_id": "first",
            "service_tier": "first", "approval_mode": "approve_for_me"})
        await self.service.on_message({"method": "account/updated",
                                       "params": {"authMode": "chatgpt", "planType": "plus"}})
        self.policy = {"allowedApprovalsReviewers": ["user"]}
        resumed = await dispatch(self.service, "codex_resume", {"task_id": tid, "operation_id": "rejoin"})
        self.assertEqual(resumed["turn_id"], turn)
        self.assertTrue(self.service.trust.verified(self.service.task(tid)))
        prior = read_fake_history(self.state)[task["thread_id"]]["turn_settings"][turn]
        self.assertEqual((prior["serviceTier"], prior["approvalsReviewer"]), ("first", "auto_review"))
        self.calls.clear()
        for key, settings in (("model", {"model": "other"}), ("reviewer", {"approval_mode": "ask"}),
                              ("tier", {"service_tier": "default"}), ("effort", {"effort": "medium"}),
                              ("missing-mode", {"model": "other", "service_tier": "default"}),
                              ("missing-tier", {"model": "other", "approval_mode": "ask"})):
            args = {**current, "operation_id": key, **settings}
            with self.subTest(key=key):
                with self.assertRaises(BridgeError) as denied:
                    await dispatch(self.service, "codex_settings", args)
                self.assertEqual(denied.exception.code, "scope_unverified")
                self.assertFalse(denied.exception.uncertain)
                self.assertIn("service_tier", denied.exception.next_steps[0])
                with self.assertRaises(BridgeError) as replay:
                    await dispatch(self.service, "codex_settings", args)
                self.assertEqual(replay.exception.as_dict(), denied.exception.as_dict())
        for images in (None, ["missing.png"]):
            with self.assertRaises(BridgeError) as denied:
                await self.service.send(tid, "blocked", "steer", turn, images=images)
            self.assertEqual(denied.exception.code, "scope_unverified")
            failure = {"error": denied.exception.as_dict()}
            self.assertIn("codex_settings", present_failure(failure, "full")["error"]["next_steps"][0])
            core = present_failure(failure, "core")["error"]
            self.assertNotIn("codex_settings", json.dumps(core))
            self.assertIn("interrupt", core["message"])
            self.assertIn("--tool-profile full", core["next_steps"][0])
        self.assertFalse(resumed["active_settings"])
        self.assertFalse(self.service.get(tid)["active_settings"])
        self.assertFalse(self.service.list_tasks()["tasks"][0]["active_settings"])
        for view in ((await self.service.settings(tid)), self.service.get(tid, view="permissions")):
            settings = view["permission_view"]
            self.assertFalse(settings["current_turn_overrides"])
            self.assertFalse(settings["effective"]["turn_verified"])
            self.assertCountEqual(settings["effective"]["thread_defaults"],
                                  ("approval_mode", "approvals_reviewer", "model", "effort", "service_tier"))
        self.assertFalse(self.sent("turn/settings/update") or self.sent("turn/start") or self.sent("turn/steer"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM managed_images").fetchone())
        self.assertEqual(self.service.resources.usage(tid)["turns"], 1)
        self.assertEqual((await self.service.history(tid))["data"][0]["id"], turn)

        fix = {**current, "model": "other", "service_tier": "default", "approval_mode": "ask"}
        with self.assertRaisesRegex(BridgeError, "tier"):
            await dispatch(self.service, "codex_settings", {**fix, "operation_id": "bad-tier", "service_tier": "first"})
        with self.assertRaisesRegex(BridgeError, "allowedApprovalsReviewers"):
            await dispatch(self.service, "codex_settings", {**fix, "operation_id": "bad-mode",
                                                           "approval_mode": "approve_for_me"})
        name, values = frontend_call("codex_settings", {**fix, "operation_id": "repair"}, "full")
        await dispatch(self.service, name, values)
        self.assertEqual(self.sent("turn/settings/update"), [{"threadId": task["thread_id"], "turnId": turn,
            "model": "other", "effort": "medium", "serviceTier": None, "approvalsReviewer": "user"}])
        effective = (await self.service.settings(tid))["permission_view"]["effective"]
        self.assertTrue(effective["verified"] and effective["turn_verified"])
        self.assertEqual((effective["model"], effective["service_tier"], effective["approvals_reviewer"]),
                         ("other", None, "user"))
        with self.assertRaisesRegex(BridgeError, "image"):
            await self.service.send(tid, "blocked", "steer", turn, images=["missing.png"])
        self.assertFalse(self.sent("turn/steer"))
        await self.service.send(tid, "permitted", "steer", turn)
        await self.service.interrupt(tid, turn)

    async def test_windows_restart_reads_native_sandbox_before_guarded_provider_discovery(self):
        await self.backend.close()
        with (patch("codex_local_mcp.backend.IS_WINDOWS", True),
              patch.object(self.backend, "send", wraps=self.backend.send) as send):
            await self.restart_backend()
        frames = [call.args[0] for call in send.await_args_list]
        self.assertEqual([frame["method"] for frame in frames], ["initialize", "initialized", "config/read"])
        self.assertEqual(frames[-1]["params"], {"includeLayers": False})
        self.assertFalse(self.calls)
        self.assertEqual((await self.page())["data"][0]["model"], "shared")
        self.assertEqual([name for name, _ in self.calls], ["config/read", "configRequirements/read", "model/list"])

    async def test_new_backend_generation_cannot_reuse_overrides_of_a_surviving_turn(self):
        task = await self.start(prompt="hold", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]
        await self.service.settings(tid, "current", turn, service_tier="first", approval_mode="approve_for_me")
        generation = self.backend.generation
        history = read_fake_history(self.state)
        await self.backend.close()
        history[task["thread_id"]].update(fixture_stale_in_progress=True, fixture_drive_on_read="hold")
        (self.state / "fake-history.json").write_text(json.dumps(history), encoding="utf-8")
        await self.restart_backend()
        self.pin("0.167.0")
        self.assertGreater(self.backend.generation, generation)
        self.calls.clear()
        resumed = await self.service.resume(tid)
        self.assertEqual((resumed["status"], resumed["turn_id"], resumed["active_settings"]), ("running", turn, {}))
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, model="other", approval_mode="ask")
        with self.assertRaisesRegex(BridgeError, "reviewer"):
            await self.service.settings(tid, "current", turn, model="other", service_tier="default")
        self.assertFalse(self.sent("turn/settings/update"))
        await self.service.settings(tid, "current", turn, model="other", service_tier="basic", approval_mode="ask")
        changed, = self.sent("turn/settings/update")
        self.assertEqual((changed["model"], changed["serviceTier"], changed["approvalsReviewer"]),
                         ("other", "basic", "user"))
        self.assertTrue(all("modelProvider" not in p for p in self.sent("model/list")))

    async def test_rejoining_retains_only_model_constraints_and_cannot_revive_an_old_reviewer(self):
        task = await self.start(prompt="hold", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]
        await self.service.settings(tid, "current", turn, service_tier="first", approval_mode="approve_for_me")
        self.service.trust.invalidate(task["thread_id"], "native_settings_changed")
        self.policy = {"allowedApprovalsReviewers": ["user"]}
        await self.service.resume(tid)
        self.calls.clear()
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, model="other", approval_mode="ask")
        with self.assertRaisesRegex(BridgeError, "reviewer"):
            await self.service.settings(tid, "current", turn, effort="medium")
        with self.assertRaisesRegex(BridgeError, "reviewer"):
            await self.service.send(tid, "blocked", "steer", turn)
        self.assertFalse(self.sent("turn/settings/update") or self.sent("turn/steer"))
        fixed = await self.service.settings(tid, "current", turn, approval_mode="ask")
        self.assertEqual(fixed["active_settings"], {"turn_id": turn, "approval_mode": "ask",
                                                    "acknowledgement": {"status": "applied"}})
        effective = (await self.service.settings(tid))["permission_view"]["effective"]
        self.assertEqual((effective["service_tier"], effective["approvals_reviewer"]), ("first", "user"))
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, model="other")
        corrected = await self.service.settings(tid, "current", turn, model="other", service_tier="default")
        self.assertEqual(corrected["active_settings"]["approval_mode"], "ask")
        self.assertIsNone(corrected["active_settings"]["service_tier"])

    async def test_evicted_active_tier_cannot_be_recovered_from_next_settings_or_a_partial_ack(self):
        task = await self.start(prompt="hold", service_tier="first")
        tid, turn = task["id"], task["turn_id"]
        await self.service.settings(tid, "next", model="other", service_tier="default")
        self.service.trust.invalidate(task["thread_id"], "native_settings_changed")
        self.service.trust.turn_models.clear()
        await self.service.resume(tid)
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, model="other", approval_mode="ask")
        with self.assertRaisesRegex(BridgeError, "model"):
            await self.service.settings(tid, "current", turn, service_tier="default", approval_mode="ask")
        self.assertFalse(self.sent("turn/settings/update"))
        await self.service.interrupt(tid, turn)
        await self.until(tid, ("interrupted",))
        following = await self.service.send(tid, "hold")
        self.assertNotEqual(following["turn_id"], turn)
        await self.service.settings(tid, "current", following["turn_id"], service_tier="basic")

    async def test_lost_override_ack_cannot_leave_a_stale_model_in_the_live_or_rejoin_cache(self):
        task = await self.start(prompt="hold")
        tid, turn = task["id"], task["turn_id"]
        gate = self.gate_call("missing", "turn/settings/update", error=TimeoutError("lost reply"))
        update = asyncio.create_task(self.service.settings(tid, "current", turn, service_tier="first"))
        await gate.wait()
        gate.release.set()
        with self.assertRaises(TimeoutError):
            await update
        for rejoin in (False, True):
            if rejoin:
                self.service.loaded.discard(tid)
                await self.service.resume(tid)
            with self.subTest(rejoin=rejoin), self.assertRaisesRegex(BridgeError, "tier"):
                await self.service.settings(tid, "current", turn, model="other", approval_mode="ask")
        self.assertEqual(len(self.sent("turn/settings/update")), 1)

    async def test_same_account_regrant_during_ack_cannot_bind_an_old_update_to_the_new_grant(self):
        task = await self.start(prompt="hold", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]
        gate = self.gate_call("applied", "turn/settings/update")
        pending = asyncio.create_task(self.service.settings(tid, "current", turn, approval_mode="approve_for_me",
                                                            service_tier="first"))
        await gate.wait()
        self.service.loaded.discard(tid)
        await self.service.resume(tid)
        gate.release.set()
        with self.assertRaises(BridgeError) as changed:
            await pending
        self.assertEqual(changed.exception.code, "state_conflict")
        view = (await self.service.settings(tid))["permission_view"]
        self.assertFalse(view["effective"]["turn_verified"])
        self.assertFalse(view["current_turn_overrides"])
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(tid, "current", turn, model="other", approval_mode="ask")
        self.assertEqual(len(self.sent("turn/settings/update")), 1)

    async def test_persisted_fields_cannot_replace_the_acknowledged_settings_of_a_live_grant(self):
        task = await self.start(prompt="hold", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]
        await self.service.settings(tid, "current", turn, service_tier="first")
        self.store.update("tasks", tid, {"active_settings": {
            "turn_id": turn, "service_tier": None, "approval_mode": "approve_for_me", "model": "other"}})
        self.policy = {"allowedApprovalsReviewers": ["user"]}
        with self.assertRaisesRegex(BridgeError, "tier is not offered"):
            await self.service.settings(tid, "current", turn, model="other")
        applied = await self.service.settings(tid, "current", turn, effort="medium")
        self.assertEqual(applied["active_settings"], {
            "turn_id": turn, "model": "shared", "service_tier": "first",
            "effort": "medium", "acknowledgement": {"status": "applied"}})
        self.assertEqual(self.service.task(tid)["active_settings"], applied["active_settings"])

    async def test_only_the_applied_status_of_a_native_override_is_projected(self):
        task = await self.start(prompt="hold", approval_mode="ask")
        tid, turn = task["id"], task["turn_id"]

        async def extra_fields(method, params, **kwargs):
            result = await self.respond(method, params, **kwargs)
            if method == "turn/settings/update":
                result.update(approvalsReviewer="auto_review", modelProvider="PRIVATE_PROVIDER")
            return result

        with patch.object(self.backend, "call", extra_fields):
            applied = await self.service.settings(tid, "current", turn, service_tier="first")
        for value in (applied, self.service.get(tid), self.service.list_tasks()["tasks"][0],
                      await self.service.settings(tid)):
            self.assertEqual(value["active_settings"]["acknowledgement"], {"status": "applied"})
        self.assertEqual((await self.service.settings(tid))["permission_view"]["effective"]["approval_mode"], "ask")

    async def test_a_new_turn_at_the_writer_cannot_receive_the_old_turn_settings(self):
        task = await self.start(prompt="hold")
        tid, turn = task["id"], task["turn_id"]
        gate = self.gate_call("change", "turn/settings/update", before=True)
        update = asyncio.create_task(self.service.settings(tid, "current", turn, approval_mode="approve_for_me"))
        await gate.wait()
        await self.service.on_message({"method": "turn/started", "params": {
            "threadId": task["thread_id"], "turn": {"id": "replacement", "status": "inProgress"}}})
        gate.release.set()
        with self.assertRaises(BridgeError) as stale:
            await update
        self.assertEqual(stale.exception.code, "stale_turn")
        self.assertFalse(self.service.get(tid)["active_settings"])
        self.assertNotIn("turn_settings", read_fake_history(self.state)[task["thread_id"]])

    async def test_an_active_model_change_during_steer_validation_precedes_image_preparation(self):
        task = await self.start(prompt="hold")
        tid, turn = task["id"], task["turn_id"]
        (self.root / "input.png").write_bytes(b"fixture")
        gate = self.gate_call("selection", "model/list")
        steering = asyncio.create_task(self.service.send(tid, "blocked", "steer", turn, images=["input.png"]))
        await gate.wait()
        await self.service.settings(tid, "current", turn, model="other")
        gate.release.set()
        with self.assertRaises(BridgeError) as stale:
            await steering
        self.assertEqual(stale.exception.code, "state_conflict")
        self.assertFalse(self.sent("turn/steer"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM managed_images").fetchone())

    async def test_explicit_idle_tier_reset_can_recover_without_a_stale_tier_write(self):
        task = await self.start(service_tier="first")
        tid = task["id"]
        self.service.loaded.discard(tid)
        self.models["first"][0]["serviceTiers"] = []
        self.calls.clear()
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.send(tid, "no")
        self.assertFalse(self.sent("thread/resume"))
        args = {"task_id": tid, "scope": "next", "service_tier": "default", "operation_id": "clear-tier"}
        corrected = await dispatch(self.service, "codex_settings", args)
        self.assertIsNone(corrected["service_tier"])
        self.assertEqual(corrected["requested_settings"]["service_tier"], "default")
        self.assertTrue(self.sent("thread/queue/list") and self.sent("thread/goal/get"))
        reset, = self.sent("thread/resume")
        self.assertIsNone(reset["serviceTier"])
        self.assertFalse(self.sent("thread/settings/update"))
        self.assertFalse(self.sent("turn/start"))
        self.calls.clear()
        self.assertEqual(await dispatch(self.service, "codex_settings", args), corrected)
        self.assertFalse(self.calls)
        await self.service.send(tid, "echo")
        self.assertNotIn("serviceTier", self.sent("turn/start")[0])

    async def test_a_detached_tier_correction_cannot_join_an_unverified_queue(self):
        task = await self.start(service_tier="first")
        self.service.loaded.discard(task["id"])
        self.models["first"][0]["serviceTiers"] = []
        await self.original("thread/queue/add", {"threadId": task["thread_id"], "clientUserMessageId": "external",
            "input": [{"type": "text", "text": "external", "text_elements": []}]})
        self.calls.clear()
        with self.assertRaisesRegex(BridgeError, "queued work"):
            await self.service.settings(task["id"], "next", service_tier="default")
        self.assertFalse(self.sent("thread/resume") or self.sent("thread/settings/update") or self.sent("turn/start"))
        self.assertEqual(self.service.task(task["id"])["service_tier"], "first")

    async def test_queue_images_block_automatic_consumption_by_a_text_only_model(self):
        task = await self.start(prompt="hold")
        tid = task["id"]
        (self.root / "input.png").write_bytes(b"fixture")
        submission = await dispatch(self.service, "codex_queue", {"task_id": tid, "action": "add", "prompt": "later",
                              "images": ["input.png"], "operation_id": "queue-image"})
        self.calls.clear()
        with self.assertRaisesRegex(BridgeError, "queued input"):
            await self.service.settings(tid, "next", model="other")
        self.assertFalse(self.sent("thread/settings/update") or self.sent("thread/queue/start"))
        self.assertEqual(self.service.task(tid)["model"], "shared")
        await self.service.queue(tid, "update", prompt="only text", queued_id=submission["queuedSubmission"]["id"])
        updated = await self.service.settings(tid, "next", model="other")
        self.assertEqual(updated["model"], "other")

    async def test_queue_mutation_between_selection_and_write_rejects_settings(self):
        task = await self.start(prompt="hold")
        gate = self.gate_call("settings-write", "thread/settings/update", before=True)
        action = asyncio.create_task(self.service.settings(task["id"], "next", model="other"))
        await gate.wait()
        notice = {"method": "thread/queue/changed", "params": {"threadId": task["thread_id"]}}
        self.service.trust.on_ingress(notice)
        self.service.trust.discard(notice)
        gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queue changed"):
            await action
        self.assertEqual(self.service.task(task["id"])["model"], "shared")

    async def test_queue_input_change_during_model_lookup_blocks_implicit_start(self):
        await self.check_changed_queue_input(notify=True)

    async def test_queue_input_change_without_notice_blocks_explicit_start(self):
        await self.check_changed_queue_input(notify=False)

    async def test_empty_or_unverified_queued_input_cannot_be_treated_as_text(self):
        task = await self.start(model="other")
        tid, thread = task["id"], task["thread_id"]
        queued = await dispatch(self.service, "codex_queue", {"task_id": tid, "action": "add",
                                "prompt": "text", "operation_id": "add"})
        qid = queued["queuedSubmission"]["id"]
        for key, inputs in (("empty", []), ("unknown", [{"type": "future"}]),
                            ("audio", [{"type": "audio", "url": "PRIVATE_INPUT"}])):
            with self.subTest(key=key):
                await self.original("thread/queue/update", {"threadId": thread, "queuedSubmissionId": qid,
                                                           "input": inputs})
                self.calls.clear()
                with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
                    await dispatch(self.service, "codex_queue", {"task_id": tid, "action": "start",
                                   "operation_id": key, "queued_id": qid})
                self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", False))
                self.assertNotIn("PRIVATE_INPUT", str(refusal.exception.as_dict()))
                self.assertFalse(self.sent("model/list") or self.sent("thread/queue/start"))
                self.assertEqual(self.service.get(tid)["family_usage"]["reserved_turns"], 1)

    async def check_changed_queue_input(self, *, notify):
        task = await self.start(model="other")
        tid, thread = task["id"], task["thread_id"]
        queued = await dispatch(self.service, "codex_queue", {"task_id": tid, "action": "add",
                                "prompt": "text", "operation_id": "add"})
        qid = queued["queuedSubmission"]["id"]
        args = {"task_id": tid, "action": "start", "operation_id": "consume", **({} if notify else {"queued_id": qid})}
        gate = self.gate_call("select", "model/list")
        starting = asyncio.create_task(dispatch(self.service, "codex_queue", args))
        try:
            await gate.wait()
            await self.original("thread/queue/update", {"threadId": thread, "queuedSubmissionId": qid, "input": [
                {"type": "text", "text": "with image", "text_elements": []},
                {"type": "image", "url": "data:image/png;base64,AA=="}]})
            if notify:
                await self.service.on_message({"method": "thread/queue/changed", "params": {"threadId": thread}})
        finally:
            gate.release.set()
        with self.assertRaisesRegex(BridgeError, "queued_id") as refusal:
            await asyncio.wait_for(starting, 5)
        self.assertEqual((refusal.exception.code, refusal.exception.uncertain), ("state_conflict", False))
        self.assertFalse(self.sent("thread/queue/start"))
        self.calls.clear()
        with self.assertRaises(BridgeError) as replay:
            await dispatch(self.service, "codex_queue", args)
        self.assertEqual(replay.exception.as_dict(), refusal.exception.as_dict())
        self.assertFalse(self.calls)
        with self.assertRaisesRegex(BridgeError, "image"):
            await dispatch(self.service, "codex_queue", {**args, "operation_id": "fresh", "queued_id": qid})
        self.assertFalse(self.sent("thread/queue/start"))
        usage = self.service.get(tid)["family_usage"]
        self.assertEqual((usage["turns"], usage["reserved_turns"]), (1, 1))
        reservation, = self.store.db.execute("SELECT id,queue_id,queue_owner FROM resource_reservations")
        self.assertEqual(tuple(reservation), ("add", qid, None))

    async def test_conflicting_nested_model_stops_before_the_first_turn(self):
        (self.root / "input.png").write_bytes(b"fixture")

        async def conflict(method, params, **kwargs):
            result = await self.respond(method, params, **kwargs)
            if method == "thread/start":
                result["thread"]["model"] = "other"
            return result

        with patch.object(self.backend, "call", conflict), self.assertRaisesRegex(BridgeError, "model"):
            await self.start(images=["input.png"])
        self.assertFalse(self.sent("turn/start"))
        self.assertFalse(self.service.loaded)

    async def test_model_read_rejection_records_prewrite_failure_and_no_private_data(self):
        for method in ("model/list", "configRequirements/read", "config/read"):
            async def refused(name, params, **kwargs):
                if name == method:
                    raise RpcError({"code": -32600, "message": "PRIVATE_MESSAGE",
                                    "data": {"type": "modelProviderNotConfigured", "modelProvider": "PRIVATE_ID"}})
                return await self.respond(name, params, **kwargs)
            with self.subTest(method=method), patch.object(self.backend, "call", refused):
                with self.assertRaises(BridgeError) as caught:
                    await self.start(key=method)
                self.assertFalse(caught.exception.uncertain)
                stored = self.store.db.execute("SELECT result FROM operations WHERE id=?", (method,)).fetchone()[0]
                self.assertTrue(json.loads(stored)["operation_rejected"])
                self.assertNotIn("PRIVATE_", stored)
                self.assertNotIn("PRIVATE_", str(caught.exception.as_dict()))
        self.assertFalse(self.sent("thread/start") or self.sent("turn/start"))

    async def test_structured_provider_write_failures_never_leak_native_details(self):
        source = await self.start()
        for method, kind in (("thread/start", "modelProviderNotConfigured"),
                             ("thread/fork", "modelProviderPolicyConflict"),
                             ("thread/resume", "modelProviderMismatch")):
            async def refused(name, params, **kwargs):
                if name == method:
                    raise RpcError({"code": -32600, "message": "PRIVATE_NATIVE",
                        "data": {"type": kind, "modelProvider": "PRIVATE_ID",
                                 "currentModelProvider": "PRIVATE_CURRENT", "requiredModelProvider": "PRIVATE_REQUIRED"}})
                return await self.respond(name, params, **kwargs)
            with self.subTest(method=method), patch.object(self.backend, "call", refused):
                if method == "thread/start":
                    project = self.root / "new"
                    project.mkdir()
                    name, args = "codex_start", {"workdir": str(project), "prompt": "hold"}
                else:
                    name, args = "codex_" + method.split("/")[1], {"task_id": source["id"]}
                    if method == "thread/resume":
                        self.service.loaded.discard(source["id"])
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, name, {**args, "operation_id": method})
                self.assertIn("provider", str(caught.exception))
                self.assertNotIn("PRIVATE_", str(caught.exception.as_dict()))
                stored = self.store.db.execute("SELECT result FROM operations WHERE id=?", (method,)).fetchone()[0]
                self.assertNotIn("PRIVATE_", stored)

    async def test_rejoined_native_child_retains_tier_for_active_model_validation(self):
        from tests.native_wire import wait_for
        task = await dispatch(self.service, "codex_start", {"workdir": str(self.root), "prompt": "native_children",
                                                           "operation_id": "child-parent"})
        await wait_for(self.service, lambda: self.service.requests(task["id"]))
        child = self.service.task(self.service.requests(task["id"])[0]["task_id"])
        thread = (await self.backend.call("thread/read", {"threadId": child["thread_id"], "includeTurns": False}))["thread"]
        self.service.loaded.discard(child["id"])

        async def child_tier(method, params, **kwargs):
            result = await self.respond(method, params, **kwargs)
            if method == "thread/resume":
                result["serviceTier"] = "first"
            return result

        with patch.object(self.backend, "call", child_tier):
            updated = await self.service.adopt_thread(thread, set())
        self.assertEqual(updated["service_tier"], "first")
        self.assertTrue(self.service.trust.verified(updated))
        effective = (await self.service.settings(child["id"]))["permission_view"]["effective"]
        self.assertFalse(effective["turn_verified"])
        self.assertIn("service_tier", effective["thread_defaults"])
        with self.assertRaisesRegex(BridgeError, "reviewer"):
            await self.service.settings(child["id"], "current", child["turn_id"], model="other", service_tier="basic")
        with self.assertRaisesRegex(BridgeError, "tier"):
            await self.service.settings(child["id"], "current", child["turn_id"], model="other")
        with self.assertRaisesRegex(BridgeError, "tier is not offered"):
            await self.service.settings(child["id"], "current", child["turn_id"], model="other",
                                        service_tier="first", approval_mode="ask")
        self.assertFalse(self.sent("turn/settings/update"))
        self.service.loaded.discard(child["id"])

        async def stale_child(method, params, **kwargs):
            reply = await child_tier(method, params, **kwargs)
            if method == "thread/resume":
                self.store.update("tasks", child["id"], {"service_tier": "changed"})
            return reply

        with patch.object(self.backend, "call", stale_child), self.assertRaisesRegex(BridgeError, "changed"):
            await self.service.adopt_thread(thread, set())
        current = self.service.task(child["id"])
        self.assertEqual(current["service_tier"], "changed")
        self.assertFalse(self.service.trust.verified(current))
