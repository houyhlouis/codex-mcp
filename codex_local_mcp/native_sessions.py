"""Passive native history and the explicit change of ownership on import."""

import hashlib
import os
import time
import uuid
from pathlib import Path

from . import model_catalog, native_turns, projects, sessions
from .contract import parse_codex_version
from .lifecycle import TERMINAL
from .pagination import Continuation
from .platforms import canonical_system_path
from .security import BridgeError, redact


SOURCES = ("cli", "vscode", "exec", "appServer")
LIST_FIELDS = ("id", "name", "cwd", "updatedAt", "source", "status")
RESTART = "Restart codex_list source=native with the same project and archived selection, without cursor"
LEGACY_RESTART = "Restart codex_sessions action=list with the same project and archived selection, without cursor"


def discovery_filters(backend, thread_id=None):
    """Never broaden a discovery query on an unreviewed build or after a refusal.

    Both fields appeared in 0.180.0. API keys and shared local history
    may remain visible across sign-ins. Family safety scans must still
    see all descendants.
    """
    if parse_codex_version(backend.version).release < (0, 180, 0):
        return {}
    return {"currentAccountOnly": True, **({"includedThreadIds": [thread_id]} if thread_id is not None else {})}


class ForkSourceConflict(BridgeError):
    """Two validated preflight reads disagree before any native mutation."""
    code = "scope_unverified"


async def account_guard(service, task, checkpoint):
    """Reconfirm the revoked owner's root before rejoining a loaded session."""
    root_id = task.get("root_task_id", task["id"])
    if (task["id"] not in service.trust.account_checks and root_id not in service.trust.account_checks
            or not discovery_filters(service.backend)):
        return None
    root = service.checked_task(service.store.child_parent(root_id))
    thread_id = root["thread_id"]
    archived = root.get("archived", False)
    if (not thread_id or root.get("session_id") not in (None, thread_id) or task.get("session_id") not in (None, thread_id)
            or task["project_id"] != root["project_id"] or archived and not task.get("archived")):
        raise BridgeError("Verify the stored session root and project before resuming", code="scope_unverified")
    history = NativeSessions(service, None, root["project_id"], archived)

    def guard():
        service.trust.check(checkpoint, thread_id)
        history._check_project()
        current = service.checked_task(service.store.child_parent(root_id))
        if (current["thread_id"] != thread_id or current.get("session_id") != root.get("session_id")
                or current["project_id"] != task["project_id"] or current.get("archived", False) is not archived
                or current.get("native_child") or current.get("parent_task_id")
                or current.get("root_task_id", root_id) != root_id or Path(current["project"]) != history.project):
            raise BridgeError("Stored owner changed during account verification", code="scope_unverified")

    service.trust.check(checkpoint, thread_id)
    listed, _ = await history._find(thread_id)
    guard()
    sessions.validate_root(listed, thread_id=thread_id, session_id=root.get("session_id"))
    status = listed.get("status")
    if (not history._in_scope(listed) or not isinstance(status, dict)
            or status.get("type") not in ("idle", "active", "notLoaded")):
        raise BridgeError("Stored root is not visible in the selected project", code="scope_unverified")
    # The filtered list can omit fork lineage. The normal join must still
    # validate the exact persisted source, parent and effective settings.
    if listed.get("forkedFromId") is not None:
        service.trust.validate_owned(root, listed, metadata_only=True)
    return guard


async def archive_state_unchanged(service, task, root):
    """A sent refusal cannot rule out restoration without a fresh scoped listing."""
    try:
        history = NativeSessions(service, None, task["project_id"], task.get("archived", False))
        listed, _ = await history._find(task["thread_id"])
        history._verify(listed, task["thread_id"], root["sessionId"])
        history._check_project()
        return listed.get("forkedFromId") in (None, root.get("forkedFromId"))
    except (BridgeError, OSError):
        return False  # Preserve the original error and unresolved reservation.


