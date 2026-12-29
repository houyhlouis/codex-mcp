"""Adversarial default filling and decisions made from the published schemas."""

import itertools
import json
import unittest
from copy import deepcopy

from codex_local_mcp import decisions, plans
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.resources import LIMITS, SOFT
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate
from tests.test_operation_contracts import broker_check, broker_example, sample
from tests.test_result_contract import Draft202012Validator


def resolve(root, field):
    if "$ref" not in field:
        return field
    marker, group, key = field["$ref"].split("/")
    if marker != "#" or group not in ("properties", "$defs"):
        raise AssertionError(field)
    return {**root[group][key], **field}


def declarations(root, schema):
    schema = resolve(root, schema)
    for name, field in schema.get("properties", {}).items():
        yield name, field
        yield from declarations(root, field)
    if "items" in schema:
        yield from declarations(root, schema["items"])


def rich(op, choice):
    """Exercise each optional input while respecting independent scope rules."""
    for key in choice.optional:
        values = {**choice.example, key: sample(key, op.properties[key])}
        if op.name == "codex_events":
            if key in ("task_id", "tasks_cursor"):
                values.pop("task_ids", None)
            if key == "event_offset":
                values["event_seq"] = 42
            if key == "cursors":
                values[key] = {"T1": "opaque"}
        if key == "contract":
            values[key] = {"id": "demo", "version": 1, "goal": "Check", "ttl_seconds": 120,
                "constraints": ["Read only"], "verification": ["Lint"], "deliverables": ["Summary"],
                "options": [{"id": "a", "label": "Stop"}],
                "evidence": [{"task_id": "T1", "turn_id": "U1", "result_id": "A", "artifact_id": "B",
                              "sha256": "0" * 64}]}
        if key == "budget":
            values[key] = dict(LIMITS)
        yield values


