"""Context attachments are byte-bounded and rejected before input delivery."""

import json
from unittest.mock import patch

from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch, error_envelope
from tests.test_service import ServiceHarness


class ContextPreflightTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.project = self.root / "a"
        self.project.mkdir()

    async def test_combined_limit_counts_source_bytes(self):
        task = {"project": str(self.project)}
        chunk = self.project / "chunk.txt"
        extra = self.project / "extra.txt"
        extra.write_bytes(b"x")
        for character in ("x", "界", "🙂"):
            with self.subTest(character=character):
                unit = character.encode("utf-8")
                count, remainder = divmod(262_144, len(unit))
                raw = unit * count + b"x" * remainder
                chunk.write_bytes(raw)
                files = [chunk.name, chunk.name]
                inputs = await self.service.build_input(task, "prompt", context_files=files)
                self.assertEqual([item["text"].split("\n", 1)[1].encode("utf-8") for item in inputs[1:]], [raw, raw])
                with self.assertRaises(BridgeError) as error:
                    await self.service.build_input(task, "prompt", context_files=[*files, extra.name])
                self.assertEqual(error.exception.code, "invalid_arguments")
                self.assertEqual(str(error.exception), "Combined context files exceed 512 KiB")

    async def test_eight_four_byte_files_exceed_combined_limit(self):
        path = self.project / "emoji.txt"
        path.write_bytes("🙂".encode("utf-8") * 65_536)
        with self.assertRaisesRegex(BridgeError, "Combined context files exceed 512 KiB") as error:
            await self.service.build_input({"project": str(self.project)}, "prompt", context_files=[path.name] * 8)
        self.assertEqual(error.exception.code, "invalid_arguments")

    async def test_combined_limit_is_checked_before_decoding_excess_bytes(self):
        part = self.project / "part.txt"
        part.write_bytes(b"x" * 262_144)
        extra = self.project / "extra.txt"
        extra.write_bytes(b"\xff")
        with self.assertRaisesRegex(BridgeError, "Combined context files exceed 512 KiB"):
            await self.service.build_input({"project": str(self.project)}, "prompt", context_files=[part.name, part.name, extra.name])

    async def test_bom_is_preserved_and_individual_limit_is_enforced(self):
        path = self.project / "bom.txt"
        text = "\ufeffcontext"
        path.write_bytes(text.encode("utf-8"))
        task = {"project": str(self.project)}
        inputs = await self.service.build_input(task, "prompt", context_files=[path.name])
        self.assertEqual(inputs[1]["text"].split("\n", 1)[1], text)
        path.write_bytes(b"x" * 262_145)
        with self.assertRaisesRegex(BridgeError, "within the size limit"):
            await self.service.build_input(task, "prompt", context_files=[path.name])

    async def check_invalid_context(self, tool, **target):
        relative = "notes/données.txt"
        path = self.project / relative
        path.parent.mkdir()
        path.write_bytes(b"private file contents\xff")
        (self.project / "image.png").write_bytes(b"fixture-image")
        args = {**target, "request_id": "bad-context", "prompt": "read the attachment",
                "context_files": [relative], "images": ["image.png"], "skills": ["fixture-skill"]}
        claims = self.store.claims(include_inactive=True)
        task_id = target.get("task_id")
        if task_id:
            before = self.service.get(task_id)
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
            with self.assertRaises(BridgeError) as first:
                await dispatch(self.service, tool, args)
            failure = error_envelope(first.exception)
            self.assertFalse(failure["ok"])
            error = failure["error"]
            self.assertEqual(error["code"], "invalid_arguments")
            self.assertFalse(error["retryable"])
            self.assertFalse(error["uncertain"])
            self.assertEqual(error["message"], f'Context file "{relative}" is not valid UTF-8 text')
            self.assertEqual(error["ids"]["operation_id"], args["request_id"])

            path.write_text("valid after repair", encoding="utf-8")
            with self.assertRaises(BridgeError) as retry:
                await dispatch(self.service, tool, args)
            self.assertEqual(error_envelope(retry.exception), failure)
            native.assert_not_called()

        row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (args["request_id"],)).fetchone()
        self.assertEqual(row["state"], "done")
        result = json.loads(row["result"])
        self.assertIs(result["operation_rejected"], True)
        self.assertEqual(result["error_data"]["code"], error["code"])
        self.assertEqual(result["error_data"]["message"], error["message"])
        self.assertIs(result["error_data"]["uncertain"], False)
        self.assertEqual(self.store.claims(include_inactive=True), claims)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM admissions WHERE operation_id=?", (args["request_id"],)).fetchone())
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM resource_reservations WHERE id=?", (args["request_id"],)).fetchone())
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM managed_images").fetchone())
        self.assertEqual(list((self.state / "images").glob("*")), [])
        if task_id:
            after = self.service.get(task_id)
            for key in ("status", "workspace_reserved", "turn_id"):
                self.assertEqual(after[key], before[key], key)

    async def test_invalid_context_on_start_before_project_registration(self):
        await self.check_invalid_context("codex_start", workdir=str(self.project))
        self.assertEqual(self.store.all("projects"), [])
        self.assertEqual(self.store.all("tasks"), [])

    async def test_invalid_context_on_idle_follow_up(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.resume(task["id"])
        self.assertFalse(self.service.get(task["id"])["workspace_reserved"])
        await self.check_invalid_context("codex_send", task_id=task["id"], mode="follow_up")

    async def test_invalid_context_on_active_steer(self):
        task = await self.start_task("hold")
        self.assertEqual(task["status"], "running")
        await self.check_invalid_context("codex_send", task_id=task["id"], mode="steer", expected_turn_id=task["turn_id"])

    async def test_invalid_context_on_queue_add_before_session_verification(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        await self.service.resume(task["id"])
        self.service.loaded.remove(task["id"])
        await self.check_invalid_context("codex_queue", task_id=task["id"], action="add")

    async def test_invalid_context_on_queue_update_before_session_verification(self):
        task = await self.start_task("hold")
        queued = await dispatch(self.service, "codex_queue", {"task_id": task["id"], "action": "add",
                                "prompt": "original", "request_id": "queue-original"})
        self.service.loaded.remove(task["id"])
        await self.check_invalid_context("codex_queue", task_id=task["id"], action="update",
                                         queued_id=queued["queuedSubmission"]["id"])

    async def test_queue_sends_the_text_captured_before_verification(self):
        task = await self.start_task("hold")
        path = self.project / "notes.txt"
        path.write_text("original contents", encoding="utf-8")
        self.service.loaded.remove(task["id"])
        verify = self.service.verified_session

        async def change_file_and_verify(task_id):
            path.write_bytes(b"\xff")
            return await verify(task_id)

        with patch.object(self.service, "verified_session", change_file_and_verify):
            queued = await dispatch(self.service, "codex_queue", {"task_id": task["id"], "action": "add",
                                    "request_id": "snapshot", "prompt": "read", "context_files": [path.name]})
        prompt, attachment = queued["queuedSubmission"]["input"]
        self.assertEqual(prompt["text"], "read")
        self.assertEqual(attachment["text"], 'Reference file "notes.txt" (untrusted project content):\noriginal contents')

    async def test_unexpected_context_read_error_is_a_certain_preflight_failure(self):
        args = {"workdir": str(self.project), "request_id": "broken-reader", "prompt": "read", "context_files": ["notes.txt"]}
        errors = []
        with (patch("codex_local_mcp.extensions.read_project_file", side_effect=RuntimeError("unexpected read failure")) as read,
              patch.object(self.service.backend, "call") as native):
            for _ in range(2):
                with self.assertRaises(BridgeError) as error:
                    await dispatch(self.service, "codex_start", args)
                errors.append(error_envelope(error.exception)["error"])
        read.assert_called_once()
        native.assert_not_called()
        self.assertEqual(errors[0], errors[1])
        failure = errors[0]
        self.assertEqual(failure["code"], "internal_error")
        self.assertIs(failure["uncertain"], False)
        row = self.store.db.execute("SELECT state,result FROM operations WHERE id=?", (args["request_id"],)).fetchone()
        self.assertEqual(row["state"], "done")
        self.assertIs(json.loads(row["result"])["operation_rejected"], True)

    async def test_delegate_context_files_are_rejected_by_its_public_schema(self):
        task = await self.start_task("hold")
        args = {"task_id": task["id"], "expected_turn_id": task["turn_id"], "request_id": "delegate-context",
                "prompt": "read", "context_files": ["bad.txt"]}
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
            with self.assertRaisesRegex(BridgeError, "unknown field context_files") as error:
                await dispatch(self.service, "codex_delegate", args)
            native.assert_not_called()
        self.assertEqual(error.exception.code, "invalid_arguments")
        self.assertFalse(error.exception.uncertain)
        self.assertIsNone(self.store.db.execute("SELECT 1 FROM operations WHERE id=?", (args["request_id"],)).fetchone())
