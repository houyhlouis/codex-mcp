"""Offline v0.4.0 fault characterizations.

These checks pin the observed defects, so a fix must change the corresponding
assertion to the intended behavior. Keep the historical observations unchanged.
F04–F05 belong to Stage 3. The other session cases belong to Stage 1.
"""

import asyncio
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp.backend import AppServer
from codex_local_mcp.catalog_routes import present_protocol
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer, wait_for
from tests.test_backend_backpressure import MemoryProcess, encoded
from tests.test_service import ServiceHarness


CORPUS = Path(__file__).with_name("fixtures") / "audit-v0.4.0" / "findings-sessions.json"
FINDINGS = json.loads(CORPUS.read_bytes())


class AuditCorpusTest(unittest.TestCase):
    def test_frozen_session_findings(self):
        self.assertEqual(hashlib.sha256(CORPUS.read_bytes()).hexdigest(),
                         "a37eee7dab97df551dde1e8523b29f6f7cfc7812161cf4cd0989c130d2f373af")
        self.assertEqual(set(FINDINGS), {f"F{i:02}" for i in range(1, 9)})
        # The corpus names every case even under a filtered discovery run.
        loader = unittest.TestLoader()
        probes = [f"tests.{Path(__file__).stem}.{cls.__name__}.{method}"
                  for cls in (AuditSessionTest, AuditReplyTest) for method in loader.getTestCaseNames(cls)]
        self.assertCountEqual([test for finding in FINDINGS.values() for test in finding["tests"]], probes)


class AuditReplyTest(unittest.IsolatedAsyncioTestCase):
    async def test_f03_missing_result(self):
        backend = AppServer(None, AsyncMock(), AsyncMock())
        backend.process = MemoryProcess()
        backend.reader_task = asyncio.create_task(backend._read())
        self.addAsyncCleanup(backend.close)

        async def interrupt(reply):
            params = {"threadId": "fixture-thread", "turnId": "fixture-turn"}
            pending = asyncio.create_task(backend.call("turn/interrupt", params, timeout=5))
            request = await asyncio.wait_for(backend.process.stdin.requests.get(), 5)
            self.assertEqual(request["method"], "turn/interrupt")
            self.assertIn(request["id"], backend.pending)
            backend.process.stdout.feed_data(encoded({"id": request["id"], **reply}))
            return await pending

        # An explicit empty result is a valid acknowledgement for this method.
        valid = await interrupt({"result": {}})
        self.assertEqual(valid, {})
        with self.assertRaises(BridgeError) as missing:
            await interrupt({})
        self.assertEqual(missing.exception.code, "native_protocol_incompatible")
        self.assertTrue(missing.exception.uncertain)
        self.assertTrue(backend.alive)
        self.assertFalse(backend.pending)


