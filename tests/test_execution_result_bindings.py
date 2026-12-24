"""Original acknowledgement, delegated guidance and terminal-message retrieval."""

import base64
import hashlib
import json
from unittest.mock import patch

from codex_local_mcp.protocol_tasks import read_execution
from codex_local_mcp.security import BridgeError, redact
from codex_local_mcp.tools import dispatch
from tests.test_execution_results import ExecutionResultHarness


class ExecutionBindingTest(ExecutionResultHarness):
    async def test_preupgrade_public_ack_target_cannot_expose_or_control_a_newer_turn(self):
        original = self.service.ack_turn

        async def overtaken(task_id, result, **kwargs):
            await original(task_id, result, **kwargs)
            self.service.lifecycle.begin(task_id, "new-turn")
            return self.service.get(task_id)

        # Reproduce a v0.4 handle created using the public snapshot after
        # native acknowledgement and a replacement turn raced.
        with (patch.object(self.service, "ack_turn", overtaken),
              patch("codex_local_mcp.protocol_tasks.acknowledged_turn", return_value=None)):
            old = await self.create("hold")
        self.assertEqual(old["turn_id"], "new-turn")
        await self.service.on_message({"id": 419, "method": "item/commandExecution/requestApproval", "params": {
            "threadId": old["thread_id"], "turnId": "new-turn", "itemId": "new-request",
            "command": "printf private", "availableDecisions": ["accept", "decline", "cancel"]}})
        original_details = self.store.db.execute("SELECT data FROM operation_details WHERE id='start'").fetchone()[0]
        self.assertNotEqual(json.loads(original_details)["acknowledged_turn"]["turn_id"], old["turn_id"])
        # The old adapter could also issue a form. Restore the durable proof
        # before polling, answering or cancelling through the new adapter.
        with self.store.transaction():
            self.store.db.execute("UPDATE operation_details SET data=json_remove(data,'$.acknowledged_turn') WHERE id='start'")
            issued = await self.tasks.get(old["id"], form=True)
            key, = issued["inputRequests"]
            self.store.db.execute("UPDATE operation_details SET data=? WHERE id='start'", (original_details,))
        before = read_execution(self.store, old["id"])
        with (patch.object(self.service, "send_interrupt", wraps=self.service.send_interrupt) as interrupt,
              patch.object(self.service.backend, "respond", wraps=self.service.backend.respond) as respond):
            for method, args in (("get", {"form": True}), ("get", {}), ("update", {"form": True, "inputResponses":
                    {key: {"action": "accept", "content": {"decision": "accept"}}}}), ("cancel", {})):
                with self.subTest(method=method), self.assertRaises(BridgeError) as rejected:
                    await self.tasks.handle(method, {"taskId": old["id"], **args})
                self.assertEqual(rejected.exception.code, "state_invalid")
                self.assertNotIn("private", json.dumps(rejected.exception.as_dict()))
            interrupt.assert_not_called()
            respond.assert_not_called()
        self.assertEqual(read_execution(self.store, old["id"]), before)
        self.assertEqual(self.service.get(old["bridge_task_id"])["status"], "waiting")
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM operations WHERE id LIKE 'mcp-cancel-%'").fetchone())

    async def test_missing_ack_uses_the_cached_exact_receipt_but_malformed_ack_is_rejected(self):
        first = await self.create("hold")
        with self.store.transaction():
            self.store.db.execute("UPDATE operation_details SET data=json_set(data,'$.acknowledged_turn',NULL) WHERE id='start'")
        with self.assertRaises(BridgeError) as damaged:
            await self.tasks.cancel(first["id"])
        self.assertEqual(damaged.exception.code, "state_invalid")
        with self.store.transaction():
            self.store.db.execute("DELETE FROM operation_details WHERE id='start'")
        self.assertEqual((await self.tasks.get(first["id"]))["status"], "working")
        await self.tasks.cancel(first["id"])
        await self.until(first["bridge_task_id"], ("interrupted",))
        self.assertEqual((await self.tasks.get(first["id"]))["status"], "cancelled")

    async def check_writer(self, *, form):
        first = await self.create("approval" if form else "hold")
        if form:
            await self.until(first["bridge_task_id"], ("waiting",))
            pending = await self.tasks.get(first["id"], form=True)
            key, = pending["inputRequests"]
        backend = self.service.backend
        send = backend.send

        async def changed(message, **kwargs):
            if message.get("method") == "turn/interrupt" or "result" in message:
                with self.store.transaction():
                    self.store.db.execute("""UPDATE operation_details
                        SET data=json_set(data,'$.acknowledged_turn.turn_id','other') WHERE id='start'""")
            return await send(message, **kwargs)

        with (patch.object(backend, "send", changed),
              patch.object(backend, "on_write", wraps=backend.on_write) as writes,
              self.assertRaises(BridgeError) as mismatch):
            if form:
                await self.tasks.update(first["id"], {key: {"action": "accept", "content": {"decision": "accept"}}}, form=True)
            else:
                await self.tasks.cancel(first["id"])
        self.assertEqual(mismatch.exception.code, "state_invalid")
        writes.assert_not_called()
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
        self.assertEqual(self.service.get(first["bridge_task_id"])["status"], "waiting" if form else "running")

    async def test_cancellation_writer_rechecks_creation_receipt(self):
        await self.check_writer(form=False)

    async def test_form_writer_rechecks_creation_receipt(self):
        await self.check_writer(form=True)

    async def test_delegated_turns_keep_their_own_expiring_guidance(self):
        initial = await self.create()
        task = initial["bridge_task_id"]
        await self.until(task, ("completed",))
        records = []
        for key in ("previous", "selected", "later"):
            created = await self.tasks.create("codex_delegate", {"task_id": task, "prompt": "Inspect",
                "operation_id": key, "contract": {"version": 1, "id": key, "ttl_seconds": 60}})
            records.append(read_execution(self.store, created["taskId"]))
            await self.until(task, ("completed",))
        await self.reopen()
        selected = records[1]
        before = self.receipt("selected")
        result = self.content(selected, await self.tasks.get(selected["id"]))
        self.assertEqual([v["id"] for v in result["delegation_contracts"]], ["selected"])
        self.assertFalse(result["delegation_contract"]["expired"])
        self.assertEqual(result["delegation_contract_summary"]["delivery"]["turn_id"], selected["turn_id"])
        with patch("codex_local_mcp.decisions.time.time", return_value=result["delegation_contract"]["expires_at"]):
            again = self.content(selected, await self.tasks.get(selected["id"]))
        self.assertTrue(again["delegation_contract"]["expired"])
        self.assertTrue(again["delegation_contract_summary"]["expired"])
        self.assertEqual(again["result_id"], result["result_id"])
        self.assertEqual(self.receipt("selected"), before)
        self.assertFalse(self.service.backend.alive)


