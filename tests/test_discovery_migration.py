"""Follow archived capabilities through current and compatibility discovery."""

import json
import unittest
from collections import defaultdict
from pathlib import Path

from codex_local_mcp import tools
from codex_local_mcp.catalog_routes import frontend_call, present_result
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.operation_arguments import check
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from tests.contract_clients import route
from tests.test_result_contract import Draft202012Validator, check_schema


ARCHIVE = Path(__file__).with_name("fixtures") / "audit-v0.4.0"
MIGRATION = json.loads((ARCHIVE / "migration.json").read_bytes())
RELEASE = {base: {t["name"]: t for t in json.loads((ARCHIVE / f"tools-list-{base}.json").read_bytes())["tools"]}
           for base in ("full", "core")}
# Only these previously full-only operations acquire a route in current core.
NEW_CORE = {"codex_usage", "codex_skills", "codex_capabilities"}


def original_choices(profile):
    names = set(RELEASE[profile.base])
    if profile is ToolProfile.CORE:
        names.update(NEW_CORE)
    for name in sorted(names):
        choices = MIGRATION["selectors"].get(name, {}).get("values", [None])
        for selector in choices:
            yield name, selector


def project(profile, name, selector, arguments):
    """Map the frozen vocabulary without consulting the current route registry."""
    public, selection = route(profile, name, selector)
    values = dict(arguments)
    if (name, selector) != (public, selection):
        old = MIGRATION["selectors"].get(name)
        if old and name != "codex_list":  # bridge keeps view as a subordinate field
            values.pop(old["field"], None)
        if selection is not None:
            field = {"codex_send": "mode", "codex_status": "view", "codex_list": "source",
                     "codex_options": "kind", "codex_requests": "view", "codex_evidence": "view",
                     "codex_organize": "action"}[public]
            values[field] = selection
    return public, selection, values


def variants(schema):
    success = schema["anyOf"][0]
    for branch in success.get("anyOf", [{}]):
        yield (set(success.get("required", [])) | set(branch.get("required", [])),
               {**success["properties"], **branch.get("properties", {})})


def types(field):
    if "anyOf" in field:
        return {v["type"] for v in field["anyOf"]}
    value = field["type"]
    return set(value) if isinstance(value, list) else {value}


