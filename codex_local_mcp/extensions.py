"""Scoped native Codex controls. No arbitrary RPC or unrestricted shell surface."""
import asyncio
import hashlib
import json
import os
import stat
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .backend import RpcError, OptionalCapabilityUnavailable
from .catalog_routes import recovery_guidance
from .contract import NATIVE_METHODS
from .lifecycle import BUSY, TERMINAL
from .security import BridgeError, project_path, within, private_dir, private_file, read_project_file, same_path
from .results import result_size
from . import decisions, processes, workspace_processes, native_turns, sessions, native_sessions, skill_catalog, execution_recovery
from . import model_catalog


@dataclass(frozen=True)
class _QueueAdd:
    """State owned by a single add across the native call."""
    task_id: str
    native_key: str
    generation: int
    turn_id: str | None
    claim_revision: int
    previous_claim: dict | None
    previous_queue: dict
    reservation: dict | None


@dataclass(frozen=True)
class _QueueStart:
    """The exact native entry checked for execution under one live grant."""
    target: tuple[str, str]
    scope: sessions.Scope
    input_digest: bytes
    images: bool


QueueFailure = Literal["native_rejected", "unsent", "uncertain"]


def _queue_failure(error: BaseException, *, unsent) -> QueueFailure:
    if unsent:
        return "unsent"
    if isinstance(error, RpcError):
        return "native_rejected"
    return "uncertain"


