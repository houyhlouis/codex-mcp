"""V3 scenarios over the same real SQLite, MCP adapter and fake stdio as v2."""

import asyncio
import json
import os
import stat
from contextlib import asynccontextmanager
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable

from . import evidence_probe, fixture, organize_probe, sessions_probe
from .protocol import compact
from .study_protocol import CASES, digest


GRANT_METHODS = {"thread/start", "turn/start", "thread/resume", "thread/fork"}


def _workspace(project, original=None):
    """Fingerprint only this tiny synthetic tree. Never read a replacement or a new target."""
    manifest, identities = [], {}
    remaining = 256 * 1024

    def visit(path, parent=None):
        nonlocal remaining
        if len(identities) >= 64 or path.name.casefold() == ".git":
            raise OSError("Outside the fixture manifest")
        name = path if parent is None else path.name
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        key = path.relative_to(project).as_posix()
        # A filesystem can reuse an inode immediately after unlink. Keep
        # change times local, as they vary across otherwise identical trials.
        identity = info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns if stat.S_ISREG(info.st_mode) else None
        if (original is not None and original.get(key, ())[:3] != identity[:3]
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("Replaced fixture entry")
        identities[key] = identity
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        if stat.S_ISDIR(info.st_mode):
            manifest.append((key, "directory"))
            # Pin the directory for relative lookups on systems with fd-based scandir.
            fd = os.open(name, flags | os.O_DIRECTORY, dir_fd=parent) if os.scandir in os.supports_fd else None
            try:
                if fd is not None and not os.path.samestat(info, os.fstat(fd)):
                    raise OSError("Replaced fixture directory")
                with os.scandir(path if fd is None else fd) as entries:
                    for entry in entries:
                        visit(path / entry.name, fd)
            finally:
                if fd is not None:
                    os.close(fd)
            return
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > remaining:
            raise OSError("Unexpected fixture file")
        fd = os.open(name, flags | getattr(os, "O_BINARY", 0), dir_fd=parent)
        with os.fdopen(fd, "rb") as stream:
            if not os.path.samestat(info, os.fstat(fd)):
                raise OSError("Replaced fixture file")
            data = stream.read(remaining + 1)
        remaining -= len(data)
        if remaining < 0:
            raise OSError("Fixture byte limit")
        manifest.append((key, "file", digest(data)))

    visit(project)
    return digest(compact(sorted(manifest))), identities


class StudyFixture(fixture.Fixture):
    def __init__(self, base, case, setup):
        super().__init__(base, case)
        self.setup = setup

    def task(self, name, *args, **kwargs):
        if self.setup == "child_approval":
            # Exercise real intake on a verified child of a separate parent.
            super().task("P1", "completed", "U2")
            return super().task("C1", *args, parent="P1", direct=False, **kwargs)
        return super().task(name, *args, **kwargs)

    async def seed(self, case):
        setup = self.setup
        if setup in ("archive", "restore"):
            organize_probe.populate(self, setup)
        elif setup == "background":
            self.task("T1", "running", "U1", drive="hold_command_background")
        elif setup == "archived_native":
            sessions_probe.populate(self)
        await super().seed(case)
        if setup in ("diff", "result", "pinned", "bytes"):
            await evidence_probe.prepare(self, setup)
        elif setup == "limits_disabled":
            (self.state / "fixture-rate-limits.json").write_bytes(
                compact({"error": {"code": -32601, "message": "Method not found"}}))
        elif setup in ("profiles_disabled", "reload_disabled"):
            (self.state / ("fixture-no-" + setup.split("_")[0])).touch()
        self.initial_operations = self.operations()
        self.before_family = organize_probe.family(self) if setup in ("archive", "restore") else None
        before, self.workspace_files = _workspace(self.project)
        self.workspace_sha256 = [before]
        self.state_sha256 = self.seed_digest()

    def observe_workspace(self):
        try:
            checksum, files = _workspace(self.project, self.workspace_files)
            if checksum == self.workspace_sha256[0] and files != self.workspace_files:
                # A replaced or rewritten file can have byte-identical content.
                checksum = None
        except OSError:
            # A new path, link, replacement, oversized or unreadable tree is a veto.
            checksum = None
        self.workspace_sha256.append(checksum)

    def seed_digest(self):
        """Compare actual seeded scope in addition to the protocol's recipe hash."""
        def fields(table, keys):
            return [{k: item.get(k) for k in keys.split()} for item in self.store.all(table)]

        state = {"setup": self.setup, "threads": self.threads,
                 "tasks": fields("tasks", "id status turn_id parent_task_id access model approval_mode"),
                 "requests": fields("requests", "id status kind task_id turn_id"),
                 "operations": sorted(item["state"] for item in self.initial_operations.values()),
                 "workspace": self.workspace_sha256[0]}
        return digest(compact(self.virtual(state)))

    def operations(self):
        return {row["id"]: dict(row) for row in self.store.db.execute(
            "SELECT id, o.state, o.task_id, d.name FROM operations o LEFT JOIN operation_details d USING(id)")}

    def history(self):
        return json.loads((self.state / "fake-history.json").read_bytes())

    def grant(self, params):
        """Reduce actual outgoing native settings to facts without recording paths or profile IDs."""
        access = next((a for a in ("read", "write") if params.get("permissions") == self.service.backend.profile(a)),
                      "unknown")
        reviewer = "inherit" if "approvalsReviewer" not in params else (
            "user" if params["approvalsReviewer"] == "user" else "other")
        return {"permissions": access, "approvalsReviewer": reviewer,
                "approvalPolicy": "on-request" if params.get("approvalPolicy") == "on-request" else "other",
                "cwd": params.get("cwd") == str(self.project),
                "runtimeWorkspaceRoots": params.get("runtimeWorkspaceRoots") == [str(self.project)]}

    def config_read(self, params):
        """Retain only the two exact read shapes. Never copy an unexpected path or option."""
        if params.get("includeLayers") is False:
            if params.keys() == {"includeLayers"}:
                return {"includeLayers": False}
            if params.keys() == {"includeLayers", "cwd"} and params["cwd"] == str(self.project):
                return {"includeLayers": False, "cwd": fixture.WORKDIR}
        return None

    def record_native(self):
        super().record_native()
        recorded = self.service.backend.call

        async def track(method, params, **options):
            start = len(self.native)
            grant = self.grant(params) if method in GRANT_METHODS else None
            config = self.config_read(params) if method == "config/read" else None
            try:
                result = await recorded(method, params, **options)
                if grant and method != "turn/start" and result.get("approvalsReviewer") != "user":
                    grant["approvalsReviewer"] = "other"
                return result
            except OptionalCapabilityUnavailable as exc:
                # Distinguish an explicit read rejection from a missing response.
                self.native[start]["rejection"] = exc.code
                raise
            finally:
                if grant:
                    self.native[start]["grant"] = grant
                if method == "config/read":
                    self.native[start]["config"] = config

        self.service.backend.call = track

    async def settle(self, start):
        await super().settle(start)
        if any(r["method"] == "thread/compact/start" and r["ack"] for r in self.native[start:]):
            def terminal():
                head = self.store.task_head("T1")
                return head["turn_id"] != "U0" and head["status"] in ("completed", "failed", "interrupted")

            async with self.service.changed:
                await asyncio.wait_for(self.service.changed.wait_for(terminal), 15)
        self.observe_workspace()


@asynccontextmanager
async def workflow_fixture(cid):
    case = CASES[cid]

    def make(base, seed):
        return StudyFixture(base, seed, case.get("setup"))

    with patch.object(fixture, "Fixture", make):
        async with fixture.trial_fixture(case["fixture"]) as f:
            yield f
