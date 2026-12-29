import unittest
from types import SimpleNamespace

from codex_local_mcp.contract import (CODEX_MIN_VERSION, CODEX_TESTED_VERSIONS, MCP_VERSIONS, MCP_LEGACY_VERSIONS, MCP_MODERN_VERSION,
    NATIVE_METHODS, NATIVE_NOTIFICATIONS, NATIVE_SERVER_REQUESTS, OPTIONAL, REQUIRED,
    NATIVE_OBSERVATIONS, NATIVE_RESPONSE_FIELDS, NATIVE_RESPONSE_SCHEMAS, OPTIONAL_NATIVE_PARAMETERS,
    OPT_OUT_NOTIFICATIONS, MCP_TOOL_PROGRESS, REVIEWED_FIELD_LIMITS, REVIEWED_METHOD_LIMITS,
    codex_compatibility, method_unavailable, native_history_request_error, native_message_error, native_reply_error,
    native_supports, parse_codex_version, unavailable_parameter)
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
        for method in ("thread/start", "thread/resume", "turn/start", "turn/interrupt", "config/read", "configRequirements/read"):
            self.assertEqual(NATIVE_METHODS[method], REQUIRED)
        self.assertEqual(NATIVE_METHODS["permissionProfile/list"], OPTIONAL)

    def test_every_client_method_has_an_explicit_response_contract(self):
        self.assertEqual(list(NATIVE_METHODS.values()).count(REQUIRED), 12)
        self.assertEqual(list(NATIVE_METHODS.values()).count(OPTIONAL), 32)
        self.assertEqual(REVIEWED_METHOD_LIMITS, {"0.167.0": ("thread/images/read", "thread/metadata/list"), "0.180.0": ()})
        self.assertEqual(set(NATIVE_METHODS), set(NATIVE_RESPONSE_FIELDS))
        self.assertEqual(set(NATIVE_METHODS), set(NATIVE_RESPONSE_SCHEMAS))
        self.assertEqual(set(CODEX_TESTED_VERSIONS), set(REVIEWED_FIELD_LIMITS))
        for version in CODEX_TESTED_VERSIONS:
            limits = codex_compatibility(version)
            self.assertEqual(limits["optional_fields_missing"], list(REVIEWED_FIELD_LIMITS[version]))
            self.assertEqual(limits["optional_methods_missing"], list(REVIEWED_METHOD_LIMITS[version]))
            self.assertEqual(set(limits["optional_method_guidance"]), set(REVIEWED_METHOD_LIMITS[version]))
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


