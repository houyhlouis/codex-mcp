import asyncio
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import plans, tools
from codex_local_mcp.mcp_call import prompts
from codex_local_mcp.operation_contracts import OPERATIONS
from codex_local_mcp.security import BridgeError
from codex_local_mcp.service import Service
from tests.history import ToolProfile, frontend_call
from tests.history.transport import prompts as archived_prompts
from tests.contract_clients import route
from tests.test_result_contract import check_result, check_schema
from tests.test_service import ServiceHarness


_ARCHIVE = Path(__file__).with_name("fixtures") / "audit-v0.4.0"
_MIGRATION = json.loads((_ARCHIVE / "migration.json").read_bytes())
_RELEASE_PROPS = {t["name"]: t["inputSchema"]["properties"]
                  for t in json.loads((_ARCHIVE / "tools-list-full.json").read_bytes())["tools"]}
# Only defaults restricted to specific actions in tools.ACTION_FIELDS at
# 55498873463dc6eb97123da183c8c443ac9b612a. The descriptors supply their values.
_ACTION_DEFAULTS = {
    "codex_plans": {"offset": ("list",), "limit": ("list",)},
    "codex_worktrees": {"base": ("plan", "create"), "keep_branch": ("cleanup",),
                        "offset": ("inspect",), "limit": ("inspect",)},
    "codex_queue": {"limit": ("list",)},
    "codex_terminals": {"limit": ("list",)},
    "codex_goal": {"user_requested": ("set", "clear")},
    "codex_sessions": {"limit": ("list",), "confirm_stopped": ("import",)},
}


def release_selector(name, raw):
    rule = _MIGRATION["selectors"].get(name)
    if name == "codex_review_request" and "mode" not in raw:
        return "details" if "offset" in raw else "prompt"
    return raw.get(rule["field"], rule.get("default")) if rule else None


def historical_inputs(name, raw):
    """Reconstruct v0.4 and earlier receipt inputs from the original wire call."""
    defaults = {k: v["default"] for k, v in _RELEASE_PROPS[name].items() if "default" in v}
    earlier = {**defaults, **raw}
    for alias, names in _MIGRATION["request_id_aliases"].items():
        if name in names and alias in earlier:
            key = earlier.pop(alias)
            if earlier.setdefault("request_id", key) != key:
                raise ValueError("Conflicting historical identities")
    if name == "codex_review_request" and earlier.get("mode") == "details":
        earlier.setdefault("offset", 0)
    released = dict(earlier)
    for field, actions in _ACTION_DEFAULTS.get(name, {}).items():
        if released["action"] not in actions:
            # Even a client-injected literal default disappeared in v0.4.
            if released.pop(field) != defaults[field]:
                raise ValueError(f"Unexpected {name} argument {field}")
    return released, earlier


def old_fingerprint(name, args):
    return hashlib.sha256(json.dumps([name, args], sort_keys=True).encode()).hexdigest()


class LegacyArgumentsTest(unittest.TestCase):
    def test_historical_inputs_match_archived_private_calls_and_both_digests(self):
        for name, sample in _MIGRATION["operations"].items():
            with self.subTest(tool=name):
                released, earlier = historical_inputs(name, sample["arguments"])
                self.assertEqual(released, sample["normalized"])
                self.assertEqual(earlier, sample.get("legacy_defaults", released))
                self.assertEqual(old_fingerprint(name, released), sample["fingerprint"])
                self.assertEqual(old_fingerprint(name, earlier), sample.get("legacy_fingerprint", sample["fingerprint"]))

    def check_public_identity(self, name, normalized, fields):
        """Translate the old call independently, preserving its private receipt input."""
        selector = release_selector(name, normalized)
        public, selected = route(ToolProfile.FULL, name, selector)
        supplied = dict(fields)
        if public != name:
            supplied.pop(_MIGRATION["selectors"].get(name, {}).get("field"), None)
            field = ToolProfile.FULL.operations[public].field
            if field:
                supplied[field] = selected
            if public == "codex_prompt_human":
                # The old frontend injected the default page size even for
                # forms. The dedicated prompt has no paging input.
                self.assertEqual(supplied.pop("limit"), tools.DETAIL_CHARS)
        schema = tools.BY_NAME[public]["inputSchema"]
        check_schema(supplied, schema, "arguments")
        expected = dict(normalized)
        if name == "codex_review_request":
            self.assertEqual(archived_prompts(name, normalized), public == "codex_prompt_human")
            if "mode" not in normalized:
                self.assertFalse(prompts(name, normalized))
            expected.setdefault("mode", selector)
            self.assertEqual(prompts(name, expected), public == "codex_prompt_human")
        self.assertEqual(frontend_call(public, supplied, "full"), (name, expected))
        if "request_id" in normalized:
            wrong = {**supplied, "request_id": normalized["request_id"]}
            with self.assertRaises(BridgeError):
                tools.validate(wrong, schema)
            with self.assertRaises(BridgeError):
                frontend_call(public, wrong, "full")
        if name in _MIGRATION["operations"] and "request_id" in normalized:
            self.assertEqual(old_fingerprint(name, expected), Service.operation_fingerprint(name, normalized))
        return public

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
        self.assertEqual(set(cases), {name for name, props in _RELEASE_PROPS.items() if "request_id" in props})
        identities = {"operation_id", "pending_request_id"}
        self.assertEqual(set(cases), {name for name, op in OPERATIONS.items() if op.identity in identities})
        current = set()
        for name, samples in cases.items():
            normalized, earlier = zip(*(historical_inputs(name, raw) for raw in samples))
            self.assertEqual(tuple(tools.arguments(name, raw) for raw in samples), normalized, name)
            self.assertEqual([frontend_call(name, raw, "v0.4-full") for raw in samples],
                             [(name, args) for args in normalized])
            schema = OPERATIONS[name].input_schema()
            properties = schema["properties"]
            self.assertNotIn("request_id", properties)
            identity = "pending_request_id" if name in ("codex_respond", "codex_review_request") else "operation_id"
            self.assertEqual(identities.intersection(properties), {identity})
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
                    self.assertEqual({args[selector] for args in choices}, set(_RELEASE_PROPS[name][selector]["enum"]), name)
                    if name == "codex_plans":
                        preview = {"action": "validate", "spec": spec}
                        self.assertEqual(frontend_call(name, preview, "full"), (name, preview))
                        with self.assertRaises(BridgeError):
                            frontend_call(name, preview, "v0.4-full")
                        choices = [*choices, preview]
                    self.assertEqual({args[selector] for args in choices}, set(properties[selector]["enum"]), name)
            for args, expected in zip(normalized, earlier, strict=True):
                with self.subTest(tool=name, args=args):
                    canonical = dict(args)
                    if "request_id" in canonical:
                        canonical[identity] = canonical.pop("request_id")
                        with self.assertRaises(BridgeError):
                            tools.validate(args, schema)
                        self.assertEqual(tools.arguments(name, args), args)
                        self.assertEqual(tools.arguments(name, {**args, **canonical}), args)
                        with self.assertRaisesRegex(BridgeError, identity + " and request_id must match"):
                            tools.arguments(name, {**canonical, "request_id": "different"})
                        other, = identities - {identity}
                        with self.assertRaises(BridgeError):
                            tools.arguments(name, {**args, other: args["request_id"]})
                    tools.validate(canonical, schema)
                    self.assertEqual(tools.arguments(name, canonical), args)
                    public = self.check_public_identity(name, args, canonical)
                    if "request_id" in args:
                        current.add(public)
                    original = dict(args)
                    actual = tools.legacy_operation_arguments(name, args)
                    self.assertIsNot(actual, args)
                    self.assertEqual(args, original)
                    self.assertEqual(actual, expected)
                    self.assertEqual(Service.operation_fingerprint(name, actual), old_fingerprint(name, expected))
        self.assertEqual(current, {name for name, descriptor in tools.BY_NAME.items()
                                   if identities.intersection(descriptor["inputSchema"]["properties"])})


