import copy
import json
import asyncio
import io
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.contract import (CODEX_TESTED_VERSIONS, NATIVE_METHODS, NATIVE_NOTIFICATIONS, NATIVE_SERVER_REQUESTS,
    NATIVE_RESPONSE_FIELDS, OPTIONAL_NATIVE_FIELDS, REQUIRED, REVIEWED_FIELD_LIMITS, REVIEWED_METHOD_LIMITS, THREAD_SAFETY_FIELDS,
    native_message_error, native_reply_error)
from tests.native_samples import native_samples
from tests.native_wire import capture_native_wire, normalise_frames
from tests.helpers import ControlledService, normalise_bridge_version, temp_root

try:
    import jsonschema
except ImportError:
    jsonschema = None

FIXTURES = Path(__file__).with_name("fixtures")


class WireInventoryTest(unittest.TestCase):
    def test_recorded_frames_cover_required_methods_and_report_unemitted_events(self):
        fixture = json.loads((FIXTURES / "native-wire.json").read_text(encoding="utf-8"))
        used = {frame["message"].get("method") for frame in fixture["messages"] if frame["direction"] == "outbound"}
        self.assertLessEqual({method for method, level in NATIVE_METHODS.items() if level == REQUIRED}, used)
        incoming = {frame["message"].get("method") for frame in fixture["messages"] if frame["direction"] == "inbound"}
        missing = {method for method, level in NATIVE_NOTIFICATIONS.items() if level == REQUIRED} - (used | incoming)
        self.assertEqual(missing, {"error", "item/fileChange/patchUpdated", "thread/status/changed",
                                   "thread/closed", "thread/settings/updated"})
        self.assertLessEqual({method for method, level in NATIVE_SERVER_REQUESTS.items() if level == REQUIRED}, incoming)
        self.assertEqual(fixture["codex_version"], "codex-cli 0.167.0")
        skills = [skill for frame in fixture["messages"] if frame.get("reply_to") == "skills/list"
                  for group in frame["message"]["result"]["data"] for skill in group["skills"]]
        self.assertEqual([(s["name"], s["path"]) for s in skills], [("fixture-skill", "/fixture/fixture-skill/SKILL.md")])
        self.assertEqual(THREAD_SAFETY_FIELDS, ("activePermissionProfile", "cwd", "runtimeWorkspaceRoots", "approvalPolicy",
                                                "approvalsReviewer", "sandbox"))


