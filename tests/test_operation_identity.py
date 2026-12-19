import asyncio
import hashlib
import json
import unittest
from unittest.mock import patch

from codex_local_mcp import plans, tools
from codex_local_mcp.security import BridgeError
from codex_local_mcp.service import Service
from tests.test_service import ServiceHarness


def old_legacy_arguments(name, args):
    legacy_args = dict(args)
    for field, schema in tools.BY_NAME[name]["inputSchema"]["properties"].items():
        if "default" in schema:
            legacy_args.setdefault(field, schema["default"])
    return legacy_args


def old_fingerprint(name, args):
    return hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()


class LegacyArgumentsTest(unittest.TestCase):
    def test_every_request_id_tool_and_action_preserves_legacy_identity(self):
        key = {"request_id": "retry"}
        task = {"task_id": "task"}
        task_key = {**task, **key}
        project = {"project_id": "project"}
        spec = {"version": 1, "name": "Test", "nodes": [
            {"id": "first", "action": "start", "target": project, "prompt": "Inspect"}]}
        plan_id = "a" * 64
        cases = {
            "codex_plans": [
                {**key, "action": "submit", "spec": spec}, {**key, "action": "cancel", "plan_id": plan_id},
                {"action": "inspect", "plan_id": plan_id}, {"action": "list"}],
            "codex_worktrees": [
                {**project, "action": "plan", "name": "topic"},
                {**project, **key, "action": "create", "name": "topic", "plan_id": plan_id, "base": "main"},
                {**project, "action": "inspect"}, {**task, "action": "handoff"},
                {**project, **key, "action": "cleanup", "keep_branch": True}],
            "codex_start": [{**project, "operation_id": "retry", "prompt": "Inspect", "access": "read"}],
            "codex_send": [
                {**task_key, "prompt": "Continue"},
                {**task_key, "mode": "steer", "prompt": "Pause", "expected_turn_id": "turn"}],
            "codex_resume": [task_key],
            "codex_interrupt": [{**task_key, "expected_turn_id": "turn"}],
            "codex_respond": [{"pending_request_id": "pending", "response": {"decision": "decline"}}],
            "codex_review_request": [
                {"pending_request_id": "pending", "offset": 0, "limit": 100},
                {"request_id": "pending"},
                {"pending_request_id": "pending", "request_id": "pending", "mode": "details"},
                {"request_id": "pending", "mode": "prompt"}],
            "codex_settings": [task, {**task_key, "scope": "next", "access": "read"},
                {**task_key, "scope": "current", "expected_turn_id": "turn", "model": "small"}],
            "codex_delegate": [{**task_key, "prompt": "Investigate"}],
            "codex_fork": [task_key],
            "codex_rename": [{**task_key, "name": "New name"}],
            "codex_archive": [task_key, {**task_key, "action": "unarchive"}],
            "codex_delete": [{**task_key, "confirm_thread_id": "thread"}],
            "codex_compact": [task_key],
            "codex_revert": [{**task_key, "before_turn_id": "turn", "confirm_history_only": True}],
            "codex_queue": [task, {**task_key, "action": "add", "prompt": "Queue", "limit": 50},
                {**task_key, "action": "update", "queued_id": "queued", "prompt": "Updated"},
                {**task_key, "action": "delete", "queued_id": "queued"},
                {**task_key, "action": "reorder", "ordered_ids": ["queued"]}, {**task_key, "action": "start"}],
            "codex_review": [task_key, {**task_key, "target": "baseBranch", "branch": "main"},
                {**task_key, "target": "commit", "commit": "a" * 40},
                {**task_key, "target": "custom", "instructions": "Check this change"}],
            "codex_terminals": [task, {**task_key, "action": "terminate", "process_id": "process"},
                {**task_key, "action": "clean"}],
            "codex_goal": [task, {**task_key, "action": "set", "user_requested": True, "objective": "Inspect"},
                {**task_key, "action": "clear", "user_requested": True}],
            "codex_sessions": [project,
                {**project, **key, "action": "import", "thread_id": "thread", "confirm_stopped": True}],
        }
        self.assertEqual(set(cases), {name for name, descriptor in tools.BY_NAME.items()
            if "request_id" in descriptor["inputSchema"]["properties"]})
        for name, samples in cases.items():
            normalized = [tools.arguments(name, raw) for raw in samples]
            properties = tools.BY_NAME[name]["inputSchema"]["properties"]
            for selector in ("action", "mode", "scope", "target"):
                if selector in properties:
                    if (name, selector) == ("codex_review_request", "mode"):
                        # Legacy reads and forms must not acquire an operation mode or key.
                        self.assertEqual(normalized[0], {"request_id": "pending", "offset": 0, "limit": 100})
                        self.assertEqual(normalized[1], {"request_id": "pending", "limit": tools.DETAIL_CHARS})
                        self.assertEqual({args["request_id"] for args in normalized}, {"pending"})
                        self.assertFalse(any({"pending_request_id", "operation_id"} & args.keys() for args in normalized))
                        choices = normalized[2:]
                    else:
                        choices = normalized
                    self.assertEqual({args[selector] for args in choices}, set(properties[selector]["enum"]), name)
            for args in normalized:
                with self.subTest(tool=name, args=args):
                    original = dict(args)
                    expected = old_legacy_arguments(name, args)
                    actual = tools.legacy_operation_arguments(name, args)
                    self.assertIsNot(actual, args)
                    self.assertEqual(args, original)
                    self.assertEqual(actual, expected)
                    self.assertEqual(Service.operation_fingerprint(name, actual), old_fingerprint(name, expected))