class StoredOperationTest(ServiceHarness):
    def store_legacy_result(self, name, values, result):
        args, earlier = historical_inputs(name, values)
        fingerprint = old_fingerprint(name, earlier)
        self.store.db.execute("INSERT INTO operations(id,fingerprint,state,result,task_id) VALUES (?,?,'done',?,?)",
            (args["request_id"], fingerprint, json.dumps(result), args.get("task_id", result.get("id"))))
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
            check_result(name, replay)
            with self.assertRaises(BridgeError) as conflict:
                await tools.dispatch(self.service, name, {**values, "prompt": "Different"})
            self.assertEqual(conflict.exception.code, "operation_conflict")
            self.assertEqual(conflict.exception.ids, {"operation_id": "retry", "task_id": "task"})
            # The released spelling must reach the same old receipt as the
            # new key, without reserving a second queue slot or a new family.
            changes = self.store.db.total_changes
            old = {k: v for k, v in values.items() if k != "operation_id"}
            with (patch.object(self.service, "_admit", side_effect=AssertionError("replay admitted")),
                  patch.object(self.service, "queue", side_effect=AssertionError("queue write repeated"))):
                for profile, supplied in (("full", values), ("v0.4-full", {**old, "request_id": "retry"}),
                                          ("v0.4-full", {**values, "request_id": "retry"}),
                                          ("v0.4-full", {**old, "request_id": "retry", "limit": 50})):
                    target, private = frontend_call(name, supplied, profile)
                    self.assertEqual(await tools.dispatch(self.service, target, private), replay)
                    changed, other = frontend_call(name, {**supplied, "prompt": "Different"}, profile)
                    with self.assertRaises(BridgeError) as mismatch:
                        await tools.dispatch(self.service, changed, other)
                    self.assertEqual(mismatch.exception.code, "operation_conflict")
                    self.assertEqual(mismatch.exception.ids, conflict.exception.ids)
                with self.assertRaises(BridgeError):
                    frontend_call(name, {**values, "limit": 50}, "full")
            self.assertEqual(self.store.db.total_changes, changes)
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM admissions").fetchone())
            self.assertFalse(self.service.operation_tasks)
            native.assert_not_called()

    async def test_plan_node_matches_legacy_operation_without_dispatching_native_work(self):
        target = {"project_id": self.service.projects("create", str(self.root / "plan"))["id"]}
        spec = {"version": 1, "name": "Test", "nodes": [
            {"id": "first", "action": "start", "target": target, "prompt": "Inspect"}]}
        key = f"plan:{plans.plan_id(plans.validate(spec))}:first:0"
        values = {**target, "prompt": "Inspect", "request_id": key}
        saved = {"id": "stored-task", "status": "completed", "thread_id": "stored-thread", "turn_id": "stored-turn"}
        operation = self.store_legacy_result("codex_start", values, saved)
        scheduler = self.service.scheduler
        with patch.object(self.service.backend, "call") as native:
            plan = scheduler.submit(spec)
            await asyncio.wait_for(scheduler.idle(), 10)
            node, = scheduler.nodes(plan["plan_id"])
            self.assertEqual(node["operation_id"], key)
            self.assertTrue(scheduler.matches_operation(node, operation))
            replay = await tools.dispatch(self.service, "codex_start", values)
            self.assertEqual(replay, {**saved, "ok": True, "result_version": 1,
                "operation_id": key, "request_id_kind": "operation"})
            check_result("codex_start", replay)
            native.assert_not_called()
