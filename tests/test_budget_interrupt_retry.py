"""Only a known pre-write failure can be retried for the original budget stop."""

import asyncio
import json
from contextlib import contextmanager
from unittest.mock import PropertyMock, patch

from codex_local_mcp.backend import RpcError
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import BY_NAME, dispatch, validate
from tests import test_resources
from tests.helpers import FaultGate
from tests.test_service import ServiceHarness


def unsent(code="native_timeout"):
    return BridgeError("Fixture failure before native write", code=code, retryable=True, uncertain=False)


class BudgetInterruptRetryTest(ServiceHarness):
    settings = test_resources.ResourceTest.settings
    tokens = test_resources.ResourceTest.tokens
    budgets_idle = test_resources.ResourceTest.budgets_idle

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.delays = []
        self.backoff = FaultGate("budget retry delay")
        self.backoff.release.set()

        async def wait_retry(seconds):
            self.delays.append(seconds)
            await self.backoff.hit()
        self.service.wait_budget_retry = wait_retry

    async def budget_task(self, key="budget-task"):
        task = await self.start_task("hold_command", path=key, key=key)
        await self.settings(task, {"max_tokens": 1}, "limit-" + key)
        await self.budgets_idle()
        return task

    @contextmanager
    def interrupt_faults(self, *errors):
        original = self.service.backend.call
        attempts, received = [], []

        async def call(method, params, **kwargs):
            if method != "turn/interrupt":
                return await original(method, params, **kwargs)
            attempts.append(params)
            if len(attempts) <= len(errors):
                raise errors[len(attempts) - 1]
            reply = await original(method, params, **kwargs)
            received.append(params)
            return reply

        with patch.object(self.service.backend, "call", call):
            yield attempts, received

    def row_state(self, task):
        return self.store.db.execute("""SELECT state FROM resource_interrupts
            WHERE task_id=? AND turn_id=?""", (task["id"], task["turn_id"])).fetchone()[0]

    def assert_outcome(self, task, state, attempts):
        self.assertEqual(self.row_state(task), state)
        stop = self.service.get(task["id"])["budget_stop"]
        report = self.service.get(task["id"], view="reconciliation")["reconciliation"]
        self.assertEqual(stop, report["budget_stop"])
        detail = stop["interrupt"]
        self.assertEqual((detail["task_id"], detail["turn_id"], detail["state"], detail["attempts"]),
            (task["id"], task["turn_id"], state, attempts))
        if state in ("unknown", "failed", "skipped"):
            self.assertIn("budget_interrupt_unverified", report["unknown"])
            self.assertEqual(detail["next_steps"], [
                f"codex_get task_id={task['id']}",
                f"codex_interrupt task_id={task['id']} expected_turn_id={task['turn_id']} with a fresh operation_id",
            ])
            schema = BY_NAME["codex_interrupt"]["inputSchema"]
            args = {"task_id": task["id"], "expected_turn_id": task["turn_id"]}
            with self.assertRaises(BridgeError):
                validate(args, schema)
            validate({**args, "operation_id": "explicit-interrupt"}, schema)

    def transitions(self, task):
        rows = self.store.db.execute("""SELECT json_extract(data,'$.state'),json_extract(data,'$.attempts')
            FROM events WHERE task_id=? AND kind='bridge/budget_interrupt'
            AND json_extract(data,'$.turn_id')=? ORDER BY seq""", (task["id"], task["turn_id"]))
        return [tuple(row) for row in rows]

    async def test_timeout_before_send_retries_without_another_checkpoint(self):
        task = await self.budget_task()
        target = {"threadId": task["thread_id"], "turnId": task["turn_id"]}
        with self.interrupt_faults(unsent()) as (attempts, received):
            await self.tokens(task, 2)
            await self.budgets_idle()
            await self.until(task["id"], ("interrupted",))
        self.assertEqual(attempts, [target, target])
        self.assertEqual(received, [target])
        self.assertEqual(self.delays, [1])
        self.assert_outcome(task, "acknowledged", 2)
        self.assertEqual(self.transitions(task), [("requested", 1), ("unsent", 1), ("requested", 2), ("acknowledged", 2)])

    async def test_uncertain_or_unclassified_failure_never_retries_a_running_turn(self):
        for error in (BridgeError("Write started", code="native_timeout", retryable=True, uncertain=True),
                RpcError({"code": -32600, "message": "Native rejected interrupt"}), OSError("Write failed"),
                TimeoutError("No acknowledgement"), RuntimeError("Unexpected transport failure")):
            with self.subTest(error=type(error).__name__):
                task = await self.budget_task(type(error).__name__)
                with self.interrupt_faults(error) as (attempts, _):
                    for count in (2, 3, 4):
                        await self.tokens(task, count)
                        await self.budgets_idle()
                self.assertEqual(len(attempts), 1)
                self.assertEqual(self.service.get(task["id"])["status"], "running")
                self.assert_outcome(task, "unknown", 1)
                self.assertEqual(self.transitions(task), [("requested", 1), ("unknown", 1)])
                await dispatch(self.service, "codex_interrupt", {"task_id": task["id"],
                    "expected_turn_id": task["turn_id"], "operation_id": "manual-" + type(error).__name__})
                await self.until(task["id"], ("interrupted",))
                await self.service.reconcile_claims(task["id"], explicit=True)
        self.assertEqual(self.delays, [])

    async def test_turn_generation_thread_and_stop_are_fenced_during_backoff(self):
        for change in ("turn", "generation", "thread", "clear"):
            with self.subTest(change=change):
                task = await self.budget_task(change)
                self.backoff.entered.clear()
                self.backoff.release.clear()
                with self.interrupt_faults(unsent("transport_unavailable")) as (attempts, received):
                    await self.tokens(task, 2)
                    await self.backoff.wait()
                    self.assert_outcome(task, "unsent", 1)
                    if change == "turn":
                        self.service.lifecycle.begin(task["id"], "replacement-turn")
                    elif change == "generation":
                        self.service.backend.generation += 1
                    elif change == "thread":
                        self.store.update("tasks", task["id"], {"thread_id": "replacement-thread"})
                    else:
                        await self.settings(task, {}, "clear-during-backoff")
                    self.backoff.release.set()
                    await self.budgets_idle()
                    self.assertEqual((len(attempts), received), (1, []))
                    self.assert_outcome(task, "skipped", 1)
                    if change == "turn":
                        # Only a fresh checkpoint can claim the replacement turn.
                        await self.service.check_budget(task["id"])
                        await self.budgets_idle()
                        self.assertEqual([p["turnId"] for p in received], ["replacement-turn"])

    async def test_turn_change_while_retry_waits_to_write(self):
        task = await self.budget_task()
        gate = self.gate_call("retry-before-write", "turn/interrupt", before=True)
        with self.interrupt_faults(unsent()) as (attempts, received):
            await self.tokens(task, 2)
            await gate.wait()
            self.service.lifecycle.begin(task["id"], "new-before-write")
            gate.release.set()
            await self.budgets_idle()
        self.assertEqual([p["turnId"] for p in attempts], [task["turn_id"]] * 2)
        self.assertEqual(received, [])
        self.assert_outcome(task, "skipped", 2)

    async def test_replacing_the_stop_during_backoff_cannot_revive_the_old_attempt(self):
        task = await self.budget_task()
        self.backoff.release.clear()
        with self.interrupt_faults(unsent()) as (attempts, received):
            await self.tokens(task, 2)
            await self.backoff.wait()
            original = self.service.get(task["id"])["budget_stop"]
            await self.settings(task, {}, "clear-stop")
            await self.settings(task, {"max_tokens": 1}, "reinstate-stop")
            await self.service.check_budget(task["id"])
            self.assertNotEqual(self.service.get(task["id"])["budget_stop"]["stop_id"], original["stop_id"])
            self.backoff.release.set()
            await self.budgets_idle()
        self.assertEqual((len(attempts), received), (1, []))
        self.assert_outcome(task, "skipped", 1)

    async def test_pre_call_disconnection_can_recover_in_the_same_generation(self):
        task = await self.budget_task()
        self.backoff.release.clear()
        with self.interrupt_faults() as (attempts, received):
            with patch.object(type(self.service.backend), "alive", new_callable=PropertyMock, return_value=False):
                await self.tokens(task, 2)
                await self.backoff.wait()
                self.assert_outcome(task, "unsent", 1)
                self.assertEqual(attempts, [])
            self.backoff.release.set()
            await self.budgets_idle()
            await self.until(task["id"], ("interrupted",))
        self.assertEqual(len(received), 1)
        self.assert_outcome(task, "acknowledged", 2)

    async def test_transient_failures_exhaust_retries_once(self):
        task = await self.budget_task()
        with self.interrupt_faults(*(unsent() for _ in range(5))) as (attempts, received):
            for count in (2, 3, 4):
                await self.tokens(task, count)
                await self.budgets_idle()
        self.assertEqual((len(attempts), received), (4, []))
        self.assertEqual(self.delays, [1, 2, 4])
        self.assertEqual(self.service.get(task["id"])["status"], "running")
        self.assert_outcome(task, "failed", 4)
        self.assertEqual(self.transitions(task)[-1], ("failed", 4))

    async def test_concurrent_checkpoints_share_the_retry_sequence(self):
        task = await self.budget_task()
        gate = self.gate_call("retry-in-flight", "turn/interrupt", before=True)
        self.backoff.release.clear()
        with self.interrupt_faults(unsent()) as (attempts, received):
            await self.tokens(task, 2)
            await self.backoff.wait()
            await asyncio.gather(self.service.check_budget(task["id"]), self.service.check_budget(task["id"]))
            self.assertEqual(len(attempts), 1)
            self.backoff.release.set()
            await gate.wait()
            await asyncio.gather(self.service.check_budget(task["id"]), self.service.check_budget(task["id"]))
            gate.release.set()
            await self.budgets_idle()
            await self.until(task["id"], ("interrupted",))
        self.assertEqual((len(attempts), len(received)), (2, 1))
        self.assertEqual(self.transitions(task), [("requested", 1), ("unsent", 1), ("requested", 2), ("acknowledged", 2)])

    async def test_restart_retires_in_flight_retry_and_preserves_attempt_count(self):
        task = await self.budget_task()
        gate = self.gate_call("crash-in-flight", "turn/interrupt", before=True)
        with self.interrupt_faults(unsent()):
            await self.tokens(task, 2)
            await gate.wait()
            self.assert_outcome(task, "requested", 2)
            # Release fixture processes while preserving the database at the crash point.
            with patch.object(self.service.resources, "disconnect"):
                await self.service.close()
        self.store.close()
        self.store = Store(self.state)
        self.assertEqual(self.row_state(task), "requested")
        self.service = self.new_service()
        self.assert_outcome(task, "unknown", 2)
        await self.service.ensure_backend()
        head = self.store.task_head(task["id"])
        self.service.lifecycle.recover(task["id"], {"id": task["turn_id"], "status": "inProgress"},
            active=True, expected_revision=head["revision"])
        self.assertEqual(self.store.task_head(task["id"])["status"], "running")
        with self.interrupt_faults() as (attempts, _):
            await self.tokens(task, 3)
            await self.budgets_idle()
        self.assertEqual(attempts, [])
        self.assertEqual(self.transitions(task)[-1], ("unknown", 2))

    async def test_disconnect_retires_a_definitely_unsent_retry(self):
        task = await self.budget_task()
        self.backoff.release.clear()
        with self.interrupt_faults(unsent()) as (attempts, received):
            await self.tokens(task, 2)
            await self.backoff.wait()
            self.service.resources.disconnect()
            self.backoff.release.set()
            await self.tokens(task, 3)
            await self.budgets_idle()
        self.assertEqual((len(attempts), received), (1, []))
        self.assert_outcome(task, "skipped", 1)

    async def test_acknowledged_child_does_not_hide_an_uncertain_parent(self):
        root = await self.start_task("native_children")
        child, _ = await test_resources.ResourceTest.child_request(self, root)
        await self.settings(root, {"max_tokens": 1})
        await self.budgets_idle()
        with self.interrupt_faults(TimeoutError("Parent acknowledgement lost")):
            await self.tokens(root, 2)
            await self.tokens(child, 2)
            await self.budgets_idle()
        self.assertEqual(self.row_state(child), "acknowledged")
        self.assert_outcome(root, "unknown", 1)

    async def test_existing_v024_unknown_interrupt_is_visible_without_replay(self):
        task = await self.budget_task()
        with self.store.transaction():
            stop = self.service.resources.stop(task["id"], ("max_tokens", 2, 1))
            del stop["interrupt"]
            del stop["stop_id"]
            self.store.db.execute("UPDATE resource_families SET stop=? WHERE family_id=?", (json.dumps(stop), task["id"]))
            self.store.db.execute("INSERT INTO resource_interrupts VALUES (?,?,?,'unknown')",
                (task["id"], task["id"], task["turn_id"]))
        with self.interrupt_faults() as (attempts, _):
            await self.tokens(task, 3)
            await self.budgets_idle()
        self.assertEqual(attempts, [])
        self.assert_outcome(task, "unknown", 1)
