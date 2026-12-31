"""Canonical send and v0.4 delegation share one broker operation and receipt."""

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import cli
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.operation_arguments import arguments, check
from codex_local_mcp.operation_contracts import OPERATIONS
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch, validate
from tests.history import ToolProfile, frontend_call, instructions_for
from tests.history.catalog_routes import example, present_failure
from tests.history.transport import cli_profile
from tests.contract_clients import route
from tests.test_catalog_clarity import calls as instruction_calls
from tests.test_catalog_delivery import listing
from tests.test_mcp_errors import call
from tests.test_service import ServiceHarness


ARCHIVE = Path(__file__).with_name("fixtures") / "audit-v0.4.0"
TASKS = {"extensions": {MCP_TASKS_EXTENSION: {}}}
BASE = {"task_id": "T", "prompt": "Inspect parser", "operation_id": "D"}
CONTRACT = {"version": 1, "id": "parser", "ttl_seconds": 60}

# Captured with release 5549887. RT-08 refused in send. RT-15 discovered
# the restriction on resume, so the saved row still needs inspection.
# The third capture invokes start_turn in a fresh operation before any write.
EARLY = "This native child does not accept direct input; use codex_delegate on its parent"
LATE = "Codex owns this child lifecycle; send instructions through its parent using codex_delegate"
DENIALS = (
    ("deny-RT-08", "8f0e5710075489360772b1b75fd41edb86b5cb2aa83beb80731b39ce991e6420", "done", EARLY),
    ("deny-RT-15", "e13551acfa3c04fa6cea7d0c353da17879bcdb3ecbab6b3cbfd7e18f6fd335c1", "uncertain", LATE),
    ("deny-start-turn", "6a69d8c41db40c33935e2ca37b5b857b75b5b361f32abeae177fa08ef9442224", "done", LATE),
)


def delegate(profile, values):
    if profile.legacy:
        args = dict(values)
        args["request_id"] = args.pop("operation_id")
        return {"name": "codex_delegate", "arguments": args}
    return {"name": "codex_send", "arguments": {"mode": "delegate", **values}}


