"""Profile-specific discovery and replay of pre-split import receipts."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.catalog_routes import frontend_call, public_route
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.results import result_envelope
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch, validate
from tests.test_catalog_delivery import listing
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_schema
from tests.test_service import ServiceHarness


LIST, IMPORT, LEGACY = "codex_list", "codex_import", "codex_sessions"
SCOPE = {"project_id": "P1"}
NATIVE = {**SCOPE, "source": "native"}
REGISTER = {**SCOPE, "thread_id": "native-root", "confirm_stopped": True, "operation_id": "op-sessions"}
ARCHIVE = Path(__file__).with_name("fixtures") / "audit-v0.4.0"


class ListingContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_profile_specific_inputs_and_legacy_offset_ownership(self):
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    frame, raw = await listing(profile, version, raw=True)
                    tools = {t["name"]: t for t in frame["result"]["tools"]}
                    self.assertEqual(LEGACY in tools, profile is ToolProfile.V04_FULL)
                    self.assertEqual(IMPORT in tools, profile is ToolProfile.FULL)
                    for name, offset in ((LIST, "offset"), ("codex_subagents", "offset"),
                                         ("codex_events", "tasks_offset")):
                        self.assertEqual(offset in tools[name]["inputSchema"]["properties"], profile.legacy)
                    schema = tools[LIST]["inputSchema"]
                    props = schema["properties"]
                    if profile.legacy:
                        self.assertNotIn("source", props)
                        self.assertEqual(frontend_call(LIST, {"offset": 7}, profile)[1]["offset"], 7)
                        continue
                    self.assertNotIn(LEGACY.encode(), raw)
                    self.assertNotIn(LEGACY, instructions_for(profile))
                    full = profile is ToolProfile.FULL
                    self.assertEqual(props["source"]["enum"], ["bridge", "native"] if full else ["bridge"])
                    self.assertEqual(props["source"]["default"], "bridge")
                    self.assertEqual(set(props), {"view", "cursor", "limit", "source"} |
                                     ({"workdir", "project_id", "archived"} if full else set()))
                    for view in ("default", "compact"):
                        values = {"view": view, "cursor": "a" * 2048, "limit": 200}
                        check_schema(values, schema)
                        self.assertEqual(frontend_call(LIST, values, profile), (LIST, {**values, "offset": 0}))
                        self.assertEqual(frontend_call(LIST, values, profile),
                                         frontend_call(LIST, {"source": "bridge", **values}, profile))
                    if full:
                        check_schema({**NATIVE, "cursor": "t" * 100000}, schema)
                        check_schema(REGISTER, tools[IMPORT]["inputSchema"])
                        self.assertTrue(tools[LIST]["annotations"]["readOnlyHint"])
                        self.assertNotIn("action", tools[IMPORT]["inputSchema"]["properties"])
                        self.assertFalse(set(tools[IMPORT]["inputSchema"]["properties"]) & {"cursor", "limit", "source"})
                    else:
                        with self.assertRaises(ValueError):
                            public_route(LEGACY, "list", profile)
                        with self.assertRaises(BridgeError):
                            validate(NATIVE, schema)
                        self.assertNotIn(IMPORT, instructions_for(profile))

    async def test_mixed_or_hidden_calls_cannot_trigger_registration_or_broker_start(self):
        cases = [(LIST, {"offset": 0}), (LIST, {"cursor": "b" * 2049}), (LIST, {"archived": False}),
                 (LIST, {"source": "native"}), (LIST, {**NATIVE, "workdir": "/project"}),
                 (LIST, {**NATIVE, "view": "default"}), (LIST, {**NATIVE, "thread_id": "N"}),
                 (LIST, {**NATIVE, "confirm_stopped": True}), (LIST, {**NATIVE, "operation_id": "K"}),
                 (LIST, {**NATIVE, "cursor": "b" * 100001}), (LEGACY, {"action": "import", **REGISTER})]
        cases.extend((IMPORT, {k: v for k, v in REGISTER.items() if k != missing}) for missing in REGISTER)
        cases.extend((IMPORT, {**REGISTER, **extra}) for extra in (
            {"action": "import"}, {"source": "native"}, {"confirm_stopped": False}, {"confirm_stopped": 1},
            {"request_id": "op-sessions"}, {"workdir": "/project"}, {"cursor": "C"}, {"limit": 50}))
        for version in MCP_VERSIONS:
            for name, args in cases:
                with self.subTest(version=version, name=name, fields=list(args)):
                    frame, starts, sends = await call(version, {"name": name, "arguments": args})
                    self.assertEqual((starts, sends), (0, 0))
                    failure = frame["error"]["data"] if "error" in frame else frame["result"]["structuredContent"]
                    self.assertEqual(failure["error"]["code"], "invalid_arguments")
                    self.assertEqual(failure["error"]["ids"], {})
            for profile, name, args in (("core", LIST, NATIVE), ("core", IMPORT, REGISTER),
                                        ("v0.4-core", LEGACY, {"action": "import", **REGISTER})):
                frame, starts, sends = await call(version, {"name": name, "arguments": args}, profile=profile)
                self.assertEqual((starts, sends), (0, 0))
                error = frame["error"]["data"]["error"]
                self.assertEqual(error["code"], "tool_not_in_profile")
                self.assertIn(ToolProfile(profile).restart, error["next_steps"])

    def test_output_discriminators_reject_cross_source_bodies(self):
        bridge = result_envelope({"source": "bridge", "tasks": [], "next_cursor": None})
        native = result_envelope({"source": "native", "sessions": [{"id": "N", "thread_id": "N"}], "next_cursor": "C"})
        for expanded in (False, True):
            full = output_schema(LIST, expanded=expanded)
            core = output_schema(LIST, expanded=expanded, profile="core")
            check_schema(bridge, full)
            check_schema(bridge, core)
            check_schema({**bridge, "future_extension": [1, None]}, core)
            check_schema(native, full)
            self.assertNotIn("sessions", core["anyOf"][0]["properties"])
            for bad in (native, {**bridge, "sessions": native["sessions"]}, {**bridge, "sessions": []},
                        {**bridge, "sessions": None}):
                with self.assertRaises(BridgeError):
                    validate(bad, core)
                if Draft202012Validator:
                    self.assertFalse(Draft202012Validator(core).is_valid(bad))
            for bad in ({**bridge, "source": "native"}, {**native, "source": "bridge"}, {**bridge, "sessions": []},
                        {**native, "tasks": []}, {**native, "sessions": [{"id": "N"}]}, {**native, "next_cursor": 1}):
                with self.assertRaises(BridgeError):
                    validate(bad, full)
                if Draft202012Validator:
                    self.assertFalse(Draft202012Validator(full).is_valid(bad))


class ImportReceiptTest(ServiceHarness):
    async def invoke(self, legacy, version=MCP_MODERN_VERSION, **changes):
        name, expected = (LEGACY, "v0.4-full") if legacy else (IMPORT, "full")
        args = {**REGISTER, **changes}
        if legacy:
            args.update(action="import", request_id=args.pop("operation_id"))

        async def exchange(config, method, *, name, args):
            self.assertEqual((method, name, args["action"]), ("tool", LEGACY, "import"))
            return await dispatch(self.service, name, args)

        frame, starts, sends = await call(version, {"name": name, "arguments": args}, profile=expected, exchange=exchange)
        self.assertEqual((starts, sends), (1, 1))
        result = frame["result"]
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
        check_schema(body, output_schema(IMPORT))
        check_schema(body, output_schema(IMPORT, expanded=True))
        return body

    async def test_both_original_fingerprints_replay_without_live_ownership_or_new_work(self):
        sample = json.loads((ARCHIVE / "migration.json").read_bytes())["operations"][LEGACY]
        self.assertEqual(sample["arguments"], {"action": "import", **REGISTER})
        self.assertEqual(frontend_call(IMPORT, REGISTER, "full"), (LEGACY, sample["normalized"]))
        key, owner = REGISTER["operation_id"], "T"
        db = self.store.db
        saved = {"id": owner, "thread_id": REGISTER["thread_id"], "status": "idle", "turn_id": None}
        expected = result_envelope(saved, operation_id=key, request_id_kind="operation")
        with (patch.object(self.service, "_admit", side_effect=AssertionError("unexpected admission")),
              patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected native IO"))):
            for field in ("fingerprint", "legacy_fingerprint"):
                row = (key, sample[field], "done", json.dumps(saved), owner)
                with self.store.transaction():
                    db.execute("INSERT OR REPLACE INTO operations VALUES (?,?,?,?,?)", row)
                writes = db.total_changes
                for version in MCP_VERSIONS:
                    for legacy in (True, False):
                        with self.subTest(fingerprint=field, version=version, legacy=legacy):
                            self.assertEqual(await self.invoke(legacy, version), expected)
                            conflict = await self.invoke(legacy, version, archived=True)
                            self.assertEqual(conflict["error"]["code"], "operation_conflict")
                self.assertEqual(db.total_changes, writes)
                self.assertEqual(tuple(db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()), row)
            with self.store.transaction():
                db.execute("UPDATE operations SET state='uncertain',result=NULL WHERE id=?", (key,))
            for legacy in (True, False):
                failure = (await self.invoke(legacy))["error"]
                self.assertEqual(failure["code"], "operation_uncertain")
                self.assertTrue(failure["uncertain"])
                self.assertEqual(failure["ids"]["operation_id"], key)
            with self.store.transaction():
                db.execute("INSERT INTO operation_tombstones SELECT id,fingerprint,task_id,0 FROM operations WHERE id=?", (key,))
                db.execute("DELETE FROM operations WHERE id=?", (key,))
            writes = db.total_changes
            for legacy in (True, False):
                expired = (await self.invoke(legacy))["error"]
                self.assertEqual(expired["code"], "operation_expired")
                self.assertEqual(expired["ids"]["operation_id"], key)
            self.assertEqual(db.total_changes, writes)
        self.assertFalse(self.store.all("projects"))
        self.assertFalse(self.store.all("tasks"))
