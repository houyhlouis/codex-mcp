"""End-to-end checks for turn-bound Tasks results, without a live model."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.evidence import artifact, canonical
from codex_local_mcp.protocol_tasks import PREFIX, TERMINAL_AGE_SECONDS, ProtocolTasks, read_execution
from codex_local_mcp.retention import Retention
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import BY_NAME, dispatch, encoded_size, validate
from tests.test_service import ServiceHarness


class ExecutionResultHarness(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.tasks = ProtocolTasks(self.service)
        self.start = {"workdir": str(self.root), "prompt": "first answer", "operation_id": "start"}

    async def reopen(self):
        await self.service.close()
        self.store.close()
        self.store = Store(self.state)
        self.service = self.new_service()
        self.tasks = ProtocolTasks(self.service)

    async def create(self, prompt=None, *, task_id=None, key="next"):
        if task_id:
            tool, args = "codex_send", {"task_id": task_id, "prompt": prompt, "operation_id": key}
        else:
            tool, args = "codex_start", dict(self.start)
            if prompt:
                args["prompt"] = prompt
        handle = await self.tasks.create(tool, args)
        self.assertEqual(handle["resultType"], "task")
        return read_execution(self.store, handle["taskId"])

    async def event(self, record, method, **params):
        await self.service.on_message({"method": method, "params": {
            "threadId": record["thread_id"], "turnId": record["turn_id"], **params}})

    async def output(self, record, text):
        await self.event(record, "item/completed", item={"id": "message", "type": "agentMessage",
            "phase": "final_answer", "text": text})

    async def finish(self, record, status="completed", **fields):
        await self.event(record, "turn/completed", turn={"id": record["turn_id"], "status": status, **fields})

    def receipt(self, key):
        return tuple(self.store.db.execute("SELECT state,fingerprint,result FROM operations WHERE id=?", (key,)).fetchone())

    def content(self, record, poll, status="completed"):
        self.assertEqual((poll["status"], poll["taskId"]), ("completed", record["id"]))
        self.assertNotIn("inputRequests", poll)
        response = poll["result"]
        self.assertEqual((response["resultType"], response["isError"]), ("complete", status == "failed"))
        result = response["structuredContent"]
        self.assertEqual(json.loads(response["content"][0]["text"]), result)
        name = "codex_send" if record["tool_name"] == "codex_delegate" else record["tool_name"]
        validate(result, BY_NAME[name]["outputSchema"])
        self.assertEqual(result["ok"], status == "completed")
        self.assertEqual(result["native_execution"], {"task_id": record["bridge_task_id"],
            "thread_id": record["thread_id"], "turn_id": record["turn_id"], "status": status})
        self.assertEqual((result["id"], result["thread_id"], result["turn_id"], result["operation_id"]),
                         (record["bridge_task_id"], record["thread_id"], record["turn_id"], record["operation_id"]))
        self.assertEqual((result["status"], result["turn_status"]), (status, status))
        for field in ("pending_requests", "active_settings", "family_status", "workspace_claims", "turn_start"):
            self.assertNotIn(field, result)
        return result

class ExecutionResultsTest(ExecutionResultHarness):
    async def test_first_poll_after_newer_evidence_failed_followup_and_restart(self):
        gate = self.gate_callback("output", "item/completed")
        first = await self.create()
        await gate.wait()
        task = first["bridge_task_id"]
        receipt = self.receipt("start")
        self.assertEqual(json.loads(receipt[2])["status"], "running")
        active = self.store.evidence.result(task, first["turn_id"])
        self.assertEqual(active["status"], "inProgress")
        gate.release.set()
        await self.until(task, ("completed",))
        pinned = self.store.evidence.result(task, first["turn_id"])
        self.assertGreater(pinned["revision"], active["revision"])
        await self.output(first, "late revision must not replace first answer")
        newer = self.store.evidence.result(task, first["turn_id"])
        self.assertGreater(newer["revision"], pinned["revision"])
        second = await self.create("fail", task_id=task)
        await self.until(task, ("failed",))
        await self.reopen()

        a, b = await self.tasks.get(first["id"]), await self.tasks.get(second["id"])
        one, two = self.content(first, a), self.content(second, b, "failed")
        self.assertEqual(one["summary"], "Fixture summary: first answer")
        self.assertEqual((one["result_id"], one["result_revision"]), (pinned["result_id"], pinned["revision"]))
        self.assertFalse(one["summary_truncated"])
        self.assertNotIn("fail", json.dumps(a))
        self.assertNotIn("late revision", json.dumps(a))
        self.assertNotEqual(two["result_id"], one["result_id"])
        self.assertEqual(two["summary"], "Fixture summary: fail")
        self.assertEqual(two["native_error"], {"message": "Fixture failure"})
        self.assertEqual(two["error"]["code"], "native_rejected")
        self.assertEqual(two["error"]["ids"]["turn_id"], second["turn_id"])
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.receipt("start"), receipt)
        ack = await dispatch(self.service, "codex_start", self.start)
        self.assertEqual((ack["turn_id"], ack["status"], ack["summary"]), (first["turn_id"], "running", ""))
        self.assertEqual((await self.tasks.create("codex_start", self.start))["taskId"], first["id"])
        with self.assertRaises(BridgeError) as conflict:
            await self.tasks.create("codex_start", {**self.start, "prompt": "different"})
        self.assertEqual(conflict.exception.code, "operation_conflict")
        self.service.lifecycle.reverted(task, self.store.task_head(task)["revision"])
        self.assertEqual(await self.tasks.get(first["id"]), a)
        self.assertEqual(await self.tasks.get(second["id"]), b)
        self.assertFalse(self.service.backend.alive)

    async def test_decline_interrupt_and_duplicate_cancel_leave_both_handles_immutable(self):
        first = await self.create("approval")
        task = first["bridge_task_id"]
        await self.until(task, ("waiting",))
        pending = await self.tasks.get(first["id"], form=True)
        key, = pending["inputRequests"]
        await self.tasks.update(first["id"], {key: {"action": "accept", "content": {"decision": "decline"}}}, form=True)
        await self.until(task, ("completed",))
        second = await self.create("hold", task_id=task)
        with patch.object(self.service, "send_interrupt", wraps=self.service.send_interrupt) as interrupt:
            await self.tasks.cancel(first["id"])
            interrupt.assert_not_called()
            await self.tasks.cancel(second["id"])
            await self.until(task, ("interrupted",))
            await self.tasks.cancel(second["id"])
            self.assertEqual(interrupt.await_count, 1)
            self.assertEqual(interrupt.await_args.args[:2], (task, second["turn_id"]))
        a = await self.tasks.get(first["id"], form=True)
        self.assertEqual(self.content(first, a)["summary"], "Fixture summary: approval")
        b = await self.tasks.get(second["id"])
        self.assertEqual(b["status"], "cancelled")
        self.assertFalse({"result", "error", "inputRequests"}.intersection(b))
        await self.reopen()
        self.assertEqual(await self.tasks.get(first["id"]), a)
        self.assertEqual(await self.tasks.get(second["id"]), b)
        self.assertTrue(read_execution(self.store, first["id"])["inputs"][key]["consumed"])
        self.assertFalse(self.service.backend.alive)

    async def test_detached_create_reuses_committed_followup_without_replay(self):
        first = await self.create()
        task = first["bridge_task_id"]
        await self.until(task, ("completed",))
        gate = self.gate_call("accepted", "turn/start")
        caller = asyncio.create_task(self.create("second answer", task_id=task))
        await gate.wait()
        worker = self.service.operation_tasks["next"]
        caller.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await caller
        gate.release.set()
        ack = await worker
        await self.until(task, ("completed",))
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM metadata WHERE key GLOB 'mcp_execution:*'").fetchone()[0], 1)
        await self.reopen()
        other = await self.create("second answer", task_id=task)
        self.assertEqual(other["turn_id"], ack["turn_id"])
        self.assertEqual((await self.create("second answer", task_id=task))["id"], other["id"])
        self.assertEqual(self.content(other, await self.tasks.get(other["id"]))["summary"], "Fixture summary: second answer")
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 2)

    async def test_uncertain_native_ack_does_not_create_or_replay_a_handle(self):
        gate = self.gate_call("lost", "turn/start", error=TimeoutError("dropped native reply"))
        caller = asyncio.create_task(self.create())
        await gate.wait()
        gate.release.set()
        with self.assert_operation_timeout():
            await caller
        self.assertEqual(self.receipt("start")[0], "uncertain")
        task, = self.store.all("tasks")
        await self.until(task["id"], ("completed",))
        await self.reopen()
        with self.assertRaises(BridgeError) as replay:
            await self.create()
        self.assertTrue(replay.exception.uncertain)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM metadata WHERE key GLOB 'mcp_execution:*'").fetchone())
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)

    async def test_followup_overtakes_public_ack_then_original_completion_arrives(self):
        original = self.service.ack_turn

        async def overtaken(task_id, result, **kwargs):
            await original(task_id, result, **kwargs)
            self.service.lifecycle.begin(task_id, "new-turn")
            self.service.lifecycle.project(task_id, "new-turn", {"summary": "later private output"})
            return self.service.get(task_id)

        with patch.object(self.service, "ack_turn", overtaken):
            first = await self.create("hold")
        self.assertEqual(json.loads(self.receipt("start")[2])["turn_id"], "new-turn")
        self.assertNotEqual(first["turn_id"], "new-turn")
        await self.finish(first, items=[{"type": "agentMessage", "id": "native", "text": "original output"}])
        self.assertEqual(self.service.get(first["bridge_task_id"])["summary"], "later private output")
        poll = await self.tasks.get(first["id"])
        self.assertEqual(self.content(first, poll)["summary"], "original output")
        self.assertNotIn("later private output", json.dumps(poll))
        self.assertNotIn("new-turn", json.dumps(poll))

    async def test_escaped_output_native_failure_and_many_artifacts_are_bounded_and_scoped(self):
        record = await self.create("hold")
        task, turn = record["bridge_task_id"], record["turn_id"]
        prefix = "bounded🙂\n"
        message = prefix + ("文🙂\0\r\t\x1f" * 9000) + "secret-tail"
        with self.store.transaction():
            for i in range(40):
                artifact(self.store.db, task, turn, f"version {i}".encode())
            self.service.lifecycle.gap(task, "fixture_gap")
        await self.output(record, message)
        await self.finish(record, "failed", error={"message": "password=hidden " + "☃\0" * 5000, "token": "sensitive"})
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll, "failed")
        self.assertLess(encoded_size(poll), 128 * 1024)
        self.assertTrue(result["summary"].startswith(prefix))
        self.assertTrue(message.startswith(result["summary"]))
        self.assertLessEqual(len(canonical(result["summary"])) - 2, 16 * 1024)
        self.assertLessEqual(len(result["summary"].encode()), 16 * 1024)
        self.assertTrue(result["summary_truncated"])
        self.assertTrue(result["native_error"]["truncated"])
        self.assertLessEqual(len(canonical(result["native_error"])), 4096)
        self.assertFalse(result["evidence_complete"])
        self.assertIn("fixture_gap", result["evidence_gaps"])
        self.assertTrue(result["artifacts_truncated"])
        self.assertEqual((len(result["artifacts"]), result["artifact_count"]), (32, 41))
        self.assertNotIn("hidden", json.dumps(poll))
        self.assertNotIn("secret-tail", json.dumps(poll))
        follow, = result["next_steps"]
        self.assertEqual(follow["tool"], "codex_get")
        pinned = (await dispatch(self.service, follow["tool"], follow["arguments"]))["result"]
        self.assertEqual((pinned["task_id"], pinned["turn_id"], pinned["result_id"]), (task, turn, result["result_id"]))
        for small, full in zip(result["artifacts"], pinned["artifacts"][:32], strict=True):
            self.assertEqual(small, {k: full[k] for k in ("artifact_id", "kind", "sha256", "size_bytes")})
        ref = pinned["agent_claims"][-1]["reported"]
        captured = self.store.evidence.read({"id": task}, ref["artifact_id"], limit=262144)
        self.assertEqual(json.loads(base64.b64decode(captured["data"]))["text"], message)
        await self.reopen()
        self.assertEqual(await self.tasks.get(record["id"]), poll)

    async def test_legacy_large_message_without_preview_reads_only_verified_source(self):
        record = await self.create("hold")
        text = "原始回答" * 6000
        await self.output(record, text)
        await self.finish(record)
        with self.store.transaction():
            snapshot = json.loads(self.store.db.execute("SELECT data FROM turn_results").fetchone()[0])
            self.assertTrue(snapshot.pop("terminal_preview")["summary_truncated"])
            self.store.db.execute("UPDATE turn_results SET data=?,sha256=?",
                                  (json.dumps(snapshot), hashlib.sha256(canonical(snapshot)).hexdigest()))
        await self.reopen()
        self.assertNotIn("terminal_preview", self.store.db.execute("SELECT data FROM turn_results").fetchone()[0])
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertTrue(result["summary_truncated"] and result["summary"])
        self.assertTrue(text.startswith(result["summary"]))
        self.assertLessEqual(len(result["summary"].encode()), 16384)
        self.assertEqual(result["artifact_count"], 1)
        self.assertFalse(result["artifacts_truncated"])
        self.store.db.execute("UPDATE events SET task_id='foreign' WHERE kind='item/completed'")
        with self.assertRaises(BridgeError) as error:
            await self.tasks.get(record["id"])
        self.assertEqual(error.exception.code, "artifact_version_mismatch")

    async def test_preupgrade_failure_without_native_status_or_snapshot_and_explicit_expiry(self):
        record = await self.create("fail")
        task = record["bridge_task_id"]
        await self.until(task, ("failed",))
        await self.tasks.get(record["id"])
        next_turn = await self.create("newer", task_id=task)
        await self.until(task, ("completed",))
        # Simulate a legacy terminal handle for which no separate native ACK,
        # native_status or terminal snapshot was written. Keep its original turn.
        with self.store.transaction():
            self.store.db.execute("DELETE FROM operation_details WHERE id='start'")
            self.store.db.execute("UPDATE metadata SET value=json_remove(value,'$.native_status') WHERE key=?",
                                  (PREFIX + record["id"],))
            self.store.db.execute("DELETE FROM turn_results WHERE turn_id=?", (record["turn_id"],))
        original = read_execution(self.store, record["id"])
        await self.reopen()
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll, "failed")
        self.assertEqual(result["summary"], "Fixture summary: fail")
        self.assertNotIn("newer", json.dumps(poll))
        self.assertEqual(result["native_error"]["message"], "Fixture failure")
        self.assertFalse(result["evidence_complete"])
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        self.assertEqual(read_execution(self.store, record["id"]), original)
        with self.store.transaction():
            self.store.db.execute("DELETE FROM turn_results WHERE turn_id=?", (record["turn_id"],))
            self.store.db.execute("INSERT INTO result_expirations VALUES (?,?,1)", (task, record["turn_id"]))
        with self.assertRaises(BridgeError) as error:
            await self.tasks.get(record["id"])
        self.assertEqual(error.exception.code, "result_expired")
        self.assertEqual(error.exception.ids["turn_id"], record["turn_id"])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results WHERE turn_id=?", (record["turn_id"],)).fetchone())
        self.assertEqual(self.content(next_turn, await self.tasks.get(next_turn["id"]))["summary"], "Fixture summary: newer")
        self.assertFalse(self.service.backend.alive)

    async def test_frozen_v040_pending_handle_finishes_without_rewriting_form_history(self):
        sample = json.loads((Path(__file__).with_name("fixtures") / "audit-v0.4.0" / "persisted.json").read_bytes())
        pending = sample["pending"]
        tables = {row[0] for row in self.store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with self.store.transaction():
            for table, rows in pending.items():
                self.assertIn(table, tables)
                columns = [r["name"] for r in self.store.db.execute(f"PRAGMA table_info({table})")]
                params = ",".join(f":{name}" for name in columns)
                self.store.db.executemany(f"INSERT INTO {table} VALUES ({params})", rows)
        record, review = (json.loads(row["value"]) for row in pending["metadata"])
        task, turn = record["bridge_task_id"], record["turn_id"]
        old = self.receipt(record["operation_id"])
        with patch("codex_local_mcp.protocol_tasks.time.time", return_value=sample["fixture_time"] + 1):
            with self.store.transaction():
                item = {"id": "last", "type": "agentMessage", "text": "answer after upgrade"}
                self.store.event(task, "item/completed", {"threadId": record["thread_id"], "turnId": turn, "item": item})
                self.service.lifecycle.item(task, turn, item)
                self.service.lifecycle.complete(task, turn, "completed")
            poll = await self.tasks.get(record["id"])
            self.assertEqual(self.content(record, poll)["summary"], item["text"])
            self.assertEqual(read_execution(self.store, record["id"])["inputs"], record["inputs"])
            self.assertEqual(read_execution(self.store, review["id"]), review)
            self.assertEqual(self.receipt(record["operation_id"]), old)
            self.assertFalse(self.service.backend.alive)

    async def test_final_output_recovered_from_native_history_precedes_another_turn(self):
        record = await self.create("hold")
        task = record["bridge_task_id"]
        await self.output(record, "provisional")
        await self.service.close()
        path = self.state / "fake-history.json"
        history = json.loads(path.read_text(encoding="utf-8"))
        turn, = history[record["thread_id"]]["turns"]
        self.assertEqual(turn["id"], record["turn_id"])
        turn.update(status="completed", items=[{"id": "final", "type": "agentMessage", "text": "recovered answer"}])
        path.write_text(json.dumps(history), encoding="utf-8")
        self.service = self.new_service()
        self.tasks = ProtocolTasks(self.service)
        resumed = await dispatch(self.service, "codex_resume", {"task_id": task, "operation_id": "resume"})
        self.assertEqual(resumed["summary"], "recovered answer")
        await self.create("latest", task_id=task)
        await self.until(task, ("completed",))
        await self.reopen()
        result = self.content(record, await self.tasks.get(record["id"]))
        self.assertEqual(result["summary"], "recovered answer")
        self.assertFalse(result["evidence_complete"])
        self.assertIn("recovery", result["evidence_gaps"])
        self.assertFalse(self.service.backend.alive)

    async def test_foreign_or_damaged_terminal_identity_cannot_expose_another_answer(self):
        first = await self.create()
        task = first["bridge_task_id"]
        await self.until(task, ("completed",))
        other = await self.create("private next output", task_id=task)
        await self.until(task, ("completed",))
        expected = await self.tasks.get(first["id"])
        for field in ("turn_id", "thread_id", "operation_id"):
            with self.subTest(field=field), self.assertRaises(BridgeError) as failure, self.store.transaction():
                self.store.db.execute("UPDATE metadata SET value=json_set(value,?,?) WHERE key=?",
                    ("$." + field, "foreign" if field == "thread_id" else other[field], PREFIX + first["id"]))
                await self.tasks.get(first["id"])
            self.assertEqual(failure.exception.code, "state_invalid")
        for field in ("task_id", "turn_id", "thread_id", "status", "agent_claims[0].source.thread_id"):
            with self.subTest(field=field), self.assertRaises(BridgeError) as failure, self.store.transaction():
                self.store.db.execute("UPDATE turn_results SET data=json_set(data,?,'foreign') WHERE turn_id=?",
                                      ("$." + field, first["turn_id"]))
                await self.tasks.get(first["id"])
            self.assertEqual(failure.exception.code, "state_invalid")
        self.assertEqual(await self.tasks.get(first["id"]), expected)

    async def test_live_handle_protects_evidence_then_prune_is_atomic_and_reserves_key(self):
        record = await self.create()
        task = record["bridge_task_id"]
        await self.until(task, ("completed",))
        await self.service.reconcile_claims(task, explicit=True)
        self.assertFalse(self.store.claims(task_id=task))
        poll = await self.tasks.get(record["id"])
        original = read_execution(self.store, record["id"])
        receipt = self.receipt("start")
        expiry = original["terminal_at"] + TERMINAL_AGE_SECONDS
        self.assertEqual(poll["ttlMs"], int((original["terminal_at"] - original["created_at"] + 86400) * 1000))
        clock = expiry - 0.001
        retention = Retention(self.store, clock=lambda: clock)
        live = retention.plan(1)
        for table in ("operations", "turn_results", "execution_metadata"):
            self.assertEqual(live["counts"][table], 0)
        self.assertEqual(read_execution(self.store, record["id"], now=clock), original)
        clock = expiry
        with self.assertRaises(BridgeError) as missing:
            read_execution(self.store, record["id"], now=clock)
        self.assertEqual(missing.exception.code, "not_found")
        plan = retention.plan(1)
        for table in ("operations", "turn_results", "execution_metadata"):
            self.assertEqual(plan["counts"][table], 1)
        with self.assertRaisesRegex(RuntimeError, "outer rollback"), self.store.transaction():
            retention.commit(plan["plan_id"])
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM turn_results").fetchone())
            raise RuntimeError("outer rollback")
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        self.assertEqual(self.receipt("start"), receipt)
        retention.commit(plan["plan_id"])
        await self.reopen()
        with self.assertRaises(BridgeError) as missing:
            await self.tasks.get(record["id"])
        self.assertEqual(missing.exception.code, "not_found")
        with self.assertRaises(BridgeError) as expired:
            await self.create()
        self.assertEqual(expired.exception.code, "operation_expired")
        self.assertFalse(self.service.backend.alive)
        tombstone, = self.store.db.execute("SELECT fingerprint FROM operation_tombstones WHERE id='start'")
        self.assertEqual(tombstone[0], receipt[1])