class CaptureStdioTest(unittest.IsolatedAsyncioTestCase):
    def test_loaded_identity_lists_are_stable_after_normalisation(self):
        ids = ["10000000-0000-4000-8000-000000000001", "20000000-0000-4000-8000-000000000002"]
        frames = [{"flow": "fixture", "direction": "inbound", "message": {
            "method": "thread/started", "params": {"thread": {"id": identity}}}} for identity in ids]
        frames += [{"flow": "fixture", "direction": "outbound", "message": {
            "id": 5, "method": "thread/loaded/list", "params": {}}},
            {"flow": "fixture", "direction": "inbound", "message": {
                "id": 5, "result": {"data": ids, "nextCursor": None}}}]
        reordered = copy.deepcopy(frames)
        reordered[-1]["message"]["result"]["data"].reverse()
        self.assertEqual(normalise_frames(frames, Path("/unused")), normalise_frames(reordered, Path("/unused")))

    def test_normalisation_preserves_duplicate_mutating_calls(self):
        frames = [{"flow": "fixture", "direction": "outbound", "message": {
            "method": method, "params": {"threadId": "thread"}, "id": identifier}}
            for method in ("thread/read", "turn/interrupt") for identifier in (1, 2)]
        normalised = normalise_frames(frames, Path("/not-a-fixture-path"))
        methods = [frame["message"]["method"] for frame in normalised]
        self.assertEqual(methods.count("thread/read"), 1)
        self.assertEqual(methods.count("turn/interrupt"), 2)
        reordered = copy.deepcopy([*reversed(frames), *frames[:2]])
        for identifier, frame in enumerate(reordered, 1000):
            frame["message"]["id"] = identifier
        self.assertEqual(normalise_frames(reordered, Path("/not-a-fixture-path")), normalised)

    async def test_independent_captures_and_bridge_version_changes_are_byte_stable(self):
        from tests.mcp_wire import capture_mcp_wire
        from codex_local_mcp.contract import MCP_VERSIONS
        first = await capture_native_wire()
        with patch("codex_local_mcp.backend.__version__", "999.0.0"):
            second = await capture_native_wire()
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(second, sort_keys=True))
        originals, updates = {}, {}
        for version in MCP_VERSIONS:
            original = await capture_mcp_wire(version)
            with (patch("codex_local_mcp.mcp.__version__", "999.0.0"),
                  patch("codex_local_mcp.mcp_modern.__version__", "999.0.0")):
                updated = await capture_mcp_wire(version)
            self.assertEqual(original, updated)
            originals[version], updates[version] = original, updated
        if jsonschema is not None:
            from scripts.check_protocol import refresh_fixtures
            subset = json.loads((FIXTURES / "native-schema.json").read_text(encoding="utf-8"))
            with tempfile.TemporaryDirectory(dir=temp_root()) as directory:
                refresh_fixtures(first, subset, originals, Path(directory), output=lambda _: None)
                output = []
                refresh_fixtures(second, subset, updates, Path(directory), output=output.append)
                self.assertEqual(len(output), len(MCP_VERSIONS) + 6)
                self.assertTrue(all(line.startswith("UNCHANGED ") for line in output), output)

    async def test_ack_first_matches_pinned_events_review_and_cancellation(self):
        from scripts.stress_native_wire import expected_wire
        report = {}
        wire = await capture_native_wire(order="ack-first", diagnostics=report)
        self.assertEqual(wire, expected_wire(windows=sys.platform == "win32"))
        self.assertFalse(report["outstanding"])
        self.assertFalse(report["server_requests"])
        self.assertFalse(report["pending_ids"])
        self.assertEqual(report["queue"]["dropped_events"], 0)
        self.assertTrue(all(t["review"] is None for t in report["tasks"]))

    async def test_failure_reports_binding_backlog_and_unanswered_ids_without_payloads(self):
        original = ControlledService.review
        async def stopped(service, task_id):
            await original(service, task_id)
            trace = service.backend.trace
            trace.event("out", {"id": 9001, "method": "thread/read",
                                "params": {"threadId": "private-thread", "turnId": "private-turn"}})
            trace.event("in", {"id": 9002, "method": "private-method",
                               "params": {"instructions": "private-input"}})
            raise TimeoutError("private-exception")

        diagnostics, output = {}, io.StringIO()
        with (patch.object(ControlledService, "review", stopped), redirect_stderr(output),
              self.assertRaises(TimeoutError)):
            await capture_native_wire(order="ack-first", diagnostics=diagnostics)
        self.assertIn("Native wire failure", output.getvalue())
        for private in ("private-", "not-exposed", "Run offline checks", "Fixture summary", "reasoning should"):
            self.assertNotIn(private, output.getvalue())
            self.assertNotIn(private, json.dumps(diagnostics))
        self.assertEqual(diagnostics["failure"], "TimeoutError")
        self.assertEqual(diagnostics["phase"], "review/start")
        self.assertEqual(diagnostics["outstanding"], {9001: "thread/read"})
        self.assertEqual(diagnostics["server_requests"], {9002: "unrecognized"})
        self.assertGreater(diagnostics["event_seq"], 0)
        self.assertIn("events", diagnostics["queue"])
        self.assertLessEqual(len(diagnostics["recent"]), 24)
        task, = [t for t in diagnostics["tasks"] if t["review"]]
        self.assertEqual((task["status"], task["turn_status"]), ("running", "inProgress"))
        self.assertEqual(task["review"]["turn"], task["turn"])
        self.assertTrue(task["review"]["sent"])

    async def test_watchdog_reports_the_last_phase_before_cleanup(self):
        async def stalled(*args, **kwargs):
            await asyncio.Future()

        diagnostics = {}
        with (patch.object(ControlledService, "start", stalled), patch("tests.native_wire.CAPTURE_TIMEOUT", 0.1),
              redirect_stderr(io.StringIO()), self.assertRaises(TimeoutError)):
            await capture_native_wire(diagnostics=diagnostics)
        self.assertEqual((diagnostics["phase"], diagnostics["failure"]), ("turn/start", "TimeoutError"))
        self.assertEqual(diagnostics["queue"]["events"], 0)

    def test_version_normalisation_preserves_non_bridge_versions(self):
        value = {"clientInfo": {"name": "other-client", "version": "1.2.3"},
                 "data": {"version": "4.5.6"}, "serverInfo": {"name": "codex-local-mcp", "version": "0.2.0"}}
        result = normalise_bridge_version(value)
        self.assertEqual(result["clientInfo"], value["clientInfo"])
        self.assertEqual(result["data"], value["data"])
        self.assertEqual(result["serverInfo"]["version"], "<bridge-version>")

    def test_modern_version_normalisation_only_changes_bridge_metadata(self):
        field = "io.modelcontextprotocol/serverInfo"
        bridge = {"name": "codex-local-mcp", "version": "0.2.0", "data": {"version": "4.5.6"}}
        other = {"name": "other-server", "version": "1.2.3"}
        value = {"_meta": {field: bridge, "version": "7.8.9"},
                 "data": [{field: bridge}, {"_meta": {field: other}}, {"serverInfo": other}]}
        expected = copy.deepcopy(value)
        expected["_meta"][field] = {**bridge, "version": "<bridge-version>"}
        self.assertEqual(normalise_bridge_version(value), expected)
        self.assertEqual(bridge["version"], "0.2.0")
        for fields in ({}, {"version": None}, {"version": 4}, {"version": False}, {"version": []}, {"version": {}}):
            with self.subTest(fields=fields):
                malformed = {"clientInfo": {"name": "codex_local_mcp", **fields},
                             "serverInfo": {"name": "codex-local-mcp", **fields},
                             "_meta": {field: {"name": "codex-local-mcp", **fields}}}
                self.assertEqual(normalise_bridge_version(copy.deepcopy(malformed)), malformed)

    async def test_capture_with_devnull_and_closed_parent_stdin(self):
        for closed in (False, True):
            program = ("import asyncio,json,os; " + ("os.close(0); " if closed else "")
                       + "from tests.native_wire import capture_native_wire; "
                       + "result=asyncio.run(capture_native_wire()); print(json.dumps({'frames':len(result['messages'])}))")
            process = await asyncio.create_subprocess_exec(sys.executable, "-c", program,
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                cwd=str(Path(__file__).resolve().parent.parent))
            try:
                out, err = await asyncio.wait_for(process.communicate(), 30)
                self.assertEqual(process.returncode, 0, err.decode(errors="replace"))
                self.assertGreater(json.loads(out)["frames"], 100)
            finally:
                if process.returncode is None:
                    process.kill()
                    await asyncio.wait_for(process.wait(), 5)


