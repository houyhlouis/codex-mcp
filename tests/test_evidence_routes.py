"""Evidence selectors, task-scoped revisions, and byte versus record continuations."""

import base64
import hashlib
import json
import unittest
from unittest.mock import patch

from codex_local_mcp.broker import BrokerReplyTimeout
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.evidence import artifact
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.operation_contracts import effective_hints
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch, validate
from tests.test_catalog_delivery import listing
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_result, check_schema
from tests.test_service import ServiceHarness


GET, EVIDENCE, DIFF = "codex_get", "codex_evidence", "codex_diff"
CURRENT = (ToolProfile.FULL, ToolProfile.CORE)


def read(profile, view, task_id, **args):
    if not profile.legacy:
        return EVIDENCE, {"task_id": task_id, "view": view, **args}
    if view == "diff":
        return DIFF, {"task_id": task_id, **args}
    return GET, {"task_id": task_id, "view": view, **args}


class EvidenceCatalogTest(unittest.IsolatedAsyncioTestCase):
    async def test_view_owners_and_limits_in_every_discovery_frame(self):
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                frame, raw = await listing(profile, version, raw=True)
                catalog = {t["name"]: t for t in frame["result"]["tools"]}
                with self.subTest(version=version, profile=profile):
                    self.assertEqual(DIFF in catalog, profile.legacy)
                    self.assertEqual(EVIDENCE in catalog, not profile.legacy)
                    get = catalog[GET]["inputSchema"]
                    self.assertEqual(get["properties"]["view"]["default"], "default")
                    if profile.legacy:
                        self.assertIn("artifact", get["properties"]["view"]["enum"])
                        self.assertIn("result", get["properties"]["view"]["enum"])
                        continue
                    self.assertNotIn(DIFF.encode(), raw)
                    self.assertNotIn(DIFF, instructions_for(profile))
                    self.assertTrue(effective_hints(catalog[GET].get("annotations"))["readOnlyHint"])
                    self.assertFalse(effective_hints(catalog[EVIDENCE].get("annotations"))["readOnlyHint"])
                    self.assertEqual(get["properties"]["view"]["enum"],
                                     ["default", "compact", "reconciliation", "permissions"])
                    self.assertFalse(get["properties"].keys() & {"artifact_id", "result_id", "turn_id"})
                    evidence = catalog[EVIDENCE]["inputSchema"]
                    self.assertEqual(set(evidence["required"]), {"task_id", "view"})
                    self.assertEqual(evidence["properties"]["view"]["enum"], ["diff", "result", "artifact"])
                    for name, valid, invalid in (
                        (GET, [{}, {"view": "compact", "claims_limit": 200}, {"view": "reconciliation"},
                               {"view": "permissions", "offset": 5, "limit": 200}],
                         [{"view": "result"}, {"view": "artifact", "artifact_id": "A"},
                          {"view": "permissions", "limit": 201}, {"view": "permissions", "claims_limit": 100},
                          {"view": "reconciliation", "offset": 0}, {"view": "compact", "result_id": "R"}]),
                        (EVIDENCE, [{"view": "diff"}, {"view": "result"}, {"view": "result", "offset": 3},
                                    {"view": "result", "result_id": "R", "turn_id": "U", "limit": 200},
                                    {"view": "artifact", "artifact_id": "opaque:雪", "limit": 262144, "offset": 5}],
                         [{}, {"view": "diff", "turn_id": "U"}, {"view": "diff", "offset": 0},
                          {"view": "diff", "limit": 1}, {"view": "artifact"}, {"view": "result", "limit": 201},
                          {"view": "result", "artifact_id": "A"}, {"view": "result", "requests_limit": 50},
                          {"view": "result", "offset": True}, {"view": "result", "offset": 2**53},
                          {"view": "artifact", "artifact_id": "A", "result_id": "R"},
                          {"view": "artifact", "artifact_id": "A", "limit": 262145},
                          {"view": "artifact", "artifact_id": "A", "turn_id": "U"}])):
                        schema = catalog[name]["inputSchema"]
                        validator = Draft202012Validator(schema) if Draft202012Validator else None
                        for values in valid:
                            args = {"task_id": "T", **values}
                            validate(args, schema)
                            if validator:
                                validator.validate(args)
                            frontend_call(name, args, profile)
                        for values in invalid:
                            args = {"task_id": "T", **values}
                            with self.assertRaises(BridgeError):
                                validate(args, schema)
                            if validator:
                                self.assertFalse(validator.is_valid(args), args)
                            with self.assertRaises(BridgeError):
                                frontend_call(name, args, profile)

    async def test_wrong_routes_do_not_start_broker_and_lost_reads_keep_branch_retry_semantics(self):
        for profile in CURRENT:
            for version in MCP_VERSIONS:
                for name, args in ((DIFF, {}), (GET, {"view": "result"}), (EVIDENCE, {}),
                                   (EVIDENCE, {"view": "artifact"}), (EVIDENCE, {"view": "result", "limit": 201})):
                    frame, starts, sends = await call(version, {"name": name, "arguments": {"task_id": "T", **args}},
                                                       profile=profile)
                    self.assertEqual((starts, sends), (0, 0))
                    failure = frame["error"]["data"] if "error" in frame else frame["result"]["structuredContent"]
                    self.assertEqual(failure["error"]["code"], "invalid_arguments")
                for view, extra, passive in (("diff", {}, True), ("artifact", {"artifact_id": "A"}, True),
                                              ("result", {}, False)):
                    args = {"task_id": "T", "view": view, **extra}
                    frame, starts, sends = await call(version, {"name": EVIDENCE, "arguments": args}, profile=profile,
                                                       exchange=BrokerReplyTimeout("Lost reply"))
                    self.assertEqual((starts, sends), (1, 1))
                    error = json.loads(frame["result"]["content"][0]["text"])["error"]
                    self.assertEqual((error["code"], error["retryable"]), ("native_timeout", passive))