async def legacy_fork_source(service, task):
    """Resume needs only the source, never new authority from a history read."""
    thread = await legacy_import_thread(service, task)
    return thread.get("forkedFromId") if thread else None


async def legacy_import_thread(service, task):
    """Only a matching resume or unarchive can persist this v0.4 import's lineage."""
    thread_id = task["thread_id"]
    if ("native_forked_from_id" in task or task.get("forked_from_task_id") or task.get("native_child")
            or task.get("parent_task_id") or task.get("root_task_id", task["id"]) != task["id"]
            or task.get("deleted")):
        return None
    # Registration is the first durable bridge event. Stop at local creation
    # instead of walking an ordinary root's full history on every resume.
    origin = service.store.db.execute("""SELECT kind,json_extract(data,'$.thread_id') FROM events
        WHERE task_id=? AND kind IN ('bridge/imported','bridge/task_created') ORDER BY seq LIMIT 1""",
        (task["id"],)).fetchone()
    if origin:
        if origin[0] != "bridge/imported" or origin[1] != thread_id:
            return None
    else:
        # Retention can remove the original event. Only the successful import
        # receipt bound to this exact task, project and native thread suffices.
        imported = service.store.db.execute("""SELECT 1 FROM operations o JOIN operation_details d ON o.id=d.id
            WHERE o.task_id=? AND o.state='done' AND d.name='codex_sessions'
            AND json_extract(d.data,'$.arguments.action')='import' AND json_extract(o.result,'$.id')=o.task_id
            AND json_extract(o.result,'$.thread_id')=? AND json_extract(o.result,'$.project_id')=?
            AND json_extract(o.result,'$.error_data') IS NULL LIMIT 1""",
            (task["id"], thread_id, task["project_id"])).fetchone()
        if not imported:
            return None
    history = NativeSessions(service, None, task["project_id"], task.get("archived", False))
    if Path(task["project"]) != history.project:
        raise BridgeError("Stored import belongs to another project", code="scope_unverified")
    checkpoint = service.trust.snapshot()
    listed, cursor = await history._find(thread_id)
    history._verify(listed, thread_id, task.get("session_id"), recovering=not history.archived)
    service.trust.check(checkpoint, thread_id)
    result = await service.backend.call("thread/read", {"threadId": thread_id, "includeTurns": False})
    thread = result.get("thread") if isinstance(result, dict) else None
    history._verify(thread, thread_id, listed["sessionId"], recovering=not history.archived)
    await history._confirm_page(listed, cursor, thread, checkpoint, legacy=True)
    return thread


async def require_inactive(service, thread_id, status, checkpoint, *, archived=False):
    backend = service.backend
    if status not in ("idle", "notLoaded"):
        raise BridgeError("Wait for the native conversation to stop before continuing.", code="state_conflict")
    latest = await native_turns.latest(backend, thread_id)
    service.trust.check(checkpoint, thread_id)
    if latest and (not isinstance(latest.get("status"), str) or latest["status"] not in TERMINAL):
        raise BridgeError("The latest native turn is unresolved", code="state_conflict")
    # Native archives reject goal and queue reads. They stay unloaded.
    if archived:
        return
    result = await backend.call("thread/goal/get", {"threadId": thread_id})
    service.trust.check(checkpoint, thread_id)
    if not isinstance(result, dict) or "goal" not in result:
        raise BridgeError("Missing native goal state", code="state_conflict")
    goal = result["goal"]
    if goal is not None and (not isinstance(goal, dict) or goal.get("threadId") != thread_id
                             or goal.get("status") not in ("paused", "blocked", "complete")):
        raise BridgeError("Native goal is active or unverified", code="state_conflict")
    methods = ["thread/queue/list"]
    if status == "idle":
        methods.append("thread/backgroundTerminals/list")
    for method in methods:
        page = await backend.call(method, {"threadId": thread_id, "limit": 1})
        service.trust.check(checkpoint, thread_id)
        if not isinstance(page, dict) or page.get("data") != [] or page.get("nextCursor") is not None:
            raise BridgeError("Resolve queued work and background processes before continuing", code="state_conflict")

