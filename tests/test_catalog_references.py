"""Exercise live discovery, trusted recovery hints and non-executable handoffs."""

import copy
import hashlib
import json
import re
import unittest
from unittest.mock import patch

from codex_local_mcp import catalog_routes, processes, projects
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.operation_contracts import OPERATIONS
from codex_local_mcp.operations import WorkspaceBusy
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.results import error_envelope
from codex_local_mcp.security import BridgeError, FULL_PROFILE_RESTART
from codex_local_mcp.tools import arguments, dispatch, request_summary, validate
from scripts.routing.protocol import load_arms
from tests.test_catalog_clarity import calls
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator
from tests.test_service import ServiceHarness


# Unmodified operations.result from v0.4.0 (5549887), rejecting codex_start
# before dispatch on a queue claim held by "owner". Do not reconstruct this
# body using the current error templates or serializer.
OLD_QUEUE_FINGERPRINT = "b0cb48ddd71fd8ba3a824110d4af73f5561b4050ecca6c697836ea8ed98249b9"
OLD_QUEUE_RESULT = (
    '{"error": "Workspace busy. Blocking workspace claims: task owner [queue=active]. Inspect '
    'codex_get for workspace_claims. For task owner, use codex_queue to list/delete queued entries. '
    'Use codex_resume with a new request_id to re-check native state.", "error_data": '
    '{"blocking_claims": [{"task_id": "owner", "kind": "queue", "state": "active", "revision": 9}], '
    '"blocking_claims_total": 1, "unavailable_methods": [], "pending_admissions": false, '
    '"admissions_total": 0, "code": "workspace_busy", "message": "Workspace busy. Blocking workspace'
    ' claims: task owner [queue=active]. Inspect codex_get for workspace_claims. For task owner, use'
    ' codex_queue to list/delete queued entries. Use codex_resume with a new request_id to re-check '
    'native state.", "retryable": false, "uncertain": false, "next_steps": ["Inspect codex_get '
    'workspace_claims", "codex_queue: list, then delete selected queued_id; task_id=owner", "Use '
    'codex_resume with a new operation_id to re-check native state"], "ids": {"task_ids": ["owner"],'
    ' "family_ids": [], "operation_ids": []}}, "operation_rejected": true}'
)


def names(value):
    return set(re.findall(r"\bcodex_\w+\b", json.dumps(value)))


def inputs(version, profile):
    return {d["name"]: d["inputSchema"] for d in catalog_for(version, profile)}


def validate_input(schema, arguments):
    validate(arguments, schema)
    if Draft202012Validator:
        Draft202012Validator(schema).validate(arguments)


