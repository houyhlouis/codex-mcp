"""Native identity and authority for one App Server connection.

Only a verified start, resume or fork can establish live authority. The reader
fences invalidations synchronously, before the ordered event worker can await
child discovery. All checks and revocations run on the broker event loop.
They never take the family or writer lock or await another native message.
"""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from .catalog_routes import recovery_guidance
from .contract import MCP_TOOL_PROGRESS, native_message_error, native_supports
from .lifecycle import ACTIVE
from .security import BridgeError, redact, same_path


REVIEWERS = {"ask": "user", "approve_for_me": "auto_review"}
_MODES = {reviewer: mode for mode, reviewer in REVIEWERS.items()}


def reviewer_mode(value):
    """Interpret both native wire versions. An unknown value has no authority."""
    if value == "guardian_subagent":
        value = "auto_review"
    return _MODES.get(value) if isinstance(value, str) else None


def requested_mode(task):
    # Older projections may have only the previously enforced mode.
    return (task.get("requested_settings") or {}).get("approval_mode", task.get("approval_mode", "inherit"))


def reviewer_params(mode):
    if mode == "inherit":
        return {}
    if not isinstance(mode, str) or mode not in REVIEWERS:
        raise BridgeError("Unknown approval mode", code="invalid_arguments")
    return {"approvalsReviewer": REVIEWERS[mode]}


def _require(condition, message):
    if not condition:
        raise BridgeError(message, code="scope_unverified")


def _identity(value):
    return (isinstance(value, str) and bool(value) and value.strip() == value
            and value.isprintable() and not any(char.isspace() for char in value))


def _path(value, expected):
    if not isinstance(value, str) or "\x00" in value or not Path(value).is_absolute():
        return False
    try:
        return same_path(value, expected)
    except (OSError, ValueError, RuntimeError):
        return False


def _roots(value, project):
    return isinstance(value, list) and len(value) == 1 and _path(value[0], project)


def _environment(value, cwd, project):
    # Null means selection unavailable. Multiple environments also cannot
    # establish a single local boundary on both supported native versions.
    return (isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict)
            and value[0].get("environmentId") == "local" and _path(value[0].get("cwd"), cwd)
            and _roots(value[0].get("runtimeWorkspaceRoots"), project))


def _profile(value, expected):
    return isinstance(value, dict) and value.get("id") == expected and value.get("extends") is None


def _sandbox(value, access, project):
    # Both reviewed CLIs echo this explicitly for both local profiles.
    # A schema default is not an acknowledgement of the effective policy.
    if not isinstance(value, dict) or value.get("networkAccess") is not False:
        return False
    if access == "read":
        return value.get("type") == "readOnly" and not value.get("writableRoots")
    roots = value.get("writableRoots")
    return (value.get("type") == "workspaceWrite" and value.get("excludeTmpdirEnvVar") is True
            and value.get("excludeSlashTmp") is True and isinstance(roots, list)
            and all(_path(root, project) for root in roots))


def native_parent(thread):
    source = thread.get("source")
    parent = thread.get("parentThreadId")
    if parent is not None:
        _require(_identity(parent), "Invalid native parent identity")
    if isinstance(source, dict) and "subAgent" in source:
        agent = source["subAgent"]
        if isinstance(agent, dict) and "thread_spawn" in agent:
            spawn = agent["thread_spawn"]
            nested = spawn.get("parent_thread_id") if isinstance(spawn, dict) else None
            _require(_identity(nested) and parent in (None, nested) and set(agent) == {"thread_spawn"},
                     "Conflicting native parent identities")
            return nested
        _require(parent is not None and (agent in ("review", "compact", "memory_consolidation") or
                 isinstance(agent, dict) and set(agent) == {"other"} and isinstance(agent["other"], str)),
                 "Native child has no verifiable parent")
    return parent


def _validate_identity(thread, thread_id, session_id):
    _require(isinstance(thread, dict) and _identity(thread_id) and thread.get("id") == thread_id,
             "Codex returned an unexpected native thread identity")
    session = thread.get("sessionId")
    _require(_identity(session) and (session_id is None or session == session_id)
             and thread.get("rootThreadId", session) == session,
             "Codex returned an incompatible session identity")
    _require(thread.get("ephemeral") is False, "Codex did not confirm a persistent conversation")
    fork = thread.get("forkedFromId")
    _require(fork is None or _identity(fork) and fork != thread_id, "Invalid native fork source")


