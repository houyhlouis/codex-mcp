"""Cross-profile recovery of archived owners and v0.4.0 organization receipts."""

import copy
import hashlib
import json
import unittest
from unittest.mock import patch

from codex_local_mcp import catalog_routes, processes, tools
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.results import error_envelope, tool_result
from codex_local_mcp.security import BridgeError
from tests import test_audit_v040_baseline as audit, test_legacy_catalog
from tests.helpers import stop_test_broker
from tests.test_mcp_errors import call
from tests.test_service import ServiceHarness


# Captured with release 5549887 using its RT-17 and RT-06 fake app-server
# fixtures. The SQLite result hashes check every field, including the old
# temporary path, which is never opened during replay.
RENAME = {
    "id": "T1", "thread_id": "native-T1", "project_id": "25057794-06bb-5942-86ca-857a6c127fe4",
    "project": "/tmp/cmcp-routing-mwpjg5x1/parser", "status": "completed", "model": "test-model",
    "effort": "medium", "access": "write", "turn_id": "U0", "verified_generation": 1, "approval_mode": "ask",
    "approvals_reviewer": "user", "can_accept_direct_input": True, "created_at": 1763942400.0,
    "updated_at": 1764028800.0, "projection_turn_id": "U0", "turn_status": "completed", "evidence_complete": True,
    "evidence_gaps": [], "summary": "", "files": [], "commands": [], "plan": [], "diff": "", "error": None,
    "active_settings": {}, "last_automatic_review": None, "recovered_turn_status": None, "projection_sources": {},
    "diff_turn_id": "U0", "archived": False, "turn_start": None, "queue_reservation": None, "queue_uncertain": False,
    "usage_scope": "cumulative", "name": "Parser café", "revision": 4, "process_state": None,
    "family_usage": {"active_seconds": 0.0, "turns": 0, "native_turns": 1, "tokens": None,
        "output_bytes": {"journal": 28, "artifacts": 0, "total": 28}, "complete": False,
        "gaps": ["tokens_not_reported"], "reserved_turns": 0, "children": 0, "reserved_children": 0,
        "native_limit_violations": [], "native_goal_budgets": [], "native_goal_budgets_truncated": False,
        "token_budget_preference": "family_soft_limit"},
    "budget": {}, "budget_stop": None, "pending_requests": [], "pending_requests_next_cursor": None,
    "pending_requests_has_more": False, "pending_requests_total": 0, "view": "default", "family_status": "idle",
    "subagents": [], "subagents_next_offset": None, "workspace_claims": [], "workspace_claims_next_offset": None,
    "workspace_claims_total": 0, "workspace_reserved": False, "event_cursor": 1,
}
ARCHIVE = {**RENAME, "status": "archived", "archived": True, "revision": 5, "event_cursor": 2,
           "process_state": {"os_process_check": {"available": False, "reason": "disabled", "processes_total": None,
               "pids": [], "truncated": False, "checked_at": 1764028800.0}},
           "family_usage": {**RENAME["family_usage"], "output_bytes": {"journal": 30, "artifacts": 0, "total": 30}}}
RESTORE = {**ARCHIVE, "status": "idle", "archived": False, "revision": 6, "event_cursor": 3,
           "family_usage": {**RENAME["family_usage"], "output_bytes": {"journal": 32, "artifacts": 0, "total": 32}}}
ABSENT = {"error": "Unknown task id", "error_data": {"code": "not_found", "message": "Unknown task id",
          "retryable": False, "uncertain": False, "next_steps": ["Refresh codex_list, codex_requests or codex_projects"],
          "ids": {}}, "operation_rejected": True}
UNKNOWN = {"error": "Lost rename acknowledgement", "error_data": {"code": "native_timeout",
           "message": "Lost rename acknowledgement", "retryable": False, "uncertain": True,
           "next_steps": ["Inspect codex_get and codex_history; do not blindly retry"], "ids": {}}}
ACTIVE_ERROR = "Interrupt/wait for active work and reconcile uncertain state before this operation"
ACTIVE = {"error": ACTIVE_ERROR, "error_data": {"code": "state_conflict", "message": ACTIVE_ERROR,
          "retryable": False, "uncertain": False, "next_steps": ["Inspect codex_get and codex_history"], "ids": {}}}
OLD_STEP = ("For archived task T1, use codex_archive action=unarchive, then codex_resume; "
            "or use codex_delete with confirm_thread_id=native-T1")