class CatalogReferencesTest(unittest.TestCase):
    def test_nested_references_and_all_examples_resolve_in_every_visible_catalog(self):
        for version in MCP_VERSIONS:
            for profile in ("full", "core"):
                descriptors = catalog_for(version, profile)
                schemas = {d["name"]: d["inputSchema"] for d in descriptors}
                instructions = instructions_for(profile)
                with self.subTest(version=version, profile=profile):
                    # codex_version is a status output field, never a tool.
                    exception = {"codex_version"} if version >= "2025-06-18" else set()
                    self.assertEqual(names(descriptors) - schemas.keys(), exception)
                    self.assertFalse(names(instructions) - schemas.keys())
                    self.assertIn("Answer parent_question (ask_parent) via codex_respond", instructions)
                    for name, values in calls(instructions):
                        validate_input(schemas[name], values)
                    for name, schema in schemas.items():
                        for selector in ToolProfile(profile).operations[name].choices:
                            example = catalog_routes.example(name, selector, profile=profile)
                            ((target, values),) = calls(example)
                            self.assertEqual(target, name)
                            self.assertFalse(names(values) - schemas.keys())
                            validate_input(schema, values)
                for code in BridgeError.CODES:
                    with self.subTest(version=version, profile=profile, code=code):
                        original = error_envelope(BridgeError("native text codex_delete", code=code))
                        before = copy.deepcopy(original)
                        presented = catalog_routes.present_failure(original, profile)
                        self.assertFalse(names(presented["error"]["next_steps"]) - schemas.keys())
                        self.assertEqual(presented["error"]["message"], "native text codex_delete")
                        self.assertEqual(before, original)
                        if code in ("invalid_response", "stale_proposal"):
                            self.assertIn("codex_requests view=details", presented["error"]["next_steps"][0])
                        elif code in ("person_review_required", "human_review_required"):
                            self.assertIn("codex_prompt_human", presented["error"]["next_steps"][0])
                        elif profile == "core" and names(original["error"]["next_steps"]) - schemas.keys():
                            self.assertIn(FULL_PROFILE_RESTART, presented["error"]["next_steps"])

        d = load_arms()["D"]
        surface = {t["name"]: t["inputSchema"] for t in d.tools}
        self.assertEqual(names(d.tools) - surface.keys(), {"codex_version"})
        self.assertFalse(names(d.instructions) - surface.keys())
        for name, values in calls(d.instructions):
            validate_input(surface[name], values)

    def test_untagged_workspace_receipts_use_blocker_metadata_only(self):
        def claim(kind):
            return {"task_id": "A", "kind": kind, "revision": 5, "state": "uncertain",
                    "data": {"unavailable_method": "thread/read"}}

        def untagged(claims, admissions=()):
            original = WorkspaceBusy("Historical issue", blocking_claims=claims,
                                     pending_admissions=bool(admissions), admissions=admissions).as_dict()
            original.pop("recovery_profile", None)
            original.pop("recovery_summary", None)
            return error_envelope(BridgeError.from_dict(original))

        admission = {"family_id": "worktree:project", "operation_id": "operation"}
        for kind in ("queue", "goal", "background", "checkout", "clipped"):
            with self.subTest(kind=kind):
                if kind == "checkout":
                    failure = untagged([], [admission])
                elif kind == "clipped":
                    failure = untagged([claim("turn")] * 32 + [claim("queue")])
                else:
                    failure = untagged([claim(kind)])
                before = copy.deepcopy(failure)
                core = catalog_routes.present_failure(failure, "core")["error"]
                self.assertEqual(core["next_steps"], [FULL_PROFILE_RESTART])
                self.assertFalse(names(core["message"]) - inputs(MCP_VERSIONS[-1], "core").keys())
                self.assertEqual(core, {**before["error"], "message": core["message"], "next_steps": core["next_steps"]})
                if kind == "checkout":
                    self.assertIn("pending admissions", core["message"])
                else:
                    self.assertEqual(core["code"], "workspace_read_unavailable")
                    self.assertTrue(core["uncertain"])
                    self.assertIn("uncertain", core["message"])
                    self.assertIn("could not be verified", core["message"])
                self.assertEqual(catalog_routes.present_failure(failure, "full"), before)
                self.assertEqual(failure, before)

        # A native or historical message can contain an apparent tool even
        # when the structured fields identify no restricted control.
        for failure in (untagged([claim("turn")]), untagged([], [{**admission, "family_id": "ordinary"}]),
                        error_envelope(BridgeError("codex_queue", code="native_rejected"))):
            failure["error"].update(message="codex_terminals", next_steps=["codex_queue"])
            self.assertIs(catalog_routes.present_failure(failure, "core"), failure)

    def test_recovery_link_never_furnishes_a_key_and_cannot_execute_without_one(self):
        for name, operation in OPERATIONS.items():
            for selector, choice in operation.choices.items():
                if not choice.keyed:
                    continue
                with self.subTest(tool=name, selector=selector):
                    values = {k: v for k, v in choice.example.items() if k != "operation_id"}
                    reference = catalog_routes.step(name, values)
                    self.assertIs(reference["requires_new_operation_id"], True)
                    self.assertEqual(reference["arguments"], values)
                    with self.assertRaises(BridgeError):
                        validate(values, operation.input_schema())
                    for key in ("operation_id", "request_id"):
                        with self.assertRaises(ValueError):
                            catalog_routes.step(name, {**values, key: "no implicit approval"})

    def test_native_content_and_receipts_with_tool_shaped_keys_are_not_instructions(self):
        opaque = {"tool": "codex_delete", "arguments": {"task_id": "T"}, "message": "codex_goal"}
        report = {"operations": [{"requested": opaque, "cached_result": opaque}],
                  "native": {"next_steps": [opaque]}, "next_steps": [
                      catalog_routes.step("codex_archive", {"action": "unarchive", "task_id": "T"})]}
        result = {"reconciliation": report, "result": {"next_steps": [opaque]}, "input": opaque}
        before = copy.deepcopy(result)
        projected = catalog_routes.present_result("codex_resume", result, "core")
        self.assertEqual(projected["reconciliation"]["next_steps"][0]["handoff"], "full")
        self.assertEqual(projected["result"], before["result"])
        for key in ("operations", "native"):
            self.assertEqual(projected["reconciliation"][key], before["reconciliation"][key])
        self.assertIs(catalog_routes.present_result("codex_history", result, "core"), result)
        self.assertIs(catalog_routes.present_result("codex_get", result, "core"), result)
        self.assertIs(catalog_routes.present_result("codex_resume", result, "v0.4-full"), result)
        current = catalog_routes.present_result("codex_resume", result, "full")
        self.assertEqual(current["reconciliation"]["next_steps"], [
            {"tool": "codex_organize", "arguments": {"task_id": "T", "action": "restore"},
             "requires_new_operation_id": True}])
        self.assertEqual(current["reconciliation"]["operations"], report["operations"])
        self.assertEqual(current["reconciliation"]["native"], report["native"])
        self.assertEqual(result, before)
        summary = request_summary({"id": "R", "kind": "parent_question", "params": opaque})
        self.assertEqual(summary["params"], opaque)
        self.assertEqual(summary["detail_tool"], "codex_review_request")