class NativeSessions:
    """One authorized directory per call. Only _register writes the registry."""

    def __init__(self, service, workdir, project_id, archived):
        if type(archived) is not bool:
            raise BridgeError("Specify a boolean archived selection", code="invalid_arguments")
        self.service, self.archived = service, archived
        self.selector = workdir, project_id
        self.project = self._resolve()
        self.identity = self.project.stat()
        self.account = service.trust.account_epoch
        self.reader = None

    def _reader(self):
        backend = self.service.backend
        return (backend, backend.generation, backend.version, self.service.resources.connection)

    def _resolve(self):
        descriptor = self.service.select_project(*self.selector, register=False)
        project = Path(descriptor["path"])
        if self.selector[1] and projects.project_id(project) != self.selector[1]:
            raise BridgeError("Selected project no longer matches its directory", code="scope_unverified")
        return project

    def _check_project(self):
        if (self.service.trust.account_epoch != self.account or not self.service.backend.alive
                or self.reader != self._reader()):
            raise BridgeError("The native account or connection changed. Verify the account and restart discovery",
                              code="scope_unverified", next_steps=[RESTART])
        if self._resolve() != self.project or not os.path.samestat(self.identity, self.project.stat()):
            raise BridgeError("Project changed while checking native history", code="scope_unverified")

    def _in_scope(self, thread):
        cwd = thread.get("cwd")
        return (isinstance(cwd, str) and canonical_system_path(Path(cwd)) == self.project
                and thread.get("source") in SOURCES and thread.get("parentThreadId") is None
                and thread.get("attachedToThreadId") is None and thread.get("ephemeral") is False
                and thread.get("archived", self.archived) is self.archived)

    async def _page(self, cursor, limit, thread_id=None):
        backend = self.service.backend
        if self.reader is None:
            self.reader = self._reader()
        self._check_project()
        params = {"cwd": str(self.project), "archived": self.archived, "cursor": cursor,
                  "limit": limit, "modelProviders": [], "sourceKinds": list(SOURCES), **discovery_filters(backend, thread_id)}
        page = await backend.call("thread/list", params)
        self._check_project()
        if not isinstance(page, dict) or not isinstance(page.get("data"), list) or len(page["data"]) > limit:
            raise BridgeError("Native history returned an invalid page", code="scope_unverified")
        after = page.get("nextCursor")
        if after is not None and (not isinstance(after, str) or not after or after == cursor):
            raise BridgeError("Native history returned an invalid cursor", code="scope_unverified")
        seen = set()
        for row in page["data"]:
            key = row.get("id") if isinstance(row, dict) else None
            if not isinstance(key, str) or not key.strip() or key in seen:
                raise BridgeError("Missing or duplicate native history identity", code="scope_unverified")
            seen.add(key)
        return page["data"], after

    async def discover(self, cursor, limit, *, scoped=False):
        # Preserve the v0.4 raw native position until the first observed
        # switch. Afterwards accept only a new, account-bound continuation.
        bound = scoped or self.account > 0 or isinstance(cursor, str) and cursor.startswith("page:") and "." in cursor
        if not bound or cursor is None:
            await self.service.ensure_backend(passive=True)
        backend = self.service.backend
        self.reader = self._reader()
        restart = RESTART if scoped else LEGACY_RESTART
        codec = Continuation(self.service.store.scan_identity(), "native_sessions", restart, scoped, self.account,
            str(self.project), self.identity.st_dev, self.identity.st_ino, self.archived, SOURCES,
            self.service.resources.connection, backend.generation, backend.version, limit=100000)
        count, checkpoint = 0, None
        if bound and cursor is not None:
            if not backend.alive:
                raise codec.expired()
            cursor, count, checkpoint = codec.read(cursor)
        try:
            rows, after = await self._page(cursor, limit)
        except BridgeError as exc:
            if self.account != self.service.trust.account_epoch or bound and (
                    not backend.alive or self.reader != self._reader()):
                raise codec.expired() from exc
            raise
        if bound and after is not None:
            # An empty visible page can still advance the source. Bind its
            # opaque position, never a filtered row or a count of local rows.
            if redact(after) != after:
                raise BridgeError("Native history returned an unsafe cursor", code="scope_unverified",
                                  next_steps=[restart])
            digest = hashlib.sha256(after.encode()).hexdigest()
            if digest == checkpoint:
                raise codec.expired()
            count += 1
            if count & (count - 1) == 0:
                checkpoint = digest
            after = codec.issue(after, count, checkpoint)
        return {"sessions": [{k: t.get(k) for k in LIST_FIELDS} for t in rows if self._visible(t)],
                "nextCursor": after}

    def _registered(self, thread_id):
        owner = self.service.task_for_thread(thread_id)
        live = self.service.trust.live.get(thread_id)
        if live and (not owner or live.task_id != owner["id"]):
            raise BridgeError("Stored and live native ownership disagree", code="scope_unverified")
        return self.service.store.child_parent(owner["id"]) if owner else None

    def _visible(self, thread):
        if not self._in_scope(thread):
            return False
        try:
            sessions.validate_root(thread, thread_id=thread["id"])
        except BridgeError:
            return False
        task = self._registered(thread["id"])
        if not task:
            return True
        return (not task.get("deleted") and not task.get("native_child") and not task.get("parent_task_id")
                and task.get("root_task_id", task["id"]) == task["id"]
                and task.get("archived", False) is self.archived and task.get("session_id") in (None, thread["sessionId"])
                and task.get("project_id") == projects.project_id(self.project) and Path(task["project"]) == self.project)

    def _owner(self, thread_id, access, approval_mode):
        existing = self._registered(thread_id)
        if not existing:
            return None
        task = self.service.task(existing["id"])
        if (task["thread_id"] != thread_id or task["project_id"] != projects.project_id(self.project)
                or Path(task["project"]) != self.project or task.get("native_child") or task.get("parent_task_id")
                or task.get("root_task_id", task["id"]) != task["id"]):
            raise BridgeError("Only a root in the selected project can be imported", code="scope_unverified")
        allowed = ("archived",) if self.archived else ("idle", *TERMINAL)
        if (task.get("archived", False) is not self.archived or task["status"] not in allowed
                or task.get("queue_reservation") or task.get("queue_uncertain")
                or task["id"] in self.service.protocol_quarantine or self.service.store.family_stats(task["id"])[1]
                or self.service.store.claim_count(task["id"]) or self.service.store.request_count(task["id"])):
            raise BridgeError("Check the registered task's activity and archive state before importing",
                              code="state_conflict", ids={"task_id": task["id"]})
        if (access is not None and access != task.get("access")
                or approval_mode is not None and approval_mode != sessions.requested_mode(task)
                or approval_mode in sessions.REVIEWERS and approval_mode != task.get("approval_mode")):
            raise BridgeError("Import cannot change a registered task's access or approval mode", code="state_conflict")
        return task

    def _verify(self, thread, thread_id, session_id, *, recovering=False):
        sessions.validate_root(thread, thread_id=thread_id, session_id=session_id)
        direct = thread.get("canAcceptDirectInput")
        if not self._in_scope(thread) or (direct is not None and direct is not True):
            raise BridgeError("Select a durable root conversation in the exact project directory", code="scope_unverified")
        status = thread.get("status")
        if recovering and thread.get("forkedFromId") is None and isinstance(status, dict) and status.get("type") == "active":
            return
        if not isinstance(status, dict) or status.get("type") not in ("idle", "notLoaded"):
            raise BridgeError("Stop the native conversation before importing it", code="state_conflict")

    async def _find(self, thread_id):
        # Older servers lack ID inclusion. Never substitute a direct ID read
        # for membership in the requested archive and current listing.
        cursor, seen = None, set()
        for _ in range(100):
            rows, after = await self._page(cursor, 100, thread_id)
            for thread in rows:
                if thread["id"] == thread_id:
                    return thread, cursor
            if after is None or after in seen:
                break
            seen.add(after)
            cursor = after
        raise BridgeError("Could not verify this thread in the selected native history. Check the current "
                          "account, project and archived selection", code="scope_unverified")

    async def _confirm_page(self, listed, cursor, thread, checkpoint, *, legacy=False):
        # A login, archive or directory change during the reads invalidates
        # this selection. Recheck just the matching page, without another scan.
        thread_id = thread["id"]
        self.service.trust.check(checkpoint, thread_id)
        self._check_project()
        source = thread.get("forkedFromId")
        recovering = legacy and not self.archived and source is None
        if (legacy or source is not None) and listed.get("forkedFromId") is None:
            # Both pins can return null in thread/list for a real stored fork.
            # A legacy owner has no saved lineage, so even a null first read
            # needs independent confirmation before resume or unarchive.
            self._verify(listed, thread_id, thread["sessionId"], recovering=recovering)
            self.service.trust.check(checkpoint, thread_id)
            reply = await self.service.backend.call("thread/read", {"threadId": thread_id, "includeTurns": False})
            again = reply.get("thread") if isinstance(reply, dict) else None
            self._verify(again, thread_id, thread["sessionId"], recovering=recovering)
            if again.get("forkedFromId") != source or again.get("modelProvider") != thread.get("modelProvider"):
                raise ForkSourceConflict("Native fork source changed during verification")
        rows, _ = await self._page(cursor, 100, thread_id)
        final = next((t for t in rows if t["id"] == thread_id), None)
        if final is None or any(t.get("forkedFromId") not in (None, source) for t in (listed, final)):
            raise BridgeError("Native history changed during import", code="scope_unverified")
        self._verify(final, thread_id, thread["sessionId"], recovering=recovering)
        if any(row.get("modelProvider") != thread.get("modelProvider") for row in (listed, final)):
            raise model_catalog.unavailable("The native provider changed during verification.")
        self.service.trust.check(checkpoint, thread_id)
        self._check_project()

    async def import_session(self, thread_id, confirm_stopped, access, approval_mode):
        if not isinstance(thread_id, str) or not thread_id.strip() or "\x00" in thread_id:
            raise BridgeError("Import requires an explicit native thread_id", code="invalid_arguments")
        if confirm_stopped is not True:
            raise BridgeError("Confirm that this conversation is stopped in other Codex clients before importing it",
                              code="invalid_arguments")
        if access not in (None, "read", "write") or approval_mode not in (None, "inherit", *sessions.REVIEWERS):
            raise BridgeError("Invalid import access or approval mode", code="invalid_arguments")
        service = self.service
        owner = self._owner(thread_id, access, approval_mode)
        await service.ensure_backend()
        checkpoint = service.trust.snapshot()
        listed, cursor = await self._find(thread_id)
        service.trust.check(checkpoint, thread_id)
        self._verify(listed, thread_id, owner.get("session_id") if owner else None)
        thread = await service.read_reconciliation_thread(thread_id)
        service.trust.check(checkpoint, thread_id)
        self._check_project()
        if owner:
            # Unlike a metadata-only reconciliation, reuse also asserts the
            # registered fork lineage. A conflict retires live authority.
            try:
                service.trust.validate_owned(owner, thread)
            except BridgeError as exc:
                service.quarantine_reply("thread/read", thread_id, str(exc))
                raise
        self._verify(thread, thread_id, listed["sessionId"])
        provider = model_catalog.provider(thread.get("modelProvider"))
        if listed.get("modelProvider") != provider or owner and owner.get("native_model_provider", provider) != provider:
            raise model_catalog.unavailable("The native provider changed during import.")
        if not owner:
            catalog = await model_catalog.context(service, cwd=self.project, thread=thread, owner_guard=self._check_project)
            model, effort = await catalog.choose(thread.get("model"), thread.get("reasoningEffort"))
            catalog.permit(access or "write", approval_mode or "inherit", model)
            service.trust.check(checkpoint, thread_id)
            if not self.archived:
                await service.check_capacity(str(self.project))
        service.trust.check(checkpoint, thread_id)
        await require_inactive(service, thread_id, thread["status"]["type"], checkpoint, archived=self.archived)
        await self._confirm_page(listed, cursor, thread, checkpoint)
        # Different project admissions can race on the same native identity.
        # No await between the ownership recheck and SQLite registration.
        current = self._owner(thread_id, access, approval_mode)
        service.trust.check(checkpoint, thread_id)
        self._check_project()
        if owner and (not current or owner["id"] != current["id"] or owner["revision"] != current["revision"]):
            raise BridgeError("Native ownership changed while importing", code="state_conflict")
        if current:
            service.trust.validate_owned(current, thread)
            return {**service.get(current["id"]), "already_registered": True}
        task = self._register(thread, model, effort, access or "write", approval_mode or "inherit")
        if self.archived:
            return {**service.get(task["id"]), "already_registered": False}
        def guard():
            self._check_project()
            service.trust.check(checkpoint, thread_id)
            stored = service.store.child_parent(task["id"])
            if (stored.get("archived") or stored.get("deleted") or stored["thread_id"] != thread_id
                    or stored.get("session_id") != thread["sessionId"] or stored["project_id"] != task["project_id"]):
                raise BridgeError("Imported ownership changed before resume", code="state_conflict")

        try:
            result = await service.resume(task["id"], rebuild=False, require_stopped=True, import_guard=guard)
            guard()
        except BridgeError:
            # Registration is durable. A switch while acquiring the reader
            # or joining must not turn this into an unguarded direct retry.
            if self.account != service.trust.account_epoch:
                service.trust.account_checks.add(task["id"])
                if task["id"] not in service.protocol_quarantine:
                    service.trust.invalidate(thread_id, "native_account_changed", quarantine=True)
            raise
        if (result["family_status"] != "idle" or result["workspace_reserved"]
                or not service.trust.verified(service.task(task["id"]))):
            service.trust.invalidate(thread_id, "import_state_changed", quarantine=True)
            raise BridgeError("Native activity changed during import. Inspect the task and resume explicitly",
                              code="state_conflict", ids={"task_id": task["id"]})
        return {**result, "already_registered": False}

    def _register(self, thread, model, effort, access, approval_mode):
        service = self.service
        admission = service.admission()
        if not self.archived:
            service.capacity(str(self.project))
        task = {"id": admission["family_id"] if admission else str(uuid.uuid4()), "thread_id": thread["id"],
                "native_model_provider": thread["modelProvider"],
                "session_id": thread["sessionId"], "native_forked_from_id": thread.get("forkedFromId"),
                "project": str(self.project), "model": model, "effort": effort, "access": access,
                "approval_mode": approval_mode, "requested_settings": {"access": access, "approval_mode": approval_mode},
                "collaboration_mode": "default", "status": "archived" if self.archived else "needs_resume",
                "archived": self.archived, "turn_id": None, "summary": "", "commands": [], "files": [],
                "plan": [], "usage": None, "created_at": time.time(), "name": thread.get("name")}
        with service.store.transaction():
            self._check_project()
            task["project_id"] = service.register_project(self.project)["id"]
            task = service.lifecycle.create(task)
            service.resources.imported(task["id"])
            key = service.current_operation.get()
            if key:
                service.store.db.execute("UPDATE operations SET task_id=? WHERE id=?", (task["id"], key))
            service.store.event(task["id"], "bridge/imported", {"thread_id": thread["id"]})
        return task
