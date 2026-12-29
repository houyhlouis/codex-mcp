"""One complete tools/list frame per profile, including modern server metadata."""

import copy
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import mcp, mcp_modern, tools
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import (MCP_LEGACY_CATALOG_BUDGET, MCP_MODERN_CATALOG_BUDGET,
                                      MCP_MODERN_VERSION, MCP_VERSIONS)
from codex_local_mcp.mcp import MCP
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from tests.mcp_wire import CATALOG_FIXTURE
from tests.test_result_contract import Draft202012Validator, check_schema
from tests.test_tool_profiles import CORE_NAMES, FULL_NAMES, compare_profiles

FIXTURES = Path(__file__).with_name("fixtures")
ARCHIVE = FIXTURES / "audit-v0.4.0"

# Independent delivery policy. Count only the result toward the catalog
# budget, including the modern metadata. Also constrain the complete frame.
TEXT_LIMIT, STRUCTURED_LIMIT = 45056, 61440
INSTRUCTION_LIMITS = {"full": 3000, "core": 2200}

# Tools, inputs, described inputs. The archived profiles retain their text.
DISCOVERY = {
    "full": (29, 187, 187),
    "core": (16, 100, 100),
    "v0.4-full": (34, 206, 124),
    "v0.4-core": (17, 102, 60),
}


def catalog_limit(version):
    return TEXT_LIMIT if version < "2025-06-18" else STRUCTURED_LIMIT


def compact(value):
    # Independent of both the production writer and its budget calculation.
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


