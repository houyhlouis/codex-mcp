"""Provider-bound model discovery, session admission and input validation."""

import asyncio
import hashlib
import json
import secrets
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import sessions
from .backend import NativeCompatibilityError, OptionalCapabilityUnavailable, RpcError
from .contract import REVIEWED_FIELD_LIMITS, native_reply_error, native_supports, parse_codex_version
from .operation_contracts import OPERATIONS
from .security import BridgeError, redact


RESTART = "Restart model discovery with the same scope and without a cursor."
RESTORE = "Restore the saved provider in Codex or ask an administrator to check managed requirements."
RECOVERY = "Inspect saved history or interrupt an active turn by its exact ID."
UPGRADE = "Use Codex 0.180.0 for provider-specific model discovery and restart the broker."


def unavailable(reason, step=RESTORE):
    return BridgeError(reason, code="scope_unverified", uncertain=False, next_steps=[step, RECOVERY])


def provider(value):
    if not sessions._identity(value):
        raise unavailable("Codex did not identify a usable model provider.")
    return value


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).digest()


def _expired():
    return BridgeError("Model cursor expired or its scope changed. " + RESTART, code="cursor_expired",
                       details={"cursor_kind": "models", "resume_cursor": None}, next_steps=[RESTART])


def _invalid(field):
    return BridgeError("Codex returned an invalid " + field + ". " + RESTART,
                       code="native_protocol_incompatible", uncertain=False, next_steps=[RESTART])


def _conflict(field):
    raise unavailable(f"Managed Codex requirements block this selection ({field}).")


def _configured(config):
    # Both reviewed config/read responses encode the native OpenAI default
    # as null. An absent field cannot verify even that default.
    if "model_provider" not in config:
        raise unavailable("Codex did not report its configured provider.")
    return "openai" if config["model_provider"] is None else provider(config["model_provider"])


def _can_use_default(backend):
    """An unscoped lookup is safe only for a peer without provider selection."""
    field = "model/list.modelProvider"
    observed = getattr(backend, "compatibility", {}) or {}
    if field in observed.get("unavailable_optional_fields", ()):
        return False
    try:
        pin = parse_codex_version(backend.version).version
    except ValueError:
        return False
    return pin not in REVIEWED_FIELD_LIMITS or field in REVIEWED_FIELD_LIMITS[pin]


async def _read(backend, method, params, guard):
    guard()
    try:
        result = await backend.call(method, params, before_send=guard)
    except OptionalCapabilityUnavailable:
        raise
    except RpcError as error:
        # Neither configuration nor a native error can safely be echoed. In
        # particular, a rejected provider can carry model or endpoint details.
        if error.provider_failure:
            error.method = method
            raise
        refusal = RpcError({"code": error.error.get("code")}, message=f"Codex refused {method}.",
                           next_steps=[RESTORE, RECOVERY])
        refusal.method = method  # Preserve the read-only delivery classification.
        raise refusal from None
    except NativeCompatibilityError:
        raise _invalid("model page or cursor" if method == "model/list" else "model configuration") from None
    guard()
    if native_reply_error(method, params, {"result": result}):
        raise _invalid("model page or cursor" if method == "model/list" else "model configuration")
    return result


