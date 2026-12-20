"""A claim release must still describe the task and family at commit time."""

import asyncio
from operator import eq
from unittest import TestCase
from unittest.mock import patch

from codex_local_mcp.reconciliation import ClaimObservation
from tests.helpers import FaultGate
from tests.test_service import ServiceHarness


class ImmutableClaimTest(TestCase):
    def test_observation_classification_and_report_are_independent_of_mutable_inputs(self):
        task = {"id": "task", "thread_id": "thread", "project": "project", "revision": 1}
        native = {"id": "thread", "cwd": "project", "status": {"type": "idle"}}
        queue = [{"id": "entry", "clientUserMessageId": "key", "text": "PRIVATE_MESSAGE"}]
        turn = {"id": "turn", "status": "completed", "items": [{"id": "item"}]}
        revisions = {"queue": 1}
        observation = ClaimObservation.capture(task, 1, 0, revisions, native, native,
                                               {"goal": None}, turn, queue, [])
        revisions["queue"] = 2
        queue[0]["id"] = "replaced"
        native["status"]["type"] = "active"
        turn["items"][0]["id"] = "later"
        decision = observation.classify(eq)
        self.assertEqual((decision.native_status, decision.states["queue"]), ("idle", True))
        self.assertEqual(observation.revisions["queue"], 1)
        self.assertEqual(observation.turn["items"][0]["id"], "item")
        with self.assertRaises(TypeError):
            observation.turn["items"][0]["id"] = "mutation"
        with self.assertRaises(TypeError):
            decision.states["queue"] = False
        report = observation.report(decision)
        report["queue"][0]["id"] = "mutation"
        self.assertEqual(observation.report(decision)["queue"],
                         [{"id": "entry", "clientUserMessageId": "key", "queuedSubmissionId": None}])


class ClaimObservationTest(ServiceHarness):
    async def claimed(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.reconcile_claims(task["id"], explicit=True)
        self.store.claim(task["id"], "uncertain", "uncertain", {"reason": "fixture"})
        return task

    async def test_native_reply_cannot_change_claim_after_classification(self):
        task = await self.claimed()
        turn = await self.service.latest_turn(task["id"])
        prepare = self.service.prepare_release_scan

        async def scan(*args, **kwargs):
            result = await prepare(*args, **kwargs)
            turn["id"] = "changed-after-read"
            return result

        with patch.object(self.service, "latest_turn", return_value=turn), \
             patch.object(self.service, "prepare_release_scan", scan):
            observed = await self.service.reconcile_claims(task["id"])
        self.assertEqual(observed["latest_turn"]["id"], task["turn_id"])
        claim = self.service.claim_snapshot(task["id"], "turn")
        self.assertEqual(claim["data"]["turn_id"], task["turn_id"])

    async def test_new_claim_while_native_read_waits_survives_recovery_and_rolls_back_other_claims(self):
        task = await self.claimed()
        gate = self.gate_call("queue", "thread/queue/list")
        pending = asyncio.create_task(self.service.reconcile_claims(task["id"], explicit=True, recovery=True))
        await gate.wait()
        try:
            self.assertFalse(self.store.db.in_transaction)
            self.assertFalse(self.service.admission_lock.locked())
            self.store.claim(task["id"], "queue", "uncertain", {"reason": "newer"})
            expected = self.store.claims(task_id=task["id"], include_inactive=True)
        finally:
            gate.release.set()
        self.assertIsNone(await asyncio.wait_for(pending, 5))
        self.assertEqual(self.store.claims(task_id=task["id"], include_inactive=True), expected)

    async def test_scan_cannot_release_after_a_family_change(self):
        task = await self.claimed()
        gate = self.gates["process"] = FaultGate("process")
        original = self.service.scan_workspace

        async def scan(project):
            result = await original(project)
            await gate.hit()
            return result

        with patch.object(self.service, "scan_workspace", scan):
            pending = asyncio.create_task(self.service.reconcile_claims(task["id"]))
            await gate.wait()
            try:
                self.assertFalse(self.store.db.in_transaction)
                self.assertFalse(self.service.admission_lock.locked())
                self.service.lifecycle.create({"id": "child", "thread_id": "child-thread", "status": "idle",
                    "parent_task_id": task["id"], "root_task_id": task["id"],
                    "project_id": task["project_id"], "project": task["project"]})
                self.service.begin_turn("child", "child-turn")
                self.service.lifecycle.complete("child", "child-turn", "completed")
                expected = self.store.claims(family_id=task["id"], include_inactive=True)
            finally:
                gate.release.set()
            self.assertIsNone(await asyncio.wait_for(pending, 5))
        self.assertEqual(self.store.claims(family_id=task["id"], include_inactive=True), expected)

    async def test_new_command_during_scan_invalidates_the_read_even_with_an_existing_claim(self):
        task = await self.claimed()
        self.store.claim(task["id"], "background", "uncertain", {"reason": "turn_completion"})
        claims = self.store.claims(task_id=task["id"])
        original = self.service.scan_workspace

        async def scan(project):
            result = await original(project)
            # A second command on an already reserved task need not bump either revision.
            await self.service.on_message({"method": "item/started", "params": {
                "threadId": task["thread_id"], "turnId": task["turn_id"],
                "item": {"id": "new", "type": "commandExecution", "command": "echo test"}}})
            return result

        with patch.object(self.service, "scan_workspace", scan):
            self.assertIsNone(await self.service.reconcile_claims(task["id"]))
        self.assertEqual(self.store.claims(task_id=task["id"]), claims)
        self.assertNotIn(task["id"], self.service.protocol_quarantine)

    async def test_resource_failure_rolls_back_release_and_recovered_projection(self):
        task = await self.claimed()
        self.service.lifecycle.metadata(task["id"], {"verified_generation": None})
        before = self.store.get("tasks", task["id"])
        claims = self.store.claims(task_id=task["id"], include_inactive=True)

        def fail(*args, **kwargs):
            self.assertTrue(self.store.db.in_transaction)
            self.assertFalse(self.store.claims(task_id=task["id"]))
            self.assertEqual(self.store.task_head(task["id"])["verified_generation"], self.service.backend.generation)
            raise RuntimeError("resource failure")

        with patch.object(self.service.resources, "reconcile", fail), self.assertRaisesRegex(RuntimeError, "resource failure"):
            await self.service.reconcile_claims(task["id"], explicit=True, recovery=True)
        self.assertEqual(self.store.get("tasks", task["id"]), before)
        self.assertEqual(self.store.claims(task_id=task["id"], include_inactive=True), claims)
        self.assertNotIn(task["id"], self.service.native_observations)