def validate_root(thread, *, thread_id, session_id=None):
    """Validate a persisted root, also valid for an unloaded import candidate."""
    _validate_identity(thread, thread_id, session_id)
    source = thread.get("source")
    _require(native_parent(thread) is None and thread.get("attachedToThreadId") is None and (
        source in ("cli", "vscode", "exec", "appServer", "unknown") or
        isinstance(source, dict) and set(source) == {"custom"} and _identity(source["custom"])),
        "Expected a root native conversation")
    # The bridge does not request attachToSource. Both pinned versions make
    # the resulting persistent fork a new root and report forkedFromId.
    _require(thread["sessionId"] == thread_id, "Unexpected native session root")


def validate_child(thread, *, thread_id, parent, root, session_id=None):
    _validate_identity(thread, thread_id, session_id)
    source = thread.get("source")
    parent_thread = parent.get("thread_id")
    _require(isinstance(source, dict) and set(source) == {"subAgent"}
             and native_parent(thread) == parent_thread and thread_id != parent_thread
             and thread.get("attachedToThreadId") in (None, parent_thread)
             and parent.get("root_task_id", parent["id"]) == root["id"]
             and parent["project_id"] == root["project_id"]
             and thread_id != root.get("thread_id")
             and thread["sessionId"] == root.get("thread_id") == root.get("session_id") == parent.get("session_id")
             and thread.get("forkedFromId") in (None, parent_thread),
             "Native child does not belong to its recorded parent and session root")


@dataclass(frozen=True)
class Scope:
    task_id: str
    generation: int
    revision: int
    cwd: str
    project: str
    access: str
    profile: str
    reviewer: str
    fork_source: str | None
    provider: str
    session_id: str
    grant_id: object = field(default_factory=object)
    turn_defaults: tuple | None = None
    # None means that only the thread reviewer is known. A fresh turn/start
    # confirms the requested reviewer with no overrides. Later applied updates
    # belong to this grant alone and never come from a stored task projection.
    turn_overrides: dict | None = None
    queue_revision: int = 0

    def matches(self, settings):
        # 0.167.0 omits environments from ThreadSettings. A partial snapshot
        # cannot renew or preserve trust even when its visible fields agree.
        return (isinstance(settings, dict)
                and _profile(settings.get("activePermissionProfile"), self.profile)
                and settings.get("approvalPolicy") == "on-request"
                and reviewer_mode(settings.get("approvalsReviewer")) == self.reviewer
                and _path(settings.get("cwd"), self.cwd)
                and ("runtimeWorkspaceRoots" not in settings or _roots(settings["runtimeWorkspaceRoots"], self.project))
                and _environment(settings.get("environments"), self.cwd, self.project)
                and _sandbox(settings.get("sandboxPolicy"), self.access, self.project)
                and isinstance(settings.get("collaborationMode"), dict)
                and isinstance(settings["collaborationMode"].get("settings"), dict)
                and settings["collaborationMode"].get("mode") in ("default", "plan")
                and _identity(settings.get("model")) and settings.get("modelProvider") == self.provider)


@dataclass(frozen=True)
class Ingress:
    thread_id: str
    checkpoint: tuple[int, int, int]
    observation_only: bool
    needs_child_adoption: bool = False
    progress_epoch: int | None = None
    account_only: bool = False


@dataclass
class PendingUnarchive:
    candidate: dict | None
    guard: Callable[[], None] | None
    announced: bool = False