class LiveProfileReferencesTest(ServiceHarness):
    async def exchange(self, config, method, *, name, args):
        self.assertEqual(method, "tool")
        return await dispatch(self.service, name, args)

    async def invoke(self, version, profile, name, arguments, *, exchange=None):
        frame, starts, sends = await call(version, {"name": name, "arguments": arguments},
            profile=profile, exchange=exchange or self.exchange)
        self.assertEqual((starts, sends), (1, 1), frame)
        result = frame["result"]
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(result["structuredContent"], body)
        return body

    async def test_archived_recovery_is_a_handoff_in_core_and_a_guarded_choice_in_full(self):
        task = await self.start_task()
        identity = task["id"]
        await self.until(identity, ("completed",))
        await self.service.reconcile_claims(identity, explicit=True)
        await self.service.archive(identity)
        self.store.claim(identity, "uncertain", "uncertain", {"reason": processes.REASON,
            "error": "retained text codex_delete", "preview": {"tool": "codex_queue"}})
        args = {"task_id": identity, "view": "reconciliation"}
        before = self.store.claims(task_id=identity)
        for version in MCP_VERSIONS:
            with self.subTest(version=version):
                full = await self.invoke(version, "full", "codex_get", args)
                core = await self.invoke(version, "core", "codex_get", args)
                steps = full["reconciliation"]["next_steps"]
                self.assertEqual({s["tool"] for s in steps},
                                 {"codex_history", "codex_organize", "codex_delete", "codex_resume"})
                self.assertNotIn("codex_archive", json.dumps(steps))
                legacy = await self.invoke(version, "v0.4-full", "codex_get", args)
                old_steps = legacy["reconciliation"]["next_steps"]
                self.assertEqual({s["tool"] for s in old_steps},
                                 {"codex_history", "codex_archive", "codex_delete", "codex_resume"})
                old_restore, = [s for s in old_steps if s["tool"] == "codex_archive"]
                self.assertEqual(old_restore["arguments"], {"task_id": identity, "action": "unarchive"})
                self.assertTrue(old_restore["requires_new_operation_id"])
                self.assertNotIn("codex_organize", json.dumps(old_steps))
                schemas = inputs(version, "full")
                for item in steps:
                    target, values = item["tool"], item["arguments"]
                    if item.get("requires_new_operation_id"):
                        with self.assertRaises(BridgeError):
                            catalog_routes.frontend_call(target, values, "full")
                        values = {**values, "operation_id": "would-need-a-fresh-key"}
                        lowered, broker = catalog_routes.frontend_call(target, values, "full")
                        if target == "codex_organize":
                            self.assertEqual(values["action"], "restore")
                            self.assertEqual((lowered, broker["action"]), ("codex_archive", "unarchive"))
                        with self.assertRaises(BridgeError):
                            await dispatch(self.service, lowered, {k: v for k, v in broker.items() if k != "request_id"})
                    validate_input(schemas[target], values)
                shown = core["reconciliation"]["next_steps"]
                self.assertEqual([s["tool"] for s in shown if "tool" in s], ["codex_history"])
                handoff, = [s for s in shown if "handoff" in s]
                self.assertEqual((handoff["handoff"], handoff["task_id"]), ("full", identity))
                self.assertNotIn("arguments", handoff)
                self.assertIn(FULL_PROFILE_RESTART, handoff["reason"])
                self.assertFalse(names(shown) - inputs(version, "core").keys())
                self.assertEqual(core["reconciliation"]["workspace_claims"], full["reconciliation"]["workspace_claims"])
                self.assertIn("retained text codex_delete", str(core["reconciliation"]["workspace_claims"]))
        self.assertEqual(before, self.store.claims(task_id=identity))
        self.assertTrue(self.service.task(identity)["archived"])

    async def test_reconnect_for_skill_discovery_without_starting_another_turn(self):
        task = await self.start_task()
        completed = await self.until(task["id"], ("completed",))
        args = {"task_id": task["id"], "force_reload": True}
        for version in MCP_VERSIONS:
            with self.subTest(version=version):
                refused, starts, sends = await call(version, {"name": "codex_skills", "arguments": args},
                    profile="v0.4-core", exchange=self.exchange)
                self.assertEqual((starts, sends), (0, 0))
                self.assertEqual(refused["error"]["data"]["error"]["next_steps"], [ToolProfile.V04_CORE.restart])
                validate_input(inputs(version, "v0.4-full")["codex_skills"], args)
                names_in_project = await self.invoke(version, "v0.4-full", "codex_skills", args)
                enabled = [s["name"] for item in names_in_project["data"] for s in item["skills"] if s["enabled"]]
                self.assertIn("fixture-skill", enabled)
                self.assertFalse({"kind", "enabled_skills", "scope", "force_reload"} & names_in_project.keys())
                for current in ("full", "core"):
                    values = {"kind": "skills", **args}
                    validate_input(inputs(version, current)["codex_options"], values)
                    catalog = await self.invoke(version, current, "codex_options", values)
                    self.assertEqual(catalog["enabled_skills"], enabled)
                    self.assertEqual(catalog["data"], names_in_project["data"])
                    self.assertTrue(catalog["force_reload"])
        self.assertEqual(self.service.task(task["id"])["turn_id"], completed["turn_id"])

    async def test_v040_workspace_rejection_handoff_preserves_receipt_and_full_response(self):
        key = "old-queue"
        self.assertEqual(hashlib.sha256(OLD_QUEUE_RESULT.encode()).hexdigest(),
                         "6ecd6cb4c343a425aceb4efeafc148fa5a37ad8ed2954412f267dd465789c6b3")
        row = (key, OLD_QUEUE_FINGERPRINT, "done", OLD_QUEUE_RESULT, None)
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operations VALUES (?,?,?,?,?)", row)
        original = json.loads(OLD_QUEUE_RESULT)["error_data"]
        self.assertNotIn("recovery_profile", original)
        expected = {**original, "ids": {**original["ids"], "project_id": "P", "operation_id": key}}
        writes = self.store.db.total_changes
        with (patch.object(self.service, "start", side_effect=AssertionError("replayed start")),
              patch.object(self.service, "_admit", side_effect=AssertionError("admitted a replay"))):
            for version in MCP_VERSIONS:
                for spelling in ("operation_id", "request_id"):
                    with self.subTest(version=version, spelling=spelling):
                        values = {spelling: key, "project_id": "P", "prompt": "Inspect"}
                        for profile in ToolProfile:
                            if spelling == "request_id" and not profile.legacy:
                                continue
                            result = await self.invoke(version, profile, "codex_start", values)
                            self.assertFalse(result["ok"])
                            error = result["error"]
                            if profile.base == "full":
                                self.assertEqual(error, expected)
                            else:
                                self.assertIn(profile.restart, error["next_steps"])
                                self.assertNotIn("codex_queue", json.dumps(error))
                                self.assertEqual(error, {**expected, "message": error["message"],
                                                         "next_steps": [profile.restart]})
        self.assertEqual(self.store.db.total_changes, writes)
        saved, = self.store.db.execute("SELECT * FROM operations WHERE id=?", (key,))
        self.assertEqual(tuple(saved), row)

    async def test_uncertain_handoff_keeps_prior_delivery_warning_without_replaying_or_editing_receipt(self):
        key = "unconfirmed-resume"
        legacy = {"task_id": "T", "request_id": key}
        fingerprint = self.service.operation_fingerprint("codex_resume", arguments("codex_resume", legacy))
        failure = BridgeError("native text codex_delete", code="state_conflict", uncertain=True,
            details=catalog_routes.recovery_guidance("codex_archive", "Inspect the archived task."))
        receipt = json.dumps({"error": str(failure), "error_data": failure.as_dict()})
        with self.store.transaction():
            self.store.db.execute("INSERT INTO operations VALUES (?,?,'uncertain',?,'T')", (key, fingerprint, receipt))
        with patch.object(self.service, "resume", side_effect=AssertionError("replayed resume")):
            for version in MCP_VERSIONS:
                for profile in ToolProfile:
                    for field in (("request_id", "operation_id") if profile.legacy else ("operation_id",)):
                        body = await self.invoke(version, profile, "codex_resume", {"task_id": "T", field: key})
                        error = body["error"]
                        self.assertIs(error["uncertain"], True)
                        self.assertIn("Previous operation with this operation_id is uncertain", error["message"])
                        self.assertIn("Inspect task T and its events", error["message"])
                        self.assertEqual(error["ids"]["operation_id"], key)
                        if profile.base == "core":
                            self.assertEqual(error["next_steps"], [profile.restart])
                        else:
                            self.assertIn("native text codex_delete", error["message"])
        row, = self.store.db.execute("SELECT fingerprint,state,result FROM operations WHERE id=?", (key,))
        self.assertEqual(tuple(row), (fingerprint, "uncertain", receipt))

    async def test_real_blockers_give_core_handoffs_without_losing_failure_identity(self):
        task = await self.start_task()
        await self.until(task["id"], ("completed",))
        failures = [self.service.resources.error(task["id"], "max_tokens", 3, 2)]
        with self.assertRaises(BridgeError) as incomplete:
            projects.require_available({"worktree_state": "incomplete"})
        failures.append(incomplete.exception)
        with self.assertRaises(BridgeError) as unknown:
            await self.service.build_input(task, "Check parser", [], [], ["missing-skill"])
        failures.append(unknown.exception)
        for kind in ("background", "goal", "queue"):
            claim = {"task_id": task["id"], "family_id": task["id"], "project": task["project"],
                     "kind": kind, "state": "active", "data": {}}
            failures.append(self.service.workspace_busy("Project blocked", [claim], []))
        for error in failures:
            original = error.as_dict()

            async def denied(*args, **kwargs):
                raise BridgeError.from_dict(copy.deepcopy(original))

            for version in MCP_VERSIONS:
                with self.subTest(version=version, code=error.code):
                    args = {"task_id": task["id"]}
                    full = (await self.invoke(version, "full", "codex_get", args, exchange=denied))["error"]
                    core = (await self.invoke(version, "core", "codex_get", args, exchange=denied))["error"]
                    visible = inputs(version, "core").keys()
                    if error is unknown.exception:
                        self.assertEqual(core, full)
                        self.assertIn("codex_options kind=skills", core["next_steps"][0])
                        old = (await self.invoke(version, "v0.4-core", "codex_get", args, exchange=denied))["error"]
                        self.assertEqual(old["next_steps"], [ToolProfile.V04_CORE.restart])
                        self.assertNotIn("codex_skills", json.dumps(old))
                    else:
                        self.assertTrue(names(full) - visible)
                        self.assertIn(FULL_PROFILE_RESTART, core["next_steps"])
                    self.assertFalse(names(core) - visible)
                    for field in ("ids", "code", "retryable", "uncertain"):
                        self.assertEqual(core[field], full[field])
            self.assertEqual(error.as_dict(), original)
