"""Offline checks of plan previews, project binding and durable dispatch."""

import copy
import json
from contextlib import ExitStack
from dataclasses import replace
from unittest.mock import patch

from codex_local_mcp import execution_plans, plans, projects
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, dispatch
from tests import test_execution_plans as cases
from tests.helpers import FaultGate, link_or_skip
from tests.test_service import ServiceHarness


class PlanPreflightTest(ServiceHarness):
    project = cases.ExecutionPlanTest.project
    node = cases.ExecutionPlanTest.node
    spec = cases.ExecutionPlanTest.spec
    submit = cases.ExecutionPlanTest.submit
    cancel = cases.ExecutionPlanTest.cancel
    view = cases.ExecutionPlanTest.view
    wait_plan = cases.ExecutionPlanTest.wait_plan
    settled = cases.ExecutionPlanTest.settled

    async def preview(self, spec):
        scheduler, db = self.service.scheduler, self.store.db

        def snapshot():
            return (db.total_changes, scheduler.enabled, scheduler.worker, scheduler.version, scheduler.dirty,
                    dict(scheduler.jobs), dict(self.service.operation_tasks), self.service.backend.generation)

        before, source = snapshot(), copy.deepcopy(spec)
        with ExitStack() as stack:
            for owner, name in ((self.service, "register_project"), (self.service, "ensure_backend"),
                                (self.service.backend, "call"), (self.service.trust, "grant"), (scheduler, "schedule")):
                stack.enter_context(patch.object(owner, name, side_effect=AssertionError("Preview called " + name)))
            try:
                return await dispatch(self.service, "codex_plans", {"action": "validate", "spec": spec})
            finally:
                self.assertEqual(snapshot(), before)
                self.assertEqual(spec, source)

    async def test_preview_resolves_an_unregistered_scope_and_all_dependencies_without_starting_work(self):
        path = self.root / "unregistered"
        path.mkdir()
        value = self.spec(self.node("review", action="review", after=("send",), target={"node": "root"}),
            self.node("send", action="send", after=("root",), target={"node": "root"}),
            self.node("root", target={"workdir": str(path) + "/./"}, prompt="private prompt text"))
        first = await self.preview(value)
        self.assertEqual(first, await self.preview(value))
        self.assertEqual((first["action"], first["existing"], first["max_parallel"], first["conflicts"]),
                         ("validate", False, 2, []))
        self.assertNotIn("private prompt text", json.dumps(first))
        self.assertNotIn("operation_id", first)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM projects").fetchone())
        for shown, source in zip(first["nodes"], value["nodes"], strict=True):
            self.assertEqual(shown["scope"], {"project_id": projects.project_id(path), "workdir": str(path)})
            self.assertEqual(shown["start_node"], "root")
            self.assertEqual(shown["after"], source["after"])
            self.assertEqual(shown["settings"], {"model": None, "effort": None, "service_tier": None,
                "access": "write", "approval_mode": "inherit", "collaboration_mode": "default"})
        with patch.object(self.service.scheduler, "schedule"):
            result = await self.submit(value)
            self.assertEqual(result["plan_id"], first["plan_id"])
            alias = await self.preview(result["spec"])
            self.assertEqual(alias, {**first, "existing": True})
            self.assertTrue((await self.cancel(result["plan_id"]))["done"])

    async def test_invalid_graphs_and_aliases_fail_identically_before_registration(self):
        project = self.project("existing")
        nested = self.root / "existing" / "nested"
        nested.mkdir()
        start = self.node("start", target={"project_id": project["id"]})
        invalid = [
            ("cycle", self.spec({**start, "after": ["start"]})),
            ("unknown_dependency", self.spec({**start, "after": ["absent"]})),
            ("invalid_target", self.spec({**start, "target": {"project_id": "unknown"}})),
            ("invalid_target", self.spec({**start, "target": {"workdir": str(self.state)}})),
            ("invalid_target", self.spec({**start, "target": {"workdir": str(self.root / "absent")}})),
            ("same_workspace_parallel", self.spec(start, self.node("other", target={"workdir": project["path"]}))),
            ("same_workspace_parallel", self.spec(start, self.node("other", target={"workdir": str(nested)}),
                max_parallel=1)),
        ]
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Rejected plan reached Codex")):
            for index, (code, value) in enumerate(invalid):
                with self.subTest(code=code, index=index):
                    with self.assertRaises(BridgeError) as preview:
                        await self.preview(value)
                    with self.assertRaises(BridgeError) as submitted:
                        await self.submit(value, f"bad-{index}")
                    for error in (preview, submitted):
                        self.assertEqual(error.exception.code, "invalid_arguments")
                        self.assertEqual(error.exception.details["plan_error"], code)
                    if code == "same_workspace_parallel":
                        self.assertRegex(str(preview.exception), "start and other.*dependency")
        self.assertEqual(len(self.store.all("projects")), 1)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM plans").fetchone())
        self.assertFalse(self.store.db.execute("SELECT 1 FROM tasks").fetchone())

    async def test_empty_start_and_send_fail_before_registration_but_review_can_omit_its_prompt(self):
        root = self.node("root", target={"workdir": str(self.root)})
        follow = self.node("second", action="send", after=("root",), target={"node": "root"}, prompt="")
        for key, invalid in (("start", self.spec({**root, "prompt": ""})), ("send", self.spec(root, follow))):
            with self.assertRaises(plans.PlanError):
                plans.validate(invalid)
            for operation in (self.preview(invalid), self.submit(invalid, key)):
                with self.assertRaises(BridgeError) as rejected:
                    await operation
                self.assertEqual(rejected.exception.details["plan_error"], "invalid_plan")
                self.assertIn("nonempty prompt", str(rejected.exception))
        review = {**follow, "action": "review"}
        explicit = await self.preview(self.spec(root, review))
        del review["prompt"]
        self.assertEqual(await self.preview(self.spec(root, review)), explicit)
        for table in ("plans", "projects", "tasks", "resource_turns"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone())

    async def test_historical_empty_prompt_remains_inspectable_but_cannot_start_from_handoff_alone(self):
        value = self.spec(self.node("root"), self.node("send", action="send", target={"node": "root"},
            after=("root",), prompt="original"))
        with patch.object(self.service.scheduler, "schedule"):
            initial = self.service.scheduler.submit(value)
        old = initial["spec"]
        old["nodes"][1]["prompt"] = ""
        identity = plans.plan_id(old)
        receipt = {"action": "submit", **initial, "plan_id": identity}
        request = {"action": "submit", "spec": old, "request_id": "v04-empty"}
        fingerprint = self.service.operation_fingerprint("codex_plans", arguments("codex_plans", request))
        with self.store.transaction():
            self.store.db.execute("UPDATE plans SET id=?,spec=? WHERE id=?",
                                  (identity, json.dumps(old), initial["plan_id"]))
            self.store.db.execute("UPDATE plan_nodes SET plan_id=? WHERE plan_id=?", (identity, initial["plan_id"]))
            self.store.db.execute("INSERT INTO operations VALUES (?,?,'done',?,NULL)",
                                  ("v04-empty", fingerprint, json.dumps(receipt)))
        self.assertEqual(self.view(identity)["spec"], old)
        await self.service.close()
        self.service = self.new_service()
        final = await self.wait_plan(identity, lambda p: p["done"])
        self.assertEqual([n["status"] for n in final["nodes"]], ["succeeded", "failed"])
        self.assertEqual(final["nodes"][1]["error"]["plan_error"], "invalid_plan")
        self.assertEqual(self.service.scheduler.record(identity)["spec"], json.dumps(old))
        replay = await dispatch(self.service, "codex_plans", request)
        self.assertEqual({key: replay[key] for key in receipt}, receipt)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM resource_turns").fetchone()[0], 1)
        self.assertEqual(self.store.db.execute("SELECT result FROM operations WHERE id='v04-empty'").fetchone()[0],
                         json.dumps(receipt))

    async def test_live_conflicts_include_nested_claims_and_worktree_reservations_without_foreign_data(self):
        owner = await self.start_task("hold", path="occupied")
        await self.until(owner["id"], ("running",))
        nested = self.root / "occupied" / "child"
        nested.mkdir()
        worktree = self.root / "checkout"
        worktree.mkdir()
        self.service.config = replace(self.cfg, max_tasks=1)
        value = self.spec(self.node("child", target={"workdir": str(nested)}),
            self.node("other", target={"workdir": str(worktree)}))
        await self.service.managed_worktrees.reserve(worktree, key="private-worktree-admission")
        try:
            result = await self.preview(value)
        finally:
            await self.service.managed_worktrees.release("private-worktree-admission")
        self.assertEqual({conflict["code"]: conflict["nodes"] for conflict in result["conflicts"]},
                         {"workspace_busy": ["child", "other"], "max_tasks": ["child", "other"]})
        self.assertNotIn("private-worktree-admission", json.dumps(result))
        self.assertNotIn(owner["id"], json.dumps(result))
        self.assertEqual((await self.preview(value))["conflicts"][0]["nodes"], ["child"])

    async def test_read_only_starts_forward_separate_reviewers_and_ordinary_model_choices(self):
        options = {"access": "read", "approval_mode": "ask", "model": "test-model", "effort": "high",
                   "service_tier": "priority", "collaboration_mode": "plan"}
        other = {"access": "read", "approval_mode": "approve_for_me", "model": "small",
                 "effort": "low", "service_tier": "default"}
        value = self.spec(self.node("one", settings=options), self.node("two", settings=other),
            self.node("again", action="send", after=("one",), target={"node": "one"}))
        preview = await self.preview(value)
        self.assertEqual(preview["nodes"][0]["settings"], options)
        self.assertEqual(preview["nodes"][2]["settings"], options)
        native, original = [], self.service.backend.call

        async def capture(method, params, **kwargs):
            if method in ("thread/start", "turn/start"):
                native.append((method, params))
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", capture):
            result = await self.submit(value)
            self.assertEqual(result["plan_id"], preview["plan_id"])
            final = await self.wait_plan(result["plan_id"], lambda p: p["done"])
        self.assertEqual(final["outcome"], "succeeded")
        self.assertEqual(len(native), 5)
        for index, expected in enumerate((options, other)):
            task = self.store.get("tasks", final["nodes"][index]["task_id"])
            self.assertEqual(task["requested_settings"], {"collaboration_mode": "default", **expected})
            self.assertEqual(result["spec"]["nodes"][index]["settings"], expected)
            calls = [(method, params) for method, params in native if params["cwd"] == task["project"]]
            self.assertEqual(len(calls), 3 if index == 0 else 2)
            for method, params in calls:
                self.assertEqual(params["permissions"], self.service.backend.profile("read"))
                self.assertEqual(params["approvalsReviewer"], "user" if index == 0 else "auto_review")
                self.assertEqual(params["model"], expected["model"])
                self.assertEqual(params.get("serviceTier"), "priority" if index == 0 else None)
                if method == "turn/start":
                    self.assertEqual(params["effort"], expected["effort"])
                    self.assertEqual(params["collaborationMode"]["mode"], expected.get("collaboration_mode", "default"))
        prompts = [p["input"][0]["text"] for m, p in native
            if m == "turn/start" and p["model"] == options["model"]]
        self.assertEqual(len(prompts), 2)
        self.assertIn("ask_parent", prompts[1])
        self.assertIn(final["nodes"][0]["result_ref"]["result_id"], prompts[1])
        self.assertNotIn("Fixture summary", prompts[1])

    async def test_new_submissions_recheck_paths_and_replay_uses_only_the_original_receipt(self):
        ready = self.root / "ready"
        ready.mkdir()
        value = self.spec(self.node("first", target={"workdir": str(ready)}, settings={"access": "read"}))
        preview = await self.preview(value)
        with patch.object(self.service.scheduler, "schedule"):
            receipt = await self.submit(value)
            self.assertEqual(preview["plan_id"], receipt["plan_id"])
            await self.cancel(receipt["plan_id"])
        ready.rmdir()
        link_or_skip(self, ready, self.state)
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Replay reached Codex")):
            self.assertEqual(await self.submit(value), receipt)
            with self.assertRaises(BridgeError) as conflict:
                await self.submit({**value, "name": "changed"})
            self.assertEqual(conflict.exception.code, "operation_conflict")
            for operation in (self.preview(value), self.submit({**value, "name": "other"}, "new")):
                with self.assertRaises(BridgeError) as refused:
                    await operation
                self.assertEqual(refused.exception.details["plan_error"], "invalid_target")
                self.assertNotIn(str(self.state), json.dumps(refused.exception.as_dict()))
            # The stored canonical identity remains inspectable after drift.
            self.assertTrue((await self.submit(receipt["spec"], "canonical"))["done"])
            await self.settled()
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM plans").fetchone()[0], 1)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM tasks").fetchone())

    async def test_registry_rebinding_cannot_redirect_a_pending_start(self):
        source, other = self.project("selected"), self.project("other")
        value = self.spec(self.node("root", target={"project_id": source["id"]}))
        with patch.object(self.service.scheduler, "schedule"):
            result = await self.submit(value)
        self.store.update("projects", source["id"], {"path": other["path"]})
        with self.assertRaises(BridgeError) as refused:
            await self.preview(value)
        self.assertNotIn(other["path"], str(refused.exception))
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Wrong project reached Codex")):
            self.service.scheduler.schedule()
            await self.settled()
        node = self.view(result["plan_id"])["nodes"][0]
        self.assertEqual(node["status"], "failed")
        self.assertEqual(node["error"]["plan_error"], "invalid_target")
        self.assertFalse(self.store.db.execute("SELECT 1 FROM tasks").fetchone())

    async def test_registry_rebinding_at_dispatch_or_after_admission_cannot_redirect_starts(self):
        other = self.project("other")
        for hook in ("execute", "check_new_family"):
            source = self.project(hook)
            value = self.spec(self.node("root", target={"project_id": source["id"]}))
            owner = self.service.scheduler if hook == "execute" else self.service
            original = getattr(owner, hook)

            async def drift(*args):
                if hook == "execute" or args[0].startswith("plan:"):
                    self.store.update("projects", source["id"], {"path": other["path"]})
                return await original(*args)

            with self.subTest(hook=hook), patch.object(owner, hook, drift), patch.object(
                    self.service.backend, "call", side_effect=AssertionError("Wrong project reached Codex")) as native:
                result = await self.submit(value, hook)
                await self.settled()
                node = self.service.scheduler.nodes(result["plan_id"])[0]
                self.assertEqual(node["status"], "failed")
                row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (node["operation_id"],)).fetchone()
                self.assertEqual(row["state"], "done")
                rejection = json.loads(row["result"])
                self.assertTrue(rejection["operation_rejected"])
                self.assertEqual(rejection["error_data"]["code"], "scope_unverified")
                self.assertFalse(rejection["error_data"]["uncertain"])
                self.assertNotIn(other["path"], row["result"])
                for selection in ({"workdir": source["path"]}, {"project_id": source["id"]}):
                    with self.assertRaises(BridgeError) as error:
                        self.service.select_project(**selection)
                    self.assertEqual(error.exception.code, "scope_unverified")
                with self.assertRaises(BridgeError):
                    self.service.register_project(self.root / hook)
                self.store.update("projects", source["id"], {"path": source["path"]})
                with self.assertRaises(BridgeError) as retry:
                    await dispatch(self.service, "codex_start", json.loads(node["data"])["dispatch_arguments"])
                self.assertEqual(retry.exception.code, "scope_unverified")
                native.assert_not_called()
        for table in ("tasks", "admissions", "resource_reservations", "workspace_claims", "resource_turns"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone())

    async def test_replaced_directory_after_admission_is_refused_even_when_the_registered_path_matches(self):
        value = self.spec(self.node("bound"))
        self.project("other")
        path = self.root / "bound"
        original = self.service.check_capacity

        async def replace_directory(*args, **kwargs):
            await original(*args, **kwargs)
            path.rename(self.root / "moved")
            (self.root / "other").rename(path)

        with (patch.object(self.service, "check_capacity", replace_directory),
              patch.object(self.service.backend, "call", side_effect=AssertionError("Replaced directory reached Codex")) as native):
            result = await self.submit(value)
            await self.settled()
            native.assert_not_called()
        node = self.view(result["plan_id"])["nodes"][0]
        self.assertEqual((node["status"], node["reason"]), ("failed", "scope_unverified"))
        self.assertFalse(node["error"]["uncertain"])
        for table in ("tasks", "admissions", "resource_reservations", "workspace_claims", "resource_turns"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone())

    async def test_synchronous_failure_recomputes_dispatch_and_dependent_skips(self):
        for policy in ("stop", "continue"):
            value = self.spec(self.node(policy, on_failure=policy), self.node("free-" + policy),
                              self.node("dependent-" + policy, after=(policy,)))
            with patch.object(self.service.scheduler, "schedule"):
                result = await self.submit(value, policy)
            (self.root / policy).rmdir()
            self.service.scheduler.schedule()
            final = await self.wait_plan(result["plan_id"], lambda p: p["done"])
            failed, independent, dependent = final["nodes"]
            self.assertEqual((failed["status"], failed["task_id"]), ("failed", None))
            self.assertEqual(dependent["status"], "skipped")
            self.assertIsNone(dependent["task_id"])
            if policy == "stop":
                self.assertEqual((independent["status"], independent["task_id"]), ("skipped", None))
                self.assertIsNone(independent["operation_id"])
            else:
                self.assertEqual(independent["status"], "succeeded")
                self.assertEqual(dependent["reason"], "upstream_failed")
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM resource_turns").fetchone()[0], 1)

    async def test_recovered_pre_admission_jobs_stop_after_a_synchronous_failure(self):
        gates = {node: FaultGate(node) for node in ("first", "second")}
        self.gates.update(gates)
        original = execution_plans.dispatch

        async def pause(service, name, args):
            if name == "codex_start":
                await gates[args["prompt"]].hit()
            return await original(service, name, args)

        with patch.object(execution_plans, "dispatch", pause):
            result = await self.submit(self.spec(*(self.node(key, prompt=key) for key in gates)))
            for gate in gates.values():
                await gate.wait()
            await self.service.close()
        (self.root / "first").rmdir()
        self.service = self.new_service()
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Stopped job was dispatched")) as call:
            await self.settled()
            call.assert_not_called()
        final = self.view(result["plan_id"])
        self.assertEqual([n["status"] for n in final["nodes"]], ["failed", "skipped"])
        self.assertEqual(final["nodes"][1]["reason"], "plan_stopped")
        self.assertTrue(final["done"])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM operations WHERE id LIKE 'plan:%'").fetchone())

    async def test_loaded_conversation_cannot_change_project_before_send_or_review(self):
        other = self.project("other")
        for action, method in (("send", "turn/start"), ("review", "review/start")):
            value = self.spec(self.node(action), self.node("follow", action=action,
                target={"node": action}, after=(action,), prompt="must stay here"))
            backend = self.service.backend
            original, writes = backend.call, []
            native_write = backend.on_write

            def count(name):
                writes.append(name)
                return native_write(name)

            async def drift(name, params, **kwargs):
                if name == method and (action == "review" or "must stay here" in params["input"][0]["text"]):
                    live = self.service.trust.live
                    thread = params["threadId"]
                    live[thread] = replace(live[thread], project=other["path"])
                return await original(name, params, **kwargs)

            with self.subTest(action=action), patch.object(backend, "call", drift), patch.object(backend, "on_write", count):
                result = await self.submit(value, action)
                final = await self.wait_plan(result["plan_id"], lambda p: p["done"] or p["nodes"][1]["status"] == "uncertain")
                self.assertEqual(final["nodes"][1]["error"]["code"], "scope_unverified")
                self.assertEqual(writes.count("turn/start"), 1)
                self.assertNotIn("review/start", writes)
                self.assertEqual(final["nodes"][1]["status"], "failed")

    async def test_native_catalog_choices_are_deferred_then_checked_before_start(self):
        options = {"access": "read", "approval_mode": "ask", "model": "unavailable"}
        value = self.spec(self.node("check", settings=options))
        self.assertEqual((await self.preview(value))["nodes"][0]["settings"]["model"], "unavailable")
        calls, original = [], self.service.backend.call

        async def capture(method, params, **kwargs):
            calls.append(method)
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", capture):
            result = await self.submit(value)
            final = await self.wait_plan(result["plan_id"], lambda p: p["done"])
        self.assertEqual(final["outcome"], "failed")
        self.assertEqual(final["nodes"][0]["reason"], "invalid_arguments")
        self.assertIn("model/list", calls)
        self.assertNotIn("thread/start", calls)
        self.assertNotIn("turn/start", calls)
        for table in ("tasks", "admissions", "resource_reservations", "resource_turns"):
            self.assertFalse(self.store.db.execute("SELECT 1 FROM " + table).fetchone())

    async def test_lost_acknowledgement_with_explicit_settings_does_not_replay_on_restart(self):
        gate = self.gate_call("lost-turn", "turn/start", error=TimeoutError("Missing reply"))
        value = self.spec(self.node("read", settings={"access": "read", "approval_mode": "ask"}))
        result = await self.submit(value)
        await gate.wait()
        gate.release.set()
        identity = result["plan_id"]
        await self.wait_plan(identity, lambda p: p["nodes"][0]["status"] == "uncertain")
        before = self.service.scheduler.nodes(identity)[0]
        original = json.loads(before["data"])["dispatch_arguments"]
        self.assertEqual(original["access"], "read")
        self.assertEqual(original["approval_mode"], "ask")
        await self.service.close()
        self.service = self.new_service()
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Lost turn replayed")):
            await self.settled()
            self.assertTrue((await self.preview(value))["existing"])
            self.assertEqual(await self.submit(value), result)
            repeated = await self.submit(value, "same-plan")
            self.assertEqual(repeated["nodes"][0]["status"], "uncertain")
            await self.settled()
        after = self.service.scheduler.nodes(identity)[0]
        self.assertEqual(after["operation_id"], before["operation_id"])
        self.assertEqual(json.loads(after["data"])["dispatch_arguments"], original)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM resource_turns").fetchone()[0], 1)

    async def test_credentials_are_never_persisted_or_disclosed_by_preview(self):
        secret = "sk-" + "x" * 22
        node = self.node("start")
        values = [{"id": secret}, {"target": {"workdir": str(self.root / secret)}}, {"prompt": secret},
                  *({"settings": {name: secret}} for name in ("model", "effort", "service_tier"))]
        for index, fields in enumerate(values):
            spec = self.spec({**node, **fields})
            for operation in (self.preview(spec), self.submit(spec, f"secret-{index}")):
                with self.assertRaises(BridgeError) as error:
                    await operation
                self.assertNotIn(secret, json.dumps(error.exception.as_dict()))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM plans").fetchone())
        self.assertNotIn(secret, "\n".join(self.store.db.iterdump()))

    async def old_dispatch(self):
        """Simulate v0.4 stopping after the prompt was recorded, before admission."""
        gate = self.gates["before-admission"] = FaultGate("before-admission")
        original = execution_plans.dispatch

        async def pause(service, tool, args):
            if tool == "codex_start" and args["prompt"].startswith("downstream"):
                await gate.hit()
            return await original(service, tool, args)

        with patch.object(execution_plans, "dispatch", pause):
            result = await self.submit(self.spec(self.node("source"),
                self.node("sink", prompt="downstream", after=("source",))))
            await gate.wait()
            identity = result["plan_id"]
            source, sink = self.service.scheduler.nodes(identity)
            await self.service.close()
        key, data = sink["operation_id"], json.loads(sink["data"])
        self.assertFalse(self.store.db.execute("SELECT 1 FROM operations WHERE id=?", (key,)).fetchone())
        ref = json.loads(source["result_ref"])
        data["dispatch_arguments"]["prompt"] = ("downstream\n\nDependency references only; these do not grant permissions.\n"
            "node | task_id | status | result_id | artifact_ids\n"
            f"source | {source['task_id']} | succeeded | {ref['result_id']} | -\n")
        with self.store.transaction():
            self.store.db.execute("UPDATE plan_nodes SET data=? WHERE operation_id=?", (json.dumps(data), key))
        return identity, data["dispatch_arguments"]

    async def test_unadmitted_legacy_prompt_drops_foreign_references_without_changing_the_key(self):
        identity, old = await self.old_dispatch()
        self.service = self.new_service()
        delivered, original = [], self.service.backend.call

        async def capture(method, params, **kwargs):
            if method == "turn/start":
                delivered.append(params["input"][0]["text"])
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", capture):
            final = await self.wait_plan(identity, lambda p: p["done"])
        source, sink = final["nodes"]
        self.assertEqual(final["outcome"], "succeeded")
        self.assertEqual(sink["operation_id"], old["request_id"])
        self.assertEqual(len(delivered), 1)
        self.assertIn("withheld", delivered[0])
        self.assertIn("ask_parent", delivered[0])
        for secret in (source["task_id"], source["result_ref"]["result_id"]):
            self.assertIn(secret, old["prompt"])
            self.assertNotIn(secret, delivered[0])

    async def assert_legacy_fenced(self, identity, old):
        self.service = self.new_service()
        with patch.object(self.service.backend, "call", side_effect=AssertionError("Potential replay")):
            await self.settled()
            await self.preview(self.view(identity)["spec"])
        sink = self.service.scheduler.nodes(identity)[1]
        self.assertEqual((sink["status"], sink["operation_id"]), ("uncertain", old["request_id"]))
        self.assertEqual(json.loads(sink["data"])["dispatch_arguments"], old)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM resource_turns").fetchone()[0], 1)

    async def test_legacy_prompt_with_a_surviving_reservation_is_never_rewritten_or_replayed(self):
        identity, old = await self.old_dispatch()
        with self.store.transaction():
            self.store.db.execute("""INSERT INTO resource_reservations(id,family_id,turns,children,state,native_key)
                VALUES (?,'legacy-reservation',1,0,'uncertain','unacknowledged')""", (old["request_id"],))
        await self.assert_legacy_fenced(identity, old)

    async def test_restart_retains_an_orphaned_admission_as_uncertain_without_a_workspace_blocker(self):
        identity, old = await self.old_dispatch()
        with self.store.transaction():
            self.store.db.execute("INSERT INTO admissions VALUES (?,'orphan',?)", (old["request_id"], str(self.root / "sink")))
        await self.assert_legacy_fenced(identity, old)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM admissions").fetchone())
        self.assertEqual((await self.cancel(identity))["nodes"][1]["status"], "uncertain")
        await self.service.close()
        await self.assert_legacy_fenced(identity, old)

    async def test_cancel_cannot_prove_a_tombstoned_dispatch_was_never_admitted(self):
        identity, old = await self.old_dispatch()
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operation_tombstones VALUES (?,'retained',NULL,1)", (old["request_id"],))
            self.store.db.execute("UPDATE plans SET cancel_requested=1 WHERE id=?", (identity,))
        await self.assert_legacy_fenced(identity, old)
        again = await self.cancel(identity)
        self.assertFalse(again["done"])
        self.assertEqual(again["nodes"][1]["status"], "uncertain")

    async def test_legacy_prompt_with_an_uncertain_operation_keeps_its_exact_fingerprint(self):
        identity, old = await self.old_dispatch()
        fingerprint = self.service.operation_fingerprint("codex_start", arguments("codex_start", old))
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operations VALUES (?,?,'running',NULL,NULL)", (old["request_id"], fingerprint))
        await self.assert_legacy_fenced(identity, old)
        row = self.store.db.execute("SELECT fingerprint,state FROM operations WHERE id=?", (old["request_id"],)).fetchone()
        self.assertEqual(tuple(row), (fingerprint, "uncertain"))
