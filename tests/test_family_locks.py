"""Operation-key replay and live family serialization are independent."""

import asyncio
from unittest.mock import patch

from codex_local_mcp.security import BridgeError
from tests.helpers import FaultGate
from tests.test_service import ServiceHarness


class FamilyLockTest(ServiceHarness):
    def seed(self, task_id, root=None):
        self.store.save("tasks", {"id": task_id, "root_task_id": root or task_id,
            "thread_id": "thread-" + task_id, "project": str(self.root), "status": "idle"})

    def drained(self):
        self.assertFalse(self.service.family_locks)
        self.assertFalse(self.service.family_locks._users)
        self.assertFalse(self.service.operation_tasks)

    async def test_ten_thousand_completed_and_rejected_operations_drain(self):
        locks = self.service.family_locks
        with self.store.transaction():
            for i in range(10_000):
                if i % 4 < 2:
                    self.seed(str(i))

        async def control():
            if scoped:
                self.assertEqual(list(locks), [str(i)])
                self.assertTrue(locks[str(i)].locked())
            else:
                self.assertFalse(locks)
            if i % 2:
                raise BridgeError("Rejected fixture", code="invalid_arguments")
            return {"ok": True}

        for i in range(10_000):
            scoped = i % 4 < 2
            result = self.service.operation(f"work-{i}", "codex_rename" if scoped else "codex_plans",
                {"task_id": str(i)} if scoped else {}, control)
            if i % 2:
                with self.assertRaises(BridgeError) as refused:
                    await result
                self.assertEqual(refused.exception.code, "invalid_arguments")
            else:
                self.assertEqual(await result, {"ok": True})
            self.assertFalse(locks)
        await asyncio.sleep(0)  # Drain worker completion callbacks.
        self.drained()
        row = self.store.db.execute("""SELECT count(*),sum(json_extract(result,'$.ok')),
            sum(json_extract(result,'$.operation_rejected')) FROM operations WHERE state='done'""").fetchone()
        self.assertEqual(tuple(row), (10_000, 5_000, 5_000))

    async def test_waiter_cancellation_duplicate_call_and_unrelated_family(self):
        self.seed("parent")
        self.seed("child", "parent")
        self.seed("other")
        calls, waiting = [], asyncio.Queue()
        gate = self.gates["holder"] = FaultGate("holder")
        async def operation(key, task):
            async def control():
                calls.append(key)
                if key == "holder":
                    await gate.hit()
                return {"ok": key}
            return await self.service.operation(key, "codex_rename", {"task_id": task}, control)

        holder = asyncio.create_task(operation("holder", "parent"))
        await gate.wait()
        locks = self.service.family_locks
        lock = locks["parent"]
        acquire = lock.acquire
        async def observed():
            waiting.put_nowait(self.service.current_operation.get())
            return await acquire()

        with patch.object(lock, "acquire", observed):
            cancelled = asyncio.create_task(operation("cancel", "child"))
            self.assertEqual(await asyncio.wait_for(waiting.get(), 5), "cancel")
            child = asyncio.create_task(operation("child", "child"))
            self.assertEqual(await asyncio.wait_for(waiting.get(), 5), "child")
            duplicate = asyncio.create_task(operation("child", "child"))
            self.assertEqual(locks._users[lock], 3)
            self.service.operation_tasks["cancel"].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(cancelled, 5)
            self.assertEqual(await asyncio.wait_for(operation("other", "other"), 5), {"ok": "other"})
            self.assertEqual(calls, ["holder", "other"])
            self.assertEqual(locks, {"parent": lock})
            self.assertEqual(locks._users[lock], 2)
            self.assertFalse(duplicate.done())
            gate.release.set()
            self.assertEqual(await asyncio.wait_for(asyncio.gather(holder, child, duplicate), 5),
                             [{"ok": "holder"}, {"ok": "child"}, {"ok": "child"}])
        self.assertEqual(calls, ["holder", "other", "child"])
        self.assertTrue(waiting.empty())
        self.drained()

    async def test_cancel_a_woken_waiter_before_it_owns_the_lock(self):
        locks = self.service.family_locks
        queued = asyncio.Event()
        async def waiter():
            queued.set()
            async with locks.hold("family"):
                self.fail("Cancelled waiter entered the control")
        async with locks.hold("family"):
            lock = locks["family"]
            pending = asyncio.create_task(waiter())
            await asyncio.wait_for(queued.wait(), 5)
        # release() has signalled the waiter but it cannot have resumed yet.
        self.assertFalse(lock.locked())
        self.assertIs(locks["family"], lock)
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.drained()

    async def test_cancelled_holder_cannot_remove_a_replacement(self):
        locks = self.service.family_locks
        gate = self.gates["holder"] = FaultGate("holder")
        async def hold():
            async with locks.hold("family"):
                await gate.hit()
        holder = asyncio.create_task(hold())
        await gate.wait()
        old = locks["family"]
        replacement = locks["family"] = asyncio.Lock()
        holder.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await holder
        self.assertFalse(old.locked())
        self.assertIs(locks["family"], replacement)
        async with locks.hold("family"):
            self.assertTrue(replacement.locked())
        self.drained()
