#!/usr/bin/env python3
"""Compare offline task scans and cached descendant pages with --source <checkout>."""

import argparse
import asyncio
import hashlib
import json
import platform
import sqlite3
import sys
import tempfile
import time
from contextlib import asynccontextmanager, closing
from functools import partial
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=ROOT)
    parser.add_argument("--samples", type=int, default=101)
    parser.add_argument("--pending", action="store_true", help="Also measure dense outcome inboxes on v0.5.0 or newer")
    options = parser.parse_args()
    if options.samples < 2:
        parser.error("Use at least two latency samples")
    if not (options.source / "codex_local_mcp" / "__init__.py").is_file():
        parser.error("Use a checkout or extracted source archive")
    sys.dont_write_bytecode = True
    sys.path[:0] = [str(ROOT / "scripts"), str(options.source.resolve())]

import codex_local_mcp
from codex_local_mcp.config import Config
from codex_local_mcp.protocol_tasks import PREFIX, read_execution
from codex_local_mcp.service import Service
from codex_local_mcp.store import Store
from codex_local_mcp.tools import BY_NAME, dispatch

if __name__ == "__main__" or not __package__:
    from benchmark_metrics import measure
else:
    from .benchmark_metrics import measure


def seed_history(service, project):
    pid = service.register_project(project)["id"]
    now = time.time() - 1
    with service.store.transaction():
        for i in range(10000):
            owner = {"thread_id": f"h-task{i}", "turn_id": f"u-task{i}"}
            service.lifecycle.create({"id": f"task{i}", "status": "completed", "turn_status": "completed",
                                      "project": str(project), "project_id": pid, **owner})
            if i < 1024:
                record = {"id": f"{i:032x}", "state": "completed", "revision": 2, "terminal_at": now,
                          "created_at": now - 2, "updated_at": now, "tool_name": "codex_start", "inputs": {},
                          "operation_id": f"start-{i}", "bridge_task_id": f"task{i}", "generation": 1,
                          "cancel_requested": False, "native_status": "completed", **owner}
                service.store.db.execute("INSERT INTO metadata VALUES (?,?)", (PREFIX + record["id"], json.dumps(record)))
    for i in range(1024):
        read_execution(service.store, f"{i:032x}")


def seed_children(service, project):
    common = {"status": "completed", "turn_status": "completed", "project": str(project),
              "project_id": service.register_project(project)["id"]}
    with service.store.transaction():
        service.lifecycle.create({"id": "parent", "thread_id": "h-parent", "turn_id": "u-parent", **common})
        for i in range(106):
            key = f"C{i:03d}"
            service.lifecycle.create({"id": key, "thread_id": "h-" + key, "turn_id": "u-" + key,
                "root_task_id": "parent", "parent_task_id": "parent" if i < 53 else "C052",
                "native_child": True, "can_accept_direct_input": False, "summary": "x" * 16384, **common})
            service.store.save("requests", {"id": "R" + key, "task_id": key, "kind": "parent_question",
                "status": "pending", "params": {"question": "fixture"}})


async def probe(service, name, args, field, expected, samples):
    operation = partial(dispatch, service, name, args)
    def verify(page):
        if [t["id"] for t in page[field]] != expected:
            raise ValueError(f"{name} changed the delivered order or page boundary")
    page = await operation()
    verify(page)
    if field == "subagents":
        for child in page[field]:
            if (child["parent_task_id"] != "parent" or child["can_accept_direct_input"] is not False
                    or child["pending_requests_total"] != 1 or child["family_usage"]["children"] != 106):
                raise ValueError("Child ownership, input capability or accounting changed")
    elif field == "outcomes":
        if any(row["cursor"] != page["cursors"][row["id"]] or row["turn_id"] != "u-" + row["id"]
               for row in page[field]):
            raise ValueError("An outcome lost its matching turn or change cursor")
    metrics = await measure(service, operation, samples, verify=verify)
    return {**metrics, "delivered": len(expected),
            "ids_sha256": hashlib.sha256(json.dumps(expected).encode()).hexdigest()}


async def compare(service, project, samples):
    source = Path(codex_local_mcp.__file__).parent
    report = {"version": codex_local_mcp.__version__, "python": platform.python_version(),
              "sqlite": sqlite3.sqlite_version, "samples": samples, "backend": "offline, startup prohibited",
              "historical_tasks": 10000, "retained_handles": 1024, "start_position": 9500,
              "children": 53, "grandchildren": 53, "child_summary_chars": 16384,
              "source_sha256": {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(source.glob("*.py"))}}
    seed_history(service, project)
    for name, field, view, offset, cursor, token in (
            ("codex_list", "tasks", "compact", "offset", "cursor", "next_cursor"),
            ("codex_events", "outcomes", "outcome", "tasks_offset", "tasks_cursor", "tasks_next_cursor")):
        # Only the continuation call is timed. Both revisions enter at the
        # same preceding page, then use their own advertised position.
        before = await dispatch(service, name, {"view": view, offset: 9499, "limit": 1})
        current = cursor in BY_NAME[name]["inputSchema"]["properties"]
        position = {cursor: before[token]} if current else {offset: before[token.replace("cursor", "offset")]}
        expected = [f"task{i}" for i in range(499, 494, -1)]
        report[name] = {"selector": cursor if current else offset, **await probe(service, name,
            {"view": view, "limit": 5, **position}, field, expected, samples)}
    seed_children(service, project)
    for count in (1, 50):
        report[f"codex_subagents_{count}"] = await probe(service, "codex_subagents",
            {"task_id": "parent", "limit": count, "refresh": False}, "subagents",
            [f"C{i:03d}" for i in range(count)], samples)
    return report


@asynccontextmanager
async def offline():
    with tempfile.TemporaryDirectory(prefix="cmcp-scan-") as directory:
        root = Path(directory).resolve()
        project, home, state = root / "project", root / "home", root / "state"
        project.mkdir()
        home.mkdir()
        config = Config(None, state, str(root / "disabled"), sandbox_process_check=False, codex_home=str(home))
        with closing(Store(state)) as store:
            service = Service(config, store)
            try:
                with patch.object(service.backend, "start", side_effect=AssertionError("Unexpected native launch")):
                    yield service, project
            finally:
                await service.close()


async def run(samples, *, pending=False):
    async with offline() as (service, project):
        report = await compare(service, project, samples)
    if pending:
        if __name__ == "__main__" or not __package__:
            from benchmark_pending import dense
        else:
            from .benchmark_pending import dense
        for count in (1, 64):
            async with offline() as (service, project):
                report[f"pending_{count}_projects"] = await dense(service, project, count, samples)
    return report


if __name__ == "__main__":
    if Path(codex_local_mcp.__file__).resolve().parents[1] != options.source.resolve():
        parser.error("The selected checkout was not imported")
    print(json.dumps(asyncio.run(run(options.samples, pending=options.pending)), indent=2))
