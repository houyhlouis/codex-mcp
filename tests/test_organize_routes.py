"""One explicit organization action per call and one receipt across profiles."""

import asyncio
import json
import unittest
from unittest.mock import patch

from codex_local_mcp.catalog_routes import frontend_call, public_route
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.operation_contracts import effective_hints
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import BY_NAME, dispatch, validate
from tests.test_catalog_delivery import listing
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_result, check_schema
from tests.test_service import ServiceHarness


ORGANIZE, RENAME, ARCHIVE = "codex_organize", "codex_rename", "codex_archive"
TARGETS = {"rename": (RENAME, None), "archive": (ARCHIVE, "archive"), "restore": (ARCHIVE, "unarchive")}
TASKS = {"extensions": {MCP_TASKS_EXTENSION: {}}}
BASE = {"task_id": "T", "operation_id": "K"}


def request(action, task_id, *, legacy=False):
    arguments = {"task_id": task_id}
    if action == "rename":
        arguments["name"] = "Reviewed 雪"
    if legacy:
        name = TARGETS[action][0]
        arguments["request_id"] = action
        if action == "restore":
            arguments["action"] = "unarchive"
    else:
        name = ORGANIZE
        arguments.update(operation_id=action, action=action)
    return {"name": name, "arguments": arguments}


class OrganizeContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_full_profiles_keep_separate_vocabularies_and_exact_broker_arguments(self):
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                with self.subTest(version=version, profile=profile):
                    frame, raw = await listing(profile, version, raw=True)
                    tools = {t["name"]: t for t in frame["result"]["tools"]}
                    visible = {RENAME, ARCHIVE} if profile.legacy else {ORGANIZE}
                    if profile.base == "core":
                        visible = set()
                    self.assertEqual(tools.keys() & {RENAME, ARCHIVE, ORGANIZE}, visible)
                    for name in {RENAME, ARCHIVE, ORGANIZE} - visible:
                        self.assertNotIn(name.encode(), raw)
                        if profile is ToolProfile.V04_CORE and name in (RENAME, ARCHIVE):
                            self.assertIn(name, instructions_for(profile))
                            self.assertIn("--tool-profile v0.4-full", instructions_for(profile))
                        else:
                            self.assertNotIn(name, instructions_for(profile))
                    if profile.base == "core":
                        continue
                    if profile.legacy:
                        self.assertEqual(tools[ARCHIVE]["inputSchema"]["properties"]["action"]["default"], "archive")
                    else:
                        op = tools[ORGANIZE]
                        self.assertTrue(effective_hints(op.get("annotations"))["destructiveHint"])
                        schema = op["inputSchema"]
                        self.assertEqual(set(schema["required"]), {"task_id", "action", "operation_id"})
                        self.assertEqual(schema["properties"]["action"]["enum"], list(TARGETS))
                        self.assertNotIn("default", schema["properties"]["action"])
                        for name in ("a", "雪" * 200):
                            check_schema({**BASE, "action": "rename", "name": name}, schema)
                    for action, (target, selector) in TARGETS.items():
                        req = request(action, "T", legacy=profile.legacy)
                        op, selected = public_route(target, selector, profile)
                        self.assertEqual((op.name, selected), (req["name"], selector if profile.legacy else action))
                        check_schema(req["arguments"], tools[op.name]["inputSchema"])
                        expected = {"request_id": action, "task_id": "T"}
                        expected.update({"name": "Reviewed 雪"} if target == RENAME else {"action": selector})
                        self.assertEqual(frontend_call(op.name, req["arguments"], profile), (target, expected))
                        if profile.legacy:
                            both = {**req["arguments"], "operation_id": action}
                            self.assertEqual(frontend_call(op.name, both, profile), (target, expected))

    async def test_no_implicit_change_or_irreversible_action_can_reach_the_broker(self):
        failures = [BASE, {**BASE, "name": "implicit"}, {**BASE, "action": "rename"}]
        failures.extend({**BASE, "action": value} for value in
                        ("unarchive", "delete", "revert", "fork", None, False, ["archive"]))
        failures.extend({**BASE, "action": "rename", "name": value} for value in ("", "雪" * 201, 1, None))
        for action in ("archive", "restore"):
            failures.extend({**BASE, "action": action, **extra} for extra in
                            ({"name": "unused"}, {"confirm_thread_id": "N"}, {"request_id": "K"}, {"request_id": "other"}))
        for action in TARGETS:
            args = request(action, "T")["arguments"]
            failures.extend({k: v for k, v in args.items() if k != missing} for missing in BASE)
        schema = BY_NAME[ORGANIZE]["inputSchema"]
        independent = Draft202012Validator(schema) if Draft202012Validator else None
        for args in failures:
            with self.assertRaises(BridgeError):
                validate(args, schema)
            if independent:
                self.assertFalse(independent.is_valid(args))
        for version in MCP_VERSIONS:
            for args in failures:
                with self.subTest(version=version, args=args):
                    frame, starts, sends = await call(version, {"name": ORGANIZE, "arguments": args}, caps=TASKS)
                    self.assertEqual((starts, sends), (0, 0))
                    failure = frame["error"]["data"] if "error" in frame else json.loads(frame["result"]["content"][0]["text"])
                    self.assertEqual(failure["error"]["code"], "invalid_arguments")
            for action in TARGETS:
                for profile in ToolProfile:
                    req = request(action, "T", legacy=profile.legacy if profile.base == "core" else not profile.legacy)
                    with self.subTest(profile=profile, action=action, version=version):
                        frame, starts, sends = await call(version, req, profile=profile, caps=TASKS)
                        self.assertEqual((starts, sends), (0, 0))
                        code = "tool_not_in_profile" if profile.base == "core" else "invalid_arguments"
                        self.assertEqual(frame["error"]["data"]["error"]["code"], code)


