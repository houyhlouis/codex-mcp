"""Replay an authentic, offline v0.4 import through both frontend names."""

import hashlib
import json
from unittest.mock import patch

from codex_local_mcp import tools
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.store import Store
from tests.test_mcp_errors import call
from tests.test_mcp_modern import TASK_CAPS
from tests.test_service import ServiceHarness


# Unmodified v0.4.0 operations row from release 55498873463dc6eb97123da183c8c443ac9b612a.
# RT-26 used the release's synthetic native-root, private temporary directory,
# fake backend and fixed fixture clock. Its directory no longer exists.
KEY = "original-v04-import"
FINGERPRINT = "efd2a843c0ce7f48cb518a774158ed9964e0b435f44a0242e3aadc240a78e74a"
RECEIPT_SHA256 = "6aac0c5508030e2cfad99253c81e35103a29d3cd2699994c631ab7c5efea73bc"
RECEIPT = (
    '{"id": "f971cdb5-14ef-4d13-9a28-eb9545a501d4", "thread_id": "native-root", "project_id": '
    '"ff619e18-3cd8-5a6b-b906-d818b19ea06c", "project": "/tmp/cmcp-routing-hcy77dyn/parser", "model": "test-model",'
    ' "effort": "medium", "access": "write", "approval_mode": "ask", "collaboration_mode": "default", "status": '
    '"idle", "archived": false, "turn_id": null, "summary": "", "commands": [], "files": [], "plan": [], "usage": '
    'null, "created_at": 1764028800.0, "name": "Parser investigation", "projection_turn_id": null, "turn_status": '
    'null, "evidence_complete": false, "evidence_gaps": ["recovery"], "native_cwd": '
    '"/tmp/cmcp-routing-hcy77dyn/parser", "verified_generation": 1, "native_permission_profile": '
    '"local_mcp_write_f432bdeb0de3", "native_approval_policy": "on-request", "approvals_reviewer": "user", '
    '"can_accept_direct_input": true, "native_status": {"type": "idle"}, "session_id": "native-root", "updated_at":'
    ' 1764028800.0, "turn_start": null, "revision": 4, "diff": "", "error": null, "active_settings": {}, '
    '"last_automatic_review": null, "recovered_turn_status": null, "projection_sources": {}, "process_state": '
    '{"os_process_check": {"available": false, "reason": "disabled", "processes_total": null, "pids": [], '
    '"truncated": false, "checked_at": 1764028800.0}}, "family_usage": {"active_seconds": 0, "turns": 0, '
    '"native_turns": 0, "tokens": null, "output_bytes": {"journal": 113, "artifacts": 0, "total": 113}, "complete":'
    ' false, "gaps": ["inherited_history_not_counted", "inherited_token_baseline_unknown", "native_evidence_gap", '
    '"tokens_not_reported"], "reserved_turns": 0, "children": 0, "reserved_children": 0, "native_limit_violations":'
    ' [], "native_goal_budgets": [], "native_goal_budgets_truncated": false, "token_budget_preference": '
    '"family_soft_limit"}, "budget": {}, "budget_stop": null, "pending_requests": [], '
    '"pending_requests_next_cursor": null, "pending_requests_has_more": false, "pending_requests_total": 0, "view":'
    ' "default", "family_status": "idle", "subagents": [], "subagents_next_offset": null, "workspace_claims": [], '
    '"workspace_claims_next_offset": null, "workspace_claims_total": 0, "workspace_reserved": false, '
    '"event_cursor": 2}'
)
DETAILS = '{"tool": "codex_sessions", "arguments": {"action": "import"}, "operation_outcome": {"acknowledgement": "acknowledged", "error_code": null}}'


class ImportReplayTest(ServiceHarness):
    async def exchange(self, config, method, *, name, args):
        self.assertEqual((method, name), ("tool", "codex_sessions"))
        return await tools.dispatch(self.service, name, args)

    async def invoke(self, version, profile, name, values):
        reply, starts, sends = await call(version, {"name": name, "arguments": values},
            profile=profile, exchange=self.exchange, caps=TASK_CAPS)
        self.assertEqual((starts, sends), (1, 1))
        result = reply["result"]
        self.assertNotIn("taskId", result)
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
        self.assertEqual(result["isError"], not body["ok"])
        return body

    async def test_saved_import_conflicts_uncertainty_and_tombstone_across_profiles(self):
        self.assertEqual(hashlib.sha256(RECEIPT.encode()).hexdigest(), RECEIPT_SHA256)
        original = json.loads(RECEIPT)
        arguments = {"project_id": original["project_id"], "thread_id": "native-root", "confirm_stopped": True}
        payload = [KEY, FINGERPRINT, "done", RECEIPT, original["id"]]
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operations VALUES (?,?,?,?,?)", payload)
            self.store.db.execute("INSERT INTO operation_details VALUES (?,NULL,'codex_sessions',1764028800,?)", (KEY, DETAILS))
        await self.service.close()
        self.store.close()
        self.store = Store(self.state)
        self.service = self.new_service()
        expected = {**original, "operation_id": KEY, "request_id_kind": "operation", "ok": True, "result_version": 1}
        routes = [("full", "codex_import", {**arguments, "operation_id": KEY})]
        for spelling in ({"request_id": KEY}, {"operation_id": KEY}, {"request_id": KEY, "operation_id": KEY}):
            routes.append(("v0.4-full", "codex_sessions", {**arguments, "action": "import", **spelling}))
        with (patch.object(self.service, "_admit", side_effect=AssertionError("admitted a retry")),
              patch.object(self.service, "sessions", side_effect=AssertionError("re-imported")),
              patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected native I/O"))):
            for state in ("done", "uncertain", "expired"):
                with self.store.transaction():
                    if state == "uncertain":
                        self.store.db.execute("UPDATE operations SET state='uncertain',result=NULL WHERE id=?", (KEY,))
                    if state == "expired":
                        self.store.db.execute("INSERT INTO operation_tombstones VALUES (?,?,?,1)", (KEY, FINGERPRINT, original["id"]))
                        self.store.db.execute("DELETE FROM operations WHERE id=?", (KEY,))
                changes = self.store.db.total_changes
                for version in MCP_VERSIONS:
                    for profile, name, values in routes:
                        with self.subTest(version=version, name=name, state=state, spelling=list(values)):
                            replay = await self.invoke(version, profile, name, values)
                            if state == "done":
                                self.assertEqual(replay, expected)
                            else:
                                error = replay["error"]
                                self.assertEqual(error["code"], "operation_" + state)
                                self.assertEqual(error["ids"]["operation_id"], KEY)
                                self.assertEqual(error["uncertain"], state == "uncertain")
                            changed = await self.invoke(version, profile, name, {**values, "archived": True})
                            self.assertEqual(changed["error"]["code"],
                                "operation_expired" if state == "expired" else "operation_conflict")
                self.assertEqual(self.store.db.total_changes, changes)
                if state == "done":
                    row, = self.store.db.execute("SELECT * FROM operations WHERE id=?", (KEY,))
                    self.assertEqual(list(row), payload)
        self.assertEqual(self.store.all("projects"), [])
        self.assertEqual(self.store.all("tasks"), [])
        self.assertFalse(self.service.backend.alive)