class AuditSessionTest(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    def permissions(self, task_id):
        return self.service.get(task_id, view="permissions")["permission_view"]

    def writes(self, method):
        return [f["message"]["params"] for f in self.service.backend.frames
                if f["direction"] == "outbound" and f["message"].get("method") == method]

    async def test_f01_resume_identity(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.close()
        self.service = self.new_service()
        self.assertNotIn(task["id"], self.service.loaded)
        call = self.service.backend.call
        foreign = "00000000-0000-4000-8000-000000000001"

        async def substitute(method, params, **kwargs):
            result = await call(method, params, **kwargs)
            if method == "thread/resume":
                self.assertEqual(params["threadId"], task["thread_id"])
                self.assertEqual(result["thread"]["id"], task["thread_id"])
                self.assertNotEqual(result["thread"]["sessionId"], foreign)
                result["thread"].update(id=foreign, sessionId=foreign)
            return result

        with patch.object(self.service.backend, "call", substitute), self.assertRaises(BridgeError) as failure:
            await dispatch(self.service, "codex_resume", {"task_id": task["id"], "operation_id": "resume"})
        self.assertEqual(failure.exception.code, "scope_unverified")
        self.assertEqual(len(self.writes("thread/resume")), 1)
        stored = self.store.get("tasks", task["id"])
        self.assertEqual((stored["thread_id"], stored["session_id"]), (task["thread_id"], task["session_id"]))
        self.assertNotIn(task["id"], self.service.loaded)
        self.assertFalse(self.permissions(task["id"])["effective"]["verified"])
        self.assertTrue(self.store.claims(task_id=task["id"]))
        self.assertEqual(self.writes("turn/start"), [])

    async def check_thread_notification(self, method, **fields):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        before = self.permissions(task["id"])["effective"]
        self.assertTrue(before["verified"])
        self.assertEqual(before["approvals_reviewer"], "user")
        if method == "thread/settings/updated":
            # Required ThreadSettings fields from the 0.180.0 experimental schema.
            fields["threadSettings"] = {
                "model": task["model"], "modelProvider": "test", "cwd": task["project"],
                "approvalPolicy": "on-request", "approvalsReviewer": "auto_review",
                "activePermissionProfile": {"id": before["permission_profile"]},
                "collaborationMode": {"mode": "default", "settings": {"model": task["model"]}},
                "sandboxPolicy": {"type": "readOnly"},
            }
        params = {"threadId": task["thread_id"], **fields}
        cursor = self.store.highwater()
        generation = self.service.backend.generation
        self.service.backend.frames.clear()
        await self.service.on_message({"method": method, "params": params})
        events = self.store.events(cursor, 20, task_id=task["id"])["events"]
        self.assertIn((method, params), [(e["kind"], e["data"]) for e in events])
        after = self.permissions(task["id"])["effective"]
        loaded = task["id"] in self.service.loaded
        sent = await dispatch(self.service, "codex_send", {
            "task_id": task["id"], "prompt": "hold", "mode": "follow_up", "operation_id": "next"})
        self.assertEqual(self.service.backend.generation, generation)
        self.assertEqual(sent["thread_id"], task["thread_id"])
        self.assertNotEqual(sent["turn_id"], task["turn_id"])
        self.assertEqual({
            "loaded": loaded, "verified": after["verified"], "reviewer": after["approvals_reviewer"],
            "resume_writes": len(self.writes("thread/resume")), "turn_writes": len(self.writes("turn/start")),
        }, {"loaded": False, "verified": False, "reviewer": "user", "resume_writes": 1, "turn_writes": 1})
        self.assertTrue(self.permissions(task["id"])["effective"]["verified"])

    async def test_f02_thread_closed(self):
        await self.check_thread_notification("thread/closed")

    async def test_f02_thread_not_loaded(self):
        await self.check_thread_notification("thread/status/changed", status={"type": "notLoaded"})

    async def test_f02_settings_drift(self):
        await self.check_thread_notification("thread/settings/updated")

    async def execution(self, prompt):
        manager = ProtocolTasks(self.service)
        created = await manager.create("codex_start", {
            "workdir": str(self.root), "prompt": prompt, "operation_id": "execution"})
        self.assertEqual(created["resultType"], "task")
        return manager, read_execution(self.store, created["taskId"])

    async def test_f04_terminal_snapshot(self):
        # Hold completion until the initial acknowledgement is durable.
        gate = self.gate_callback("before_output", "item/completed")
        manager, record = await self.execution("echo")
        await gate.wait()
        self.assertEqual((await manager.get(record["id"]))["status"], "working")
        gate.release.set()
        final = await self.until(record["bridge_task_id"], ("completed",))
        self.assertEqual(final["summary"], "Fixture summary: echo")
        poll = await manager.get(record["id"])
        result = poll["result"]["structuredContent"]
        native = result["native_execution"]
        self.assertEqual((native["task_id"], native["thread_id"], native["turn_id"]),
                         (final["id"], final["thread_id"], final["turn_id"]))
        self.assertEqual((poll["status"], native["status"], result["status"], result["turn_status"]),
                         ("completed",) * 4)
        self.assertFalse(poll["result"]["isError"])
        self.assertEqual(result["summary"], final["summary"])
        self.assertEqual(json.loads(poll["result"]["content"][0]["text"]), result)
        evidence = self.store.evidence.result(final["id"], final["turn_id"], result_id=result["result_id"])
        self.assertEqual((result["result_revision"], result["evidence_complete"], result["evidence_gaps"]),
                         (evidence["revision"], evidence["evidence_completeness"]["complete"],
                          evidence["evidence_completeness"]["gaps"]))

    async def test_f05_child_approval(self):
        manager, record = await self.execution("native_children")
        parent_id = record["bridge_task_id"]
        await wait_for(self.service, lambda: self.service.requests(parent_id))
        parent = self.service.get(parent_id)
        request, = parent["pending_requests"]
        child = self.service.get(request["task_id"])
        self.assertTrue(child["native_child"])
        self.assertEqual((child["parent_task_id"], child["status"]), (parent_id, "waiting"))
        self.assertEqual(parent["turn_id"], record["turn_id"])
        self.assertEqual((parent["pending_requests_total"], request["kind"]), (1, "command_approval"))
        for form in (False, True):
            poll = await manager.get(record["id"], form=form)
            self.assertEqual(poll["status"], "input_required" if form else "working")
            self.assertIn("subagent", poll["statusMessage"])
            detail, = poll["_meta"]["codex-local-mcp/pendingRequests"]
            self.assertEqual((detail["task_id"], detail["pending_request_id"]), (child["id"], request["id"]))
            if form:
                issued = poll["inputRequests"][detail["input_key"]]["params"]
                self.assertIn(child["thread_id"], issued["message"])
                self.assertIn("accept", issued["requestedSchema"]["properties"]["decision"]["enum"])
            else:
                self.assertNotIn("inputRequests", poll)
                legacy = present_protocol(poll, "v0.4-full")
                current = present_protocol(poll, "full")
                self.assertIn("codex_review_request mode=details", legacy["statusMessage"])
                self.assertIn("codex_requests view=details", current["statusMessage"])
                self.assertNotIn("codex_review_request", current["statusMessage"])
        # The fake parent awaits its child's job. Declining unblocks both.
        await manager.update(record["id"], {detail["input_key"]: {
            "action": "accept", "content": {"decision": "decline"}}}, form=True)
        await self.until(parent_id, ("completed",))

    async def test_f06_deferred_admission(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        self.store.claim(task["id"], "background", "uncertain", {"reason": "turn_completion"})
        self.service.backend.frames.clear()
        args = {"workdir": task["project"], "prompt": "never sent", "operation_id": "deferred"}
        errors = []
        with patch.object(self.service, "wait_for_reconciliation", side_effect=OSError("offline fault")) as fault:
            for _ in range(2):
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, "codex_start", args)
                errors.append(caught.exception.as_dict())
        fault.assert_awaited_once_with((task["id"],))
        self.assertEqual(errors[0], errors[1])
        row = self.store.db.execute("SELECT state,result FROM operations WHERE id='deferred'").fetchone()
        receipt = json.loads(row["result"])
        self.assertEqual(receipt["error_data"]["message"], "offline fault")
        self.assertEqual({
            "state": row["state"], "operation_rejected": receipt["operation_rejected"],
            "native_starts": len(self.writes("thread/start")) + len(self.writes("turn/start")),
            "first_replay_stored": [[e["code"], e["uncertain"], e["retryable"]]
                                    for e in (*errors, receipt["error_data"])],
        }, {"state": "done", "operation_rejected": True, "native_starts": 0,
            "first_replay_stored": [["transport_unavailable", False, False]] * 3})

    async def test_f07_discovery(self):
        before = self.store.db.total_changes
        listed = await dispatch(self.service, "codex_sessions", {"action": "list", "workdir": str(self.root)})
        self.assertEqual(listed["sessions"], [])
        request, = self.writes("thread/list")
        self.assertEqual(Path(request["cwd"]), self.root)
        self.assertEqual(self.store.all("projects"), [])
        self.assertEqual(self.store.all("tasks"), [])
        self.assertEqual(self.store.db.total_changes, before)

    async def test_f07_active_import(self):
        task = await self.start_task("hold")
        native = await self.service.backend.call("thread/read", {
            "threadId": task["thread_id"], "includeTurns": False})
        self.assertEqual(native["thread"]["status"]["type"], "active")
        before = self.service.task(task["id"])
        for archived in (False, True):
            with self.subTest(archived=archived):
                with self.assertRaises(BridgeError) as caught:
                    await dispatch(self.service, "codex_sessions", {
                        "action": "import", "workdir": task["project"], "thread_id": task["thread_id"],
                        "confirm_stopped": True, "archived": archived, "operation_id": f"import-{archived}"})
                self.assertEqual(caught.exception.code, "state_conflict")
                self.assertFalse(caught.exception.uncertain)
        self.assertEqual(self.store.all("tasks"), [before])
        self.assertEqual(self.writes("thread/resume"), [])

    async def test_f08_unknown_reviewer(self):
        call = self.service.backend.call

        async def substitute(method, params, **kwargs):
            result = await call(method, params, **kwargs)
            if method == "thread/start":
                self.assertNotIn("approvalsReviewer", params)
                result["approvalsReviewer"] = "future_reviewer"
            return result

        with patch.object(self.service.backend, "call", substitute), self.assertRaises(BridgeError) as failure:
            await self.start_task("hold")
        self.assertEqual(failure.exception.code, "scope_unverified")
        task, = self.store.all("tasks")
        self.assertIsNone(task["thread_id"])
        view = self.permissions(task["id"])
        effective = view["effective"]
        self.assertEqual({
            "requested": view["requested"]["approval_mode"], "reviewer": effective["approvals_reviewer"],
            "effective": effective["approval_mode"], "verified": effective["verified"],
            "turn_writes": len(self.writes("turn/start")),
        }, {"requested": "inherit", "reviewer": None, "effective": None, "verified": False, "turn_writes": 0})