class SendRouteTest(unittest.IsolatedAsyncioTestCase):
    async def test_wire_schema_branch_boundaries_and_profile_references(self):
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                frame, raw = await listing(profile, version, raw=True)
                catalog = {t["name"]: t for t in frame["result"]["tools"]}
                with self.subTest(profile=profile, version=version):
                    self.assertEqual("codex_delegate" in catalog, profile.legacy)
                    self.assertEqual(b"codex_delegate" in raw, profile.legacy)
                    self.assertEqual("codex_delegate" in instructions_for(profile), profile.legacy)
                    schema = catalog["codex_send"]["inputSchema"]
                    self.assertEqual(schema["properties"]["mode"]["enum"],
                                     ["follow_up", "steer"] + ([] if profile.legacy else ["delegate"]))
                    self.assertEqual(schema["properties"]["mode"]["default"], "follow_up")
                    if profile.legacy:
                        with self.assertRaises(BridgeError):
                            validate({**BASE, "mode": "delegate"}, schema)
                        continue
                    self.assertIn("mode=delegate", catalog["codex_subagents"]["description"])
                    guidance = schema["properties"]["contract"]
                    self.assertIn("Guidance only", guidance["description"])
                    self.assertIn("32768 UTF-8 bytes", guidance["description"])
                    for phrase in ("60", "604800", "seconds"):
                        self.assertIn(phrase, guidance["properties"]["ttl_seconds"]["description"])
                    example, = (a for n, a in instruction_calls(instructions_for(profile))
                                if n == "codex_send" and a.get("mode") == "delegate")
                    validate(example, schema)
                    self.assertEqual(example["contract"]["ttl_seconds"], 10 * 60)
                    for extra in ({}, {"model": "small", "skills": ["lint"]},
                                  {"mode": "steer", "expected_turn_id": "U", "images": ["scan.png"]},
                                  {"mode": "delegate", "contract": {"version": 1, "id": "no-ttl"}},
                                  {"mode": "delegate", "contract": {**CONTRACT, "ttl_seconds": 604800}},
                                  {"mode": "delegate"}, {"mode": "delegate", "expected_turn_id": "U",
                                                         "contract": CONTRACT}):
                        validate({**BASE, **extra}, schema)
                    for extra in ({"mode": "steer"}, {"expected_turn_id": "U"}, {"contract": CONTRACT},
                                  {"mode": "steer", "expected_turn_id": "U", "model": "small"},
                                  {"mode": "steer", "expected_turn_id": "U", "contract": CONTRACT},
                                  {"mode": "delegate", "contract": {**CONTRACT, "permissions": {}}},
                                  {"mode": "delegate", "contract": {**CONTRACT, "expires_in_seconds": 600}},
                                  {"mode": "delegate", "contract": {**CONTRACT, "ttl_seconds": 604801}},
                                  {"mode": "delegate", "contract": {**CONTRACT, "ttl_seconds": 59}}):
                        with self.assertRaises(BridgeError):
                            validate({**BASE, **extra}, schema)
                    for field, value in (("model", "small"), ("effort", "low"), ("output_schema", {}),
                                         ("images", []), ("context_files", []), ("skills", [])):
                        bad = {**BASE, "mode": "delegate", field: value}
                        with self.assertRaises(BridgeError):
                            validate(bad, schema)
                        with self.assertRaises(BridgeError):
                            frontend_call("codex_send", bad, profile)

    async def test_contract_on_steer_or_follow_up_is_a_local_argument_error(self):
        for profile in (ToolProfile.FULL, ToolProfile.CORE):
            for version in MCP_VERSIONS:
                for mode in ({}, {"mode": "follow_up"}, {"mode": "steer", "expected_turn_id": "U"}):
                    with self.subTest(profile=profile, version=version, mode=mode):
                        params = {"name": "codex_send", "arguments": {**BASE, **mode, "contract": CONTRACT}}
                        frame, starts, sends = await call(version, params, profile=profile, caps=TASKS)
                        self.assertEqual((starts, sends), (0, 0))
                        error = (frame["error"]["data"] if version < "2025-11-25"
                                 else frame["result"]["structuredContent"])["error"]
                        self.assertEqual(error["code"], "invalid_arguments")
                        self.assertIn("contract", error["message"])
                        self.assertIn("mode=delegate", error["message"])
                        self.assertEqual(error["ids"], {})
            for field, value in (("model", "small"), ("effort", "low"), ("output_schema", {})):
                supplied = {**BASE, "mode": "steer", "expected_turn_id": "U", field: value}
                target, args = frontend_call("codex_send", supplied, profile)
                with self.assertRaises(BridgeError) as refusal:
                    check(OPERATIONS[target], args)
                self.assertEqual(refusal.exception.code, "state_conflict")

    def test_every_visible_example_normalizes_to_the_original_operation(self):
        for profile in ToolProfile:
            visible = {(name, selector) for name, op in profile.operations.items() if profile.base in op.profiles
                       for selector in op.choices}
            seen = set()
            for op in OPERATIONS.values():
                for selector, choice in op.choices.items():
                    with self.subTest(profile=profile, name=op.name, selector=selector):
                        expected = route(profile, op.name, selector)
                        preview = op.name == "codex_plans" and selector == "validate"
                        if preview:
                            self.assertEqual(expected in visible, profile == ToolProfile.FULL)
                        if expected not in visible:
                            with self.assertRaises(ValueError):
                                example(op.name, selector, profile=profile)
                            if preview:
                                with self.assertRaises(BridgeError) as refused:
                                    frontend_call(op.name, choice.example, profile)
                                self.assertEqual(refused.exception.code, "tool_not_in_profile" if profile.base == "core"
                                                 else "invalid_arguments")
                            continue
                        public, encoded = example(op.name, selector, profile=profile).split(" ", 1)
                        supplied = json.loads(encoded)
                        self.assertEqual((public, profile.operations[public].select(supplied)), expected)
                        seen.add(expected)
                        if preview:
                            self.assertEqual((profile, public, supplied), (ToolProfile.FULL, op.name, choice.example))
                            self.assertNotIn("operation_id", supplied)
                        target, args = frontend_call(public, supplied, profile)
                        self.assertEqual((target, args), (op.name, arguments(op.name, choice.example)))
                        check(profile.operations[target] if profile.legacy else op, args)
            self.assertEqual(seen, visible)

    async def test_hidden_names_wrong_profile_and_ambiguous_keys_never_start_broker(self):
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                hidden = delegate(ToolProfile.FULL if profile.legacy else ToolProfile.V04_FULL, BASE)
                request = delegate(profile, BASE)
                invalid = [hidden, {**request, "arguments": {**request["arguments"],
                                                            "operation_id": "D", "request_id": "other"}}]
                if not profile.legacy:
                    invalid += [{"name": "codex_send", "arguments": {**BASE, "request_id": "D"}},
                                {"name": "codex_send", "arguments": {"mode": "delegate", "operation_id": "D"}},
                                {"name": "codex_send", "arguments": {**BASE, "mode": ["delegate"]}},
                                {"name": "codex_respond", "arguments": {"request_id": "R", "response": {"text": "go"}}}]
                for params in invalid:
                    with self.subTest(profile=profile, version=version, params=params):
                        frame, starts, calls = await call(version, params, profile=profile, caps=TASKS)
                        self.assertEqual((starts, calls), (0, 0))
                        failure = frame["error"]["data"] if "error" in frame else frame["result"]["structuredContent"]
                        self.assertEqual(failure["error"]["code"], "invalid_arguments")
                        self.assertEqual(failure["error"]["ids"], {})
                        if not profile.legacy:
                            self.assertNotIn("codex_delegate", json.dumps(failure))


