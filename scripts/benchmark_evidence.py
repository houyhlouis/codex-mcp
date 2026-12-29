#!/usr/bin/env python3
"""Offline F19 comparison. Pass --source <v0.4.0 archive> to run the same probes there."""

import argparse
import asyncio
import hashlib
import importlib
import importlib.util
import json
import platform
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--rollback-source", type=Path, help="Also rehearse upgrade and rollback against this v0.4.0 archive")
    parser.add_argument("--samples", type=int, default=101)
    options = parser.parse_args()
    if options.samples < 2:
        parser.error("Use at least two latency samples")
    sys.path[:0] = [str(ROOT / "scripts"), str(options.source.resolve())]

from codex_local_mcp import __version__, evidence
from codex_local_mcp.evidence import canonical
from codex_local_mcp.protocol_tasks import EXECUTION_LIMIT, PREFIX, ProtocolTasks, read_execution
from codex_local_mcp.results import encoded_size
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.test_service import ServiceHarness

if __name__ == "__main__" or not __package__:
    import benchmark_metrics as metrics
else:
    from . import benchmark_metrics as metrics

F19 = json.loads((ROOT / "tests/fixtures/audit-v0.4.0/findings-workflows.json").read_bytes())["F19"]


def capture(harness):
    """Use the frozen output lengths, generation order and source metadata."""
    fixture = F19["fixture"]
    expected = F19["observed"]
    task, thread, turn = (fixture[k] for k in ("task_id", "thread_id", "turn_id"))
    harness.service.resources.clock = lambda: fixture["clock"]
    with harness.store.transaction():
        harness.service.lifecycle.create({"id": task, "thread_id": thread, "project": str(harness.root), "status": "idle"})
        harness.service.lifecycle.begin(task, turn)
        for i in range(fixture["commands"]):
            length = 292 if i == 0 else 225 if i % 100 == 0 else 175
            item = {"type": "commandExecution", "id": f"cmd-{i}", "command": fixture["command"],
                    "status": "completed", "exitCode": fixture["exitCode"], "aggregatedOutput": "x" * length}
            harness.store.event(task, "item/completed", {"threadId": thread, "turnId": turn, "item": item})
        harness.service.lifecycle.complete(task, turn, "completed")
    row, = harness.store.db.execute("SELECT id,sha256,data FROM turn_results")
    if len(row["data"].encode()) != expected["stored_bytes"] or row["sha256"] != expected["result_sha256"]:
        raise ValueError("F19 input differs from the frozen fixture")
    return row["id"]


def active_history(harness, count=1024):
    """Repeated inspections of one busy task precede its terminal answer."""
    fixture = F19["fixture"]
    task, turn = fixture["task_id"], "other-0"
    with harness.store.transaction():
        harness.service.lifecycle.begin(task, turn)
        for i in range(count):
            item = {"type": "agentMessage", "id": "updating", "text": f"progress {i}"}
            harness.store.event(task, "item/completed", {"threadId": fixture["thread_id"], "turnId": turn, "item": item})
            harness.store.evidence.capture(task, turn)
        harness.service.lifecycle.complete(task, turn, "completed")
    return harness.store.db.execute("SELECT id FROM turn_results WHERE task_id=? AND turn_id=? AND revision=?",
                                    (task, turn, count + 1)).fetchone()[0]


def retain_handles(store, count=EXECUTION_LIMIT, *, with_history=False):
    """Fill the namespace with distinct terminal turns and acknowledged operations."""
    fixture = F19["fixture"]
    task, thread = fixture["task_id"], fixture["thread_id"]
    now = int(time.time()) - 1
    with store.transaction():
        for i in range(count):
            turn = f"other-{i}" if i + 1 < count else fixture["turn_id"]
            execution = f"{i + 1:032x}"
            record = {"id": execution, "state": "completed", "revision": 2, "terminal_at": now,
                      "created_at": now - 2, "updated_at": now, "tool_name": "codex_start",
                      "operation_id": f"start-{i}", "bridge_task_id": task, "thread_id": thread,
                      "turn_id": turn, "native_status": "completed", "generation": 1, "cancel_requested": False, "inputs": {}}
            receipt = {"id": task, "thread_id": thread, "turn_id": turn, "status": "running", "summary": ""}
            store.db.execute("INSERT INTO operations VALUES (?,?,'done',?,?)",
                             (record["operation_id"], execution, json.dumps(receipt), task))
            store.db.execute("INSERT INTO metadata VALUES (?,?)", (PREFIX + execution, json.dumps(record)))
            if turn != fixture["turn_id"] and not (i == 0 and with_history):
                store.db.execute("INSERT INTO turns(task_id,thread_id,turn_id,status) VALUES (?,?,?,'completed')",
                                 (task, thread, turn))
                snapshot = {"format_version": 1, "task_id": task, "thread_id": thread, "turn_id": turn, "status": "completed",
                            "evidence_completeness": {"complete": True, "gaps": []}, "agent_claims": [],
                            "observed_commands": [], "reported_changes": [], "artifacts": [], "limitations": []}
                store.db.execute("INSERT INTO turn_results VALUES (?,?,?,1,?,?,?)",
                    (f"other-result-{i}", task, turn, now, hashlib.sha256(canonical(snapshot)).hexdigest(), json.dumps(snapshot)))
    return execution