class StoredOperationTest(ServiceHarness):
    def store_legacy_result(self, name, values, result):
        args = tools.arguments(name, values)
        fingerprint = old_fingerprint(name, old_legacy_arguments(name, args))
        self.store.db.execute("INSERT INTO operations(id,fingerprint,state,result,task_id) VALUES (?,?,'done',?,?)",
            (args["request_id"], fingerprint, json.dumps(result), args.get("task_id")))
        return self.store.db.execute("SELECT * FROM operations WHERE id=?", (args["request_id"],)).fetchone()

    async def test_distinct_legacy_fingerprint_replays_once_and_conflicts_on_changed_arguments(self):
        name = "codex_queue"
        values = {"task_id": "task", "operation_id": "retry", "action": "add", "prompt": "Queue"}
        saved = {"queued_id": "previously-queued"}
        operation = self.store_legacy_result(name, values, saved)
        self.assertNotEqual(operation["fingerprint"], Service.operation_fingerprint(name, tools.arguments(name, values)))
        # Queue's inapplicable limit makes the matcher's legacy branch observable.
        node = {"data": json.dumps({"tool": name, "dispatch_arguments": values})}
        self.assertTrue(self.service.scheduler.matches_operation(node, operation))
        with patch.object(self.service.backend, "call") as native:
            with patch.object(tools, "arguments", wraps=tools.arguments) as normalize:
                replay = await tools.dispatch(self.service, name, values)
            normalize.assert_called_once_with(name, values)
            self.assertEqual(replay, {**saved, "ok": True, "result_version": 1,
                "operation_id": "retry", "request_id_kind": "operation"})
            with self.assertRaises(BridgeError) as conflict:
                await tools.dispatch(self.service, name, {**values, "prompt": "Different"})
            self.assertEqual(conflict.exception.code, "operation_conflict")
            self.assertEqual(conflict.exception.ids, {"operation_id": "retry", "task_id": "task"})
            native.assert_not_called()

    async def test_plan_node_matches_legacy_operation_without_dispatching_native_work(self):
        target = {"project_id": self.service.projects("create", str(self.root / "plan"))["id"]}
        spec = {"version": 1, "name": "Test", "nodes": [
            {"id": "first", "action": "start", "target": target, "prompt": "Inspect"}]}
        key = f"plan:{plans.plan_id(plans.validate(spec))}:first:0"
        values = {**target, "prompt": "Inspect", "request_id": key}
        operation = self.store_legacy_result("codex_start", values, {"id": "stored-task", "status": "completed"})
        scheduler = self.service.scheduler
        with patch.object(self.service.backend, "call") as native:
            plan = scheduler.submit(spec)
            await asyncio.wait_for(scheduler.idle(), 10)
            node, = scheduler.nodes(plan["plan_id"])
            self.assertEqual(node["operation_id"], key)
            self.assertTrue(scheduler.matches_operation(node, operation))
            replay = await tools.dispatch(self.service, "codex_start", values)
            self.assertEqual(replay["id"], "stored-task")
            native.assert_not_called()
