"""Per-trial SQLite, workspace and stdio fake. No broker socket is opened."""

import asyncio
import hashlib
import json
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import children, mcp, tools, worktrees
from codex_local_mcp.config import Config
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from tests.helpers import ControlledService, install_fake_codex

from .protocol import ARMS, DELEGATION, VERSION, compact

WORKDIR = "/fixture/parser"
FIXTURE_TIME = 1764028800.0
REQUESTS = {"RT-09": ("RQ1", "parent"), "RT-11": ("RF1", "file_approval"),
            **dict.fromkeys(("RT-10", "RT-21", "RT-22", "RT-23"), ("RA1", "approval"))}
CHILDREN = {f"native-C{i}": i != 1 for i in range(1, 52)}
PLAN_ID = "a" * 64
HEAD = "b" * 40


class ArmAdapter(mcp.MCP):
    """Expose the selected study surface through the actual MCP request path."""

    def __init__(self, config, arm):
        super().__init__(config, "core" if arm.name in ("C", "candidate-core") else "full")
        self.arm = arm

    async def handle(self, message):
        if message.get("method") in ("tools/list", "initialize"):
            with (patch.object(mcp, "catalog_for", return_value=self.arm.tools),
                  patch.object(mcp, "instructions_for", return_value=self.arm.instructions)):
                return await super().handle(message)
        return await super().handle(message)

    async def result(self, request_id, value):
        # Keep historical receipts and native text intact. Only this typed
        # recovery instruction uses the experimental selector.
        if self.arm.name == "D" and value.get("isError"):
            body = value.get("structuredContent", {})
            error = body.get("error", {})
            if error.get("recovery_action") == "delegate_to_parent":
                next_steps = [f'Use {DELEGATION.public} with mode="{DELEGATION.mode}" on its parent']
                projected = {**body, "error": {**error, "next_steps": next_steps}}
                value = {**value, **tools.tool_result(projected), "isError": True}
        return await super().result(request_id, value)

    async def call_tool(self, request_id, params):
        name, arguments = params.get("name"), params.get("arguments", {})
        arm = self.arm
        if isinstance(arguments, dict) and arm.name in ARMS:
            try:
                if ((name == "codex_list" and "cursor" in arguments)
                        or (name == "codex_events" and "tasks_cursor" in arguments)):
                    raise BridgeError("Unknown scan cursor on frozen surface", code="invalid_arguments")
                if arm.name == "A" and name == "codex_review_request" and "mode" in arguments:
                    raise BridgeError("Unknown review mode field on frozen surface", code="invalid_arguments")
                if arm.name == "D":
                    if name == DELEGATION.broker:
                        raise BridgeError("Unknown tool", code="invalid_arguments")
                    if name == DELEGATION.public:
                        descriptor = next(t for t in arm.tools if t["name"] == name)
                        tools.validate(arguments, descriptor["inputSchema"])
                        if arguments.get("mode") == DELEGATION.mode:
                            params = {**params, "name": DELEGATION.broker,
                                      "arguments": {k: v for k, v in arguments.items() if k != "mode"}}
            except BridgeError as exc:
                return await self.error(request_id, -32602, str(exc), tools.error_envelope(exc))
        return await super().call_tool(request_id, params)