OLD_PROCESS = ("Commands started before the restart may still be running in this project. "
               "Codex can no longer see or stop them. Check the system process list, stop what remains, then call codex_resume")
OLD_ERROR = "This conversation is archived. " + OLD_STEP
ARCHIVED = {"error": OLD_ERROR, "error_data": {"code": "state_conflict", "message": OLD_ERROR, "retryable": False,
            "uncertain": False, "next_steps": [OLD_STEP], "ids": {"task_id": "T1", "thread_id": "native-T1"}},
            "operation_rejected": True}
OLD_BUSY = ("Another task is active in this project. Use a separate project/worktree or finish it first. "
            f"Blocking workspace claims: task T1 [uncertain=uncertain:processes_unverified ({OLD_PROCESS}. {OLD_STEP})]. "
            "Native state is unverified; workspace ownership was retained. Inspect codex_get for workspace_claims. "
            f"{OLD_PROCESS}. {OLD_STEP}. Use codex_resume with a new request_id to re-check native state.")
BUSY = {"error": OLD_BUSY, "error_data": {"blocking_claims": [
            {"task_id": "T1", "kind": "uncertain", "state": "uncertain", "revision": 4}],
            "blocking_claims_total": 1, "unavailable_methods": [], "pending_admissions": False, "admissions_total": 0,
            "code": "workspace_busy", "message": OLD_BUSY, "retryable": False, "uncertain": True,
            "next_steps": ["Inspect codex_get workspace_claims", "Use codex_resume with a new operation_id to re-check native state",
                           OLD_PROCESS, OLD_STEP], "ids": {"task_ids": ["T1"], "family_ids": [], "operation_ids": []}},
        "operation_rejected": True}
ROWS = (
    ("rename", "7e630dfeffedf6f5d1ef030907fbb49f42a3beb83b1a0264cce24527e93ba5b2", "done", RENAME, "T1",
     "d177dcabe891e9e448151bc148e315d0aaccaf9858f9c90193bac29079319b04"),
    ("archive", "26697743db35bf3d5a9c7bc4f467dadfed975eaf34f90b0f0dc866754ab8183f", "done", ARCHIVE, "T1",
     "8172c5d17f45bebf48257cc26bf6122b239b1ee7f0f3e5e41d3191774bb4af44"),
    ("restore", "17f3cb7e4d68bdad881bcecb847a6624456046f72e546610dd0ff899c18958c1", "done", RESTORE, "T1",
     "207e50d11a50e8e8e510f12d68c8c2af74fda796308b5e2b213e9e6608a0af83"),
    ("absent", "6c3010dbff18dc22a001c151f2b60ce986074874ee484348b77ec796cd0a9d81", "done", ABSENT, "absent",
     "5a8db17fededb2f6878b640211dd9adc6d6931f3ce784c3fc1660b8b7a7ddb8a"),
    ("uncertain", "27272c3ffc188412f52b0cf9e06582ef7c67c19f53ac7a2020c323401965eef2", "uncertain", UNKNOWN, "T1",
     "f20a505ee05d48c8a4b7e2f65628564824e0499cd8810644aad7c3575706b7c4"),
    ("reject", "b61a8b833c80c9be7c06c2d557accfd497e3745e33257082b6e2db603ef9651d", "uncertain", ACTIVE, "T1",
     "3d76030d4d73ceddb1cba6c1912d8e35a56489dbc3a1c260cce55a7e0bd5637b"),
    ("archived", "f80a198f4d29c00a930acc1ad9e506d62f3e4216af93dd3f1bd7efaac3a044d7", "done", ARCHIVED, "T1",
     "f0e38b3be1f2238cdf47076c4b14c1435c4efa458bf755dea2c5cb1aa962c6f4"),
    ("blocked-start", "af6abd309cd9a80d9e5585c6a96634d9e16730cdd048cc8e773739f5c9a1d603", "done", BUSY, None,
     "a597c9af7966b47c24fb100ad19140046273901c219f7655eb56361d6c9b38ae"),
)


