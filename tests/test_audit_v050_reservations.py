"""Stage 0 reproductions for v0.5.0. Reverse the defect assertions with the Stage 1 fixes."""

import asyncio
import sqlite3
from contextlib import closing

from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.audit_v050_native import AuditNativeHarness


class AuditReservationTest(AuditNativeHarness):
    async def idle_task(self, limit):
        task_id = (await self.start_task())["id"]
        await self.until(task_id, ("completed",))
        await dispatch(self.service, "codex_settings", {"task_id": task_id, "scope": "next",
            "budget": {"max_turns": limit}, "operation_id": "set-limit"})
        self.assert_usage(task_id, 1, 0)
        return task_id

    def assert_usage(self, task_id, turns, reserved):
        usage = self.service.get(task_id)["family_usage"]
        self.assertEqual((usage["turns"], usage["reserved_turns"]), (turns, reserved))

    def reservations(self, task_id):
        return [tuple(row) for row in self.store.db.execute("""
            SELECT id,state,turns,queue_id FROM resource_reservations
            WHERE task_id=? AND turns>0 ORDER BY rowid""", (task_id,))]

    async def follow_up(self, task_id):
        return await dispatch(self.service, "codex_send", {"task_id": task_id,
            "prompt": "fresh work", "operation_id": "fresh"})

    async def assert_follow_up_blocked(self, task_id, limit):
        before = self.outbound("turn/start")
        with self.assertRaises(BridgeError) as blocked:
            await self.follow_up(task_id)
        error = blocked.exception
        self.assertEqual((error.code, error.uncertain), ("budget_exceeded", False))
        self.assertEqual((error.details["what"], error.details["observed"], error.details["limit"]),
                         ("max_turns", limit, limit))
        self.assertEqual(self.outbound("turn/start"), before)

    async def reordered_queue(self, *, explicit):
        task_id = await self.idle_task(3)

        async def queue(action, key, **args):
            return await dispatch(self.service, "codex_queue", {"task_id": task_id,
                "action": action, "operation_id": key, **args})

        a, b = [(await queue("add", key, prompt=key))["queuedSubmission"]["id"] for key in ("A", "B")]
        await queue("reorder", "reorder", ordered_ids=[b, a])
        self.assertEqual([row["id"] for row in (await self.service.queue(task_id))["data"]], [b, a])
        self.assert_usage(task_id, 1, 2)

        # Observe the borrowed slot before the start acknowledgement clears queue_owner.
        gate = self.gate_call("start", "thread/queue/start", before=True)
        start = asyncio.create_task(queue("start", "consume", **({"queued_id": b} if explicit else {})))
        try:
            await gate.wait()
            borrowed, = self.store.db.execute("""SELECT queue_id FROM resource_reservations
                WHERE task_id=? AND queue_owner='consume' AND turns=1""", (task_id,))
        finally:
            gate.release.set()
            started = await asyncio.wait_for(start, 5)

        frame, = self.outbound("thread/queue/start")
        expected = {"threadId": started["thread_id"]}
        if explicit:
            expected["queuedSubmissionId"] = b
        self.assertEqual(frame["params"], expected)
        done = await self.until(task_id, ("completed",))
        self.assertEqual((done["turn_id"], done["summary"]), (started["turn_id"], "Fixture summary: B"))
        self.assertEqual([row["id"] for row in (await self.service.queue(task_id))["data"]], [a])
        self.assert_usage(task_id, 2, 1)
        self.assertTrue((await queue("delete", "delete-A", queued_id=a))["deleted"])
        await dispatch(self.service, "codex_resume", {"task_id": task_id, "operation_id": "resume"})
        self.assertEqual((await self.service.queue(task_id))["data"], [])
        return task_id, a, b, borrowed["queue_id"]

    async def test_r3_reordered_queue_implicit_start(self):
        task_id, a, b, borrowed = await self.reordered_queue(explicit=False)
        # B already ran. Charging A left B reserved even after the queue was emptied.
        self.assertEqual(borrowed, a)
        self.assertEqual(self.reservations(task_id), [("B", "queued", 1, b)])
        self.assert_usage(task_id, 2, 1)
        await self.assert_follow_up_blocked(task_id, 3)

    async def test_r3_reordered_queue_explicit_start(self):
        task_id, _, b, borrowed = await self.reordered_queue(explicit=True)
        self.assertEqual(borrowed, b)
        self.assertEqual(self.reservations(task_id), [])
        self.assert_usage(task_id, 2, 0)
        next_turn = await self.follow_up(task_id)
        done = await self.until(task_id, ("completed",))
        self.assertEqual((done["turn_id"], done["summary"]), (next_turn["turn_id"], "Fixture summary: fresh work"))
        self.assert_usage(task_id, 3, 0)

    async def test_r4_goal_admitted_before_writer_restart(self):
        task_id = await self.idle_task(2)
        args = {"task_id": task_id, "action": "set", "objective": "Check the fixture", "status": "active",
                "user_requested": True, "operation_id": "goal"}

        def goal_operation():
            return self.store.db.execute("SELECT state FROM operations WHERE id='goal'").fetchone()["state"]

        gate = self.gate_call("before-arm", "thread/goal/set", before=True,
                              error=BridgeError("Stopped before goal write", code="state_conflict"))
        enabling = asyncio.create_task(dispatch(self.service, "codex_goal", args))
        with closing(sqlite3.connect(":memory:")) as snapshot:
            try:
                await gate.wait()
                self.assertEqual(self.reservations(task_id), [("goal", "goal_admitted", 1, None)])
                self.assertEqual(goal_operation(), "running")
                self.assertFalse(self.store.db.in_transaction)
                self.store.db.backup(snapshot)
            finally:
                gate.release.set()
                with self.assertRaisesRegex(BridgeError, "Stopped before goal write"):
                    await asyncio.wait_for(enabling, 5)
            self.assertEqual(self.outbound("thread/goal/set"), [])
            # Recover only the committed crash image. Discard all worker cleanup.
            await self.service.close()
            self.store.close()
            with closing(sqlite3.connect(self.state / "state.sqlite3")) as destination:
                snapshot.backup(destination)
        self.store = Store(self.state)
        self.service = self.new_service()
        self.assertEqual(goal_operation(), "uncertain")
        for key in ("resume", "resume-again"):
            await dispatch(self.service, "codex_resume", {"task_id": task_id, "operation_id": key})
            self.assertIsNone((await self.service.goal(task_id))["goal"])
            self.assertEqual(self.reservations(task_id), [("goal", "goal_admitted", 1, None)])
            self.assert_usage(task_id, 1, 1)
        await self.assert_follow_up_blocked(task_id, 2)
        with self.assertRaises(BridgeError) as replay:
            await dispatch(self.service, "codex_goal", args)
        self.assertEqual((replay.exception.code, replay.exception.uncertain), ("operation_uncertain", True))
        self.assertEqual(self.outbound("thread/goal/set"), [])