class SendReceiptTest(ServiceHarness):
    async def exchange(self, config, method, *, name, args):
        if method == "mcp_tasks":
            return await ProtocolTasks(self.service).handle(name, args)
        self.assertEqual(method, "tool")
        return await dispatch(self.service, name, args)

    def saved_denials(self):
        rows = []
        for key, digest, state, message in DENIALS:
            result = {"error": message, "error_data": {"code": "state_conflict", "message": message,
                      "retryable": False, "uncertain": False, "next_steps": ["Inspect codex_get and codex_history"],
                      "ids": {}}}
            if state == "done":
                result["operation_rejected"] = True
            rows.append((key, digest, state, json.dumps(result), "C1"))
        db = self.store.db
        with self.store.transaction():
            db.executemany("INSERT INTO operations VALUES (?,?,?,?,?)", rows)
        writes = db.total_changes
        with patch.object(self.service, "_admit", side_effect=AssertionError("replayed child input")):
            for profile in ToolProfile:
                for key, _, state, _ in DENIALS:
                    args = {"task_id": "C1", "prompt": "Check parser",
                            "request_id" if profile.legacy else "operation_id": key}
                    yield profile, args, key, state
        self.assertEqual(db.total_changes, writes)
        self.assertCountEqual([tuple(row) for row in db.execute("SELECT * FROM operations")], rows)

    def check_denial(self, profile, state, message):
        route = "codex_delegate" if profile.legacy else "codex_send with mode=delegate"
        step = f"Use {route} on its parent"
        self.assertIn(step, message)
        self.assertNotIn("codex_send" if profile.legacy else "codex_delegate", message)
        if state == "uncertain":
            self.assertIn("is uncertain", message)
            self.assertIn("Inspect task C1 and its events", message)
        return step

    async def test_v040_child_denials_route_both_mcp_bodies_without_editing_receipts(self):
        for profile, args, key, state in self.saved_denials():
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version, key=key):
                    frame, starts, sends = await call(version, {"name": "codex_send", "arguments": args},
                                                      profile=profile, exchange=self.exchange)
                    self.assertEqual((starts, sends), (1, 1))
                    result = frame["result"]
                    self.assertTrue(result["isError"])
                    body = json.loads(result["content"][0]["text"])
                    if version >= "2025-06-18":
                        self.assertEqual(body, result["structuredContent"])
                    error = body["error"]
                    self.assertEqual(error["ids"], {"operation_id": key, "task_id": "C1"})
                    self.assertEqual(error["code"], "state_conflict")
                    self.assertFalse(error["retryable"])
                    self.assertEqual(error["uncertain"], state == "uncertain")
                    self.assertEqual(error["recovery_action"], "delegate_to_parent")
                    inspect = ["Inspect codex_get and codex_events before starting more work"] if state == "uncertain" else []
                    step = self.check_denial(profile, state, error["message"])
                    self.assertEqual(error["next_steps"], [*inspect, step])

    def test_v040_child_denials_route_cli_stderr_without_editing_receipts(self):
        for profile, args, key, state in self.saved_denials():
            argv = ["server.py", "--config", str(self.config_file), "call", "codex_send",
                    "--tool-profile", profile, "--args", json.dumps(args)]
            stdout, stderr = io.StringIO(), io.StringIO()
            with (self.subTest(profile=profile, key=key), cli_profile(profile), patch.object(sys, "argv", argv),
                  patch.object(sys, "stdin", io.StringIO()), patch.object(cli, "ensure_broker"),
                  patch.object(cli, "rpc", self.exchange), redirect_stdout(stdout), redirect_stderr(stderr)):
                with self.assertRaises(SystemExit) as stopped:
                    cli.main()
                self.assertEqual(stopped.exception.code, 1)
                self.assertEqual(stdout.getvalue(), "")
                self.check_denial(profile, state, stderr.getvalue())

    async def test_only_exact_bridge_receipt_pairs_can_supply_the_historical_action(self):
        db = self.store.db
        for i, (code, message) in enumerate((("native_rejected", EARLY), ("state_conflict", LATE + "."),
                                             ("state_conflict", "native text " + EARLY))):
            key = f"unrelated-{i}"
            args = {**BASE, "operation_id": key}
            digest = self.service.operation_fingerprint("codex_send", arguments("codex_send", args))
            data = BridgeError(message, code=code, details={"native": {"message": LATE, "next_steps": [EARLY]}}).as_dict()
            saved = json.dumps({"error": message, "operation_rejected": True, "error_data": data})
            with self.store.transaction():
                db.execute("INSERT INTO operations VALUES (?,?,'done',?,'T')", (key, digest, saved))
            with self.assertRaises(BridgeError) as denied:
                await dispatch(self.service, "codex_send", args)
            failure = {"error": denied.exception.as_dict()}
            self.assertEqual(failure["error"], {**data, "ids": {"operation_id": key, "task_id": "T"}})
            for profile in ToolProfile:
                self.assertIs(present_failure(failure, profile), failure)
                untagged = {"error": BridgeError(EARLY, code="state_conflict").as_dict()}
                self.assertIs(present_failure(untagged, profile), untagged)

    async def invoke(self, profile, values, version=MCP_MODERN_VERSION, *, tasks=False):
        frame, starts, calls = await call(version, delegate(profile, values), profile=profile,
                                          caps=TASKS if tasks else {}, exchange=self.exchange)
        self.assertEqual((starts, calls), (1, 1), frame)
        result = frame["result"]
        if result.get("resultType") == "task":
            return result
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
        return body

    async def test_v040_receipt_conflict_uncertainty_and_tombstone_without_readmission(self):
        sample = json.loads((ARCHIVE / "persisted.json").read_bytes())["delegate"]
        row, = sample["operations"]
        args = json.loads((ARCHIVE / "migration.json").read_bytes())["operations"]["codex_delegate"]["arguments"]
        db = self.store.db
        with self.store.transaction():
            db.execute("INSERT INTO operations VALUES (:id,:fingerprint,:state,:result,:task_id)", row)
            db.executemany("INSERT INTO operation_details VALUES (:id,:task_id,:name,:created_at,:data)",
                           sample["operation_details"])
        expected = {**json.loads(row["result"]), "operation_id": row["id"],
                    "request_id_kind": "operation", "result_version": 1, "ok": True}
        with patch.object(self.service, "_admit", side_effect=AssertionError("unwanted admission")):
            writes = db.total_changes
            for profile in ToolProfile:
                for version in MCP_VERSIONS:
                    with self.subTest(profile=profile, version=version):
                        self.assertEqual(await self.invoke(profile, args, version, tasks=True), expected)
                        conflict = await self.invoke(profile, {**args, "prompt": "Other"}, version)
                        self.assertEqual(conflict["error"]["code"], "operation_conflict")
            self.assertEqual(db.total_changes, writes)
            db.execute("UPDATE operations SET state='uncertain',result=NULL WHERE id=?", (row["id"],))
            for profile in ToolProfile:
                uncertain = (await self.invoke(profile, args))["error"]
                self.assertEqual(uncertain["code"], "operation_uncertain")
                self.assertTrue(uncertain["uncertain"])
            with self.store.transaction():
                db.execute("INSERT INTO operation_tombstones VALUES (:id,:fingerprint,:task_id,0)", row)
                db.execute("DELETE FROM operations WHERE id=?", (row["id"],))
            for profile in ToolProfile:
                expired = (await self.invoke(profile, args))["error"]
                self.assertEqual(expired["code"], "operation_expired")
                self.assertEqual(expired["ids"]["operation_id"], row["id"])

    async def test_active_turn_steers_once_reserves_child_and_never_creates_a_handle(self):
        self.service.config = replace(self.cfg, budget={"max_children": 1})
        task = await self.start_task("hold")
        args = {**BASE, "task_id": task["id"], "contract": CONTRACT}
        for key, extra in (("missing", {}), ("stale", {"expected_turn_id": "old"})):
            error = (await self.invoke(ToolProfile.CORE, {**args, **extra, "operation_id": key}, tasks=True))["error"]
            self.assertEqual(error["code"], "stale_turn")
        args.update(expected_turn_id=task["turn_id"])
        backend = self.service.backend
        with patch.object(backend, "call", wraps=backend.call) as native:
            result = await self.invoke(ToolProfile.FULL, args, tasks=True)
            self.assertEqual(result["turn_id"], task["turn_id"])
            self.assertEqual(result["delegation_contract"]["authority"], "guidance_only")
            scope = result["delegation_contract"]["scope"]
            self.assertEqual((scope["turn_id"], scope["operation_id"]), (task["turn_id"], "D"))
            self.assertEqual(await self.invoke(ToolProfile.V04_CORE, args, tasks=True), result)
            refused = await self.invoke(ToolProfile.CORE, {**args, "operation_id": "extra"})
            self.assertEqual(refused["error"]["code"], "budget_exceeded")
            self.assertEqual(refused["error"]["what"], "max_children")
            controls = [c.args for c in native.await_args_list if c.args[0] in ("turn/start", "turn/steer")]
            (method, params), = controls
            self.assertEqual((method, params["expectedTurnId"]), ("turn/steer", task["turn_id"]))
            self.assertIn("Inspect parser", params["input"][0]["text"])
        usage = self.service.get(task["id"])["family_usage"]
        self.assertEqual((usage["turns"], usage["reserved_children"]), (1, 1))

    async def test_idle_legacy_handle_recovered_and_expiry_refreshed_via_canonical_send(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        args = {**BASE, "task_id": task["id"], "contract": CONTRACT}
        created = await self.invoke(ToolProfile.V04_FULL, args, tasks=True)
        handle = created["taskId"]
        binding = read_execution(self.store, handle)
        self.assertEqual((binding["tool_name"], binding["operation_id"]), ("codex_delegate", "D"))
        self.assertNotEqual(binding["turn_id"], task["turn_id"])
        await self.until(task["id"], ("completed",))
        with patch.object(self.service.backend, "call", side_effect=AssertionError("replayed native command")):
            retried = await self.invoke(ToolProfile.CORE, args, tasks=True)
            self.assertEqual(retried["taskId"], handle)
            receipt = await self.invoke(ToolProfile.FULL, args)
            self.assertEqual(receipt["turn_id"], binding["turn_id"])
            expiry = receipt["delegation_contract"]["expires_at"]
            with patch("codex_local_mcp.decisions.time.time", return_value=expiry):
                cached = await self.invoke(ToolProfile.CORE, args)
                self.assertTrue(cached["delegation_contract"]["expired"])
                terminal = await ProtocolTasks(self.service).get(handle)
            output = terminal["result"]["structuredContent"]
            self.assertTrue(output["delegation_contract"]["expired"])
            self.assertEqual(output["native_execution"]["turn_id"], binding["turn_id"])