@unittest.skipUnless(jsonschema, "Optional development dependency: jsonschema")
class NativeSchemaFixtureTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from scripts.check_protocol import pinned_schema, validate_wire, wire_shapes
        self.schema = json.loads((FIXTURES / "native-schema.json").read_text(encoding="utf-8"))
        self.fixture = json.loads((FIXTURES / "native-wire.json").read_text(encoding="utf-8"))
        self.schema_for = lambda key: pinned_schema(self.schema, key)
        self.validate_wire, self.wire_shapes = validate_wire, wire_shapes

    def test_every_contracted_shape_has_evidence_in_both_reviewed_subsets(self):
        from scripts.check_protocol import (HASH_FIXTURE, SETTINGS_ENVIRONMENTS, field_schema_types, method_inventories,
                                            pinned_schema, schema_fixture)
        manifest = json.loads((FIXTURES / HASH_FIXTURE).read_text(encoding="utf-8"))
        self.assertEqual(set(manifest), set(CODEX_TESTED_VERSIONS))
        self.assertEqual(len(set(manifest.values())), len(CODEX_TESTED_VERSIONS))
        contracted = {f"{prefix}:{method}" for _, prefix, methods in method_inventories() for method in methods}
        contracted.update(f"inbound:response:{method}" for method in NATIVE_RESPONSE_FIELDS)
        for pin in CODEX_TESTED_VERSIONS:
            with self.subTest(pin=pin):
                self.assertRegex(manifest[pin], r"^[a-f0-9]{64}$")
                schema = json.loads((FIXTURES / schema_fixture(pin)).read_text(encoding="utf-8"))
                self.assertEqual(schema["codex_version"], "codex-cli " + pin)
                def lookup(key):
                    return pinned_schema(schema, key)
                captured = self.validate_wire(self.fixture, lookup, "captured", output=lambda _: None, version=pin)
                self.assertFalse(captured["failures"], captured["failures"])
                self.assertEqual(len(captured["unchecked"]), 1)
                self.assertIn("future/unknownApproval", captured["unchecked"][0])
                self.assertTrue(any("availableDecisions" in field for field in captured["fake_extensions"]))
                missing, declared = [], []
                for key, options in OPTIONAL_NATIVE_FIELDS.items():
                    root = "result" if key.startswith("inbound:response:") else "params"
                    for option, (kind, _) in options.items():
                        native = field_schema_types(lookup(key), [root, *option.split(".")])
                        if native:
                            self.assertIn(kind, native, (key, option))
                            declared.append(key.split(":")[2] + "." + option)
                        else:
                            missing.append(key.split(":")[2] + "." + option)
                self.assertEqual(sorted(missing), list(REVIEWED_FIELD_LIMITS[pin]))
                unavailable = {prefix + method for method in REVIEWED_METHOD_LIMITS[pin]
                               for prefix in ("outbound:request:", "inbound:response:", "inbound:error:")}
                self.assertFalse(unavailable.intersection(schema["schemas"]))
                fixture = native_samples(settings_environments=SETTINGS_ENVIRONMENTS not in missing, declared_fields=declared)
                extra = self.validate_wire(fixture, lookup, "supplemental", output=lambda _: None, version=pin,
                                           unavailable=unavailable)
                self.assertEqual(extra["optional_absent"], unavailable)
                self.assertFalse(extra["failures"] or extra["unchecked"], extra)
                for key, msg in self.wire_shapes(fixture):
                    if key.startswith(("inbound:notification:", "inbound:request:")):
                        self.assertIsNone(native_message_error(msg), key)
                shapes = set().union(*captured["shapes"].values(), *extra["shapes"].values())
                self.assertEqual(contracted - shapes, contracted & unavailable)
                self.assertEqual(shapes, set(schema["schemas"]))

    def test_missing_scope_is_rejected_even_when_draft_7_does_not_require_it(self):
        from scripts.check_protocol import SchemaProblem, check_response_contract, pinned_schema, schema_fixture
        for pin in CODEX_TESTED_VERSIONS:
            schema = json.loads((FIXTURES / schema_fixture(pin)).read_text(encoding="utf-8"))
            for method in ("thread/start", "thread/resume", "thread/fork"):
                key = "inbound:response:" + method
                original = next(msg for shape, msg in self.wire_shapes(self.fixture) if shape == key)
                wire = pinned_schema(schema, key)
                params = {"threadId": original["result"]["thread"]["id"]}
                for field in (*THREAD_SAFETY_FIELDS, "sandbox.networkAccess", "thread.environments", "thread.sessionId", "thread.ephemeral"):
                    with self.subTest(pin=pin, method=method, field=field):
                        frame = copy.deepcopy(original)
                        data = frame["result"]
                        if "." in field:
                            data = data[field.split(".")[0]]
                        del data[field.split(".")[-1]]
                        if field in ("activePermissionProfile", "runtimeWorkspaceRoots", "sandbox.networkAccess", "thread.environments"):
                            self.assertTrue(jsonschema.Draft7Validator(wire).is_valid(frame))
                        self.assertIsNotNone(native_reply_error(method, params, frame))
                        with self.assertRaises(SchemaProblem):
                            check_response_contract(key, frame, wire)

    def test_open_schema_cannot_hide_deleted_safety_fields(self):
        from scripts.check_protocol import SchemaProblem, check_response_contract
        key = "inbound:response:thread/start"
        frame = next(msg for shape, msg in self.wire_shapes(self.fixture) if shape == key)
        wire = copy.deepcopy(self.schema_for(key))
        del wire["allOf"][0]["properties"]["result"]["properties"]["runtimeWorkspaceRoots"]
        self.assertTrue(jsonschema.Draft7Validator(wire).is_valid(frame))
        with self.assertRaisesRegex(SchemaProblem, "result.runtimeWorkspaceRoots"):
            check_response_contract(key, frame, wire)

    def test_malformed_supplemental_notifications_fail_before_use(self):
        frames = {msg["method"]: msg for key, msg in self.wire_shapes(native_samples(settings_environments=True))
                  if key.startswith("inbound:notification:")}
        for method, fault in (("error", {"error": {}}), ("error", {"willRetry": 0}),
                              ("thread/status/changed", {"status": {"type": "unknown"}}),
                              ("thread/settings/updated", {"threadSettings": {}}),
                              ("thread/goal/updated", {"goal": {"threadId": "other"}}),
                              ("item/fileChange/patchUpdated", {"changes": [{"path": "changed"}]}),
                              ("item/autoApprovalReview/completed", {"review": {}})):
            with self.subTest(method=method, fault=fault):
                frame = copy.deepcopy(frames[method])
                frame["params"].update(fault)
                self.assertIsNotNone(native_message_error(frame))

    def test_generated_subset_checks_raw_frames_without_padded_metadata(self):
        result = self.validate_wire(self.fixture, self.schema_for, "pinned", output=lambda _: None)
        self.assertFalse(result["failures"])
        self.assertEqual(len(result["unchecked"]), 1)
        self.assertIn("future/unknownApproval", result["unchecked"][0])
        self.assertEqual(result["fake_schema_omissions"], [])
        self.assertTrue(any(key.startswith("inbound:response:") for key, _ in self.wire_shapes(self.fixture)))
        self.assertTrue(any("availableDecisions (array" in value for value in result["fake_extensions"]))
        self.assertEqual(self.schema["codex_version"], "codex-cli 0.167.0")
        self.assertLess((FIXTURES / "native-schema.json").stat().st_size, 150_000)

    async def test_current_bridge_frames_match_and_validate_against_the_pinned_shapes(self):
        checked = []
        def validate_raw(key, message):
            if key == "inbound:request:future/unknownApproval":
                return
            jsonschema.Draft7Validator(self.schema_for(key)).validate(message)
            checked.append(key)
        current = await capture_native_wire(validate_raw)
        result = self.validate_wire(current, self.schema_for, "current", output=lambda _: None)
        self.assertFalse(result["failures"])
        self.assertEqual({key for key, _ in self.wire_shapes(current)},
                         {key for key, _ in self.wire_shapes(self.fixture)})
        self.assertGreater(len(checked), result["counts"]["inbound"])

    def test_missing_required_event_field_is_rejected(self):
        from scripts.check_protocol import check_inbound_contract
        key = "inbound:notification:turn/completed"
        message = copy.deepcopy(next(message for shape, message in self.wire_shapes(self.fixture) if shape == key))
        del message["params"]["threadId"]
        with self.assertRaisesRegex(ValueError, "lacks consumed field params.threadId"):
            check_inbound_contract(key, message, self.schema_for(key))

    def test_unknown_optional_event_field_is_accepted(self):
        from scripts.check_protocol import check_inbound_contract
        key = "inbound:notification:item/agentMessage/delta"
        message = copy.deepcopy(next(message for shape, message in self.wire_shapes(self.fixture) if shape == key))
        message["params"]["futureOptional"] = {"value": True}
        check_inbound_contract(key, message, self.schema_for(key))

    def test_existing_42_samples_and_three_scoped_readers(self):
        from scripts.check_protocol import representative_samples
        samples = representative_samples()
        for reader in ("ThreadItemsReadParams", "ThreadImageReadParams", "ThreadMetadataListParams"):
            self.assertIn("turnId", samples.pop(reader))
        self.assertEqual(len(samples), 42)
