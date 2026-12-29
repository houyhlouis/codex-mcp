"""A refused execution can undo only its own provisional settings, claims and budget slot."""

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import FaultGate
from tests.test_backend_backpressure import encoded
from tests.test_delivery_evidence import receipt
from tests.test_service import ServiceHarness


class ControlRollbackTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        started = await self.start_task()
        self.task_id = started["id"]
        await self.until(self.task_id, ("completed",))
        await self.service.reconcile_claims(self.task_id)

    def task(self):
        return self.service.task(self.task_id)

    def slots(self):
        return [dict(row) for row in self.store.db.execute(
            "SELECT * FROM resource_reservations WHERE task_id=? ORDER BY id", (self.task_id,))]

    def usage(self):
        usage = self.service.get(self.task_id)["family_usage"]
        return usage["turns"], usage["reserved_turns"]

    async def add(self, key):
        return await dispatch(self.service, "codex_queue", {"task_id": self.task_id, "operation_id": key,
            "action": "add", "prompt": "hold"})

    @contextmanager
    def fault(self, method, kind, *, gate=None):
        """Expire the real native writer or replace the target's frame with a refusal."""
        backend = self.service.backend
        calls, writes = [], []
        send, write = backend.send, backend.process.stdin.write

        async def intercept(frame, **kwargs):
            if frame.get("method") == method:
                calls.append(frame)
                if gate:
                    await gate.hit()
                if kind == "unsent":
                    kwargs["deadline"] = asyncio.get_running_loop().time()
            return await send(frame, **kwargs)

        def refuse(data):
            frame = json.loads(data)
            if frame.get("method") != method:
                return write(data)
            writes.append(frame)
            error = ({"code": -32602, "message": "queued submission not found"} if kind == "missing"
                     else {"code": -32601 if kind == "optional" else -32000, "message": "Native refusal"})
            backend.process.stdout.feed_data(encoded({"id": frame["id"], "error": error}))

        with patch.object(backend, "send", intercept), patch.object(backend.process.stdin, "write", refuse):
            yield
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(writes), 0 if kind == "unsent" else 1)

    async def check_failure(self, name, method, kind, key, **fields):
        before, slots, usage = self.task(), self.slots(), self.usage()
        errors = []
        with self.fault(method, kind):
            for alias in ("operation_id", "request_id"):
                with self.assertRaises(BridgeError) as failure:
                    await dispatch(self.service, name, {"task_id": self.task_id, alias: key, **fields})
                errors.append(failure.exception.as_dict())
        self.assertEqual(errors[0], errors[1])
        expected = {"unsent": "native_timeout", "refused": "native_rejected", "missing": "invalid_arguments",
                    "optional": OptionalCapabilityUnavailable.code}[kind]
        self.assertEqual((errors[0]["code"], errors[0]["uncertain"], errors[0]["retryable"]),
                         (expected, False, kind == "unsent"))
        self.assertEqual(errors[0]["ids"]["operation_id"], key)
        state, saved, outcome = receipt(self.store, key)
        self.assertEqual((state, outcome), ("done", {"acknowledgement": "rejected", "error_code": expected}))
        self.assertIs(saved["operation_rejected" if kind == "unsent" else "operation_refused"], True)
        self.assertEqual(saved["error_data"], {**errors[0], "ids": {}})
        self.assertNotIn(self.task_id, self.service.inline_reviews)
        self.assertFalse(self.service.intent_inflight)
        self.assertEqual(self.slots(), slots)
        self.assertEqual(self.usage(), usage)
        after = self.task()
        for field in ("thread_id", "session_id", "model", "effort", "status", "turn_id", "turn_status",
                      "turn_start", "queue_reservation", "queued_after_turn_id", "queue_uncertain"):
            self.assertEqual(after.get(field), before.get(field), field)

    async def test_follow_up_restores_both_model_and_effort(self):
        for kind in ("unsent", "refused"):
            for index, options in enumerate(({"effort": "high"}, {"model": "small", "effort": "low"})):
                with self.subTest(kind=kind, options=options):
                    await self.check_failure("codex_send", "turn/start", kind, f"send-{kind}-{index}",
                                             prompt="hold", **options)
                    self.assertFalse(self.store.claims(task_id=self.task_id))
        result = await dispatch(self.service, "codex_send", {"task_id": self.task_id,
            "prompt": "hold", "operation_id": "next"})
        self.assertEqual((result["model"], result["effort"]), ("test-model", "medium"))

    async def test_review_compaction_and_initial_queue_add_restore_provisionals(self):
        for name, method, fields in (("codex_review", "review/start", {}),
                                     ("codex_compact", "thread/compact/start", {}),
                                     ("codex_queue", "thread/queue/add", {"action": "add", "prompt": "hold"})):
            for kind in ("unsent", "refused", "optional"):
                with self.subTest(kind=kind, method=method):
                    await self.check_failure(name, method, kind, name + kind, **fields)
                    self.assertFalse(self.store.claims(task_id=self.task_id))

    async def test_goal_refusals_with_and_without_an_execution_slot(self):
        for kind in ("unsent", "refused"):
            for index, args in enumerate(({"action": "clear"}, {"action": "set", "status": "paused"},
                                          {"action": "set", "objective": "Continue"})):
                with self.subTest(kind=kind, args=args):
                    await self.check_failure("codex_goal", "thread/goal/" + args["action"], kind,
                                             f"goal-{kind}-{index}", user_requested=True, **args)
                    self.assertFalse(self.store.claims(task_id=self.task_id))

    async def test_queue_refusal_while_running_preserves_current_turn(self):
        await dispatch(self.service, "codex_send", {"task_id": self.task_id, "prompt": "hold",
                                                   "operation_id": "running"})
        for kind in ("unsent", "refused"):
            with self.subTest(kind=kind):
                await self.check_failure("codex_queue", "thread/queue/add", kind, "running-" + kind,
                                         action="add", prompt="also hold")
                self.assertEqual(self.task()["status"], "running")
                self.assertEqual(self.service.claim_snapshot(self.task_id, "turn")["state"], "active")

    async def test_timeout_after_thread_creation_rolls_back_only_the_unsent_turn(self):
        project = self.root / "second"
        project.mkdir()
        args = {"workdir": str(project), "operation_id": "created", "prompt": "must not execute"}
        with self.fault("turn/start", "unsent"):
            for _ in range(2):
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, "codex_start", args)
                self.assertEqual((caught.exception.code, caught.exception.uncertain,
                                  caught.exception.retryable), ("native_timeout", True, False))
        state, saved, _ = receipt(self.store, "created")
        self.assertEqual(state, "uncertain")
        self.assertNotIn("operation_rejected", saved)
        created, = [task for task in self.store.all("tasks") if task["project"] == str(project)]
        self.assertTrue(created["thread_id"])
        self.assertIsNone(created.get("turn_start"))
        self.assertIsNone(created.get("turn_id"))
        self.assertFalse(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE id='created'").fetchone())

    async def test_refused_pause_and_clear_do_not_release_an_existing_active_goal(self):
        await dispatch(self.service, "codex_goal", {"task_id": self.task_id, "operation_id": "running-goal",
            "action": "set", "objective": "Keep working", "user_requested": True})
        self.assertEqual(self.usage(), (1, 1))
        for kind in ("unsent", "refused"):
            for index, args in enumerate(({"action": "clear"}, {"action": "set", "status": "paused"})):
                with self.subTest(kind=kind, args=args):
                    await self.check_failure("codex_goal", "thread/goal/" + args["action"], kind,
                                             f"prior-goal-{kind}-{index}", user_requested=True, **args)
                    self.assertEqual(self.service.claim_snapshot(self.task_id, "goal")["state"], "active")

    async def test_rejected_second_submission_or_start_preserves_the_first_slot(self):
        first = (await self.add("first"))["queuedSubmission"]
        for kind in ("unsent", "refused"):
            for index, args in enumerate(({"action": "add", "prompt": "hold"},
                                          {"action": "start", "queued_id": first["id"]}, {"action": "start"})):
                with self.subTest(kind=kind, args=args):
                    await self.check_failure("codex_queue", "thread/queue/" + args["action"], kind,
                                             f"queue-{kind}-{index}", **args)
                    self.assertEqual(self.usage(), (1, 1))
                    self.assertEqual(self.task()["queue_reservation"]["id"], "first")
                    self.assertEqual(self.service.claim_snapshot(self.task_id, "queue")["state"], "active")
        result = await dispatch(self.service, "codex_queue", {"task_id": self.task_id, "action": "start",
            "queued_id": first["id"], "operation_id": "new-start"})
        self.assertEqual(result["status"], "running")
        self.assertEqual(self.usage(), (2, 0))

    async def test_missing_queue_submission_retains_the_explicit_refusal(self):
        await self.add("first")
        for action, args in (("delete", {}), ("update", {"prompt": "hold"})):
            with self.subTest(action=action):
                await self.check_failure("codex_queue", "thread/queue/" + action, "missing",
                                         "missing-" + action, action=action, queued_id="missing", **args)
                self.assertEqual(self.task()["queue_reservation"]["id"], "first")

    async def test_newer_turn_and_settings_survive_a_delayed_prewrite_failure(self):
        gate = self.gates["send"] = FaultGate("send")
        args = {"task_id": self.task_id, "operation_id": "old", "prompt": "hold", "effort": "high"}
        with self.fault("turn/start", "unsent", gate=gate):
            job = asyncio.create_task(dispatch(self.service, "codex_send", args))
            await gate.wait()
            await self.service.on_message({"method": "turn/started", "params": {
                "threadId": self.task()["thread_id"], "turn": {"id": "other", "status": "inProgress"}}})
            self.service.lifecycle.metadata(self.task_id, {"model": "other", "effort": "other"})
            gate.release.set()
            with self.assertRaises(BridgeError):
                await job
        task = self.task()
        self.assertEqual((task["status"], task["turn_id"], task["model"], task["effort"]),
                         ("running", "other", "other", "other"))
        self.assertEqual(self.service.claim_snapshot(self.task_id, "turn")["state"], "active")

    async def test_second_add_with_conflicting_native_acceptance_stays_uncertain(self):
        await self.add("first")
        backend = self.service.backend
        original = backend._reply
        def fail_after_acceptance(message):
            if "queuedSubmission" in message.get("result", {}):
                return original({"id": message["id"], "error": {"code": -32000, "message": "Later error"}})
            return original(message)
        with patch.object(backend, "_reply", fail_after_acceptance):
            with self.assertRaises(BridgeError) as failure:
                await self.add("second")
        self.assertTrue(failure.exception.uncertain)
        self.assertEqual(receipt(self.store, "second")[0], "uncertain")
        with patch.object(backend, "call") as native, self.assertRaises(BridgeError):
            await self.add("second")
        native.assert_not_called()
        self.assertEqual(self.usage(), (1, 2))
        self.assertEqual(self.task()["queue_reservation"]["id"], "first")

    @contextmanager
    def refuse_applied(self, method, code):
        """Deliver a native error in place of an already-applied fake server result."""
        backend = self.service.backend
        original, applied = backend._reply, []
        def replace(message):
            request = backend._requests.get(message["id"])
            if request and request[0] == method and "result" in message:
                applied.append(message["result"])
                return original({"id": message["id"], "error": {"code": code, "message": "After application"}})
            return original(message)
        with patch.object(backend, "_reply", replace):
            yield
        self.assertEqual(len(applied), 1)

    async def test_sent_optional_error_after_second_add_keeps_both_slots(self):
        await self.add("first")
        with self.refuse_applied("thread/queue/add", -32601):
            for _ in range(2):
                with self.assertRaises(OptionalCapabilityUnavailable) as failure:
                    await self.add("second")
                self.assertTrue(failure.exception.uncertain)
        self.assertEqual(receipt(self.store, "second")[0], "uncertain")
        self.assertEqual(self.usage(), (1, 2))
        self.assertEqual(self.task()["queue_reservation"]["id"], "first")
        self.assertEqual(self.service.claim_snapshot(self.task_id, "queue")["state"], "active")
        self.assertEqual(len((await self.service.queue(self.task_id))["data"]), 2)

    async def test_optional_failure_after_a_positive_queue_ack_keeps_the_slot(self):
        error = OptionalCapabilityUnavailable("thread/queue/add", "fixture", {})
        gate = self.gate_call("after-ack", "thread/queue/add", error=error)
        job = asyncio.create_task(self.add("accepted"))
        await gate.wait()
        gate.release.set()
        with self.assertRaises(OptionalCapabilityUnavailable) as caught:
            await job
        self.assertTrue(caught.exception.uncertain)
        self.assertEqual(self.usage(), (1, 1))
        self.assertEqual(self.task()["queue_reservation"]["outcome"], "accepted")
        self.assertEqual(self.service.claim_snapshot(self.task_id, "queue")["state"], "active")

    async def test_changed_goal_with_same_status_is_not_a_refusal(self):
        args = {"task_id": self.task_id, "action": "set", "objective": "Before", "token_budget": 100,
                "status": "paused", "user_requested": True}
        await dispatch(self.service, "codex_goal", {**args, "operation_id": "first-goal"})
        for key, code, change in (("objective", -32000, {"objective": "After"}),
                                  ("budget", -32601, {"token_budget": 200})):
            args.update(change)
            with self.subTest(key=key), self.refuse_applied("thread/goal/set", code):
                for _ in range(2):
                    with self.assertRaises(BridgeError) as error:
                        await dispatch(self.service, "codex_goal", {**args, "operation_id": key})
                    self.assertTrue(error.exception.uncertain)
            self.assertEqual(receipt(self.store, key)[0], "uncertain")
            goal = (await self.service.goal(self.task_id))["goal"]
            self.assertEqual((goal["status"], goal["objective"], goal["tokenBudget"]),
                             ("paused", args["objective"], args["token_budget"]))

    async def test_sent_optional_error_cannot_release_an_active_native_goal(self):
        args = {"task_id": self.task_id, "action": "set", "objective": "Applied",
                "user_requested": True, "operation_id": "active-goal"}
        with self.refuse_applied("thread/goal/set", -32601):
            for _ in range(2):
                with self.assertRaises(OptionalCapabilityUnavailable) as error:
                    await dispatch(self.service, "codex_goal", args)
                self.assertTrue(error.exception.uncertain)
        self.assertEqual(receipt(self.store, "active-goal")[0], "uncertain")
        self.assertEqual((await self.service.goal(self.task_id))["goal"]["status"], "active")
        self.assertEqual(self.service.claim_snapshot(self.task_id, "goal")["state"], "active")
        self.assertEqual(self.usage(), (1, 1))

    async def test_goal_read_is_one_observation_and_a_known_unavailable_mutation_never_rechecks_it(self):
        backend = self.service.backend
        with patch.object(backend, "send", wraps=backend.send) as send:
            await dispatch(self.service, "codex_goal", {"task_id": self.task_id, "action": "get"})
            self.assertEqual([c.args[0]["method"] for c in send.await_args_list], ["thread/goal/get"])
            backend.unavailable_methods.add("thread/goal/set")
            with self.assertRaises(OptionalCapabilityUnavailable) as error:
                await dispatch(self.service, "codex_goal", {"task_id": self.task_id, "action": "set",
                    "objective": "never sent", "operation_id": "unsupported", "user_requested": True})
            self.assertFalse(error.exception.uncertain)
            self.assertEqual(send.await_count, 1)
            self.service.loaded.discard(self.task_id)
            backend.unavailable_methods.add("thread/goal/clear")
            for action in ("set", "clear"):
                with self.assertRaises(OptionalCapabilityUnavailable) as unavailable:
                    await dispatch(self.service, "codex_goal", {"task_id": self.task_id, "action": action,
                        **({"status": "active"} if action == "set" else {}),
                        "operation_id": "unloaded-" + action, "user_requested": True})
                self.assertEqual(unavailable.exception.method, "thread/goal/" + action)
                self.assertFalse(unavailable.exception.uncertain)
                self.assertTrue(receipt(self.store, "unloaded-" + action)[1]["operation_rejected"])
            self.assertNotIn(self.task_id, self.service.loaded)
            self.assertEqual(send.await_count, 1)
        self.assertTrue(receipt(self.store, "unsupported")[1]["operation_rejected"])
        self.assertEqual(self.usage(), (1, 0))

    async def test_close_during_goal_observation_fences_every_goal_write(self):
        for index, fields in enumerate(({"action": "set", "objective": "hold"},
                                        {"action": "set", "status": "paused"}, {"action": "clear"})):
            with self.subTest(fields=fields):
                task = await self.start_task(path=f"goal-{index}", key=f"start-{index}")
                await self.until(task["id"], ("completed",))
                gate = self.gate_call(f"before-change-{index}", "thread/goal/get")
                args = {**fields, "task_id": task["id"], "user_requested": True, "operation_id": f"closed-{index}"}
                backend = self.service.backend
                with patch.object(backend, "send", wraps=backend.send) as send:
                    job = asyncio.create_task(dispatch(self.service, "codex_goal", args))
                    await gate.wait()
                    await self.service.on_message({"method": "thread/closed", "params": {"threadId": task["thread_id"]}})
                    gate.release.set()
                    with self.assertRaises(BridgeError) as failure:
                        await job
                    self.assertFalse(failure.exception.uncertain)
                prefix = [
                    ("config/read", {"includeLayers": False}),
                    ("config/read", {"includeLayers": False, "cwd": task["project"]}),
                    ("configRequirements/read", None),
                    ("model/list", {"cursor": None, "limit": 100}),
                ] if "objective" in fields else []
                self.assertEqual([(c.args[0]["method"], c.args[0]["params"]) for c in send.await_args_list],
                                 [*prefix, ("thread/goal/get", {"threadId": task["thread_id"]})])
                self.assertNotIn(task["id"], self.service.loaded)
                self.assertTrue(receipt(self.store, args["operation_id"])[1]["operation_rejected"])