class TerminalMessageTest(ExecutionResultHarness):
    async def retrieve_text(self, record, poll):
        result = self.content(record, poll)
        self.assertTrue(result["summary_truncated"])
        step, = result["next_steps"]
        self.assertEqual(step["tool"], "codex_get")
        self.assertEqual(step["arguments"], {"task_id": record["bridge_task_id"], "turn_id": record["turn_id"],
                                             "view": "result", "result_id": result["result_id"]})
        pinned = (await dispatch(self.service, step["tool"], step["arguments"]))["result"]
        self.assertEqual(pinned["result_id"], result["result_id"])
        self.assertEqual(pinned["turn_id"], record["turn_id"])
        artifact_id = result["summary_artifact_id"]
        ref, = [r for r in pinned["artifacts"] if r["artifact_id"] == artifact_id]
        data, offset = bytearray(), 0
        while offset is not None:
            page = (await dispatch(self.service, "codex_get", {"task_id": record["bridge_task_id"],
                "view": "artifact", "artifact_id": artifact_id, "offset": offset, "limit": 8192}))["artifact"]
            self.assertEqual((page["artifact_id"], page["turn_id"], page["offset"]), (artifact_id, record["turn_id"], len(data)))
            data.extend(base64.b64decode(page["data"]))
            offset = page["next_offset"]
        self.assertEqual(hashlib.sha256(data).hexdigest(), ref["sha256"])
        self.assertEqual(len(data), ref["size_bytes"])
        return json.loads(data)["text"]

    async def test_completion_only_message_recovered_through_advertised_pages_after_followup_and_restart(self):
        text = "prefix" * 7000 + " password=private-value end-of-answer"
        record = await self.create("hold")
        task = record["bridge_task_id"]
        await self.finish(record, items=[{"type": "agentMessage", "id": "x", "text": text}])
        version = self.store.evidence.result(task, record["turn_id"])
        self.assertEqual(version["agent_claims"][0]["source"]["method"], "turn/completed")
        self.assertEqual(version["counts"]["artifacts"], 1)
        self.assertTrue(version["artifacts"][0]["content_redacted"])
        self.assertIsNone(self.store.db.execute("SELECT content FROM artifacts").fetchone()[0])
        self.service.lifecycle.begin(task, "followup")
        self.service.lifecycle.project(task, "followup", {"summary": "unrelated later output"})
        self.service.lifecycle.complete(task, "followup", "completed")
        await self.reopen()
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertEqual(result["result_id"], version["result_id"])
        self.assertEqual(result["summary_artifact_id"], version["agent_claims"][0]["reported"]["artifact_id"])
        self.assertEqual(await self.retrieve_text(record, poll), redact(text))
        self.assertNotIn("private-value", json.dumps(poll))
        self.assertFalse(self.service.backend.alive)
        expiry = read_execution(self.store, record["id"])["terminal_at"] + 86400
        with patch("codex_local_mcp.protocol_tasks.time.time", return_value=expiry - 0.001):
            self.assertEqual(await self.tasks.get(record["id"]), poll)
        with patch("codex_local_mcp.protocol_tasks.time.time", return_value=expiry), self.assertRaises(BridgeError) as failure:
            await self.tasks.get(record["id"])
        self.assertEqual(failure.exception.code, "not_found")

    async def test_history_only_long_answer_remains_readable_after_another_turn(self):
        text = "答复\n" * 11111 + " access_token=private-token recovered-tail"
        record = await self.create("hold")
        task = record["bridge_task_id"]
        await self.service.close()
        path = self.state / "fake-history.json"
        history = json.loads(path.read_text(encoding="utf-8"))
        turn, = history[record["thread_id"]]["turns"]
        turn.update(status="completed", items=[{"id": "answer", "type": "agentMessage", "text": text}])
        path.write_text(json.dumps(history), encoding="utf-8")
        await self.reopen()
        await dispatch(self.service, "codex_resume", {"task_id": task, "operation_id": "restore"})
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertEqual(await self.retrieve_text(record, poll), redact(text))
        self.assertFalse(result["evidence_complete"])
        self.assertIn("recovery", result["evidence_gaps"])
        self.assertNotIn("private-token", json.dumps(poll))
        await self.create("later", task_id=task)
        await self.until(task, ("completed",))
        await self.reopen()
        self.assertEqual(await self.tasks.get(record["id"]), poll)
        self.assertEqual(await self.retrieve_text(record, poll), redact(text))
        self.assertFalse(self.service.backend.alive)

    async def test_final_message_exceeds_capture_limit_has_an_explicit_gap(self):
        record = await self.create("hold")
        with patch("codex_local_mcp.evidence.ARTIFACT_BYTES", 20480):
            await self.finish(record, items=[{"type": "agentMessage", "id": "x", "text": "A" * 30000}])
        result = self.content(record, await self.tasks.get(record["id"]))
        self.assertTrue(result["summary_truncated"])
        self.assertFalse(result["evidence_complete"])
        self.assertIn("artifact_too_large", result["evidence_gaps"])
        self.assertIn("summary_unavailable", result["evidence_gaps"])
        self.assertNotIn("summary_artifact_id", result)
        self.assertNotIn("next_steps", result)
        self.assertEqual(result["artifacts"], [])

    async def changed_message(self, item_id):
        record = await self.create("hold")
        prefix = "shared prefix " * 1800
        await self.output(record, prefix + "earlier")
        old_id = self.store.db.execute("SELECT id FROM artifacts").fetchone()[0]
        text = prefix + "password=classified final"
        message = {"type": "agentMessage", "text": text}
        if item_id:
            message["id"] = item_id
        await self.finish(record, items=[message])
        await self.reopen()
        poll = await self.tasks.get(record["id"])
        result = self.content(record, poll)
        self.assertNotEqual(result["summary_artifact_id"], old_id)
        self.assertEqual(await self.retrieve_text(record, poll), redact(text))

    async def test_reused_item_id_cannot_substitute_an_earlier_artifact(self):
        await self.changed_message("message")

    async def test_missing_item_id_cannot_substitute_an_earlier_artifact(self):
        await self.changed_message(None)
