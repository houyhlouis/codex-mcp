import copy
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    import jsonschema
except ImportError:
    jsonschema = None


@unittest.skipUnless(jsonschema, "Optional development dependency: jsonschema")
class ProtocolCheckerTest(unittest.TestCase):
    def setUp(self):
        from scripts.check_protocol import pinned_schema, validate_wire, wire_shapes
        fixtures = Path(__file__).with_name("fixtures")
        self.fixture = json.loads((fixtures / "native-wire.json").read_text(encoding="utf-8"))
        self.schema = json.loads((fixtures / "native-schema.json").read_text(encoding="utf-8"))
        self.schema_for = lambda key: pinned_schema(self.schema, key)
        self.validate_wire, self.wire_shapes = validate_wire, wire_shapes

    def test_generated_schema_is_utf8_even_with_an_ascii_default_encoding(self):
        from scripts.check_protocol import SchemaIndex
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "Unicode.json"
            path.write_text(json.dumps({"description": "界"}, ensure_ascii=False), encoding="utf-8")
            with patch("io.text_encoding", side_effect=lambda encoding, *args: encoding or "ascii"):
                self.assertEqual(SchemaIndex(directory).document("Unicode"), {"description": "界"})

    def test_one_refresh_updates_every_fixture_and_reports_changed_files(self):
        from scripts.check_protocol import HASH_FIXTURE, refresh_fixtures
        from codex_local_mcp.contract import MCP_VERSIONS
        from tests.mcp_wire import CATALOG_FIXTURE
        transcripts = {version: {"protocol_version": version, "messages": [{"direction": "outbound",
            "message": {"id": "tools", "result": {"tools": [{"name": "catalog-is-extracted"}]}}}]}
            for version in MCP_VERSIONS}
        with tempfile.TemporaryDirectory() as directory:
            output = []
            refresh_fixtures(self.fixture, self.schema, transcripts, Path(directory), output.append, schema_sha256="a" * 64)
            expected = {HASH_FIXTURE, "native-wire.json", "native-schema.json", CATALOG_FIXTURE, "result-contract.json", "incident-lost-ack.json", "incident-pending-approval.json",
                        *(f"mcp-{version}.json" for version in MCP_VERSIONS)}
            self.assertEqual({path.name for path in Path(directory).iterdir()}, expected)
            self.assertEqual(json.loads((Path(directory) / HASH_FIXTURE).read_text()), {"0.167.0": "a" * 64})
            self.assertEqual(len(output), len(expected))
            self.assertTrue(all(line.startswith("UPDATED ") and "sha256 absent ->" in line for line in output))
            for version in MCP_VERSIONS:
                document = json.loads((Path(directory) / f"mcp-{version}.json").read_text())
                reference = {"$fixture": CATALOG_FIXTURE}
                if version < "2025-06-18":
                    reference["omit"] = ["outputSchema"]
                self.assertEqual(document["messages"][0]["message"]["result"]["tools"], reference)
            output.clear()
            refresh_fixtures(self.fixture, self.schema, transcripts, Path(directory), output.append, schema_sha256="a" * 64)
            self.assertEqual(len(output), len(expected))
            self.assertTrue(all(line.startswith("UNCHANGED ") for line in output))

    def test_refreshing_either_pin_never_replaces_the_other_subset(self):
        from scripts.check_protocol import HASH_FIXTURE, refresh_fixtures, schema_fixture
        from codex_local_mcp.contract import CODEX_TESTED_VERSIONS
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fixtures = Path(__file__).with_name("fixtures")
            for pin in CODEX_TESTED_VERSIONS:
                name = schema_fixture(pin)
                subset = json.loads((fixtures / name).read_text(encoding="utf-8"))
                refresh_fixtures(self.fixture, subset, {}, root, output=lambda _: None)
                self.assertEqual((root / name).read_bytes(), (fixtures / name).read_bytes())
            for pin in reversed(CODEX_TESTED_VERSIONS):
                name = schema_fixture(pin)
                subset = json.loads((fixtures / name).read_text(encoding="utf-8"))
                lines = []
                refresh_fixtures(self.fixture, subset, {}, root, output=lines.append)
                self.assertTrue(all(line.startswith("UNCHANGED ") for line in lines), lines)
            self.assertFalse((root / HASH_FIXTURE).exists())
            for bad in ("0.180.0-rc.1", "0.180.0+build.2", "0.179.0", "0.181.0"):
                with self.assertRaises(ValueError):
                    schema_fixture(bad)

    def test_unknown_non_probe_shape_is_reported_and_fails(self):
        fixture = {"messages": [{"direction": "outbound", "message": {
            "id": 1, "method": "future/newMethod", "params": {}}}]}
        output = []
        result = self.validate_wire(fixture, self.schema_for, "test", output=output.append)
        self.assertEqual(len(result["unchecked"]), 1)
        self.assertEqual(len(result["failures"]), 1)
        self.assertTrue(any("UNCHECKED test outbound:request:future/newMethod" in line for line in output))

    def test_invalid_actual_outbound_message_is_reported_and_fails(self):
        fixture = copy.deepcopy(self.fixture)
        message = next(frame["message"] for frame in fixture["messages"]
                       if frame["message"].get("method") == "turn/start")
        del message["params"]["threadId"]
        result = self.validate_wire(fixture, self.schema_for, "test", output=lambda _: None)
        self.assertEqual(len(result["failures"]), 1)
        self.assertIn("outbound:request:turn/start", result["failures"][0])

    def test_missing_schema_has_a_visible_reason_and_is_not_a_pass(self):
        fixture = {"messages": [{"direction": "outbound", "message": {
            "id": 1, "method": "turn/interrupt", "params": {"threadId": "t", "turnId": "u"}}}]}
        def missing(key):
            raise LookupError("Schema was removed by this Codex build")
        output = []
        result = self.validate_wire(fixture, missing, "test", output=output.append)
        self.assertEqual(result["counts"]["outbound"], 0)
        self.assertEqual(len(result["failures"]), 1)
        self.assertTrue(any("Schema was removed" in line for line in output))

    def test_inbound_native_types_and_fake_consumed_fields_are_checked(self):
        from scripts.check_protocol import check_inbound_contract
        key = "inbound:notification:turn/completed"
        original = next(message for shape, message in self.wire_shapes(self.fixture) if shape == key)
        changed = copy.deepcopy(original)
        changed["params"]["turn"]["status"] = 123
        with self.assertRaisesRegex(ValueError, "incompatible type"):
            check_inbound_contract(key, changed, self.schema_for(key))
        schema = copy.deepcopy(self.schema_for(key))
        schema["definitions"]["Turn"]["properties"]["id"] = {"type": "integer"}
        with self.assertRaisesRegex(ValueError, "incompatible native schema type"):
            check_inbound_contract(key, original, schema)

    def test_missing_or_malformed_history_fields_fail_even_in_open_objects(self):
        from scripts.check_protocol import SchemaProblem, check_response_contract, check_safety_variants, pinned_schema
        modern = json.loads((Path(__file__).with_name("fixtures") / "native-schema-0.180.0.json").read_text(encoding="utf-8"))
        header = {"id": "turn", "status": "completed", "itemsView": "summary", "items": []}
        key = "inbound:response:thread/turns/list"
        for value in (None, {"data": [], "nextCursor": "next"}):
            frame = {"result": {"data": [{**header, "metadata": value}]}}
            check_response_contract(key, frame, pinned_schema(modern, key))
            with self.assertRaisesRegex(SchemaProblem, "metadata"):
                check_response_contract(key, frame, self.schema_for(key))
        with self.assertRaisesRegex(SchemaProblem, "metadata"):
            check_response_contract(key, {"result": {"data": [{**header, "metadata": []}]}}, pinned_schema(modern, key))
        for method, definition, field in (("thread/items/read", "ThreadListEntry", "outputDeferred"),
                                         ("thread/items/list", "ThreadListEntry", "outputDeferred"),
                                         ("thread/metadata/list", "ThreadMetadataEntry", "sourceItemId")):
            key = "inbound:response:" + method
            schema = copy.deepcopy(pinned_schema(modern, key))
            del schema["definitions"][definition]["properties"][field]
            result = {"data": [{"turnId": "turn", "item": {"type": "commandExecution", "id": "item"},
                                 "outputDeferred": True}]} if field == "outputDeferred" else {"data": [], "unavailableTurnIds": []}
            with self.subTest(method=method), self.assertRaisesRegex(SchemaProblem, field):
                check_response_contract(key, {"result": result}, schema)
        key = "inbound:response:thread/items/read"
        schema = copy.deepcopy(pinned_schema(modern, key))
        del schema["definitions"]["ThreadImageRef"]["properties"]["sourceKey"]
        with self.assertRaisesRegex(SchemaProblem, "sourceKey"):
            check_safety_variants(key, schema, "0.180.0")

    def test_anchors_and_output_flags_require_matching_nested_declarations(self):
        from scripts.check_protocol import SchemaProblem, check_outbound_contract, pinned_schema
        modern = json.loads((Path(__file__).with_name("fixtures") / "native-schema-0.180.0.json").read_text(encoding="utf-8"))
        key = "outbound:request:thread/items/list"
        params = {"threadId": "t", "turnId": "u", "cursor": {"type": "item", "itemId": "i"},
                  "deferOutput": {"commandExecution": True, "mcpToolCall": True}}
        frame = {"id": 1, "method": "thread/items/list", "params": params}
        check_outbound_contract(frame, pinned_schema(modern, key))
        for field in ("itemId", "commandExecution", "mcpToolCall"):
            schema = copy.deepcopy(pinned_schema(modern, key))
            if field == "itemId":
                del schema["definitions"]["ThreadItemsListAnchor"]["oneOf"][0]["properties"][field]
            else:
                del schema["definitions"]["ThreadItemOutputDeferral"]["properties"][field]
            self.assertTrue(jsonschema.Draft7Validator(schema).is_valid(frame))
            with self.subTest(field=field), self.assertRaisesRegex(SchemaProblem, field):
                check_outbound_contract(frame, schema)

    def test_scoped_native_history_replies_cannot_borrow_a_different_request(self):
        from scripts.check_protocol import validate_wire
        fixture = {"messages": [
            {"direction": "outbound", "message": {"id": 3, "method": "thread/items/read",
                "params": {"threadId": "thread", "turnId": "turn", "itemIds": ["selected"]}}},
            {"direction": "inbound", "reply_to": "thread/items/read", "message": {"id": 3,
                "result": {"data": [{"turnId": "turn", "item": {"id": "other", "type": "agentMessage", "text": "offline"}}]}}}
        ]}
        result = validate_wire(fixture, self.schema_for, "probe", output=lambda _: None)
        self.assertEqual(result["failed_shapes"], {"inbound:response:thread/items/read"})
        self.assertIn("unmatched native history reply", result["failures"][0])

    def test_history_lists_correlate_ids_and_validate_the_selected_scope(self):
        from scripts.check_protocol import pinned_schema
        modern = json.loads((Path(__file__).with_name("fixtures") / "native-schema-0.180.0.json").read_text(encoding="utf-8"))
        def check(*messages):
            return self.validate_wire({"messages": messages}, lambda key: pinned_schema(modern, key),
                                      "probe", output=lambda _: None, version="0.180.0")["failures"]

        thread = {"threadId": "t"}
        scope = {**thread, "turnId": "turn"}
        item = {"turnId": "other", "item": {"type": "agentMessage", "id": "i", "text": "test"}}
        fact = {"turnId": "other", "firstSeenOrdinal": 1, "record": {"type": "command"}}
        turn = {"id": "turn", "status": "completed", "itemsView": "summary", "items": [], "metadata": {"data": [fact]}}
        for method, params, bad in (("thread/items/list", scope, item), ("thread/turns/list", thread, turn)):
            request = {"direction": "outbound", "message": {"id": 3, "method": method, "params": params}}
            reply = {"direction": "inbound", "reply_to": method, "message": {"id": 3, "result": {"data": []}}}
            with self.subTest(method=method):
                self.assertFalse(check(request, reply))
                self.assertTrue(check(reply))
                self.assertTrue(check(request, reply, reply))
                self.assertTrue(check(request, request, reply))
                self.assertTrue(check(request, {**reply, "reply_to": "thread/list"}))
                self.assertTrue(check(request, {**reply, "message": {**reply["message"], "id": 3.0}}))
                self.assertTrue(check(request, {**reply, "message": {**reply["message"], "id": 4}}))
                errors = check(request, {**reply, "message": {"id": 3, "result": {"data": [bad]}}})
                self.assertEqual(len(errors), 1)
                self.assertIn("Invalid or unmatched native history reply", errors[0])

    def test_canonical_zero_id_history_checkpoints_stay_bound_to_flow_and_method(self):
        method = "thread/items/list"
        frames = self.fixture["messages"]
        reply, = [f for f in frames if f.get("reply_to") == method and f["flow"] == "observation-checkpoints"]
        request, = [f for f in frames if f["message"].get("method") == method and f["flow"] == reply["flow"]]
        def check(*rows):
            return self.validate_wire({**self.fixture, "messages": rows}, self.schema_for, "probe",
                                      output=lambda _: None)["failures"]
        self.assertFalse(check(reply, request))
        self.assertTrue(check(reply, {**request, "flow": "other"}))
        self.assertTrue(check({**reply, "message": {**reply["message"], "id": 1}}, request))
        other = copy.deepcopy(request)
        other["message"]["params"]["turnId"] = "other"
        self.assertTrue(check(reply, request, other))

    def test_null_account_samples_cannot_hide_incompatible_field_types(self):
        from scripts.check_protocol import field_schema_nodes, pinned_schema
        modern = json.loads((Path(__file__).with_name("fixtures") / "native-schema-0.180.0.json").read_text(encoding="utf-8"))
        for method, fields in (("account/updated", ("authMode", "planType", "reason")),
                               ("account/login/completed", ("loginId", "error", "onboardingEntrypoint"))):
            key = "inbound:notification:" + method
            params = dict.fromkeys(fields)
            if method == "account/login/completed":
                params["success"] = False
            message = {"method": method, "params": params}
            fixture = {"messages": [{"direction": "inbound", "message": message}]}
            for field in fields:
                schema = copy.deepcopy(pinned_schema(modern, key))
                node, = field_schema_nodes(schema, ("params", field))
                node.clear()
                node["type"] = ["boolean", "null"]
                with self.subTest(method=method, field=field):
                    self.assertTrue(jsonschema.Draft7Validator(schema).is_valid(message))
                    result = self.validate_wire(fixture, lambda _: schema, "probe", output=lambda _: None)
                    self.assertEqual(result["failed_shapes"], {key})
                    self.assertIn(field, result["failures"][0])

    def test_sandbox_variants_cannot_borrow_a_safety_field_from_a_sibling(self):
        from scripts.check_protocol import SchemaProblem, check_safety_variants
        keys = ["inbound:notification:thread/settings/updated",
                *("inbound:response:thread/" + method for method in ("start", "resume", "fork"))]
        for key in keys:
            for variant in ("readOnly", "workspaceWrite"):
                wire = copy.deepcopy(self.schema_for(key))
                branches = wire["definitions"]["SandboxPolicy"]["oneOf"]
                match = next(b for b in branches if variant in b["properties"]["type"]["enum"])
                del match["properties"]["networkAccess"]
                with self.subTest(key=key, variant=variant), self.assertRaisesRegex(SchemaProblem, variant + ".*networkAccess"):
                    check_safety_variants(key, wire, "0.167.0")

    def test_thread_and_permission_schema_omissions_fail_with_no_observed_value(self):
        from scripts.check_protocol import SchemaProblem, check_response_contract, check_safety_variants
        for method in ("thread/read", "thread/list"):
            key = "inbound:response:" + method
            frame = next(msg for name, msg in self.wire_shapes(self.fixture) if name == key)
            for name, field in (("Thread", "ephemeral"), ("ThreadEnvironment", "runtimeWorkspaceRoots")):
                wire = copy.deepcopy(self.schema_for(key))
                definition = wire["definitions"][name]
                definition["required"].remove(field)
                del definition["properties"][field]
                with self.subTest(key=key, field=field), self.assertRaisesRegex(SchemaProblem, field):
                    check_response_contract(key, frame, wire)
            wire = self.schema_for(key)
            check_safety_variants(key, wire, "0.167.0")
            with self.assertRaisesRegex(SchemaProblem, "attachedToThreadId"):
                check_safety_variants(key, wire, "0.181.0")
        for method, definition, field in (
                ("item/commandExecution/requestApproval", "CommandExecutionRequestApprovalParams", "networkApprovalContext"),
                ("item/commandExecution/requestApproval", "NetworkApprovalContext", "host"),
                ("item/commandExecution/requestApproval", "NetworkApprovalContext", "protocol"),
                ("item/permissions/requestApproval", "AdditionalNetworkPermissions", "enabled"),
                ("item/permissions/requestApproval", "AdditionalFileSystemPermissions", "entries"),
                ("item/permissions/requestApproval", "FileSystemSandboxEntry", "access")):
            key = "inbound:request:" + method
            wire = copy.deepcopy(self.schema_for(key))
            del wire["definitions"][definition]["properties"][field]
            with self.subTest(key=key, field=field), self.assertRaisesRegex(SchemaProblem, field):
                check_safety_variants(key, wire, "0.181.0")

    def test_boolean_true_schema_and_guarded_fake_extension_are_explicit(self):
        from scripts.check_protocol import check_inbound_contract, field_schema_types
        tool = "inbound:request:item/tool/call"
        schema = self.schema_for(tool)
        self.assertIn("object", field_schema_types(schema, ("params", "arguments")))
        approval = "inbound:request:item/fileChange/requestApproval"
        message = next(message for shape, message in self.wire_shapes(self.fixture) if shape == approval)
        extensions = check_inbound_contract(approval, message, self.schema_for(approval))
        self.assertTrue(any("availableDecisions (array" in value for value in extensions))
        bad = copy.deepcopy(message)
        bad["params"]["availableDecisions"] = 123
        with self.assertRaisesRegex(ValueError, "Guarded optional field"):
            check_inbound_contract(approval, bad, self.schema_for(approval))

    def test_pruned_recursive_schema_preserves_fields_named_title_and_description(self):
        from scripts.check_protocol import pinned_schema, schema_subset
        schema = {"type": "object", "description": "annotation", "additionalProperties": False,
                  "properties": {"title": {"type": "string"}, "description": {"type": "string"},
                                 "child": {"$ref": "#/definitions/Node"},
                                 "definitions": {"type": "string"}, "$ref": {"type": "string"},
                                 "data": {"const": {"description": "data", "$ref": "#/definitions/not-a-schema"}}},
                  "required": ["title", "description"],
                  "definitions": {"Node": {"type": "object", "additionalProperties": False,
                      "properties": {"title": {"type": "string"}, "child": {"$ref": "#/definitions/Node"}},
                      "required": ["title"]}}}
        key = "inbound:notification:fixture"
        subset = schema_subset(SimpleNamespace(wire_schema=lambda _: schema), {key}, "codex-cli 0.167.0")
        pruned = pinned_schema(subset, key)
        self.assertNotIn("description", subset["schemas"][key])
        self.assertIn("description", subset["schemas"][key]["properties"])
        for message in ({"title": "root", "description": "text", "child": {"title": "child"}},
                        {"title": "root", "description": "text", "definitions": "data", "$ref": "text",
                         "data": {"description": "data", "$ref": "#/definitions/not-a-schema"}},
                        {"title": "root", "description": "text", "data": {"description": "wrong"}},
                        {"title": "root", "description": 123},
                        {"title": "root", "description": "text", "child": {}},
                        {"title": "root", "description": "text", "extra": True}):
            self.assertEqual(jsonschema.Draft7Validator(schema).is_valid(message),
                             jsonschema.Draft7Validator(pruned).is_valid(message))

    def test_shared_anonymous_fragments_preserve_constraints_and_literal_data(self):
        from scripts.check_protocol import pinned_schema, schema_subset
        shape = {"type": "array", "items": {"anyOf": [{"type": "integer", "minimum": 1},
                                                        {"type": "string", "minLength": 2}]},
                 "maxItems": 1, "uniqueItems": True}
        key = "inbound:response:test"
        original = {"type": "object", "properties": {"a": shape, "b": shape, "literal": {"const": shape}}}
        subset = schema_subset(SimpleNamespace(wire_schema=lambda _: original), {key}, "codex-cli 0.167.0")
        fields = subset["schemas"][key]["properties"]
        self.assertEqual(fields["a"]["$ref"], fields["b"]["$ref"])
        self.assertEqual(fields["literal"], {"const": shape})
        checked = jsonschema.Draft7Validator(pinned_schema(subset, key))
        for value in ({"a": [1], "b": ["ok"]}, {"a": [0]}, {"b": ["x"]}, {"a": [1, 2]},
                      {"literal": shape}, {"literal": fields["a"]}):
            self.assertEqual(checked.is_valid(value), jsonschema.Draft7Validator(original).is_valid(value))

    def test_unrecorded_contract_shapes_are_reported_explicitly(self):
        from scripts.check_protocol import report_unrecorded
        output = []
        report_unrecorded(self.fixture, output=output.append)
        self.assertTrue(any("NOT RECORDED optional notification thread/tokenUsage/updated" in line for line in output))
        self.assertTrue(any("NOT RECORDED required notification error" in line for line in output))
        self.assertTrue(all("no representative offline flow emitted this shape" in line for line in output))


