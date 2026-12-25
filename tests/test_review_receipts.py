"""Review operation keys written before cross-target fields were rejected."""

import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import dispatch
from tests.test_result_contract import check_result
from tests.test_service import ServiceHarness


class ReviewReceiptTest(ServiceHarness):
    @classmethod
    def setUpClass(cls):
        baseline = Path(__file__).with_name("fixtures") / "audit-v0.3.0" / "findings.json"
        cls.cases = json.loads(baseline.read_bytes())["6"]["observed"]

    def save(self, key, state, result):
        # Use the captured v0.3.0 fingerprint independently of today's normalization.
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operations(id,fingerprint,state,result,task_id) VALUES (?,?,?,?,'T1')",
                (key, self.cases[key]["receipt_fingerprint"], state, json.dumps(result)))

    @asynccontextmanager
    async def reopened(self):
        await self.service.close()
        self.store.close()
        self.store = Store(self.state)
        self.service = self.new_service()
        changes = self.store.db.total_changes
        with patch.object(self.service, "_admit") as admit, patch.object(self.service.backend, "call") as native:
            yield
            admit.assert_not_called()
            native.assert_not_called()
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_original_results_replay_for_both_aliases_and_changed_arguments_conflict(self):
        saved = {key: {"id": "T1", "status": "running", "thread_id": "H1", "turn_id": "original-" + key}
                 for key in self.cases}
        for key, receipt in saved.items():
            self.save(key, "done", receipt)
        async with self.reopened():
            for key, case in self.cases.items():
                args = {"task_id": "T1", **case["args"]}
                for alias in ({"request_id": key}, {"operation_id": key}, {"request_id": key, "operation_id": key}):
                    with self.subTest(key=key, alias=alias):
                        result = await dispatch(self.service, "codex_review", {**args, **alias})
                        self.assertEqual(result, {**saved[key], "ok": True, "result_version": 1,
                            "operation_id": key, "request_id_kind": "operation"})
                        check_result("codex_review", result)
                        with self.assertRaises(BridgeError) as conflict:
                            await dispatch(self.service, "codex_review", {**args, **alias, "commit": "b" * 40})
                        self.assertEqual(conflict.exception.code, "operation_conflict")
                        self.assertEqual(conflict.exception.ids, {"task_id": "T1", "operation_id": key})

    async def test_rejected_and_uncertain_reviews_keep_their_original_errors(self):
        rejected = BridgeError("Task was busy", code="state_conflict")
        unknown = BridgeError("Review acknowledgement lost", code="native_timeout")
        self.save("branch_plus_instructions", "done",
                  {"operation_rejected": True, "error": str(rejected), "error_data": rejected.as_dict()})
        self.save("default_plus_commit", "uncertain", {"error": str(unknown), "error_data": unknown.as_dict()})
        async with self.reopened():
            for key, previous in (("branch_plus_instructions", rejected), ("default_plus_commit", unknown)):
                with self.subTest(key=key):
                    args = {"task_id": "T1", "request_id": key, **self.cases[key]["args"]}
                    with self.assertRaises(BridgeError) as error:
                        await dispatch(self.service, "codex_review", args)
                    self.assertEqual(error.exception.code, previous.code)
                    self.assertIn(str(previous), str(error.exception))
                    self.assertEqual(error.exception.uncertain, previous.uncertain)
                    self.assertEqual(error.exception.ids, {"task_id": "T1", "operation_id": key})

    async def test_pruned_review_keys_stay_reserved(self):
        key = "default_plus_commit"
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operation_tombstones(id,fingerprint,task_id,expired_at) VALUES (?,?,'T1',1)",
                                  (key, self.cases[key]["receipt_fingerprint"]))
        async with self.reopened():
            for selection in (self.cases[key]["args"], {"target": "commit", **self.cases[key]["args"]}):
                with self.subTest(selection=selection):
                    with self.assertRaises(BridgeError) as expired:
                        await dispatch(self.service, "codex_review", {"task_id": "T1", "operation_id": key, **selection})
                    self.assertEqual(expired.exception.code, "operation_expired")
                    self.assertEqual(expired.exception.ids, {"task_id": "T1", "operation_id": key})
