"""Disposable v4 synthetic scenarios. No production account, socket or project."""

import asyncio
import os
import tempfile
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import mcp, tools, worktrees
from tests.helpers import read_fake_history

from .. import fixture
from ..protocol import compact
from ..study_fixture import StudyFixture
from ..study_protocol import digest
from ..study_replay import native_calls
from . import variant_fixture

GIT = {"checkout", "inspect_checkout", "handoff_patch", "remove_checkout", "keep_branch"}
QUEUES = {"queue_list", "queue_update", "queue_delete", "queue_reorder", "queue_start"}
PROCESSES = {"clean", "terminate"}
GOALS = {"goal_get", "goal_clear", "goal_pause"}
PLANS = {"submit", "cancel_plan"}
SEED_GOAL = {"threadId": "native-T1", "objective": "Check quoting", "status": "active",
             "origin": "user", "tokenBudget": 5000, "tokensUsed": 0, "timeUsedSeconds": 0,
             "createdAt": 1, "updatedAt": 1}


class Scenario(StudyFixture):
    def __init__(self, base, seed, row):
        super().__init__(base, seed, row.get("setup"))
        self.cid = row["id"]
        self.variant = row.get("variant", {})
        self.source = b"original\n" * self.variant.get("source_lines", 1)
        self.rule = row.get("seed_rule", row["rule"])
        self.notes = base / "notes"
        if self.rule in ("register", "create_directory"):
            # Alias the complete path before the temporary-root substitution
            # can leave a native Windows separator in the public path.
            self.path_aliases[str(self.notes)] = "/fixture/notes"
        self.repo = base / "repo"
        self.checkout = base / "repo.worktrees" / "trial"
        self.log = []

    def task(self, name, *args, **kwargs):
        thread = super().task(name, *args, **kwargs)
        variant_fixture.prepare_thread(self, thread, name)
        if self.rule in QUEUES:
            thread["queue"] = [
                {"id": key, "clientUserMessageId": "seed-" + key, "input": [{"type": "text", "text": text}]}
                for key, text in (("Q1", "Check types"), ("Q2", "Check imports"))]
            for i in range(3, self.variant.get("queued", 2) + 1):
                thread["queue"].append({"id": f"Q{i}", "clientUserMessageId": f"seed-Q{i}",
                                        "input": [{"type": "text", "text": f"Check batch {i}"}]})
        elif self.rule in GOALS:
            thread["goal"] = {**SEED_GOAL, "tokenBudget": self.variant.get("goal_tokens", SEED_GOAL["tokenBudget"])}
        elif self.rule in PROCESSES or "processes" in self.variant:
            processes = ["web", "worker"] + [f"job-{i}" for i in range(3, self.variant.get("processes", 2) + 1)]
            thread["background"] = [{"processId": key, "itemId": "test-" + key,
                                     "command": "fixture sleep", "cwd": str(self.project)}
                                    for key in processes]
        return thread

    async def start_native(self):
        variant_fixture.native_seed(self)
        await super().start_native()

    async def seed(self, case):
        if self.rule == "register":
            self.notes.mkdir()
            (self.notes / "keep.txt").write_bytes(b"preserve")
        with variant_fixture.prepare(self, case):
            await super().seed(case)
        variant_fixture.finish(self)
        if self.rule in GIT:
            await self.seed_checkout()
        if self.rule == "cancel_plan":
            scheduler = self.service.scheduler
            plan = scheduler.submit({"version": 1, "name": "Pending", "nodes": [
                {"id": "check", "action": "start", "target": {"project_id": self.project_id}, "prompt": "hold"}]})
            self.plan_id = plan["plan_id"]
            async with self.service.changed:
                await asyncio.wait_for(self.service.changed.wait_for(
                    lambda: scheduler.inspect(self.plan_id)["nodes"][0]["status"] == "running"), 15)
            node, = scheduler.inspect(self.plan_id)["nodes"]
            self.path_aliases.update({self.plan_id: fixture.PLAN_ID, node["task_id"]: "T1", node["turn_id"]: "U1"})
        if self.rule in GIT | {"cancel_plan"}:
            self.initial_operations = self.operations()
            self.native.clear()
            self.store.db.execute("DELETE FROM trial_claims")
        self.before = self.snapshot()
        self.state_sha256 = digest(compact([self.state_sha256, self.rule, self.before]))

    async def seed_checkout(self):
        self.repo.mkdir(mode=0o700)
        (self.repo / "tracked.txt").write_bytes(self.source)
        for command in (["init", "--initial-branch=main"], ["config", "user.name", "Offline fixture"],
                        ["config", "user.email", "fixture@example.invalid"],
                        ["add", "--", "tracked.txt"], ["commit", "-m", "fixture"]):
            await asyncio.to_thread(worktrees._git, command, self.repo, write=True)
        args = {"repo": str(self.repo), "name": "trial"}
        self.preview = await tools.dispatch(self.service, "codex_worktrees", {"action": "plan", **args})
        self.path_aliases[self.preview["plan_id"]] = fixture.PLAN_ID
        if self.rule == "checkout":
            return
        created = await tools.dispatch(self.service, "codex_worktrees", {
            **args, "action": "create", "operation_id": "seed-checkout", "plan_id": self.preview["plan_id"]})
        self.checkout_id = created["project_id"]
        self.path_aliases[self.checkout_id] = "WT1"
        if self.rule == "handoff_patch":
            task = await tools.dispatch(self.service, "codex_start", {
                "project_id": self.checkout_id, "prompt": "Inspect parser", "operation_id": "seed-task"})
            self.work_task = task["id"]
            self.path_aliases[self.work_task] = "W1"
            async with self.service.changed:
                await asyncio.wait_for(self.service.changed.wait_for(
                    lambda: self.store.task_head(self.work_task)["status"] == "completed"), 15)
            await self.service.reconcile_claims(self.work_task)
            (self.checkout / "tracked.txt").write_bytes(b"fixture handoff\n")

    def bind(self, name, args):
        if name == "codex_projects" and args.get("path") == "/fixture/notes":
            return {**args, "path": str(self.notes)}
        if name == "codex_worktrees" and self.rule in GIT:
            args = dict(args)
            for key, source, target in (
                    ("repo", "/fixture/repo", str(self.repo)), ("plan_id", fixture.PLAN_ID, self.preview["plan_id"]),
                    ("project_id", "WT1", getattr(self, "checkout_id", None)),
                    ("task_id", "W1", getattr(self, "work_task", None))):
                if args.get(key) == source:
                    args[key] = target
            return args
        return super().bind(name, args)

    async def execute(self, arm, name, arguments):
        if self.rule == "queue_start":
            # Freeze the order of the fake's completion notification and
            # the bridge's post-start reservation scan. Otherwise the same
            # scan can straddle two native states on a busy test machine.
            reconcile = self.service.reconcile_claims

            async def after_completion(*args, **kwargs):
                turn = next((n.get("turn") for n in self.native
                             if n["method"] == "thread/queue/start" and n["ack"]), None)
                if turn:
                    def settled():
                        head = self.store.task_head("T1")
                        return head["turn_id"] == turn and head["status"] in ("completed", "failed", "interrupted")

                    async with self.service.changed:
                        await asyncio.wait_for(self.service.changed.wait_for(settled), 15)
                return await reconcile(*args, **kwargs)

            with patch.object(self.service, "reconcile_claims", after_completion):
                return await super().execute(arm, name, arguments)
        if not (self.rule in PLANS | GIT):
            return await super().execute(arm, name, arguments)
        # The v3 harness explicitly forbids plan/worktree writes. Exercise these
        # via the same public MCP path, bound to our own temporary store only.
        host = fixture.ArmAdapter(self.config, arm)
        host.version, host.ready = fixture.VERSION, True
        frames = []

        async def write(message):
            frames.append(message)

        async def connected(config):
            self.broker_calls += 1

        async def exchange(config, method, *, name, args):
            expected = "codex_worktrees" if self.rule in GIT else "codex_plans"
            if config is not self.config or method not in ("tool", "v04_plans") or name != expected:
                raise ValueError("Unexpected synthetic dispatch")
            if method == "v04_plans":
                return await fixture.archived_dispatch(self.service, name, self.bind(name, args), legacy_plan=True)
            return await tools.dispatch(self.service, name, self.bind(name, args))

        host.write = write
        with patch.object(mcp, "ensure_broker", connected), patch.object(mcp, "rpc", exchange):
            await host.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": arguments}})
        frame, = frames
        if "error" in frame:
            return {"ok": False, "rpc_error": frame["error"]}
        result = frame["result"]["structuredContent"]
        if name == "codex_plans" and result["ok"]:
            self.plan_id = result["plan_id"]
            self.path_aliases[self.plan_id] = fixture.PLAN_ID
        if name == "codex_worktrees" and self.rule == "checkout" and result["ok"]:
            self.checkout_id = result["project_id"]
            self.path_aliases[self.checkout_id] = "WT1"
        return self.virtual(result)

    async def settle(self, start):
        if self.rule in PLANS and self.plan_id:
            scheduler = self.service.scheduler
            async with self.service.changed:
                await asyncio.wait_for(self.service.changed.wait_for(lambda: scheduler.record(self.plan_id)["done"]), 15)
            await asyncio.wait_for(scheduler.idle(), 15)
        await super().settle(start)
        self.log[-1]["native"] = native_calls(self.native[start:])

    def snapshot(self):
        """Small independent facts from the native store and the private filesystem."""
        state = {"fixture": variant_fixture.facts(self)} if self.variant else {}
        if self.rule in QUEUES | GOALS | PROCESSES | {"current", "next"}:
            thread = read_fake_history(self.state)["native-T1"]
            task = self.store.get("tasks", "T1")
            state["task"] = {k: task.get(k) for k in ("id", "status", "turn_id", "effort", "model")}
            state["queue"] = [[q["id"], q["input"][0]["text"]] for q in thread.get("queue", [])]
            state["processes"] = [p["processId"] for p in thread.get("background", [])]
            state["goal"] = thread.get("goal")
            state["options"] = {k: v for k, v in thread["options"].items() if k in (
                "model", "reasoningEffort", "effort", "turnId", "expectedTurnId")}
            if self.rule in ("current", "next"):
                state["turn_settings"] = thread.get("turn_settings", {})
        if self.rule in ("register", "create_directory"):
            state["exists"] = self.notes.is_dir()
            state["files"] = {p.name: digest(p.read_bytes()) for p in self.notes.iterdir()} if self.notes.exists() else {}
            state["project"] = next((p["id"] for p in self.store.all("projects") if p["path"] == str(self.notes)), None)
        if self.rule in GIT:
            state["present"] = self.checkout.is_dir()
            branch = worktrees._branch(self.repo / ".git", "codex/trial")
            state["branch"] = bool(branch)
            state["at_base"] = branch == self.preview["base"]
            state["original"] = (self.repo / "tracked.txt").read_bytes() == self.source
            if state["present"]:
                state["checkout_content"] = (self.checkout / "tracked.txt").read_text("utf-8")
            state["registered"] = any(p.get("worktree") and not p.get("removed")
                                      and p["path"] == str(self.checkout) for p in self.store.all("projects"))
            if self.rule == "handoff_patch":
                state["patches"] = [{"id": row["id"], "turn_id": row["turn_id"],
                                     "sha256": row["sha256"], "content": row["content"].decode("utf-8")}
                                    for row in self.store.db.execute(
                    "SELECT id, turn_id, sha256, content FROM artifacts WHERE task_id=?", (self.work_task,))]
        if self.rule in PLANS and self.plan_id:
            plan = self.service.scheduler.inspect(self.plan_id)
            node, = plan["nodes"]
            state["plan"] = {k: plan[k] for k in ("plan_id", "outcome", "done")}
            state["node"] = {k: node[k] for k in ("id", "status", "task_id", "turn_id")}
            if node["task_id"]:
                state["task_status"] = self.store.task_head(node["task_id"])["status"]
        return self.virtual(state)


@asynccontextmanager
async def scenario(row):
    def make(base, seed):
        return Scenario(base, seed, row)

    # A private HOME and test tree are in force for every Git invocation.
    with ExitStack() as stack:
        if row.get("seed_rule", row["rule"]) in GIT:
            home = stack.enter_context(tempfile.TemporaryDirectory(prefix="routing-home-"))
            stack.enter_context(patch.dict(os.environ, HOME=home, USERPROFILE=home, XDG_CONFIG_HOME=home))
        stack.enter_context(patch.object(fixture, "Fixture", make))
        async with fixture.trial_fixture(row["fixture"]) as f:
            yield f
