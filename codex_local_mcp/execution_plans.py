"""Durable small plans. Native turn results, never RPC ACKs, finish nodes."""

import asyncio
import json
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path

from .catalog_routes import step
from . import execution_recovery, plans, processes, projects
from .evidence_pages import IDENTITY
from .lifecycle import TERMINAL
from .operation_contracts import OPERATIONS
from .security import BridgeError, redact
from .tools import dispatch, bounded_result, error_envelope, arguments, BY_NAME, legacy_operation_arguments

TABLES = ("plans", "plan_nodes")
EXPIRED_PREFIX = "dependency_plan_expired:"
FINAL = plans.TERMINAL - {"uncertain"}
RETRY = frozenset(("workspace_busy", "max_tasks"))
REQUEST_FIELDS = ("id", "pending_request_id", "request_id_kind", "task_id", "kind", "status", "blocking", "requires_human",
    "proposal_revision", "proposal_hash", "content_redacted", "redaction_count", "person_review_required", "review_warning",
    "permission_summary", "scope_verified", "content_bytes", "proposal_bytes", "preview", "preview_truncated", "detail_tool")


def migrate(db):
    for statement in (
        "CREATE TABLE plans (id TEXT PRIMARY KEY, spec TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL, revision INTEGER NOT NULL, done INTEGER NOT NULL, outcome TEXT NOT NULL, cancel_requested INTEGER NOT NULL, decision TEXT NOT NULL)",
        "CREATE INDEX plans_open ON plans(done,created_at)",
        "CREATE INDEX plans_created ON plans(created_at DESC,id)",
        "CREATE TABLE plan_nodes (plan_id TEXT NOT NULL, node_id TEXT NOT NULL, position INTEGER NOT NULL, status TEXT NOT NULL, since REAL NOT NULL, task_id TEXT, turn_id TEXT, operation_id TEXT, attempt INTEGER NOT NULL, result_ref TEXT, data TEXT NOT NULL, PRIMARY KEY(plan_id,node_id))",
        "CREATE INDEX plan_nodes_task ON plan_nodes(task_id,status)",
        "CREATE UNIQUE INDEX plan_nodes_operation ON plan_nodes(operation_id) WHERE operation_id IS NOT NULL",
    ):
        db.execute(statement)


def invalid(error):
    return BridgeError(str(error), code="invalid_arguments", details=error.details)


@dataclass(frozen=True)
class DispatchScope:
    operation: str
    project_id: str
    path: Path
    directory: os.stat_result
    task_id: str | None
    thread_id: str | None
    account_epoch: int

    def check(self, service, task=None):
        """Keep the accepted project and conversation through admission and native writes."""
        try:
            selected = service.select_project(project_id=self.project_id, register=False)
            if (Path(selected["path"]) != self.path
                    or not os.path.samestat(self.directory, self.path.stat(follow_symlinks=False))):
                raise ValueError
            if self.task_id:
                task = service.store.task_head(self.task_id) if task is None else task
                if task["id"] != self.task_id or task.get("thread_id") != self.thread_id:
                    raise ValueError
            if task:
                live = service.trust.live.get(task.get("thread_id"))
                if (task["project_id"] != self.project_id or Path(task["project"]) != self.path
                        or Path(task.get("native_cwd", task["project"])) != self.path
                        or live and (live.task_id != task["id"] or Path(live.project) != self.path or Path(live.cwd) != self.path)):
                    raise ValueError
        except (BridgeError, OSError, KeyError, TypeError, ValueError, RuntimeError):
            raise BridgeError("The plan node's project or conversation changed before execution.",
                              code="scope_unverified") from None


