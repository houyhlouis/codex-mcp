"""Public resume reconciles the final message of a disconnected turn."""

import asyncio
import json
from unittest.mock import patch

from codex_local_mcp import reconciliation
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_service import ServiceHarness


def message(item_id, text):
    return {"id": item_id, "type": "agentMessage", "text": text}


def other_items(count):
    return [{"id": f"other-{index}", "type": "reasoning", "summary": []} for index in range(count)]


class RecoverySummaryTest(ServiceHarness):
    async def observe(self, task, item):
        await self.service.on_message({"method": "item/completed", "params": {
            "threadId": task["thread_id"], "turnId": task["turn_id"], "item": item}})

    async def disconnected_turn(self, native_items, *, observed=()):
        task = await self.start_task("hold")
        for item in observed:
            await self.observe(task, item)
        await self.service.close()
        path = self.state / "fake-history.json"
        history = json.loads(path.read_text(encoding="utf-8"))
        turn = history[task["thread_id"]]["turns"][-1]
        self.assertEqual(turn["id"], task["turn_id"])
        turn.update(status="completed", items=native_items)
        path.write_text(json.dumps(history), encoding="utf-8")
        self.service = self.new_service()
        return task

    async def resume(self, task, operation_id="resume"):
        return await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": operation_id})

    def assert_summary(self, task, result, item, source):
        self.assertEqual(result["summary"], item["text"])
        provenance = result["projection_sources"]["summary"]
        self.assertEqual(provenance, result["reconciliation"]["projection_sources"]["summary"])
        self.assertEqual(provenance["source"], source)
        self.assertEqual(provenance["turn_id"], task["turn_id"])
        event = self.store.db.execute("SELECT kind,data FROM events WHERE task_id=? AND seq=?",
            (task["id"], provenance["event_seq"])).fetchone()
        self.assertEqual(event["kind"], "item/completed" if source == "journal" else "bridge/recovered_item")
        self.assertEqual(json.loads(event["data"])["item"]["id"], item["id"])
        return provenance

    async def test_missed_final_survives_two_public_resumes_without_duplicate_evidence(self):
        early = message("early", "Progress: I am still inspecting the files.")
        final = message("final", "Final answer: implementation and tests passed.")
        task = await self.disconnected_turn([early, final], observed=[early])
        first = await self.resume(task)
        self.assertEqual(first["turn_status"], "completed")
        source = self.assert_summary(task, first, final, "native_history")
        self.assertNotIn("summary_may_be_stale", first["reconciliation"]["unknown"])
        second = await self.resume(task, "resume-again")
        self.assertEqual(self.assert_summary(task, second, final, "native_history"), source)
        events = self.store.db.execute("SELECT seq FROM events WHERE task_id=? AND kind='bridge/recovered_item'",
            (task["id"],)).fetchall()
        self.assertEqual([row[0] for row in events], [source["event_seq"]])
        rows = self.store.db.execute("SELECT item_id,source_seq FROM recovered_items WHERE task_id=? AND turn_id=?",
            (task["id"], task["turn_id"])).fetchall()
        self.assertEqual([tuple(row) for row in rows], [("final", source["event_seq"])])

    async def test_final_after_the_first_hundred_native_items(self):
        early, final = message("early", "Starting"), message("final", "Finished")
        task = await self.disconnected_turn([early, *other_items(340), final], observed=[early])
        result = await self.resume(task)
        self.assert_summary(task, result, final, "native_history")
        self.assertIn("native_projection_incomplete", result["reconciliation"]["unknown"])
        self.assertNotIn("summary_may_be_stale", result["reconciliation"]["unknown"])

    async def test_final_followed_by_over_a_page_of_non_message_items(self):
        final = message("final", "Finished before trailing tool items")
        task = await self.disconnected_turn([final, *other_items(250)])
        result = await self.resume(task)
        self.assert_summary(task, result, final, "native_history")
        self.assertNotIn("summary_may_be_stale", result["reconciliation"]["unknown"])

    async def test_gap_between_the_bounded_pages_marks_summary_as_provisional(self):
        early, middle = message("early", "Starting"), message("middle", "Missed result")
        others = other_items(350)
        task = await self.disconnected_turn([early, *others[:125], middle, *others[125:]])
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as call:
            result = await self.resume(task)
        pages = [args[1] for args, _ in call.await_args_list if args[0] == "thread/items/list"]
        self.assertEqual([(p["sortDirection"], p["cursor"], p["limit"]) for p in pages],
            [("asc", None, 100), ("desc", None, 100), ("desc", "100", 100)])
        self.assert_summary(task, result, early, "native_history")
        self.assertIn("summary_may_be_stale", result["reconciliation"]["unknown"])

    async def test_foreign_turn_on_an_item_page_is_excluded_and_reported(self):
        current = message("current", "This turn")
        task = await self.disconnected_turn([current])
        original = self.service.backend.call

        async def mixed_page(method, params, **kwargs):
            result = await original(method, params, **kwargs)
            if method == "thread/items/list":
                result["data"].append({"turnId": "foreign-turn", "item": message("foreign", "Another turn")})
            return result

        with patch.object(self.service.backend, "call", mixed_page):
            result = await self.resume(task)
        self.assert_summary(task, result, current, "native_history")
        self.assertIn("summary_may_be_stale", result["reconciliation"]["unknown"])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM recovered_items WHERE item_id='foreign'").fetchone())

    async def test_unreadable_later_page_marks_available_summary_as_provisional(self):
        early, final = message("early", "Starting"), message("final", "Finished")
        task = await self.disconnected_turn([early, *other_items(150), final])
        original = self.service.backend.call
        pages = 0

        async def missing_page(method, params, **kwargs):
            nonlocal pages
            if method == "thread/items/list":
                pages += 1
                if pages > 1:
                    raise BridgeError("Later page unavailable", code="native_rejected")
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", missing_page):
            result = await self.resume(task)
        self.assertEqual(pages, 2)
        self.assert_summary(task, result, early, "native_history")
        unknown = result["reconciliation"]["unknown"]
        self.assertIn("summary_may_be_stale", unknown)
        self.assertIn("native_projection_incomplete", unknown)
        self.assertIn("native_items_unavailable:native_rejected", unknown)

    async def test_interleaved_journal_and_native_messages_use_native_order(self):
        one, two, three, four = [message(str(index), f"Message {index}") for index in range(1, 5)]
        task = await self.disconnected_turn([one, two, three, four], observed=[one, three])
        result = await self.resume(task)
        self.assert_summary(task, result, four, "native_history")

    async def test_completed_journal_text_wins_for_the_last_native_item(self):
        final = message("final", "Complete local answer with details")
        early = message("early", "Older item delivered late")
        task = await self.disconnected_turn([early, message("middle", "Middle"), message("final", "Short answer")],
            observed=[final, early])
        first = await self.resume(task)
        self.assertIn("journal_native_disagreement", first["reconciliation"]["unknown"])
        source = self.assert_summary(task, first, final, "journal")
        # Routine journal traffic can move the original completion outside the window.
        self.fill_journal(task)
        second = await self.resume(task, "resume-again")
        self.assertEqual(self.assert_summary(task, second, final, "journal"), source)
        self.assertIn("journal_window_incomplete", second["reconciliation"]["unknown"])
        self.assertIn("journal_native_disagreement", second["reconciliation"]["unknown"])

    def fill_journal(self, task):
        with self.store.transaction():
            for _ in range(reconciliation.JOURNAL_LIMIT):
                self.store.event(task["id"], "fixture/progress", {"turnId": task["turn_id"]})

    async def test_first_resume_keeps_completed_text_older_than_the_journal_window(self):
        final = message("final", "Complete locally observed answer")
        task = await self.disconnected_turn([message("final", "Short native text")], observed=[final])
        self.fill_journal(task)
        result = await self.resume(task)
        self.assert_summary(task, result, final, "journal")
        self.assertIn("journal_window_incomplete", result["reconciliation"]["unknown"])
        self.assertIn("journal_native_disagreement", result["reconciliation"]["unknown"])
        self.assertNotIn("summary_may_be_stale", result["reconciliation"]["unknown"])

    async def test_no_native_items_preserves_the_journal_summary(self):
        local = message("local", "Progress observed by the bridge")
        task = await self.disconnected_turn([local, message("missed", "Native only")], observed=[local])
        original = self.service.backend.call

        async def unavailable(method, params, **kwargs):
            if method == "thread/items/list":
                raise BridgeError("History unavailable", code="native_rejected")
            return await original(method, params, **kwargs)

        with patch.object(self.service.backend, "call", unavailable):
            result = await self.resume(task)
        self.assert_summary(task, result, local, "journal")
        self.assertIn("summary_may_be_stale", result["reconciliation"]["unknown"])

    async def test_new_turn_wins_while_old_summary_is_being_read(self):
        task = await self.disconnected_turn([message("old", "Old final answer")])
        gate = self.gate_call("old-items", "thread/items/list")
        resuming = asyncio.create_task(self.resume(task))
        try:
            await gate.wait()
            new_turn = {**task, "turn_id": "new-turn"}
            await self.service.on_message({"method": "turn/started", "params": {"threadId": task["thread_id"],
                "turn": {"id": new_turn["turn_id"], "status": "inProgress", "items": []}}})
            await self.observe(new_turn, message("new", "Working on the new turn"))
        finally:
            gate.release.set()
            result = await resuming
        self.assertEqual(result["turn_id"], new_turn["turn_id"])
        self.assertEqual(result["summary"], "Working on the new turn")
        self.assertFalse(result["reconciliation"]["rebuilt"])
        self.assertIn("concurrent_update", result["reconciliation"]["unknown"])
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM recovered_items WHERE task_id=?", (task["id"],)).fetchone())

    async def test_stale_native_command_cannot_replace_retained_completion(self):
        completed = {"id": "cmd", "type": "commandExecution", "command": "fixture", "cwd": str(self.root),
            "status": "completed", "exitCode": 0}
        stale = {**completed, "status": "inProgress", "exitCode": None}
        final = message("final", "Finished")
        task = await self.disconnected_turn([stale, final], observed=[completed])
        self.fill_journal(task)
        result = await self.resume(task)
        self.assertEqual(result["commands"][0]["status"], "completed")
        self.assertEqual(result["commands"][0]["exitCode"], 0)
        self.assertIn("retained_native_disagreement", result["reconciliation"]["unknown"])
        self.assert_summary(task, result, final, "native_history")
