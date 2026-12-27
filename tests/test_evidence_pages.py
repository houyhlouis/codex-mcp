"""Immutable entry pages, historical rebuilds and transactional invalidation."""

import hashlib
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp.evidence import CATEGORIES, canonical, put
from codex_local_mcp.evidence_pages import PAGE_BYTES
from codex_local_mcp.execution_results import terminal_projection
from codex_local_mcp.operation_context import Delivery, OperationContext
from codex_local_mcp.protocol_tasks import PREFIX, TERMINAL_AGE_SECONDS, ProtocolTasks, read_execution
from codex_local_mcp.results import result_size
from codex_local_mcp.retention import Retention, backup
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from scripts.benchmark_evidence import active_history, capture, retain_handles
from tests.helpers import temp_root
from tests.test_service import ServiceHarness


class EvidenceHandleScaleTest(ServiceHarness):
    async def test_terminal_poll_uses_only_the_one_bound_handle_at_capacity(self):
        original = capture(self)
        history = active_history(self)
        execution = retain_handles(self.store, with_history=True)
        db = self.store.db
        self.assertEqual(db.execute("SELECT COUNT(*) FROM metadata WHERE key GLOB 'mcp_execution:*'").fetchone()[0], 1024)
        protocol = ProtocolTasks(self.service)
        statements, steps = [], []
        db.set_trace_callback(statements.append)
        db.set_progress_handler(lambda: steps.append(1), 1)
        try:
            poll = await protocol.get(execution)
        finally:
            db.set_trace_callback(None)
            db.set_progress_handler(None, 0)
        result = poll["result"]["structuredContent"]
        self.assertEqual((result["result_id"], result["turn_id"]), (original, "turn-001"))
        self.assertEqual(result["summary"], "")
        self.assertLessEqual(len(statements), 16)
        self.assertLess(len(steps), 500)
        steps.clear()
        db.set_progress_handler(lambda: steps.append(1), 1)
        try:
            poll = await protocol.get(f"{1:032x}")
        finally:
            db.set_progress_handler(None, 0)
        result = poll["result"]["structuredContent"]
        self.assertEqual((result["result_id"], result["result_revision"]), (history, 1025))
        self.assertEqual(result["summary"], "progress 1023")
        self.assertLess(len(steps), 500)
        self.assertFalse(self.service.backend.alive)


class EvidencePagesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=temp_root())
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.state = self.base / "state"
        project = self.base / "project"
        project.mkdir()
        self.store = Store(self.state)
        self.db = self.store.db
        self.addCleanup(lambda: self.store.close())
        self.config = SimpleNamespace(state_dir=self.state)
        self.owner = {"task_id": "task", "thread_id": "thread", "turn_id": "turn"}
        with self.store.transaction():
            self.store.save("tasks", {"id": "task", "project": str(project), "thread_id": "thread",
                "turn_id": "turn", "status": "completed", "evidence_complete": True, "created_at": 1, "updated_at": 1})
            self.db.execute("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES ('task','thread','turn','completed')")
            for i in range(100):
                self.put("observed_commands", i, {"id": f"cmd-{i}", "output": '🙂中文"\n{[]},' * 26})
            for i in range(3):
                self.put("agent_claims", i, {"text": f"claim-{i}"})
            self.put("reported_changes", 100, {"changes": [{"path": "a"}, {"path": "b"}]})
            for i in range(40):
                ref = {"artifact_id": f"ref-{i}", "kind": "captured", "sha256": "a" * 64, "size_bytes": i}
                put(self.db, "task", "turn", "artifacts", i, i, {**ref, "source": self.owner})

    def put(self, key, i, value):
        put(self.db, "task", "turn", key, i, i, {"source": {**self.owner, "event_seq": i}, "reported": value})

    def capture(self):
        with self.store.transaction():
            return self.store.evidence.capture("task", "turn")

    def pinned(self, result, offset=0, limit=1):
        return self.store.evidence.result("task", None, result_id=result["result_id"], offset=offset, limit=limit)

    def reopen(self):
        self.store.close()
        self.store = Store(self.state)
        self.db = self.store.db

    def test_sparse_pages_after_reopen_never_materialize_sql_data_or_decode_the_revision(self):
        original = self.capture()
        self.assertEqual(json.loads(self.db.execute("SELECT data FROM turn_results").fetchone()[0]),
                         {k: v for k, v in original.items() if k not in ("revision", "result_id", "sha256")})
        self.reopen()
        calls = []
        loads = json.loads

        def measure(raw, *args, **kwargs):
            calls.append(len(raw.encode()) if isinstance(raw, str) else len(raw))
            return loads(raw, *args, **kwargs)

        def authorize(action, table, column, *unused):
            if action == sqlite3.SQLITE_READ and (table, column) == ("turn_results", "data"):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(authorize)
        steps = []
        self.db.set_progress_handler(lambda: steps.append(1), 1)
        with patch.object(json, "loads", measure), patch.object(self.store.evidence.pages, "_build",
                side_effect=AssertionError("unexpected rebuild")):
            self.assertEqual(self.pinned(original, 3)["observed_commands"], original["observed_commands"][:1])
            steps.clear()
            self.assertEqual(self.pinned(original, 102)["observed_commands"], original["observed_commands"][-1:])
            self.assertLess(len(steps), 250)
            terminal = terminal_projection(self.store, {"bridge_task_id": "task", "thread_id": "thread",
                                           "turn_id": "turn", "tool_name": "codex_start"})
            self.assertEqual((terminal["result_id"], terminal["summary"]), (original["result_id"], "claim-2"))
            self.assertEqual((terminal["artifact_count"], len(terminal["artifacts"])), (40, 32))
        self.db.set_progress_handler(None, 0)
        self.db.set_authorizer(None)
        self.assertLessEqual(max(calls), PAGE_BYTES + 2)
        self.assertEqual(self.db.total_changes, 0)

    def test_category_boundaries_and_offsets_preserve_complete_order_and_late_revisions(self):
        original = self.capture()
        with self.store.transaction():
            self.put("observed_commands", 2, {"id": "late replacement"})
            self.put("agent_claims", 4, {"text": "follow-up"})
        later = self.capture()
        self.assertGreater(later["revision"], original["revision"])
        self.reopen()
        expected = [(k, v) for k in CATEGORIES for v in original[k]]
        for offset, limit in ((0, 1), (2, 38), (38, 64), (101, 48), (139, 1), (0, 200), (148, 200), (1 << 80, 1)):
            with self.subTest(offset=offset):
                page = self.pinned(original, offset, limit)
                self.assertEqual([(k, v) for k in CATEGORIES for v in page[k]], expected[offset:offset + limit])
                self.assertEqual(page["counts"], {k: len(original[k]) for k in CATEGORIES})
                self.assertEqual(page["next_offset"], offset + limit if offset + limit < len(expected) else None)
                self.assertEqual({k: page[k] for k in original if k not in CATEGORIES},
                                 {k: original[k] for k in original if k not in CATEGORIES})
        for task, turn in (("foreign", None), ("task", "foreign")):
            with self.assertRaises(BridgeError) as error:
                self.store.evidence.result(task, turn, result_id=original["result_id"])
            self.assertEqual(error.exception.code, "not_found")

    def test_terminal_pointer_rebuilds_in_order_and_invalidates_the_covered_prefix(self):
        with self.store.transaction():
            self.db.execute("UPDATE turns SET status='inProgress'")
            for i in range(4):
                self.put("agent_claims", 3, {"text": f"busy {i}"})
                self.capture()
            self.db.execute("UPDATE turns SET status='completed'")
            self.put("agent_claims", 3, {"text": "original"})
            pinned = self.capture()
            self.put("agent_claims", 3, {"text": "later answer"})
            self.capture()
        self.reopen()
        record = {"bridge_task_id": "task", "thread_id": "thread", "turn_id": "turn", "tool_name": "codex_start"}
        with patch.object(self.store.evidence.pages, "read", wraps=self.store.evidence.pages.read) as read:
            expected = terminal_projection(self.store, record)
            self.assertEqual((expected["summary"], expected["result_id"]), ("original", pinned["result_id"]))
            self.assertEqual(read.call_count, 1)
            for statement in ("UPDATE evidence_offsets SET digest=x'01' WHERE category='terminal'",
                              "DELETE FROM evidence_offsets WHERE category='terminal'"):
                with self.store.transaction():
                    self.db.execute(statement)
                self.assertEqual(terminal_projection(self.store, record), expected)
                read.reset_mock()
                self.assertEqual(terminal_projection(self.store, record), expected)
                self.assertEqual(read.call_count, 1)
        with self.assertRaises(BridgeError) as damaged, self.store.transaction():
            self.db.execute("UPDATE turn_results SET data=json_set(data,'$.status','failed') WHERE revision=2")
            self.assertFalse(self.db.execute("SELECT 1 FROM evidence_offsets WHERE category='terminal'").fetchone())
            terminal_projection(self.store, record)
        self.assertEqual(damaged.exception.code, "state_invalid")
        self.assertEqual(terminal_projection(self.store, record), expected)

    def test_missing_damaged_or_displaced_range_rebuilds_only_the_authoritative_revision(self):
        original = self.capture()
        expected = self.pinned(original, 3)
        self.put("observed_commands", 0, {"id": "private new command"})
        self.capture()
        for sql in (
                "UPDATE evidence_offsets SET digest=zeroblob(32) WHERE ordinal=0",
                "UPDATE evidence_offsets SET metadata=x'03' WHERE category=''",
                "UPDATE evidence_offsets SET position=position+1 WHERE category='observed_commands'",
                "UPDATE evidence_offsets SET position='malformed' WHERE category='observed_commands'",
                "DELETE FROM evidence_offsets WHERE category='observed_commands' AND ordinal=0",
                "DROP TRIGGER evidence_before_update", "DROP TABLE evidence_offsets"):
            with self.subTest(sql=sql), self.store.transaction():
                self.db.execute(sql)
                with patch.object(self.store.evidence.pages, "_build", wraps=self.store.evidence.pages._build) as build:
                    self.assertEqual(self.pinned(original, 3), expected)
                    self.assertEqual(self.pinned(original, 3), expected)
                    self.assertEqual(build.call_count, 1)
                    self.assertEqual(build.call_args.args[0]["id"], original["result_id"])

    def test_bad_revision_never_exposes_a_newer_answer_and_rollback_restores_offsets(self):
        original = self.capture()
        self.put("agent_claims", 4, {"text": "different later answer"})
        self.capture()
        for field in ("thread_id", "turn_id", "agent_claims[0].source.task_id", "observed_commands[99].reported.id"):
            with self.subTest(field=field), self.assertRaises(BridgeError) as error, self.store.transaction():
                self.db.execute("UPDATE turn_results SET data=json_set(data,?,'foreign') WHERE revision=1", ("$." + field,))
                self.assertFalse(self.db.execute("SELECT 1 FROM evidence_offsets WHERE result_id=?", (original["result_id"],)).fetchone())
                terminal_projection(self.store, {"bridge_task_id": "task", "thread_id": "thread", "turn_id": "turn",
                                                  "tool_name": "codex_start"})
            self.assertEqual(error.exception.code, "state_invalid")
            self.assertTrue(self.db.execute("SELECT 1 FROM evidence_offsets WHERE result_id=?", (original["result_id"],)).fetchone())
        with self.store.transaction():
            self.db.execute("""INSERT OR REPLACE INTO turn_results SELECT 'another',task_id,turn_id,revision,
                created_at,sha256,data FROM turn_results WHERE revision=1""")
        self.assertFalse(self.db.execute("SELECT 1 FROM evidence_offsets WHERE result_id=?", (original["result_id"],)).fetchone())
        with self.assertRaises(BridgeError) as error:
            self.pinned(original)
        self.assertEqual(error.exception.code, "not_found")

    def test_historical_unicode_backup_restores_exact_source_without_maintenance_writes(self):
        value = {**self.owner, "format_version": 1, "status": "completed", "evidence_completeness": {"complete": True, "gaps": []},
                 **{k: [] for k in CATEGORIES}}
        value["agent_claims"] = [{"reported": {"text": '"中文🙂, [] \\'} , "source": self.owner}] * 300
        value["reported_changes"] = [{"reported": {"diff": "later"}}]
        raw = json.dumps(value, ensure_ascii=False, indent=2)
        digest = hashlib.sha256(canonical(value)).hexdigest()
        with self.store.transaction():
            self.db.execute("INSERT INTO turn_results VALUES ('historic','task','turn',1,1,?,?)", (digest, raw))
        self.reopen()
        self.assertIsNone(self.store.backup_path)
        self.assertEqual(self.db.total_changes, 0)
        untouched = Path(backup(self.config)["backup"])
        with closing(sqlite3.connect(untouched.as_uri() + "?mode=ro", uri=True)) as old:
            self.assertEqual(Store._inspect(old), (11, False))
            self.assertFalse(old.execute("SELECT 1 FROM sqlite_master WHERE name='evidence_offsets'").fetchone())
        pinned = {"result_id": "historic"}
        first = self.pinned(pinned, 299, 2)
        self.assertEqual(first["agent_claims"], value["agent_claims"][-1:])
        self.assertEqual(first["reported_changes"], value["reported_changes"])
        self.assertEqual(first["sha256"], digest)
        self.assertEqual(self.db.execute("SELECT data FROM turn_results").fetchone()[0], raw)
        for name, saved in (("old", untouched), ("new", Path(backup(self.config)["backup"]))):
            target = self.base / name
            target.mkdir(mode=0o700)
            saved.replace(target / "state.sqlite3")
            with closing(Store(target)) as restored:
                self.assertEqual(restored.evidence.result("task", "turn", offset=299, limit=2, result_id="historic"), first)
                self.assertEqual(restored.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_cache_writes_do_not_make_rejections_uncertain_or_mask_control_effects(self):
        original = self.capture()
        for effect, expected in ((False, Delivery.REJECTED), (True, Delivery.PARTIAL)):
            self.db.execute("DELETE FROM evidence_offsets")
            self.db.commit()
            context = OperationContext("control", phase="control")
            self.store.on_write = lambda *, committed: context.record_local_write() if committed else None
            with self.store.transaction():
                self.pinned(original)
                if effect:
                    self.db.execute("UPDATE tasks SET revision=revision+1 WHERE id='task'")
            self.assertEqual(context.finish(BridgeError("refused")), expected)

    def test_schema_rollback_and_colliding_objects_are_safe(self):
        with self.assertRaises(RuntimeError), self.store.transaction():
            self.capture()
            version = self.db.execute("PRAGMA schema_version").fetchone()[0]
            raise RuntimeError
        self.assertFalse(self.db.execute("SELECT 1 FROM turn_results").fetchone())
        with self.store.transaction():
            self.db.execute("CREATE TABLE evidence_offsets (user_data TEXT)")
            self.db.execute("INSERT INTO evidence_offsets VALUES ('preserve')")
            for i in range(3):
                self.db.execute(f"CREATE TABLE unrelated_{i} (id INTEGER)")
        self.assertEqual(self.db.execute("PRAGMA schema_version").fetchone()[0], version)
        with self.assertRaises(BridgeError) as error:
            self.capture()
        self.assertEqual(error.exception.code, "state_invalid")
        self.assertEqual(self.db.execute("SELECT * FROM evidence_offsets").fetchone()[0], "preserve")

    def test_prune_handles_and_cache_atomically_on_the_retention_boundary(self):
        original = self.capture()
        now = time.time()
        handle = {"id": "a" * 32, "state": "completed", "native_status": "completed", "operation_id": "op",
                  "tool_name": "codex_start", "bridge_task_id": "task", "thread_id": "thread", "turn_id": "turn",
                  "inputs": {}, "generation": 1, "cancel_requested": False, "revision": 1, "terminal_at": now,
                  "created_at": now - 10, "updated_at": now}
        with self.store.transaction():
            self.db.execute("INSERT INTO metadata VALUES (?,?)", (PREFIX + handle["id"], json.dumps(handle)))
        expires = now + TERMINAL_AGE_SECONDS
        self.assertEqual(read_execution(self.store, handle["id"], now=expires - 0.01), handle)
        live = Retention(self.store, clock=lambda: expires - 0.01).plan(1)
        self.assertEqual(live["counts"]["turn_results"], 0)
        retention = Retention(self.store, clock=lambda: expires)
        plan = retention.plan(1)
        self.assertEqual(plan["counts"]["turn_results"], 1)
        with self.assertRaises(RuntimeError), self.store.transaction():
            retention.commit(plan["plan_id"])
            self.assertFalse(self.db.execute("SELECT 1 FROM evidence_offsets").fetchone())
            raise RuntimeError
        self.assertEqual(self.pinned(original)["result_id"], original["result_id"])
        self.assertTrue(self.db.execute("SELECT 1 FROM evidence_offsets").fetchone())
        retention.commit(plan["plan_id"])
        self.reopen()
        self.assertFalse(self.db.execute("SELECT 1 FROM evidence_offsets").fetchone())
        with self.assertRaises(BridgeError) as missing:
            self.pinned(original)
        self.assertEqual(missing.exception.code, "not_found")
        with self.assertRaises(BridgeError) as expired:
            self.store.evidence.result("task", "turn")
        self.assertEqual(expired.exception.code, "result_expired")

    def test_oversized_entry_and_largest_fitting_prefix(self):
        for i in range(100):
            self.put("observed_commands", i, {"id": i, "output": "x" * 14000})
        original = self.capture()
        page = self.pinned(original, 3, 100)
        count = len(page["observed_commands"])
        self.assertTrue(1 < count < 100)
        self.assertEqual(page["next_offset"], count + 3)
        self.assertLessEqual(result_size({"result": page}), 2 * 1024 * 1024)
        extra = {**page, "observed_commands": original["observed_commands"][:count + 1], "next_offset": count + 4}
        self.assertGreater(result_size({"result": extra}), 2 * 1024 * 1024)
        self.put("observed_commands", 0, {"output": "y" * 1100000})
        with self.assertRaises(BridgeError) as error:
            self.pinned(self.capture(), 3)
        self.assertEqual(error.exception.code, "result_too_large")