class Scheduler:
    def __init__(self, service):
        self.service, self.store, self.db = service, service.store, service.store.db
        self.worker, self.jobs, self.wait_versions, self.attempt_versions = None, {}, {}, {}
        self.live_starts = {}
        self._handoff_scopes = {}
        self._scope = ContextVar("plan_dispatch", default=None)
        self.dirty, self.version = False, 0
        self.clock = time.time
        self.enabled = bool(self.db.execute("SELECT 1 FROM plans WHERE done=0 LIMIT 1").fetchone())

    def scope(self, operation):
        scope = self._scope.get()
        return scope if scope and scope.operation == operation else None

    def record(self, identity):
        row = self.db.execute("SELECT * FROM plans WHERE id=?", (identity,)).fetchone()
        if not row:
            if self.expired(identity):
                raise BridgeError("Dependency plan was removed by cleanup", code="not_found", ids={"plan_id": identity})
            raise BridgeError("Dependency plan was not found or was pruned", code="not_found", ids={"plan_id": identity})
        return dict(row)

    def expired(self, identity):
        return bool(self.db.execute("SELECT 1 FROM metadata WHERE key=?", (EXPIRED_PREFIX + identity,)).fetchone())

    def check_expired(self, identity):
        if self.expired(identity):
            raise BridgeError("This plan was removed by cleanup and cannot run again under the same identity; change the plan's name to submit it as a new plan",
                code="operation_expired", ids={"plan_id": identity}, next_steps=["Change the plan's name to submit it as a new plan"])

    @staticmethod
    def canonical(plan):
        try:
            value = json.loads(plan["spec"])
            if plans.plan_id(value) == plan["id"]:
                return value
        except (ValueError, TypeError, plans.PlanError):
            pass
        raise BridgeError("Stored dependency plan identity is inconsistent; inspect state before running more work", code="state_invalid", ids={"plan_id": plan["id"]})

    def nodes(self, identity):
        return [dict(row) for row in self.db.execute("SELECT * FROM plan_nodes WHERE plan_id=? ORDER BY position", (identity,))]

    def state(self, identity):
        return {"cancel_requested": bool(self.record(identity)["cancel_requested"]), "nodes": {
            n["node_id"]: {"status": n["status"], "since": n["since"], "task_id": n["task_id"],
                "result_ref": json.loads(n["result_ref"]) if n["result_ref"] else None} for n in self.nodes(identity)}}

    def update(self, identity, node_id, fields=None, *, data=None, reconciled=False, rejected=False):
        fields = dict(fields or {})
        with self.store.transaction():
            row = self.db.execute("SELECT * FROM plan_nodes WHERE plan_id=? AND node_id=?", (identity, node_id)).fetchone()
            if "status" in fields and fields["status"] != row["status"]:
                fields.setdefault("since", self.clock())
            before = self.state(identity)
            after = {**before, "nodes": {**before["nodes"], node_id: {**before["nodes"][node_id],
                **{k: v for k, v in fields.items() if k in ("status", "since", "task_id", "result_ref")}}}}
            plans.check_transition(before, after, reconciled=(node_id,) if reconciled else (), rejected=(node_id,) if rejected else ())
            if fields.get("turn_id") and row["turn_id"] and fields["turn_id"] != row["turn_id"]:
                raise BridgeError("Plan node is already bound to another native turn", code="state_conflict")
            if "result_ref" in fields:
                fields["result_ref"] = json.dumps(fields["result_ref"]) if fields["result_ref"] else None
            if data is not None:
                fields["data"] = json.dumps({**json.loads(row["data"]), **data})
            fields = {k: v for k, v in fields.items() if row[k] != v}
            if fields:
                self.db.execute("UPDATE plan_nodes SET " + ",".join(k + "=?" for k in fields) + " WHERE plan_id=? AND node_id=?",
                    (*fields.values(), identity, node_id))
                self.db.execute("UPDATE plans SET revision=revision+1,updated_at=? WHERE id=?", (self.clock(), identity))

    def _exists(self, identity):
        self.check_expired(identity)
        return bool(self.db.execute("SELECT 1 FROM plans WHERE id=?", (identity,)).fetchone())

    def _resolve(self, node):
        target = node["target"]
        try:
            path = Path(self.service.select_project(**target, register=False)["path"])
            key = projects.project_id(path)
        except (BridgeError, OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            raise plans.PlanError("invalid_target", f"Node {node['id']} needs an available project or an "
                "accessible directory outside private storage without symlinks.") from exc
        if target.get("project_id", key) != key or redact(str(path)) != str(path):
            raise plans.PlanError("invalid_target", f"Node {node['id']} project could not be verified. Select its directory again.")
        return key, path

    def _prepare(self, spec, *, submitting=False):
        """Check the graph and resolve each start without granting or registering anything."""
        try:
            canonical = plans.validate(spec)
            for node in canonical["nodes"]:
                if node["action"] != "start" and "node" not in node["target"]:
                    raise plans.PlanError("invalid_target", "send and review nodes must name an earlier start node as target")
            if redact(canonical) != canonical:
                raise plans.PlanError("invalid_plan", "A plan stores its prompts and settings. Remove values that look like passwords, tokens or keys.")
            # A saved canonical plan is also an inspection handle. Keep it
            # usable after a project disappears. Preview always checks live scope.
            identity = plans.plan_id(canonical)
            if self._exists(identity) and submitting:
                return identity, canonical, {}, True
            resolved = {}
            for node in canonical["nodes"]:
                target = node["target"]
                if "node" in target:
                    continue
                key, path = self._resolve(node)
                resolved[node["id"]] = path
                node["target"] = {"project_id": key}
            by_id = {n["id"]: n for n in canonical["nodes"]}
            for left, right in canonical["needs_resolution"]:
                paths = [resolved[by_id[n]["target"].get("node", n)] for n in (left, right)]
                if self.service.managed_worktrees.overlaps(*paths):
                    raise plans.PlanError("same_workspace_parallel", f"Nodes {left} and {right} may run in the same workspace; add a dependency.")
            canonical = plans.validate(canonical)
            identity = plans.plan_id(canonical)
            return identity, canonical, resolved, self._exists(identity)
        except plans.PlanError as exc:
            raise invalid(exc) from exc

    def _conflicts(self, workspaces):
        # Read only the columns used by admission. Neither inspect a blocking
        # task nor publish another project's identifiers, paths or errors.
        # Bound the snapshot to the plan size and the configured task limit,
        # independent of the number of native child and process claims.
        families, busy = set(), set()
        def observe(family, project):
            if family is not None and len(families) < self.service.config.max_tasks:
                families.add(family)
            for key, workspace in workspaces.items():
                if key not in busy and self.service.managed_worktrees.overlaps(workspace, project):
                    busy.add(key)
        for family, project in self.db.execute("SELECT family_id,project FROM workspace_claims WHERE state!='inactive'"):
            observe(family, project)
        for reservation in self.service.managed_worktrees.reservations():
            family = None if reservation["operation_id"] in self.service.project_operations else reservation["family_id"]
            observe(family, reservation["project"])
        conflicts = []
        if busy:
            conflicts.append({"code": "workspace_busy", "nodes": [key for key in workspaces if key in busy],
                "message": "A claim or reservation overlaps this workspace. Wait for release or pick a separate project."})
        if len(families) >= self.service.config.max_tasks:
            conflicts.append({"code": "max_tasks", "nodes": list(workspaces),
                "message": "The concurrent task limit is full. Wait for a task family to finish."})
        return conflicts

    def validate(self, spec):
        identity, canonical, resolved, existing = self._prepare(spec)
        starts = {n["id"]: n for n in canonical["nodes"] if n["action"] == "start"}
        defaults = OPERATIONS["codex_start"].defaults
        workspaces, nodes = {}, []
        for node in canonical["nodes"]:
            start = starts[node["target"].get("node", node["id"])]
            path = resolved[start["id"]]
            workspaces[node["id"]] = path
            nodes.append({"id": node["id"], "action": node["action"], "after": node["after"],
                "start_node": start["id"], "scope": {**start["target"], "workdir": str(path)},
                "settings": {"model": None, "effort": None, "service_tier": None, **defaults, **start.get("settings", {})}})
        return {"plan_id": identity, "existing": existing, "max_parallel": canonical["max_parallel"],
                "nodes": nodes, "conflicts": self._conflicts(workspaces)}

    def submit(self, spec):
        identity, canonical, resolved, existing = self._prepare(spec, submitting=True)
        if not existing:
            now = self.clock()
            state = {"nodes": {n["id"]: {"status": "pending", "since": now, "task_id": None, "result_ref": None} for n in canonical["nodes"]}}
            try:
                first = plans.step(canonical, state, now)
            except plans.PlanError as exc:
                raise invalid(exc) from exc
            with self.store.transaction():
                for path in dict.fromkeys(resolved.values()):
                    self.service.register_project(path)
                self.db.execute("INSERT INTO plans VALUES (?,?,?,?,1,0,?,0,?)", (identity, json.dumps(canonical), now, now, first["outcome"], json.dumps(first)))
                self.db.executemany("INSERT INTO plan_nodes VALUES (?,?,?,'pending',?,NULL,NULL,NULL,0,NULL,'{}')",
                    ((identity, node["id"], pos, now) for pos, node in enumerate(canonical["nodes"])))
        self.enabled = True
        self.schedule()
        return self.inspect(identity, guidance=False)

    def _handoff_task(self, node):
        # A plan row is historical evidence. Require the original live owner
        # and directory as well before suggesting any context to the controller.
        scope, checkpoint = self._handoff_scopes[node["plan_id"]][node["node_id"]]
        task = self.store.task_head(node["task_id"])
        self.service.trust.check_epoch(scope.account_epoch)
        self.service.trust.check(checkpoint, scope.thread_id)
        scope.check(self.service, task)
        if scope.operation != node["operation_id"] or not self.service.trust.verified(task):
            raise BridgeError("Plan handoff scope changed", code="scope_unverified")
        return task

    def _handoff_source(self, source, recipient):
        if source["status"] != "succeeded" or not source["result_ref"]:
            return False
        try:
            task = self._handoff_task(source)
            if task["project_id"] != recipient["project_id"]:
                return False
            # A follow-up can ask about an earlier turn of its own task.
            # A separate producer must still own its completed source turn.
            if task["id"] != recipient["id"] and (task["status"] != "completed"
                    or task["turn_status"] != "completed" or task["turn_id"] != source["turn_id"]):
                return False
            ref = json.loads(source["result_ref"])
            ids = {"task_id": source["task_id"], "turn_id": source["turn_id"], "result_id": ref["result_id"]}
            if (ref["tool"] != "codex_get" or ref["arguments"] != {"view": "result", **ids}
                    or any(not isinstance(value, str) or ref[key] != value for key, value in ids.items())):
                return False
            row = self.db.execute(f"""SELECT {IDENTITY} FROM turn_results
                WHERE id=:result_id AND task_id=:task_id AND turn_id=:turn_id
                AND EXISTS (SELECT 1 FROM turns WHERE task_id=:task_id AND turn_id=:turn_id
                    AND thread_id=:thread_id AND status='completed')
                AND NOT EXISTS (SELECT 1 FROM result_expirations WHERE task_id=:task_id AND turn_id=:turn_id)""",
                {**ids, "thread_id": task["thread_id"]}).fetchone()
            if not row:
                return False
            # Verify the pinned revision and its category counts. Do not
            # capture a newer result or copy evidence into request summaries.
            metadata = self.store.evidence.pages.read(row, readonly=True)
            if metadata is None:
                return False
            value, counts = metadata
            evidence = value["evidence_completeness"]
            preview = value.get("terminal_preview")
            return (value["thread_id"] == task["thread_id"] and value["status"] == "completed"
                    and evidence["complete"] is True and evidence["gaps"] == []
                    and (any(counts[k] for k in ("agent_claims", "observed_commands", "reported_changes", "artifacts"))
                         or isinstance(preview, dict) and bool(preview.get("summary"))))
        except (BridgeError, KeyError, TypeError, ValueError):
            return False

    def _handoff_questions(self, node, requests, specs, rows):
        """Annotate only a live ask_parent bound to this exact plan turn."""
        if self.service.shutting_down or node["status"] != "running" or not node["turn_id"]:
            return {}
        parents = plans.handoff_sources(specs, node["node_id"])
        if not parents:
            return {}
        questions = []
        for item in requests:
            if (item.get("kind") != "parent_question" or item.get("task_id") != node["task_id"]
                    or item.get("status") != "pending" or item["id"] in self.service.response_tasks
                    or item.get("requires_human") is not False or item.get("pending_request_id") != item["id"]):
                continue
            try:
                live = self.service.review_request(item["id"])
                params = self.service.raw_requests.get(item["id"])
                if (live["method"] == "item/tool/call" and live["kind"] == "parent_question" and live["requires_human"] is False
                        and live["revision"] == item["revision"] and live["task_id"] == node["task_id"]
                        and params and params == live["params"] and params["tool"] == "ask_parent"
                        and params["turnId"] == node["turn_id"] and isinstance(params["arguments"]["question"], str)
                        and params["arguments"]["question"].strip()):
                    questions.append(item["id"])
            except (BridgeError, KeyError, TypeError):
                continue
        if not questions:
            return {}
        try:
            task = self._handoff_task(node)
        except (BridgeError, KeyError):
            return {}
        if task["status"] not in ("waiting", "running") or self.service.lifecycle.active_turn(task) != node["turn_id"]:
            return {}
        sources = [key for key in parents if key in rows and self._handoff_source(rows[key], task)]
        return dict.fromkeys(questions, sources) if sources else {}

    def inspect(self, identity, *, guidance=True):
        plan, nodes = self.record(identity), self.nodes(identity)
        canonical = self.canonical(plan)
        specs = {node["id"]: node for node in canonical["nodes"]}
        rows = {node["node_id"]: node for node in nodes}
        blocked = {item["id"]: item for item in json.loads(plan["decision"])["blocked"]}
        pending, summaries = [], []
        for node in nodes:
            extra = json.loads(node["data"])
            requests, request_error = {"requests": [], "next_cursor": None, "total": 0}, None
            if node["task_id"] and node["status"] not in FINAL:
                try:
                    requests = self.service.request_page(node["task_id"], limit=20)
                except BridgeError as exc:
                    request_error = bounded_result(exc.as_dict(), 8192)
                    requests["total"] = self.store.request_count(node["task_id"])
            actions, handoffs = [], {}
            if request_error:
                actions.append(step("codex_requests", {"task_id": node["task_id"]},
                    reason="Restore access to the task's project, then inspect its pending requests"))
            elif requests["total"]:
                if guidance and not plan["cancel_requested"]:
                    handoffs = self._handoff_questions(node, requests["requests"], specs, rows)
                actions.append(step("codex_requests", {"task_id": node["task_id"]},
                    reason=("Read the ask_parent question via its detail link. Check each handoff_from node's result_ref. "
                            "Share only authorized excerpts with codex_respond. Review approvals separately." if handoffs else
                            "Review and answer pending requests through their normal human or guidance route")))
            if node["status"] == "uncertain":
                if node["task_id"]:
                    task = self.store.task_head(node["task_id"])
                    if task.get("deleted"):
                        actions.append(step("codex_get", {"task_id": node["task_id"], "view": "reconciliation"},
                            reason="Inspect the deleted conversation's retained evidence; the plan cannot infer a terminal execution result"))
                    elif not task.get("thread_id"):
                        actions.append(step("codex_resume", {"task_id": node["task_id"]},
                            reason="Reconcile this task; no owned thread was established and no plan side effect is replayed"))
                    elif extra.get("reason") == "bound_turn_unknown":
                        actions.append(step("codex_history", {"task_id": node["task_id"], "kind": "turns"},
                            reason="This step has no confirmed turn identity; inspect history. The plan will not assume that the latest turn belongs to it"))
                    elif task.get("archived"):
                        actions.append(step("codex_archive", {"task_id": task["id"], "action": "unarchive"},
                            reason="Check for surviving processes and restore this archived conversation before resuming"))
                        actions.append(step("codex_resume", {"task_id": task["id"]},
                            reason="Only after restoration, reconcile this task. No plan side effect is replayed"))
                    else:
                        if node["turn_id"] and task.get("turn_id") != node["turn_id"] and extra.get("thread_id") == task["thread_id"]:
                            actions.append(execution_recovery.history_step(task["id"], node["turn_id"]))
                        actions.append(step("codex_resume", {"task_id": node["task_id"]},
                            reason="Reconcile this task; no plan side effect is replayed"))
                        if plan["cancel_requested"] and extra.get("reconciled") and extra.get("cancel_key") and task.get("turn_id") == node["turn_id"] and task["status"] in ("running", "waiting", "interrupting"):
                            actions.append(step("codex_interrupt", {"task_id": node["task_id"], "expected_turn_id": node["turn_id"]},
                                reason="The previous interrupt outcome is unknown. Inspect history, then explicitly interrupt this turn if still intended"))
                    if plan["cancel_requested"] and not task.get("deleted") and task.get("thread_id"):
                        actions.append(step("codex_delete", {"task_id": node["task_id"], "confirm_thread_id": task["thread_id"]},
                            reason="After reviewing history and stopping the task family, confirmed deletion lets this cancelled plan finish. It does not mark execution successful"))
                else:
                    actions.append(step("codex_status", {},
                        reason="Inspect the uncertain operation before any new work; no task or bound turn was established"))
            elif node["status"] == "ready" and extra.get("reason") in RETRY:
                actions.append(step("codex_list", {"view": "compact"},
                    reason="Waiting for workspace or capacity; retried only after a scheduling event"))
                actions.append(step("codex_plans", {"action": "submit"}, use_same_spec=True,
                    reason="After clearing contention, submit the same spec to request a fresh admission check"))
            pending.extend(actions)
            summaries.append({"id": node["node_id"], "status": node["status"], "since": node["since"],
                "task_id": node["task_id"], "turn_id": node["turn_id"], "result_ref": json.loads(node["result_ref"]) if node["result_ref"] else None,
                "operation_id": node["operation_id"] or extra.get("last_operation_id"),
                "attempts": node["attempt"] + int(node["operation_id"] is not None),
                "reason": extra.get("reason") or blocked.get(node["node_id"], {}).get("reason"),
                "blocked_by": blocked.get(node["node_id"], {}).get("uncertain_nodes", []), "error": extra.get("error") or request_error,
                "pending_requests": [{**{k: r[k] for k in REQUEST_FIELDS if k in r}, "details_truncated": True,
                    **({"handoff_from": handoffs[r["id"]]} if r["id"] in handoffs else {})} for r in requests["requests"]],
                "pending_requests_total": requests["total"],
                "pending_requests_next_cursor": requests["next_cursor"], "next_steps": actions})
        return {"plan_id": identity, "spec": canonical, "revision": plan["revision"], "created_at": plan["created_at"],
            "updated_at": plan["updated_at"], "cancel_requested": bool(plan["cancel_requested"]), "done": bool(plan["done"]),
            "outcome": plan["outcome"], "nodes": summaries, "decision": json.loads(plan["decision"]), "next_steps": pending[:32]}

    async def call(self, action, spec=None, plan_id=None, offset=0, limit=20):
        if action == "validate":
            result = self.validate(spec)
        elif action == "submit":
            result = self.submit(spec)
        elif action == "inspect":
            result = self.inspect(plan_id)
        elif action == "list":
            rows = self.db.execute("SELECT id,created_at,updated_at,done,outcome,cancel_requested FROM plans ORDER BY created_at DESC,id LIMIT ? OFFSET ?", (limit + 1, offset)).fetchall()
            result = {"plans": [{"plan_id": r["id"], **{k: r[k] for k in ("created_at", "updated_at", "outcome")},
                "done": bool(r["done"]), "cancel_requested": bool(r["cancel_requested"])} for r in rows[:limit]],
                "next_offset": offset + limit if len(rows) > limit else None}
        elif action == "cancel":
            self.record(plan_id)
            cancel_jobs = []
            with self.store.transaction():
                self.db.execute("UPDATE plans SET cancel_requested=1,revision=revision+1,updated_at=? WHERE id=? AND cancel_requested=0 AND done=0", (self.clock(), plan_id))
                for node in self.nodes(plan_id):
                    if node["status"] == "dispatching" and not self.db.execute("SELECT 1 FROM operations WHERE id=?", (node["operation_id"],)).fetchone():
                        if self._unadmitted(node):
                            self.update(plan_id, node["node_id"], {"status": "cancelled"}, data={"reason": "cancelled_before_dispatch"})
                        job = self.jobs.get(("dispatch", plan_id, node["node_id"]))
                        if job:
                            cancel_jobs.append(job)
                    elif node["status"] == "uncertain":
                        self.refresh(plan_id, node)
                canonical = self.canonical(self.record(plan_id))
                decision = plans.step(canonical, self.state(plan_id), self.clock())
                for skipped in decision["skip"]:
                    self.update(plan_id, skipped["id"], {"status": skipped["status"]}, data={"reason": skipped["reason"]})
                self.decision(plan_id, canonical)
            for job in cancel_jobs:
                job.cancel()
            self.schedule()
            result = self.inspect(plan_id, guidance=False)
        else:
            raise BridgeError("Unknown dependency plan action", code="invalid_arguments")
        return {"action": action, **result}

    def bind(self, operation_id, task_id, *, token=None, turn_id=None):
        node = self.db.execute("SELECT * FROM plan_nodes WHERE operation_id=?", (operation_id,)).fetchone()
        if not node or node["status"] in FINAL:
            return
        task = self.store.task_head(task_id)
        fields = {"task_id": task_id}
        if turn_id:
            fields["turn_id"] = turn_id
        data = {"thread_id": task.get("thread_id")}
        if turn_id and not node["turn_id"]:
            data["generation"] = task.get("verified_generation")
        if token:
            data.update(start_token=token, before_turn_id=task.get("turn_id"))
            if scope := self.scope(operation_id):
                bound = replace(scope, task_id=task_id, thread_id=task["thread_id"])
                self._handoff_scopes.setdefault(node["plan_id"], {})[node["node_id"]] = (bound, self.service.trust.snapshot())
        self.update(node["plan_id"], node["node_id"], fields, data=data)
        if turn_id:
            self.live_starts.pop(operation_id, None)
        if task.get("plan_id") != node["plan_id"] or task.get("plan_node_id") != node["node_id"]:
            self.service.lifecycle.metadata(task_id, {"plan_id": node["plan_id"], "plan_node_id": node["node_id"]})

    def execution_sent(self, operation_id):
        node = self.db.execute("SELECT task_id,data FROM plan_nodes WHERE operation_id=?", (operation_id,)).fetchone()
        if node:
            token = json.loads(node["data"]).get("start_token")
            task = self.store.task_head(node["task_id"])
            ambiguous = (task.get("queue_reservation") or task.get("queue_uncertain") or
                any(claim["kind"] in ("goal", "queue") for claim in self.store.claims(task_id=node["task_id"])))
            self.live_starts.pop(operation_id, None)
            if token and not ambiguous:
                # Immutable AUTOINCREMENT ordinals bound the known turns without
                # copying a conversation's history at every dispatch.
                boundary = self.db.execute("SELECT COALESCE(MAX(ordinal),0) FROM turns").fetchone()[0]
                self.live_starts[operation_id] = (node["task_id"], token, self.service.backend.generation, boundary)

    def observed_turn(self, task_id, turn_id):
        task = self.store.task_head(task_id)
        token = task.get("turn_start")
        if token:
            for row in self.db.execute("SELECT operation_id,data FROM plan_nodes WHERE task_id=? AND turn_id IS NULL AND status IN ('dispatching','uncertain')", (task_id,)).fetchall():
                witness = self.live_starts.get(row["operation_id"])
                if (witness and witness[:3] == (task_id, token, self.service.backend.generation)
                        and json.loads(row["data"]).get("start_token") == token):
                    family = task.get("root_task_id") or task_id
                    known = self.db.execute("""SELECT 1 FROM turns WHERE turn_id=? AND ordinal<=?
                        AND task_id IN (SELECT id FROM tasks WHERE root_task_id=? UNION SELECT ?) LIMIT 1""",
                        (turn_id, witness[3], family, family)).fetchone()
                    if not known:
                        self.bind(row["operation_id"], task_id, turn_id=turn_id)

    def reconciled(self, task_id):
        family = self.service.resources.family(task_id)
        for row in self.db.execute("SELECT n.plan_id,n.node_id FROM plan_nodes n JOIN tasks t ON t.id=n.task_id WHERE t.root_task_id=? AND n.status='uncertain'", (family,)).fetchall():
            self.update(row["plan_id"], row["node_id"], data={"reconciled": True})
        self.schedule()

    def confirmed_delete(self, task_id):
        for node in self.db.execute("""SELECT n.* FROM plan_nodes n LEFT JOIN operations o ON o.id=n.operation_id
                WHERE n.task_id=? OR o.task_id=?""", (task_id, task_id)).fetchall():
            if node["status"] in FINAL:
                continue
            self.update(node["plan_id"], node["node_id"], data={"confirmed_task_delete": True})
        self.schedule()

    def matches_operation(self, node, operation):
        data = json.loads(node["data"])
        tool = data["tool"]
        values = arguments(tool, data["dispatch_arguments"])
        legacy = legacy_operation_arguments(tool, values)
        return operation["fingerprint"] in {self.service.operation_fingerprint(tool, value) for value in (values, legacy)}

    def identity_conflict(self, identity, node):
        if json.loads(node["data"]).get("start_token") or node["turn_id"]:
            raise BridgeError("Stored dependency plan operation identity is inconsistent; inspect state before running more work",
                code="state_invalid", ids={"plan_id": identity, "operation_id": node["operation_id"]})
        error = BridgeError("operation_id was already used with different arguments", code="operation_conflict")
        self.update(identity, node["node_id"], {"status": "failed"},
            data={"reason": error.code, "error": error.as_dict()}, reconciled=node["status"] == "uncertain")

    def refused(self, identity, node, operation):
        if not operation or operation["code"] not in ("native_rejected", "optional_native_capability_unavailable"):
            return False
        result = json.loads(operation["result"])
        error = result["error_data"]
        # Legacy optional-capability receipts could be stored as uncertain
        # despite a definite refusal. Other historical unknowns stay fenced.
        if error.get("uncertain") is not False or (
                operation["code"] == "native_rejected"
                and (operation["state"] != "done" or result.get("operation_refused") is not True)):
            return False
        self.live_starts.pop(node["operation_id"], None)
        self.update(identity, node["node_id"], {"status": "failed"}, reconciled=node["status"] == "uncertain",
            data={"reason": error["code"], "error": bounded_result(error, 8192)})
        return True

    def preserve_admissions(self):
        # Transient admission rows are cleared on restart. A row without its
        # corresponding operation is evidence of incomplete durable state.
        rows = self.db.execute("""SELECT n.plan_id,n.node_id FROM admissions a
            JOIN plan_nodes n ON n.operation_id=a.operation_id
            LEFT JOIN operations o ON a.operation_id=o.id
            WHERE o.id IS NULL AND n.status IN ('dispatching','running')""").fetchall()
        for row in rows:
            self.update(row["plan_id"], row["node_id"], {"status": "uncertain"},
                        data={"reason": "execution_uncertain", "reconciled": False})

    def _unadmitted(self, node):
        """With no operation row, only a proven pre-admission job may resume or cancel."""
        if node["status"] == "uncertain":
            return False
        data = json.loads(node["data"])
        operation, identity, node_id = node["operation_id"], node["plan_id"], node["node_id"]
        args = data.get("dispatch_arguments")
        evidence = self.db.execute("""SELECT 1 FROM operation_details WHERE id=?
            UNION ALL SELECT 1 FROM operation_tombstones WHERE id=?
            UNION ALL SELECT 1 FROM resource_reservations WHERE id=?
            UNION ALL SELECT 1 FROM admissions WHERE operation_id=? LIMIT 1""", (operation,) * 4).fetchone()
        if (node["status"] != "dispatching" or evidence or node["turn_id"] or data.get("start_token")
                or not isinstance(args, dict) or args.get("request_id") != operation
                or (data.get("tool") == "codex_start" and node["task_id"])
                or operation != f"plan:{identity}:{node_id}:{node['attempt']}"):
            self.update(identity, node_id, {"status": "uncertain"}, data={"reason": "execution_uncertain", "reconciled": False})
            return False
        return True

    def recover(self):
        for node in self.db.execute("SELECT n.* FROM plan_nodes n JOIN plans p ON p.id=n.plan_id WHERE p.done=0 AND n.status IN ('running','dispatching')").fetchall():
            operation = self.db.execute("SELECT state,fingerprint,result,json_extract(result,'$.operation_rejected') rejected,json_extract(result,'$.error_data.code') code FROM operations WHERE id=?", (node["operation_id"],)).fetchone()
            if operation and not self.matches_operation(node, operation):
                self.identity_conflict(node["plan_id"], node)
                continue
            if self.refused(node["plan_id"], node, operation):
                continue
            if operation and operation["state"] == "done" and operation["rejected"] and node["status"] == "dispatching":
                self.rejected(node["plan_id"], dict(node), operation["code"])
                continue
            task = self.store.task_head(node["task_id"]) if node["task_id"] else None
            if operation and operation[0] != "done" or task and (task["status"] in ("needs_resume", "uncertain", "recovering") or processes.pending(task)):
                self.update(node["plan_id"], node["node_id"], {"status": "uncertain"}, data={"reason": "broker_restart", "reconciled": False})
        if self.enabled:
            self.schedule()

    def own_job(self):
        try:
            current = asyncio.current_task()
        except RuntimeError:
            return False
        key = self.service.current_operation.get()
        return current is self.worker or current in self.jobs.values() or bool(key and key.startswith("plan:"))

    def schedule(self, *, retry=True):
        if not self.enabled or self.service.shutting_down:
            return
        if retry:
            self.version += 1
        self.dirty = True
        if self.worker is None or self.worker.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            self.worker = loop.create_task(self.run())
            self.worker.add_done_callback(lambda job: job.exception() if not job.cancelled() else None)

    def changed(self):
        if self.enabled and not self.own_job():
            self.schedule()

    async def idle(self):
        while self.worker and not self.worker.done() or self.jobs:
            waiting = [*self.jobs.values(), *([self.worker] if self.worker else [])]
            await asyncio.wait(waiting)
            for job in waiting:
                job.result()
        if self.worker:
            self.worker.result()

    async def close(self):
        pending = [*self.jobs.values(), *([self.worker] if self.worker else [])]
        for job in pending:
            job.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        self._handoff_scopes.clear()

    async def run(self):
        self.service.current_operation.set(None)
        self.service.operation_context.set(None)
        self._scope.set(None)
        while self.dirty and not self.service.shutting_down:
            self.dirty = False
            for row in self.db.execute("SELECT id,spec,cancel_requested FROM plans WHERE done=0 ORDER BY created_at,id").fetchall():
                identity, canonical = row["id"], self.canonical(row)
                for node in self.nodes(identity):
                    self.refresh(identity, node)
                decision = self.decide(identity, canonical)
                for skipped in decision["skip"]:
                    self.update(identity, skipped["id"], {"status": skipped["status"]}, data={"reason": skipped["reason"]})
                failed = False
                for node_id in decision["dispatch"]:
                    node = next(n for n in self.nodes(identity) if n["node_id"] == node_id)
                    if node["status"] == "pending":
                        spec = next(n for n in canonical["nodes"] if n["id"] == node_id)
                        state = self.state(identity)["nodes"]
                        since = max([node["since"], *(state[parent]["since"] for parent in spec["after"])])
                        self.update(identity, node_id, {"status": "ready", "since": since})
                    if (self.wait_versions.get((identity, node_id), -1) < self.version
                            and not self.launch(identity, canonical, node_id)):
                        # A synchronous refusal invalidates this entire decision.
                        # Recompute skips and dispatches before starting more work.
                        failed = self.dirty = True
                        break
                if failed:
                    continue
                for node_id in decision["interrupt"]:
                    self.launch_cancel(identity, node_id)
                if row["cancel_requested"]:
                    for node in self.nodes(identity):
                        if node["status"] == "uncertain" and json.loads(node["data"]).get("reconciled") and node["task_id"]:
                            task = self.store.task_head(node["task_id"])
                            if task["status"] in ("running", "waiting", "interrupting") and task.get("turn_id") == node["turn_id"]:
                                self.launch_cancel(identity, node["node_id"])
                self.decision(identity, canonical)
            self.enabled = bool(self.db.execute("SELECT 1 FROM plans WHERE done=0 LIMIT 1").fetchone())
            await self.service.wake()

    def decision(self, identity, canonical):
        value = self.decide(identity, canonical)
        if value["done"]:
            self._handoff_scopes.pop(identity, None)
        plan = self.record(identity)
        if plan["decision"] != json.dumps(value) or bool(plan["done"]) != value["done"] or plan["outcome"] != value["outcome"]:
            with self.store.transaction():
                self.db.execute("UPDATE plans SET decision=?,done=?,outcome=?,revision=revision+1,updated_at=? WHERE id=?",
                    (json.dumps(value), int(value["done"]), value["outcome"], self.clock(), identity))

    def decide(self, identity, canonical):
        state, held = self.state(identity), {}
        failures = {node["id"] for node in canonical["nodes"] if node["on_failure"] == "stop"}
        stopping = state["cancel_requested"] or any(node_id in failures and record["status"] == "failed"
            for node_id, record in state["nodes"].items())
        unknown = [node_id for node_id, record in state["nodes"].items() if record["status"] == "uncertain"]
        active = sum(record["status"] in plans.ACTIVE for record in state["nodes"].values())
        # An unsent admission waits for another resource event and occupies no
        # parallel slot. Exclude it from this pure decision, without changing
        # its durable ready state or making it look uncertain to the caller.
        for node_id, record in state["nodes"].items():
            if not stopping and record["status"] == "ready" and self.wait_versions.get((identity, node_id), -1) >= self.version:
                held[node_id] = next(n for n in self.nodes(identity) if n["node_id"] == node_id)
                state["nodes"][node_id] = {**record, "status": "uncertain"}
        value = plans.step(canonical, state, self.clock())
        free = max(0, canonical["max_parallel"] - active - len(unknown))
        for node_id in value["dispatch"][free:]:
            value["blocked"].append({"id": node_id, "reason": "capacity", "uncertain_nodes": unknown})
        value["dispatch"] = value["dispatch"][:free]
        if not active and not value["dispatch"] and (unknown or held):
            value["outcome"], value["done"] = "blocked", False
        for blocked in value["blocked"]:
            if blocked["id"] in held:
                blocked["reason"] = json.loads(held[blocked["id"]]["data"]).get("reason") or "workspace_busy"
            elif held and blocked["reason"] == "upstream_uncertain" and not any(n["status"] == "uncertain" for n in self.nodes(identity)):
                blocked["reason"] = "dependencies_pending"
        return value

    def refresh(self, identity, node):
        if node["status"] in FINAL or node["status"] in ("pending", "ready"):
            return
        data = json.loads(node["data"])
        operation = self.db.execute("SELECT state,task_id,fingerprint,result,json_extract(result,'$.operation_rejected') rejected,json_extract(result,'$.error_data.code') code FROM operations WHERE id=?", (node["operation_id"],)).fetchone()
        if node["status"] == "dispatching" and ("dispatch", identity, node["node_id"]) in self.jobs:
            return
        if operation and not self.matches_operation(node, operation):
            self.identity_conflict(identity, node)
            return
        if self.refused(identity, node, operation):
            return
        cancelled = self.record(identity)["cancel_requested"]
        if cancelled and data.get("confirmed_task_delete"):
            self.update(identity, node["node_id"], {"status": "failed"}, reconciled=node["status"] == "uncertain",
                data={"reason": "task_deleted", "reconciled": False})
            return
        if operation is None:
            if self._unadmitted(node):
                if cancelled:
                    self.update(identity, node["node_id"], {"status": "cancelled"}, data={"reason": "cancelled_before_dispatch"})
                else:
                    self.launch_existing(identity, node)
            return
        if cancelled and node["status"] == "uncertain":
            job = self.service.operation_tasks.get(node["operation_id"])
            reservation = self.db.execute("""SELECT 1 FROM resource_reservations WHERE id=?
                AND (token IS NOT NULL OR native_key IS NOT NULL OR turn_id IS NOT NULL)""", (node["operation_id"],)).fetchone()
            expired = self.db.execute("SELECT 1 FROM operation_tombstones WHERE id=?", (node["operation_id"],)).fetchone()
            unsent = (not data.get("start_token") and not node["turn_id"] and not reservation and not expired
                and operation["state"] != "done" and (not job or job.done()))
            if unsent:
                self.update(identity, node["node_id"], {"status": "failed"}, reconciled=True,
                    data={"reason": "cancelled_before_execution", "reconciled": False})
                return
        if node["status"] == "uncertain" and not data.get("reconciled"):
            return
        if operation["state"] == "done" and operation["rejected"]:
            self.rejected(identity, node, operation["code"])
            return
        task = self.store.task_head(node["task_id"]) if node["task_id"] else None
        if task and self.service.recorded_unstarted(task):
            self.update(identity, node["node_id"], {"status": "failed"}, reconciled=node["status"] == "uncertain",
                data={"reason": "not_started", "reconciled": False})
            return
        unsafe = not task or task.get("deleted") or task["status"] in ("needs_resume", "uncertain", "recovering") or processes.pending(task)
        unknown = operation["state"] != "done" and not data.get("reconciled")
        if unsafe or unknown:
            if node["status"] != "uncertain":
                self.update(identity, node["node_id"], {"status": "uncertain"}, data={"reason": "execution_uncertain", "reconciled": False})
            return
        if node["status"] == "uncertain" and not data.get("reconciled"):
            return
        if node["status"] == "dispatching":
            self.update(identity, node["node_id"], {"status": "running"})
            node = dict(self.db.execute("SELECT * FROM plan_nodes WHERE plan_id=? AND node_id=?", (identity, node["node_id"])).fetchone())
        if not node["turn_id"]:
            self.update(identity, node["node_id"], {"status": "uncertain"}, data={"reason": "bound_turn_unknown", "reconciled": False})
            return
        turn = self.db.execute("SELECT status FROM turns WHERE task_id=? AND thread_id=? AND turn_id=?", (node["task_id"], data.get("thread_id"), node["turn_id"])).fetchone()
        if (not turn or turn[0] not in TERMINAL) and task.get("turn_id") != node["turn_id"]:
            if node["status"] != "uncertain" or data.get("reconciled"):
                self.update(identity, node["node_id"], {"status": "uncertain"}, data={"reason": "bound_turn_changed", "reconciled": False})
            return
        family = self.service.resources.family(node["task_id"])
        children = self.db.execute("""WITH children AS (
            SELECT status,deleted,archived,json_extract(projection,'$.turn_status') turn_status FROM tasks
            WHERE root_task_id=? AND id!=?)
            SELECT COALESCE(MAX(status IN ('needs_resume','uncertain','recovering') OR
                ((deleted OR archived) AND COALESCE(turn_status,'') NOT IN ('completed','failed','interrupted'))),0) unknown,
            COALESCE(MAX(status IN ('starting','queued','running','waiting','interrupting')),0) active,
            COALESCE(MAX(status IN ('failed','interrupted') OR turn_status IN ('failed','interrupted')),0) failed
            FROM children""", (family, node["task_id"])).fetchone()
        child_unknown = children["unknown"] or self.db.execute("""SELECT 1 FROM workspace_claims c JOIN tasks t ON t.id=c.task_id
            WHERE t.root_task_id=? AND t.deleted=0 AND c.state!='inactive' AND json_extract(c.data,'$.reason')=? LIMIT 1""", (family, processes.REASON)).fetchone()
        if child_unknown:
            if node["status"] != "uncertain":
                self.update(identity, node["node_id"], {"status": "uncertain"}, data={"reason": "descendant_uncertain", "reconciled": False})
            return
        pending = self.db.execute(self.store.family_query() + "SELECT 1 FROM requests WHERE task_id IN (SELECT id FROM family) AND status IN ('pending','answering') LIMIT 1", (node["task_id"],)).fetchone()
        if not turn or turn[0] not in TERMINAL or children["active"] or pending:
            return
        budget, budget_stop = self.service.resources.policy(family)
        if not budget_stop or not budget_stop["active"]:
            crossed = self.service.resources.breach(self.service.resources.usage(node["task_id"]), budget) if budget else None
            if crossed:
                budget_stop = self.service.resources.stop(family, crossed)
                self.service.schedule_budget_check(node["task_id"])
        failed = turn[0] != "completed" or children["failed"] or budget_stop and budget_stop["active"]
        result = self.db.execute("SELECT id FROM turn_results WHERE task_id=? AND turn_id=? ORDER BY revision DESC LIMIT 1", (node["task_id"], node["turn_id"])).fetchone()
        if not result:
            self.store.evidence.result(node["task_id"], node["turn_id"], limit=1)
            result = self.db.execute("SELECT id FROM turn_results WHERE task_id=? AND turn_id=? ORDER BY revision DESC LIMIT 1", (node["task_id"], node["turn_id"])).fetchone()
        artifacts = [r[0] for r in self.db.execute("SELECT json_extract(j.value,'$.artifact_id') FROM turn_results r,json_each(r.data,'$.artifacts') j WHERE r.id=? LIMIT 65", (result[0],))]
        reference = step("codex_get", {"task_id": node["task_id"], "turn_id": node["turn_id"], "result_id": result[0], "view": "result"},
            task_id=node["task_id"], turn_id=node["turn_id"], result_id=result[0],
            artifact_ids=artifacts[:64], artifacts_truncated=len(artifacts) > 64)
        reason = "budget_exceeded" if budget_stop and budget_stop["active"] else turn[0] if turn[0] != "completed" else "descendant_failed" if children["failed"] else "completed"
        self.update(identity, node["node_id"], {"status": "failed" if failed else "succeeded", "result_ref": reference},
            data={"reason": reason, "reconciled": False}, reconciled=node["status"] == "uncertain")

    def rejected(self, identity, node, code):
        self.live_starts.pop(node["operation_id"], None)
        if code in RETRY and node["status"] == "dispatching":
            self.wait_versions[(identity, node["node_id"])] = self.attempt_versions.get((identity, node["node_id"]), self.version)
            ready_since = json.loads(node["data"]).get("ready_since", node["since"])
            self.update(identity, node["node_id"], {"status": "ready", "since": ready_since, "operation_id": None, "attempt": node["attempt"] + 1},
                data={"reason": code, "last_operation_id": node["operation_id"], "dispatch_arguments": None}, rejected=True)
        else:
            self.update(identity, node["node_id"], {"status": "failed"}, data={"reason": code}, reconciled=node["status"] == "uncertain")

    def _dispatch_arguments(self, identity, canonical, spec, operation):
        state = self.state(identity)["nodes"]
        prompt = spec["prompt"]
        handoff = plans.handoff_text(canonical, spec["id"], state) if prompt or spec["action"] == "review" else ""
        if handoff:
            prompt += "\n\n" + handoff
        args = {"request_id": operation}
        if spec["action"] == "start":
            args.update(spec["target"], prompt=prompt, **spec.get("settings", {}))
        else:
            args["task_id"] = state[spec["target"]["node"]]["task_id"]
            if spec["action"] == "send":
                args["prompt"] = prompt
            elif prompt:
                args.update(target="custom", instructions=("Review uncommitted changes in this project.\n\n" if not spec["prompt"] else "") + prompt)
        return args

    def _start_dispatch(self, identity, canonical, spec, args):
        # Waiting on a dependency may outlive the project's registration.
        # Check the destination again before binding or forwarding a prompt.
        node_id = spec["id"]
        start_id = spec["target"].get("node", node_id)
        start = next(n for n in canonical["nodes"] if n["id"] == start_id)
        task = None
        try:
            if not spec["prompt"] and spec["action"] != "review":
                raise plans.PlanError("invalid_plan", f"Node {node_id} needs a nonempty prompt.")
            key, path = self._resolve(start)
            try:
                directory = path.stat(follow_symlinks=False)
            except OSError as exc:
                raise plans.PlanError("invalid_target", f"Node {node_id} project became unavailable.") from exc
            if "task_id" in args:
                task = self.store.task_head(args["task_id"])
                if task.get("project_id") != key or not isinstance(task.get("project"), str) or Path(task["project"]) != path:
                    raise plans.PlanError("invalid_target", f"Node {node_id} task no longer belongs to its start project.")
        except (plans.PlanError, BridgeError) as exc:
            error = invalid(exc) if isinstance(exc, plans.PlanError) else exc
            self.update(identity, node_id, {"status": "failed"}, data={"reason": error.code, "error": error.as_dict()})
            return False
        if "task_id" in args:
            self.bind(args["request_id"], args["task_id"])
        scope = DispatchScope(args["request_id"], key, path, directory, args.get("task_id"),
                              task.get("thread_id") if task else None, self.service.trust.account_epoch)
        # The worker and the shielded operation inherit the binding even if
        # dispatch is cancelled while waiting for a native acknowledgement.
        token = self._scope.set(scope)
        try:
            self.start_job(("dispatch", identity, node_id), self.execute(identity, node_id, "codex_" + spec["action"], args))
        finally:
            self._scope.reset(token)
        return True

    def launch(self, identity, canonical, node_id):
        key = ("dispatch", identity, node_id)
        if key in self.jobs:
            return True
        node = next(n for n in self.nodes(identity) if n["node_id"] == node_id)
        spec = next(n for n in canonical["nodes"] if n["id"] == node_id)
        operation = f"plan:{identity}:{node_id}:{node['attempt']}"
        self.attempt_versions[(identity, node_id)] = self.version
        args = self._dispatch_arguments(identity, canonical, spec, operation)
        self.update(identity, node_id, {"status": "dispatching", "operation_id": operation}, data={"dispatch_arguments": args, "tool": "codex_" + spec["action"], "reason": None, "ready_since": node["since"]})
        return self._start_dispatch(identity, canonical, spec, args)

    def launch_existing(self, identity, node):
        data = json.loads(node["data"])
        operation, node_id = node["operation_id"], node["node_id"]
        # Older unsent jobs may include references from other projects.
        # Derive this unadmitted request from the original, immutable plan.
        canonical = self.canonical(self.record(identity))
        states = self.state(identity)["nodes"]
        if any(spec["on_failure"] == "stop" and states[spec["id"]]["status"] == "failed"
               for spec in canonical["nodes"]):
            self.update(identity, node_id, {"status": "skipped"}, data={"reason": "plan_stopped"})
            return
        spec = next(n for n in canonical["nodes"] if n["id"] == node_id)
        args = self._dispatch_arguments(identity, canonical, spec, operation)
        tool = "codex_" + spec["action"]
        if data.get("tool") != tool or (node["task_id"] and node["task_id"] != args.get("task_id")):
            self.update(identity, node_id, {"status": "uncertain"}, data={"reason": "execution_uncertain", "reconciled": False})
            return
        if args != data["dispatch_arguments"]:
            self.update(identity, node_id, data={"dispatch_arguments": args})
        self._start_dispatch(identity, canonical, spec, args)

    def start_job(self, key, work):
        if key in self.jobs:
            work.close()
            return
        job = asyncio.create_task(work)
        self.jobs[key] = job
        def done(current):
            self.jobs.pop(key, None)
            if not current.cancelled():
                current.exception()
            self.schedule(retry=False)
        job.add_done_callback(done)

    async def execute(self, identity, node_id, tool, args):
        self.service.current_operation.set(None)
        self.service.operation_context.set(None)
        try:
            await dispatch(self.service, tool, args)
        except Exception as exc:
            error = error_envelope(exc)["error"]
            self.update(identity, node_id, data={"error": bounded_result(error, 8192)})
            known = ("invalid_arguments", "operation_expired", "operation_conflict", "optional_native_capability_unavailable")
            if (error["code"] in known[2:] and not error["uncertain"]
                    or not self.db.execute("SELECT 1 FROM operations WHERE id=?", (args["request_id"],)).fetchone()):
                self.update(identity, node_id, {"status": "failed" if error["code"] in known else "uncertain"}, data={"reason": error["code"]})
        else:
            row = self.db.execute("SELECT json_extract(d.data,'$.acknowledged_turn.task_id') task_id,json_extract(d.data,'$.acknowledged_turn.turn_id') turn_id FROM operation_details d WHERE d.id=?", (args["request_id"],)).fetchone()
            if row and row["task_id"] and row["turn_id"]:
                self.bind(args["request_id"], row["task_id"], turn_id=row["turn_id"])

    def launch_cancel(self, identity, node_id):
        node = next(n for n in self.nodes(identity) if n["node_id"] == node_id)
        data = json.loads(node["data"])
        if not node["task_id"] or not node["turn_id"]:
            return
        operation = data.get("cancel_key") or f"plan:{identity}:{node_id}:cancel"
        if data.get("cancel_key") and (self.db.execute("SELECT 1 FROM operations WHERE id=?", (operation,)).fetchone()
                or self.db.execute("SELECT 1 FROM operation_tombstones WHERE id=?", (operation,)).fetchone()):
            return
        self.update(identity, node_id, data={"cancel_key": operation})
        async def cancel():
            try:
                await dispatch(self.service, "codex_interrupt", {"task_id": node["task_id"], "expected_turn_id": node["turn_id"], "request_id": operation})
            except Exception as exc:
                row = self.db.execute("SELECT state FROM operations WHERE id=?", (operation,)).fetchone()
                if row and row[0] != "done":
                    current = next(n for n in self.nodes(identity) if n["node_id"] == node_id)
                    if current["status"] in ("running", "uncertain"):
                        self.update(identity, node_id, {"status": "uncertain"}, data={"reason": "cancel_uncertain", "reconciled": False,
                            "error": bounded_result(error_envelope(exc)["error"], 8192)})
        self.start_job(("cancel", identity, node_id), cancel())
