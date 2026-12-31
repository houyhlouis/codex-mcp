"""Bounded write-time maintenance of the schema-11 MCP execution namespace."""

import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from codex_local_mcp import protocol_tasks as tasks
from codex_local_mcp.retention import retention_blockers
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from tests.helpers import temp_root


def execution(i, **changes):
    return {"id": f"{i:032x}", "state": "working", "revision": 1, "created_at": 1, "updated_at": 1, "inputs": {},
            "operation_id": f"op{i}", "tool_name": "codex_start", "bridge_task_id": f"task{i}", "thread_id": f"thread{i}",
            "turn_id": f"turn{i}", "generation": 1, "cancel_requested": False, **changes}


class ExecutionMaintenanceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=temp_root())))
        self.store = Store(root / "state")
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.db.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        self.manager = tasks.ProtocolTasks(SimpleNamespace(store=self.store, backend=SimpleNamespace(generation=1)))
        self.args = {"workdir": str(root / "project"), "prompt": "fixture", "operation_id": "new-op"}
        self.ack = {"id": "new-task", "thread_id": "new-thread", "turn_id": "new-turn"}
        self.dispatch = self.enterContext(patch.object(tasks, "dispatch", AsyncMock(return_value=self.ack)))

    def populate(self, records):
        with self.store.transaction():
            self.db.executemany("INSERT INTO metadata VALUES (?,?)",
                ((tasks.PREFIX + record["id"], json.dumps(record)) for record in records))

    def snapshot(self):
        return dict(self.db.execute("SELECT key,value FROM metadata WHERE key GLOB 'mcp_execution:*'"))

    @contextmanager
    def bounded(self, max_decodes):
        sql = []
        self.db.set_trace_callback(lambda query: sql.append(" ".join(query.upper().split())))
        try:
            with patch.object(tasks, "_decode", wraps=tasks._decode) as decoded:
                yield
        finally:
            self.db.set_trace_callback(None)
        self.assertLessEqual(decoded.call_count, max_decodes)
        self.assertLessEqual(len(sql), 16)  # Includes savepoints and capacity refusals.
        self.assertLessEqual(sum(" FROM TURNS " in s or " JOIN TURNS " in s for s in sql), 3)
        self.assertFalse(any(" FROM TURNS WHERE TASK_ID=" in s for s in sql))

    async def test_working_handle_costs_and_capacity(self):
        self.assertEqual(tasks.EXECUTION_LIMIT, 1024)
        for n in (0, 200, 1000, 1024):
            with self.subTest(handles=n):
                self.populate(execution(i) for i in range(n))
                with self.bounded(n + 2):
                    if n:
                        record = tasks.update_execution(self.store, "0" * 32, {"cancel_requested": True}, expected=1)
                    else:
                        record = tasks.update_execution(self.store, "0" * 32, execution(0))
                self.assertEqual((record["revision"], record["cancel_requested"]), (2, True) if n else (1, False))
                if not n:
                    with self.store.transaction():
                        self.db.execute("DELETE FROM metadata WHERE key=?", (tasks.PREFIX + record["id"],))
                with self.bounded(2 * n + 1):
                    result = await self.manager.create("codex_start", self.args)
                self.assertEqual(result["resultType"], "complete" if n == 1024 else "task")
                self.assertEqual(len(self.snapshot()), min(n + 1, 1024))
                with self.store.transaction():
                    self.db.execute("DELETE FROM metadata WHERE key GLOB 'mcp_execution:*'")
        self.assertEqual(self.dispatch.await_count, 4)

    async def test_full_quota_still_terminalizes_all_turns_and_reclaims_at_exact_expiry(self):
        self.populate(execution(i) for i in range(1024))
        with self.bounded(1024):
            groups = retention_blockers(self.db, self.store.directory, now=100)
        self.assertEqual(groups["active_executions"], {"count": 1024, "oldest_age_seconds": 99})
        statuses = ("completed", "failed", "interrupted")
        with self.store.transaction():
            self.db.executemany("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES (?,?,?,?)",
                ((f"task{i}", f"thread{i}", f"turn{i}", statuses[i % 3]) for i in range(1024)))
        with patch.object(tasks.time, "time", return_value=100), self.bounded(2048):
            result = await self.manager.create("codex_start", self.args)
        self.assertEqual(result["resultType"], "complete")
        before = self.snapshot()
        self.assertEqual(len(before), 1024)
        for i in range(1024):
            record = json.loads(before[tasks.PREFIX + f"{i:032x}"])
            self.assertEqual(record, execution(i, revision=2, terminal_at=100, updated_at=100,
                native_status=statuses[i % 3], state="cancelled" if i % 3 == 2 else "completed"))
        expiry = 100 + tasks.TERMINAL_AGE_SECONDS
        with self.bounded(1024):
            retained = retention_blockers(self.db, self.store.directory, now=expiry - .001)
        self.assertEqual(retained["retained_executions"], {"count": 1024, "oldest_age_seconds": 86399})
        with self.bounded(1024):
            expired = retention_blockers(self.db, self.store.directory, now=expiry)
        self.assertEqual(expired["retained_executions"], {"count": 0, "oldest_age_seconds": None})
        self.assertEqual(self.snapshot(), before)
        with patch.object(tasks.time, "time", return_value=expiry - 0.001), self.bounded(2048):
            self.assertEqual((await self.manager.create("codex_start", self.args))["resultType"], "complete")
        self.assertEqual(self.snapshot(), before)
        with patch.object(tasks.time, "time", return_value=expiry), self.bounded(2049):
            created = await self.manager.create("codex_start", self.args)
        self.assertEqual(list(self.snapshot()), [tasks.PREFIX + created["taskId"]])

    async def test_replay_rechecks_all_receipt_fields_after_dispatch(self):
        bound = {"bridge_task_id": self.ack["id"], "turn_id": self.ack["turn_id"],
                 "thread_id": self.ack["thread_id"], "operation_id": self.args["operation_id"]}
        self.populate(execution(i, **{**bound, key: "codex_send" if key == "tool_name" else "different"})
                      for i, key in enumerate([*bound, "tool_name"]))
        same = execution(10, **bound, state="input_required")

        async def concurrent_create(*args):
            self.assertFalse(self.db.in_transaction)
            self.populate([same])
            return self.ack

        self.dispatch.side_effect = concurrent_create
        created = await self.manager.create("codex_start", self.args)
        self.assertEqual((created["taskId"], created["status"]), (same["id"], "working"))
        self.assertNotIn("inputRequests", created)
        self.assertEqual(len(self.snapshot()), 6)
        self.assertEqual(tasks.read_execution(self.store, same["id"]), same)

    def test_terminal_identity_is_exact_and_missing_or_unrecognized_turns_are_ignored(self):
        target = {"bridge_task_id": "task' OR 1=1 --", "thread_id": "thread*", "turn_id": "ターン\0tail"}
        values = [execution(0, **target), execution(1, **target, state="input_required", inputs={"form": {"issued": True}})]
        values.extend(execution(i, **{**target, field: "other"}) for i, field in enumerate(target, start=2))
        values.extend([execution(5), execution(6), execution(7, state="completed", native_status="completed", terminal_at=9)])
        self.populate(values)
        with self.store.transaction():
            self.db.executemany("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES (?,?,?,?)",
                [(*target.values(), "interrupted"), ("task6", "thread6", "turn6", "other"),
                 ("task7", "thread7", "turn7", "interrupted")])
        tasks.update_execution(self.store, "f" * 32, {"state": "working", "inputs": {}}, now=10)
        for i, value in enumerate(values):
            actual = tasks.read_execution(self.store, value["id"], now=10)
            if i < 2:
                self.assertEqual(actual, {**value, "state": "cancelled", "native_status": "interrupted",
                    "revision": 2, "updated_at": 10, "terminal_at": 10})
            else:
                self.assertEqual(actual, value)

    async def test_corruption_fails_before_dispatch_and_never_authorizes_expiry(self):
        record = execution(1, state="completed", terminal_at=1, native_status="completed")
        key = tasks.PREFIX + record["id"]
        missing = dict(record)
        del missing["tool_name"]
        cases = [(tasks.PREFIX + "unknown", json.dumps(record)), (tasks.PREFIX + "f" * 32, json.dumps(record)),
                 (key, "{"), (key, json.dumps(record).encode()), (key, json.dumps(missing)),
                 (key, '{"state":"working",' + json.dumps(record)[1:]),
                 (key, json.dumps(record) + " " * tasks.RECORD_BYTES)]
        for changes in ({"tool_name": "future_tool"}, {"tool_name": []}, {"thread_id": None},
                        {"bridge_task_id": []}, {"turn_id": None}, {"generation": True}, {"operation_id": ""},
                        {"cancel_requested": "false"}, {"inputs": {"x": False}}, {"expires_at": 1},
                        {"tool_name": "codex_review_request", "expires_at": float("nan")}):
            cases.append((key, json.dumps({**record, **changes})))
        for i, (invalid_key, raw) in enumerate(cases):
            with self.subTest(case=i):
                with self.store.transaction():
                    self.db.execute("INSERT INTO metadata VALUES (?,?)", (invalid_key, raw))
                with self.assertRaises(BridgeError) as refused:
                    await self.manager.create("codex_start", self.args)
                self.assertEqual(refused.exception.code, "state_invalid")
                self.assertEqual(tasks.expired_execution_keys(self.store, 100000), {})
                self.assertEqual(self.snapshot(), {invalid_key: raw})
                with self.store.transaction():
                    self.db.execute("DELETE FROM metadata WHERE key=?", (invalid_key,))
        self.dispatch.assert_not_awaited()

    async def test_invalid_native_status_prevents_dispatch_and_offline_deletion(self):
        cases = [("completed", status) for status in (["invalid"], None, False, 1, {}, "unknown", "inProgress", "interrupted")]
        cases.extend([("cancelled", "completed"), ("cancelled", "failed"), ("failed", "failed"),
                      ("working", "completed"), ("input_required", "interrupted")])
        for state, status in cases:
            with self.subTest(state=state, native_status=status):
                record = execution(0, state=state, native_status=status)
                if state in tasks.FINAL:
                    record["terminal_at"] = 100
                self.populate([record])
                before = self.snapshot()
                with patch.object(tasks.time, "time", return_value=101), self.assertRaises(BridgeError) as refused:
                    await self.manager.create("codex_start", self.args)
                self.assertEqual(refused.exception.code, "state_invalid")
                self.dispatch.assert_not_awaited()
                self.assertEqual(tasks.expired_execution_keys(self.store, 90100), {})
                expected = {key: hashlib.sha256(raw.encode()).hexdigest() for key, raw in before.items()}
                with self.store.transaction():
                    self.assertEqual(tasks.delete_expired_execution_keys(self.store, list(expected), 90100, expected=expected), [])
                    self.assertEqual(self.snapshot(), before)
                    self.db.execute("DELETE FROM metadata WHERE key=?", (tasks.PREFIX + record["id"],))

    async def test_overfull_namespace_cannot_hide_a_damaged_row(self):
        self.populate(execution(i) for i in range(1025))
        with self.store.transaction():
            self.db.execute("INSERT INTO metadata VALUES (?,?)", (tasks.PREFIX + "f" * 32, "null"))
        with self.assertRaises(BridgeError) as refused:
            await self.manager.create("codex_start", self.args)
        self.assertEqual(refused.exception.code, "state_invalid")
        self.dispatch.assert_not_awaited()
        self.assertEqual(len(self.snapshot()), 1026)

    async def test_review_expiry_and_expired_input_history_have_different_scopes(self):
        form = execution(0, tool_name="codex_review_request", state="input_required", turn_id=None, expires_at=100)
        working = execution(1, state="input_required", inputs={"old": {"expires_at": 99}})
        self.populate([form, working])
        with self.store.transaction():
            self.db.execute("INSERT INTO metadata VALUES ('mcp_execution_future:keep','unknown')")
        with patch.object(tasks, "EXECUTION_LIMIT", 2):
            with self.assertRaises(BridgeError) as full:
                tasks.update_execution(self.store, "f" * 32, execution(2, id="f" * 32), now=99.999)
            self.assertEqual(full.exception.code, "result_too_large")
            self.assertEqual(tasks.read_execution(self.store, form["id"], now=99.999), form)
            with patch.object(tasks.time, "time", return_value=100), self.assertRaises(BridgeError) as stale:
                await self.manager.review_answer(form["id"], "request", {}, form=True)
            self.assertEqual(stale.exception.code, "stale_request")
            self.dispatch.assert_not_awaited()
            tasks.update_execution(self.store, "f" * 32, execution(2, id="f" * 32), now=100)
        self.assertNotIn(tasks.PREFIX + form["id"], self.snapshot())
        self.assertEqual(tasks.read_execution(self.store, working["id"], now=100), working)
        self.assertEqual(self.db.execute("SELECT value FROM metadata WHERE key='mcp_execution_future:keep'").fetchone()[0], "unknown")

    async def test_large_live_forms_retire_through_direct_poll_and_background_maintenance(self):
        original, retained = [], {}
        clock = 1700000000.125
        for i in (0, 1):
            record = execution(i, state="input_required")
            key = f"{i:032x}"
            keep = {"request_id": f"prior{i}", "request_revision": 1, "generation": 1, "turn_id": record["turn_id"],
                    "proposal_hash": "a" * 64, "consumed": bool(i), "issued": True}
            retained[key] = {key: keep}
            binding = {**keep, "form_hash": "b" * 64, "expires_at": clock + 100, "deny_only": False, "item_id": ""}
            record["inputs"] = {key: binding}
            binding["item_id"] = "x" * (tasks.RECORD_BYTES - len(json.dumps(record)))
            self.assertEqual(len(json.dumps(record)), tasks.RECORD_BYTES)
            original.append(record)
        self.populate(original)
        with self.store.transaction():
            self.db.executemany("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES (?,?,?,?)",
                [(f"task{i}", f"thread{i}", f"turn{i}", "interrupted") for i in (0, 1)])
        self.manager.service.lifecycle = SimpleNamespace(turn=lambda *_: {"thread_id": "thread0", "status": "interrupted"})
        before = self.snapshot()
        with patch.object(tasks.time, "time", return_value=clock):
            with self.assertRaisesRegex(RuntimeError, "abort"), self.store.transaction():
                self.manager.refresh(original[0])
                self.assertEqual(tasks.read_execution(self.store, original[1]["id"])["state"], "cancelled")
                raise RuntimeError("abort")
            self.assertEqual(self.snapshot(), before)
            self.assertEqual((await self.manager.get(original[0]["id"]))["status"], "cancelled")
            for record in original:
                key = record["id"]
                self.assertEqual(tasks.read_execution(self.store, key), {**record, "revision": 2, "updated_at": clock,
                    "state": "cancelled", "native_status": "interrupted", "terminal_at": clock, "inputs": retained[key]})
                with self.assertRaises(BridgeError) as stale:
                    await self.manager.update(key, {key: {"action": "accept", "content": {"decision": "accept"}}}, form=True)
                self.assertEqual(stale.exception.code, "stale_request")
        self.dispatch.assert_not_awaited()
        expiry = clock + tasks.TERMINAL_AGE_SECONDS
        self.assertEqual(tasks.expired_execution_keys(self.store, expiry - 0.001), {})
        self.assertEqual(set(tasks.expired_execution_keys(self.store, expiry)), set(before))
        tasks.update_execution(self.store, "f" * 32, execution(2, id="f" * 32), now=expiry)
        self.assertEqual(list(self.snapshot()), [tasks.PREFIX + "f" * 32])

    def test_unrepresentable_identity_does_not_block_other_completions_expiry_or_new_handles(self):
        large = execution(1, thread_id="")
        remaining = tasks.RECORD_BYTES - len(json.dumps(large, separators=(",", ":")))
        large["thread_id"] = "é" * (remaining // 2) + "x" * (remaining % 2)
        raw = json.dumps(large, ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(len(raw.encode()), tasks.RECORD_BYTES)
        with self.store.transaction():
            self.db.execute("INSERT INTO metadata VALUES (?,?)", (tasks.PREFIX + large["id"], raw))
            self.db.executemany("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES (?,?,?,?)",
                [("task0", "thread0", "turn0", "completed"), ("task1", large["thread_id"], "turn1", "completed")])
        self.populate([execution(0), execution(2, state="completed", terminal_at=1)])
        tasks.update_execution(self.store, "f" * 32, execution(3, id="f" * 32), now=100000)
        self.assertEqual(tasks.read_execution(self.store, "0" * 32, now=100000)["state"], "completed")
        self.assertNotIn(tasks.PREFIX + execution(2)["id"], self.snapshot())
        self.assertEqual(tasks.read_execution(self.store, "f" * 32)["state"], "working")
        self.assertEqual(self.snapshot()[tasks.PREFIX + large["id"]], raw)
        with self.assertRaises(BridgeError) as oversized:
            tasks.update_execution(self.store, large["id"], {"state": "completed", "native_status": "completed"}, expected=1, now=100000)
        self.assertEqual(oversized.exception.code, "result_too_large")
        self.assertEqual(tasks.read_execution(self.store, large["id"]), large)
        self.assertFalse(self.db.in_transaction)

    def test_legacy_terminals_are_immutable_and_outer_transaction_owns_rollback(self):
        records = [execution(0, generation="prior"), execution(1, state="completed", terminal_at=2, native_status="failed")]
        self.populate(records)
        with self.store.transaction():
            self.db.execute("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES ('task0','thread0','turn0','completed')")
        before = self.snapshot()
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.store.transaction():
                tasks.update_execution(self.store, "f" * 32, {"state": "working", "inputs": {}}, now=10)
                self.assertEqual(tasks.read_execution(self.store, records[0]["id"], now=10)["state"], "completed")
                raise RuntimeError("abort")
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(BridgeError) as immutable:
            tasks.update_execution(self.store, records[1]["id"], {"state": "working"}, expected=1, now=10)
        self.assertEqual(immutable.exception.code, "state_conflict")
        self.assertEqual(tasks.read_execution(self.store, records[1]["id"], now=10), records[1])
        with self.assertRaises(BridgeError) as oversized:
            tasks.update_execution(self.store, "f" * 32, {"state": "working", "inputs": {"form": {"id": "é" * 33000}}})
        self.assertEqual(oversized.exception.code, "result_too_large")
        self.assertNotIn(tasks.PREFIX + "f" * 32, self.snapshot())