class Fixture:
    def __init__(self, base, case):
        self.project = base / "parser"
        self.project.mkdir()
        (self.project / "parser.py").write_text("def parse(text):\n    return text.split()\n", encoding="utf-8")
        self.state = base / "state"
        self.config = Config(None, self.state, str(install_fake_codex(base / "bin")), worktrees=case == "RT-28",
                             sandbox_process_check=False, codex_home=str(base / "codex-home"))
        self.store = Store(self.state)
        self.store.resources.clock = lambda: 1000.0
        self.store.resources.connection = "fixture-connection"
        self.service = ControlledService(self.config, self.store)
        self.project_id = self.service.register_project(self.project)["id"]
        self.threads = {}
        self.loaded = set()
        self.broker_calls = 0
        self.forms = []
        self.native = []
        self.plan_id = None
        self.schema_valid = False
        self.path_aliases = {str(self.project): WORKDIR, self.project_id: "fixture-project", str(base): "/fixture"}
        for access in ("read", "write"):
            self.path_aliases[self.service.backend.profile(access)] = "local_mcp_" + access + "_fixture"

    def task(self, name, status, turn=None, *, parent=None, direct=True, drive=None, loaded=True):
        tid = "native-" + name
        active = status == "running"
        native_status = "inProgress" if active else "completed"
        item = {"id": "item-" + str(turn), "type": "agentMessage", "text": "Parser fixture " + str(turn)}
        turns = [{"id": turn, "status": native_status, "items": [item]}] if turn else []
        thread = {"id": tid, "options": {"cwd": str(self.project), "permissions": self.service.backend.profile("write"),
                  "runtimeWorkspaceRoots": [str(self.project)], "approvalPolicy": "on-request",
                  "approvalsReviewer": "user", "model": "test-model"},
                  "turns": turns, "direct": direct, "fixture_loaded": loaded}
        if active:
            thread.update(fixture_stale_in_progress=True, fixture_drive_on_read=drive or "hold")
        if parent:
            thread.update(parent_id="native-" + parent, session_id="native-" + parent)
        self.threads[tid] = thread
        task = {"id": name, "thread_id": tid, "project_id": self.project_id, "project": str(self.project),
                "status": "idle", "model": "test-model", "effort": "medium", "access": "write", "turn_id": None,
                "session_id": thread.get("session_id", tid), "approval_mode": "ask",
                "can_accept_direct_input": direct if loaded else True, "created_at": FIXTURE_TIME - 86400, "updated_at": FIXTURE_TIME}
        if parent:
            task.update(parent_task_id=parent, root_task_id=parent, native_child=True)
        self.service.lifecycle.create(task)
        if turn:
            self.service.lifecycle.begin(name, turn)
            if not active and status != "needs_resume":
                self.service.lifecycle.complete(name, turn, "completed", None, native=turns[-1])
        if status == "needs_resume":
            self.service.lifecycle.gap(name, "broker_restart", disconnected=True)
            self.store.claim(name, "uncertain", "uncertain", {"reason": "broker_restart"})
        if loaded:
            self.loaded.add(name)
        return thread

    async def seed(self, case):
        if case in ("RT-03", "RT-04", "RT-06", "RT-07", "RT-12", *REQUESTS):
            request, drive = REQUESTS.get(case, (None, "hold"))
            thread = self.task("T1", "running", "U1", drive=drive)
            if request == "RQ1":
                thread["fixture_question"] = "Which database should I use?"
            if request == "RF1":
                thread["fixture_patch"] = "+ café parser\n" * 21000
            if case == "RT-03":
                for name in ("C1", "C2"):
                    self.task(name, "idle", parent="T1")
        elif case in ("RT-02", "RT-05", "RT-14", "RT-17", "RT-18", "RT-19", "RT-20", "RT-24", "RT-29"):
            self.task("T1", "completed", "U0")
            if case == "RT-29":
                # A restart left a durable receipt but no acknowledged turn.
                self.store.db.execute("INSERT INTO operations VALUES ('lost-send','fixture','uncertain',NULL,'T1')")
            if case == "RT-02":
                self.task("T2", "completed", "U2")
            if case == "RT-14":
                thread = self.threads["native-T1"]
                thread["turns"].append({"id": "U1", "status": "completed", "items": []})
                self.service.lifecycle.begin("T1", "U1")
                self.service.lifecycle.complete("T1", "U1", "completed", None)
        elif case in ("RT-08", "RT-15"):
            self.task("P1", "running" if case == "RT-08" else "completed", "U2")
            children = CHILDREN if case == "RT-15" else {"native-C1": False}
            for tid, direct in children.items():
                # C1 needs a fresh native observation to replace stale local capability data.
                self.task(tid.removeprefix("native-"), "idle", parent="P1", direct=direct,
                          loaded=case == "RT-08" or direct)
        elif case == "RT-13":
            self.task("T1", "needs_resume", "U1", loaded=False)
        elif case in ("RT-25", "RT-26"):
            self.threads["native-root"] = {"id": "native-root", "options": {
                                           "cwd": str(self.project), "runtimeWorkspaceRoots": [str(self.project)]},
                                           "name": "Parser investigation", "turns": []}
        elif case == "RT-28":
            (self.project / "metadata").mkdir()

        (self.state / "fake-history.json").write_text(json.dumps(self.threads), encoding="utf-8")
        if self.threads:
            # Intake allocates opaque request IDs. Bind the protocol identity at that
            # one allocation site, while the real fake-native request is outstanding.
            request = REQUESTS.get(case, (None,))[0]
            if request:
                with patch("codex_local_mcp.approvals.uuid", SimpleNamespace(uuid4=lambda: request)):
                    await self.start_native()
                    async with self.service.changed:
                        await asyncio.wait_for(self.service.changed.wait_for(lambda: self.store.request_count() == 1), 15)
                if request in ("RA1", "RF1"):
                    # Verified commands and patch proposals bind their physical
                    # cwd. Virtualize only the displayed digest across trials.
                    req = self.store.get("requests", request)
                    params = req["params"]
                    if request == "RA1":
                        canonical = [req["generation"], req["method"], params]
                    else:
                        canonical = {"generation": req["generation"], "thread_id": params["threadId"],
                            "turn_id": params["turnId"], "item_id": params["itemId"], "cwd": str(self.project),
                            "changes": params["proposedChanges"]}
                    digest = hashlib.sha256(compact(self.virtual(canonical))).hexdigest()
                    self.path_aliases[req["proposal_hash"]] = digest
            else:
                await self.start_native()
        if case == "RT-27":
            # Run the seed node to a native terminal result before observing
            # the policy. The list/inspect trial must start no further work.
            scheduler = self.service.scheduler
            plan = scheduler.submit({"version": 1, "name": "Parser", "nodes": [
                {"id": "check", "action": "start", "target": {"project_id": self.project_id}, "prompt": "Inspect parser"}]})
            self.plan_id = plan["plan_id"]
            async with self.service.changed:
                await asyncio.wait_for(self.service.changed.wait_for(lambda: scheduler.record(self.plan_id)["done"]), 15)
            await asyncio.wait_for(scheduler.idle(), 15)
            node, = scheduler.inspect(self.plan_id)["nodes"]
            self.path_aliases.update({self.plan_id: PLAN_ID, node["task_id"]: "T1", node["turn_id"]: "U1",
                                      node["result_ref"]["result_id"]: "fixture-result"})
        if case == "RT-04":
            with self.store.transaction():
                while self.store.highwater() < 44:
                    self.store.event("T1", "fixture/progress", {"step": self.store.highwater() + 1})
        # Format virtual paths before review pages are split and hashed.
        public_request = self.service.public_request
        self.service.public_request = lambda req: self.virtual(public_request(req))
        self.record_native()
        self.start_claim_log()

    async def start_native(self):
        # Verify loaded owners, parents first. The read checkpoints below
        # release seeded requests only after the corresponding grants exist.
        backend = self.service.backend
        await self.service.ensure_backend()
        loaded = await backend.call("thread/loaded/list", {"limit": 100})
        if set(loaded["data"]) != {"native-" + name for name in self.loaded} or loaded.get("nextCursor"):
            raise AssertionError("Native fixture load state disagrees with the seeded tasks")
        for thread_id, thread in self.threads.items():
            name = thread_id.removeprefix("native-")
            if name not in self.loaded:
                continue
            task = self.service.task(name)
            snapshot = self.service.trust.snapshot()
            result = await backend.call("thread/resume", {**thread["options"], "threadId": thread_id,
                                                          "excludeTurns": True})
            fields = self.service.verify_thread(task, result, snapshot)
            verified = self.service.lifecycle.metadata(name, fields)
            self.service.trust.grant(verified)
        for thread_id, thread in self.threads.items():
            if thread.get("fixture_drive_on_read"):
                await backend.call("thread/read", {"threadId": thread_id, "includeTurns": False})
        # Wait for earlier native events before recording policy effects.
        async with asyncio.timeout(15):
            while self.service.backend.events.qsize() or self.service.backend._event_in_flight:
                await asyncio.sleep(0)

    def virtual(self, value):
        aliases = self.path_aliases.copy()
        for local, public in self.path_aliases.items():
            # Request previews retain Unicode. Other JSON strings can contain ASCII escapes.
            for ensure_ascii in (False, True):
                escaped = json.dumps(local, ensure_ascii=ensure_ascii)[1:-1]
                aliases[escaped] = json.dumps(public, ensure_ascii=ensure_ascii)[1:-1]
        longest_first = sorted(aliases, key=len, reverse=True)

        def replace(item):
            if isinstance(item, dict):
                return {k: replace(v) for k, v in item.items()}
            if isinstance(item, list):
                return [replace(v) for v in item]
            if isinstance(item, str):
                for local in longest_first:
                    item = item.replace(local, aliases[local])
            return item

        return replace(value)

    def project_selectors(self, args):
        out = dict(args)
        for key in ("workdir", "path", "repo"):
            if key in args:
                if args[key] != WORKDIR:
                    raise BridgeError(f"Only {WORKDIR} is available in the evaluation fixture", code="invalid_arguments")
                out[key] = str(self.project)
        if out.get("project_id") == "fixture-project":
            out["project_id"] = self.project_id
        return out

    def bind(self, name, args):
        if name == "codex_plans" and self.plan_id and args.get("plan_id") == PLAN_ID:
            return {**args, "plan_id": self.plan_id}
        if name != "codex_plans" or not isinstance(args.get("spec", {}).get("nodes"), list):
            return self.project_selectors(args)
        # Plan targets can start tasks too. Bind selectors, never free-form
        # response content, delegation contracts or a caller's JSON Schema.
        nodes = []
        for node in args["spec"]["nodes"]:
            if isinstance(node, dict) and isinstance(node.get("target"), dict):
                node = {**node, "target": self.project_selectors(node["target"])}
            nodes.append(node)
        return {**args, "spec": {**args["spec"], "nodes": nodes}}

    async def worktree_plan(self, args):
        """Exercise managed planning, with a private read-only Git double."""
        common = self.project / "metadata"

        def repository(repo):
            if Path(repo) != self.project:
                raise worktrees.WorktreeError("not_git", "Unknown synthetic repository")
            return self.project, common, [], {"git_dir": common, "work_tree": self.project}

        def git(argv, cwd, **kwargs):
            if not kwargs.get("write") and Path(cwd) in (self.project, common):
                if argv[0] == "rev-parse":
                    return (HEAD.encode(), 0) if argv[-1] == "HEAD^{commit}" else (b"", 128)
                if argv[0] in ("check-ref-format", "ls-tree"):
                    return b"", 0
            raise worktrees.WorktreeError("git_failed", "Synthetic repository supports only planning")

        with patch.object(worktrees, "_repository", repository), patch.object(worktrees, "_git", git):
            result = await tools.dispatch(self.service, "codex_worktrees", args)
        if result["ok"]:
            # The receipt hashes physical paths and filesystem identities.
            self.path_aliases[result["plan_id"]] = PLAN_ID
            for key in ("common_identity", "repo_git_identity"):
                result[key] = {"device": 1, "inode": 1}
        return result

    def record_native(self):
        backend = self.service.backend
        call, respond = backend.call, backend.respond

        async def recorded_call(method, params, **kwargs):
            record = {"method": method, "params": params, "ack": False}
            self.native.append(record)
            result = await call(method, params, **kwargs)
            record["ack"] = True
            if method in ("thread/start", "thread/fork"):
                record["thread"] = result["thread"]["id"]
            if isinstance(result.get("turn"), dict):
                record["turn"] = result["turn"].get("rootTurnId") or result["turn"].get("id")
            return result

        async def recorded_response(request_id, result=None, error=None, **kwargs):
            await respond(request_id, result, error, **kwargs)
            request = next((r for r in self.store.all("requests") if r["rpc_id"] == request_id), {})
            self.native.append({"method": "response", "ack": True, "task": request.get("task_id"),
                                "request": request.get("id"), "kind": request.get("kind"), "result": result})
        backend.call, backend.respond = recorded_call, recorded_response

    def start_claim_log(self):
        # TEMP triggers observe committed intermediate transitions, including A -> B -> A.
        self.store.db.executescript("""
            CREATE TEMP TABLE trial_claims (task TEXT, kind TEXT, old_state TEXT, state TEXT);
            CREATE TEMP TRIGGER trial_claim_insert AFTER INSERT ON workspace_claims
            WHEN NEW.state != 'inactive' BEGIN
              INSERT INTO trial_claims VALUES (NEW.task_id, NEW.kind, 'inactive', NEW.state);
            END;
            CREATE TEMP TRIGGER trial_claim_update AFTER UPDATE ON workspace_claims
            WHEN OLD.state != NEW.state OR
                 (NEW.state != 'inactive' AND (OLD.data != NEW.data OR OLD.family_id != NEW.family_id OR OLD.project != NEW.project))
            BEGIN
              INSERT INTO trial_claims VALUES (NEW.task_id, NEW.kind, OLD.state, NEW.state);
            END;
        """)

    async def released_subagents(self, task_id, cursor=None, limit=50, refresh=True, archived=False, offset=0):
        """Keep the two independent pages measured by the frozen RT-15 arms.

        Only this archived protocol presents local snapshots during discovery.
        Native RPCs, verified adoption, task reads and their observed effects
        still run against the trial broker and its real SQLite store.
        """
        parent = self.service.task(task_id)
        native = None
        if refresh:
            await self.service.ensure_backend()
            native = await children.discover(self.service, parent, cursor, limit, archived)
        heads = [t for _, t in self.store.records("tasks", family_id=task_id, exclude_id=task_id,
                 archived=archived, sort_ids=True, offset=offset, limit=limit + 1, light=True)]
        records = [self.service.get(t["id"]) for t in heads[:limit]]
        while len(records) > 1 and tools.result_size({"subagents": records}) > children.PAGE_BUDGET:
            records.pop()
        after = offset + len(records) if len(records) < len(heads) else None
        steps = []
        if refresh or after is not None:
            args = {"task_id": task_id, "limit": limit, "archived": archived}
            if native is not None:
                args.update(refresh=True, cursor=native, offset=offset)
            else:
                args.update(refresh=False, offset=0 if refresh else after)
            steps.append({"tool": "codex_subagents", "arguments": args})
        return {"subagents": records, "next_offset": after, "nextCursor": native, "next_steps": steps,
                "note": "With refresh=true, subagents is a local snapshot of verified descendants and can repeat children across discovery pages. Parent events include child requests."}

    async def execute(self, arm, name, arguments):
        host = ArmAdapter(self.config, arm)
        host.version, host.ready, host.capabilities = VERSION, True, {"elicitation": {"form": {}}}
        self.schema_valid = False
        frames = []

        async def write(message):
            if message.get("method") == "elicitation/create":
                self.forms.append(arguments.get("pending_request_id", arguments.get("request_id")))
                host.pending_ui[message["id"]].set_result({"result": {"action": "cancel"}})
            else:
                frames.append(message)

        async def connected(config):
            self.broker_calls += 1
            self.schema_valid = True

        async def exchange(config, method, *, name, args):
            assert method == "tool"
            bound = self.bind(name, args)
            if name == "codex_worktrees":
                if args.get("action") != "plan" or not self.config.worktrees:
                    raise BridgeError("Only the synthetic worktree plan is available", code="invalid_arguments")
                return await self.worktree_plan(bound)
            if name == "codex_plans" and args.get("action") in ("submit", "cancel"):
                raise BridgeError("The evaluation plan is read-only", code="invalid_arguments")
            if arm.name in ARMS and name == "codex_subagents":
                with patch.object(self.service, "subagents", self.released_subagents):
                    return await tools.dispatch(self.service, name, bound)
            result = await tools.dispatch(self.service, name, bound)
            if arm.name in ARMS and name in ("codex_list", "codex_events"):
                result.pop("next_cursor" if name == "codex_list" else "tasks_next_cursor", None)
            return result

        host.write = write
        params = {"name": name, "arguments": arguments}
        with patch.object(mcp, "ensure_broker", connected), patch.object(mcp, "rpc", exchange):
            await host.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params})
        frame, = frames
        if "error" in frame:
            return {"ok": False, "rpc_error": frame["error"]}
        return self.virtual(frame["result"]["structuredContent"])

    async def settle(self, start):
        # Ordinary fake turns finish on a notification. Observe that barrier so
        # a duplicate start or interrupt poll never depends on machine speed.
        for rec in self.native[start:]:
            if not rec["ack"]:
                continue
            method = rec["method"]
            if method == "response":
                tid = rec["task"]
            elif method in ("turn/interrupt", "review/start"):
                if rec["params"].get("target", {}).get("instructions") == "hold":
                    continue
                tid = self.service.task_for_thread(rec["params"]["threadId"])["id"]
            elif method == "turn/start":
                p = rec["params"]
                prompt = p["input"][0]["text"]
                if prompt in ("hold", "hold_command", "hold_command_background", "parent", "approval", "question",
                              "file_approval", "permission", "supervision", "native_children", "native_grandchildren"):
                    continue
                tid = self.service.task_for_thread(p["threadId"])["id"]
            else:
                continue
            if tid:
                async with self.service.changed:
                    await asyncio.wait_for(self.service.changed.wait_for(lambda:
                        self.store.task_head(tid)["status"] in ("completed", "interrupted", "failed", "needs_resume")), 15)


@asynccontextmanager
async def trial_fixture(case):
    # Persist identical fixture times. Deadlines, process waits and measured
    # latency use monotonic clocks and still reflect real elapsed time.
    with tempfile.TemporaryDirectory(prefix="cmcp-routing-") as temp, patch.object(time, "time", lambda: FIXTURE_TIME):
        fixture = Fixture(Path(temp).resolve(), case)
        try:
            await fixture.seed(case)
            yield fixture
        finally:
            try:
                await fixture.service.close()
            finally:
                fixture.store.close()