@dataclass(frozen=True)
class Context:
    """One account, native generation, verified provider and effective policy."""
    service: object
    checkpoint: tuple
    thread_id: str | None
    thread_status: str | None
    provider_id: str
    scoped: bool
    fingerprint: bytes
    project_config: bytes
    defaults: tuple
    policy: dict
    owner_guard: Callable[[], None] | None

    def check(self):
        if self.thread_id:
            self.service.trust.check(self.checkpoint, self.thread_id)
        else:
            self.service.trust.check_account(self.checkpoint)
        if self.owner_guard:
            self.owner_guard()
        if self.scoped and not native_supports(self.service.backend, "model/list", "modelProvider"):
            raise unavailable("Codex cannot verify this provider's catalog.", UPGRADE)

    async def confirm_config(self, cwd):
        reply = await _read(self.service.backend, "config/read", {"cwd": cwd, "includeLayers": False}, self.check)
        if _digest(reply["config"]) != self.project_config:
            raise unavailable("The effective project configuration changed during model selection.", RESTART)
        return reply["config"]

    def permit(self, access, mode, model=None):
        requirements = self.policy
        reviewers = requirements.get("allowedApprovalsReviewers")
        if reviewers is not None:
            allowed = {sessions.reviewer_mode(r) for r in reviewers} - {None}
            if not allowed or (mode != "inherit" and mode not in allowed):
                _conflict("allowedApprovalsReviewers")
        if mode == "ask" and model and model in ((requirements.get("autoReview") or {}).get("requiredOnModels") or ()):
            _conflict("autoReview.requiredOnModels")
        for field, value in (("allowedApprovalPolicies", "on-request"),
                             ("allowedSandboxModes", "read-only" if access == "read" else "workspace-write")):
            if requirements.get(field) is not None and value not in requirements[field]:
                _conflict(field)
        profiles = requirements.get("allowedPermissionProfiles")
        if profiles is not None and profiles.get(self.service.backend.profile(access)) is not True:
            _conflict("allowedPermissionProfiles")

    async def page(self, cursor=None, limit=100):
        params = {"cursor": cursor, "limit": limit}
        if self.scoped:
            params["modelProvider"] = self.provider_id
        result = await _read(self.service.backend, "model/list", params, self.check)
        after = result.get("nextCursor")
        if after is not None:
            maximum = OPERATIONS["codex_models"].properties["cursor"]["maxLength"]
            if not after or len(after) > maximum or after == cursor or redact(after) != after:
                raise _invalid("model page or cursor")
            try:
                after.encode("utf-8")
            except UnicodeEncodeError:
                raise _invalid("model page or cursor") from None
        for row in result["data"]:
            if (not sessions._identity(row["model"]) or not sessions._identity(row["id"])
                    or any(value not in ("text", "image", "audio") for value in row.get("inputModalities", []))):
                raise _invalid("model page or cursor")
        return result

    async def choose(self, model=None, effort=None, tier=None, *, images=False, queued_task=None):
        def invalid(message):
            return BridgeError(message, code="invalid_arguments", details={"recovery_action": "discover_models"})

        cursor, seen = None, set()
        for _ in range(100):
            page = await self.page(cursor)
            cursor = page.get("nextCursor")
            if cursor is not None:
                position = _digest(cursor)
                if position in seen:
                    break
                seen.add(position)
            selected = next((m for m in page["data"]
                             if (model in (m["id"], m["model"]) if model else m["isDefault"])), None)
            if selected is not None:
                chosen_effort = effort or selected["defaultReasoningEffort"]
                if chosen_effort not in [e["reasoningEffort"] for e in selected["supportedReasoningEfforts"]]:
                    raise invalid("Unsupported reasoning effort for this model.")
                if tier not in (None, "default") and tier not in [x["id"] for x in selected.get("serviceTiers", [])]:
                    raise invalid("Service tier is not offered for this model. Select a supported tier or clear it with default.")
                modalities = selected.get("inputModalities", ("text", "image"))
                if "text" not in modalities or images and "image" not in modalities:
                    raise invalid("This model does not accept the requested text or image input.")
                if queued_task is not None and "image" not in modalities:
                    # Native Codex can consume the queue automatically, without
                    # a bridge queue/start at which to recheck compatibility.
                    queue = await self.service.native_pages("thread/queue/list", self.thread_id)
                    self.check()
                    pending = queued_task.get("queue_reservation") or {}
                    if (queued_task.get("queue_uncertain") or pending and not any(
                            isinstance(entry, dict) and entry.get("clientUserMessageId") == pending.get("id")
                            for entry in queue)):
                        raise self.service.resources.queue_conflict()
                    for entry in queue:
                        inputs = entry.get("input") if isinstance(entry, dict) else None
                        if (not isinstance(inputs, list) or not inputs or entry.get("threadId", self.thread_id) != self.thread_id
                                or any(not isinstance(item, dict)
                                or item.get("type") not in ("text", "skill", "mention") for item in inputs)):
                            raise invalid("The new model cannot be verified for queued input. "
                                          "Review queued images and other attachments before changing models.")
                return selected["model"], chosen_effort
            if cursor is None:
                raise invalid("Model is not in the visible Codex catalog.")
        raise BridgeError("Model catalog pagination did not terminate", code="invalid_arguments")

    async def validate(self, task, *, model=None, effort=None, tier=None, images=False, mode=None, access=None,
                       check_queue=False):
        selected = await self.choose(model or task["model"],
            effort or (None if model and model != task["model"] else task["effort"]),
            task.get("service_tier") if tier is None else tier, images=images,
            queued_task=task if check_queue else None)
        self.permit(access or task["access"], mode or task["approval_mode"], selected[0])
        return selected


