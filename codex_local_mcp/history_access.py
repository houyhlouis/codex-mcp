"""A passive native reader. A cursor never grants access to its task or source."""

import hashlib
from pathlib import Path

from . import contract, projects
from .backend import NativeCompatibilityError, OptionalCapabilityUnavailable
from .history_text import hidden, safe_position
from .pagination import Continuation
from .results import json_text
from .security import BridgeError

RESTART = "Restart codex_history without cursor and use the returned arguments for this task"
ITEMS = "thread/items/list"
READ = "thread/items/read"
IMAGES = "thread/images/read"
TURNS = "thread/turns/list"
METADATA = "thread/metadata/list"


def require(ok, reason="Native history does not identify the selected thread, turn or item"):
    if not ok:
        raise BridgeError(reason, code="scope_unverified", next_steps=[RESTART])


def identity(value):
    require(safe_position(value, 256), "Unsafe or missing history identity")
    return value


def public_identity(value):
    """Do not echo rejected inputs through error identity fallbacks."""
    return value if safe_position(value, 256) else "[REDACTED]"


def opaque(value):
    require(safe_position(value, 1024), "Unsafe or missing native continuation")
    return value


def digest(value):
    return hashlib.sha256(json_text(value).encode()).hexdigest()


def advance(page, before=None, *, cursor=None):
    """Detect ignored cursors and cycles with a constant-size checkpoint."""
    after = page.get("nextCursor")
    if after is None:
        return None
    opaque(after)
    _, count, checkpoint = before or (None, 0, None)
    require(after != cursor and (not before or after != before[0]) and digest(after) != checkpoint,
            "Native history did not advance")
    count += 1
    return [after, count, digest(after) if count & (count - 1) == 0 else checkpoint]


def owner(service, task_id):
    task = service.checked_task(service.store.child_parent(task_id))
    if not task.get("thread_id"):
        raise BridgeError("Task has no Codex thread", code="state_conflict")
    project = Path(task["project"])
    require(projects.project_id(project) == task["project_id"])
    return task


class Access:
    """Recheck ownership at the write boundary and after every asynchronous read."""

    def __init__(self, service, task):
        self.service, self.task, self.backend = service, task, service.backend
        self.thread_id = identity(task["thread_id"])
        self.task_id = identity(task["id"])
        self.scope = self._scope(task)
        self.database = service.store.scan_identity()

    def _scope(self, task):
        location = Path(task["project"]).stat()
        service = self.service
        return (tuple(task.get(k) for k in ("id", "thread_id", "session_id", "project_id", "project", "native_cwd",
                "parent_task_id", "root_task_id", "native_child", "archived")),
                location.st_dev, location.st_ino, service.resources.connection, self.backend.generation,
                self.backend.version, service.trust.revisions.get(self.thread_id, 0),
                service.protocol_epochs.get(self.task_id, 0), getattr(service.trust, "account_epoch", 0))

    def check(self):
        require(self.backend.alive and self.service.backend is self.backend
                and self.task_id not in self.service.protocol_quarantine
                and self.scope == self._scope(self.service.task(self.task_id, light=True))
                and self.database == self.service.store.scan_identity(), "History scope changed during this read")

    def codec(self, kind, turn):
        return Continuation(self.database, "history", RESTART, self.scope, kind, turn, "asc", limit=4096)

    def args(self, turn, **position):
        args = {"task_id": self.task_id, "kind": "items", "turn_id": turn}
        if position:
            args["cursor"] = self.codec("items", turn).issue(position)
        return args

    def supports(self, method, field=None):
        return contract.native_supports(self.backend, method, field)

    def match(self, record, turn=None, item=None):
        require(isinstance(record, dict))
        for field, expected in (("threadId", self.thread_id), ("sessionId", self.task.get("session_id")),
                                ("turnId", turn), ("itemId", item)):
            if expected is not None and field in record:
                require(record[field] == expected)

    async def verify(self):
        require(self.scope == self._scope(owner(self.service, self.task_id)))
        reply = await self.call("thread/read", includeTurns=False)
        self.service.trust.validate_owned(self.task, reply["thread"], metadata_only=True)

    async def call(self, method, **options):
        params = {"threadId": self.thread_id, **options}
        while True:
            self.check()
            try:
                result = await self.backend.call(method, params, before_send=self.check)
            except OptionalCapabilityUnavailable as exc:
                # A named presentation option can be retried independently.
                # A rejected scope, cursor, method or source key cannot.
                field = exc.details.get("field")
                if field not in ("deferOutput", "deferImages") or field not in params:
                    raise
                params = {k: v for k, v in params.items() if k != field}
                continue
            self.check()
            # Direct backend adapters must meet the same contract as the wire.
            error = contract.native_reply_error(method, params, {"result": result})
            if error:
                raise NativeCompatibilityError(method, self.backend.version, error)
            require(not hidden(result) and (method != "thread/read" or not hidden(result["thread"])),
                    "The selected history page is hidden")
            self.match(result, options.get("turnId"), options.get("itemId"))
            if "limit" in options:
                require(len(result["data"]) <= options["limit"], "Native history exceeded the requested page size")
            return result

    def options(self, method, *, output=False):
        options = {}
        if self.supports(READ):
            # A listing reference must be verifiable again on the selected
            # item. Never depend on an option already refused by either read.
            if (self.supports(IMAGES) and self.supports(READ, "deferImages")
                    and self.supports(method, "deferImages")):
                options["deferImages"] = True
            if output and self.supports(method, "deferOutput") and self.supports(method, "data.*.outputDeferred"):
                options["deferOutput"] = {"commandExecution": True, "mcpToolCall": True}
        return options