async def listing(profile, version, *, raw=False):
    adapter, output = MCP(None, profile), io.BytesIO()
    params = {}
    if version == MCP_MODERN_VERSION:
        params["_meta"] = {mcp_modern.META_VERSION: version, mcp_modern.META_CAPABILITIES: {}}
    else:
        adapter.version, adapter.ready = version, True
    with patch("codex_local_mcp.mcp.sys.stdout", SimpleNamespace(buffer=output)):
        await adapter.handle({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": params})
    frame, = output.getvalue().splitlines(keepends=True)
    return json.loads(frame), frame if raw else len(frame)


def projected_fields(released, profile):
    """Derive the canonical field inventory from the archived public names."""
    fields = {d["name"]: set(d["inputSchema"]["properties"]) - {"request_id"} for d in released}
    fields["codex_status"] |= fields.pop("codex_usage") | {"view"}
    fields["codex_send"] |= fields.pop("codex_delegate")
    fields["codex_options"] = (fields.pop("codex_models") | fields.pop("codex_capabilities") |
                               fields.pop("codex_skills") | {"kind", "workdir", "project_id"})
    fields["codex_organize"] = fields.pop("codex_rename") | fields.pop("codex_archive")

    # The interactive route accepts only the inbox identity. Character
    # pagination moves exclusively to the passive detail view.
    review = fields.pop("codex_review_request")
    fields["codex_requests"] |= (review - {"mode"}) | {"view"}
    fields["codex_prompt_human"] = {"pending_request_id"}

    # The old get offset and limit still page permission receipts. The turn
    # and content selectors themselves are meaningful only on evidence.
    shared = {"task_id", "view", "offset", "limit"}
    moved = {"turn_id", "result_id", "artifact_id"}
    fields["codex_evidence"] = fields.pop("codex_diff") | shared | moved
    fields["codex_get"] -= moved

    fields["codex_events"].remove("tasks_offset")
    fields["codex_events"].add("tasks_cursor")
    fields["codex_subagents"].remove("offset")
    fields["codex_list"].remove("offset")
    fields["codex_list"].update(("source", "cursor"))
    sessions = fields.pop("codex_sessions")
    fields["codex_import"] = (sessions - {"action", "cursor", "limit"}) | {"access", "approval_mode"}
    if profile == "full":
        fields["codex_list"] |= sessions - {"action", "thread_id", "confirm_stopped", "operation_id"}
        return fields
    return {name: props for name, props in fields.items() if name in CORE_NAMES}


def field_schema(schema, key):
    """Read one published property, checking every compact local reference."""
    field = schema["properties"][key]
    if "$ref" not in field:
        return field
    root, group, target = field["$ref"].split("/")
    if root != "#" or group not in ("$defs", "properties"):
        raise AssertionError(field)
    definition = schema[group][target]
    if "$ref" in definition or group == "properties" and (
            definition["type"] not in ("string", "integer") or not field.get("description")):
        raise AssertionError((field, definition))
    return {**definition, **field}


def retained_fields(archive, current):
    """Associate each canonical input with its v0.4 declarations.

    Fields such as task_id may have more than one origin. Where a selector
    changed, the action migration tests check each original branch separately.
    """
    sources = {
        "codex_status": ("codex_status", "codex_usage"),
        "codex_options": ("codex_models", "codex_skills", "codex_capabilities"),
        "codex_send": ("codex_send", "codex_delegate"),
        "codex_organize": ("codex_rename", "codex_archive"),
        "codex_requests": ("codex_requests", "codex_review_request"),
        "codex_prompt_human": ("codex_review_request",),
        "codex_evidence": ("codex_get", "codex_diff"),
        "codex_list": ("codex_list", "codex_sessions"),
        "codex_import": ("codex_sessions",),
    }
    for name, schema in current.items():
        for key in schema["properties"]:
            for old in sources.get(name, (name,)):
                previous = archive[old]["properties"]
                if key in previous:
                    yield name, key, previous[key], field_schema(schema, key)


class CatalogDeliveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_one_complete_frame_preserves_frozen_shapes_except_optional_review_mode(self):
        # The immutable audit references this test by name.
        self.assertEqual(set(DISCOVERY), set(ToolProfile))
        for profile in ToolProfile:
            fixture = ARCHIVE / f"tools-list-{profile.base}.json" if profile.legacy else FIXTURES / CATALOG_FIXTURE
            pinned = json.loads(fixture.read_bytes())["tools"]
            if not profile.legacy:
                self.assertLessEqual(len(instructions_for(profile).encode("utf-8")), INSTRUCTION_LIMITS[profile])
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    frame, raw = await listing(profile, version, raw=True)
                    result = frame["result"]
                    self.assertEqual(raw, compact(frame) + b"\n")
                    self.assertLessEqual(len(raw), 64 * 1024)
                    self.assertEqual(frame, {"jsonrpc": "2.0", "id": "tools", "result": result})
                    self.assertNotIn("nextCursor", result)
                    self.assertEqual(result["tools"], catalog_for(version, profile))
                    self.assertLessEqual(len(compact(result)), catalog_limit(version))
                    if version == MCP_MODERN_VERSION:
                        self.assertIn(mcp_modern.META_SERVER, result["_meta"])
                        self.assertEqual(result["resultType"], "complete")
                        self.assertEqual((result["ttlMs"], result["cacheScope"]), (0, "private"))
                        self.assertGreaterEqual(STRUCTURED_LIMIT - len(compact(result)), 400)
                    else:
                        self.assertEqual(set(result), {"tools"})
                    expected = pinned if version >= "2025-06-18" else [
                        {k: v for k, v in tool.items() if k != "outputSchema"} for tool in pinned]
                    if profile is ToolProfile.CORE:
                        compare_profiles(self, expected, result["tools"])
                    else:
                        self.assertEqual(result["tools"], expected)
                    fields = [field for tool in result["tools"] for field in tool["inputSchema"]["properties"].values()]
                    self.assertEqual((len(result["tools"]), len(fields), sum(bool(f.get("description")) for f in fields)),
                                     DISCOVERY[profile])
                    for tool in result["tools"]:
                        self.assertEqual("outputSchema" in tool, version >= "2025-06-18")
                        # Validate the actual decoded frame. Exercise the
                        # independent SDK validator on every advertised choice.
                        if version == MCP_MODERN_VERSION and Draft202012Validator:
                            Draft202012Validator.check_schema(tool["inputSchema"])
                            Draft202012Validator.check_schema(tool["outputSchema"])
                        for choice in profile.operations[tool["name"]].choices.values():
                            check_schema(choice.example, tool["inputSchema"], "arguments")
                        if "outputSchema" in tool:
                            check_schema(tools.error_envelope(BridgeError("Example")), tool["outputSchema"])
                        for name, field in tool["inputSchema"]["properties"].items():
                            if "description" in field:
                                self.assertEqual(field["description"], field["description"].strip())
                                self.assertTrue(field["description"], (tool["name"], name))

    def test_canonical_descriptors_keep_release_selectors_fields_and_applicable_defaults(self):
        released = json.loads((ARCHIVE / "tools-list-full.json").read_bytes())["tools"]
        archive = {tool["name"]: tool["inputSchema"] for tool in released}
        for profile in (ToolProfile.FULL, ToolProfile.CORE):
            projected = projected_fields(released, profile)
            for version in MCP_VERSIONS:
                catalog = {tool["name"]: tool["inputSchema"] for tool in catalog_for(version, profile)}
                expected = FULL_NAMES if profile == "full" else [name for name in FULL_NAMES if name in CORE_NAMES]
                self.assertEqual(list(catalog), list(expected))
                self.assertEqual(catalog.keys(), projected.keys())
                for name, schema in catalog.items():
                    with self.subTest(version=version, profile=profile, name=name):
                        props = schema["properties"]
                        self.assertEqual(set(props), projected[name])
                        self.assertNotIn("request_id", props)
                        self.assertIs(schema["additionalProperties"], False)
                        for key in props:
                            field_schema(schema, key)
                for name, key, old, new in retained_fields(archive, catalog):
                    with self.subTest(version=version, profile=profile, name=name, key=key):
                        if "enum" in old:
                            values = old["enum"]
                            if (name, key) == ("codex_plans", "action"):
                                values = [*values, "validate"]
                            elif (name, key) == ("codex_send", "mode"):
                                values = [*values, "delegate"]
                            elif (name, key) == ("codex_organize", "action"):
                                self.assertEqual(values, ["archive", "unarchive"])
                                values = ["rename", "archive", "restore"]
                            elif key == "view" and name in ("codex_get", "codex_evidence"):
                                moved = ("result", "artifact")
                                values = (["diff", *moved] if name == "codex_evidence"
                                          else [value for value in values if value not in moved])
                            self.assertEqual(new["enum"], values)
                        if key in ("user_requested", "confirm_stopped"):
                            self.assertIs(old["default"], False)
                            self.assertIs(new["const"], True)
                            self.assertNotIn("default", new)
                        elif (name, key) in (("codex_organize", "action"), ("codex_evidence", "view")):
                            self.assertNotIn("default", new)
                            self.assertIn(key, catalog[name]["required"])
                        elif (name, key) == ("codex_requests", "limit"):
                            # Row and character budgets are selected by view.
                            self.assertNotIn("default", new)
                            view = "list" if old["default"] == 50 else "details"
                            args = {"view": view, **({"pending_request_id": "R"} if view == "details" else {})}
                            self.assertEqual(frontend_call(name, args, profile)[1][key], old["default"])
                        elif "default" in old:
                            operation = profile.operations[name]
                            allowed = [c for c in operation.choices.values() if key in operation.allowed(c)]
                            if len(allowed) == len(operation.choices):
                                self.assertEqual(new["default"], old["default"])
                            else:
                                # The same default still applies on its own
                                # branches. Eager hosts must not add it globally.
                                self.assertNotIn("default", new)
                                self.assertTrue(allowed)
                                for branch in allowed:
                                    args = {k: v for k, v in branch.example.items() if k != key}
                                    self.assertEqual(frontend_call(name, args, profile)[1][key], old["default"])
                for name, key in (("codex_list", "cursor"), ("codex_events", "tasks_cursor")):
                    schema = catalog[name]
                    prop = field_schema(schema, key)
                    self.assertEqual(prop["minLength"], 1)
                    values = {} if name == "codex_list" else {"view": "outcome"}
                    check_schema({**values, key: "x" * 2048}, schema, "arguments")
                    with self.assertRaises(BridgeError):
                        tools.validate({**values, key: "x" * 2049}, schema)
                    if Draft202012Validator:
                        self.assertFalse(Draft202012Validator(schema).is_valid({**values, key: "x" * 2049}))
                for name, key, choices in (
                        ("codex_status", "view", ["health", "limits"]),
                        ("codex_requests", "view", ["list", "details"]),
                        ("codex_list", "source", ["bridge", "native"] if profile == "full" else ["bridge"])):
                    prop = catalog[name]["properties"][key]
                    self.assertEqual(prop["enum"], choices)
                    self.assertEqual(prop["default"], choices[0])
                    self.assertNotIn(key, catalog[name].get("required", []))
                    self.assertEqual(frontend_call(name, {}, profile),
                                     frontend_call(name, {key: choices[0]}, profile))
                options = catalog["codex_options"]
                self.assertIn("kind", options["required"])
                self.assertEqual(options["properties"]["kind"]["enum"], ["models", "skills", "capabilities"])
                self.assertNotIn("default", options["properties"]["kind"])
                if profile == "full":
                    self.assertEqual(field_schema(catalog["codex_import"], "access")["enum"], ["read", "write"])
                    self.assertEqual(field_schema(catalog["codex_import"], "approval_mode")["enum"],
                                     ["inherit", "ask", "approve_for_me"])
                    # A native listing uses the native opaque token, not a bridge scan token.
                    check_schema({"source": "native", "project_id": "P", "cursor": "x" * 2049},
                                 catalog["codex_list"], "arguments")

    def test_finite_enums_keep_all_values_and_explicit_length_constraints(self):
        for tool in tools.TOOLS:
            for name, prop in tool["inputSchema"]["properties"].items():
                if "enum" not in prop:
                    continue
                with self.subTest(name=tool["name"], field=name):
                    for value in prop["enum"]:
                        tools.validate(value, prop)
                    if "default" in prop:
                        self.assertIn(prop["default"], prop["enum"])
                    for invalid in ("", "unknown", "z" * 100001, True, None, [], {}):
                        with self.assertRaises(BridgeError):
                            tools.validate(invalid, prop)
        for choice in ("", "z" * 100001):
            with self.assertRaises(BridgeError):
                tools.validate(choice, tools.string(enum=[choice]))
        bounded = tools.string(enum=["a", "aa", "aaa"], minLength=2, maxLength=2)
        tools.validate("aa", bounded)
        for choice in ("a", "aaa"):
            with self.assertRaises(BridgeError):
                tools.validate(choice, bounded)

    async def test_both_profiles_fit_at_cap_and_refuse_the_next_byte_without_partial_listing(self):
        self.assertEqual((MCP_LEGACY_CATALOG_BUDGET, MCP_MODERN_CATALOG_BUDGET), (TEXT_LIMIT, STRUCTURED_LIMIT))
        for profile in ToolProfile:
            for version in MCP_VERSIONS:
                with self.subTest(profile=profile, version=version):
                    frame, _ = await listing(profile, version)
                    padded = copy.deepcopy(frame["result"])
                    budget = catalog_limit(version)
                    extra = budget - len(compact(padded))
                    # Split UTF-8 cost from Python's character count.
                    padded["tools"][0]["description"] += "雪" + "x" * (extra - 3)
                    self.assertEqual(len(compact(padded)), budget)
                    module = mcp_modern if version == MCP_MODERN_VERSION else mcp
                    with patch.object(module, "catalog_for", return_value=padded["tools"]):
                        accepted, raw = await listing(profile, version, raw=True)
                        self.assertEqual(accepted["result"], padded)
                        self.assertEqual(raw, compact(accepted) + b"\n")
                        self.assertEqual(len(compact(accepted["result"])), budget)
                        padded["tools"][0]["description"] += "x"
                        self.assertEqual(len(compact(padded)), budget + 1)
                        rejected, raw = await listing(profile, version, raw=True)
                        self.assertNotIn("result", rejected)
                        self.assertNotIn(b'"nextCursor"', raw)
                        self.assertNotIn(b'"codex_start"', raw)
                        self.assertEqual(rejected["error"]["data"]["error"]["code"], "result_too_large")
                        # A refusal uses the ordinary JSON-RPC error encoding.
                        self.assertEqual(raw, json.dumps(rejected, ensure_ascii=False).encode() + b"\n")