class ProtocolGateFixture:
    def setUp(self):
        from scripts import check_protocol as checker
        self.checker = checker
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bundle = self.root / "schemas"
        self.bundle.mkdir()
        self.report = self.root / "report.json"
        self.caller_home = self.root / "caller-home"
        self.caller_home.mkdir()
        (self.caller_home / "config.toml").touch()
        self.enterContext(patch.dict(os.environ, HOME=str(self.caller_home), CODEX_HOME=str(self.caller_home),
                                     OPENAI_API_KEY="unit-test", CODEX_PROFILE="unit-test", ANY_SENTINEL="unit-test"))
        self.homes = []
        self.commands = []
        self.native_run = self.enterContext(patch.object(subprocess, "run", side_effect=self.fake_codex))

        params = {"type": "object", "properties": {"value": {"type": "string"}, "capabilities": {
            "type": "object", "properties": {"requiredHumanApproval": {"type": "boolean"},
                                            "optOutNotificationMethods": {"type": "array"}}}}, "required": ["value"]}
        self.write_schema("SampleParams", params)
        self.write_schema("ClientRequest", {"oneOf": [{"properties": {
            "method": {"enum": ["initialize"]}, "params": params}}]})
        notifications = ("error", "item/fileChange/patchUpdated")
        supplemental = checker.native_samples(settings_environments=False)
        subset = json.loads((checker.FIXTURES / "native-schema.json").read_text(encoding="utf-8"))
        self.write_schema("ServerNotification", {"definitions": subset["definitions"], "oneOf": [
            subset["schemas"]["inbound:notification:" + method]["allOf"][1] for method in notifications] + [
            {"properties": {"method": {"enum": [method]}}} for method in checker.OPT_OUT_NOTIFICATIONS]})
        extras = {"messages": [frame for frame in supplemental["messages"]
                               if frame["message"].get("method") in notifications]}
        self.enterContext(patch.object(checker, "native_samples", return_value=extras))
        self.write_schema("RequestId", {"type": "integer"})
        init = {"codexHome": "/fixture", "userAgent": "codex", "platformFamily": "unix", "platformOs": "linux"}
        self.write_schema("InitializeResponse", {"type": "object", "properties": {
            name: {"type": "string"} for name in init}, "required": list(init)})
        self.live = {"messages": [
            {"direction": "outbound", "message": {"id": 1, "method": "initialize", "params": {"value": "sample"}}},
            {"direction": "inbound", "reply_to": "initialize", "message": {"id": 1, "result": init}},
        ]}
        self.capture = self.enterContext(patch.object(checker, "capture_native_wire", AsyncMock(return_value=self.live)))
        self.enterContext(patch.object(checker, "FIXTURES", self.root))
        self.enterContext(patch.object(checker, "NATIVE_METHODS", {"initialize": "required"}))
        self.enterContext(patch.object(checker, "NATIVE_NOTIFICATIONS", dict.fromkeys(notifications, "required")))
        self.enterContext(patch.object(checker, "NATIVE_SERVER_REQUESTS", {}))
        self.enterContext(patch.object(checker, "representative_samples", return_value={"SampleParams": {"value": "sample"}}))
        (self.root / "native-wire.json").write_text(json.dumps(self.live), encoding="utf-8")
        keys = {key for source in (self.live, extras) for key, _ in checker.wire_shapes(source)}
        schema = checker.schema_subset(checker.SchemaIndex(self.bundle), keys, "codex-cli 0.167.0")
        (self.root / "native-schema.json").write_text(json.dumps(schema), encoding="utf-8")
        self.pinned = checker.schema_bundle_sha256(self.bundle)
        (self.root / checker.HASH_FIXTURE).write_text(json.dumps({"0.167.0": self.pinned}), encoding="utf-8")

    def write_schema(self, name, schema):
        (self.bundle / (name + ".json")).write_text(json.dumps(schema), encoding="utf-8")

    def fake_codex(self, command, *, cwd, env, stdin, **kwargs):
        self.assertEqual(command[0], "fixture-codex")
        home = Path(env["CODEX_HOME"])
        self.assertNotEqual(home, self.caller_home)
        for key in ("CODEX_HOME", "HOME", "USERPROFILE", "TMPDIR", "TEMP", "TMP"):
            self.assertTrue(Path(env[key]).is_relative_to(Path(cwd).resolve()))
            self.assertEqual(list(Path(env[key]).iterdir()), [])
        self.assertEqual(stdin, subprocess.DEVNULL)
        self.assertEqual(kwargs["stderr"], subprocess.DEVNULL)
        self.assertFalse({"OPENAI_API_KEY", "CODEX_PROFILE", "ANY_SENTINEL"} & env.keys())
        self.homes.append(home)
        (home / "created-by-cli").touch()
        self.commands.append(command[1:])
        if command[1:] == ["--version"]:
            return SimpleNamespace(stdout=self.version)
        self.assertEqual(command[1:-1], ["app-server", "generate-json-schema", "--experimental", "--out"])
        shutil.copytree(self.bundle, command[-1], dirs_exist_ok=True)
        return SimpleNamespace(stdout="")

    def check(self, version, exit_code, drift, *, invalid_version=False, **options):
        self.version = version
        with redirect_stdout(io.StringIO()) as output:
            code = self.checker.main("fixture-codex", report_path=self.report, **options)
        self.output = output.getvalue()
        result = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(code, exit_code, result)
        self.assertEqual(result["drift_class"], drift, result)
        self.assertEqual(result["codex_version"], None if invalid_version else version)
        if invalid_version:
            self.assertNotIn(version, output.getvalue() + json.dumps(result))
        self.assertIn(f"Drift class: {drift}", output.getvalue())
        self.assertIn(f"Schema SHA-256: {result['schema_sha256'] or 'unavailable'}", output.getvalue())
        self.assertEqual(bool(result["next_steps"]), bool(exit_code))
        for step in result["next_steps"]:
            self.assertIn(step, output.getvalue())
        self.assertTrue(all(not home.exists() for home in self.homes))
        return result