def verify_rollback(source):
    """Use a separate package namespace so each Store runs its own release's code."""
    from codex_local_mcp.retention import Retention, backup

    path = source.resolve() / "codex_local_mcp" / "__init__.py"
    spec = importlib.util.spec_from_file_location("v040", path)
    legacy = importlib.util.module_from_spec(spec)
    sys.modules["v040"] = legacy
    spec.loader.exec_module(legacy)
    if legacy.__version__ != "0.4.0" or __version__ == legacy.__version__:
        raise ValueError("Use the candidate with a v0.4.0 rollback source")
    old_store = importlib.import_module("v040.store").Store
    old_retention = importlib.import_module("v040.retention")
    old_lifecycle = importlib.import_module("v040.lifecycle").Lifecycle
    old_read = importlib.import_module("v040.protocol_tasks").read_execution
    with tempfile.TemporaryDirectory() as directory:
        base = Path(directory).resolve()
        project, state = base / "project", base / "state"
        project.mkdir()
        config = SimpleNamespace(state_dir=state)
        with closing(old_store(state)) as store:
            service = SimpleNamespace(resources=store.resources, lifecycle=old_lifecycle(store))
            result_id = capture(SimpleNamespace(root=project, store=store, service=service))
            execution = retain_handles(store, 1)
            handle = old_read(store, execution)
            expected = store.evidence.result("T", None, 999, 1, result_id)
            store.claim("T", "background", "active", {"reason": "probe"})
            claims = store.claims(task_id="T")
            previous = old_retention.backup(config, base / "previous" / "state.sqlite3")
        with closing(Store(state)) as store:
            before = Retention(store).snapshot()
            if store.backup_path or store.evidence.result("T", None, 999, 1, result_id) != expected:
                raise ValueError("Historical revision changed during upgrade")
            if (before != Retention(store).snapshot() or claims != store.claims(task_id="T")
                    or read_execution(store, execution) != handle):
                raise ValueError("Rebuilding the index changed durable state")
            updated = backup(config, base / "updated" / "state.sqlite3")
        for saved in (previous, updated):
            with closing(old_store(Path(saved["backup"]).parent)) as restored:
                if (restored.evidence.result("T", None, 999, 1, result_id) != expected
                        or old_read(restored, execution) != handle or claims != restored.claims(task_id="T")):
                    raise ValueError("Backup changed pinned evidence, claims or the execution")
        with closing(old_store(state)) as store:
            with store.transaction():
                store.event("T", "item/completed", {"threadId": "audit-thread", "turnId": "turn-001",
                    "item": {"type": "agentMessage", "id": "late", "text": "later observation"}})
                late = store.evidence.capture("T", "turn-001")
                store.claim("T", "background", "inactive")
            if late["revision"] != 2 or store.evidence.result("T", None, 999, 1, result_id) != expected:
                raise ValueError("A rollback write changed the previous revision")
            if old_retention.Retention(store, clock=lambda: time.time() + 10).plan(1)["counts"]["turn_results"]:
                raise ValueError("Live handle lost retention protection")
            retention = old_retention.Retention(store, clock=lambda: handle["terminal_at"] + 86400)
            plan = retention.plan(1)
            if plan["counts"]["turn_results"] != 2:
                raise ValueError("Old release did not select both expired revisions")
            retention.commit(plan["plan_id"])
        with closing(Store(state)) as store:
            if (store.db.execute("SELECT 1 FROM evidence_offsets").fetchone()
                    or store.db.execute("SELECT 1 FROM turn_results").fetchone()
                    or store.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok"):
                raise ValueError("Old-release prune failed to remove cached data atomically")
        return {"layout": 11, "upgrade": True, "backup_reopens": 2, "rollback_write_and_prune": True}


def rebuild_cpu(row, samples):
    """Profile the two pure rebuild stages off-loop, without a live SQLite connection."""
    from codex_local_mcp.evidence_pages import _ranges, _verify

    scan, digest = [], []
    raw = row.pop("data")
    for _ in metrics.rounds(samples):
        start = time.perf_counter_ns()
        value, spans = _ranges(raw, None)
        middle = time.perf_counter_ns()
        _verify(row, value, stream=True)
        stop = time.perf_counter_ns()
        scan.append((middle - start) / 1000)
        digest.append((stop - middle) / 1000)
        del value, spans
    return {"range_scan": metrics.latency(scan), "digest_check": metrics.latency(digest)}


async def run(samples):
    harness = ServiceHarness()
    await harness.asyncSetUp()
    try:
        # Fix only the generated revision ID so the entire reply has a
        # reproducible digest across independent source trees.
        with patch.object(evidence, "uuid", SimpleNamespace(uuid4=lambda: "00000000-0000-4000-8000-000000000019")):
            result_id = capture(harness)
        fixture, expected = F19["fixture"], F19["observed"]

        async def reopen():
            await harness.service.close()
            harness.store.close()
            harness.store = Store(harness.state)
            harness.service = harness.new_service()
            harness.service.resources.clock = lambda: fixture["clock"]

        async def rebuild():
            with harness.store.transaction():
                harness.store.db.execute("DELETE FROM evidence_offsets")

        async def pin(offset=0):
            return await dispatch(harness.service, "codex_get", {**fixture["read"], "offset": offset, "result_id": result_id})

        def verify(reply):
            if reply != first:
                raise ValueError("A warm, reopened or rebuilt page changed the pinned reply")

        first = await pin()
        if (encoded_size(first) != expected["response_bytes"] or first["result"]["next_offset"] != 1 or
                first["result"]["result_id"] != result_id or first["result"]["sha256"] != expected["result_sha256"] or
                first["result"]["observed_commands"][0]["reported"]["id"] != "cmd-0"):
            raise ValueError("F19 returned the wrong first page")
        last = await pin(999)
        if last["result"]["observed_commands"][0]["reported"]["id"] != "cmd-999":
            raise ValueError("F19 returned the wrong last command")
        report = {"version": __version__, "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                  "samples": samples, "result_sha256": expected["result_sha256"], "stored_bytes": expected["stored_bytes"]}
        report["first_reply_sha256"] = hashlib.sha256(json.dumps(first, ensure_ascii=False).encode()).hexdigest()
        report["first"] = await metrics.measure(harness, pin, samples, verify=verify)
        report["late"] = await metrics.measure(harness, lambda: pin(999), samples,
                                               verify=lambda reply: harness.assertEqual(reply, last))
        report["first_after_reopen"] = await metrics.measure(harness, pin, samples, prepare=reopen, verify=verify)
        if hasattr(harness.store.evidence, "pages"):
            rows, metadata = harness.store.db.execute("SELECT COUNT(*),SUM(LENGTH(metadata)) FROM evidence_offsets").fetchone()
            report.update(index_rows=rows, index_metadata_bytes=metadata)
            try:
                report["index_storage_bytes"] = harness.store.db.execute(
                    "SELECT SUM(pgsize) FROM dbstat WHERE name='evidence_offsets'").fetchone()[0]
            except sqlite3.OperationalError:
                report["index_storage_bytes"] = None  # dbstat is optional in SQLite builds.
            report["rebuild_source_bytes"] = expected["stored_bytes"]
            report["rebuild"] = await metrics.measure(harness, pin, samples, prepare=rebuild, verify=verify)
            row = harness.store.db.execute("""SELECT id,task_id,turn_id,sha256,CAST(data AS BLOB) data
                FROM turn_results WHERE id=?""", (result_id,)).fetchone()
            report["rebuild_cpu"] = await asyncio.to_thread(rebuild_cpu, dict(row), samples)
        history = active_history(harness)
        execution = retain_handles(harness.store, with_history=True)
        for i in range(1, EXECUTION_LIMIT + 1):
            read_execution(harness.store, f"{i:032x}")
        report["retained_handles"] = EXECUTION_LIMIT
        tasks = ProtocolTasks(harness.service)

        def same_result(handle):
            return lambda reply: harness.assertEqual(reply["result"]["structuredContent"].get("result_id"),
                                                     handle.get("result_id"))

        handle = (await tasks.get(execution))["result"]["structuredContent"]
        report["handle_pinned_to_original"] = handle.get("result_id") == result_id
        report["terminal_poll"] = await metrics.measure(harness, lambda: tasks.get(execution), samples,
                                                        verify=same_result(handle))
        busy = f"{1:032x}"
        handle = (await tasks.get(busy))["result"]["structuredContent"]
        report["history_pinned_to_original"] = handle.get("result_id") == history
        report["poll_after_1024_active_revisions"] = await metrics.measure(harness, lambda: tasks.get(busy), samples,
                                                                          verify=same_result(handle))
        return report
    finally:
        await harness.asyncTearDown()
        harness.doCleanups()


if __name__ == "__main__":
    if Path(evidence.__file__).resolve().parents[1] != options.source.resolve():
        parser.error("The selected checkout was not imported")
    report = asyncio.run(run(options.samples))
    if options.rollback_source:
        report["rollback"] = verify_rollback(options.rollback_source)
    print(json.dumps(report, indent=2))
