"""Artifact pages preserve byte identity, ownership and source integrity."""

import base64
import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import evidence
from codex_local_mcp.artifact_cache import ArtifactCache
from codex_local_mcp.retention import Retention
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from tests.helpers import temp_root


class ArtifactPagingTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=temp_root())
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name).resolve()
        self.store = Store(self.project / "state")
        self.addCleanup(self.store.close)
        self.db = self.store.db
        self.reader = self.store.evidence
        self.task = {"id": "owner", "project": str(self.project)}

    def artifact(self, data, kind="captured"):
        options = {}
        if kind == "journal":
            params = {"turnId": "turn", "item": {"type": "agentMessage", "text": data.decode()}}
            seq = self.db.execute("INSERT INTO events(task_id,kind,at,data) VALUES (?,'item/completed',1,?)",
                                  (self.task["id"], json.dumps(params))).lastrowid
            options = {"source_seq": seq, "locator": {"format": 1, "method": "item/completed",
                                                      "path": ["text"], "encoding": "utf-8"}}
        elif kind == "live_file":
            (self.project / "sample.bin").write_bytes(data)
            options = {"path": "sample.bin", "live": True, "file_version": hashlib.sha256(data).hexdigest()}
        return evidence.artifact(self.db, self.task["id"], "turn", data, **options)

    def read(self, ref, offset=0, **kwargs):
        return self.reader.read(self.task, ref["artifact_id"], offset, **kwargs)

    def check_page(self, ref, data, offset, limit=None):
        page = self.read(ref, offset, **({"limit": limit} if limit is not None else {}))
        end = min(len(data), offset + (limit or evidence.READ_BYTES))
        expected = {k: ref[k] for k in ("artifact_id", "task_id", "turn_id", "kind", "sha256", "size_bytes",
                                         "content_redacted", "redaction_count")}
        self.assertEqual(page, {**expected, "encoding": "base64", "offset": offset,
                                "data": base64.b64encode(data[offset:end]).decode("ascii"),
                                "next_offset": end if end < len(data) else None})
        return page

    def check_reassembly(self, ref, data, limit=None):
        assembled = bytearray()
        offset = 0
        while offset is not None:
            page = self.check_page(ref, data, offset, limit)
            assembled.extend(base64.b64decode(page["data"], validate=True))
            offset = page["next_offset"]
        self.assertEqual(assembled, data)
        self.assertEqual(ref["sha256"], hashlib.sha256(assembled).hexdigest())

    def read_error(self, ref, code, message, offset=0, **kwargs):
        with self.assertRaises(BridgeError) as raised:
            self.read(ref, offset, **kwargs)
        self.assertEqual((raised.exception.code, str(raised.exception)), (code, message))
        return raised.exception.ids

    def test_reassembly_page_boundaries_and_random_access_for_each_source(self):
        for kind in ("captured", "journal", "live_file"):
            pattern = "é.abcdef".encode() if kind == "journal" else bytes(range(256))
            for size in (0, 1, evidence.READ_BYTES, 2 * evidence.READ_BYTES, 2 * evidence.READ_BYTES + 7):
                with self.subTest(kind=kind, size=size):
                    # An ASCII tail keeps a cut through the pattern valid for a journal string.
                    data = pattern * (size // len(pattern)) + b"x" * (size % len(pattern))
                    with self.store.transaction():
                        ref = self.artifact(data, kind)
                    self.check_reassembly(ref, data)
                    self.check_reassembly(ref, data, evidence.READ_BYTES - 3)
                    for offset in (size, size // 2, 0, size // 2):
                        self.check_page(ref, data, offset, 11)
                    self.read_error(ref, "invalid_arguments", "Artifact offset is beyond its bytes", size + 1)

    def test_maximum_artifacts_reassemble_at_maximum_page_size(self):
        # The 32 MiB live case deliberately reads the file for each of its 128 pages.
        for kind in ("captured", "journal", "live_file"):
            with self.subTest(kind=kind):
                pattern = b"abc." if kind == "journal" else bytes(range(256))
                data = pattern * (evidence.ARTIFACT_BYTES // len(pattern))
                with self.store.transaction():
                    ref = self.artifact(data, kind)
                self.check_reassembly(ref, data, evidence.MAX_READ_BYTES)

    def test_invalid_offset_and_limit(self):
        ref = self.artifact(b"x")
        for offset in (-1, True, 0.5):
            self.read_error(ref, "invalid_arguments", "Artifact offset must be a nonnegative integer", offset)
        for limit in (0, evidence.MAX_READ_BYTES + 1):
            self.read_error(ref, "invalid_arguments", "Artifact limit must be between 1 and 262144 bytes", limit=limit)

    def test_default_paging_hashes_at_most_three_times_the_captured_size(self):
        for mib in (4, 8, 16):
            with self.subTest(mib=mib):
                size = mib * 1024 ** 2
                ref = self.artifact(b"x" * size)
                hashed = pages = 0
                sha256 = hashlib.sha256

                def counted(data=b""):
                    nonlocal hashed
                    hashed += len(data)
                    return sha256(data)

                offset = 0
                with patch.object(evidence.hashlib, "sha256", counted):
                    while offset is not None:
                        offset = self.read(ref, offset)["next_offset"]
                        pages += 1
                self.assertEqual(pages, size // evidence.READ_BYTES)
                self.assertGreaterEqual(hashed, size)
                self.assertLessEqual(hashed, 3 * size)

    def test_captured_corruption_before_first_page_and_between_pages(self):
        data = b"x" * (3 * evidence.READ_BYTES)
        ref = self.artifact(data)
        key = ref["artifact_id"]
        changed = data[:-1] + b"!"
        message = "Captured artifact failed its integrity check"
        self.db.execute("UPDATE artifacts SET content=? WHERE id=?", (changed, key))
        # The first verification catches damage outside the requested page.
        self.assertEqual(self.read_error(ref, "artifact_version_mismatch", message), {"artifact_id": key})
        self.db.execute("UPDATE artifacts SET content=? WHERE id=?", (data, key))
        self.check_page(ref, data, 0)
        self.db.execute("UPDATE artifacts SET content=? WHERE id=?", (changed, key))
        # Even the affected page serves the already verified bytes until eviction or restart.
        self.check_page(ref, data, len(data) - 1)
        self.reader = evidence.Evidence(self.store)
        self.read_error(ref, "artifact_version_mismatch", message, len(data) - 1)
        self.db.execute("UPDATE artifacts SET content=? WHERE id=?", (data[:-1], key))
        self.read_error(ref, "artifact_version_mismatch", message, len(data))

    def test_changed_live_file_fails_even_when_next_page_and_redacted_bytes_match(self):
        raw = b"password=first\n" + b"x" * evidence.READ_BYTES
        path = self.project / "proof.txt"
        path.write_bytes(raw)
        safe, count = evidence.file_bytes(raw)
        ref = evidence.artifact(self.db, self.task["id"], "turn", safe, path=path.name, live=True,
                                file_version=hashlib.sha256(raw).hexdigest(), redaction_count=count)
        offset = self.check_page(ref, safe, 0)["next_offset"]
        path.write_bytes(raw.replace(b"first", b"other"))
        ids = self.read_error(ref, "artifact_version_mismatch", "Live file no longer matches the captured artifact version", offset)
        self.assertEqual(ids, {"artifact_id": ref["artifact_id"]})

    def test_journal_rebuilds_and_redacts_once_per_stable_source(self):
        raw = "password=example\n" + "xy" * evidence.READ_BYTES
        safe = b"[REDACTED]\n" + b"xy" * evidence.READ_BYTES
        with self.store.transaction():
            seq = self.db.execute("INSERT INTO events(task_id,kind,at,data) VALUES (?,'item/completed',1,?)",
                                  (self.task["id"], json.dumps({"turnId": "turn", "item": {
                                      "type": "agentMessage", "text": raw}}))).lastrowid
            ref = evidence.artifact(self.db, self.task["id"], "turn", safe, source_seq=seq, redaction_count=1,
                                    locator={"format": 1, "method": "item/completed", "path": ["text"], "encoding": "utf-8"})
        with patch.object(self.reader, "journal_bytes", wraps=self.reader.journal_bytes) as rebuild:
            self.check_reassembly(ref, safe, 4093)
            self.store.event(None, "bridge/test", {"unrelated": True})
            self.check_page(ref, safe, 0)
            self.assertEqual(rebuild.call_count, 1)

    def test_journal_payload_snapshot_and_changed_or_missing_source_identity(self):
        data = b"a" * (evidence.READ_BYTES + 19)
        with self.store.transaction():
            ref = self.artifact(data, "journal")
        seq = self.db.execute("SELECT source_seq FROM artifacts WHERE id=?", (ref["artifact_id"],)).fetchone()[0]
        original = self.db.execute("SELECT data FROM events WHERE seq=?", (seq,)).fetchone()[0]
        ids = {"artifact_id": ref["artifact_id"], "event_seq": seq}
        message = "Journal artifact source no longer matches its captured version"
        with closing(sqlite3.connect(self.store.directory / "state.sqlite3")) as other:
            self.check_page(ref, data, 0)
            with other:
                other.execute("UPDATE events SET data=? WHERE seq=?", (original.replace("aaaa", "bbbb"), seq))
            self.check_page(ref, data, evidence.READ_BYTES)
            with other:
                other.execute("UPDATE events SET at=2 WHERE seq=?", (seq,))
            self.assertEqual(self.read_error(ref, "artifact_version_mismatch", message, evidence.READ_BYTES), ids)
            with other:
                other.execute("UPDATE events SET data=? WHERE seq=?", (original, seq))
            self.check_page(ref, data, 0)
            with other:
                other.execute("UPDATE events SET task_id='other' WHERE seq=?", (seq,))
            self.assertEqual(self.read_error(ref, "artifact_version_mismatch", message), ids)
            with other:
                other.execute("UPDATE events SET task_id=? WHERE seq=?", (self.task["id"], seq))
            self.check_page(ref, data, 0)
            with other:
                other.execute("DELETE FROM events WHERE seq=?", (seq,))
            self.assertEqual(self.read_error(ref, "artifact_version_mismatch", "Journal artifact source event is no longer available"), ids)

    def test_lru_byte_and_entry_bounds_and_oversized_values(self):
        for max_bytes, max_entries, size in ((81920, 12, 32768), (65536, 2, 17)):
            with self.subTest(max_bytes=max_bytes, max_entries=max_entries):
                cache = self.reader._cache = ArtifactCache(max_bytes, max_entries)
                refs = [self.artifact(bytes([i]) * size) for i in range(3)]
                for i in (0, 1, 0, 2):
                    self.check_page(refs[i], bytes([i]) * size, 0)
                    self.assertLessEqual(cache._bytes, max_bytes)
                    self.assertLessEqual(len(cache._entries), max_entries)
                self.assertEqual(len(cache._entries), 2)
                # A warm hit made 0 most recently used. Only 1 was evicted.
                self.db.execute("UPDATE artifacts SET content=zeroblob(?) WHERE id IN (?,?)",
                                (size + 1, refs[0]["artifact_id"], refs[1]["artifact_id"]))
                self.check_page(refs[0], bytes(size), 0)
                self.read_error(refs[1], "artifact_version_mismatch", "Captured artifact failed its integrity check")
                oversized = self.artifact(b"x" * (max_bytes + 1))
                self.check_page(oversized, b"x" * (max_bytes + 1), 0)
                self.db.execute("UPDATE artifacts SET content=x'' WHERE id=?", (oversized["artifact_id"],))
                self.read_error(oversized, "artifact_version_mismatch", "Captured artifact failed its integrity check")

    def test_changed_descriptor_or_locator_requires_fresh_verification(self):
        data = b"verified"
        ref = self.artifact(data)
        self.check_page(ref, data, 0)
        key = ref["artifact_id"]
        self.db.execute("UPDATE artifacts SET sha256=? WHERE id=?", ("0" * 64, key))
        self.read_error(ref, "artifact_version_mismatch", "Captured artifact failed its integrity check")
        self.db.execute("UPDATE artifacts SET sha256=?,size_bytes=0 WHERE id=?", (ref["sha256"], key))
        self.read_error(ref, "artifact_version_mismatch", "Captured artifact failed its integrity check")

        ref = self.artifact(data, "journal")
        self.check_page(ref, data, 0)
        key = ref["artifact_id"]
        seq, locator = self.db.execute("SELECT source_seq,source_locator FROM artifacts WHERE id=?", (key,)).fetchone()
        replacement = self.db.execute("INSERT INTO events(task_id,kind,at,data) VALUES (?,'item/completed',1,'{}')",
                                      (self.task["id"],)).lastrowid
        self.db.execute("UPDATE artifacts SET source_seq=? WHERE id=?", (replacement, key))
        self.read_error(ref, "artifact_version_mismatch", "Journal artifact source no longer matches its captured version")
        different = {**json.loads(locator), "path": ["type"]}
        self.db.execute("UPDATE artifacts SET source_seq=?,source_locator=? WHERE id=?", (seq, json.dumps(different), key))
        self.read_error(ref, "artifact_version_mismatch", "Journal artifact source no longer matches its captured version")

    def test_nested_journal_event_rechecks_logical_turn_ownership_after_removal(self):
        self.store.save("tasks", {**self.task, "status": "completed", "thread_id": "thread"})
        self.db.execute("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES (?,'thread','turn','completed')",
                        (self.task["id"],))
        params = {"turn": {"id": "nested", "rootTurnId": "turn"}, "item": {"type": "agentMessage", "text": "nested"}}
        seq = self.db.execute("INSERT INTO events(task_id,kind,at,data) VALUES (?,'item/completed',1,?)",
                              (self.task["id"], json.dumps(params))).lastrowid
        ref = evidence.artifact(self.db, self.task["id"], "turn", b"nested", source_seq=seq,
                                locator={"format": 1, "method": "item/completed", "path": ["text"], "encoding": "utf-8"})
        self.check_page(ref, b"nested", 0, 2)
        self.db.execute("DELETE FROM turns WHERE task_id=?", (self.task["id"],))
        self.read_error(ref, "artifact_version_mismatch", "Journal artifact source no longer matches its captured version", 2)

    def test_warm_pages_read_only_metadata_from_sqlite(self):
        with self.store.transaction():
            data = b"wide row" * evidence.READ_BYTES
            captured = evidence.artifact(self.db, self.task["id"], "turn", data, path="proof.txt", source_seq=12345)
            journal = self.artifact(data, "journal")
        for ref in (captured, journal):
            self.check_page(ref, data, 0)

        def metadata_only(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ and (table, column) in {("artifacts", "content"), ("events", "data")}:
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.db.set_authorizer(metadata_only)
        try:
            for ref in (captured, journal):
                self.check_page(ref, data, evidence.READ_BYTES)
        finally:
            self.db.set_authorizer(None)

    def test_cached_artifacts_stay_scoped_and_prune_removes_access(self):
        self.store.save("tasks", {**self.task, "status": "completed", "thread_id": "thread",
                                  "created_at": 1, "updated_at": 1})
        with self.store.transaction():
            refs = [self.artifact(b"cached", kind) for kind in ("captured", "journal")]
            self.db.execute("UPDATE artifacts SET created_at=1")
        for ref in refs:
            self.check_page(ref, b"cached", 0)
            with self.assertRaises(BridgeError) as denied:
                self.reader.read({"id": "other"}, ref["artifact_id"])
            self.assertEqual((denied.exception.code, str(denied.exception), denied.exception.ids),
                             ("artifact_not_found", "Artifact is not retained for this task",
                              {"artifact_id": ref["artifact_id"], "task_id": "other"}))
        retention = Retention(self.store, clock=lambda: 10000)
        plan = retention.plan(100)
        self.assertEqual(plan["counts"]["artifacts"], len(refs))
        retention.commit(plan["plan_id"])
        for ref in refs:
            self.read_error(ref, "artifact_not_found", "Artifact is not retained for this task")
