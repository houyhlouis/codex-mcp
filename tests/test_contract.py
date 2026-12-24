import unittest

from codex_local_mcp.contract import (CODEX_MIN_VERSION, CODEX_TESTED_VERSIONS, MCP_VERSIONS, MCP_LEGACY_VERSIONS, MCP_MODERN_VERSION,
    NATIVE_METHODS, NATIVE_NOTIFICATIONS, NATIVE_SERVER_REQUESTS, OPTIONAL, REQUIRED,
    NATIVE_RESPONSE_FIELDS, NATIVE_RESPONSE_SCHEMAS, OPTIONAL_NATIVE_PARAMETERS, REVIEWED_FIELD_LIMITS,
    codex_compatibility, method_unavailable, parse_codex_version, unavailable_parameter)
from codex_local_mcp.mcp import VERSIONS
from codex_local_mcp.service import REQUEST_KINDS


class VersionContractTest(unittest.TestCase):
    def test_minimum_and_tested_versions(self):
        self.assertEqual(CODEX_MIN_VERSION, "0.167.0")
        self.assertEqual(CODEX_TESTED_VERSIONS, ("0.167.0", "0.180.0"))
        for version in CODEX_TESTED_VERSIONS:
            self.assertEqual(codex_compatibility("codex-cli " + version)["status"], "tested")

    def test_prerelease_and_build_metadata_are_preserved(self):
        value = "codex-cli 0.167.0-alpha.4+build.007"
        parsed = parse_codex_version(value)
        self.assertEqual(parsed.release, (0, 167, 0))
        self.assertEqual(parsed.prerelease, ("alpha", "4"))
        self.assertEqual(parsed.build, ("build", "007"))
        record = codex_compatibility(value)
        self.assertEqual(record["version"], value)
        self.assertEqual(record["status"], "untested")
        self.assertIn("Prerelease", record["reason"])

    def test_minimum_prerelease_and_newer_versions_are_untested(self):
        for value in ("0.167.0-alpha.4", "0.167.1", "0.168.0", "1.0.0", "0.167.0+build", "0.180.0-rc.1", "0.180.0+custom"):
            with self.subTest(version=value):
                self.assertEqual(codex_compatibility(value)["status"], "untested")

    def test_lower_release_families_are_refused_including_prereleases(self):
        for value in ("0.166.999", "0.166.999-alpha.4", "0.1.0", "0.0.0"):
            with self.subTest(version=value):
                self.assertEqual(codex_compatibility(value)["status"], "unsupported")

    def test_garbage_and_invalid_semver_are_refused(self):
        for value in ("", None, 167, "garbage 0.167.0", "codex-cli 0.167.0 extra", "0.167", "00.167.0",
                      "0.167.00", "0.167.0-alpha.01", "0.167.0-", "0.167.0+", "0.167.0-a..b"):
            with self.subTest(version=value):
                with self.assertRaises(ValueError):
                    parse_codex_version(value)
                self.assertEqual(codex_compatibility(value)["status"], "unsupported")

    def test_inventory_and_legacy_mcp_revisions_match_the_adapter(self):
        self.assertIs(MCP_VERSIONS, VERSIONS)
        self.assertEqual(MCP_VERSIONS, (*MCP_LEGACY_VERSIONS, MCP_MODERN_VERSION))
        self.assertEqual(set(NATIVE_SERVER_REQUESTS), set(REQUEST_KINDS))
        for inventory in (NATIVE_METHODS, NATIVE_NOTIFICATIONS, NATIVE_SERVER_REQUESTS):
            self.assertTrue(inventory)
            self.assertLessEqual(set(inventory.values()), {REQUIRED, OPTIONAL})
        for method in ("thread/start", "thread/resume", "turn/start", "turn/interrupt", "config/read"):
            self.assertEqual(NATIVE_METHODS[method], REQUIRED)
        self.assertEqual(NATIVE_METHODS["permissionProfile/list"], OPTIONAL)

    def test_every_client_method_has_an_explicit_response_contract(self):
        self.assertEqual(list(NATIVE_METHODS.values()).count(REQUIRED), 11)
        self.assertEqual(list(NATIVE_METHODS.values()).count(OPTIONAL), 29)
        self.assertEqual(set(NATIVE_METHODS), set(NATIVE_RESPONSE_FIELDS))
        self.assertEqual(set(NATIVE_METHODS), set(NATIVE_RESPONSE_SCHEMAS))
        self.assertEqual(set(CODEX_TESTED_VERSIONS), set(REVIEWED_FIELD_LIMITS))
        for version in CODEX_TESTED_VERSIONS:
            limits = codex_compatibility(version)
            self.assertEqual(limits["optional_fields_missing"], list(REVIEWED_FIELD_LIMITS[version]))
            self.assertEqual(set(limits["optional_field_guidance"]), set(limits["optional_fields_missing"]))
            self.assertEqual(limits["required_human_approval"], "disabled")
            self.assertNotIn("optional_fields_missing", codex_compatibility(version + "-beta.2"))

    def test_field_refusals_must_name_a_supplied_optional_parameter(self):
        for method, fields in OPTIONAL_NATIVE_PARAMETERS.items():
            for field, (_, advice) in fields.items():
                with self.subTest(method=method, field=field):
                    error = {"code": -32602, "message": f"unknown field '{field}', expected parameter"}
                    self.assertEqual(unavailable_parameter(method, {field: True}, error), field)
                    self.assertIsNone(unavailable_parameter(method, {}, error))
                    self.assertFalse(method_unavailable(error))
                    self.assertTrue(advice)
        for message in ("unsupported model", "unknown field permissions", "invalid argument itemsView"):
            self.assertIsNone(unavailable_parameter("thread/turns/list", {"itemsView": "summary", "permissions": "x"},
                                                    {"code": -32602, "message": message}))

    def test_field_recognition_excludes_nested_names_and_ordinary_value_failures(self):
        field = "currentAccountOnly"
        params = {field: True}
        for wording in ("unsupported field: currentAccountOnly", "field currentAccountOnly is not supported",
                        "Unknown request argument 'currentAccountOnly', expected archived",
                        'request parameter "currentAccountOnly" is unsupported.'):
            with self.subTest(wording=wording):
                error = {"code": -32602, "message": wording}
                self.assertEqual(unavailable_parameter("thread/list", params, error), field)
        for wording in ("unsupported field: currentAccountOnly.nested", "unsupported field currentAccountOnly[0]",
                        "unknown field 'currentAccountOnly.nested'", "field currentAccountOnly.extra is not supported",
                        "invalid field currentAccountOnly", "field currentAccountOnly has an unsupported value"):
            with self.subTest(wording=wording):
                self.assertIsNone(unavailable_parameter("thread/list", params, {"code": -32602, "message": wording}))

    def test_unavailability_detection_does_not_hide_bad_arguments(self):
        for error in ({"code": -32601, "message": "missing"},
                      {"code": -32000, "message": "Unsupported method thread/goal/get"},
                      {"code": -32000, "message": "This method is not supported by this build"},
                      {"code": -32602, "message": "Unsupported request"}):
            self.assertTrue(method_unavailable(error), error)
        for error in ({"code": -32602, "message": "Invalid params"},
                      {"code": -32000, "message": "Unsupported model"},
                      {"code": -32000, "message": "Request contains an unsupported effort"},
                      {"code": -32602, "message": "Unsupported request parameter effort"}, None, "invalid error"):
            self.assertFalse(method_unavailable(error), error)