class DiscoveryMigrationTest(unittest.TestCase):
    def reject(self, schema, supplied):
        with self.assertRaises(BridgeError, msg=supplied):
            tools.validate(supplied, schema)
        if Draft202012Validator:
            self.assertFalse(Draft202012Validator(schema).is_valid(supplied), supplied)

    def test_each_released_choice_keeps_its_broker_identity_and_required_inputs(self):
        expected = {"full": (71, 71), "core": (34, 33), "v0.4-full": (71, 71), "v0.4-core": (31, 31)}
        old = ToolProfile.V04_FULL
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                catalog = {t["name"]: t["inputSchema"] for t in catalog_for(version, profile)}
                seen, mapped = set(), set()
                for name, selector in original_choices(profile):
                    with self.subTest(profile=profile, version=version, name=name, selector=selector):
                        original = RELEASE["full"][name]["inputSchema"]
                        example = old.operations[name].choices[selector].example
                        old_field = MIGRATION["selectors"].get(name, {}).get("field")
                        if old_field:
                            self.assertEqual(example[old_field], selector)
                        check_schema(example, original, "arguments")
                        broker = frontend_call(name, example, old)
                        self.assertEqual(broker[0], name)
                        if old_field:
                            self.assertEqual(broker[1][old_field], selector)
                        public, selected, args = project(profile, name, selector, example)
                        schema = catalog[public]
                        operation = profile.operations[public]
                        if selected is not None:
                            self.assertEqual(args[operation.field], selected)
                        self.assertEqual(operation.select(args), selected)
                        check_schema(args, schema, "arguments")
                        self.assertEqual(frontend_call(public, args, profile), broker)
                        required = set(original["required"])
                        # In v0.4 the always-keyed operations expressed their
                        # required identity as a choice of two spellings.
                        identities = args.keys() & {"operation_id", "pending_request_id"}
                        if "anyOf" in original:
                            identity, = identities
                            self.assertEqual(original["anyOf"], [{"required": ["request_id"]}, {"required": [identity]}])
                            required.add(identity)
                        elif not profile.legacy:
                            required.update(identities)
                        for field in required:
                            self.assertIn(field, args)
                            self.reject(schema, {key: value for key, value in args.items() if key != field})
                        seen.add((name, selector))
                        mapped.add((public, operation.select(args)))
                if profile is ToolProfile.FULL:
                    # The two bridge list views share one source. Preflight
                    # is the one additional, non-executing plan action.
                    mapped.add(("codex_plans", "validate"))
                with self.subTest(profile=profile, version=version, coverage="all choices"):
                    self.assertEqual((len(seen), len(mapped)), expected[profile])
                    self.assertEqual(mapped, {(name, value) for name in catalog
                                              for value in profile.operations[name].choices})

    def test_archived_keys_match_every_visible_frontend_and_aliases_are_versioned(self):
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                catalog = {t["name"]: t["inputSchema"] for t in catalog_for(version, profile)}
                for name, sample in MIGRATION["operations"].items():
                    if name not in RELEASE[profile.base]:
                        continue
                    with self.subTest(profile=profile, version=version, original=name):
                        values = sample["arguments"]
                        original = MIGRATION["selectors"].get(name, {})
                        selector = values.get(original.get("field"), original.get("default"))
                        public, _, args = project(profile, name, selector, values)
                        check_schema(args, catalog[public], "arguments")
                        identity, normalized = frontend_call(public, args, profile)
                        self.assertEqual((identity, normalized), (name, sample["normalized"]))
                        legacy = dict(args)
                        legacy["request_id"] = legacy.pop("operation_id")
                        if profile.legacy:
                            check_schema(legacy, catalog[public], "arguments")
                            self.assertEqual(frontend_call(public, legacy, profile), (name, normalized))
                        else:
                            self.reject(catalog[public], legacy)
                            with self.assertRaises(BridgeError):
                                frontend_call(public, legacy, profile)
                        with self.assertRaises(BridgeError):
                            frontend_call(public, {**args, "request_id": "changed"}, profile)

    def test_new_scopes_and_plan_settings_do_not_widen_legacy_clients(self):
        node = {"id": "a", "action": "start", "target": {"project_id": "P"},
                "prompt": "Inspect", "settings": {"access": "read", "approval_mode": "ask"}}
        spec = {"version": 1, "name": "Scope", "nodes": [node]}
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                with self.subTest(profile=profile, version=version):
                    catalog = {t["name"]: t["inputSchema"] for t in catalog_for(version, profile)}
                    if profile.legacy:
                        for source in ({"project_id": "P"}, {"workdir": "/project"}):
                            with self.assertRaises(BridgeError):
                                frontend_call("codex_skills", source, profile)
                    else:
                        for source in ({"task_id": "T"}, {"project_id": "P"}, {"workdir": "/project"}):
                            supplied = {"kind": "skills", **source}
                            check_schema(supplied, catalog["codex_options"], "arguments")
                            self.assertEqual(frontend_call("codex_options", supplied, profile),
                                             ("codex_skills", {**source, "force_reload": False}))
                    preview = {"action": "validate", "spec": spec}
                    if profile is ToolProfile.FULL:
                        check_schema(preview, catalog["codex_plans"], "arguments")
                        self.assertEqual(frontend_call("codex_plans", preview, profile), ("codex_plans", preview))
                        self.reject(catalog["codex_plans"], {**preview, "operation_id": "no launch"})
                        submit = {"action": "submit", "spec": spec, "operation_id": "launch"}
                        check_schema(submit, catalog["codex_plans"], "arguments")
                        self.assertEqual(frontend_call("codex_plans", submit, profile),
                                         ("codex_plans", {"action": "submit", "spec": spec, "request_id": "launch"}))
                        self.reject(catalog["codex_plans"], {"action": "submit", "spec": spec})
                    else:
                        with self.assertRaises(BridgeError):
                            frontend_call("codex_plans", preview, profile)
                    if profile is ToolProfile.V04_FULL:
                        # The frozen schema has an opaque spec. The broker
                        # enforces the original graph after receipt lookup.
                        submit = {"action": "submit", "spec": spec, "operation_id": "old"}
                        name, args = frontend_call("codex_plans", submit, profile)
                        self.assertEqual(profile.broker_method(name, args), "v04_plans")
                        with self.assertRaises(BridgeError):
                            check(profile.operations[name], args)

    def test_success_fields_and_all_archived_response_variants_have_destinations(self):
        changes = {("codex_list", "next_offset"): "next_cursor",
                   ("codex_sessions", "nextCursor"): "next_cursor",
                   ("codex_subagents", "next_offset"): "nextCursor"}
        for profile in ToolProfile:
            destinations = defaultdict(set)
            for name, selector in original_choices(profile):
                destinations[name].add(route(profile, name, selector)[0])
            for version in MCP_VERSIONS:
                catalog = {t["name"]: t for t in catalog_for(version, profile)}
                if version < "2025-06-18":
                    self.assertTrue(all("outputSchema" not in t for t in catalog.values()))
                    continue
                for name, targets in destinations.items():
                    with self.subTest(version=version, profile=profile, source=name):
                        old = RELEASE["full"][name]["outputSchema"]
                        options = [pair for target in targets for pair in variants(catalog[target]["outputSchema"])]
                        for required, fields in variants(old):
                            expected = {}
                            for key, field in fields.items():
                                if key == "ok":
                                    self.assertIs(field["const"], True)
                                    continue
                                new = key if profile.legacy else changes.get((name, key), key)
                                expected[new] = {"string", "null"} if new != key else types(field)
                            required = {key if profile.legacy else changes.get((name, key), key) for key in required}
                            self.assertTrue(any(required <= keys and props["ok"].get("const") is True and
                                all(key in props and types(props[key]) == value for key, value in expected.items())
                                for keys, props in options), (name, required, expected))

    def test_saved_result_examples_validate_on_each_client_surface(self):
        examples = json.loads((ARCHIVE / "results.json").read_bytes())["examples"]
        selectors = {"codex_review_request": "prompt", "codex_send": "follow_up", "codex_get": "result",
                     "codex_requests": None, "codex_delegate": None, "codex_queue": "add"}
        self.assertEqual(examples.keys(), selectors.keys() | {"task_handle", "conflict"})
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                catalog = {t["name"]: t for t in catalog_for(version, profile)}
                for name, selector in selectors.items():
                    public, _ = route(profile, name, selector)
                    if name not in RELEASE[profile.base]:
                        self.assertNotIn(public, catalog)
                        continue
                    with self.subTest(profile=profile, version=version, name=name):
                        projected = present_result(name, examples[name], profile)
                        client = tools.tool_result(projected, structured=version >= "2025-06-18")
                        self.assertEqual(json.loads(client["content"][0]["text"]), projected)
                        if version >= "2025-06-18":
                            self.assertEqual(client["structuredContent"], projected)
                            schema = catalog[public]["outputSchema"]
                            check_schema(projected, schema)
                            check_schema(examples["conflict"], schema)
                        else:
                            self.assertNotIn("structuredContent", client)