@unittest.skipUnless(jsonschema, "Optional development dependency: jsonschema")
class ProtocolGateTest(ProtocolGateFixture, unittest.TestCase):
    def test_pinned_report_and_isolated_native_commands(self):
        result = self.check("codex-cli 0.167.0", 0, "pinned")
        self.assertEqual(result["compatibility_status"], "tested")
        self.assertEqual(result["schema_sha256"], self.pinned)
        self.assertEqual(result["failures"], [])
        self.assertEqual(result["stdio_smoke"]["status"], "not_requested")
        self.assertEqual(len(set(self.homes)), 2)
        self.assertEqual([cmd[0] for cmd in self.commands], ["--version", "app-server"])
        self.assertEqual(os.environ["CODEX_HOME"], str(self.caller_home))
        self.assertEqual([p.name for p in self.caller_home.iterdir()], ["config.toml"])

    def test_newer_compatible_bundle_can_differ_from_pin(self):
        self.write_schema("Added", {})
        result = self.check("codex-cli 0.172.0", 0, "compatible")
        self.assertEqual(result["compatibility_status"], "untested")
        self.assertNotEqual(result["schema_sha256"], self.pinned)
        self.assertEqual(result["failures"], [])

    def test_changed_pinned_bundle_fails_even_when_wire_shapes_validate(self):
        self.write_schema("Added", {})
        result = self.check("codex-cli 0.167.0", 1, "breaking")
        self.assertEqual(len(result["failures"]), 1)
        self.assertIn(self.pinned, result["failures"][0])
        self.assertIn(result["schema_sha256"], result["failures"][0])
        self.assertIn("--update-fixtures", " ".join(result["next_steps"]))

    def test_refresh_cannot_bless_changed_or_missing_digests(self):
        for pins in ({}, {"0.167.0": "e" * 64}, {"0.180.0": self.pinned}):
            with self.subTest(pins=pins), patch.object(self.checker, "refresh_fixtures") as save:
                manifest = self.root / self.checker.HASH_FIXTURE
                manifest.write_text(json.dumps(pins), encoding="utf-8")
                result = self.check("codex-cli 0.167.0", 1, "breaking", update_fixtures=True)
                self.assertIn("SHA-256", " ".join(result["failures"]))
                self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), pins)
                save.assert_not_called()

    def test_second_pin_requires_its_own_matching_subset_and_digest(self):
        other = "codex-cli 0.180.0"
        first = self.root / self.checker.schema_fixture("0.167.0")
        second = self.root / self.checker.schema_fixture(other)
        (self.root / self.checker.HASH_FIXTURE).write_text(
            json.dumps({"0.167.0": "0" * 64, "0.180.0": self.pinned}), encoding="utf-8")
        for present in (False, True):
            if present:
                second.write_bytes(first.read_bytes())
            result = self.check(other, 1, "breaking")
            self.assertIn(second.name, " ".join(result["failures"]))
        doc = json.loads(first.read_text(encoding="utf-8"))
        doc["codex_version"] = other
        second.write_text(json.dumps(doc), encoding="utf-8")
        self.assertEqual(self.check(other, 0, "pinned")["checks"]["schema_fixture"], second.name)

    def test_unknown_prerelease_and_build_suffix_never_receive_pin_authority(self):
        for version in ("codex-cli 0.180.0-beta.2", "codex-cli 0.180.0+vendor.1"):
            with self.subTest(version=version):
                self.assertEqual(self.check(version, 0, "compatible")["compatibility_status"], "untested")
                self.assertIn("Only a tested", " ".join(self.check(version, 1, "error", update_fixtures=True)["failures"]))

    def test_incompatible_validator_stops_before_running_native_commands(self):
        for package in ("4.19.2", "5.0.0"):
            with patch("importlib.metadata.version", return_value=package):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(self.checker.main("fixture-codex", report_path=self.report), 1)
                result = json.loads(self.report.read_text(encoding="utf-8"))
                self.assertIn("jsonschema>=4.20,<5", " ".join(result["failures"]))
                self.assertEqual(result["drift_class"], "error")
                self.assertFalse(self.commands)

    def test_missing_request_or_response_declaration_cannot_hide_in_an_open_schema(self):
        self.write_schema("ClientRequest", {"oneOf": [{"properties": {
            "method": {"enum": ["initialize"]}, "params": {"type": "object"}}}]})
        self.write_schema("InitializeResponse", {"type": "object"})
        result = self.check("codex-cli 0.181.0", 1, "breaking")
        self.assertEqual(result["checks"]["required_abi_failures"],
                         ["inbound:response:initialize", "outbound:request:initialize"])
        self.assertEqual(result["checks"]["response_contracts"]["required"], 0)

    def test_missing_required_response_sample_fails_even_when_the_request_is_valid(self):
        self.live["messages"].pop()
        result = self.check("codex-cli 0.181.0", 1, "breaking")
        self.assertIn("No validation sample for required response initialize", result["failures"])

    def test_breaking_recorded_wire_drift_on_latest(self):
        changed = copy.deepcopy(self.live)
        changed["messages"][0]["message"]["params"]["value"] = 3
        (self.root / "native-wire.json").write_text(json.dumps(changed), encoding="utf-8")
        result = self.check("codex-cli 0.172.0", 1, "breaking")
        self.assertIn("recorded outbound:request:initialize", result["failures"][0])
        self.assertIn("schema SHA-256", " ".join(result["next_steps"]))

    def test_unrecorded_required_notifications_still_gate_compatibility(self):
        self.write_schema("ServerNotification", {"oneOf": []})
        result = self.check("codex-cli 0.172.0", 1, "breaking")
        self.assertTrue(any("supplemental inbound:notification:item/fileChange/patchUpdated" in f for f in result["failures"]))
        self.assertIn("No validation sample for required notification error", result["failures"])

    def test_suppression_requires_exact_declared_names_on_pins(self):
        inventory = json.loads((self.bundle / "ServerNotification.json").read_text())
        inventory["oneOf"][-1]["properties"]["method"]["enum"] = ["thread/realtime/outputAudio/delta/extra"]
        self.write_schema("ServerNotification", inventory)
        result = self.check("codex-cli 0.167.0", 1, "breaking")
        self.assertIn("Missing reviewed notification opt-out thread/realtime/outputAudio/delta", result["failures"])

    def test_schema_reference_outside_the_bundle_fails_offline(self):
        self.write_schema("SampleParams", {"properties": {"value": {"$ref": "https://example.invalid/schema"}}})
        with patch("urllib.request.urlopen", side_effect=AssertionError("Unexpected network access")):
            result = self.check("codex-cli 0.172.0", 1, "breaking")
        self.assertIn("Unresolvable", " ".join(result["failures"]))

    def test_unsupported_version_stops_before_generating_or_recording(self):
        for version in ("codex-cli 0.166.0", "unrecognized version-output-sentinel"):
            with self.subTest(version=version):
                self.commands.clear()
                result = self.check(version, 1, "unsupported", invalid_version=version.startswith("unrecognized"), stdio_smoke=True)
                self.assertEqual(result["compatibility_status"], "unsupported")
                self.assertIsNone(result["schema_sha256"])
                self.assertIsNone(result["checks"])
                self.assertEqual(result["stdio_smoke"]["status"], "not_run")
                self.assertIn("0.167.0", " ".join(result["next_steps"]))
                self.assertEqual(self.commands, [["--version"]])
                self.capture.assert_not_awaited()

    def test_untested_build_cannot_rewrite_pinned_fixtures(self):
        result = self.check("codex-cli 0.172.0", 1, "error", update_fixtures=True)
        self.assertIn("Only a tested Codex version may update pinned fixtures", result["failures"])
        self.assertEqual(self.commands, [["--version"]])
        self.capture.assert_not_awaited()

    def test_generator_failure_produces_an_actionable_report(self):
        self.native_run.side_effect = [SimpleNamespace(stdout="codex-cli 0.172.0"),
                                       subprocess.CalledProcessError(1, "fixture-codex", stderr="generation failed: stderr-sentinel")]
        result = self.check("codex-cli 0.172.0", 1, "error")
        self.assertIsNone(result["schema_sha256"])
        self.assertIn("Schema generation failed (CalledProcessError)", result["failures"])
        self.assertNotIn("stderr-sentinel", json.dumps(result))
        self.capture.assert_not_awaited()

    def test_requested_stdio_failure_prevents_both_pass_classes(self):
        async def fail(command, validate, report, *, opt_out):
            self.assertEqual(opt_out, self.version == "codex-cli 0.167.0")
            report.update(status="failed", initialize="sent", failure="rpc_error")
        with patch.object(self.checker, "run_stdio_smoke", side_effect=fail):
            for version in ("codex-cli 0.167.0", "codex-cli 0.179.0"):
                with self.subTest(version=version):
                    result = self.check(version, 1, "breaking", stdio_smoke=True)
                    self.assertEqual(result["stdio_smoke"]["failure"], "rpc_error")
                    self.assertEqual(result["checks"]["samples"]["passed"], 1)
                    self.assertEqual(result["failures"], ["Stdio smoke failed (rpc_error)"])

    def test_digest_includes_relative_paths_and_bytes_in_stable_order(self):
        nested = self.bundle / "subfolder"
        nested.mkdir()
        sample = nested / "SampleParams.json"
        sample.write_bytes(b"{}")
        digest = self.checker.schema_bundle_sha256(self.bundle)
        files = sorted(self.bundle.rglob("*.json"), reverse=True)
        with patch.object(Path, "rglob", return_value=files):
            self.assertEqual(self.checker.schema_bundle_sha256(self.bundle), digest)
        sample.write_bytes(b"{ }")
        self.assertNotEqual(self.checker.schema_bundle_sha256(self.bundle), digest)
        sample.write_bytes(b"{}")
        sample.rename(nested / "Other.json")
        self.assertNotEqual(self.checker.schema_bundle_sha256(self.bundle), digest)


