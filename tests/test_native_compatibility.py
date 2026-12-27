"""Synthetic native schema changes, without running an installed Codex."""

import copy
import json
import unittest
from unittest.mock import patch

from codex_local_mcp.contract import NATIVE_METHODS, NATIVE_RESPONSE_SCHEMAS
from tests.test_protocol_check import ProtocolGateFixture, jsonschema


CANARY = "codex-cli 0.179.0"
PIN = "codex-cli 0.167.0"


@unittest.skipUnless(jsonschema, "Optional development dependency: jsonschema")
class NativeCompatibilityTest(ProtocolGateFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.write_schema("RequestId", {"type": "integer"})
        self.capture.side_effect = self.capture_raw

    async def capture_raw(self, validate):
        for shape, frame in self.checker.wire_shapes(self.live):
            if shape.startswith("inbound:"):
                validate(shape, frame)
        return self.live

    def add_client_request(self, method, *, declared=False, documents=False):
        self.checker.NATIVE_METHODS[method] = NATIVE_METHODS[method]
        response = NATIVE_RESPONSE_SCHEMAS[method]
        params = response.removesuffix("Response") + "Params"
        values = {"value": "test"}
        schema = {"type": "object", "required": ["value"], "properties": {"value": {"type": "string"}}}
        self.checker.representative_samples.return_value[params] = values
        if declared:
            inventory = json.loads((self.bundle / "ClientRequest.json").read_text())
            inventory["oneOf"].append({"properties": {"method": {"enum": [method]}, "params": schema}})
            self.write_schema("ClientRequest", inventory)
        if documents:
            self.write_schema(params, schema)
            self.write_schema(response, schema)
        number = len(self.live["messages"]) + 1
        self.live["messages"].extend([
            {"direction": "outbound", "message": {"id": number, "method": method, "params": values}},
            {"direction": "inbound", "reply_to": method, "message": {"id": number, "result": values}},
        ])
        self.save_recorded()

    def save_recorded(self):
        (self.root / "native-wire.json").write_text(json.dumps(self.live), encoding="utf-8")

    def test_absence_of_multiple_optional_methods_covers_raw_live_recorded_and_sample_shapes(self):
        self.add_client_request("thread/queue/add")
        self.add_client_request("thread/queue/list")
        self.checker.NATIVE_NOTIFICATIONS["thread/tokenUsage/updated"] = "optional"
        result = self.check(CANARY, 0, "compatible")
        checks = result["checks"]
        self.assertEqual(result["compatibility_status"], "untested")
        self.assertEqual(result["failures"], [])
        self.assertEqual(checks["required_abi_failures"], [])
        self.assertEqual(checks["required_methods_missing"], [])
        self.assertEqual(checks["optional_methods_missing"],
                         ["thread/queue/add", "thread/queue/list", "thread/tokenUsage/updated"])
        self.assertEqual(checks["samples"], {"total": 3, "passed": 1,
                         "optional_absent": ["ThreadQueueAddParams", "ThreadQueueListParams"]})
        self.assertEqual(checks["unexercised_shapes"], [])
        skipped = ["inbound:response:thread/queue/add", "inbound:response:thread/queue/list"]
        self.assertEqual(checks["raw_inbound"]["optional_absent"], skipped)
        for label in ("live", "recorded"):
            self.assertEqual(checks[label]["optional_absent"], skipped + [
                "outbound:request:thread/queue/add", "outbound:request:thread/queue/list"])
            self.assertEqual(checks[label]["messages"], {"outbound": 1, "inbound": 1})

    def test_optional_server_request_and_notification_are_distinct_from_no_offline_flow(self):
        method = "mcpServer/elicitation/request"
        self.checker.NATIVE_SERVER_REQUESTS[method] = "optional"
        self.checker.NATIVE_NOTIFICATIONS.update({"thread/archived": "optional", "warning": "optional"})
        self.write_schema("ServerRequest", {"oneOf": [{"properties": {"method": {"enum": ["other"]}}}]})
        notifications = json.loads((self.bundle / "ServerNotification.json").read_text())
        notifications["oneOf"].append({"properties": {"method": {"enum": ["warning"]}}})
        self.write_schema("ServerNotification", notifications)
        self.checker.representative_samples.return_value["McpServerElicitationRequestResponse"] = {"action": "decline"}
        self.live["messages"].extend([
            {"direction": "inbound", "message": {"id": 5, "method": method, "params": {}}},
            {"direction": "outbound", "message": {"id": 5, "result": {"action": "decline"}}},
            {"direction": "inbound", "message": {"method": "thread/archived", "params": {"threadId": "t"}}},
        ])
        self.save_recorded()
        checks = self.check(CANARY, 0, "compatible")["checks"]
        self.assertEqual(checks["optional_methods_missing"], [method, "thread/archived"])
        self.assertEqual(checks["unexercised_shapes"], ["inbound:notification:warning"])
        self.assertEqual(checks["samples"]["optional_absent"], ["McpServerElicitationRequestResponse"])
        self.assertEqual(checks["recorded"]["optional_absent"],
                         ["inbound:notification:thread/archived", "inbound:request:" + method, "outbound:response:" + method])

    def test_matching_pin_does_not_excuse_optional_absence(self):
        self.add_client_request("thread/queue/add")
        pinned = self.checker.schema_bundle_sha256(self.bundle)
        (self.root / self.checker.HASH_FIXTURE).write_text(json.dumps({"0.167.0": pinned}))
        result = self.check(PIN, 1, "breaking")
        self.assertEqual(result["schema_sha256"], pinned)
        self.assertEqual(result["checks"]["optional_methods_missing"], ["thread/queue/add"])
        self.assertEqual(result["checks"]["samples"]["optional_absent"], [])
        failures = "\n".join(result["failures"])
        for label in ("ThreadQueueAddParams", "raw inbound:response", "live outbound:request", "recorded outbound:request"):
            self.assertIn(label, failures)

    def test_only_reviewed_readers_may_be_absent_and_only_on_the_minimum_pin(self):
        for method in ("thread/images/read", "thread/metadata/list"):
            self.add_client_request(method)
        checks = self.check(PIN, 0, "pinned")["checks"]
        self.assertEqual(checks["optional_methods_missing"], ["thread/images/read", "thread/metadata/list"])
        self.assertEqual(set(checks["optional_method_steps"]), set(checks["optional_methods_missing"]))
        self.assertEqual(checks["samples"]["optional_absent"], ["ThreadImageReadParams", "ThreadMetadataListParams"])
        (self.root / self.checker.HASH_FIXTURE).write_text(json.dumps({"0.180.0": self.pinned}))
        result = self.check("codex-cli 0.180.0", 1, "breaking")
        for method in checks["optional_methods_missing"]:
            self.assertIn("Missing optional outbound:request:" + method, result["failures"])

    def test_an_unreviewed_method_addition_on_a_pin_requires_inspection(self):
        self.add_client_request("thread/images/read", declared=True, documents=True)
        pinned = self.checker.schema_bundle_sha256(self.bundle)
        (self.root / self.checker.HASH_FIXTURE).write_text(json.dumps({"0.167.0": pinned}))
        result = self.check(PIN, 1, "breaking")
        self.assertIn("Reviewed method availability changed for thread/images/read", result["failures"])

    def test_required_absence_cannot_hide_behind_optional_gaps(self):
        self.add_client_request("thread/queue/add")
        self.add_client_request("turn/interrupt")
        checks = self.check(CANARY, 1, "breaking")["checks"]
        self.assertEqual(checks["required_methods_missing"], ["turn/interrupt"])
        self.assertEqual(checks["optional_methods_missing"], ["thread/queue/add"])
        self.assertEqual(checks["required_abi_failures"], [
            "TurnInterruptParams", "inbound:response:turn/interrupt", "outbound:request:turn/interrupt"])

    def test_advertised_optional_method_must_have_its_parameter_and_response_documents(self):
        self.add_client_request("thread/queue/add", declared=True)
        result = self.check(CANARY, 1, "breaking")
        self.assertEqual(result["checks"]["optional_methods_missing"], [])
        self.assertIn("ThreadQueueAddParams", "\n".join(result["failures"]))
        self.assertIn("ThreadQueueAddResponse", "\n".join(result["failures"]))

    def test_structural_errors_do_not_print_generated_values_in_sample_or_wire_failures(self):
        self.add_client_request("turn/interrupt", declared=True, documents=True)
        schema = {"properties": {"value": {"const": "synthetic-native-secret"}}}
        self.write_schema("SampleParams", schema)
        self.write_schema("TurnInterruptResponse", schema)
        result = self.check(CANARY, 1, "breaking")
        self.assertNotIn("synthetic-native-secret", self.output + json.dumps(result))
        failures = "\n".join(result["failures"])
        self.assertIn("SampleParams: value failed the const check", failures)
        for label in ("raw", "live", "recorded"):
            self.assertIn(f"{label} inbound:response:turn/interrupt: result.value failed the const check", failures)
        self.assertEqual(result["checks"]["required_abi_failures"], ["inbound:response:turn/interrupt"])

    def test_bad_optional_payloads_are_not_skipped_even_when_method_is_absent(self):
        self.add_client_request("thread/queue/add", documents=True)
        self.write_schema("ThreadQueueAddResponse", {"type": "string"})
        self.write_schema("ThreadQueueAddParams", {"properties": {"other": {}}})
        result = self.check(CANARY, 1, "breaking")
        self.assertEqual(result["checks"]["optional_methods_missing"], ["thread/queue/add"])
        failures = "\n".join(result["failures"])
        for label in ("ThreadQueueAddParams: Unknown fields", "raw inbound:response", "live inbound:response", "recorded inbound:response"):
            self.assertIn(label, failures)

    def test_invalid_or_ambiguous_inventory_never_proves_optional_absence(self):
        self.add_client_request("thread/queue/add")
        for discriminator in ({"enum": []}, {"enum": ["initialize"]}, {"enum": ["valid", 0]},
                              {"enum": ["other"], "type": "integer"}, {"enum": ["other"], "const": "thread/queue/add"},
                              {"enum": ["other"], "$ref": "#/definitions/actualMethod"},
                              {"const": "thread/queue/add"}, {"$ref": "https://example.invalid/schema"}):
            with self.subTest(schema=discriminator):
                self.write_schema("ClientRequest", {
                    "definitions": {"actualMethod": {"enum": ["thread/queue/add"]}},
                    "oneOf": [{"properties": {"method": {"enum": ["initialize"]}}},
                              {"properties": {"method": discriminator}}]})
                result = self.check(CANARY, 1, "breaking")
                self.assertEqual(result["checks"]["optional_methods_missing"], [])
                self.assertTrue(any("invalid method inventory" in failure for failure in result["failures"]))

    def test_unrelated_unknown_recorded_method_is_still_breaking(self):
        self.add_client_request("thread/queue/add")
        self.live["messages"].append({"direction": "outbound", "message": {"id": 99, "method": "unknown/action"}})
        self.save_recorded()
        result = self.check(CANARY, 1, "breaking")
        self.assertIn("recorded outbound:request:unknown/action", "\n".join(result["failures"]))


@unittest.skipUnless(jsonschema, "Optional development dependency: jsonschema")
class RepresentativeDeclarationsTest(unittest.TestCase):
    def setUp(self):
        from scripts import check_protocol as checker
        self.checker = checker
        self.sample = checker.representative_samples()["DynamicToolCallResponse"]
        self.schema = {
            "definitions": {"Content": {"type": "object", "required": ["contentItems", "success"], "properties": {
                "success": {"type": "boolean"}, "contentItems": {"type": "array", "items": {
                    "type": "object", "properties": {"type": {"const": "inputText"}, "text": {"type": "string"}},
                    "required": ["type", "text"]}}}}},
            "anyOf": [{"$ref": "#/definitions/Content"},
                      {"required": ["success", "structuredContent"], "properties": {
                          "success": {"type": "boolean"}, "structuredContent": True}},
                      {"required": ["success", "errorMessage"], "properties": {
                          "success": {"const": False}, "errorMessage": {"type": "string"}}}],
            "oneOf": [{"required": [field]} for field in ("contentItems", "structuredContent", "errorMessage")],
        }

    def test_referenced_reply_and_controls_keep_type_choice_and_explicit_field_guards(self):
        self.checker.check_document(self.schema)
        for good in (self.sample, dict(self.sample, success=False), dict(self.sample, contentItems=self.sample["contentItems"] * 2),
                     {"success": True, "structuredContent": {}}, {"success": False, "errorMessage": "unavailable"}):
            self.checker.validate_sample(self.schema, good)
        extra = dict(self.sample, unknown_extra=True)
        self.assertTrue(jsonschema.Draft7Validator(self.schema).is_valid(extra))
        for bad in (extra, dict(self.sample, structuredContent={}), {"success": True, "errorMessage": "no"},
                    {"contentItems": []}, {"success": True}, dict(self.sample, success=1),
                    dict(self.sample, contentItems=[{"type": "inputText", "text": 42}])):
            with self.subTest(reply=bad), self.assertRaises((ValueError, jsonschema.ValidationError)):
                self.checker.validate_sample(self.schema, bad)

    def test_matching_alternatives_cannot_borrow_each_others_fields(self):
        parts = [{"properties": {"x": {"type": "string"}}}, {"properties": {"y": {"type": "string"}}}]
        sample = {"x": "first", "y": "second"}
        self.checker.validate_sample({"allOf": parts}, sample)
        with self.assertRaisesRegex(ValueError, "Unknown fields"):
            self.checker.validate_sample({"anyOf": parts}, sample)
        parts[1]["required"] = ["anotherField"]
        with self.assertRaisesRegex(ValueError, "Unknown fields"):
            self.checker.validate_sample({"anyOf": parts}, sample)

    def test_malformed_or_unresolved_alternatives_fail_even_after_a_matching_branch(self):
        for branch in ({"$ref": "#/definitions/Missing"}, {"$ref": "https://example.invalid/schema"}, {"properties": []}):
            schema = copy.deepcopy(self.schema)
            schema["anyOf"].append(branch)
            with self.subTest(branch=branch), patch("urllib.request.urlopen", side_effect=AssertionError("Network access")):
                with self.assertRaises(ValueError):
                    self.checker.check_document(schema)