def size(value):
    return len(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def fill(symbol, length, *, escaped):
    width = size(symbol) - 2 if escaped else len(symbol.encode("utf-8"))
    count, extra = divmod(length, width)
    return symbol * count + "x" * extra


class ByteLimitTest(unittest.TestCase):
    def test_prompt_uses_utf8_and_plan_counts_json_escapes_and_canonical_defaults(self):
        schema = next(t["inputSchema"] for t in catalog_for(MCP_VERSIONS[-1], "full")
                      if t["name"] == "codex_plans")
        for symbol in ("a", "雪", '"', "\\", "\n"):
            node = {"id": "a", "action": "start", "prompt": fill(symbol, plans.PROMPT_BYTES, escaped=False),
                    "target": {"project_id": "P"}}
            spec = {"version": 1, "name": "Test", "nodes": [node]}
            with self.subTest(character=symbol):
                plans.validate(spec)
                node["prompt"] += "x"
                with self.assertRaises(plans.PlanError) as error:
                    plans.validate(spec)
                self.assertEqual(error.exception.details, {"plan_error": "too_large", "node_id": "a",
                    "observed_bytes": plans.PROMPT_BYTES + 1, "allowed_bytes": plans.PROMPT_BYTES})

                # Build a canonical graph exactly at the aggregate limit.
                # Its four prompts fit independently, even when escaping is
                # more expensive in JSON than the original input string.
                spec["nodes"] = [{**node, "id": str(i), "prompt": ".", "target": {"project_id": str(i)}}
                                 for i in range(4)]
                graph = plans.validate(spec)
                length, extra = divmod(plans.SPEC_BYTES - size(graph) + 4, 4)
                for index, step in enumerate(graph["nodes"]):
                    step["prompt"] = fill(symbol, length + (index < extra), escaped=True)
                self.assertEqual(size(graph), plans.SPEC_BYTES)
                self.assertEqual(plans.validate(graph), graph)
                validate({"action": "validate", "spec": graph}, schema)
                graph["nodes"][-1]["prompt"] += "x"
                self.assertEqual(size(graph), plans.SPEC_BYTES + 1)
                implicit = {k: v for k, v in graph.items() if k not in ("max_parallel", "needs_resolution")}
                self.assertLess(size(implicit), plans.SPEC_BYTES)
                for supplied in (graph, implicit):
                    with self.assertRaises(plans.PlanError) as error:
                        plans.validate(supplied)
                    self.assertEqual(error.exception.details, {"plan_error": "too_large", "node_id": "3",
                        "observed_bytes": plans.SPEC_BYTES + 1, "allowed_bytes": plans.SPEC_BYTES})

    def test_guidance_uses_compact_utf8_json_even_when_every_line_fits(self):
        for symbol in ("a", "雪", '"', "\\", "\n"):
            with self.subTest(character=symbol):
                contract = {"version": 1, "id": "test", "constraints": [""] * 16, "verification": [""] * 16}
                length, extra = divmod(decisions.ENVELOPE_BYTES - size(contract), 32)
                lines = [fill(symbol, length + (i < extra), escaped=True) for i in range(32)]
                contract.update(constraints=lines[:16], verification=lines[16:])
                self.assertEqual(size(contract), decisions.ENVELOPE_BYTES)
                decisions.validate(contract, decisions.ENVELOPE)
                invalid = deepcopy(contract)
                invalid["verification"][-1] += "x"
                validate(invalid, decisions.ENVELOPE)
                with self.assertRaises(decisions.DecisionError) as error:
                    decisions.validate(invalid, decisions.ENVELOPE)
                self.assertEqual(error.exception.details, {"observed_bytes": decisions.ENVELOPE_BYTES + 1,
                                                           "allowed_bytes": decisions.ENVELOPE_BYTES})
                self.assertIn("UTF-8 bytes", str(error.exception))
        with self.assertRaisesRegex(decisions.DecisionError, "valid Unicode"):
            decisions.validate({"version": 1, "id": "test", "goal": "\ud800"}, decisions.ENVELOPE)


class InputGuidanceTest(unittest.TestCase):
    def test_each_combination_of_global_defaults_preserves_original_dispatch(self):
        for profile, expected_count in ((ToolProfile.FULL, 71), (ToolProfile.CORE, 33)):
            for revision in MCP_VERSIONS:
                examples = 0
                # Round-trip and reorder the actual issued declarations, then
                # overlay ref siblings in the same way as an eager host.
                catalog = json.loads(json.dumps(catalog_for(revision, profile), sort_keys=True))
                for tool in catalog:
                    op = profile.operations[tool["name"]]
                    schema = tool["inputSchema"]
                    validator = Draft202012Validator(schema) if Draft202012Validator else None
                    fields = {k: resolve(schema, f) for k, f in schema["properties"].items()}
                    defaults = {k: f["default"] for k, f in fields.items() if "default" in f}
                    self.assertEqual(defaults, {k: v for k, v in op.defaults.items()
                                               if all(k in op.allowed(choice) for choice in op.choices.values())})
                    for selector, choice in op.choices.items():
                        with self.subTest(profile=profile, revision=revision, name=op.name, selector=selector):
                            examples += 1
                            target = broker_example(profile, op, selector, choice.example)
                            for count in range(len(defaults) + 1):
                                for keys in itertools.combinations(defaults, count):
                                    args = {**{k: defaults[k] for k in keys}, **choice.example}
                                    validate(args, schema)
                                    if validator:
                                        validator.validate(args)
                                    self.assertEqual(op.select(args), selector)
                                    self.assertEqual(broker_check(profile, op.name, args), target)
                            if op.field and selector == op.default:
                                implicit = {k: v for k, v in choice.example.items() if k != op.field}
                                self.assertEqual(broker_check(profile, op.name, {**defaults, **implicit}), target)
                            for values in rich(op, choice):
                                args = {**defaults, **values}
                                validate(args, schema)
                                if validator:
                                    validator.validate(args)
                                self.assertEqual(broker_check(profile, op.name, args),
                                                 broker_example(profile, op, selector, values))
                            for bad in (choice.negative, {**choice.example, "unknown": True}):
                                args = {**defaults, **bad}
                                if validator:
                                    self.assertFalse(validator.is_valid(args))
                                with self.assertRaises(BridgeError):
                                    validate(args, schema)
                                with self.assertRaises(BridgeError):
                                    broker_check(profile, op.name, args)
                self.assertEqual(examples, expected_count)

    def test_unrelated_explicit_arguments_cannot_imply_mutations_or_switch_scopes(self):
        cases = [
            ("codex_options", {"kind": "models", "force_reload": False}),
            ("codex_status", {"view": "limits", "requests_limit": 50}),
            ("codex_send", {"mode": "follow_up", "prompt": "Go", "task_id": "T", "operation_id": "K",
                            "contract": {"id": "x", "version": 1}}),
        ]
        for profile in ("full", "core"):
            for name, args in cases:
                with self.assertRaises(BridgeError):
                    frontend_call(name, args, profile)
        for name, args in (
            ("codex_worktrees", {"action": "cleanup", "project_id": "P", "operation_id": "K", "base": "HEAD"}),
            ("codex_worktrees", {"action": "plan", "repo": "/repo", "name": "a", "keep_branch": False}),
            ("codex_goal", {"task_id": "T", "user_requested": False}),
            ("codex_settings", {"task_id": "T", "budget": {}}),
            ("codex_queue", {"action": "start", "task_id": "T", "operation_id": "K", "limit": 50}),
            ("codex_list", {"source": "native", "project_id": "P", "view": "default"}),
        ):
            with self.subTest(name=name), self.assertRaises(BridgeError):
                frontend_call(name, args, "full")

    def test_plans_delegation_and_budgets_explain_every_nested_field(self):
        for profile in ("full", "core"):
            for revision in MCP_VERSIONS:
                tools = {d["name"]: d["inputSchema"] for d in catalog_for(revision, profile)}
                for name, field, count in (("codex_plans", "spec", 23), ("codex_send", "contract", 16),
                                           ("codex_settings", "budget", 5)):
                    if profile == "core" and name != "codex_send":
                        self.assertNotIn(name, tools)
                        continue
                    schema = tools[name]
                    root = schema["properties"][field]
                    nested = list(declarations(schema, root))
                    self.assertEqual(len(nested), count)
                    for key, prop in nested:
                        with self.subTest(profile=profile, revision=revision, name=name, key=key):
                            self.assertTrue(prop["description"].strip())
                            self.assertNotEqual(prop["description"].lower(), key.replace("_", " "))
                    if field == "spec":
                        self.assertIn(str(plans.SPEC_BYTES), root["description"])
                        nodes = root["properties"]["nodes"]
                        self.assertIn("overlapping", nodes["description"])
                        node = nodes["items"]["properties"]
                        self.assertIn("ancestor", node["target"]["properties"]["node"]["description"])
                        self.assertIn("succeed", node["after"]["description"])
                        self.assertIn("same-project", node["handoff"]["description"])
                        self.assertIn(f"{plans.PROMPT_BYTES} UTF-8 bytes", node["prompt"]["description"])
                    elif field == "contract":
                        self.assertIn(str(decisions.ENVELOPE_BYTES), root["description"])
                        props = root["properties"]
                        self.assertIn("no expiry", props["ttl_seconds"]["description"])
                        self.assertIn("family and project", props["evidence"]["description"])
                        self.assertIn("digest", props["evidence"]["items"]["properties"]["sha256"]["description"])
                    else:
                        self.assertIn("{} clears", root["description"])
                        for key in LIMITS:
                            prop = root["properties"][key]
                            self.assertIn("Soft" if key in SOFT else "Hard", prop["description"])
                            self.assertEqual(resolve(schema, prop)["maximum"], LIMITS[key])

                response = tools["codex_respond"]["properties"]["response"]
                typed = response["properties"]["decision"]["anyOf"][1]["properties"]
                self.assertIn("unexpired", typed["context_hash"]["description"])
                self.assertIn("Offered", typed["option_id"]["description"])
                for branch in response["anyOf"]:
                    for key, prop in branch["properties"].items():
                        if key != "decision":
                            self.assertTrue(prop["description"].strip())