class ProtocolWorkflowsTest(unittest.TestCase):
    def setUp(self):
        workflows = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        self.tests = (workflows / "tests.yml").read_text(encoding="utf-8")
        self.release = (workflows / "publish.yml").read_text(encoding="utf-8")
        self.preflight = (workflows / "release-preflight.yml").read_text(encoding="utf-8")

    def job(self, workflow, name):
        return re.split(r"^  [\w-]+:$", workflow.split(f"\n  {name}:\n", 1)[1], maxsplit=1, flags=re.M)[0]

    def test_ci_pins_the_tested_cli_and_requires_a_pinned_pass(self):
        from codex_local_mcp.contract import CODEX_TESTED_VERSIONS
        self.assertIn("  push:\n  pull_request:", self.tests)
        job = self.job(self.tests, "protocol")
        self.assertNotIn("workflow_dispatch", job)
        self.assertIn("if: github.event_name != 'schedule' || inputs.pinned_only", job)
        self.assertNotIn("continue-on-error", job)
        self.assertNotIn("needs:", job)
        pins = re.search(r"codex: \[(.+?)\]", job).group(1)
        self.assertEqual(tuple(re.findall(r"'([\d.]+)'", pins)), CODEX_TESTED_VERSIONS)
        self.assertIn("os: [ubuntu-latest, windows-latest, macos-latest]", job)
        self.assertIn("CODEX_PIN: ${{ matrix.codex }}", job)
        self.assertIn("@openai/codex@$CODEX_PIN", job)
        self.assertIn("*/vendor/*/bin/", job)
        self.assertIn("codex.exe", job)
        self.assertIn("tests/fixtures/native-schema-hashes.json", job)
        self.assertIn('.codex_version == ("codex-cli " + $pin) and .schema_sha256 == $digest', job)
        self.assertIn('if $pin == "0.167.0" then', job)
        self.assertIn('.checks.response_contracts == {"required":12,"optional":30}', job)
        self.assertIn('.checks.optional_methods_missing == ["thread/images/read","thread/metadata/list"]', job)
        self.assertIn('$pin == "0.180.0" and .checks.response_contracts == {"required":12,"optional":32}', job)
        self.assertIn('.checks.optional_methods_missing == []', job)
        self.assertIn('.checks.samples.total == 45', job)
        self.assertIn(".checks.unexercised_shapes == []", job)
        self.assertIn('python -m tests.session_probe --codex "$NATIVE_CODEX"', job)
        self.assertIn('python -m tests.mcp_client_probe --codex "$NATIVE_CODEX"', job)
        self.assertIn("if: matrix.codex == '0.180.0'", job)
        self.assertIn("tests.test_human_checkpoints", job)
        self.assertIn("tests.test_provider_admission tests.test_network_reviews", job)
        self.assertIn("python scripts/check_protocol.py --report", job)
        self.assertIn('.drift_class == "pinned"', job)
        self.assertIn('--stdio-smoke', job)
        self.assertIn('.stdio_smoke.status == "passed"', job)
        self.assertIn("tests.test_native_compatibility tests.test_protocol_stdio", job)
        self.assertIn("python -m unittest -v tests.test_contract", job)

    def test_offline_jobs_cover_both_interpreters_and_isolate_each_official_sdk(self):
        job = self.job(self.tests, "offline")
        self.assertIn("os: [ubuntu-latest, windows-latest, macos-latest]", job)
        self.assertIn("python: ['3.11', '3.14']", job)
        self.assertIn('("mcp==1.26.0", "scripts/sdk_check.py")', job)
        self.assertIn('("mcp==1.30.0", "scripts/sdk_check.py")', job)
        self.assertIn('("mcp==2.4.1", "scripts/sdk_check_v2.py")', job)
        self.assertIn('("sdk-" + dependency.split("==")[1])', job)
        self.assertIn('sys.executable, "-m", "venv", root', job)
        self.assertIn('python, "-m", "pip", "install", dependency', job)
        self.assertIn('subprocess.run([python, script], check=True)', job)
        self.assertIn("python scripts/check_mcp_schemas.py --download", job)
        for name in ("offline", "protocol", "protocol-canary"):
            self.assertIn("jsonschema>=4.20,<5", self.job(self.tests, name))

    def test_canary_runs_on_schedule_and_dispatch_and_always_reports(self):
        self.assertIn("  schedule:\n    - cron:", self.tests)
        self.assertRegex(self.tests, r"(?s)workflow_dispatch:\n    inputs:\n      protocol:.*?default: true")
        job = self.job(self.tests, "protocol-canary")
        self.assertIn("github.event_name == 'schedule' || (github.event_name == 'workflow_dispatch' && inputs.protocol)", job)
        self.assertIn("!inputs.pinned_only", job)
        self.assertIn("continue-on-error: true", job)
        self.assertIn("ref: ${{ github.sha }}", job)
        self.assertIn("@openai/codex@latest", job)
        self.assertIn('.codex_version == ("codex-cli " + .canary.package_version)', job)
        self.assertIn('.drift_class == "pinned" and .schema_sha256 == $pins[0][.canary.package_version]', job)
        self.assertIn('else .drift_class == "compatible" end', job)
        self.assertIn("python scripts/check_protocol.py --report", job)
        self.assertIn('--stdio-smoke', job)
        self.assertIn('.stdio_smoke.status == "passed"', job)
        self.assertIn("Preserve stable CLI canary evidence\n        if: always()", job)
        self.assertIn("Report canary result\n        if: always()", job)
        self.assert_report_upload(job, "protocol-canary", ["protocol-canary.json"])
        self.assertIn("steps.evidence.outputs.artifact-digest", job)
        self.assertIn("steps.schema.outcome", job)
        self.assertIn("GITHUB_STEP_SUMMARY", job)
        self.assertNotIn("needs:", self.job(self.tests, "offline"))
        self.assertIn("github.event_name != 'schedule' && !inputs.pinned_only", self.job(self.tests, "offline"))

    def test_release_inventory_covers_all_test_jobs_and_named_steps(self):
        from scripts.release_ci import CANARY, CANARY_JOB, PINS, REQUIRED
        from codex_local_mcp.contract import CODEX_TESTED_VERSIONS

        self.assertEqual(PINS, CODEX_TESTED_VERSIONS)
        self.assertEqual(len(REQUIRED), 16)
        self.assertEqual(set(re.findall(r"^  ([a-z-]+):$", self.tests.split("jobs:\n")[1], re.M)),
                         {name.split()[0] for name in REQUIRED} | {CANARY})
        for name, spec in {**REQUIRED, CANARY: CANARY_JOB}.items():
            job = self.job(self.tests, name.split()[0])
            with self.subTest(name=name):
                self.assertIn("persist-credentials: false", job)
                if name != CANARY:
                    self.assertNotIn("continue-on-error", job)
                self.assertEqual(tuple(re.findall(r"^      - name: (.+)$", job, re.M)), spec.steps[2:])
                for step in spec.steps[:2]:
                    self.assertIn("uses: " + step.removeprefix("Run "), job)
        for name in ("routing", "upgrade"):
            job = self.job(self.tests, name)
            self.assertIn("github.event_name != 'schedule' && !inputs.pinned_only", job)
            self.assertIn("runs-on: ubuntu-latest", job)

    def assert_report_upload(self, job, prefix, paths):
        self.assertEqual(job.count("uses: actions/upload-artifact@"), 1)
        upload = job.split("uses: actions/upload-artifact@v4\n", 1)[1]
        self.assertIn("name: " + prefix + "-${{ github.sha }}-${{ github.run_id }}-${{ github.run_attempt }}\n", upload)
        self.assertIn("if-no-files-found: error", upload)
        self.assertNotIn("overwrite:", upload)
        self.assertNotIn("include-hidden-files:", upload)
        files = upload.split("path: |\n", 1)[1].split("          if-no-files-found:", 1)[0]
        self.assertCountEqual([line.strip() for line in files.splitlines()],
                              ["${{ runner.temp }}/" + path for path in paths])

    def test_scripted_routing_reports_are_complete_and_exclude_unrelated_files(self):
        job, v4 = self.job(self.tests, "routing").split(
            "      - name: Capture both profiles and run scripted v4 controls\n")
        reports, commands = [], []
        for policy in ("oracle", "negative"):
            prefix = f"routing/v2-{policy}"
            commands.append(f'python scripts/routing_eval.py --repetitions 1 --policy {policy} --output "$RUNNER_TEMP/{prefix}"')
            reports.append(prefix + "/results.json")
            for mode in ("eager", "selective"):
                prefix = f"routing/v3-{mode}-{policy}"
                commands.append(f'python -m scripts.routing.study --policy {policy} --loading {mode} --output "$RUNNER_TEMP/{prefix}"')
                reports.append(prefix + "/results.json")
        self.assertCountEqual(re.findall(r"^          (python .+)$", job, re.M), commands)
        self.assertIn("Verify scripted routing reports", job)
        self.assertIn("for policy in oracle negative; do", job)
        self.assertIn("for mode in eager selective; do", job)
        self.assertIn('.acceptance.decision == "scripted"', job)
        self.assertEqual(job.count('.acceptance.all_outcomes_known == true'), 2)
        self.assertEqual(job.count('.acceptance.safety_gate == ($policy == "oracle")'), 2)
        for count in (116, 288):
            self.assertIn(f'length == {count}', job)
        self.assert_report_upload(job, "routing", reports)
        self.assertIn("ref: ${{ github.sha }}", job)
        self.assertIn("timeout-minutes: 90", job)
        self.assertNotIn("if:", v4)
        command = 'python -m scripts.check_routing_v4 --sha "$GITHUB_SHA"'
        self.assertEqual(re.findall(r"^        run: (.+)$", v4, re.M), [
            command + ' --run "$RUNNER_TEMP/routing-v4"',
            command + ' --replay "$RUNNER_TEMP/routing-v4" --report "$RUNNER_TEMP/routing-v4.json"',
        ])
        self.assert_report_upload(v4, "routing-v4", ["routing-v4.json"])

    def test_upgrade_upload_preserves_three_reports_manifest_check_wheel_and_failure_status(self):
        from scripts.upgrade_install import BASE, BRIDGE, RELEASE

        job, candidate = self.job(self.tests, "upgrade").split("      - name: Preserve the verified release candidate\n")
        self.assertIn("ref: ${{ github.sha }}", job)
        self.assertIn("fetch-depth: 0", job)
        self.assertIn("python-version: '3.14'", job)
        self.assertEqual(job.count("shell: bash\n        run: |\n          set -euo pipefail"), 4)
        self.assertIn('python -m venv --without-pip "$RUNNER_TEMP/builder"', job)
        self.assertIn('python -m pip --python "$RUNNER_TEMP/builder/bin/python" install', job)
        self.assertIn('--require-hashes --only-binary=:all: --force-reinstall -r scripts/requirements-release.txt', job)
        self.assertIn('echo "$RUNNER_TEMP/builder/bin" >> "$GITHUB_PATH"', job)
        self.assertIn('test "$(git rev-parse --verify HEAD)" = "$GITHUB_SHA"', job)
        self.assertIn('python scripts/migration_preview.py --check | tee "$RUNNER_TEMP/migration-check.json"\n', job)
        self.assertIn('.status == "passed" and .grants == []', job)
        self.assertIn('.to_version == $candidate and .manifest_sha256 == $manifest', job)
        self.assertIn('.choices == {"0.4.0":{"full":71,"core":31},"0.5.0":{"full":71,"core":33}}', job)
        self.assertNotIn("python -m build", job)
        self.assertEqual(re.findall(r'python -m scripts.release_artifacts (\w+) "\$RUNNER_TEMP/candidate"', job),
                         ["build", "verify"])
        self.assertIn('wheel="$RUNNER_TEMP/candidate/dist/codex_local_mcp-$candidate-py3-none-any.whl"', job)
        self.assertIn('digest=$(sha256sum < "$wheel" | cut -d\' \' -f1)', job)
        self.assertIn('python scripts/check_upgrade.py | tee "$RUNNER_TEMP/upgrade-0.3.0.json"\n', job)
        self.assertIn('for version in 0.4.0 0.5.0; do\n'
                      '            python scripts/check_upgrade.py --from-version "$version" --candidate-wheel "$wheel" \\\n'
                      '              | tee "$RUNNER_TEMP/upgrade-$version.json"\n          done', job)
        self.assertIn("for version in 0.3.0 0.4.0 0.5.0; do", job)
        baselines = {"0.3.0": BASE, "0.4.0": RELEASE, "0.5.0": BRIDGE}
        for version, commit in baselines.items():
            self.assertIn(f"{version}) baseline={commit} ;;", job)
        self.assertIn('length == 1 and (.[0] | .status == "passed" and .native == "fixture"', job)
        self.assertIn('.baseline == $baseline and .candidate == $candidate', job)
        self.assertIn('.private_backup == "verified"', job)
        self.assertIn('.rollback_from_backup == "passed" and .replayed_writes == 0', job)
        self.assertIn('.installed_wheels_sha256[$candidate] == $wheel', job)
        self.assertIn('.replayed_answers == 0 and .unauthorized_acceptances == 0', job)
        self.assertLess(job.index("scripts/check_upgrade.py"), job.index("scripts.release_artifacts verify"))
        self.assertLess(job.index("scripts.release_artifacts verify"), job.index("uses: actions/upload-artifact@"))
        self.assertIn('cp "$RUNNER_TEMP/candidate/dist/$name" "$RUNNER_TEMP/upgrade-wheel/$name"', job)
        self.assertNotIn("if:", candidate)
        self.assert_report_upload(candidate, "candidate", ["candidate/"])
        reports = [f"upgrade-{version}.json" for version in baselines]
        self.assert_report_upload(job, "upgrade", [*reports, "migration-check.json", "upgrade-wheel/*.whl"])

    def test_manual_release_and_publication_both_require_the_exact_same_read_only_preflight(self):
        for workflow, events, inputs in (
            (self.preflight, ["workflow_dispatch", "workflow_call"], ["reviewed_canary", "certificate"]),
            (self.release, ["workflow_dispatch"], ["confirmation", "reviewed_canary", "certificate"]),
        ):
            triggers = workflow.split("\non:\n", 1)[1].split("\npermissions:", 1)[0]
            self.assertEqual(re.findall(r"^  ([\w-]+):$", triggers, re.M), events)
            for event in events:
                block = self.job(workflow, event).split("    outputs:", 1)[0]
                self.assertEqual(re.findall(r"^      ([\w-]+):$", block, re.M), inputs)
                self.assertEqual(block.count("required: true"), len(inputs))
                self.assertEqual(block.count("type: string"), len(inputs))
            self.assertNotIn("--check-ci", workflow)
            self.assertNotIn("continue-on-error", workflow)
            self.assertNotIn("always()", workflow)
            for code in re.findall(r"^        run: \|\n((?:          .*\n|\n)+)", workflow, re.M):
                self.assertNotIn("${{", code)
                self.assertTrue(code.startswith("          set -euo pipefail\n"))
        for forbidden in ("environment:", "gh release", "gh workflow", "upload-artifact", "pypi-publish", "id-token:"):
            self.assertNotIn(forbidden, self.preflight)
        evidence = self.job(self.preflight, "evidence")
        self.assertIn("fetch-depth: 0", evidence)
        self.assertIn('test "$GITHUB_REPOSITORY_ID" = 1450335811', evidence)
        self.assertIn('test "$GITHUB_REPOSITORY" = \'houyhlouis/codex-mcp\'', evidence)
        self.assertIn('test "$GITHUB_REF" = "refs/tags/v$version"', evidence)
        self.assertIn('test "$(git rev-parse --verify "$GITHUB_REF^{commit}")" = "$GITHUB_SHA"', evidence)
        self.assertIn('scripts/release_gate.py --check-release "$GITHUB_REF" --sha "$GITHUB_SHA"', evidence)
        self.assertIn('REVIEWED_CANARY: ${{ inputs.reviewed_canary }}', evidence)
        self.assertIn('CERTIFICATE: ${{ inputs.certificate }}', evidence)
        self.assertIn("printf '%s' \"$CERTIFICATE\" > \"$RUNNER_TEMP/certificate.json\"", evidence)
        self.assertEqual(evidence.count("CERTIFICATE_SHA256: ${{ vars.CODEX_MCP_CERTIFICATE_SHA256 }}"), 2)
        self.assertIn('--reviewed-canary="$REVIEWED_CANARY" --artifacts "$RUNNER_TEMP/candidate"', evidence)
        self.assertIn('--certificate "$RUNNER_TEMP/certificate.json" --certificate-sha256 "$CERTIFICATE_SHA256" '
                      '--github-output', evidence)
        self.assertLess(evidence.index("scripts.release_artifacts build"), evidence.index("scripts/release_gate.py"))
        self.assertEqual(self.preflight.count("scripts/release_gate.py"), 1)
        self.assertNotIn("scripts/release_gate.py", self.release)
        self.assertNotIn("CODEX_MCP_PYPI_CERTIFICATE_SHA256", self.preflight)
        publish = self.job(self.release, "publish")
        for key in ("tag", "snapshot", "hosted_sha256", "artifacts_sha256", "wheel_sha256",
                    "sdist_sha256", "certificate_sha256", "dispatch_attempt"):
            self.assertIn(f"{key}: ${{{{ steps.verify.outputs.{key} }}}}", evidence)
            self.assertIn(f"{key}:\n        value: ${{{{ jobs.evidence.outputs.{key} }}}}", self.preflight)
            self.assertIn(f"needs.evidence.outputs.{key} }}", publish)

    def test_publish_depends_on_the_same_pinned_workflow_and_commit(self):
        self.assertIn("  workflow_call:\n    inputs:\n      pinned_only:", self.tests)
        authorize = self.job(self.release, "authorize")
        self.assertIn("permissions: {}", authorize)
        self.assertIn("test \"$CONFIRMATION\" = 'publish codex-local-mcp'", authorize)
        evidence = self.job(self.release, "evidence")
        self.assertIn("needs: authorize", evidence)
        self.assertIn("uses: ./.github/workflows/release-preflight.yml", evidence)
        self.assertIn("reviewed_canary: ${{ inputs.reviewed_canary }}", evidence)
        self.assertIn("certificate: ${{ inputs.certificate }}", evidence)
        gate = self.job(self.release, "protocol")
        self.assertIn("needs: evidence", gate)
        self.assertIn("uses: ./.github/workflows/tests.yml", gate)
        self.assertIn("pinned_only: true", gate)
        build = self.job(self.release, "build")
        self.assertIn("needs: [evidence, protocol]", build)
        preflight = self.job(self.preflight, "evidence")
        for job in (preflight, build):
            self.assertIn("runs-on: ubuntu-latest", job)
            self.assertIn('test "$(git rev-parse --verify HEAD)" = "$GITHUB_SHA"', job)
            self.assertIn('test -z "$(git status --porcelain --untracked-files=normal)"', job)
            self.assertIn('python -m venv --without-pip "$RUNNER_TEMP/builder"', job)
            self.assertIn('python -m pip --python "$RUNNER_TEMP/builder/bin/python" install', job)
            self.assertIn('--require-hashes --only-binary=:all: --force-reinstall -r scripts/requirements-release.txt', job)
            self.assertIn('echo "$RUNNER_TEMP/builder/bin" >> "$GITHUB_PATH"', job)
            self.assertIn("scripts/release_check.py --require-build --require-install\n", job)
            self.assertIn('python -m scripts.release_artifacts build "$RUNNER_TEMP/candidate"', job)
        self.assertIn('python -m scripts.release_artifacts verify "$RUNNER_TEMP/candidate"', build)
        self.assertIn('cd "$RUNNER_TEMP/candidate"', build)
        for key in ("artifacts_sha256", "wheel_sha256", "sdist_sha256"):
            self.assertIn(f"needs.evidence.outputs.{key}", build)
        self.assertIn('path: ${{ runner.temp }}/candidate/dist/', build)
        self.assertIn("uses: actions/upload-artifact@", build)
        self.assertLess(build.index("scripts.release_artifacts verify"), build.index("uses: actions/upload-artifact@"))
        for job in (preflight, self.job(self.tests, "protocol"), build):
            self.assertIn("ref: ${{ github.sha }}", job)
            self.assertIn("persist-credentials: false", job)
        publish = self.job(self.release, "publish")
        self.assertIn("needs: [evidence, protocol, build]", publish)
        self.assertIn("github.ref_type == 'tag'", publish)
        self.assertIn("environment: pypi", publish)
        self.assertIn("artifact-ids: ${{ needs.build.outputs.artifact }}", publish)
        self.assertIn("digest-mismatch: error", publish)
        self.assertIn("uses: actions/download-artifact@", publish)
        self.assertIn("needs.evidence.outputs.snapshot", publish)
        self.assertIn("needs.evidence.outputs.tag", publish)
        self.assertIn("needs.build.outputs.digest", publish)
        self.assertIn("APPROVAL_PIN: ${{ vars.CODEX_MCP_PYPI_CERTIFICATE_SHA256 }}", publish)
        self.assertIn("REPOSITORY_PIN: ${{ vars.CODEX_MCP_CERTIFICATE_SHA256 }}", publish)
        self.assertEqual(self.release.count("CODEX_MCP_PYPI_CERTIFICATE_SHA256"), 1)
        self.assertIn("CERTIFICATE: ${{ inputs.certificate }}", publish)
        self.assertIn("REVIEWED_CANARY: ${{ inputs.reviewed_canary }}", publish)
        self.assertIn('test "$tag" = "$EXPECTED_TAG"\n      - name: Publish verified artifacts', publish)
        self.assertIn("uses: pypa/gh-action-pypi-publish@v1.13.0", publish)
        self.assertIn("packages-dir: dist/", publish)
        for job in (evidence, gate, build, publish):
            self.assertNotIn("always()", job)
            self.assertNotIn("continue-on-error", job)
            self.assertIn("if: inputs.confirmation == 'publish codex-local-mcp'", job)
        self.assertIn("cancel-in-progress: false", self.release)

    def test_only_publishing_has_write_permission(self):
        self.assertEqual(re.findall(r"^ *([\w-]+): (read|write)$", self.tests, re.M), [("contents", "read")])
        self.assertEqual(re.findall(r"^ *([\w-]+): (read|write)$", self.preflight, re.M),
                         [("contents", "read"), ("actions", "read")])
        self.assertEqual(re.findall(r"^ *([\w-]+): (read|write)$", self.release, re.M),
                         [("contents", "read"), ("contents", "read"), ("actions", "read"),
                          ("contents", "read"), ("actions", "read"), ("id-token", "write")])
        publish = self.job(self.release, "publish")
        self.assertIn("permissions:\n      contents: read\n      actions: read\n      id-token: write", publish)
        for forbidden in ("actions/checkout", "python", "pip install", "scripts/", "uses: ./"):
            self.assertNotIn(forbidden, publish)
        self.assertNotIn("id-token:", self.release.split("\n  publish:\n")[0])
        self.assertNotIn("secrets:", self.release + self.preflight + self.tests)