async def _configuration(backend, cwd, guard, *, bind_default):
    # These observations are independent. Join every read before returning
    # or failing, and validate the complete set before selecting any catalog.
    requests = []
    if cwd is None or bind_default:
        requests.append(("config/read", {"includeLayers": False}))
    if cwd is not None:
        requests.append(("config/read", {"includeLayers": False, "cwd": str(cwd)}))
    requests.append(("configRequirements/read", None))
    replies = await asyncio.gather(*(_read(backend, method, params, guard) for method, params in requests),
                                   return_exceptions=True)
    guard()
    for reply in replies:
        if isinstance(reply, BaseException):
            raise reply
    return replies[0]["config"], replies[-2]["config"], replies[-1]["requirements"] or {}


async def context(service, *, task=None, cwd=None, thread=None, owner_guard=None, discovery=False):
    """Only an owned task, verified native thread or native configuration supplies scope."""
    await service.ensure_backend(passive=service.current_operation.get() is None)
    backend, checkpoint = service.backend, service.trust.snapshot()
    thread_id = task["thread_id"] if task else thread["id"] if thread else None

    def guard():
        if thread_id:
            service.trust.check(checkpoint, thread_id)
        else:
            service.trust.check_account(checkpoint)
        if owner_guard:
            owner_guard()

    if task:
        cwd = task.get("native_cwd", task["project"])
        if not service.trust.verified(task):
            # This includes old tasks that predate persisted provider IDs.
            guard()
            try:
                result = await backend.call("thread/read", {"threadId": thread_id, "includeTurns": False},
                                            before_send=guard)
            except OptionalCapabilityUnavailable:
                raise
            except RpcError as error:
                guard()
                # This read now precedes thread/resume. Keep the same owner,
                # safe recovery advice and observation-only receipt on failure.
                failure = error if error.provider_failure else service.unavailable_conversation(task, error)
                failure.ids.update(task_id=task["id"], thread_id=thread_id)
                failure.method = "thread/read"
                raise failure from None
            guard()
            thread = result.get("thread")
            service.trust.validate_owned(task, thread)
    saved = provider(thread.get("modelProvider")) if thread else None
    if task:
        expected = task.get("native_model_provider")
        if saved and expected is not None and saved != expected:
            raise unavailable("The verified conversation provider changed. Check the saved thread.")
        saved = saved or provider(expected)
    supported = native_supports(backend, "model/list", "modelProvider")
    # Only the floor needs to compare its unscoped reader's default with
    # the project or saved provider. Public cursors bind both configurations.
    current, project, policy = await _configuration(backend, cwd, guard, bind_default=discovery or not supported)
    default = _configured(current)
    selected = saved or _configured(project)
    # 0.167.0 silently ignores modelProvider. A named option refusal on a
    # newer peer must never cause a retry against its unscoped default.
    if not supported and (selected != default or not _can_use_default(backend)):
        raise unavailable("Codex cannot verify this provider's catalog.", UPGRADE)
    if policy.get("allowLocal", True) is not True:
        _conflict("allowLocal")
    if policy.get("modelProvider") not in (None, selected):
        _conflict("modelProvider")
    allowed = policy.get("allowedModelProviders")
    if allowed is not None and (not isinstance(allowed, list) or not all(sessions._identity(p) for p in allowed)
                                or selected not in allowed):
        _conflict("allowedModelProviders")
    managed = (policy.get("models") or {}).get("newThread") or {}
    defaults = (project.get("model") or managed.get("model"),
                project.get("model_reasoning_effort") or managed.get("modelReasoningEffort"),
                project.get("service_tier") or managed.get("serviceTier"))
    fingerprint = _digest((backend.generation, backend.version, checkpoint[2], selected, supported,
                           thread_id, current, project, policy))
    status = thread.get("status") if thread else None
    return Context(service, checkpoint, thread_id, status.get("type") if isinstance(status, dict) else None,
                   selected, supported, fingerprint, _digest(project), defaults,
                   {k: policy[k] for k in ("allowedApprovalsReviewers", "allowedApprovalPolicies", "allowedSandboxModes",
                       "allowedPermissionProfiles", "autoReview") if k in policy}, owner_guard)


