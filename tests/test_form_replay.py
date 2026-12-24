"""Legacy receipts and id-less form frames must not redistribute private prompts."""

import json
from unittest.mock import patch

from codex_local_mcp.backend import NativeCompatibilityError
from codex_local_mcp.tools import dispatch
from tests.test_execution_results import ExecutionResultHarness


EXTERNAL = "mcpServer/elicitation/request"
QUESTION = "item/tool/requestUserInput"
MARKER = "synthetic-only-legacy-field"


def external(scope):
    return {**scope, "mode": "form", "serverName": "fixture", "message": MARKER,
            "requestedSchema": {"type": "object", "properties": {"choice": {"type": "string", "title": "Your bankPin"}}}}


def question(scope):
    return {**scope, "isBlocking": True, "itemId": "apiKey=" + MARKER, "questions": [
        {"id": "colour", "header": "Choice", "question": MARKER, "isSecret": True}]}


class FormReplayTest(ExecutionResultHarness):
    async def test_keyed_start_replays_safe_pending_summaries_without_rewriting_or_executing(self):
        ack = self.service.ack_turn

        async def waiting(task_id, result, **kwargs):
            task = await ack(task_id, result, **kwargs)
            scope = {"threadId": task["thread_id"], "turnId": task["turn_id"]}
            await self.service.on_message({"id": 601, "method": EXTERNAL, "params": external(scope)})
            return self.service.get(task_id)

        args = {**self.start, "prompt": "hold"}
        with patch.object(self.service, "ack_turn", waiting):
            first = await dispatch(self.service, "codex_start", args)
        self.assertNotIn(MARKER, str(first))
        self.assertEqual(await dispatch(self.service, "codex_start", args), first)
        scope = {"threadId": first["thread_id"], "turnId": first["turn_id"]}
        old = json.loads(self.receipt("start")[2])
        request, = old["pending_requests"]
        # Pre-0.5 snapshots embedded raw params in small entries, or only an
        # unchecked preview in larger ones. Plan acknowledgements nest them.
        request.update(params=external(scope), preview=MARKER, content_redacted=False, redaction_count=0, review_warning=None)
        ordinary = {"kind": "elicitation", "id": "ordinary", "preview": "public",
            "params": {"mode": "form", "requestedSchema": {"type": "object", "properties": {"colour": {"type": "string"}}}}}
        redacted = {"kind": "file_approval", "id": "patch", "preview": "[REDACTED]", "content_redacted": True}
        old["nodes"] = [{"pending_requests": [
            {"kind": "user_input", "id": "native", "params": question(scope), "preview": MARKER},
            {"kind": "elicitation", "id": "big", "details_truncated": True, "preview": MARKER},
            ordinary, redacted, None]}]
        old["nested"] = {"pending_requests": {"by_id": {"one": request}}}
        old["unchanged"] = {"kind": "user_input", "preview": "not a pending request"}
        raw = json.dumps(old, indent=1)
        with self.store.transaction():
            self.store.db.execute("UPDATE operations SET result=? WHERE id='start'", (raw,))
        before = self.receipt("start")
        await self.reopen()
        self.assertEqual(self.receipt("start"), before)
        changes = self.store.db.total_changes
        with patch.object(self.service, "start", side_effect=AssertionError("must not re-execute")):
            replay = await dispatch(self.service, "codex_start", args)
        self.assertNotIn(MARKER, json.dumps(replay))
        self.assertEqual(replay["operation_id"], "start")
        for key in ("id", "thread_id", "turn_id", "status", "summary", "event_cursor"):
            self.assertEqual(replay[key], first[key])
        shown, = replay["pending_requests"]
        self.assertEqual((shown["id"], shown["params"]), (request["id"], scope))
        self.assertIn("native Codex", shown["review_warning"])
        self.assertEqual(replay["nested"]["pending_requests"]["by_id"]["one"], shown)
        native, big, *others = replay["nodes"][0]["pending_requests"]
        self.assertEqual(native["params"], {**scope, "isBlocking": True})
        self.assertEqual(big["preview"], "")
        self.assertEqual(others, [ordinary, redacted, None])
        self.assertEqual(replay["unchanged"], old["unchanged"])
        self.assertEqual(self.receipt("start"), before)
        self.assertEqual(self.receipt("start")[2].encode(), raw.encode())
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertFalse(self.service.backend.alive)

    async def test_missing_callback_id_reports_protocol_failure_without_journaling_prompt(self):
        record = await self.create("hold")
        scope = {"threadId": record["thread_id"], "turnId": record["turn_id"]}
        after = self.store.highwater()
        with patch.object(self.service.backend, "respond", side_effect=AssertionError("no callback id")):
            for method, params in ((QUESTION, question(scope)), (EXTERNAL, external(scope))):
                await self.service.on_message({"method": method, "params": params})
            with self.assertRaises(NativeCompatibilityError) as unowned:
                await self.service.on_message({"method": EXTERNAL, "params": external({"threadId": "missing"})})
        self.assertNotIn(MARKER, str(unowned.exception))
        errors = [e for e in self.store.events(after, 100)["events"] if e["kind"] == "bridge/protocol_error"]
        self.assertEqual([e["data"]["method"] for e in errors], [QUESTION, EXTERNAL, EXTERNAL])
        self.assertTrue(all(e["data"]["code"] == "native_protocol_incompatible" for e in errors))
        self.assertFalse(self.store.all("requests"))
        self.assertNotIn(MARKER, str(list(self.store.db.iterdump())))

    async def test_reading_legacy_native_form_events_keeps_sequence_and_stored_payload(self):
        record = await self.create("hold")
        scope = {"threadId": record["thread_id"], "turnId": record["turn_id"]}
        after = self.store.highwater()
        ids = [self.store.event(record["bridge_task_id"], method, params)
               for method, params in ((QUESTION, question(scope)), (EXTERNAL, external(scope)))]
        changes = self.store.db.total_changes
        page = self.store.events(after, 2)
        self.assertNotIn(MARKER, str(page))
        self.assertEqual([event["seq"] for event in page["events"]], ids)
        self.assertEqual(page["cursor"], ids[-1])
        self.assertEqual(self.store.db.total_changes, changes)
        for seq in ids:
            self.assertIn(MARKER, self.store.db.execute("SELECT data FROM events WHERE seq=?", (seq,)).fetchone()[0])