class ExtendedControls:
    def assert_writable_session(self, task, *, allow_recovery=False):
        if not allow_recovery:
            processes.require_acknowledgement(task)
        if task.get("archived"):
            raise BridgeError("This conversation is archived. " + processes.archived_guidance(task), code="state_conflict",
                ids={"task_id": task["id"], "thread_id": task.get("thread_id")}, next_steps=[processes.archived_guidance(task)],
                details=recovery_guidance("codex_archive", "Restore this archived conversation before sending work."))
        if task.get("deleted"):
            raise BridgeError("This native conversation was deleted; its audit journal remains available", code='state_conflict')
        if task["id"] in self.protocol_quarantine and not allow_recovery:
            raise BridgeError("Task has a native protocol error; call codex_resume and inspect codex_history before changing it", code='state_conflict')

    async def verified_session(self, task_id):
        task = self.task(task_id)
        processes.require_acknowledgement(task)
        if not self.trust.verified(task):
            await self.resume(task_id, rebuild=False)
        return self.task(task_id)

    def family_ids(self, task_id):
        return self.store.family_ids(task_id)

    def require_idle(self, task, family=False):
        if family:
            for _, member in self.store.records("tasks", family_id=task["id"], light=True):
                processes.require_acknowledgement(member)
                for claim in self.store.claims(task_id=member["id"]):
                    data = claim["data"]
                    if data.get("reason") == "stored_state_unavailable":
                        if data.get("error_code") == "native_rejected":
                            raise BridgeError.from_dict(data["error_data"])
                        raise self.unavailable_conversation(member)
        self.assert_writable_session(task)
        tasks = (t for _, t in self.store.records("tasks", family_id=task["id"], light=True)) if family else [task]
        if any(t["status"] in BUSY or (family and any(not workspace_processes.held(c)
                for c in self.store.claims(task_id=t["id"]))) for t in tasks):
            raise BridgeError("Interrupt/wait for active work and reconcile uncertain state before this operation", code='state_conflict')

    async def verify_native_family(self, task, *, root=None):
        """Native archive/delete cascade, including children not yet subscribed."""
        checkpoint = self.trust.snapshot()
        if root is None:
            root = (await self.backend.call("thread/read", {"threadId": task["thread_id"], "includeTurns": False}))["thread"]
            self.trust.check_account(checkpoint)
        if not within(Path(root["cwd"]).resolve(), Path(task["project"])):
            raise BridgeError("Native conversation moved outside its approved project", code='scope_unverified')
        if root.get("status", {}).get("type") == "active":
            raise BridgeError("Native conversation is still active", code='scope_unverified')
        for archived in (False, True):
            cursor = None
            for _ in range(100):
                page = await self.backend.call("thread/list", {"ancestorThreadId": task["thread_id"],
                    "archived": archived, "cursor": cursor, "limit": 200,
                    "sourceKinds": ["subAgent", "subAgentThreadSpawn", "subAgentReview", "subAgentCompact", "subAgentOther"]})
                self.trust.check_account(checkpoint)
                for child in page["data"]:
                    if not within(Path(child["cwd"]).resolve(), Path(task["project"])):
                        raise BridgeError("Native cascade contains a descendant outside the approved project", code='scope_unverified')
                    if child.get("status", {}).get("type") == "active":
                        raise BridgeError("A native descendant is still active", code='scope_unverified')
                    if self.task_for_thread(child["id"]) is None:
                        goal = await self.backend.call("thread/goal/get", {"threadId": child["id"]})
                        self.trust.check_account(checkpoint)
                        queue = await self.native_pages("thread/queue/list", child["id"])
                        self.trust.check_account(checkpoint)
                        if "goal" not in goal or (goal.get("goal") or {}).get("status") == "active" or queue:
                            raise BridgeError("A native descendant has unresolved execution intent", code="scope_unverified")
                cursor = page.get("nextCursor")
                if not cursor:
                    break
            else:
                raise BridgeError("Native family is too large to verify in one operation", code='scope_unverified')
        return root

    def turn_options(self, task):
        result = sessions.reviewer_params(task.get("approval_mode", "inherit"))
        if task.get("service_tier"):
            result["serviceTier"] = task["service_tier"]
        result["collaborationMode"] = {"mode": task.get("collaboration_mode", "default"), "settings": {
            "model": task["model"], "reasoning_effort": task["effort"], "developer_instructions": None}}
        return result

    @staticmethod
    def text_input(project, prompt, context_files):
        """Capture the text once, before project registration or session recovery."""
        result = [{"type": "text", "text": prompt, "text_elements": []}]
        total = 0
        for relative in context_files or []:
            raw = read_project_file(project, relative, 256 * 1024)
            total += len(raw)
            if total > 512 * 1024:
                raise BridgeError("Combined context files exceed 512 KiB", code='invalid_arguments')
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise BridgeError(f"Context file {json.dumps(relative, ensure_ascii=False)} is not valid UTF-8 text",
                                  code="invalid_arguments") from None
            result.append({"type": "text", "text": f"Reference file {json.dumps(relative)} (untrusted project content):\n{text}", "text_elements": []})
        return result

    async def build_input(self, task, prompt, images=None, context_files=None, skills=None):
        inputs = self.text_input(task["project"], prompt, context_files)
        await self.add_input_attachments(task, inputs, images, skills)
        return inputs

    async def add_input_attachments(self, task, inputs, images, skills, *, skill_scope=None):
        validated_images = []
        for relative in images or []:
            path = Path(relative)
            if path.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
                raise BridgeError("Use a PNG, JPEG, WebP or GIF image", code='invalid_arguments')
            data = read_project_file(task["project"], relative, 20 * 1024 * 1024)
            validated_images.append((path.suffix.lower(), data))
        skill_inputs, skill_guard = [], None
        if skills:
            scope = skill_scope or skill_catalog.Scope.capture(self, task_id=task["id"])
            if scope.project != Path(task["project"]):
                raise BridgeError("Input project changed before skill discovery", code="scope_unverified")
            skill_inputs, skill_guard = await skill_catalog.select(self, scope, skills)
        created = []
        try:
            with self.store.transaction():
                for suffix, data in validated_images:
                    directory = self.config.state_dir / "images"
                    private_dir(directory)
                    identity = str(uuid.uuid4())
                    snapshot = directory / (identity + suffix)
                    with os.fdopen(private_file(snapshot, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "wb") as stream:
                        created.append(snapshot)
                        stream.write(data)
                    self.store.db.execute("INSERT INTO managed_images(id,task_id,operation_id,path,sha256,size_bytes,state,created_at) VALUES (?,?,?,?,?,?,'prepared',?)",
                        (identity, task["id"], self.current_operation.get(), str(snapshot), hashlib.sha256(data).hexdigest(), len(data), time.time()))
                    inputs.append({"type": "localImage", "path": str(snapshot)})
        except BaseException:
            for snapshot in created:
                snapshot.unlink(missing_ok=True)
            raise
        inputs.extend(skill_inputs)
        return skill_guard

    def retain_input_images(self, inputs):
        # Mark before sending: a lost acknowledgement must keep native history's bytes.
        with self.store.transaction():
            for item in inputs or []:
                if item.get("type") == "localImage":
                    self.store.db.execute("UPDATE managed_images SET state='native_history',revision=revision+1 WHERE path=?", (item["path"],))

    def input_guard(self, task_id, generation, inputs, token=None, *, execution=True, checkpoint=None, skill_guard=None):
        self.check_execution(task_id, generation, token, checkpoint=checkpoint)
        if skill_guard is not None:
            skill_guard()
        if execution:
            self.resources.assert_execution(task_id)
        decisions.contract_guard(self, task_id)
        self.retain_input_images(inputs)
        context = self.delegation_context.get()
        if context is not None:
            context["write_attempted"] = True
        operation = self.operation_context.get()
        if execution and operation:
            operation.pending_execution = True

    async def adopt_message_thread(self, params, *, ancestor_id=None, scope_guard=None):
        if not self.backend.alive:
            return None
        thread_id = params.get("threadId") or params.get("thread", {}).get("id")
        checkpoint = self.trust.snapshot()
        async with self.adoption_lock:
            try:
                thread = params.get("thread") or (await self.backend.call("thread/read", {"threadId": thread_id, "includeTurns": False}))["thread"]
                if not isinstance(thread, dict) or thread.get("id") != thread_id:
                    raise BridgeError("Unexpected thread identity during child discovery", code="scope_unverified")
                self.trust.check(checkpoint, thread_id)
                return await self.adopt_thread(thread, set(), ancestor_id=ancestor_id, scope_guard=scope_guard)
            except (BridgeError, OSError, KeyError) as exc:
                with self.store.transaction():
                    self.store.event(None, "bridge/child_not_adopted", {"thread_id": thread_id, "reason": str(exc)})
                return None

    async def adopt_thread(self, thread, visited, *, ancestor_id=None, scope_guard=None):
        if scope_guard:
            scope_guard()
        checkpoint = self.trust.snapshot()
        existing = self.task_for_thread(thread["id"])
        protocol_epoch = self.protocol_epochs.get(existing["id"], 0) if existing else 0
        if existing and existing.get("deleted"):
            return existing
        if existing and existing["id"] in self.protocol_quarantine:
            return existing
        if existing:
            existing = self.task(existing["id"])
            try:
                self.trust.validate_owned(existing, thread)
            except BridgeError as exc:
                self.quarantine_reply("thread/read", existing["thread_id"], str(exc))
                raise
            if not existing.get("native_child") or self.trust.verified(existing):
                return existing
        if thread["id"] in visited or len(visited) >= 16:
            raise BridgeError("Invalid native parent chain", code='scope_unverified')
        visited.add(thread["id"])
        parent_id = sessions.native_parent(thread)
        if not parent_id:
            return None
        parent = self.task_for_thread(parent_id)
        if not parent:
            ancestor = await self.backend.call("thread/read", {"threadId": parent_id, "includeTurns": False})
            self.trust.check(checkpoint, thread["id"])
            self.trust.check(checkpoint, parent_id)
            if ancestor["thread"].get("id") != parent_id:
                raise BridgeError("Unexpected ancestor identity", code="scope_unverified")
            parent = await self.adopt_thread(ancestor["thread"], visited, ancestor_id=ancestor_id, scope_guard=scope_guard)
        if not parent or parent.get("deleted") or parent.get("archived"):
            return None
        if parent["id"] in self.protocol_quarantine:
            return None
        if (ancestor_id and parent["id"] != ancestor_id
                and not self.store.has_ancestor(parent["id"], ancestor_id)):
            return None  # A scoped native list may never attach a different branch.
        if existing and existing.get("parent_task_id") != parent["id"]:
            raise BridgeError("Native child's parent differs from its recorded ownership", code='scope_unverified')
        snapshot = existing["revision"] if existing else None
        model_fields = ("native_model_provider", "model", "effort", "service_tier")
        previous_model = {k: existing.get(k) for k in model_fields} if existing else None
        parent = self.task(parent["id"])
        cwd = project_path(self.config, thread["cwd"])
        if not within(cwd, Path(parent["project"])):
            raise BridgeError("Native child working directory is outside its parent's project", code='scope_unverified')
        root_id = parent.get("root_task_id", parent["id"])
        root = self.task(root_id, light=True)
        sessions.validate_child(thread, thread_id=thread["id"], parent=parent, root=root,
                                session_id=existing.get("session_id") if existing else None)
        child_provider = model_catalog.provider(thread.get("modelProvider"))
        if existing and existing.get("native_model_provider", child_provider) != child_provider:
            raise model_catalog.unavailable("The verified child provider changed.")
        self.trust.check(checkpoint, thread["id"])
        account_guard = await native_sessions.account_guard(self, existing or parent, checkpoint)
        if scope_guard:
            scope_guard()
        # Joining may load autonomous intent. Fence family observations before I/O.
        with self.store.transaction():
            self.store.claim(root_id, "background", "uncertain", {"reason": "child_adoption"})
            self.lifecycle.metadata(root_id, {})
        self.schedule_reconciliation(root_id)
        # No overrides: join the native child without restarting its work or
        # replacing inherited settings. Verify the resulting permission scope.
        params = {"threadId": thread["id"], "excludeTurns": True}
        if existing:
            # A new backend generation must reapply the same bridge boundary;
            # versioned profile IDs need not exist in old native snapshots.
            params.update(permissions=self.backend.profile(existing["access"]), cwd=str(cwd),
                          runtimeWorkspaceRoots=[parent["project"]], approvalPolicy="on-request")
            params.update(sessions.reviewer_params(sessions.requested_mode(existing)))
        generation = checkpoint[0]
        def check_join():
            self.trust.check(checkpoint, thread["id"])
            self.trust.check(checkpoint, parent["thread_id"])
            self.trust.check(checkpoint, root["thread_id"])
            if account_guard:
                account_guard()
            if scope_guard:
                scope_guard()
        result = await self.backend.call("thread/resume", params, before_send=check_join)
        if existing:
            self.check_recovery(existing["id"], protocol_epoch, generation)
        check_join()
        parent = self.task(parent["id"])
        owner = self.task_for_thread(thread["id"])
        if (existing or {}).get("id") != (owner or {}).get("id"):
            raise BridgeError("Child ownership changed during adoption", code="state_conflict")
        if existing:
            existing = self.task(existing["id"])
            if any(existing.get(k) != v for k, v in previous_model.items()):
                raise BridgeError("Child model settings changed during adoption. Resume to verify the child.",
                                  code="state_conflict")
        child = {**(existing or parent), "id": existing["id"] if existing else str(uuid.uuid4()), "thread_id": thread["id"],
            "native_cwd": str(cwd), "parent_task_id": parent["id"],
            "native_model_provider": child_provider, "service_tier": result.get("serviceTier"),
            "root_task_id": parent.get("root_task_id", parent["id"]), "native_child": True,
            "nickname": thread.get("agentNickname"), "agent_role": thread.get("agentRole"),
            "name": thread.get("name") or thread.get("agentNickname"),
            "model": result.get("model", parent["model"]), "effort": result.get("reasoningEffort") or parent["effort"],
            "created_at": existing["created_at"] if existing else time.time()}
        if not existing:
            child.update(summary="", commands=[], files=[], plan=[], diff="", diff_turn_id=None, usage=None,
                         active_settings={}, error=None, last_automatic_review=None, recovered_turn_status=None,
                         delegation_contract=None, delegation_contract_summary=None, delegation_contracts=[],
                         process_state=None, background_observation=None, process_scan=None, workspace_execution_project=None,
                         turn_id=None, turn_start=None, queue_reservation=None, queue_uncertain=False,
                         usage_scope="cumulative", updated_at=time.time(), status="idle")
        source = thread.get("source") or {}
        child["native_agent_path"] = source.get("subAgent", {}).get("thread_spawn", {}).get("agent_path") if isinstance(source, dict) and isinstance(source.get("subAgent"), dict) else None
        if not existing:
            child.pop("forked_from_task_id", None)
            child.pop("native_forked_from_id", None)
            child["requested_settings"] = {"approval_mode": sessions.requested_mode(parent), "access": parent["access"]}
            child["session_id"] = thread["sessionId"]
        effective = self.verify_thread(child, result, checkpoint)
        child.update(effective)
        # Publish ownership before reading history, so concurrent callbacks can
        # update this child without a later history ACK replacing their state.
        with self.store.transaction():
            if existing:
                owned = {k: child.get(k) for k in ("nickname", "agent_role", "native_agent_path", *model_fields)}
                if existing["revision"] == snapshot:
                    owned["name"] = child.get("name")
                else:
                    effective.pop("native_status", None)
                child = self.lifecycle.metadata(child["id"], {**owned, **effective})
            else:
                child = self.lifecycle.create(child)
        self.trust.grant(child)
        snapshot = child["revision"] if snapshot is None or (existing and existing["revision"] == snapshot) else -1
        turn = await self.latest_turn(child["id"])
        bound = await execution_recovery.collect(self, child, turn) if existing else None
        self.check_recovery(child["id"], protocol_epoch, generation)
        with self.store.transaction():
            child = self.task(child["id"])
            if bound and not bound.current():
                raise BridgeError("Child execution changed during recovery. Retry codex_resume", code="state_conflict")
            unchanged = child["revision"] == snapshot
            child = self.lifecycle.recover(child["id"], turn,
                (result["thread"].get("status") or {}).get("type") == "active", expected_revision=snapshot, adopted=True,
                bound=bound)
            if bound and unchanged:
                bound.apply()
            self.store.event(parent["id"], "bridge/subagent_discovered", {"task_id": child["id"], "thread_id": child["thread_id"], "nickname": child.get("nickname")})
        if turn and turn.get("status") == "inProgress":
            self.dependencies.observe(child, "turn/started", {"turn": turn})
        self.schedule_reconciliation(root_id)
        await self.wake()
        return child

    async def delegate(self, task_id, prompt, expected_turn_id=None, contract=None):
        task = self.task(task_id)
        def validate_turn(current):
            if expected_turn_id is not None and (current["status"] not in ("running", "waiting") or current.get("turn_id") != expected_turn_id):
                raise BridgeError("expected_turn_id requires an active matching turn; omit it for an idle delegation", code="stale_turn")
        validate_turn(task)
        message = "Use your native Codex subagent tools to carry out this delegation/control request. Preserve the current project and permission boundaries. Report the child agents and results.\n\n" + prompt
        if contract is not None:
            decisions.validate(contract, decisions.ENVELOPE, "contract")
            if not self.trust.verified(task):
                await self.resume(task_id, rebuild=False)
                task = self.task(task_id)
                validate_turn(task)
            active = task["status"] in ("running", "waiting")
            if active and not expected_turn_id:
                raise BridgeError("Delegating during a turn requires expected_turn_id", code="stale_turn")
            record = decisions.bind(self, task, contract, kind="delegation", expected_turn_id=expected_turn_id if active else None)
            decisions.record_contract(self, task_id, record, {"state": "prepared"})
            message += "\n\nGuidance contract; this grants no permissions:\n" + json.dumps(record, ensure_ascii=False)
            context = {"record": record, "write_attempted": False}
            token = self.delegation_context.set(context)
            try:
                result = await self.send(task_id, message, "steer", expected_turn_id) if active else await self.send(task_id, message)
            except Exception as exc:
                if isinstance(exc, decisions.DecisionError) and context["write_attempted"]:
                    exc.before_write, exc.uncertain = False, True
                delivery = "not_sent" if isinstance(exc, decisions.DecisionError) else "rejected" if isinstance(exc, RpcError) else "uncertain"
                if context["write_attempted"] and delivery == "not_sent":
                    delivery = "uncertain"
                decisions.record_contract(self, task_id, record, {"state": delivery, "error_code": getattr(exc, "code", type(exc).__name__)})
                raise
            else:
                decisions.record_contract(self, task_id, record, {"state": "acknowledged",
                    "turn_id": record["scope"].get("turn_id") or context.get("acknowledged_turn_id")})
                return self.get(task_id)
            finally:
                self.delegation_context.reset(token)
        if task["status"] in ("running", "waiting"):
            if not expected_turn_id:
                raise BridgeError("Delegating during a turn requires expected_turn_id", code='stale_turn')
            return await self.send(task_id, message, "steer", expected_turn_id)
        return await self.send(task_id, message)

    async def capabilities(self, task_id):
        scope = skill_catalog.Scope.capture(self, task_id=task_id)
        await self.ensure_backend(passive=True)
        guard = scope.bind(self)
        guard()
        result = {"approval_modes": ["ask", "approve_for_me"], "access": ["read", "write"],
                  "can_accept_direct_input": scope.owner["can_accept_direct_input"], "codex_version": self.backend.version}
        for key, method, params in [("collaboration_modes", "collaborationMode/list", {}),
                                    ("permission_profiles", "permissionProfile/list", {"cwd": str(scope.directory)})]:
            try:
                result[key] = await self.backend.call(method, params, before_send=guard)
            except OptionalCapabilityUnavailable as exc:
                result[key] = {"error": exc.as_dict()}
            guard()
        result.update(self.compatibility_fields(), native_methods=dict(NATIVE_METHODS))
        result["os_process_check"] = await self.os_process_status()
        guard()
        return self.safe_payload(result)

    async def settings(self, task_id, scope="get", expected_turn_id=None, model=None, effort=None,
                       approval_mode=None, collaboration_mode=None, service_tier=None, access=None, budget=None):
        from .authority import validate_settings_reviewer
        validate_settings_reviewer(approval_mode)
        task = self.task(task_id)
        if scope == "get":
            task = self.lifecycle.view(task)
            task["active_settings"] = self.trust.current_settings(task)
            from .authority import settings_view
            return {**{k: task.get(k) for k in ("id", "model", "effort", "approval_mode", "approvals_reviewer", "collaboration_mode", "service_tier", "access", "active_settings")},
                    "permission_view": settings_view(self, task), "budget": self.resources.policy(self.resources.family(task_id))[0]}
        if budget is not None:
            from .resources import validate_budget
            validate_budget(budget)
            if self.resources.family(task_id) != task_id:
                raise BridgeError("Family budgets can be changed only on the root task", code="invalid_arguments")
            if scope != "next":
                raise BridgeError("Family budgets require scope=next", code="invalid_arguments")
            if all(value is None for value in (model, effort, approval_mode, collaboration_mode, service_tier, access)):
                self.resources.set_budget(task_id, budget)
                self.schedule_budget_check(task_id)
                return self.get(task_id)
        values = {k: v for k, v in {"model": model, "effort": effort, "approval_mode": approval_mode,
                  "collaboration_mode": collaboration_mode, "service_tier": service_tier, "access": access}.items() if v is not None}
        if not values:
            raise BridgeError("Provide at least one setting to change", code='invalid_arguments')
        if (scope == "next" and values.keys() == {"service_tier"} and budget is None
                and task.get("service_tier") and task["service_tier"] != service_tier
                and task["status"] in ("idle", *TERMINAL) and not self.trust.verified(task)):
            # A retired tier cannot be reapplied just to reach the settings
            # writer. A stopped, explicitly requested tier-only correction
            # can instead be confirmed by the native resume itself.
            return await self.resume(task_id, rebuild=False, require_stopped=True, repair_tier=service_tier)
        await self.resume(task_id, rebuild=False)
        task = self.task(task_id)
        checkpoint = self.trust.snapshot()
        check_queue = scope == "next" and model is not None
        if check_queue:
            self.check_execution(task_id, checkpoint[0])
            queue_revision = self.trust.live[task["thread_id"]].queue_revision
        if scope == "current":
            if collaboration_mode or access:
                raise BridgeError("Access/collaboration mode changes apply only to subsequent turns", code='invalid_arguments')
            check_turn = self.trust.turn_guard(task, expected_turn_id)
            grant = self.trust.live[task["thread_id"]].grant_id
            overrides = {**self.trust.current_settings(task, for_update=True), **values}
        baseline = self.trust.active_model(task, changes=values) if scope == "current" else task
        candidate = {**baseline, **values}
        catalog = await model_catalog.context(self, task=task)
        candidate["model"], candidate["effort"] = await catalog.validate(baseline, model=model, effort=effort,
            tier=service_tier, mode=approval_mode, access=access, check_queue=check_queue)
        task = self.task(task_id)
        params = {"threadId": task["thread_id"]}
        if model or effort:
            params.update(model=candidate["model"], effort=candidate["effort"])
        if approval_mode:
            params.update(sessions.reviewer_params(approval_mode))
        if service_tier:
            params["serviceTier"] = None if service_tier == "default" else service_tier
        def guard():
            self.trust.check(checkpoint, task["thread_id"])
            self.check_execution(task_id, checkpoint[0])
        def next_guard():
            guard()
            if check_queue and self.trust.live[task["thread_id"]].queue_revision != queue_revision:
                raise BridgeError("The queue changed during model selection. Inspect the queue and retry.",
                                  code="state_conflict")
        if scope == "current":
            refused = None
            def current_guard():
                nonlocal refused
                guard()
                check_turn()
                refused = self.trust.suspend_turn_model(task)
            params["turnId"] = expected_turn_id
            with self.trust.settings_change(task, values, candidate):
                try:
                    result = await self.backend.call("turn/settings/update", params, before_send=current_guard)
                except RpcError:
                    if refused:
                        refused()
                    raise
            guard()
            if self.trust.live[task["thread_id"]].grant_id is not grant:
                raise BridgeError("The active session changed while updating the turn.", code="state_conflict")
            if result.get("status") != "applied":
                if refused and result.get("status") == "targetUnavailable":
                    refused()
                raise BridgeError("Native turn settings were not applied: " + str(result.get("status")), code='invalid_arguments')
            if model or effort:
                overrides.update(model=candidate["model"], effort=candidate["effort"])
            if service_tier == "default":
                overrides["service_tier"] = None
            acknowledgement = {"status": result["status"]}
            changed = self.lifecycle.current_settings(task_id, expected_turn_id, overrides, acknowledgement)
            self.trust.confirm_turn_model(changed, expected_turn_id, validated=candidate,
                                          overrides={**overrides, "turn_id": expected_turn_id, "acknowledgement": acknowledgement})
        else:
            if access:
                if task.get("native_child") and access == "write" and self.task(task["parent_task_id"])["access"] == "read":
                    raise BridgeError("A native child cannot broaden its read-only parent's project access", code='invalid_arguments')
                self.require_idle(task, family=True)
                params["permissions"] = self.backend.profile(access)
            if collaboration_mode or model or effort:
                params["collaborationMode"] = self.turn_options(candidate)["collaborationMode"]
            with self.trust.settings_change(task, values, candidate):
                await self.backend.call("thread/settings/update", params, before_send=next_guard)
            guard()
            fields = dict(values)
            if fields.get("service_tier") == "default":
                fields["service_tier"] = None
            if model or effort:
                fields.update(model=candidate["model"], effort=candidate["effort"])
            fields["requested_settings"] = {**self.task(task_id).get("requested_settings", {}), **values}
            # An empty update acknowledgement carries no effective settings.
            # Preserve the new preference, then require a fresh verified resume
            # before treating a changed security boundary as authoritative.
            with self.store.transaction():
                if ((access and access != task["access"]) or
                        (approval_mode and approval_mode != task.get("approval_mode"))):
                    self.trust.invalidate(task["thread_id"], "native_settings_changed")
                self.lifecycle.metadata(task_id, fields)
        with self.store.transaction():
            if budget is not None:
                self.resources.set_budget(task_id, budget)
            self.store.event(task_id, "bridge/settings_changed", {"scope": scope, "settings": values})
        if budget is not None:
            self.schedule_budget_check(task_id)
        return self.get(task_id)

    async def fork(self, task_id, name=None, last_turn_id=None):
        account = self.trust.account_epoch
        source = self.task(task_id)
        await self.reconcile_claims(task_id, explicit=True)
        self.trust.check_epoch(account)
        source = self.task(task_id)
        self.require_idle(source, family=True)
        await self.ensure_backend()
        self.trust.check_epoch(account)
        checkpoint = self.trust.snapshot()
        visibility = await native_sessions.account_guard(self, source, checkpoint)
        catalog = await model_catalog.context(self, task=source, owner_guard=visibility)
        await catalog.validate(source, mode=sessions.requested_mode(source))
        options = await self.thread_options(source, catalog=catalog)
        fork_turn = source.get("turn_id")
        params = {**options, "threadId": source["thread_id"], "excludeTurns": True, "ephemeral": False, "deferGoalContinuation": True}
        if last_turn_id:
            params["lastTurnId"] = last_turn_id
        def guard():
            catalog.check()
            self.trust.check(checkpoint, source["thread_id"])
            if visibility:
                visibility()

        result = await self.backend.call("thread/fork", params, before_send=guard)
        self.trust.check_epoch(account, sent=True)
        if visibility:
            visibility()
        source = self.task(task_id)
        fields = self.verify_thread(source, result, checkpoint, fork=source, catalog=catalog)
        baseline = self.resources.fork_baseline(source, last_turn_id) if last_turn_id or source.get("turn_id") == fork_turn else None
        child = {**source, "id": str(uuid.uuid4()), "thread_id": result["thread"]["id"], "status": "idle",
                 "forked_from_task_id": task_id, "turn_id": None, "created_at": time.time(), "name": name,
                 "archived": False, "deleted": False, "native_child": False}
        child.update(summary="", files=[], commands=[], plan=[], diff="", diff_turn_id=None,
                     active_settings={}, error=None, last_automatic_review=None,
                     recovered_turn_status=None, turn_start=None, queue_reservation=None, queue_uncertain=False,
                     delegation_contract=None, delegation_contract_summary=None, delegation_contracts=[])
        child["process_state"] = None
        child["background_observation"] = None
        child["process_scan"] = None
        child["workspace_execution_project"] = None
        child["plan_id"] = None
        child["plan_node_id"] = None
        for key in ("parent_task_id", "root_task_id"):
            child.pop(key, None)
        child.update(fields)
        with self.store.transaction():
            child = self.lifecycle.create(child)
            if baseline is not None:
                self.resources.set_baseline(child["id"], baseline, "parent_at_fork")
            self.store.event(child["id"], "bridge/forked", {"from_task_id": task_id})
        self.trust.grant(child)
        if name:
            await self.rename(child["id"], name)
        return self.get(child["id"])

    def _organization_owner(self, task, generation):
        current = self.task(task["id"], light=True)
        fields = ("thread_id", "session_id", "project_id", "project", "native_cwd", "parent_task_id", "root_task_id")
        if generation != self.backend.generation or any(current.get(k) != task.get(k) for k in fields):
            raise BridgeError("Conversation ownership changed during verification", code="scope_unverified")
        return current

    async def rename(self, task_id, name):
        account = self.trust.account_epoch
        task = self.task(task_id)
        await self.ensure_backend()
        self.trust.check_epoch(account)
        generation = self.backend.generation
        visibility = await native_sessions.account_guard(self, task, self.trust.snapshot())

        def guard():
            self.trust.check_epoch(account)
            if visibility:
                visibility()
            self._organization_owner(task, generation)

        await self.backend.call("thread/name/set", {"threadId": task["thread_id"], "name": name}, before_send=guard)
        self.trust.check_epoch(account, sent=True)
        with self.store.transaction():
            guard()
            self.lifecycle.metadata(task_id, {"name": name})
            self.store.event(task_id, "bridge/renamed", {"name": name})
        return self.get(task_id)

    def require_archive_transition(self, task, action):
        if action == "archive":
            if task.get("archived"):
                self.assert_writable_session(task)
        elif action == "unarchive":
            if not task.get("archived"):
                raise BridgeError("This conversation is not archived. Inspect codex_get before restoring it.",
                                  code="state_conflict")
        else:
            raise BridgeError("Unknown archive action", code="invalid_arguments")

    def _archive_guard(self, task, action, generation, visibility=None):
        # Native events do not take the family lock. Keep the ownership,
        # activity and visibility observations used for this verification.
        task_id = task["id"]
        family = task.get("root_task_id") or task_id
        restoring = action == "unarchive"
        checkpoint = self.trust.snapshot()

        def members():
            owners, turns, busy = {}, {}, False
            for _, member in self.store.records("tasks", family_id=task_id, light=True):
                key = member["id"]
                owners[key] = (member.get("thread_id"), member.get("session_id"), member.get("parent_task_id"),
                               member["project_id"], member.get("deleted", False))
                turns[key] = member.get("turn_id")
                busy = busy or member["status"] in BUSY
            return owners, turns, busy

        def claims():
            return {(c["task_id"], c["kind"]): c for c in self.store.claims(family_id=family)
                    if c["task_id"] in owners}

        owners, turns, _ = members()
        previous = {key: claim["revision"] for key, claim in claims().items()}
        start = self.store.highwater()

        def check(*, reservation=None, acknowledged=False):
            self.trust.check_account(checkpoint, sent=acknowledged)
            if visibility and not acknowledged:
                visibility()
            current = self._organization_owner(task, generation)
            changed = BridgeError("Task family changed during verification. Inspect codex_get and codex_events.",
                                  code="state_conflict", uncertain=acknowledged)
            if not acknowledged:
                self.require_archive_transition(current, action)
            current_owners, current_turns, busy = members()
            if current_owners != owners:
                raise changed
            progress = restoring and acknowledged and current_turns != turns
            # An opposite visibility event can leave the old flag unchanged,
            # and fresh intent can share a claim with an older process hold.
            # Inspect only relevant observations since this verification.
            opposite = "thread/archived" if restoring else "thread/unarchived"
            if self.store.highwater() > start and self.store.db.execute(self.store.family_query() + """
                    SELECT 1 FROM events WHERE seq>? AND task_id IN (SELECT id FROM family) AND
                    (kind=? OR (? AND (kind IN ('thread/queue/changed','thread/goal/updated')
                        OR (kind='thread/status/changed' AND json_extract(data,'$.status.type')='active'))))
                    LIMIT 1""", (task_id, start, opposite, not progress)).fetchone():
                raise changed
            if progress:
                # Restoring can expose a new turn. Its lifecycle state,
                # pending requests and claims belong to that turn.
                return
            if current_turns != turns or busy or self.store.request_count(task_id):
                raise changed
            outstanding = claims()
            if (reservation is not None and not acknowledged
                    and outstanding.get((task_id, "uncertain"), {}).get("revision") != reservation):
                raise changed
            for key, claim in outstanding.items():
                if key == (task_id, "uncertain") and claim["revision"] == reservation:
                    continue
                if previous.get(key) == claim["revision"] and (restoring or workspace_processes.held(claim)):
                    continue
                if (restoring and acknowledged and key[1] == "background"
                        and claim["data"].get("reason") == "unarchive"):
                    continue
                raise changed

        return check

    async def archive(self, task_id, action="archive"):
        account = self.trust.account_epoch
        task = self.task(task_id)
        # Another operation may have changed the family while this one
        # waited for its lock. Never reconcile or resume on a redundant call.
        self.require_archive_transition(task, action)
        if action == "archive":
            for key in self.family_ids(task_id):
                await self.reconcile_claims(key, explicit=True)
                self.trust.check_epoch(account)
            task = self.task(task_id)
            self.require_idle(task, family=True)
        await self.ensure_backend()
        self.trust.check_epoch(account)
        checkpoint = self.trust.snapshot()
        visibility = await native_sessions.account_guard(self, task, checkpoint)
        check = self._archive_guard(task, action, checkpoint[0], visibility)
        candidate = None
        try:
            legacy = None
            if action == "unarchive" and task.get("archived"):
                legacy = await native_sessions.legacy_import_thread(self, task)
                if legacy:
                    candidate = {**task, "native_forked_from_id": legacy.get("forkedFromId"),
                                 "session_id": legacy["sessionId"]}
            root = await self.verify_native_family(task, root=legacy)
            self.trust.check_account(checkpoint)
            if action == "unarchive":
                self.trust.validate_owned(candidate or task, root)
        except OptionalCapabilityUnavailable:
            raise
        except RpcError as exc:
            raise self.unavailable_conversation(task, exc) from exc

        claim_revision = None
        if action == "unarchive":
            await self.check_capacity(task["project"], exclude=task_id)
            check()
            with self.trust.unarchive_candidate(task, checkpoint, candidate) as pending:
                previous_claim = self.claim_snapshot(task_id, "uncertain")
                self.begin_reservation()
                self.store.claim(task_id, "uncertain", "uncertain", {
                    "operation_id": self.current_operation.get(), "reason": "unarchive"})
                claim_revision = self.claim_snapshot(task_id, "uncertain")["revision"]
                blocked = False

                def restoring():
                    nonlocal blocked
                    try:
                        if pending.announced:
                            raise BridgeError("Codex already announced this restore. Inspect codex_get.",
                                              code="state_conflict")
                        if pending.guard:
                            pending.guard()
                        check(reservation=claim_revision)
                    except BridgeError:
                        blocked = True
                        raise

                try:
                    params = {"threadId": task["thread_id"]}
                    result = await self.backend.call("thread/unarchive", params, before_send=restoring)
                    self.trust.check_epoch(account, sent=True)
                    if pending.guard:
                        pending.guard()
                    self.check_execution_reply("thread/unarchive", params, result)
                except Exception as exc:
                    context = self.operation_context.get()
                    refused = self.unsent_control(exc)
                    if (not refused and isinstance(exc, RpcError) and not pending.announced
                            and not (context and context.native_effect)):
                        refused = await native_sessions.archive_state_unchanged(self, task, root)
                    # A guard refusal precedes this write even if another
                    # client restored the family. Undo only our own claim.
                    if blocked or (refused and not pending.announced and not (context and context.native_effect)
                            and self.store.task_head(task_id)["revision"] == task["revision"]
                            and self.trust.current(task["thread_id"], checkpoint)):
                        restored = self.restore_rejected_claim(task_id, "uncertain", claim_revision, previous_claim)
                        if blocked and not restored:
                            # A newer claim superseded our reservation. Leave
                            # it intact. The writer still rejected this call.
                            self.reservation_rejected()
                    raise
                finally:
                    if not blocked:
                        self.schedule_reconciliation(task_id)
        else:
            await self.backend.call("thread/archive", {"threadId": task["thread_id"]}, before_send=check)
        with self.store.transaction():
            check(reservation=claim_revision, acknowledged=True)
            if candidate:
                self.lifecycle.metadata(task_id, {k: candidate[k] for k in ("session_id", "native_forked_from_id")})
            for key in self.family_ids(task_id):
                self.lifecycle.archive(key, action)
                self.loaded.discard(key)
            self.store.event(task_id, "bridge/" + action, {})
        if action == "unarchive":
            for key in self.family_ids(task_id):
                await self.reconcile_claims(key)
        return self.get(task_id)

    def deletion_confirmation(self, task, confirm_thread_id):
        unstarted = self.recorded_unstarted(task)
        if unstarted and confirm_thread_id != task["id"]:
            raise BridgeError("This task never reached Codex; pass confirm_thread_id equal to the task id to delete it", code='invalid_arguments')
        if not unstarted and confirm_thread_id != task["thread_id"]:
            raise BridgeError("Permanent deletion requires the exact native thread_id as confirmation", code='invalid_arguments')
        return unstarted

    async def prepare_deletion(self, task_id, confirm_thread_id):
        task = self.task(task_id, allow_deleted=True, light=True)
        unstarted = self.deletion_confirmation(task, confirm_thread_id)
        self.deletion_ready(task_id, probe=True)
        if not task.get("deleted") and not unstarted:
            await self.ensure_backend()
            await self.settle_family(task_id)

    async def delete(self, task_id, confirm_thread_id):
        account = self.trust.account_epoch
        context = self.operation_context.get()
        if context is None or context.delete_preflight != task_id:
            await self.prepare_deletion(task_id, confirm_thread_id)
            self.trust.check_epoch(account)
        family = self.store.task_head(task_id).get("root_task_id", task_id)
        with self.store.bookkeeping_scope(self.store.family_ids(family)):
            return await self._delete_settled(task_id, confirm_thread_id)

    async def _delete_settled(self, task_id, confirm_thread_id):
        account = self.trust.account_epoch
        task = self.task(task_id, allow_deleted=True, light=True)
        unstarted = self.deletion_confirmation(task, confirm_thread_id)
        self.deletion_ready(task_id, probe=True)
        if unstarted:
            with self.store.transaction():
                self.deletion_ready(task_id)
                self.record_deletion(task_id, requested=True, native_conversation="not_started")
            return {**self.deletion_result(task_id, [task_id], set()), "native_conversation": "not_started"}
        if task.get("deleted"):
            with self.store.transaction():
                self.deletion_ready(task_id)
                self.record_deletion(task_id, requested=True)
            return self.deletion_result(task_id, [task_id], {task_id} if task.get("native_conversation") == "unavailable" else set())
        await self.ensure_backend()
        self.trust.check_epoch(account)
        generation = self.backend.generation
        visibility = await native_sessions.account_guard(self, task, self.trust.snapshot())
        sent = False
        members = {key: self.task(key, allow_deleted=True, light=True) for key in self.family_ids(task_id)}
        snapshot = self.deletion_snapshot(task_id)
        rebases = 0
        def refresh(before, after, key=None):
            nonlocal rebases
            if before == after:
                return False
            if rebases >= 2 or not self.deletion_bookkeeping(before, after, key):
                raise BridgeError("Task family changed during deletion; retry after inspecting codex_get", code="state_conflict")
            rebases += 1
            return True
        def validate():
            nonlocal snapshot
            self.trust.check_epoch(account, sent=sent)
            if generation != self.backend.generation or not self.backend.alive:
                raise BridgeError("Task family changed during deletion; retry after inspecting codex_get", code="state_conflict")
            latest = self.deletion_snapshot(task_id)
            changed = refresh(snapshot, latest)
            snapshot = latest
            return changed
        loaded = await self.loaded_conversations()
        validate()
        absent, absence_proofs = set(), {}
        for key, member in members.items():
            if member.get("deleted"):
                continue
            self.reset_reconciliation(key)
            try:
                await self.backend.call("thread/read", {"threadId": member["thread_id"], "includeTurns": False})
            except RpcError as exc:
                validate()
                if isinstance(exc, OptionalCapabilityUnavailable):
                    raise
                code = exc.error.get("code") if isinstance(exc.error, dict) else None
                if loaded is None or member["thread_id"] in loaded or code in (-32601, -32602) or type(code) is not int:
                    raise self.unavailable_conversation(member, exc) from exc
                current = self.deletion_member_snapshot(key)
                absent.add(key)
                absence_proofs[key] = current
            else:
                validate()
            if key not in absent:
                if member["status"] in BUSY:
                    processes.require_acknowledgement(member)
                    raise BridgeError("Stop and reconcile the entire task family before deleting it", code="state_conflict")
                if key == task_id:
                    await self.verify_native_family(task)
                    validate()
                # Keep the preflight read-only. Its proof is applied atomically
                # with deletion, so it cannot hide a concurrent event in a new
                # snapshot or release ownership before the delete acknowledgement.
                observed = await self.reconcile_claims(key, explicit=True, check_only=True)
                validate()
                inactive = (observed and observed["thread_status"] != "active" and observed["goal_status"] != "active"
                    and not observed["queue_total"] and not observed["current_backend_background_terminals"]
                    and (observed["latest_turn"]["status"] in TERMINAL if observed["latest_turn"] else not processes.pending(member)))
                if not inactive:
                    raise BridgeError("Stop and reconcile the entire task family before deleting it", code="state_conflict")
        if absent:
            self.deletion_loaded_safe(loaded, members, contact_lost=any(members[key]["status"] in BUSY for key in absent))
        present = {key for key in members if not members[key].get("deleted")} - absent
        roots = []
        for key in present:
            parent, seen = members[key].get("parent_task_id"), set()
            while parent in members and parent not in seen and parent not in present:
                seen.add(parent)
                parent = members[parent].get("parent_task_id")
            if parent not in present:
                roots.append(key)
        for key in sorted(roots):
            if key != task_id:
                await self.verify_native_family(members[key])
                validate()
        def guard():
            nonlocal snapshot
            self.deletion_ready(task_id, absent=absent)
            changed = validate()
            for key, proof in absence_proofs.items():
                current = self.deletion_member_snapshot(key)
                # A family refresh already accounted for this same write.
                if proof != current and not self.deletion_bookkeeping(proof, current, key):
                    raise BridgeError("Task family changed during deletion; retry after inspecting codex_get", code="state_conflict")
                absence_proofs[key] = current
            return changed
        token = object()
        def clear_requests():
            for key in members:
                if self.deletion_requests.get(key) == (generation, token):
                    self.deletion_requests.pop(key, None)
        try:
            guard()
            for key in sorted(roots):
                covered = self.family_ids(key)
                def sending():
                    nonlocal sent
                    guard()
                    if visibility and not sent:
                        visibility()
                    for identity in members:
                        self.deletion_requests[identity] = (generation, token)
                    sent = True
                await self.backend.call("thread/delete", {"threadId": members[key]["thread_id"]}, before_send=sending)
                self.trust.check_epoch(account, sent=True)
                latest = self.deletion_snapshot(task_id)
                previous = {entry[0]: entry[1:] for entry in snapshot}
                if {entry[0] for entry in latest} != set(previous):
                    raise BridgeError("Task family changed during deletion; retry after inspecting codex_get", code="state_conflict")
                for identity, *state in latest:
                    if tuple(state) != tuple(previous.get(identity, ())):
                        member = self.store.task_head(identity)
                        if identity not in covered or not member.get("deleted") or self.store.claims(task_id=identity):
                            refresh(previous[identity], tuple(state), identity)
                snapshot = latest
            for _ in range(3):
                guard()
                if absent:
                    latest_loaded = await self.loaded_conversations()
                    self.trust.check_epoch(account, sent=sent)
                    if latest_loaded is None or any(members[key]["thread_id"] in latest_loaded for key in absent):
                        raise BridgeError("Conversation availability changed during deletion; retry after inspecting codex_get", code="state_conflict")
                    self.deletion_loaded_safe(latest_loaded, members, contact_lost=any(members[key]["status"] in BUSY for key in absent))
                    for key in sorted(absent):
                        try:
                            await self.backend.call("thread/read", {"threadId": members[key]["thread_id"], "includeTurns": False})
                        except OptionalCapabilityUnavailable:
                            raise
                        except RpcError as exc:
                            self.trust.check_epoch(account, sent=sent)
                            code = exc.error.get("code") if isinstance(exc.error, dict) else None
                            if code in (-32601, -32602) or type(code) is not int:
                                raise self.unavailable_conversation(members[key], exc) from exc
                        except (BridgeError, OSError, TimeoutError) as exc:
                            raise BridgeError("Conversation availability changed during deletion; retry after inspecting codex_get", code="state_conflict") from exc
                        else:
                            raise BridgeError("Conversation availability changed during deletion; retry after inspecting codex_get", code="state_conflict")
                process_check, release_snapshot = await self.prepare_release_scan(task_id, deleting=members)
                if guard():
                    continue  # Re-do the read-only proof, never a native delete.
                if process_check is False or self.workspace_snapshot(task.get("root_task_id", task_id)) != release_snapshot:
                    if rebases < 2 and self.workspace_bookkeeping(release_snapshot, self.workspace_snapshot(task.get("root_task_id", task_id))):
                        rebases += 1
                        continue
                    raise BridgeError("Task family changed during deletion; retry after inspecting codex_get", code="state_conflict")
                with self.store.transaction():
                    for key in members:
                        self.record_deletion(key, requested=True, native_conversation="unavailable" if key in absent else None if members[key].get("deleted") else "deleted",
                            process_check=process_check, deleting=members)
                break
            else:
                raise BridgeError("Task family changed during deletion; retry after inspecting codex_get", code="state_conflict")
        except RpcError:
            clear_requests()
            raise
        else:
            clear_requests()
        return self.deletion_result(task_id, members, absent)

    def deletion_result(self, task_id, members, absent):
        states, states_total, state_bytes = [], 0, 0
        for key in members:
            state = self.process_view(self.store.get("tasks", key))
            if state and state.get("previous_backend_unverified"):
                states_total += 1
                entry = {"task_id": key, **state}
                size = result_size(entry)
                if len(states) < 100 and state_bytes + size <= 128 * 1024:
                    states.append(entry)
                    state_bytes += size
        return {"task_id": task_id, "deleted": True, "audit_retained": True,
            "native_conversation": "unavailable" if task_id in absent else "deleted", "native_conversations_unavailable": len(absent),
            "processes_unverified": bool(states_total), "process_state": self.process_view(self.store.get("tasks", task_id)),
            "process_states": states, "process_states_total": states_total, "process_states_truncated": len(states) < states_total}

    def deletion_ready(self, task_id, *, probe=False, absent=()):
        ids = self.family_ids(task_id)
        for key in ids:
            member = self.store.task_head(key)
            previous = (processes.pending(member) and member["status"] in ("needs_resume", "uncertain")
                and key not in self.loaded)
            if member["status"] in BUSY and not (previous and (probe or key in absent)):
                raise BridgeError("Stop and reconcile the entire task family before deleting it", code="invalid_arguments")
        rows = self.store.db.execute("""SELECT o.id,o.task_id,d.task_id described_task FROM operations o
            LEFT JOIN operation_details d ON d.id=o.id WHERE o.state='running'""")
        if any(row["id"] != self.current_operation.get() and (row["task_id"] in ids or row["described_task"] in ids) for row in rows):
            raise BridgeError("A task-family operation is still running; wait for it before deleting", code="state_conflict")

    def deletion_snapshot(self, task_id):
        return [(key, *self.deletion_member_snapshot(key))
            for key in sorted(self.family_ids(task_id))]

    def deletion_member_snapshot(self, task_id):
        return (self.store.task_head(task_id)["revision"],
            [(c["kind"], c["revision"]) for c in self.store.claims(task_id=task_id, include_inactive=True)],
            self.store.db.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE task_id=?", (task_id,)).fetchone()[0])

    def deletion_bookkeeping(self, before, after, task_id=None):
        if task_id is None:
            previous, current = {r[0]: r[1:] for r in before}, {r[0]: r[1:] for r in after}
            return previous.keys() == current.keys() and all(self.deletion_bookkeeping(previous[key], current[key], key) for key in previous)
        if before[2] != after[2] or not self.store.bookkeeping_only("tasks", task_id, before[0], after[0]):
            return False
        old, new = dict(before[1]), dict(after[1])
        return old.keys() <= new.keys() and all(self.store.bookkeeping_only("claims", (task_id, kind), old.get(kind, 0), revision)
            for kind, revision in new.items())

    async def loaded_conversations(self):
        checkpoint = self.trust.snapshot()
        result, cursor = set(), None
        try:
            for _ in range(100):
                page = await self.backend.call("thread/loaded/list", {"cursor": cursor, "limit": 200})
                self.trust.check_account(checkpoint)
                if not isinstance(page.get("data"), list) or any(not isinstance(value, str) for value in page["data"]):
                    return None
                if "nextCursor" not in page or (page["nextCursor"] is not None and not isinstance(page["nextCursor"], str)):
                    return None
                result.update(page["data"])
                cursor = page["nextCursor"]
                if cursor is None:
                    return result
        except (BridgeError, OSError, TimeoutError):
            self.trust.check_epoch(checkpoint[2])
            return None
        return None

    def deletion_loaded_safe(self, loaded, members, *, contact_lost=False):
        for identity in loaded:
            owner = self.task_for_thread(identity)
            if owner is None:
                raise BridgeError("An unadopted conversation is loaded; retry deletion later after inspecting codex_subagents. Nothing was deleted", code="state_conflict")
            family = next(iter(members.values())).get("root_task_id")
            if owner.get("root_task_id") == family and (contact_lost or owner["id"] not in members):
                raise BridgeError("Another conversation of this family is loaded; reconcile the entire family before deleting", code="state_conflict")

    async def compact(self, task_id):
        await self.resume(task_id, rebuild=False)
        checkpoint = self.trust.snapshot()
        task = self.task(task_id)
        self.require_idle(task)
        await self.check_capacity(task["project"], exclude=task_id)
        await model_catalog.check_execution(self, task)
        await self.turn_control(task, "thread/compact/start", {"threadId": task["thread_id"]}, checkpoint=checkpoint)
        return self.get(task_id)

    async def turn_control(self, task, method, params, *, checkpoint=None, queue_start=None):
        checkpoint = checkpoint or self.trust.snapshot()
        self.trust.check(checkpoint, task["thread_id"])
        if method == "thread/queue/start" and (not queue_start or params.get("queuedSubmissionId") != queue_start.target[0]):
            raise self.resources.queue_conflict()
        task = self.task(task["id"])
        self.require_idle({**task, "status": "idle"} if method == "thread/queue/start" and task["status"] == "queued" else task)
        previous_claim = self.claim_snapshot(task["id"], "turn")
        previous, token = self.reserve_turn(task["id"], queue_target=queue_start.target if queue_start else None)
        borrowed = None
        if queue_start is not None:
            revision = self.store.task_head(task["id"])["revision"]
            borrowed = self.store.db.execute("""SELECT native_key,queue_id,after_turn_id
                FROM resource_reservations WHERE task_id=? AND queue_owner=?""",
                (task["id"], self.current_operation.get())).fetchone()
        claim_revision = self.intent_inflight[(task["id"], "turn")]
        generation = self.backend.generation
        review = None
        if method == "review/start":
            review = {"generation": generation, "sent": False, "turn_id": None, "deferred": {}}
            self.inline_reviews[task["id"]] = review
        def guard():
            if queue_start is not None:
                self._check_queue_start(task, checkpoint, queue_start, revision=revision)
                self.resources.arm_queue_start(self.current_operation.get(), task["id"], params["queuedSubmissionId"], token)
            self.execution_guard(task["id"], generation, token, checkpoint=checkpoint)
            if review is not None:
                review["sent"] = True
        try:
            boundary = self.lifecycle.turn_boundary(previous)
            result = await self.backend.call(method, params,
                before_send=guard)
            self.trust.check_epoch(checkpoint[2], sent=True)
            self.check_execution_reply(method, params, result, turn_boundary=boundary)
        except Exception as exc:
            unsent = self.unsent_control(exc)
            if unsent or isinstance(exc, RpcError):
                if review is not None and self.inline_reviews.get(task["id"]) is review:
                    self.inline_reviews.pop(task["id"], None)
                rolled = self.rollback_turn(task["id"], token, previous, claim_revision, previous_claim,
                                            unsent=unsent, queue_start=queue_start is not None)
                self.finish_intent(task["id"], "turn", claim_revision)
                if queue_start is not None and unsent and not rolled:
                    # An independent start can replace this token before our
                    # writer runs. Release our loan so the fresh observation
                    # can charge whichever submission actually disappeared.
                    self.resources.finish(self.current_operation.get(), rejected=True)
                    claim = self.claim_snapshot(task["id"], "turn")
                    if (self.store.task_head(task["id"]).get("turn_start") != token
                            and (not claim or claim["data"].get("start_token") != token)):
                        self.reservation_rejected()
                    await self.reconcile_claims(task["id"])
                if not unsent:
                    observed = await self.reconcile_claims(task["id"], submission_key=borrowed["native_key"] if borrowed else None)
                    if (rolled and self.same_observed_turn(task["id"], generation, previous.get("turn_id"), observed,
                                                           after_turn_id=borrowed["after_turn_id"] if borrowed else None)
                            and observed["thread_status"] == "idle"
                            and (not borrowed or borrowed["queue_id"] and observed.get("matching_submission") == borrowed["queue_id"])):
                        self.reservation_rejected()
            else:
                with self.store.transaction():
                    self.lifecycle.uncertain(task["id"], token=token)
            raise
        finally:
            self.finish_intent(task["id"], "turn", claim_revision)
        if result.get("turn"):
            await self.ack_turn(task["id"], result, token=token, generation=generation)
        else:
            # Compaction acknowledges the start with an empty result.
            with self.store.transaction():
                self.record_execution(task["id"], generation)
        return result

    async def revert(self, task_id, before_turn_id, confirm_history_only):
        account = self.trust.account_epoch
        if not confirm_history_only:
            raise BridgeError("Confirm that this removes conversation history, not filesystem changes", code='invalid_arguments')
        task = self.task(task_id)
        await self.reconcile_claims(task_id, explicit=True)
        self.trust.check_epoch(account)
        task = self.task(task_id)
        self.require_idle(task, family=True)
        await self.ensure_backend()
        self.trust.check_epoch(account)
        task = self.task(task_id)
        checkpoint = self.trust.snapshot()
        visibility = await native_sessions.account_guard(self, task, checkpoint)
        def guard():
            self.trust.check_account(checkpoint)
            if visibility:
                visibility()

        with self.store.bookkeeping_scope(self.family_ids(task_id)):
            snapshot = self.deletion_snapshot(task_id)
            if native_turns.recorded_root(self.store, {**task, "turn_id": before_turn_id}):
                raise BridgeError(native_turns.NESTED_REVERT, code="invalid_arguments")
            if not self.lifecycle.turn(task_id, before_turn_id):
                await native_turns.require_root(self.backend, task["thread_id"], before_turn_id,
                    scope=native_turns.for_task(self.store, task_id))
            params = {"threadId": task["thread_id"], "beforeTurnId": before_turn_id}
            result = await self.backend.call("thread/revert", params, before_send=guard)
            self.trust.check_epoch(account, sent=True)
            self.check_execution_reply("thread/revert", params, result)
            with self.store.transaction():
                current = self.deletion_snapshot(task_id)
                revision = self.store.task_head(task_id)["revision"]
                if self.deletion_bookkeeping(snapshot, current):
                    self.lifecycle.reverted(task_id, revision)
                self.store.event(task_id, "bridge/reverted", {"before_turn_id": before_turn_id, "files_changed": False})
        return {"task_id": task_id, "history": self.safe_payload(result), "files_changed": False}

    async def queue(self, task_id, action="list", prompt=None, queued_id=None, ordered_ids=None, cursor=None, limit=50,
                    images=None, context_files=None, skills=None, operation_id=None):
        if action == "start" and self.current_operation.get() is None:
            values = {"task_id": task_id, "action": action, **({"queued_id": queued_id} if queued_id is not None else {})}
            return await self.operation(operation_id or "local:" + str(uuid.uuid4()), "codex_queue", values,
                                        lambda: self.queue(**values))
        account = self.trust.account_epoch
        task = self.task(task_id)
        self.assert_writable_session(task)
        inputs, skill_guard = None, None
        skill_scope = skill_catalog.Scope.capture(self, task_id=task_id) if skills else None
        if action in ("add", "update"):
            if not prompt:
                raise BridgeError("Queue add/update requires a prompt", code='invalid_arguments')
            inputs = self.text_input(task["project"], prompt, context_files)
        await self.ensure_backend()
        self.trust.check_epoch(account)
        task = self.task(task_id)
        if action in ("add", "update", "reorder"):
            task = await self.verified_session(task_id)
            self.trust.check_epoch(account)
        checkpoint = self.trust.snapshot()
        visibility = await native_sessions.account_guard(self, task, checkpoint) if action == "delete" else None
        generation = self.backend.generation
        addition = None
        params = {"threadId": task["thread_id"]}
        if inputs is not None:
            catalog = await model_catalog.context(self, task=task)
            await catalog.validate(task, images=images)
            self.trust.check(checkpoint, task["thread_id"])
            skill_guard = await self.add_input_attachments(task, inputs, images, skills, skill_scope=skill_scope)
            params["input"] = inputs
        if action in ("update", "delete"):
            if not queued_id:
                raise BridgeError("This operation requires queued_id", code='invalid_arguments')
            params["queuedSubmissionId"] = queued_id
        if action == "add":
            await self.check_capacity(task["project"], exclude=task_id)
            task = self.task(task_id)
            params["clientUserMessageId"] = operation_id or str(uuid.uuid4())
            addition = await self._reserve_queue_add(task, generation, params["clientUserMessageId"])
        elif action == "reorder":
            if not ordered_ids or len(set(ordered_ids)) != len(ordered_ids):
                raise BridgeError("Provide a nonempty list of unique ordered_ids", code='invalid_arguments')
            params["queuedSubmissionIds"] = ordered_ids
        elif action == "start":
            task, checkpoint, selection = await self._queue_start_target(task, queued_id)
            params["queuedSubmissionId"] = selection.target[0]
        elif action == "list":
            params.update(cursor=cursor, limit=limit)
        try:
            def guard():
                self.input_guard(task_id, generation, params.get("input"), execution=action == "add",
                                 checkpoint=checkpoint, skill_guard=skill_guard)
            if action == "start":
                result = await self.turn_control(task, "thread/queue/start", params, checkpoint=checkpoint,
                                                 queue_start=selection)
            else:
                result = await self.backend.call("thread/queue/" + action, params,
                    before_send=guard if action in ("add", "update", "reorder") else visibility)
                self.trust.check_epoch(account, sent=action != "list")
                if action != "list":
                    self.check_execution_reply("thread/queue/" + action, params, result)
        except BaseException as exc:
            failure = _queue_failure(exc, unsent=self.unsent_control(exc))
            if addition is not None:
                await self._queue_add_failed(addition, failure, wake=isinstance(exc, Exception))
            if failure == "native_rejected" and "queued submission not found" in str(exc):
                await self.sync_queue(task_id)
                context = self.operation_context.get()
                if context and context.key == self.current_operation.get():
                    context.native_refusal = True
                raise BridgeError("Queued instruction is no longer pending and may already be running. Inspect codex_get/history; do not re-add it blindly", code='invalid_arguments') from exc
            raise
        if addition is not None:
            self._acknowledge_queue_add(addition, result)
        if action == "start":
            await self.reconcile_claims(task_id)
            return self.get(task_id)
        if action == "delete" and result.get("deleted") is True:
            self.resources.queue_removed(task_id, queued_id)
        if action != "list":
            await self.sync_queue(task_id, allow_idle=action == "delete")
            await self.reconcile_claims(task_id)
        elif not result.get("nextCursor") and not cursor:
            await self.reconcile_claims(task_id)
        return self.safe_payload(result)

    def _queue_submission(self, thread_id, queue, queued_id, scope):
        target = self.resources.queue_target(queue, queued_id)
        submission = next(entry for entry in queue if entry["id"] == target[0])
        inputs = submission.get("input")
        if (submission.get("threadId", thread_id) != thread_id or not isinstance(inputs, list) or not inputs
                or any(not isinstance(item, dict) or item.get("type") not in
                       ("text", "skill", "mention", "image", "localImage") for item in inputs)):
            raise self.resources.queue_conflict()
        digest = hashlib.sha256(json.dumps(inputs, sort_keys=True, separators=(",", ":")).encode()).digest()
        images = any(item["type"] in ("image", "localImage") for item in inputs)
        return _QueueStart(target, scope, digest, images)

    def _check_queue_start(self, task, checkpoint, selection, *, revision=None):
        self.trust.check(checkpoint, task["thread_id"])
        current = self.store.task_head(task["id"])
        live = self.trust.live.get(task["thread_id"])
        if (selection is None or not live or not self.trust.verified(current)
                or revision is not None and current["revision"] != revision
                or any(current.get(key) != task.get(key) for key in
                       ("thread_id", "turn_id", "model", "effort", "service_tier", "approval_mode"))
                or live.grant_id is not selection.scope.grant_id or live.queue_revision != selection.scope.queue_revision):
            raise self.resources.queue_conflict()

    async def _queue_start_target(self, task, queued_id):
        # Select under the family lock, after receipt lookup. Never rewrite
        # the caller's omitted or explicit ID in the operation fingerprint.
        task_id, thread_id = task["id"], task["thread_id"]
        checkpoint = self.trust.snapshot()

        selection = None
        def observe(queue, scope):
            # Capture the first verified list, including on a detached resume.
            # Never let a later reconciliation silently select the next entry.
            nonlocal selection
            try:
                selection = self._queue_submission(thread_id, queue, queued_id, scope)
            except BridgeError:
                # Finish recovery so a missing entry can still settle its loan.
                selection = None

        await self.resume(task_id, rebuild=False, queue_observer=observe)
        task = self.task(task_id)
        if task.get("thread_id") != thread_id:
            raise self.resources.queue_conflict()
        self._check_queue_start(task, checkpoint, selection)
        self.require_idle({**task, "status": "idle"} if task["status"] == "queued" else task)
        try:
            await self.check_capacity(task["project"], exclude=task_id)
            self._check_queue_start(task, checkpoint, selection)
            catalog = await model_catalog.context(self, task=task)
            await catalog.validate(task, images=selection.images)
            self._check_queue_start(task, checkpoint, selection)
            # The native update operation can replace input under the same id.
            # Confirm the full selection even if no change notification arrived.
            queue = await self.native_pages("thread/queue/list", thread_id)
            self._check_queue_start(task, checkpoint, selection)
            if self._queue_submission(thread_id, queue, queued_id, selection.scope) != selection:
                raise self.resources.queue_conflict()
        except BridgeError as exc:
            # Recovery may already be finished when another client consumes
            # the entry. Only verified native evidence can settle its slot.
            current = self.store.task_head(task_id)
            if ((exc.code == "state_conflict" or current.get("turn_id") != task.get("turn_id"))
                    and current.get("thread_id") == thread_id and self.trust.current(thread_id, checkpoint)
                    and self.trust.verified(current)):
                await self.reconcile_claims(task_id)
            raise
        return task, checkpoint, selection

    async def _reserve_queue_add(self, task, generation, native_key) -> _QueueAdd:
        task_id = task["id"]
        previous_queue = {key: task.get(key) for key in
                          ("status", "queued_after_turn_id", "queue_reservation", "queue_uncertain")}
        previous_claim = self.claim_snapshot(task_id, "queue")
        claim_revision = self.intent_claim(task_id, "queue")
        reservation = None
        if not task.get("queue_reservation"):
            task = self.task(task_id)
            snapshot = {"revision": task["revision"]}
            try:
                previous = await self.latest_turn(task_id)
            except BaseException:
                self.finish_intent(task_id, "queue", claim_revision)
                self.restore_rejected_claim(task_id, "queue", claim_revision, previous_claim)
                raise
            after = (previous or {}).get("id")
            reservation = {"id": native_key, "after_turn_id": after,
                           "previous_status": task["status"], "outcome": "pending"}
            with self.store.transaction():
                updated = self.lifecycle.queued(task_id, {"status": task["status"] if task["status"] in BUSY else "queued",
                    "queued_after_turn_id": after, "queue_reservation": reservation, "queue_uncertain": False},
                    expected=snapshot)
            if updated is None:
                reservation = None
            task = self.task(task_id)
        self.resources.bind(self.current_operation.get(), task_id, native_key=native_key,
                            after_turn_id=(reservation or task.get("queue_reservation") or {}).get("after_turn_id"))
        return _QueueAdd(task_id, native_key, generation, task.get("turn_id"), claim_revision,
                         previous_claim, previous_queue, reservation)

    def _restore_queue_add(self, add: _QueueAdd):
        current = self.store.task_head(add.task_id)
        if not add.reservation:
            return current.get("queue_reservation") == add.previous_queue["queue_reservation"]
        fields = {k: v for k, v in add.previous_queue.items() if k != "status"}
        if current["status"] == "queued" and current.get("turn_id") == add.turn_id:
            previous = add.previous_queue["status"]
            fields["status"] = (current["turn_status"] if previous in BUSY
                and current.get("turn_status") in TERMINAL else previous)
        return self.lifecycle.queued(add.task_id, fields, expected={"queue_reservation": add.reservation}) is not None

    async def _queue_add_failed(self, add: _QueueAdd, failure: QueueFailure, *, wake: bool):
        task_id = add.task_id
        self.finish_intent(task_id, "queue", add.claim_revision)
        if failure == "native_rejected":
            await self._reconcile_queue_rejection(add)
            return
        if failure == "unsent":
            with self.store.transaction():
                self._restore_queue_add(add)
                if not self.restore_rejected_claim(task_id, "queue", add.claim_revision, add.previous_claim):
                    # A different submission can supersede an unsent one. Never
                    # overwrite the newer claim or transfer it to this caller.
                    pending = self.store.task_head(task_id).get("queue_reservation") or {}
                    if pending.get("id") and pending["id"] != add.native_key:
                        self.reservation_rejected()
                self.resources.finish(self.current_operation.get(), rejected=True)
        else:
            self.mark_queue_uncertain(task_id, add.reservation)
        if wake:
            await self.wake()

    async def _reconcile_queue_rejection(self, add: _QueueAdd):
        # A native error can follow acceptance or even consumption. Inspect the
        # queue and turn history before releasing this operation's budget slot.
        task_id, reservation = add.task_id, add.reservation
        observed = await self.reconcile_claims(task_id, submission_key=add.native_key)
        baseline = reservation or add.previous_queue["queue_reservation"] or {}
        if (self.same_observed_turn(task_id, add.generation, add.turn_id, observed,
                                    after_turn_id=baseline.get("after_turn_id"))
                and "matching_submission" in observed and observed["matching_submission"] is None
                and self._restore_queue_add(add)):
            self.reservation_rejected()
            await self.wake()
            return
        if reservation:
            try:
                await self.sync_queue(task_id)
                current = self.task(task_id).get("queue_reservation") or {}
                if current.get("id") == reservation["id"] and current.get("outcome") != "accepted":
                    self.mark_queue_uncertain(task_id, current)
            except (BridgeError, OSError, TimeoutError):
                self.mark_queue_uncertain(task_id, reservation)
            await self.wake()

    def _acknowledge_queue_add(self, add: _QueueAdd, result):
        task_id, key = add.task_id, self.current_operation.get()
        self.finish_intent(task_id, "queue", add.claim_revision)
        with self.store.transaction():
            self.resources.queue_accepted(key, (result.get("queuedSubmission") or {}).get("id"))
            self.store.claim(task_id, "queue", "active", {"operation_id": key}, expected_revision=add.claim_revision)
            current = self.store.task_head(task_id)
            pending = current.get("queue_reservation") or {}
            if add.reservation and pending.get("id") == add.reservation["id"] and pending.get("outcome") != "accepted":
                self.lifecycle.queued(task_id, {"queue_reservation": {**pending, "outcome": "accepted"}, "queue_uncertain": False})
            if current.get("turn_id") and current["turn_id"] != add.turn_id:
                self.record_execution(task_id, add.generation)

    def mark_queue_uncertain(self, task_id, reservation):
        task = self.task(task_id)
        with self.store.transaction():
            fields = {"queue_uncertain": True}
            if reservation and task.get("queue_reservation") == reservation:
                fields["queue_reservation"] = {**reservation, "outcome": "uncertain"}
            if task["status"] in BUSY:
                self.lifecycle.queued(task_id, fields)

    async def sync_queue(self, task_id, allow_idle=False, reconcile=False, *, observer=None):
        with self.observing_claims():
            return await self._sync_queue(task_id, allow_idle, reconcile, observer)

    async def _read_queue(self, task, observer):
        account = self.trust.account_epoch
        if observer is not None:
            if not self.trust.verified(task):
                raise self.resources.queue_conflict()
            scope = self.trust.live[task["thread_id"]]
        queued, cursor = [], None
        for _ in range(100):
            page = await self.backend.call("thread/queue/list", {"threadId": task["thread_id"], "limit": 200, "cursor": cursor})
            if account != self.trust.account_epoch:
                return
            queued.extend(page.get("data", []))
            cursor = page.get("nextCursor")
            if not cursor:
                break
        else:
            raise BridgeError("Native queue pagination did not terminate; reservation retained", code='invalid_arguments')
        if observer is not None:
            observer(queued, scope)
        return queued

    async def _sync_queue(self, task_id, allow_idle, reconcile, observer):
        account = self.trust.account_epoch
        task = self.task(task_id)
        pending = task["status"] == "queued" or task.get("queue_reservation")
        if not pending and observer is None:
            return
        expected = {"revision": task["revision"]}
        queued = await self._read_queue(task, observer)
        if queued is None or not pending:
            return
        native = (await self.backend.call("thread/read", {"threadId": task["thread_id"], "includeTurns": False}))["thread"]
        if account != self.trust.account_epoch:
            return
        turn = await self.latest_turn(task_id)
        bound = (await execution_recovery.collect(self, task, turn)
                 if not queued and turn and turn["status"] in TERMINAL and self.trust.verified(task) else None)
        latest = self.task(task_id)
        if account != self.trust.account_epoch or any(latest.get(k) != v for k, v in expected.items()) or bound and not bound.current():
            return
        native_status = native.get("status", {}).get("type")
        if native_status not in ("idle", "active", "notLoaded", "systemError"):
            raise BridgeError("Native activity is unknown; queue reservation retained", code='invalid_arguments')
        active = native_status == "active"
        reservation = task.get("queue_reservation") or {}
        if queued:
            matched = any(q.get("clientUserMessageId") == reservation.get("id") for q in queued) if reservation else False
            fields = {"status": task["status"] if task["status"] in ("running", "waiting", "starting", "interrupting") else "queued"}
            if matched:
                fields.update(queue_uncertain=False, queue_reservation={**reservation, "outcome": "accepted"})
            with self.store.transaction():
                self.lifecycle.queued(task_id, fields, expected=expected)
            await self.wake()
            return
        if task["status"] in ("queued", "needs_resume", "uncertain", "idle"):
            # Queue consumption can precede turn/started. Keep the project
            # reserved until native turn history or events establish its state.
            after = reservation.get("after_turn_id", task.get("queued_after_turn_id"))
            if turn and (turn.get("id") != after or turn.get("status") == "inProgress"):
                with self.store.transaction():
                    task = self.lifecycle.begin(task_id, turn["id"], source="recovery")
                    if task.get("turn_id") != turn["id"]:
                        return
                    if turn.get("status") in TERMINAL:
                        proof = bound.turns.get(turn["id"]) if bound else None
                        self.lifecycle.complete(task_id, turn["id"], turn["status"], turn.get("error"),
                                                native=proof, recovered=proof is not None)
                        if bound:
                            bound.apply()
                    self.lifecycle.gap(task_id, "queue_reconciliation")
                    if reservation.get("outcome") == "accepted":
                        self.record_execution(task_id, self.backend.generation)
                fields = {"status": "running" if active or turn.get("status") == "inProgress" else turn["status"],
                          "queue_reservation": None, "queue_uncertain": False}
                for item in turn.get("items", []):
                    if item.get("type") == "agentMessage":
                        fields["summary"] = item.get("text", "")
            elif not active and (turn.get("id") if turn else None) == after and (allow_idle or reconcile):
                previous_status = reservation.get("previous_status", "idle")
                if previous_status in BUSY:
                    previous_status = turn["status"] if turn and turn.get("status") != "inProgress" else "idle"
                fields = {"status": previous_status,
                          "queue_reservation": None, "queue_uncertain": False}
            else:
                return
            with self.store.transaction():
                if "summary" in fields:
                    self.lifecycle.project(task_id, task["turn_id"], {"summary": fields.pop("summary")})
                self.lifecycle.queued(task_id, fields)
            await self.wake()

    async def ack_turn(self, task_id, result, token=None, generation=None):
        native = result.get("turn") if isinstance(result, dict) else None
        turn_id = native_turns.logical_id(native, native_turns.for_task(self.store, task_id))
        if not turn_id:
            raise BridgeError("Native acknowledgement lacks a turn identity", code="native_protocol_incompatible")
        review = self.inline_reviews.get(task_id)
        if review and review["generation"] == self.backend.generation:
            review["turn_id"] = turn_id
        operation_id = self.current_operation.get()
        row = self.store.db.execute("SELECT data FROM operation_details WHERE id=?", (operation_id,)).fetchone()
        with self.store.transaction():
            if row and turn_id:
                details = {**json.loads(row[0]), "acknowledged_turn": {"task_id": task_id,
                    "thread_id": self.task(task_id, light=True)["thread_id"], "turn_id": turn_id, "native_turn_id": native["id"]}}
                self.store.db.execute("UPDATE operation_details SET data=? WHERE id=?", (json.dumps(details), operation_id))
            if turn_id:
                self.scheduler.bind(operation_id, task_id, turn_id=turn_id)
            if task_id not in self.protocol_quarantine:
                self.lifecycle.begin(task_id, turn_id, source="ack", token=token)
                if turn_id:
                    if not review and (generation is None or generation == self.backend.generation):
                        self.trust.confirm_turn_model(self.task(task_id), turn_id)
                    self.record_execution(task_id, self.backend.generation if generation is None else generation)
                    completed = native_turns.terminal_evidence(self.store, self.task(task_id, light=True), turn_id)
                    if completed:
                        self.complete_turn(task_id, turn_id, completed)
            known = self.lifecycle.turn(task_id, turn_id)
            if review and known and known["status"] in TERMINAL:
                self.inline_reviews.pop(task_id, None)
        self.schedule_budget_check(task_id)
        await self.wake()
        return self.get(task_id)

    async def review(self, task_id, target="uncommittedChanges", branch=None, commit=None, instructions=None):
        await self.resume(task_id, rebuild=False)
        checkpoint = self.trust.snapshot()
        task = self.task(task_id)
        self.require_idle(task)
        await self.check_capacity(task["project"], exclude=task_id)
        review_target = {"type": target}
        if target == "baseBranch":
            if not branch:
                raise BridgeError("Base branch is required", code='invalid_arguments')
            review_target["branch"] = branch
        elif target == "commit":
            if not commit:
                raise BridgeError("Commit is required", code='invalid_arguments')
            review_target["sha"] = commit
        elif target == "custom":
            if not instructions:
                raise BridgeError("Review instructions are required", code='invalid_arguments')
            review_target["instructions"] = instructions
        await model_catalog.check_execution(self, task)
        await self.turn_control(task, "review/start", {"threadId": task["thread_id"], "target": review_target,
                                                     "delivery": "inline"}, checkpoint=checkpoint)
        return self.get(task_id)

    async def terminals(self, task_id, action="list", process_id=None, cursor=None, limit=50):
        account = self.trust.account_epoch
        task = self.task(task_id)
        await self.ensure_backend()
        self.trust.check_epoch(account)
        generation = self.backend.generation
        terminal_token = self.terminal_token()
        params = {"threadId": task["thread_id"]}
        if action == "list":
            params.update(cursor=cursor, limit=limit)
        elif action == "terminate":
            if not process_id:
                raise BridgeError("process_id is required", code='invalid_arguments')
            params["processId"] = process_id
        try:
            visibility = await native_sessions.account_guard(self, task, self.trust.snapshot()) if action != "list" else None
            result = await self.backend.call("thread/backgroundTerminals/" + action, params,
                                             **({"before_send": visibility} if visibility else {}))
            self.trust.check_epoch(account, sent=action != "list")
            if action == "list" and isinstance(result.get("data"), list):
                processes.observe_terminals(self, task_id, result["data"], generation, terminal_token,
                    complete=cursor is None and not result.get("nextCursor"))
            await self.reconcile_claims(task_id, explicit=action != "list")
        finally:
            if action != "list" and self.store.claims(task_id=task_id):
                self.schedule_reconciliation(task_id)
            await self.wake()
        return self.safe_payload(result)

    async def goal(self, task_id, action="get", objective=None, status=None, token_budget=None, user_requested=False):
        if action != "get" and self.current_operation.get() is None:
            values = {"task_id": task_id, "action": action, "user_requested": user_requested,
                **{k: v for k, v in (("objective", objective), ("status", status), ("token_budget", token_budget)) if v is not None}}
            return await self.operation("local:" + str(uuid.uuid4()), "codex_goal", values, lambda: self.goal(**values))
        task = self.task(task_id)
        await self.ensure_backend()
        method = "thread/goal/" + action
        params = {"threadId": task["thread_id"]}
        if action != "get":
            if not user_requested:
                raise BridgeError("Goal mutations require an explicit user request; do not infer one from a coding task", code="user_request_required")
            if action == "set":
                self.assert_writable_session(task)
            # A refusal on this connection rules out the mutation. Do not
            # resume a thread or read its catalog on behalf of a blocked write.
            if method in self.backend.unavailable_methods:
                raise OptionalCapabilityUnavailable(method, self.backend.version, {})
            checkpoint = self.trust.snapshot()
            params["origin"] = "user"
            if action == "set":
                task = await self.verified_session(task_id)
                checkpoint = self.trust.snapshot()
                if status == "active" or (objective is not None and status is None):
                    await self.check_capacity(task["project"], exclude=task_id)
                if objective is not None:
                    params["objective"] = objective
                if status is not None:
                    params["status"] = status
                if token_budget is not None:
                    params["tokenBudget"] = token_budget
                if len(params) == 2:
                    raise BridgeError("Provide an objective, status or budget", code='invalid_arguments')
        enabling = action == "set" and status not in ("paused", "blocked", "complete")
        if enabling:
            await model_catalog.check_execution(self, task)
        mutating = action != "get"
        before = None
        visibility = await native_sessions.account_guard(self, task, checkpoint) if action == "clear" else None
        if mutating and method not in self.backend.unavailable_methods:
            # Equal statuses alone cannot exclude a changed objective or
            # budget. Retain the full before-image only for this control.
            try:
                before = await self.backend.call("thread/goal/get", {"threadId": task["thread_id"]})
            except OptionalCapabilityUnavailable:
                pass  # A sent failure cannot be proven harmless without it.
            self.trust.check(checkpoint, task["thread_id"])
        previous_claim = self.claim_snapshot(task_id, "goal")
        snapshot = next((c["revision"] for c in self.store.claims(task_id=task_id, include_inactive=True) if c["kind"] == "goal"), 0)
        if mutating:
            snapshot = self.intent_claim(task_id, "goal", enabling=enabling)
        generation = self.backend.generation
        def goal_guard():
            if visibility:
                visibility()
            if enabling:
                # The execution check reports quarantine before checking the
                # captured revision, just like turn and queue submissions.
                self.check_execution(task_id, generation, checkpoint=checkpoint)
                self.resources.arm_goal(self.current_operation.get(), task_id)
                self.execution_guard(task_id, generation, checkpoint=checkpoint)
            else:
                self.trust.check(checkpoint, task["thread_id"])
        try:
            result = await self.backend.call(method, params, before_send=goal_guard if mutating else None)
            if mutating:
                self.trust.check_epoch(checkpoint[2], sent=True)
        except Exception as error:
            if mutating and self.unsent_control(error):
                self.restore_rejected_claim(task_id, "goal", snapshot, previous_claim)
            elif mutating and isinstance(error, RpcError):
                self.finish_intent(task_id, "goal", snapshot)
                observed = await self.reconcile_claims(task_id, expected_goal=before)
                if (self.same_observed_turn(task_id, generation, task.get("turn_id"), observed)
                        and observed.get("same_goal") and (previous_claim or {}).get("state") != "uncertain"):
                    self.reservation_rejected()
            raise
        finally:
            if mutating:
                self.finish_intent(task_id, "goal", snapshot)
        value = result.get("goal")
        observed = value.get("status") if isinstance(value, dict) else None
        if "goal" in result and (value is None or observed in ("active", "paused", "blocked", "complete")):
            if observed != "active" and previous_claim and previous_claim["state"] != "inactive":
                self.mark_native_intent(task_id, "background", "native_goal_changed")
                self.schedule_reconciliation(task_id)
            with self.store.transaction():
                self.observe_goal(task_id, result, snapshot)
                if enabling and observed == "active":
                    self.record_execution(task_id, generation)
        elif enabling:
            # An acknowledgement without native goal state is not release evidence.
            await self.reconcile_claims(task_id)
        if action != "get":
            await self.reconcile_claims(task_id, explicit=True)
        return self.safe_payload(result)

    async def skills(self, task_id=None, force_reload=False, *, project_id=None, workdir=None):
        scope = skill_catalog.Scope.capture(self, task_id=task_id, project_id=project_id, workdir=workdir)
        result, enabled, _ = await skill_catalog.read(self, scope, force_reload)
        return self.safe_payload({**result, "scope": scope.public(), "enabled_skills": list(enabled),
                                  "force_reload": force_reload})

    async def usage(self):
        await self.ensure_backend(passive=True)
        return self.safe_payload(await self.backend.call("account/rateLimits/read", {}))

    async def diff(self, task_id):
        task = self.lifecycle.view(self.task(task_id))
        return {"task_id": task_id, "turn_id": task.get("turn_id"), "diff_turn_id": task.get("diff_turn_id"),
                "diff": task.get("diff", "") if task.get("diff_turn_id") == task.get("turn_id") else "",
                "files": task.get("files", []), "source": "Codex turn events; not an independent Git working-tree audit"}

    async def sessions(self, workdir=None, project_id=None, action="list", thread_id=None, cursor=None, limit=50,
                       archived=False, confirm_stopped=False, *, access=None, approval_mode=None, scoped_discovery=False):
        history = native_sessions.NativeSessions(self, workdir, project_id, archived)
        if action == "list":
            return await history.discover(cursor, limit, scoped=scoped_discovery)
        if action != "import":
            raise BridgeError("Unknown native session action", code="invalid_arguments")
        return await history.import_session(thread_id, confirm_stopped, access, approval_mode)