class EvidenceReadsTest(ServiceHarness):
    async def invoke(self, profile, view, task_id, *, version=MCP_MODERN_VERSION, failure=None, **values):
        async def exchange(config, method, *, name, args):
            self.assertEqual((method, name), ("tool", DIFF if view == "diff" else GET))
            return await dispatch(self.service, name, args)

        name, args = read(profile, view, task_id, **values)
        frame, starts, sends = await call(version, {"name": name, "arguments": args}, profile=profile, exchange=exchange)
        self.assertEqual((starts, sends), (1, 1), frame)
        result = frame["result"]
        self.assertIs(result["isError"], failure is not None)
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
        if profile.legacy and view == "diff":
            self.assertNotIn("view", body)
            check_schema(body, output_schema(DIFF, expanded=True))
            descriptor = next(t for t in catalog_for(MCP_MODERN_VERSION, profile) if t["name"] == DIFF)
            check_schema(body, descriptor["outputSchema"])
        else:
            check_result(EVIDENCE, body)
            if not failure:
                self.assertEqual(body["view"], view)
        if failure:
            self.assertEqual(body["error"]["code"], failure)
            self.assertEqual(body["error"]["ids"]["task_id"], task_id)
        return body

    async def test_current_diff_is_a_native_report_and_never_a_stale_patch(self):
        task = await self.start_task()
        tid = task["id"]
        await self.until(tid, ("completed",))
        with (patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected native call")),
              patch("asyncio.create_subprocess_exec", side_effect=AssertionError("unexpected process")),
              patch("subprocess.run", side_effect=AssertionError("unexpected command"))):
            writes = self.store.db.total_changes
            for profile in ToolProfile:
                for version in MCP_VERSIONS:
                    with self.subTest(version=version, profile=profile):
                        diff = await self.invoke(profile, "diff", tid, version=version)
                        self.assertEqual(diff["diff_turn_id"], task["turn_id"])
                        self.assertEqual(diff["turn_id"], task["turn_id"])
                        self.assertEqual((diff["diff"], diff["files"]), ("+ example", ["sample.py"]))
                        self.assertIn("not an independent Git", diff["source"])
            self.assertEqual(self.store.db.total_changes, writes)
            self.store.update("tasks", tid, {"diff_turn_id": "previous", "diff": "unrelated older report"})
            later = await self.invoke(ToolProfile.CORE, "diff", tid)
            self.assertEqual(later["diff"], "")
            self.assertNotEqual(later["diff_turn_id"], later["turn_id"])

    async def test_result_pin_survives_later_revisions_and_turns_without_fallback(self):
        first = await self.start_task()
        tid, turn = first["id"], first["turn_id"]
        await self.until(tid, ("completed",))
        saved = (await self.invoke(ToolProfile.V04_CORE, "result", tid, limit=1))["result"]
        key = saved["result_id"]
        self.assertEqual(saved["next_offset"], 1)
        db = self.store.db
        row = tuple(db.execute("SELECT * FROM turn_results WHERE id=?", (key,)).fetchone())
        with self.store.transaction():
            artifact(db, tid, turn, b"late report")
        later = (await self.invoke(ToolProfile.FULL, "result", tid))["result"]
        self.assertGreater(later["revision"], saved["revision"])
        self.assertNotEqual(later["result_id"], key)
        other = await self.start_task("echo", "other", "start-other")
        await self.until(other["id"], ("completed",))
        following = await dispatch(self.service, "codex_send", {"task_id": tid, "prompt": "next", "operation_id": "next"})
        await self.until(tid, ("completed",))
        for profile in ToolProfile:
            with self.subTest(profile=profile):
                current = (await self.invoke(profile, "result", tid, offset=1))["result"]
                self.assertEqual(current["turn_id"], following["turn_id"])
                page = (await self.invoke(profile, "result", tid, result_id=key, offset=saved["next_offset"]))["result"]
                self.assertEqual((page["result_id"], page["turn_id"]), (key, turn))
                self.assertEqual(page["sha256"], saved["sha256"])
                self.assertEqual(page["counts"], saved["counts"])
                self.assertIsNone(page["next_offset"])
                await self.invoke(profile, "result", tid, turn_id=following["turn_id"], result_id=key, failure="not_found")
                await self.invoke(profile, "result", other["id"], result_id=key, failure="not_found")
                await self.invoke(profile, "result", tid, result_id="unknown", failure="not_found")
        with self.store.transaction():
            db.execute("INSERT INTO result_expirations VALUES (?,?,0)", (tid, turn))
        for profile in ToolProfile:
            expired = await self.invoke(profile, "result", tid, result_id=key, failure="result_expired")
            self.assertEqual(expired["error"]["ids"]["turn_id"], turn)
        self.assertEqual(tuple(db.execute("SELECT * FROM turn_results WHERE id=?", (key,)).fetchone()), row)

    async def test_byte_continuation_crosses_profiles_and_rejects_wrong_scope_and_stale_live_file(self):
        task = await self.start_task()
        tid, turn = task["id"], task["turn_id"]
        await self.until(tid, ("completed",))
        other = await self.start_task("echo", "other", "start-other")
        await self.until(other["id"], ("completed",))
        raw = "雪".encode() * 92000
        path = self.root / "a" / "report.txt"
        path.write_bytes(raw)
        with self.store.transaction():
            captured = artifact(self.store.db, tid, turn, raw)
            live = artifact(self.store.db, tid, turn, raw, path=path.name, live=True, file_version=captured["sha256"])
        path.write_bytes(b"changed")
        key = captured["artifact_id"]
        first = (await self.invoke(ToolProfile.CORE, "artifact", tid, artifact_id=key))["artifact"]
        self.assertEqual(first["next_offset"], 65536)
        before = base64.b64decode(first["data"])
        for profile in ToolProfile:
            with self.subTest(profile=profile):
                part = (await self.invoke(profile, "artifact", tid, artifact_id=key, offset=len(before),
                                          limit=262144))["artifact"]
                self.assertEqual((part["offset"], part["next_offset"]), (65536, None))
                content = before + base64.b64decode(part["data"])
                self.assertEqual(content, raw)
                self.assertEqual(hashlib.sha256(content).hexdigest(), captured["sha256"])
                for owner, ref, error in ((other["id"], key, "artifact_not_found"), (tid, "unknown", "artifact_not_found"),
                                           (tid, live["artifact_id"], "artifact_version_mismatch")):
                    denied = await self.invoke(profile, "artifact", owner, artifact_id=ref, failure=error)
                    self.assertEqual(denied["error"]["ids"]["artifact_id"], ref)
                await self.invoke(profile, "artifact", tid, artifact_id=key, offset=len(raw) + 1, failure="invalid_arguments")
