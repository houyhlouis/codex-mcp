"""Run the generated examples against SQLite, Git and the offline app-server."""

import asyncio
import base64
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

from codex_local_mcp import worktrees as git
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS, NATIVE_OBSERVATIONS
from codex_local_mcp.operation_contracts import OPERATIONS
from codex_local_mcp.protocol_tasks import ProtocolTasks
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, dispatch, validate
from tests.helpers import ControlledService, read_fake_history, thread_wakeups
from tests.native_wire import RecordingAppServer, wait_for
from tests.test_managed_worktrees import isolated_git
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_result
from tests.test_service import ServiceHarness


class ContractWorkflowsTest(ServiceHarness):
    def new_service(self):
        return ControlledService(replace(self.cfg, worktrees=True), self.store, backend_factory=RecordingAppServer)

    def _tearDownAsyncioRunner(self):
        loop = getattr(self, "worktree_loop", None)
        if loop is not None and not loop.is_closed():
            with thread_wakeups(loop):
                return super()._tearDownAsyncioRunner()
        return super()._tearDownAsyncioRunner()

    async def exchange(self, config, method, *, name, args):
        # Replace only broker transport. Forms go through the actual task manager.
        if method == "mcp_tasks":
            return await self.manager.handle(name, args)
        self.assertEqual(method, "tool")
        return await dispatch(self.service, name, args)

    def outbound(self, start):
        return [f["message"] for f in self.service.backend.frames[start:] if f["direction"] == "outbound"]

    def native(self, method):
        calls = [m["params"] for m in self.outbound(self.first) if m.get("method") == method]
        self.assertEqual(len(calls), 1, method)
        return calls[0]

    async def replay(self, op, args, receipt):
        """Read the receipt through each compatible frontend without re-executing."""
        alias = dict(args)
        alias["request_id"] = alias.pop("operation_id")
        changes, position = self.store.db.total_changes, len(self.service.backend.frames)
        for profile in op.profiles:
            for version in MCP_VERSIONS:
                with self.subTest(key=alias["request_id"], profile=profile, version=version):
                    params = {"name": op.name, "arguments": alias}
                    frame, _, _ = await call(version, params, profile=profile, exchange=self.exchange)
                    result = frame["result"]
                    self.assertFalse(result["isError"])
                    self.assertEqual(json.loads(result["content"][0]["text"]), receipt)
                    if version >= "2025-06-18":
                        self.assertEqual(result["structuredContent"], receipt)
                    else:
                        self.assertNotIn("structuredContent", result)
                    self.assertEqual(self.store.db.total_changes, changes)
                    self.assertEqual(self.outbound(position), [])

    async def example(self, tool, selector=None, **bindings):
        name = "codex_" + tool
        op = OPERATIONS[name]
        choice = op.choices[selector]
        # Supply fixture identities only where the example already used a field.
        self.assertLessEqual(bindings.keys(), choice.example.keys())
        args = {**deepcopy(choice.example), **bindings}
        self.assertEqual(op.select(args), selector)
        schema = BY_NAME[name]["inputSchema"]
        validate(args, schema)
        if Draft202012Validator:
            Draft202012Validator(schema).validate(args)
        self.first = len(self.service.backend.frames)
        params = {"name": name, "arguments": args}
        caps = {"elicitation": {"form": {}}}
        frame, _, _ = await call(MCP_MODERN_VERSION, params, caps=caps, exchange=self.exchange)
        self.assertNotIn("error", frame, frame)
        reply = frame["result"]
        if tool == "review_request" and selector == "prompt":
            self.assertEqual(reply["resultType"], "input_required")
            (key, request), = reply["inputRequests"].items()
            self.assertEqual(request["method"], "elicitation/create")
            self.assertEqual(self.outbound(self.first), [])
            # Simulate explicit human denial. Merely opening the prompt sends nothing.
            answer = {"action": "accept", "content": {"decision": "decline"}}
            params.update(requestState=reply["requestState"], inputResponses={key: answer})
            frame, _, _ = await call(MCP_MODERN_VERSION, params, caps=caps, exchange=self.exchange)
            reply = frame["result"]
        self.assertEqual(reply["resultType"], "complete")
        value = reply["structuredContent"]
        self.assertEqual(value, json.loads(reply["content"][0]["text"]))
        check_result(name, value)
        self.assertFalse(reply["isError"], (name, selector, value))
        self.assertTrue(value["ok"])
        if choice.passive:
            for message in self.outbound(self.first):
                self.assertIn(message.get("method"), NATIVE_OBSERVATIONS, name)
        if choice.keyed:
            self.assertEqual(value["operation_id"], args["operation_id"])
            self.assertEqual(value["request_id_kind"], "operation")
            await self.replay(op, args, value)
        if "pending_request_id" in args:
            self.assertEqual(value["pending_request_id"], args["pending_request_id"])
            self.assertEqual(value["request_id_kind"], "pending_request")
            self.assertNotIn("operation_id", value)
        if tool in ("worktrees", "plans", "events", "get", "list", "subagents"):
            self.assertEqual(value[op.field], selector)
        self.seen.add((name, selector))
        return value

    async def test_every_choice_in_offline_workflows(self):
        self.seen = set()
        self.manager = ProtocolTasks(self.service)
        self.worktree_loop = asyncio.get_running_loop()
        self.enterContext(thread_wakeups())
        self.enterContext(isolated_git(self.base))
        repository = self.root / "repository"
        created = await self.example("projects", "create", path=str(repository))
        self.assertTrue(repository.is_dir())
        self.assertEqual(created["path"], str(repository))
        other = self.root / "other"
        other.mkdir()
        selected = await self.example("projects", "select", path=str(other))
        listing = await self.example("projects", "list")
        self.assertCountEqual([p["id"] for p in listing["projects"]], [created["id"], selected["id"]])
        commit = await self.worktree(created)
        task = await self.example("start", project_id=created["id"], operation_id="source")
        self.assertEqual(self.native("thread/start")["cwd"], created["path"])
        self.assertEqual(self.native("turn/start")["threadId"], task["thread_id"])
        await self.until(task["id"], ("completed",))
        await self.discovery(task)
        await self.import_session(task)
        await self.controls(task)
        await self.queue_and_goals(task)
        await self.review_and_preserve(task, commit)
        await self.inbox_and_children(task)
        await self.plan(selected)
        self.assertEqual(self.seen, {(name, key) for name, op in OPERATIONS.items() for key in op.choices})
        self.assertTrue(self.store.check_projections()["consistent"])

    async def worktree(self, project):
        repo = Path(project["path"])
        (repo / "parser.txt").write_bytes(b"original\n")
        for command in (["init", "--initial-branch=main"], ["config", "user.name", "Offline"],
                        ["config", "user.email", "offline@example.invalid"], ["add", "parser.txt"],
                        ["commit", "-m", "fixture"]):
            await asyncio.to_thread(git._git, command, repo, write=True)
        plan = await self.example("worktrees", "plan", project_id=project["id"])
        path = Path(plan["path"])
        self.assertFalse(path.exists())
        created = await self.example("worktrees", "create", project_id=project["id"], plan_id=plan["plan_id"])
        self.assertEqual(created["path"], str(path))
        linked = created["project_id"]
        self.assertNotEqual(linked, project["id"])
        task = await self.example("start", project_id=linked)
        tid = task["id"]
        await self.until(tid, ("completed",))
        await self.service.reconcile_claims(tid)
        state = await self.example("worktrees", "inspect", project_id=linked)
        self.assertEqual([t["id"] for t in state["tasks"]], [tid])
        self.assertEqual(state["shared_resources"][0]["task_access"], "not_granted")
        tracked = path / "parser.txt"
        original = tracked.read_bytes()
        tracked.write_bytes(b"parser changed\n")
        handoff = await self.example("worktrees", "handoff", task_id=tid)
        tracked.write_bytes(original)
        removed = await self.example("worktrees", "cleanup", project_id=linked)
        self.assertTrue(removed["removed"])
        self.assertFalse(path.exists())
        page = await self.example("get", "artifact", task_id=tid, artifact_id=handoff["artifact_id"])
        self.assertEqual(page["artifact"]["turn_id"], task["turn_id"])
        self.assertIn(b"+parser changed", base64.b64decode(page["artifact"]["data"]))
        return plan["base"]

    async def discovery(self, task):
        tid, thread, turn = task["id"], task["thread_id"], task["turn_id"]
        status = await self.example("status")
        self.assertEqual(status["backend"], "app-server/stdio")
        self.assertNotIn("not-exposed", json.dumps(status))
        models = await self.example("models")
        self.assertIn(task["model"], [m["model"] for m in models["data"]])
        self.assertIn("ask", (await self.example("capabilities", task_id=tid))["approval_modes"])
        scope, = (await self.example("skills", task_id=tid))["data"]
        self.assertEqual((scope["cwd"], scope["skills"][0]["name"]), (task["project"], "fixture-skill"))
        self.assertEqual((await self.example("usage"))["rateLimits"]["primary"]["usedPercent"], 10)
        for view in ("default", "compact"):
            tasks = (await self.example("list", view))["tasks"]
            self.assertIn(tid, [row["id"] for row in tasks])
            snapshot = await self.example("get", view, task_id=tid)
            self.assertEqual((snapshot["thread_id"], snapshot["turn_id"], snapshot["status"]),
                             (thread, turn, "completed"))
            self.assertEqual("summary" in snapshot, view == "default")
            # Both pages start at the beginning of this new journal.
            page = await self.example("events", view, **({"after": 0} if view == "default" else {}))
            self.assertTrue(any(e["task_id"] == tid for e in page["events"]))
        outcome, = (await self.example("events", "outcome", task_ids=[tid]))["outcomes"]
        result = (await self.example("get", "result", task_id=tid))["result"]
        self.assertEqual((outcome["id"], outcome["turn_id"]), (tid, turn))
        self.assertEqual(outcome["result_ref"]["captured_result_id"], result["result_id"])
        self.assertEqual((result["task_id"], result["turn_id"]), (tid, turn))
        diff = await self.example("diff", task_id=tid)
        self.assertEqual((diff["diff_turn_id"], diff["diff"]), (turn, "+ example"))
        resumed = await self.example("resume", task_id=tid)
        self.assertEqual((resumed["id"], resumed["thread_id"], resumed["turn_id"]), (tid, thread, turn))
        report = (await self.example("get", "reconciliation", task_id=tid))["reconciliation"]
        self.assertEqual(report["report_revision"], resumed["reconciliation"]["report_revision"])
        self.assertGreater(report["report_revision"], 0)
        self.assertFalse(report["replay_permitted"])

    async def import_session(self, task):
        # Make one unowned thread in this project. The earlier checkout's
        # native thread must never leak into this scoped history.
        options = await self.service.thread_options(task)
        external = (await self.service.backend.call("thread/start", options))["thread"]["id"]
        listed = await self.example("sessions", "list", project_id=task["project_id"])
        self.assertCountEqual([s["id"] for s in listed["sessions"]], [task["thread_id"], external])
        self.assertIsNone(self.service.task_for_thread(external))
        imported = await self.example("sessions", "import", project_id=task["project_id"], thread_id=external)
        self.assertFalse(imported["already_registered"])
        self.assertEqual(self.native("thread/resume")["threadId"], external)
        self.assertEqual(self.service.task_for_thread(external)["id"], imported["id"])
        self.assertEqual(imported["project_id"], task["project_id"])

    async def controls(self, task):
        tid = task["id"]
        settings = await self.example("settings", "get", task_id=tid)
        self.assertEqual(settings["access"], "write")
        changed = await self.example("settings", "next", task_id=tid)
        self.assertEqual(changed["access"], "read")
        self.assertEqual(self.native("thread/settings/update")["permissions"], self.service.backend.profile("read"))
        for action in ("terminate", "clean"):
            # Give each terminal control a real target in the fake server.
            held = await self.example("send", "follow_up", task_id=tid, prompt="hold_command_background",
                                      operation_id="send-" + action)
            turn = held["turn_id"]
            self.assertNotEqual(turn, task["turn_id"])
            if action == "terminate":
                active = await self.example("settings", "current", task_id=tid, expected_turn_id=turn)
                self.assertEqual(self.native("turn/settings/update")["turnId"], turn)
                self.assertEqual((active["model"], active["active_settings"]["model"]), ("test-model", "small"))
                permissions = (await self.example("get", "permissions", task_id=tid))["permission_view"]
                self.assertEqual(permissions["configured_boundary"]["write_roots"], [])
                self.assertTrue(permissions["effective"]["verified"])
                steered = await self.example("send", "steer", task_id=tid, expected_turn_id=turn)
                self.assertEqual(self.native("turn/steer")["expectedTurnId"], turn)
                self.assertEqual(steered["turn_id"], turn)
            process, = (await self.example("terminals", "list", task_id=tid))["data"]
            target = {"process_id": process["processId"]} if action == "terminate" else {}
            result = await self.example("terminals", action, task_id=tid, **target)
            params = self.native("thread/backgroundTerminals/" + action)
            self.assertEqual(params["threadId"], task["thread_id"])
            if action == "terminate":
                self.assertEqual(params["processId"], process["processId"])
                self.assertTrue(result["terminated"])
            self.assertEqual(read_fake_history(self.state)[task["thread_id"]]["background"], [])
            await self.example("interrupt", task_id=tid, expected_turn_id=turn, operation_id="interrupt-" + action)
            self.assertEqual(self.native("turn/interrupt")["turnId"], turn)
            stopped = await self.until(tid, ("interrupted",))
            self.assertEqual(stopped["turn_id"], turn)

    async def queue_and_goals(self, task):
        tid = task["id"]
        for action in ("set", "clear"):
            values = OPERATIONS["codex_goal"].choices[action].example
            with self.assertRaises(BridgeError) as error:
                await dispatch(self.service, "codex_goal", {**values, "task_id": tid, "user_requested": False})
            self.assertEqual(error.exception.code, "user_request_required")
            result = await self.example("goal", action, task_id=tid)
            self.assertEqual(self.native("thread/goal/" + action)["origin"], "user")
            observed = (await self.example("goal", "get", task_id=tid))["goal"]
            if action == "set":
                self.assertEqual(observed, result["goal"])
                self.assertEqual(observed["objective"], values["objective"])
            else:
                self.assertTrue(result["cleared"])
                self.assertIsNone(observed)
        added = await self.example("queue", "add", task_id=tid)
        first = added["queuedSubmission"]["id"]
        self.assertEqual(added["queuedSubmission"]["clientUserMessageId"], added["operation_id"])
        extra = await self.example("queue", "add", task_id=tid, operation_id="second", prompt="Replace this")
        second = extra["queuedSubmission"]["id"]
        updated = await self.example("queue", "update", task_id=tid, queued_id=second)
        self.assertEqual(updated["queuedSubmission"]["id"], second)
        await self.example("queue", "reorder", task_id=tid, ordered_ids=[second, first])
        rows = (await self.example("queue", "list", task_id=tid))["data"]
        self.assertEqual([row["id"] for row in rows], [second, first])
        self.assertEqual(rows[0]["input"][0]["text"], "Inspect parser")
        self.assertTrue((await self.example("queue", "delete", task_id=tid, queued_id=first))["deleted"])
        started = await self.example("queue", "start", task_id=tid)
        done = await self.until(tid, ("completed",))
        self.assertEqual((done["turn_id"], done["summary"]), (started["turn_id"], "Fixture summary: Inspect parser"))
        self.assertEqual((await self.example("queue", "list", task_id=tid))["data"], [])

    async def review_and_preserve(self, task, commit):
        tid, thread = task["id"], task["thread_id"]
        targets = {"uncommittedChanges": {}, "baseBranch": {"branch": "main"},
                   "commit": {"sha": commit}, "custom": {"instructions": "Inspect errors"}}
        reviewed = []
        for target, fields in targets.items():
            values = {"commit": commit} if target == "commit" else {}
            ack = await self.example("review", target, task_id=tid, **values)
            self.assertEqual(self.native("review/start"), {"threadId": thread, "delivery": "inline",
                             "target": {"type": target, **fields}})
            done = await self.until(tid, ("completed",))
            self.assertEqual(done["turn_id"], ack["turn_id"])
            reviewed.append(done["turn_id"])
        self.assertEqual(len(set(reviewed)), len(targets))
        await self.example("compact", task_id=tid)
        self.assertEqual(self.native("thread/compact/start")["threadId"], thread)
        compact = await self.until(tid, ("completed",))
        turns = (await self.example("history", "turns", task_id=tid))["data"]
        original = [t["logical_turn_id"] for t in turns]
        self.assertEqual(original[-5:], [*reviewed, compact["turn_id"]])
        items = (await self.example("history", "items", task_id=tid, turn_id=reviewed[-1]))["data"]
        self.assertEqual({row["turnId"] for row in items}, {reviewed[-1]})
        fork = await self.example("fork", task_id=tid)
        fid, other = fork["id"], fork["thread_id"]
        self.assertNotEqual(thread, other)
        self.assertEqual(fork["forked_from_task_id"], tid)
        reverted = await self.example("revert", task_id=tid, before_turn_id=reviewed[-1])
        self.assertFalse(reverted["files_changed"])
        history = read_fake_history(self.state)
        self.assertEqual([t["id"] for t in history[thread]["turns"]], original[:-2])
        self.assertEqual([t["id"] for t in history[other]["turns"]], original)
        self.assertEqual((await self.example("rename", task_id=fid))["name"], "parser")
        for action in ("archive", "unarchive"):
            changed = await self.example("archive", action, task_id=fid)
            self.assertEqual(changed["archived"], action == "archive")
            self.assertEqual(self.native("thread/" + action)["threadId"], other)
        deleted = await self.example("delete", task_id=fid, confirm_thread_id=other)
        self.assertTrue(deleted["deleted"])
        self.assertTrue(deleted["audit_retained"])
        self.assertEqual(self.native("thread/delete")["threadId"], other)
        self.assertEqual(self.service.get(fid)["status"], "deleted")

    async def inbox_and_children(self, task):
        tid = task["id"]
        await self.example("delegate", task_id=tid)
        prompt = self.native("turn/start")["input"][0]["text"]
        self.assertIn("native Codex subagent tools", prompt)
        self.assertTrue(prompt.endswith("Inspect parser"))
        await self.until(tid, ("completed",))
        await self.example("send", "follow_up", task_id=tid, prompt="approval")
        request, = (await self.until(tid, ("waiting",)))["pending_requests"]
        rid = request["id"]
        before = self.store.db.total_changes
        detail = await self.example("review_request", "details", pending_request_id=rid)
        self.assertEqual(json.loads(detail["detail"])["id"], rid)
        self.assertEqual(self.store.db.total_changes, before)
        self.assertEqual(self.store.get("requests", rid)["status"], "pending")
        with self.assertRaises(BridgeError) as refused:
            await dispatch(self.service, "codex_respond",
                           {"pending_request_id": rid, "response": {"decision": "accept"}})
        self.assertEqual(refused.exception.code, "human_review_required")
        self.assertEqual(self.outbound(self.first), [])
        answered = await self.example("review_request", "prompt", pending_request_id=rid)
        self.assertEqual(answered["receipt"]["decision_source"], "host_elicitation")
        self.assertEqual(answered["receipt"]["decision"], "decline")
        await self.until(tid, ("completed",))
        await self.example("send", "follow_up", task_id=tid, prompt="native_question", operation_id="child")
        await wait_for(self.service, lambda: bool(self.service.requests(tid)))
        question, = (await self.example("requests"))["requests"]
        self.assertEqual((question["kind"], question["parent_task_id"]), ("parent_question", tid))
        child, rid = question["task_id"], question["pending_request_id"]
        response = await self.example("respond", pending_request_id=rid)
        self.assertEqual(response["status"], "sent")
        with self.assertRaises(BridgeError) as stale:
            await dispatch(self.service, "codex_respond", {"request_id": rid, "response": {"text": "Use SQLite."}})
        self.assertEqual(stale.exception.code, "stale_request")
        replies = [m for m in self.outbound(self.first) if "result" in m]
        self.assertEqual(len(replies), 1)
        self.assertIn("Use SQLite.", json.dumps(replies[0]))
        await self.until(tid, ("completed",))
        await self.service.backend.close()
        cached = await self.example("subagents", False, task_id=tid)
        self.assertEqual([t["id"] for t in cached["subagents"]], [child])
        self.assertFalse(self.service.backend.alive)
        self.assertNotIn(child, self.service.loaded)
        refreshed = await self.example("subagents", True, task_id=tid)
        self.assertEqual([t["id"] for t in refreshed["subagents"]], [child])
        self.assertIn(child, self.service.loaded)
        self.assertEqual(self.native("thread/list")["ancestorThreadId"], task["thread_id"])

    async def plan(self, project):
        spec = deepcopy(OPERATIONS["codex_plans"].choices["submit"].example["spec"])
        node, = spec["nodes"]
        node["target"]["project_id"] = project["id"]
        node["prompt"] = "hold"
        submitted = await self.example("plans", "submit", spec=spec)
        identity = submitted["plan_id"]
        inspect = self.service.scheduler.inspect
        await wait_for(self.service, lambda: inspect(identity)["nodes"][0]["status"] == "running")
        self.assertEqual(self.native("turn/start")["input"][0]["text"], "hold")
        listed, = (await self.example("plans", "list"))["plans"]
        self.assertEqual(listed["plan_id"], identity)
        running, = (await self.example("plans", "inspect", plan_id=identity))["nodes"]
        self.assertEqual(running["id"], node["id"])
        self.assertEqual(self.service.get(running["task_id"])["project_id"], project["id"])
        cancel = await self.example("plans", "cancel", plan_id=identity)
        self.assertTrue(cancel["cancel_requested"])
        await wait_for(self.service, lambda: inspect(identity)["done"])
        self.assertEqual(self.native("turn/interrupt")["turnId"], running["turn_id"])
        self.assertEqual(inspect(identity)["outcome"], "cancelled")