class NativeHistoryContractTest(unittest.TestCase):
    def test_only_reviewed_features_are_selected_and_runtime_observations_narrow_them(self):
        old = SimpleNamespace(version="codex-cli 0.167.0")
        current = SimpleNamespace(version="0.180.0", compatibility={}, unavailable_methods=set())
        for method in ("thread/items/read", "thread/images/read", "thread/metadata/list"):
            self.assertEqual(NATIVE_METHODS[method], OPTIONAL)
            self.assertIn(method, NATIVE_OBSERVATIONS)
            self.assertTrue(native_supports(current, method))
            self.assertEqual(native_supports(old, method), method == "thread/items/read")
            for unknown in ("0.180.0-rc.1", "0.180.0+build", "0.181.0", "invalid", None):
                self.assertFalse(native_supports(SimpleNamespace(version=unknown), method))
        for method in ("thread/unsubscribe", "thread/prepareApprovedPlan", "future/read", "thread/queue/start"):
            self.assertNotIn(method, NATIVE_OBSERVATIONS)
        for method, field in (("thread/items/list", "cursor.itemId"), ("thread/turns/list", "itemsView"),
                              ("initialize", "capabilities.optOutNotificationMethods")):
            self.assertTrue(native_supports(old, method, field))
            self.assertTrue(native_supports(current, method, field))
        for method, field in (("model/list", "modelProvider"), ("thread/items/list", "deferOutput"), ("thread/items/read", "deferImages"),
                              ("thread/items/read", "data.*.outputDeferred"), ("thread/turns/list", "data.*.metadata"),
                              ("thread/list", "currentAccountOnly"), ("account/updated", "reason")):
            self.assertFalse(native_supports(old, method, field))
            self.assertTrue(native_supports(current, method, field))
        current.compatibility["unavailable_optional_fields"] = ["thread/items/read.deferImages", "thread/items/list.cursor"]
        self.assertFalse(native_supports(current, "thread/items/list", "cursor.itemId"))
        self.assertFalse(native_supports(current, "thread/items/read", "deferImages"))
        self.assertTrue(native_supports(current, "thread/items/read", "deferOutput"))
        self.assertTrue(native_supports(current, "thread/items/read"))
        current.unavailable_methods.add("thread/items/read")
        self.assertFalse(native_supports(current, "thread/items/read", "deferOutput"))
        self.assertFalse(native_supports(current, "thread/items/read"))
        self.assertFalse(native_supports(current, "thread/items/list", "unreviewed"))

    def test_exact_notification_opt_out_and_scope_of_refusals(self):
        self.assertEqual(OPT_OUT_NOTIFICATIONS, ("item/reasoning/textDelta", "thread/realtime/outputAudio/delta"))
        capabilities = {"optOutNotificationMethods": list(OPT_OUT_NOTIFICATIONS), "experimentalApi": True}
        params = {"capabilities": capabilities}
        for name in ("optOutNotificationMethods", "capabilities.optOutNotificationMethods"):
            error = {"code": -32602, "message": f"unknown field `{name}`, expected experimentalApi"}
            self.assertEqual(unavailable_parameter("initialize", params, error), "capabilities.optOutNotificationMethods")
            self.assertIsNone(unavailable_parameter("initialize", {"capabilities": {}}, error))
        for name in ("experimentalApi", "capabilities", "other.optOutNotificationMethods", "optOutNotificationMethods.extra"):
            error = {"code": -32602, "message": f"unsupported field {name}"}
            self.assertIsNone(unavailable_parameter("initialize", params, error))
        error = {"code": -32600, "message": "Invalid request: unknown variant `thread/images/read`, expected one of `initialize`, `config/read`"}
        self.assertTrue(method_unavailable(error, "thread/images/read"))
        self.assertFalse(method_unavailable(error, "thread/items/read"))
        self.assertFalse(method_unavailable(error))

    def test_history_requests_have_exact_scope_and_bounds(self):
        scope = {"threadId": "thread", "turnId": "turn"}
        ids = [f"item-{index}" for index in range(100)]
        flags = {"deferImages": True, "deferOutput": {"commandExecution": True, "mcpToolCall": True}}
        for method, extra in (("thread/items/list", {"cursor": {"type": "item", "itemId": "anchor"}, **flags}),
                              ("thread/items/read", {"itemIds": ids, **flags}),
                              ("thread/images/read", {"itemId": "item", "index": 0, "sourceKey": "message:0"}),
                              ("thread/metadata/list", {"cursor": "opaque", "limit": 128})):
            self.assertIsNone(native_history_request_error(method, {**scope, **extra}))
            for change in ({"turnId": None}, {"threadId": ""}, {"turnId": " "}, {"unsafe": True}):
                self.assertIsNotNone(native_history_request_error(method, {**scope, **extra, **change}))
        for bad in ([], ["duplicate"] * 2, ids + ["more"], [None], [True], ["  "], "item"):
            self.assertIsNotNone(native_history_request_error("thread/items/read", {**scope, "itemIds": bad}))
        for bad in (True, -1, 2**32, "0", None):
            self.assertIsNotNone(native_history_request_error("thread/images/read", {**scope, "itemId": "item", "index": bad}))
        for bad in ({"cursor": {"type": "turn", "itemId": "x"}}, {"cursor": {"type": "item"}},
                    {"deferImages": 1}, {"deferOutput": True}, {"deferOutput": {"mcpToolCall": "true"}},
                    {"deferOutput": {"other": True}}):
            self.assertIsNotNone(native_history_request_error("thread/items/list", {**scope, **bad}))
        self.assertIsNotNone(native_history_request_error("thread/metadata/list", {**scope, "limit": 129}))
        self.assertIsNone(native_history_request_error("thread/items/list", {"threadId": "thread", "turnId": None}))

    def test_targeted_replies_allow_omissions_but_never_other_identities(self):
        scope = {"threadId": "thread", "turnId": "turn"}
        params = {**scope, "itemIds": ["one", "two"]}
        row = {"turnId": "turn", "item": {"id": "one", "type": "commandExecution"}, "outputDeferred": True}
        for good in ([], [row]):
            self.assertIsNone(native_reply_error("thread/items/read", params, {"result": {"data": good}}))
        for bad in ([row, row], [{**row, "turnId": "other"}], [{**row, "outputDeferred": 1}],
                    [{**row, "item": {"id": "one", "type": "agentMessage"}}],
                    [{**row, "item": {"id": "other", "type": "commandExecution"}}]):
            self.assertIsNotNone(native_reply_error("thread/items/read", params, {"result": {"data": bad}}))
        source = {**scope, "itemId": "item", "index": 0}
        for good in ({"url": "data:image/png;base64,AA=="}, {"result": "AA=="}):
            self.assertIsNone(native_reply_error("thread/images/read", source, {"result": good}))
        for bad in ({}, {"url": "url", "result": "image"}, {"result": {}}, {"url": "url", "index": 1},
                    {"url": "url", "index": False}, {"result": "AA==", "index": 0.0},
                    {"url": "url", "sourceKey": "unexpected"}, {"url": "url", "turnId": "other"}):
            self.assertIsNotNone(native_reply_error("thread/images/read", source, {"result": bad}))

    def test_scope_echoes_must_agree_at_each_history_level(self):
        scope = {"threadId": "thread", "turnId": "turn"}
        identity = {**scope, "itemId": "one"}
        ref = {**identity, "index": 1}
        content = [{"type": "text", "text": "input"}, {"type": "image", "imageRef": ref}]
        item = {**identity, "id": "one", "type": "userMessage", "content": content}
        row = {**identity, "item": item}
        for method, params in (("thread/items/read", {**scope, "itemIds": ["one"]}), ("thread/items/list", scope)):
            self.assertIsNone(native_reply_error(method, params, {"result": {"data": [row]}}))
            for field in identity:
                for bad in ({**row, field: "other"}, {**row, "item": {**item, field: "other"}}):
                    with self.subTest(method=method, field=field):
                        self.assertIsNotNone(native_reply_error(method, params, {"result": {"data": [bad]}}))
        header = {**scope, "id": "turn", "status": "completed", "items": [item]}
        params = {"threadId": "thread"}
        for update in ({"index": True}, {"index": 1.0}, {"itemId": "other"}, {"turnId": "other"},
                       {"threadId": "other"}, {"sourceKey": []}):
            with self.subTest(update=update):
                content[1]["imageRef"] = {**ref, **update}
                self.assertIsNotNone(native_reply_error("thread/turns/list", params, {"result": {"data": [header]}}))
        content[1]["imageRef"] = ref
        fact = {**scope, "sourceItemId": "one", "firstSeenOrdinal": 2, "record": {**identity, "type": "command"}}
        metadata = {**scope, "data": [fact]}
        self.assertIsNone(native_reply_error("thread/turns/list", params, {"result": {"data": [{**header, "metadata": metadata}]}}))
        for bad in ({**metadata, "threadId": "other"}, {"data": [{**fact, "threadId": "other"}]},
                    {"data": [{**fact, "record": {"type": "command", "turnId": "other"}}]}):
            self.assertIsNotNone(native_reply_error("thread/turns/list", params, {"result": {"data": [{**header, "metadata": bad}]}}))
            self.assertIsNotNone(native_reply_error("thread/metadata/list", scope, {"result": {**bad, "unavailableTurnIds": []}}))

    def test_pending_empty_and_incomplete_metadata_are_distinct_valid_states(self):
        scope = {"threadId": "thread", "turnId": "turn"}
        row = {"turnId": "turn", "sourceItemId": None, "firstSeenOrdinal": 1, "record": {"type": "command"}}
        header = {"id": "turn", "status": "completed", "itemsView": "summary", "items": []}
        for metadata in (None, {"data": []}, {"data": [], "nextCursor": "next"}, {"data": [row]}):
            self.assertIsNone(native_reply_error("thread/turns/list", {"threadId": "thread"},
                {"result": {"data": [{**header, "metadata": metadata}]}}))
        for missing in ([], ["turn"]):
            self.assertIsNone(native_reply_error("thread/metadata/list", scope, {"result": {
                "data": [], "unavailableTurnIds": missing, "nextCursor": "more"}}))
        for bad in ({"data": []}, {"data": [], "unavailableTurnIds": ["other"]},
                    {"data": [{**row, "turnId": "other"}], "unavailableTurnIds": []},
                    {"data": [{**row, "firstSeenOrdinal": True}], "unavailableTurnIds": []}):
            self.assertIsNotNone(native_reply_error("thread/metadata/list", scope, {"result": bad}))

    def test_progress_and_account_events_are_typed_notifications(self):
        progress = {"threadId": "thread", "turnId": "turn", "itemId": "item", "message": "progress"}
        for method, good, bad in ((MCP_TOOL_PROGRESS, progress, ({"itemId": ""}, {"itemId": " "}, {"message": {}})),
                                  ("account/updated", {"reason": "workspaceRoutingReady"}, ({"reason": 1}, {"authMode": []})),
                                  ("account/login/completed", {"success": True}, ({"success": 1}, {"loginId": []}))):
            self.assertEqual(NATIVE_NOTIFICATIONS[method], OPTIONAL)
            self.assertIsNone(native_message_error({"method": method, "params": good}))
            self.assertIsNotNone(native_message_error({"method": method, "params": good, "id": 1}))
            for change in bad:
                self.assertIsNotNone(native_message_error({"method": method, "params": {**good, **change}}))