class OrganizationRecoveryTest(ServiceHarness):
    def seed(self):
        for key, fingerprint, state, result, task_id, digest in ROWS:
            raw = json.dumps(result)
            self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), digest, key)
            self.store.db.execute("INSERT INTO operations VALUES (?,?,?,?,?)", (key, fingerprint, state, raw, task_id))
        expired, = audit.load("persisted.json")["pending"]["operation_tombstones"]
        self.store.db.execute("INSERT INTO operation_tombstones VALUES (?,?,?,?)", tuple(expired.values()))

    async def invoke(self, version, profile, name, args):
        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "tool")
            return await tools.dispatch(self.service, name, args)
        frame, starts, sends = await call(version, {"name": name, "arguments": args}, profile=profile, exchange=exchange)
        self.assertEqual((starts, sends), (1, 1), frame)
        result = frame["result"]
        value = json.loads(result["content"][0]["text"])
        self.assertIs(result["isError"], not value["ok"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], value)
        return value

    async def test_frozen_success_refusal_uncertainty_and_tombstone_never_readmit(self):
        self.seed()
        db = self.store.db
        before = db.total_changes
        with (patch.object(self.service, "_admit", side_effect=AssertionError("duplicate admission")),
              patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected native I/O"))):
            for version in MCP_VERSIONS:
                for profile in (ToolProfile.FULL, ToolProfile.V04_FULL):
                    for key, action, fields, expected in (
                            ("rename", "rename", {"name": "Parser café"}, RENAME),
                            ("archive", "archive", {}, ARCHIVE), ("restore", "restore", {}, RESTORE),
                            ("rename", "rename", {"name": "other"}, "operation_conflict"),
                            ("archive", "restore", {}, "operation_conflict"),
                            ("absent", "archive", {"task_id": "absent"}, "not_found"),
                            ("reject", "archive", {}, "state_conflict"),
                            ("uncertain", "rename", {"name": "maybe"}, "native_timeout"),
                            ("op-archive", "restore", {}, "operation_expired")):
                        with self.subTest(key=key, action=action, profile=profile, version=version):
                            name = "codex_organize"
                            args = {"task_id": "T1", **fields}
                            if profile.legacy:
                                name = "codex_rename" if action == "rename" else "codex_archive"
                                args.update(request_id=key)
                                if action == "restore":
                                    args.update(action="unarchive")
                            else:
                                args.update(operation_id=key, action=action)
                            result = await self.invoke(version, profile, name, args)
                            if isinstance(expected, dict):
                                self.assertEqual(result, tools.result_envelope(expected, operation_id=key,
                                                                              request_id_kind="operation"))
                            else:
                                error = result["error"]
                                self.assertEqual(error["code"], expected)
                                self.assertEqual(error["ids"]["operation_id"], key)
                                self.assertFalse(error["retryable"])
                                self.assertEqual(error["uncertain"], key in ("uncertain", "reject"))
                                if key == "reject":
                                    self.assertIn("reconciliation", error["next_steps"][0])
                                    self.assertIn("uncertain", error["message"])
        self.assertEqual(db.total_changes, before)
        self.assertFalse(self.service.backend.alive)
        self.assertFalse(self.store.claims(include_inactive=True))

    async def test_v040_admission_and_archived_errors_route_only_the_live_advice(self):
        self.seed()
        before = self.store.db.total_changes
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                for name, key, values in (("codex_send", "archived", {"task_id": "T1"}),
                                          ("codex_start", "blocked-start", {"project_id": RENAME["project_id"]})):
                    with self.subTest(name=name, profile=profile, version=version):
                        args = {**values, "prompt": "No work", "operation_id": key}
                        result = await self.invoke(version, profile, name, args)
                        error = result["error"]
                        self.assertEqual(error["code"], "state_conflict" if name == "codex_send" else "workspace_busy")
                        self.assertEqual(error["ids"]["operation_id"], key)
                        self.assertIs(error["uncertain"], name == "codex_start")
                        if profile.base == "core":
                            self.assertEqual(error["next_steps"], [profile.restart])
                            for tool in ("codex_organize", "codex_archive", "codex_delete", "codex_resume"):
                                self.assertNotIn(tool, json.dumps(error))
                        else:
                            target = "codex_archive action=unarchive" if profile.legacy else "codex_organize action=restore"
                            self.assertIn(target + " task_id=T1", error["next_steps"][-1])
                            self.assertIn("new operation_id", error["message"])
                            self.assertIn("confirm_thread_id", error["message"])
                            self.assertNotIn("codex_organize" if profile.legacy else "codex_archive", json.dumps(error))
                            if name == "codex_send":
                                self.assertIn("confirm_thread_id=native-T1", error["message"])
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.store.db.total_changes, before)
