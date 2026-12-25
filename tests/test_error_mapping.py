"""Complete dispatch and MCP error envelopes, including same-key retries."""

import asyncio
import json
import unittest
from unittest.mock import patch

from codex_local_mcp import mcp
from codex_local_mcp.backend import OptionalCapabilityUnavailable
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, dispatch, error_envelope
from tests.test_service import ServiceHarness


def failure(code, message, step, ids, *, retryable=False, uncertain=False, **extra):
    return {"result_version": 1, "ok": False, "error": {
        "code": code, "message": message, "retryable": retryable, "uncertain": uncertain,
        "next_steps": [step], "ids": ids, **extra}}


class ExceptionCodeTest(unittest.TestCase):
    def test_exception_codes_and_bridge_error_passthrough(self):
        from codex_local_mcp.security import exception_code

        bridge = BridgeError("already classified", code="stale_turn", ids={"task_id": "original"},
                            next_steps=["custom step"], details={"revision": 7})
        for exc, code in ((TimeoutError(), "native_timeout"), (asyncio.TimeoutError(), "native_timeout"),
                          (ConnectionRefusedError(), "transport_unavailable"), (OSError(), "transport_unavailable"),
                          (ValueError(), "internal_error"), (bridge, "stale_turn")):
            with self.subTest(exc=type(exc)):
                self.assertEqual(exception_code(exc), code)
        self.assertEqual(error_envelope(bridge), failure("stale_turn", "already classified",
                         "custom step", {"task_id": "original"}, revision=7))


class ToolErrorTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.task_id = (await self.start_task("hold"))["id"]

    def read_and_mutation(self, key):
        read_ids = {"task_id": self.task_id}
        mutation_ids = {**read_ids, "operation_id": key}
        return (("codex_skills", "skills/list", read_ids, read_ids),
                ("codex_rename", "thread/name/set", {**mutation_ids, "name": "renamed"}, mutation_ids))

    async def check_failure(self, name, args, expected, kind=BridgeError):
        with self.assertRaises(kind) as caught:
            await dispatch(self.service, name, args)
        direct = expected
        if not isinstance(caught.exception, BridgeError):
            # Dispatch re-raises raw failures before tool identities are attached.
            direct = {**expected, "error": {**expected["error"], "ids": {}, "retryable": False}}
        self.assertEqual(error_envelope(caught.exception), direct)
        self.assertEqual(mcp.tool_failure(caught.exception, name, arguments(name, args)), expected)

    async def check_native_retry(self, name, args, first, repeat=None, kind=BridgeError):
        backend = self.service.backend
        with patch.object(backend, "call", wraps=backend.call) as native:
            await self.check_failure(name, args, first, kind)
            await self.check_failure(name, args, repeat or first, kind)
        # Reads run again. Mutations reuse the first operation's stored failure.
        self.assertEqual(native.await_count, 1 if "operation_id" in args else 2)

    async def test_native_timeout_before_write(self):
        with patch("codex_local_mcp.backend.NATIVE_RPC_TIMEOUT", 0):
            for name, _, args, ids in self.read_and_mutation("pre-write"):
                with self.subTest(tool=name):
                    expected = failure("native_timeout", "Codex native message timed out before it was sent",
                        "Refresh task or request state before retrying", ids, retryable=True)
                    await self.check_native_retry(name, args, expected)

    async def test_native_timeout_after_write(self):
        backend = self.service.backend
        send = backend.send

        async def lose_reply(message, **kwargs):
            # Send the real frame to the fake Codex, then expire its reply waiter.
            waiter = backend.pending.pop(message["id"])
            await send(message, **kwargs)
            waiter.set_exception(TimeoutError())

        with patch.object(backend, "send", lose_reply):
            for name, method, args, ids in self.read_and_mutation("lost-ack"):
                with self.subTest(tool=name):
                    step = "Inspect codex_get and codex_history; do not blindly retry"
                    message = f"Codex {method} response timed out; action outcome may be uncertain. Do not blindly retry"
                    expected = failure("native_timeout", message, step, ids,
                                       retryable=name == "codex_skills", uncertain=True)
                    repeat = expected
                    if name == "codex_rename":
                        cached = (f"Previous operation with this operation_id is uncertain (it failed with: {message}). "
                                  f"Inspect task {self.task_id} and its events, then use a new operation_id if more work is needed")
                        repeat = failure("native_timeout", cached, step, ids, uncertain=True)
                    await self.check_native_retry(name, args, expected, repeat)

    async def test_explicit_rejection(self):
        ids = {"task_id": self.task_id}
        step = "Correct the arguments before calling again"
        for _ in range(2):
            await self.check_failure("codex_requests", {**ids, "cursor": "bad"},
                                     failure("invalid_arguments", "Invalid pending-request cursor", step, ids))
        ids.update(before_turn_id="earlier", operation_id="refused-revert")
        expected = failure("invalid_arguments", "Confirm that this removes conversation history, not filesystem changes",
                           step, ids)
        args = {**ids, "confirm_history_only": False}
        with patch.object(self.service, "revert", wraps=self.service.revert) as revert:
            for _ in range(2):
                await self.check_failure("codex_revert", args, expected)
            revert.assert_not_awaited()
            key = ids["operation_id"]
            self.assertIsNone(self.store.db.execute("SELECT 1 FROM operations WHERE id=?", (key,)).fetchone())
            # An older broker could reach the service guard and save a
            # rejection. Replay that exact error without a second control.
            private = arguments("codex_revert", args)
            with self.assertRaises(BridgeError) as old:
                await self.service.operation(key, "codex_revert", private, lambda: self.service.revert(
                    self.task_id, ids["before_turn_id"], False))
            self.assertEqual(str(old.exception), expected["error"]["message"])
            for _ in range(2):
                await self.check_failure("codex_revert", args, expected)
        revert.assert_awaited_once()

    async def test_optional_method_unavailable(self):
        version = "codex-cli 0.167.0"
        step = "Use another supported control, or install a tested Codex version and restart the broker"
        for name, method, args, ids in self.read_and_mutation("unavailable"):
            with self.subTest(tool=name):
                self.service.backend.unavailable_methods.add(method)
                expected = failure("optional_native_capability_unavailable",
                    f"optional_native_capability_unavailable: {method} is unavailable in {version}. {step}",
                    "Use another supported control or install a tested Codex version and restart", ids,
                    method=method, codex_version=version, next_step=step)
                await self.check_native_retry(name, args, expected, kind=OptionalCapabilityUnavailable)

    async def test_raw_oserror_during_admission(self):
        ids = {"task_id": self.task_id, "operation_id": "admission"}
        args = {**ids, "name": "renamed"}
        message = "fixture admission failed"
        cached = failure("internal_error", message,
                         "Inspect codex_status, codex_get and codex_events before repeating a mutation", ids)
        with patch.object(self.service, "_admit", side_effect=OSError(message)) as admit:
            for _ in range(2):
                await self.check_failure("codex_rename", args, cached)
        admit.assert_called_once()
        row = self.store.db.execute("SELECT state, result FROM operations WHERE id=?", (ids["operation_id"],)).fetchone()
        self.assertEqual(row["state"], "done")
        self.assertEqual(json.loads(row["result"]), {"operation_rejected": True, "error": message,
                         "error_data": {**cached["error"], "ids": {}}})

    async def test_empty_raw_worker_error_uses_type_name_in_stored_message(self):
        ids = {"task_id": self.task_id, "operation_id": "raw-worker"}
        args = {**ids, "name": "renamed"}
        step = "Reconnect and inspect codex_get; use codex_resume to reconcile"
        expected = failure("transport_unavailable", "OSError", step, ids)
        with (patch.object(self.service.backend, "call", side_effect=OSError()) as native,
              patch.object(self.service.backend.process.stdin, "write") as write):
            for _ in range(2):
                await self.check_failure("codex_rename", args, expected)
        write.assert_not_called()
        native.assert_awaited_once()
        row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (ids["operation_id"],)).fetchone()
        self.assertEqual(row["state"], "done")
        self.assertEqual(json.loads(row["result"]), {"operation_rejected": True, "error": "OSError",
                                                      "error_data": {**expected["error"], "ids": {}}})

    async def test_existing_ids_and_redaction_order(self):
        args = {"task_id": "caller", "kind": "items", "turn_id": "password=fixture"}
        step = "Reconnect and inspect codex_get; use codex_resume to reconcile"

        def disconnected():
            return BridgeError("disconnected", code="transport_unavailable", ids={"task_id": "owner"})

        with patch.object(self.service, "history", side_effect=disconnected()):
            await self.check_failure("codex_history", args, failure("transport_unavailable", "disconnected",
                step, {"task_id": "owner", "turn_id": "[REDACTED]"}, retryable=True, uncertain=True))
        # Adapter-supplied ids need the same redaction as ids from the broker.
        exc = disconnected()
        self.assertEqual(mcp.tool_failure(exc, "codex_history", args), failure("transport_unavailable", "disconnected",
            step, {"task_id": "owner", "turn_id": "[REDACTED]"}, retryable=True, uncertain=True))
        self.assertFalse(exc.retryable)
        self.assertEqual(exc.ids, {"task_id": "owner"})

    async def test_pending_request_aliases(self):
        ids = {"pending_request_id": "unknown"}
        expected = failure("not_found", "Unknown request id", "Refresh codex_list, codex_requests or codex_projects", ids)
        for name, args in (("codex_respond", {**ids, "response": {"decision": "decline"}}), ("codex_review_request", ids)):
            with self.subTest(tool=name):
                await self.check_failure(name, args, expected)
                exc = BridgeError("Unknown request id", code="not_found")
                self.assertEqual(mcp.tool_failure(exc, name, arguments(name, args)), expected)