async def check_execution(service, task):
    catalog = await context(service, task=task)
    await catalog.validate(task)


@dataclass(frozen=True)
class Position:
    expires: float
    owner: bytes
    catalog: bytes
    native_cursor: str
    page: int
    checkpoint: bytes


class ModelPages:
    """Small broker-local cursor vault. Native positions can fill the entire input limit."""
    LIMIT = 128
    MAX_BYTES = 2 * 1024 * 1024
    TTL = 300

    def __init__(self):
        self.positions = {}
        self.size = 0

    def _forget(self, key):
        self.size -= sys.getsizeof(self.positions.pop(key).native_cursor)

    async def read(self, service, task_id=None, cursor=None, limit=100):
        from .native_sessions import account_guard
        from .skill_catalog import Scope
        now = time.monotonic()
        for key, entry in list(self.positions.items()):
            if entry.expires <= now:
                self._forget(key)
        previous = self.positions.get(cursor)
        if cursor is not None and (not previous or not service.backend.alive):
            raise _expired()
        owner = Scope.capture(service, task_id=task_id) if task_id else None
        if owner and not owner.owner.get("thread_id"):
            raise BridgeError("This task has no saved Codex conversation.", code="state_conflict")
        await service.ensure_backend(passive=True)
        binding = _digest((service.store.scan_identity(), service.backend.generation, service.trust.account_epoch,
                           task_id, limit, (owner.identity, owner.owner) if owner else None))
        if previous and previous.owner != binding:
            raise _expired()
        task = service.task(task_id) if owner else None
        check_owner = owner.bind(service) if owner else None
        visibility = await account_guard(service, task, service.trust.snapshot()) if task else None

        def guard():
            if check_owner:
                check_owner()
            if visibility:
                visibility()

        scope = await context(service, task=task, owner_guard=guard, discovery=True)
        if previous and (previous.catalog != scope.fingerprint or previous.expires <= time.monotonic()):
            raise _expired()
        result = await scope.page(previous.native_cursor if previous else None, limit)
        after = result.get("nextCursor")
        if after is None:
            return result
        page = previous.page + 1 if previous else 1
        digest = _digest(after)
        if previous and digest == previous.checkpoint:
            raise _invalid("model page or cursor")
        checkpoint = digest if page & (page - 1) == 0 else previous.checkpoint
        # Retries can reuse an unexpired position. Issuing the same native
        # position later must never revive a stale public token.
        for token, entry in self.positions.items():
            if (entry.owner == binding and entry.catalog == scope.fingerprint and entry.page == page
                    and entry.native_cursor == after and entry.checkpoint == checkpoint and entry.expires > time.monotonic()):
                return {**result, "nextCursor": token}
        token = "models:" + secrets.token_urlsafe(24)
        while len(self.positions) >= self.LIMIT or self.size + sys.getsizeof(after) > self.MAX_BYTES:
            self._forget(next(iter(self.positions)))
        self.positions[token] = Position(time.monotonic() + self.TTL, binding, scope.fingerprint, after, page, checkpoint)
        self.size += sys.getsizeof(after)
        return {**result, "nextCursor": token}