class OrganizeReceiptTest(ServiceHarness):
    async def invoke(self, version, req, *, legacy=False, error=None):
        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "tool")
            self.assertIn(name, (RENAME, ARCHIVE))
            return await dispatch(self.service, name, args)

        frame, starts, sends = await call(version, req, profile="v0.4-full" if legacy else "full",
                                          caps=TASKS, exchange=exchange)
        self.assertEqual((starts, sends), (1, 1))
        result = frame["result"]
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
        if version == MCP_MODERN_VERSION:
            self.assertEqual(result["resultType"], "complete")
        self.assertEqual(result["isError"], bool(error), body)
        check_result(ORGANIZE, body)
        if error:
            self.assertEqual(body["error"]["code"], error)
        return body

    async def test_receipts_do_not_repeat_or_reverse_changes_after_restore(self):
        task = await self.start_task()
        identity = task["id"]
        await self.until(identity, ("completed",))
        history = await self.service.history(identity)
        self.assertEqual([row["id"] for row in history["data"]], [task["turn_id"]])
        saved = {}
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
            for action in TARGETS:
                legacy = action == "archive"
                req = request(action, identity, legacy=legacy)
                value = await self.invoke(MCP_MODERN_VERSION, req, legacy=legacy)
                saved[action] = value
                self.assertEqual((value["id"], value["thread_id"], value["turn_id"], value["name"]),
                                 (identity, task["thread_id"], task["turn_id"], "Reviewed 雪"))
                self.assertEqual(value["status"] == "archived", action == "archive")
                self.assertEqual(value["operation_id"], action)
            writes = [(r.args[0], r.args[1]) for r in native.await_args_list if r.args[0] in
                      ("thread/name/set", "thread/archive", "thread/unarchive", "thread/delete", "thread/revert", "turn/start")]
            target = {"threadId": task["thread_id"]}
            self.assertEqual(writes, [("thread/name/set", {**target, "name": "Reviewed 雪"}),
                                      ("thread/archive", target), ("thread/unarchive", target)])
        with patch.object(self.service, "_admit", side_effect=AssertionError("duplicate admission")):
            for version in MCP_VERSIONS:
                for action, value in saved.items():
                    for legacy in (False, True):
                        with self.subTest(version=version, action=action, legacy=legacy):
                            req = request(action, identity, legacy=legacy)
                            self.assertEqual(await self.invoke(version, req, legacy=legacy), value)
                            if action == "rename":
                                req["arguments"]["name"] = "Other"
                            else:
                                opposite = "restore" if action == "archive" else "archive"
                                req = request(opposite, identity, legacy=legacy)
                                req["arguments"]["request_id" if legacy else "operation_id"] = action
                            await self.invoke(version, req, legacy=legacy, error="operation_conflict")
        self.assertFalse(self.service.task(identity)["archived"])
        self.assertEqual(await self.service.history(identity), history)

    async def test_active_family_cannot_be_archived_and_native_ids_are_not_task_ids(self):
        task = await self.start_task("hold")
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
            await self.invoke(MCP_MODERN_VERSION, request("archive", task["id"]), error="state_conflict")
            await self.invoke(MCP_MODERN_VERSION, request("rename", task["thread_id"]), error="not_found")
            self.assertFalse({"thread/archive", "thread/name/set", "thread/delete", "turn/interrupt"} &
                             {r.args[0] for r in native.await_args_list})
        current = self.service.task(task["id"])
        self.assertEqual((current["turn_id"], current["status"]), (task["turn_id"], "running"))

    async def test_redundant_controls_leave_active_idle_and_archived_families_untouched(self):
        root = (await self.start_task("native_children"))["id"]
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(lambda: bool(self.service.requests(root))), 5)
        prompt, = self.service.requests(root)
        child = prompt["task_id"]
        self.assertEqual(set(self.service.family_ids(root)), {root, child})

        def state():
            return (self.store.all("tasks"), self.store.all("requests"), self.store.claims(include_inactive=True),
                    self.store.db.execute("SELECT * FROM admissions").fetchall(), self.store.highwater())

        async def refused(action, phase):
            original = state()
            with (patch.object(self.service, "ensure_backend") as ensure,
                  patch.object(self.service.backend, "call") as native,
                  patch.object(self.service, "capacity") as capacity,
                  patch.object(self.service, "reconcile_claims") as reconcile):
                for first in (False, True):
                    key = f"{phase}-{first}"
                    saved = None
                    for legacy in (first, not first):
                        req = request(action, root, legacy=legacy)
                        req["arguments"]["request_id" if legacy else "operation_id"] = key
                        value = await self.invoke(MCP_MODERN_VERSION, req, legacy=legacy, error="state_conflict")
                        self.assertFalse(value["error"]["uncertain"])
                        row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (key,)).fetchone()
                        self.assertEqual(row["state"], "done")
                        self.assertTrue(json.loads(row["result"])["operation_rejected"])
                        if saved is not None:
                            self.assertEqual(row["result"], saved)
                        saved = row["result"]
                ensure.assert_not_awaited()
                native.assert_not_awaited()
                capacity.assert_not_called()
                reconcile.assert_not_awaited()
            self.assertEqual(state(), original)

        await refused("restore", "active")
        await self.service.respond(prompt["id"], {"decision": "decline"})
        await self.until(root, ("completed",))
        await self.until(child, ("completed",))
        await self.reconciliation_idle()
        await refused("restore", "idle")
        await self.service.archive(root)
        self.assertTrue(all(self.service.task(task)["archived"] for task in (root, child)))
        await refused("archive", "archived")

    async def test_state_change_during_lock_wait_is_rechecked_before_native_work(self):
        task = await self.start_task()
        identity = task["id"]
        await self.until(identity, ("completed",))
        await self.reconciliation_idle()
        for action in ("archive", "unarchive"):
            admitted = asyncio.Event()
            reserve = self.service._admit

            def track(*args):
                family = reserve(*args)
                admitted.set()
                return family

            args = {"task_id": identity, "operation_id": action, "action": action}
            with (self.subTest(action=action), patch.object(self.service, "_admit", track),
                  patch.object(self.service.backend, "call") as native):
                async with self.service.family_locks.hold(identity):
                    pending = asyncio.create_task(dispatch(self.service, ARCHIVE, args))
                    await asyncio.wait_for(admitted.wait(), 5)
                    self.service.lifecycle.archive(identity, action)
                with self.assertRaises(BridgeError) as refusal:
                    await asyncio.wait_for(pending, 5)
                self.assertEqual(refusal.exception.code, "state_conflict")
                native.assert_not_awaited()
