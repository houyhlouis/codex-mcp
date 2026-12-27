"""Wire input contracts retain their meaning without a schema registry or network."""

import itertools
import json
import unittest

from codex_local_mcp import forms
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.operation_contracts import PUBLIC_OPERATIONS
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate
from tests.test_operation_contracts import denied_cases, sample
from tests.test_result_contract import Draft202012Validator


def expand(root, node):
    """Check every local target independently and return the constraint tree."""
    if isinstance(node, list):
        return [expand(root, item) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        prefix, group, field = node["$ref"].split("/")
        if prefix != "#" or group not in ("properties", "$defs") or node.keys() - {"$ref", "description"}:
            raise AssertionError(node)
        target = root[group][field]
        if "$ref" in target or group == "properties" and (
                not node.get("description") or target["type"] not in ("integer", "string")):
            raise AssertionError((node, target))
        node = target
    return {k: expand(root, v) for k, v in node.items() if k not in ("$defs", "description")}


class CompactInputsTest(unittest.TestCase):
    def test_reordered_schema_matches_every_declared_field_default_and_restriction(self):
        for version in MCP_VERSIONS:
            for profile in ("full", "core"):
                for tool in catalog_for(version, profile):
                    name = tool["name"]
                    with self.subTest(version=version, profile=profile, name=name):
                        op = ToolProfile(profile).operations[name]
                        wire = json.loads(json.dumps(tool["inputSchema"], sort_keys=True))
                        wire["properties"] = dict(reversed(wire["properties"].items()))
                        self.assertEqual(expand(wire, wire), op.input_schema())
                        validator = Draft202012Validator(wire) if Draft202012Validator else None
                        for choice in op.choices.values():
                            validate(choice.example, wire)
                            if validator:
                                validator.validate(choice.example)
                            for case, invalid in denied_cases(op, choice):
                                with self.assertRaises(BridgeError, msg=case):
                                    validate(invalid, wire)
                                if validator:
                                    self.assertFalse(validator.is_valid(invalid), case)

    def test_scope_and_key_factoring_never_mix_branches(self):
        """Exhaust the field powerset, including omitted default selectors."""
        for name in ("codex_plans", "codex_worktrees", "codex_queue", "codex_terminals", "codex_history",
                     "codex_options", "codex_organize"):
            op = PUBLIC_OPERATIONS[name]
            schema = next(t["inputSchema"] for t in catalog_for(MCP_VERSIONS[-1], "full") if t["name"] == name)
            validator = Draft202012Validator(schema) if Draft202012Validator else None
            keys = sorted(op.properties.keys() - {op.field})
            values = {k: sample(k, op.properties[k]) for k in keys}
            for selected in (*op.choices, None):
                choice = op.choices.get(op.default if selected is None else selected)
                selector = {} if selected is None else {op.field: selected}
                for count in range(len(keys) + 1):
                    for fields in itertools.combinations(keys, count):
                        supplied = {**selector, **{key: values[key] for key in fields}}
                        expected = (choice is not None and supplied.keys() <= op.allowed(choice)
                                    and supplied.keys() >= set(op.required(choice))
                                    and (not choice.exactly or len(supplied.keys() & set(choice.exactly)) == 1))
                        try:
                            validate(supplied, schema)
                        except BridgeError:
                            valid = False
                        else:
                            valid = True
                        self.assertEqual(valid, expected, supplied)
                        if validator:
                            self.assertEqual(validator.is_valid(supplied), expected, supplied)

    def test_event_selectors_allow_individual_reads_and_keep_conflicts_out(self):
        selectors = {"task_id": "T1", "task_ids": ["T1"], "tasks_cursor": "next"}
        for profile in ("full", "core"):
            schema = next(t["inputSchema"] for t in catalog_for(MCP_VERSIONS[-1], profile) if t["name"] == "codex_events")
            validator = Draft202012Validator(schema) if Draft202012Validator else None
            for count in range(len(selectors) + 1):
                for selected in itertools.combinations(selectors, count):
                    for view in (None, "default", "compact", "outcome"):
                        args = {key: selectors[key] for key in selected}
                        if view is not None:
                            args["view"] = view
                        allowed = count <= 1 and (view == "outcome" or not args.keys() & {"task_ids", "tasks_cursor"})
                        if allowed:
                            validate(args, schema)
                        else:
                            with self.assertRaises(BridgeError, msg=args):
                                validate(args, schema)
                        if validator:
                            self.assertEqual(validator.is_valid(args), allowed, args)

    def test_references_cannot_escape_or_expand_external_form_policy(self):
        source = {"type": "string", "minLength": 1, "maxLength": 3}
        for ref in ("https://invalid.example/schema", "#anchor", "#", "#/other/field",
                    "#/properties/missing", "#/properties/input", "#/properties/field/minLength"):
            schema = {"type": "object", "properties": {"input": {"$ref": ref}, "field": source}}
            with self.subTest(ref=ref), self.assertRaises(BridgeError):
                validate({"input": "yes"}, schema)
        for field in ({"$ref": "#/properties/field"}, {"$anchor": "label", "type": "string"}):
            schema = {"type": "object", "properties": {"field": source, "input": field}}
            request = {"kind": "elicitation", "params": {"mode": "form", "requestedSchema": schema}}
            self.assertIsNotNone(forms.limitation(request))
            with self.assertRaises(BridgeError):
                forms.validate_response(request, request["params"], {"action": "accept", "content": {"input": "yes"}})