class SessionTrust:
    """The revision is the latest invalidation sequence for this thread only.

    Snapshotting the sequence before start/fork covers the interval before
    we know the new thread id. A later successful resume never makes a write
    captured under an earlier revision valid again.
    """

    def __init__(self, service):
        self.service = service
        self.sequence = 0
        # Broker-local, monotonic across reader restarts. No account identity
        # or authentication material belongs in a checkpoint.
        self.account_epoch = 0
        # Revoked owners must recheck current native visibility before a
        # fresh grant. A reader reconnect cannot itself discharge this check.
        self.account_checks = set()
        self.account_grants = set()
        self.live = {}
        self.revisions = {}
        self.unowned = {}
        self.discarded = 0
        self.incoming = {}
        self.changing = set()
        self.changing_models = {}
        # An active turn can outlive a settings grant. Retain only immutable
        # model input constraints, never permission or reviewer authority.
        self.turn_models = {}
        self.restoring = {}

    def reset(self):
        self.live.clear()
        self.revisions.clear()
        self.unowned.clear()
        self.discarded = 0
        self.incoming.clear()
        self.changing.clear()
        self.changing_models.clear()
        self.turn_models.clear()
        self.restoring.clear()
        self.service.loaded.clear()
        self.service.lifecycle.tool_progress.clear()

    def snapshot(self):
        return self.service.backend.generation, self.sequence, self.account_epoch

    def current(self, thread_id, snapshot):
        generation, sequence, account = snapshot
        revision = self.revisions.get(thread_id)
        if revision is None:
            revision = self.unowned.get(thread_id, self.discarded)
        return self.service.backend.generation == generation and account == self.account_epoch and revision <= sequence

    def current_request(self, request, task):
        thread_id = task.get("thread_id")
        return (thread_id == request["params"].get("threadId")
                and request.get("session_revision") == self.revisions.get(thread_id, 0))

    def check_epoch(self, account, *, sent=False):
        if account != self.account_epoch:
            raise BridgeError("Native account changed. Inspect the task and verify the account before continuing",
                              code="scope_unverified", uncertain=sent)

    def check_account(self, snapshot, *, sent=False):
        generation, _, account = snapshot
        self.check_epoch(account, sent=sent)
        backend = self.service.backend
        if generation != backend.generation or not backend.alive:
            raise BridgeError("Codex connection changed during scope verification; resume before continuing",
                              code="scope_unverified")

    def check(self, snapshot, thread_id):
        self.check_account(snapshot)
        if not self.current(thread_id, snapshot):
            raise BridgeError("Native thread changed during this operation; resume before continuing",
                              code="state_conflict")

    def _model_key(self, task):
        return (self.service.backend.generation, self.account_epoch, task["id"], task["thread_id"],
                task.get("session_id"), task.get("turn_id"), task["native_model_provider"])

    def grant(self, task):
        thread_id = task["thread_id"]
        if thread_id not in self.revisions and self.service.lifecycle.expire_requests(task["id"]):
            # A pre-verification observation never becomes a live challenge.
            self.service.lifecycle.answered(task["id"], task.get("turn_id"), blocking=False)
        revision = self.revisions.setdefault(thread_id, self.unowned.pop(thread_id, self.discarded))
        self.live[thread_id] = Scope(task["id"], task["verified_generation"], revision,
            task["native_cwd"], task["project"], task["access"], task["native_permission_profile"],
            task["approval_mode"], task.get("native_forked_from_id"), task["native_model_provider"],
            task["session_id"], turn_defaults=self.turn_models.get(self._model_key(task)))
        self.service.loaded.add(task["id"])
        self.account_grants.add(task["id"])
        self.account_checks.discard(task["id"])

    def turn_scope(self, task):
        scope = self.live.get(task.get("thread_id"))
        if (scope and scope.turn_defaults and scope.turn_defaults[0] == self.service.lifecycle.active_turn(task)
                and task["status"] in ("running", "waiting", "interrupting") and self.verified(task)):
            return scope

    def current_settings(self, task, *, for_update=False):
        scope = self.turn_scope(task)
        if not scope or not scope.turn_overrides:
            return {}
        return dict(scope.turn_overrides) if for_update else redact(scope.turn_overrides)

    def turn_guard(self, task, turn_id):
        """Fence a validated selection across asynchronous discovery and the native writer."""
        thread_id = task["thread_id"]
        scope = self.live.get(thread_id)

        def check():
            current = self.service.store.task_head(task["id"])
            if (not turn_id or self.service.lifecycle.active_turn(current) != turn_id
                    or current["status"] not in ("running", "waiting")):
                raise BridgeError("Current-turn changes require the active expected_turn_id", code="stale_turn")
            live = self.live.get(thread_id)
            if (not scope or not live or current.get("thread_id") != thread_id or not self.verified(current)
                    or live.grant_id is not scope.grant_id or live.turn_defaults is not scope.turn_defaults
                    or live.turn_overrides is not scope.turn_overrides):
                raise BridgeError("Current turn settings changed during validation. Inspect the task and retry.",
                                  code="state_conflict")
        check()
        return check

    def suspend_turn_model(self, task):
        """Once written, a lost or stale acknowledgement leaves the old settings unproved."""
        key = self._model_key(task)
        thread_id = task["thread_id"]
        scope = self.live[thread_id]
        cached = self.turn_models.pop(key, None)
        self.live[thread_id] = replace(scope, turn_defaults=None, turn_overrides=None)

        def refused():
            live = self.live.get(thread_id)
            if live and live.grant_id is scope.grant_id and live.turn_defaults is None:
                self.live[thread_id] = replace(live, turn_defaults=scope.turn_defaults, turn_overrides=scope.turn_overrides)
                if cached and len(self.turn_models) < 1024:
                    self.turn_models[key] = cached
        return refused

    def confirm_turn_model(self, task, turn_id, *, validated=None, overrides=None):
        """Bind an acknowledged start or a validated, applied update to this exact turn."""
        if (turn_id and turn_id == self.service.lifecycle.active_turn(task) and task["status"] in ("running", "waiting")
                and self.verified(task)):
            scope = self.live[task["thread_id"]]
            effective = {**(validated or task), **(overrides or {})}
            active = turn_id, effective["model"], effective["effort"], effective.get("service_tier")
            self.live[task["thread_id"]] = replace(scope, turn_defaults=active, turn_overrides=overrides or {})
            self.turn_models[self._model_key(task)] = active
            if len(self.turn_models) > 1024:
                del self.turn_models[next(iter(self.turn_models))]

    def active_model(self, task, *, changes=None, require_images=False, display=False):
        """A resume confirms thread defaults, never overrides held by a running turn."""
        scope = self.turn_scope(task)
        if not display and not (scope and scope.turn_overrides is not None):
            required = {"approval_mode"} if scope else {"model", "service_tier", "approval_mode"}
            if not changes or any(not changes.get(k) for k in required):
                missing = "reviewer" if scope else "model, service tier and reviewer"
                fields = "approval_mode" if scope else "model, service_tier (default clears it) and approval_mode"
                message = f"Cannot verify the active {missing}."
                if require_images:
                    message += " Cannot verify image support for this turn."
                follow_up = "Wait for completion or interrupt the turn before sending a follow-up."
                raise BridgeError(message, code="scope_unverified",
                    next_steps=[f"Use codex_settings with scope=current, the active expected_turn_id, {fields} "
                                "and a new operation_id.", follow_up],
                    details=recovery_guidance("codex_settings", f"{message} {follow_up}"))
            if not scope:
                # An explicit model selects its own effort. Do not inherit even
                # a matching thread model's next-turn effort after loss of proof.
                return {**task, "model": None, "effort": None, "service_tier": None, "approval_mode": None}
        if scope:
            _, model, effort, tier = scope.turn_defaults
            return {**task, "model": model, "effort": effort, "service_tier": tier, **(scope.turn_overrides or {})}
        return task

    def verified(self, task):
        service = self.service
        thread_id = task.get("thread_id")
        scope = self.live.get(thread_id)
        return bool(scope and scope.task_id == task["id"] and scope.session_id == task.get("session_id")
            and task["id"] in service.loaded
            and task["id"] not in service.protocol_quarantine and not task.get("deleted") and not task.get("archived")
            and service.backend.alive and scope.generation == service.backend.generation == task.get("verified_generation")
            and scope.revision == self.revisions.get(thread_id) and scope.access == task.get("access")
            and scope.profile == task.get("native_permission_profile", scope.profile)
            and scope.provider == task.get("native_model_provider", scope.provider)
            and scope.reviewer == reviewer_mode(task.get("approvals_reviewer")) == task.get("approval_mode"))

    @contextmanager
    def settings_change(self, task, values, candidate=None):
        # Notifications carry no request id. A snapshot repeating the old
        # reviewer while a change is in flight cannot validate the later ACK.
        key = (self.service.backend.generation, task["thread_id"])
        changing = any(name in values and values[name] != task.get(name) for name in ("access", "approval_mode"))
        if key in self.changing or key in self.changing_models:
            raise BridgeError("Another settings change is in progress", code="state_conflict")
        if changing:
            self.changing.add(key)
        if candidate and values.keys() & {"model", "effort", "service_tier"}:
            self.changing_models[key] = {k: candidate.get(k) for k in ("model", "effort", "service_tier")}
        try:
            yield
        finally:
            if changing:
                self.changing.discard(key)
            self.changing_models.pop(key, None)

    def _model_matches(self, scope, thread_id, settings):
        expected = self.changing_models.get((scope.generation, thread_id)) or self.service.store.task_head(scope.task_id)
        tier = expected.get("service_tier")
        return (settings["model"] == expected.get("model") and settings.get("effort") in (None, expected.get("effort"))
                and ("serviceTier" not in settings or settings["serviceTier"] == (None if tier == "default" else tier)))

    def invalidate(self, thread_id, reason, *, quarantine=False):
        service = self.service
        self.sequence += 1
        self.live.pop(thread_id, None)
        task = service.task_for_thread(thread_id)
        if not task or task.get("deleted"):
            # An unsolicited notification can arrive before creation returns
            # the new id. Retain a bounded window and fail older unknown-id
            # verifications closed if an entry had to be evicted.
            self.unowned.pop(thread_id, None)
            self.unowned[thread_id] = self.sequence
            if len(self.unowned) > 1024:
                self.discarded = self.unowned.pop(next(iter(self.unowned)))
            return
        self.revisions[thread_id] = self.sequence
        task_id = task["id"]
        service.loaded.discard(task_id)
        service.protocol_epochs[task_id] = service.protocol_epochs.get(task_id, 0) + 1
        if quarantine:
            service.protocol_quarantine.add(task_id)
        service.native_observations.pop(task_id, None)
        for key in list(service.file_proposals):
            if key[1] == thread_id:
                service.file_proposals.pop(key, None)
        service.lifecycle.invalidate_session(task, reason, quarantine=quarantine)

    def _account_changed(self):
        service = self.service
        self.account_epoch += 1
        self.turn_models.clear()
        # A close or reader restart can retire a live grant before the
        # switch. Also protect work surviving a broker restart, including
        # claims awaiting a complete native observation.
        affected, self.account_grants = self.account_grants, set()
        self.live.clear()
        service.loaded.clear()
        service.file_proposals.clear()
        service.lifecycle.tool_progress.clear()
        service.dependencies.turns.clear()
        service.native_observations.clear()
        service.deletion_requests.clear()
        affected.update(t["id"] for _, t in service.store.records(
            "tasks", light=True, visible=True, recovery=True) if not t.get("archived"))
        # Also retire requests observed before their first verified grant.
        # A switch cannot answer them, stop a turn, or attest to inactivity.
        pending = {r["task_id"] for _, r in service.store.records(
            "requests", statuses=("pending", "answering"), light=True)}
        if not affected and not pending:
            return
        with service.observing_claims(), service.store.transaction():
            for task_id in affected | pending:
                task = service.store.task_head(task_id)
                if task.get("deleted") or not task.get("thread_id"):
                    continue
                self.account_checks.add(task_id)
                blocked = not task.get("archived") and (
                    task["status"] in ACTIVE or task_id in pending or bool(service.store.claims(task_id=task_id)))
                self.invalidate(task["thread_id"], "native_account_changed", quarantine=blocked)

    def on_ingress(self, message):
        """Fence before an earlier callback can delay delivery of this event."""
        method, params = message.get("method"), message.get("params")
        if method in ("account/updated", "account/login/completed") and "id" not in message:
            # Mark as consumed here so receive() also works with direct
            # adapters, without applying a queued switch to a newer grant.
            self.incoming[id(message)] = None
            if isinstance(params, dict):
                if method == "account/login/completed" and params.get("success") is False:
                    return
                if (method == "account/updated" and params.get("reason") == "workspaceRoutingReady"
                        and native_supports(self.service.backend, method, "reason") and not native_message_error(message)):
                    return  # The reviewed protocol explicitly guarantees the same owner.
            self._account_changed()
            return
        if not isinstance(params, dict):
            return
        thread = params.get("thread")
        thread_id = params.get("threadId") or (thread.get("id") if isinstance(thread, dict) else None)
        if not _identity(thread_id):
            return
        item = params.get("item")
        proposal = (method == "item/fileChange/patchUpdated" or method == "item/started"
                    and isinstance(item, dict) and item.get("type") == "fileChange")
        if "id" not in message:
            if (method == MCP_TOOL_PROGRESS or method in ("item/started", "item/completed")
                    and isinstance(item, dict) and item.get("type") == "mcpToolCall"):
                # An older item or notice cannot inherit a later grant. An
                # unknown child still follows normal item discovery, but this
                # observation alone establishes no live progress binding.
                scope = self.live.get(thread_id)
                epoch = self.account_epoch if scope and scope.task_id in self.service.loaded else None
                self.incoming[id(message)] = Ingress(thread_id, self.snapshot(), False, progress_epoch=epoch)
                return
            if method == "thread/unarchived":
                pending = self.restoring.get((self.service.backend.generation, thread_id))
                if pending:
                    pending.announced = True
                    if pending.candidate:
                        # This event has no lineage. Only a matching reply can
                        # commit a legacy fork's unarchive and source together.
                        self.incoming[id(message)] = Ingress(thread_id, self.snapshot(), True)
                        return
                self.incoming[id(message)] = Ingress(thread_id, self.snapshot(), False, account_only=True)
                return
            if method == "thread/queue/changed":
                scope = self.live.get(thread_id)
                if scope:
                    self.live[thread_id] = replace(scope, queue_revision=scope.queue_revision + 1)
            if method == "thread/settings/updated":
                scope = self.live.get(thread_id)
                settings = params.get("threadSettings")
                if (not scope or (scope.generation, thread_id) in self.changing
                        or not scope.matches(settings) or not self._model_matches(scope, thread_id, settings)):
                    self.invalidate(thread_id, "native_settings_changed")
            elif method == "thread/closed" or (method == "thread/status/changed" and (
                    not isinstance(params.get("status"), dict) or params["status"].get("type") == "notLoaded")):
                self.invalidate(thread_id, "native_thread_closed")
            elif method != "thread/started" and not proposal:
                # A queued turn can otherwise start discovery of a child
                # under a newer account. Ordinary per-thread revocations
                # must still allow the worker to record terminal events.
                if isinstance(method, str):
                    self.incoming[id(message)] = Ingress(thread_id, self.snapshot(), False, account_only=True)
                return
        # An existing owner can lack a revision before its first verification
        # on this connection. A delayed request must never inherit that grant.
        # A genuinely unseen child still needs discovery and verified adoption.
        observation_only = needs_child_adoption = False
        if "id" in message or proposal:
            owner = self.service.task_for_thread(thread_id)
            needs_child_adoption = owner is None
            observation_only = (thread_id in self.revisions and thread_id not in self.live
                                or owner is not None and not self.verified(owner))
        # The event budget bounds this map. Discard removes an evicted display
        # notice and disconnect clears any entries the worker couldn't consume.
        self.incoming[id(message)] = Ingress(thread_id, self.snapshot(), observation_only, needs_child_adoption)

    def discard(self, message):
        self.incoming.pop(id(message), None)

    def transfer(self, message, marker):
        """Keep a compacted gap in its original reader and account."""
        source = self.incoming.get(id(message))
        target = self.incoming.get(id(marker))
        if target and (not source or target.checkpoint[::2] != source.checkpoint[::2]):
            return False
        self.discard(message)
        if source and not target:
            self.incoming[id(marker)] = source
        return True

    def account_stale(self, ingress):
        return bool(ingress and (ingress.checkpoint[0] != self.service.backend.generation
                                 or ingress.checkpoint[2] != self.account_epoch))

    def stale(self, ingress):
        if ingress.account_only:
            return self.account_stale(ingress)
        return (not self.current(ingress.thread_id, ingress.checkpoint)
                or ingress.observation_only and ingress.thread_id in self.revisions)

    def receive(self, message):
        if id(message) not in self.incoming:
            self.on_ingress(message)  # Direct adapters without a reader queue.
        return self.incoming.pop(id(message), None)

    def write_guard(self, message):
        method, params = message.get("method"), message.get("params")
        thread_id = params.get("threadId") if isinstance(params, dict) else None
        if not thread_id and method not in ("thread/list", "thread/start"):
            return None
        snapshot = self.snapshot()
        if not thread_id or method.endswith(("/list", "/get", "/read")):
            # A new root has no threadId yet. An opaque listing position
            # must never be sent under a different account.
            return lambda: self.check_account(snapshot)
        return lambda: self.check(snapshot, thread_id)

    def observe_read(self, thread):
        thread_id = thread["id"]
        scope = self.live.get(thread_id)
        if not scope:
            return
        try:
            self.validate_owned(self.service.store.task_head(scope.task_id), thread, metadata_only=True)
        except BridgeError as exc:
            self.service.quarantine_reply("thread/read", thread_id, str(exc))
            return
        if thread["status"]["type"] == "notLoaded":
            self.invalidate(thread_id, "native_thread_closed")
        elif (thread.get("modelProvider") != scope.provider or not _path(thread.get("cwd"), scope.cwd)
                or not _environment(thread.get("environments"), scope.cwd, scope.project)):
            self.invalidate(thread_id, "native_settings_changed")

    @contextmanager
    def unarchive_candidate(self, task, snapshot, candidate):
        """Share one expectation with the native reader, never a trusted grant."""
        key = snapshot[0], task["thread_id"]

        def guard():
            self.check(snapshot, task["thread_id"])
            current = self.service.store.task_head(task["id"])
            _require(current["revision"] == task["revision"] and current["thread_id"] == task["thread_id"]
                     and current.get("archived") and not current.get("deleted"),
                     "The archived import changed during verification")

        if candidate:
            guard()
        _require(key not in self.restoring, "An unarchive for this native conversation is already pending")
        pending = PendingUnarchive(candidate, guard if candidate else None)
        self.restoring[key] = pending
        try:
            yield pending
        finally:
            if self.restoring.get(key) is pending:
                del self.restoring[key]

    def reply_error(self, method, thread):
        owner = self.service.task_for_thread(thread["id"])
        if not owner:
            return "Codex acknowledged an unowned conversation"
        try:
            pending = self.restoring.get((self.service.backend.generation, thread["id"]))
            if method == "thread/unarchive" and pending and pending.candidate:
                task = pending.candidate
                pending.guard()
                _require(owner["id"] == task["id"] and thread["status"]["type"] in ("idle", "notLoaded"),
                         "Codex did not restore the expected stopped conversation")
                self.validate_owned(task, thread)
            else:
                self.validate_owned(owner, thread, metadata_only=True)
        except BridgeError as exc:
            return str(exc)
        return None

    def _fork_source(self, task, metadata_only):
        if metadata_only:
            scope = self.live.get(task["thread_id"])
            if scope and scope.task_id == task["id"]:
                return scope.fork_source
            # Historical indexed projections predate the native fork key.
            # Fetch only the lineage columns without decoding the task body.
            fork, source = self.service.store.db.execute("""
                SELECT json_extract(data,'$.native_forked_from_id'), json_extract(data,'$.forked_from_task_id')
                FROM tasks WHERE id=?""", (task["id"],)).fetchone()
        else:
            fork, source = task.get("native_forked_from_id"), task.get("forked_from_task_id")
        if source and not fork:
            return self.service.store.task_head(source)["thread_id"]
        return fork

    def validate_owned(self, task, thread, *, metadata_only=False):
        _require(isinstance(thread, dict) and _path(thread.get("cwd"), task.get("native_cwd", task["project"])),
                 "Codex returned an unexpected working directory")
        if task.get("native_child"):
            parent = self.service.store.task_head(task["parent_task_id"])
            root = self.service.store.task_head(task["root_task_id"])
            validate_child(thread, thread_id=task["thread_id"], parent=parent, root=root, session_id=task.get("session_id"))
        else:
            validate_root(thread, thread_id=task["thread_id"], session_id=task.get("session_id"))
            _require(thread.get("forkedFromId") == self._fork_source(task, metadata_only),
                     "Codex returned an unexpected native fork source")

    def verify(self, task, result, snapshot, *, create=False, fork=None, require_stopped=False, catalog=None):
        """Return complete trusted fields without changing the task or its owner."""
        thread = result.get("thread") if isinstance(result, dict) else None
        thread_id = thread.get("id") if isinstance(thread, dict) else None
        expected = task.get("thread_id")
        if expected:
            self.check(snapshot, expected)
        try:
            if create or fork is not None:
                validate_root(thread, thread_id=thread_id)
                self.check(snapshot, thread_id)
                _require(self.service.task_for_thread(thread_id) is None, "Codex returned an already owned thread")
                _require(thread.get("forkedFromId") == (fork["thread_id"] if fork else None),
                         "Codex returned an unexpected native fork source")
            else:
                self.validate_owned(task, thread)
            status = thread.get("status")
            _require(isinstance(status, dict) and status.get("type") in ("idle", "active")
                     and (not (create or fork or require_stopped) or status["type"] == "idle"),
                     "Codex did not confirm a suitable loaded thread state")
            direct = thread.get("canAcceptDirectInput")
            _require((direct is None or type(direct) is bool) and not (require_stopped and direct is False),
                     "Invalid native input capability")
            _require(_identity(result.get("model")) and _identity(result.get("modelProvider"))
                     and (result.get("reasoningEffort") is None or _identity(result["reasoningEffort"])),
                     "Codex returned incomplete model settings")
            expected_provider = catalog.provider_id if catalog else task.get("native_model_provider", result["modelProvider"])
            _require(thread.get("modelProvider") == result["modelProvider"] == expected_provider,
                     "Codex did not confirm the saved provider. Restore it and inspect the conversation before continuing")
            _require(result["model"] == task["model"] and thread.get("model") in (None, result["model"])
                     and result.get("reasoningEffort") in (None, task["effort"])
                     and result.get("serviceTier") == task.get("service_tier"),
                     "Codex did not confirm the selected model, effort and service tier")
            cwd, project = task.get("native_cwd", task["project"]), task["project"]
            profile = self.service.backend.profile(task["access"])
            _require(_profile(result.get("activePermissionProfile"), profile),
                     "Codex did not confirm the required permission profile; refusing to start work")
            _require(_sandbox(result.get("sandbox"), task["access"], project),
                     "Codex returned an incompatible sandbox policy")
            _require(_path(result.get("cwd"), cwd) and _path(thread.get("cwd"), cwd),
                     "Codex returned an unexpected working directory")
            _require(_roots(result.get("runtimeWorkspaceRoots"), project),
                     "Codex did not confirm the exact project workspace roots")
            _require(_environment(thread.get("environments"), cwd, project),
                     "Codex did not confirm the local execution environment and its workspace roots")
            _require(result.get("approvalPolicy") == "on-request", "Codex did not preserve the requested approval policy")
            mode = reviewer_mode(result.get("approvalsReviewer"))
            _require(mode and requested_mode(task) in ("inherit", mode),
                     "Codex did not confirm a recognized and permitted approval reviewer")
            if catalog:
                catalog.permit(task["access"], mode, result["model"])
            return {"native_cwd": result["cwd"], "verified_generation": snapshot[0],
                "native_model_provider": result["modelProvider"],
                "native_permission_profile": profile, "native_approval_policy": result["approvalPolicy"],
                "approval_mode": mode, "approvals_reviewer": REVIEWERS[mode], "can_accept_direct_input": direct,
                "native_status": status, "session_id": thread["sessionId"],
                **({"native_forked_from_id": thread["forkedFromId"]} if thread.get("forkedFromId") else {})}
        except BridgeError as exc:
            if expected and exc.code == "scope_unverified":
                self.service.quarantine_reply("thread/fork" if fork else "thread/resume", expected, str(exc))
            raise
