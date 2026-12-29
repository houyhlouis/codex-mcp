"""Reject conflicting selectors before service work, preserving stored outcomes."""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, dispatch
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_schema
from tests.test_service import ServiceHarness


class SelectorValidationTest(ServiceHarness):
    async def check_refusal(self, name, args, message, code="invalid_arguments"):
        db = self.store.db
        changes = db.total_changes
        operations = list(db.execute("SELECT * FROM operations ORDER BY id"))
        claims = self.store.claims(include_inactive=True)
        method = name.removeprefix("codex_")
        with (patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native,
              patch.object(self.service, "operation", wraps=self.service.operation) as operation,
              patch.object(self.service, method, wraps=getattr(self.service, method)) as control):
            with self.assertRaises(BridgeError) as refused:
                await dispatch(self.service, name, args)
            self.assertEqual((refused.exception.code, str(refused.exception)), (code, message))
            for key in ("task_id", "expected_turn_id", "operation_id"):
                if key in args:
                    self.assertEqual(refused.exception.ids[key], args[key])
            native.assert_not_called()
            operation.assert_not_called()
            control.assert_not_called()
        self.assertEqual(db.total_changes, changes)
        self.assertEqual(list(db.execute("SELECT * FROM operations ORDER BY id")), operations)
        self.assertEqual(self.store.claims(include_inactive=True), claims)

    async def test_project_selectors_and_import_confirmation(self):
        path = self.root / "unregistered"
        path.mkdir()
        for selectors in ({}, {"workdir": str(path), "project_id": "P"}):
            for name, fields in (("codex_start", {"prompt": "Start", "operation_id": "start"}),
                                 ("codex_sessions", {"action": "list"}),
                                 ("codex_sessions", {"action": "import", "operation_id": "import",
                                                     "thread_id": "native", "confirm_stopped": True})):
                with self.subTest(name=name, fields=fields, selectors=selectors):
                    await self.check_refusal(name, {**fields, **selectors},
                        "Supply exactly one existing workdir or selected project_id")
        await self.check_refusal("codex_sessions", {"action": "import", "workdir": str(path), "thread_id": "native",
            "confirm_stopped": False, "operation_id": "import"},
            "Confirm that this conversation is stopped in other Codex clients before importing it")
        self.assertFalse(self.store.all("projects"))

    async def test_steer_validates_before_reading_files_or_copying_images(self):
        task = await self.start_task("hold")
        (Path(task["project"]) / "image.png").write_bytes(b"fixture image")
        fields = {"task_id": task["id"], "mode": "steer", "prompt": "Adjust", "operation_id": "steer",
                  "context_files": ["missing.md"], "images": ["image.png"], "skills": ["fixture-skill"]}
        await self.check_refusal("codex_send", fields, "Steering requires the current active expected_turn_id", "stale_turn")
        for option in ({"model": "small"}, {"effort": "high"}, {"output_schema": {"type": "object"}}):
            with self.subTest(option=option):
                await self.check_refusal("codex_send", {**fields, "expected_turn_id": task["turn_id"], **option},
                    "Change model/effort on a follow-up turn, not during steering", "state_conflict")
        self.assertFalse((self.state / "images").exists())

    async def test_outcome_selectors_and_record_limits(self):
        task = await self.start_task("hold")
        identity = task["id"]
        fields = {"task_id": identity, "view": "outcome"}
        await self.check_refusal("codex_events", {**fields, "task_ids": [identity]},
            "Use task_id or between 1 and 50 task_ids for outcome observation")
        for selector in ({"task_id": identity}, {"task_ids": [identity]}):
            with self.subTest(selector=selector):
                await self.check_refusal("codex_events", {**selector, "view": "outcome", "tasks_offset": 1},
                    "tasks_offset applies only to outcome observation without task_id or task_ids")
                await self.check_refusal("codex_events", {**selector, "view": "outcome", "cursors": {"other": "cursor"}},
                    "Outcome cursors must name only the selected task_ids")
        for view, message in (("result", "Result record limit must be between 1 and 200"),
                              ("permissions", "Permission receipt limit must be between 1 and 200")):
            with self.subTest(view=view):
                await self.check_refusal("codex_get", {"task_id": identity, "view": view, "limit": 201}, message)

    async def test_outcome_retry_omits_even_zero_journal_fields_and_reuses_each_task_token(self):
        name = "codex_events"
        task_id = (await self.start_task("hold"))["id"]
        selection = {"view": "outcome", "task_id": task_id, "include_descendants": False}
        first = await dispatch(self.service, name, selection)
        self.assertEqual(set(first["cursors"]), {task_id})
        fields = ("after", "event_seq", "event_offset")

        async def execute(config, method, *, name, args):
            self.assertFalse(set(fields) & args.keys())
            return await dispatch(self.service, name, args)

        for profile in ("full", "core"):
            for version in MCP_VERSIONS:
                schema = next(t["inputSchema"] for t in catalog_for(version, profile) if t["name"] == name)
                validator = Draft202012Validator(schema) if Draft202012Validator else None
                for field in fields:
                    for value in (None, 0, 1):
                        with self.subTest(profile=profile, version=version, field=field, value=value):
                            valid = {**selection, "cursors": first["cursors"]}
                            args = dict(valid)
                            if value is not None:
                                args[field] = value
                                if validator:
                                    self.assertFalse(validator.is_valid(args))
                                frame, starts, calls = await call(version, {"name": name, "arguments": args},
                                                                  profile=profile, exchange=execute)
                                self.assertEqual((starts, calls), (0, 0))
                                failure = (frame["error"]["data"] if "error" in frame
                                           else json.loads(frame["result"]["content"][0]["text"]))
                                error = failure["error"]
                                self.assertEqual(error["code"], "invalid_arguments")
                                self.assertIn("omit after, event_seq and event_offset", error["message"])
                                self.assertIn("per-task tokens in cursors", error["message"])
                                self.assertEqual(error["omit_fields"], list(fields))
                                self.assertNotIn(first["cursors"][task_id], json.dumps(error))
                                args = {k: v for k, v in args.items() if k not in error["omit_fields"]}
                            self.assertEqual(args, valid)
                            check_schema(args, schema)
                            frame, starts, calls = await call(version, {"name": name, "arguments": args},
                                                              profile=profile, exchange=execute)
                            self.assertEqual((starts, calls), (1, 1))
                            page = json.loads(frame["result"]["content"][0]["text"])
                            self.assertTrue(page["ok"])
                            self.assertEqual(page["view"], "outcome")
                            self.assertEqual(set(page["cursors"]), {task_id})

    async def test_review_targets_and_reorder_validate_before_loading_conversation(self):
        task = await self.until((await self.start_task())["id"], ("completed",))
        self.service.loaded.discard(task["id"])
        fields = {"task_id": task["id"], "operation_id": "bad-action"}
        for target, message in (("baseBranch", "Base branch is required"), ("commit", "Commit is required"),
                                ("custom", "Review instructions are required")):
            with self.subTest(target=target):
                await self.check_refusal("codex_review", {**fields, "target": target}, message)
        for ordered in ([], ["queued", "queued"]):
            with self.subTest(ordered=ordered):
                await self.check_refusal("codex_queue", {**fields, "action": "reorder", "ordered_ids": ordered},
                    "Provide a nonempty list of unique ordered_ids")
        self.assertNotIn(task["id"], self.service.loaded)

    async def test_review_rejects_extra_fields_and_accepts_corrected_key_once(self):
        task = await self.until((await self.start_task())["id"], ("completed",))
        sha = "a" * 40
        cases = (
            ({}, {"type": "uncommittedChanges"}),
            ({"target": "uncommittedChanges"}, {"type": "uncommittedChanges"}),
            ({"target": "baseBranch", "branch": "main"}, {"type": "baseBranch", "branch": "main"}),
            ({"target": "commit", "commit": sha}, {"type": "commit", "sha": sha}),
            ({"target": "custom", "instructions": "Inspect errors"}, {"type": "custom", "instructions": "Inspect errors"}),
        )
        for index, (selection, expected) in enumerate(cases):
            key = f"review-{index}"
            fields = {"task_id": task["id"], **selection}
            aliases = ({"operation_id": key}, {"request_id": key}, {"operation_id": key, "request_id": key})
            for field, value in (("branch", "main"), ("commit", sha), ("instructions", "Inspect errors")):
                if field in selection:
                    continue
                for alias in aliases:
                    with self.subTest(selection=selection, extra=field, alias=alias):
                        await self.check_refusal("codex_review", {**fields, **alias, field: value},
                            f"codex_review target={expected['type']}: argument {field} does not apply")
            with (self.subTest(selection=selection),
                  patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native):
                args = {**fields, "operation_id": key}
                saved = await dispatch(self.service, "codex_review", args)
                self.assertTrue(saved["ok"])
                self.assertEqual((saved["operation_id"], saved["request_id_kind"]), (key, "operation"))
                for alias in aliases:
                    self.assertEqual(await dispatch(self.service, "codex_review", {**fields, **alias}), saved)
                with self.assertRaises(BridgeError) as changed:
                    await dispatch(self.service, "codex_review", {**args, "commit": "b" * 40})
                self.assertEqual(changed.exception.code, "operation_conflict")
                params, = [call.args[1] for call in native.await_args_list if call.args[0] == "review/start"]
                self.assertEqual(params, {"threadId": task["thread_id"], "target": expected, "delivery": "inline"})
                await self.until(task["id"], ("completed",))

    async def test_old_operation_id_retains_conflict_uncertainty_and_expiry(self):
        fields = {"prompt": "Start", "operation_id": "old"}
        args = arguments("codex_start", fields)
        fingerprint = self.service.operation_fingerprint("codex_start", args)
        message = "Supply exactly one existing workdir or selected project_id"
        previous = {"error": message, "error_data": BridgeError(message, code="invalid_arguments").as_dict()}
        db = self.store.db
        db.execute("INSERT INTO operations(id,fingerprint,state,result) VALUES (?,?,?,?)",
                   ("old", fingerprint, "uncertain", json.dumps(previous)))
        with patch.object(self.service.backend, "call") as native:
            changes = db.total_changes
            with self.assertRaises(BridgeError) as previous_error:
                await dispatch(self.service, "codex_start", fields)
            self.assertIn("Previous operation with this operation_id is uncertain", str(previous_error.exception))
            with self.assertRaises(BridgeError) as conflict:
                await dispatch(self.service, "codex_start", {**fields, "prompt": "Different"})
            self.assertEqual(conflict.exception.code, "operation_conflict")
            self.assertEqual(db.total_changes, changes)
            db.execute("INSERT INTO operation_tombstones VALUES (?,?,?,?)", ("expired", fingerprint, None, 0))
            changes = db.total_changes
            with self.assertRaises(BridgeError) as expired:
                await dispatch(self.service, "codex_start", {**fields, "operation_id": "expired"})
            self.assertEqual(expired.exception.code, "operation_expired")
            self.assertEqual(db.total_changes, changes)
            native.assert_not_called()

    async def test_accepted_steer_and_follow_up_options(self):
        task = await self.start_task("hold")
        fields = {"task_id": task["id"], "prompt": "Continue"}
        steering = {**fields, "mode": "steer", "expected_turn_id": task["turn_id"], "operation_id": "steer"}
        await self.check_refusal("codex_send", {**steering, "output_schema": {}},
            "Change model/effort on a follow-up turn, not during steering", "state_conflict")
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
            steer = await dispatch(self.service, "codex_send", steering)
            self.assertEqual(await dispatch(self.service, "codex_send", steering), steer)
            self.assertEqual(steer["turn_id"], task["turn_id"])
            params, = [call.args[1] for call in native.await_args_list if call.args[0] == "turn/steer"]
            self.assertNotIn("outputSchema", params)
        await self.service.interrupt(task["id"], task["turn_id"])
        await self.until(task["id"], ("interrupted",))
        following = {**fields, "mode": "follow_up", "operation_id": "follow"}
        await self.check_refusal("codex_send", {**following, "expected_turn_id": "ignored"},
            "codex_send mode=follow_up: argument expected_turn_id does not apply")
        follow = await dispatch(self.service, "codex_send", following)
        self.assertNotEqual(follow["turn_id"], task["turn_id"])

    async def test_previously_ignored_send_options_replay_the_original_native_receipt(self):
        task = await self.start_task("hold")
        fields = {"task_id": task["id"], "prompt": "Continue"}

        async def original(key, **options):
            # Exercise the exact service boundary used before static selector
            # checks. The redundant option must still participate in identity.
            control = {**fields, **options}
            private = {**control, "request_id": key}
            saved = await self.service.operation(key, "codex_send", private, lambda: self.service.send(**control))
            row = self.store.db.execute("SELECT * FROM operations WHERE id=?", (key,)).fetchone()
            expected = hashlib.sha256(json.dumps(["codex_send", private], sort_keys=True).encode()).hexdigest()
            self.assertEqual((row["state"], row["fingerprint"]), ("done", expected))
            with (patch.object(self.service, "_admit", side_effect=AssertionError("retry admitted")),
                  patch.object(self.service, "send", side_effect=AssertionError("send repeated"))):
                for alias in ("operation_id", "request_id"):
                    retry = {**control, alias: key}
                    replay = await dispatch(self.service, "codex_send", retry)
                    self.assertEqual((replay["id"], replay["turn_id"], replay["operation_id"]),
                                     (task["id"], saved["turn_id"], key))
                    with self.assertRaises(BridgeError) as changed:
                        await dispatch(self.service, "codex_send", {**retry, "prompt": "Different"})
                    self.assertEqual(changed.exception.code, "operation_conflict")
            return saved

        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native:
            steer = await original("legacy-steer", mode="steer", expected_turn_id=task["turn_id"], output_schema={})
            self.assertEqual(steer["turn_id"], task["turn_id"])
            params, = [call.args[1] for call in native.await_args_list if call.args[0] == "turn/steer"]
            self.assertNotIn("outputSchema", params)
            await self.service.interrupt(task["id"], task["turn_id"])
            await self.until(task["id"], ("interrupted",))
            follow = await original("legacy-follow", mode="follow_up", expected_turn_id="ignored")
            self.assertNotEqual(follow["turn_id"], task["turn_id"])
            self.assertEqual(sum(call.args[0] == "turn/start" for call in native.await_args_list), 1)

    async def test_request_paging_and_extra_proposal_hash_remain_accepted(self):
        task = await self.start_task("parent")
        waiting = await self.until(task["id"], ("waiting",))
        request, = waiting["pending_requests"]
        fields = {"pending_request_id": request["id"]}
        first = await dispatch(self.service, "codex_review_request", {**fields, "offset": 0, "limit": 1})
        self.assertEqual(first["next_offset"], 1)
        answer = await dispatch(self.service, "codex_respond", {**fields, "response": {"text": "Use SQLite."},
            "proposal_hash": "unused"})
        self.assertTrue(answer["ok"])
