"""Differential checks for the canonical wire surface and private broker calls."""

import json
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp import forms, plans
from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_call import invoke_tool
from codex_local_mcp.operation_arguments import check
from codex_local_mcp.operation_contracts import DEFAULT_HINTS, OPERATIONS, effective_hints
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, dispatch, tool_failure, validate
from tests.contract_clients import MOVED, ProfileHarness, route
from tests.test_legacy_catalog import FROZEN

try:
    from jsonschema import Draft202012Validator
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema":
        raise
    Draft202012Validator = None


ARCHIVE = Path(__file__).with_name("fixtures") / "audit-v0.4.0"
MIGRATION = json.loads((ARCHIVE / "migration.json").read_bytes())

# Independent expectations for siblings that share a descriptor. Queue,
# terminal and goal reads can reconcile claims. A result read can cause
# budget enforcement, and child discovery can adopt and resume descendants.
PASSIVE = {
    "plans": ("inspect", "list", "validate"), "status": (None,), "projects": ("list",), "worktrees": ("plan",),
    "models": (None,), "list": ("default", "compact"),
    "get": ("default", "compact", "artifact", "permissions", "reconciliation"),
    "events": ("default", "compact", "outcome"), "history": ("turns", "items"),
    "requests": (None,), "review_request": ("details",), "capabilities": (None,), "settings": ("get",),
    "subagents": (False,), "skills": (None,), "diff": (None,), "usage": (None,), "sessions": ("list",),
}
MIXED_KEYS = {
    "plans": ("submit", "cancel"), "worktrees": ("create", "cleanup"), "settings": ("next", "current"),
    "queue": ("add", "update", "delete", "reorder", "start"), "terminals": ("terminate", "clean"),
    "goal": ("set", "clear"), "sessions": ("import",),
}


# The release order is stable after replacing or folding each original
# entry. A split operation need not occupy the slot of its old name.
REPLACEMENTS = {
    "codex_delegate": "codex_send", "codex_usage": "codex_status", "codex_review_request": "codex_prompt_human",
    "codex_diff": "codex_evidence", "codex_sessions": "codex_import", "codex_models": "codex_options",
    "codex_skills": "codex_options", "codex_capabilities": "codex_options",
    "codex_rename": "codex_organize", "codex_archive": "codex_organize",
}
CURRENT_SELECTORS = {
    "codex_status": ("view", ["health", "limits"], "health"),
    "codex_options": ("kind", ["models", "skills", "capabilities"], None),
    "codex_list": ("source", ["bridge", "native"], "bridge"),
    "codex_get": ("view", ["default", "compact", "reconciliation", "permissions"], "default"),
    "codex_evidence": ("view", ["diff", "result", "artifact"], None),
    "codex_requests": ("view", ["list", "details"], "list"),
    "codex_send": ("mode", ["follow_up", "steer", "delegate"], "follow_up"),
    "codex_organize": ("action", ["rename", "archive", "restore"], None),
    "codex_plans": ("action", ["submit", "inspect", "list", "cancel", "validate"], None),
}
# Counts include the generated negative and every missing or forbidden field.
# The final column is the number permitted only by the old wire schema.
COUNTS = {"full": (71, 552, 0), "core": (33, 210, 0),
          "v0.4-full": (71, 526, 293), "v0.4-core": (31, 189, 91)}
ORIGINAL = {new: old for old, new in MOVED.items()}


def broker_example(profile, op, selector, values):
    """Predict the original call independently of the production router."""
    pair = op.name, selector
    if profile.legacy or pair not in ORIGINAL:
        return op.name, arguments(op.name, values)
    original, selected = ORIGINAL[pair]
    expected = dict(values)
    expected.pop(op.field, None)
    if pair != ("codex_list", "bridge") and selected is not None:
        expected[OPERATIONS[original].field] = selected
    return original, arguments(original, expected)


def broker_check(profile, name, values):
    target, decoded = frontend_call(name, values, profile)
    op = profile.operations[target] if profile.legacy else OPERATIONS[target]
    # v0.4 discovery checks the asserted offset against the signed cursor
    # inside children.page, after removing it from the new page arguments.
    checked = dict(decoded)
    if profile.broker_method(target, decoded) == "v04_subagents" and "cursor" in decoded and decoded["refresh"]:
        checked.pop("offset", None)
    check(op, checked)
    return target, decoded


def catalogs():
    for profile in ToolProfile:
        for revision in MCP_VERSIONS:
            schemas = {t["name"]: t for t in catalog_for(revision, profile)}
            yield profile, revision, schemas


def sample(field, schema):
    """A non-default value of the right type for testing branch boundaries."""
    if field in ("path", "repo", "workdir"):
        return "/project"
    if "enum" in schema:
        return next(value for value in schema["enum"] if value != schema.get("default"))
    if "const" in schema:
        return schema["const"]
    if schema["type"] == "integer":
        return 2
    if schema["type"] == "string":
        return "a" * schema.get("minLength", 1)
    if schema["type"] == "boolean":
        return not schema.get("default")
    if schema["type"] == "array":
        return ["A1"]
    if field == "contract":
        return {"version": 1, "id": "sample"}
    if field == "spec":
        return {"version": 1, "name": "p", "nodes": [
            {"id": "a", "action": "start", "target": {"project_id": "P1"}, "prompt": "Go"}]}
    return {}


def denied_cases(op, choice):
    yield "negative", choice.negative
    yield "unknown", {**choice.example, "untrusted": True}
    if op.name == "codex_options" and choice.example["kind"] == "models":
        yield "unverified provider", {**choice.example, "task_id": "T", "model_provider": "foreign"}
    for field in op.required(choice):
        yield "missing " + field, {k: v for k, v in choice.example.items() if k != field}
    for field in sorted(op.properties.keys() - op.allowed(choice)):
        value = sample(field, op.properties[field])
        validate(value, op.properties[field])
        yield "forbidden " + field, {**choice.example, field: value}
    if choice.exactly:
        yield "both selectors", {**choice.example, **{k: sample(k, op.properties[k]) for k in choice.exactly}}
    if choice.change:
        yield "no changes", {k: v for k, v in choice.example.items() if k not in choice.optional}
    if op.field:
        yield "unknown selector", {**choice.example, op.field: "unavailable"}
        if op.default is None and op.identity != "pending_request_id":
            yield "no selector", {k: v for k, v in choice.example.items() if k != op.field}


class OperationContractTest(unittest.TestCase):
    def assert_case(self, op, schema, validator, values, valid, *, profile=None, signed_offset=False):
        try:
            validate(values, schema)
        except BridgeError:
            accepted = False
        else:
            accepted = True
        if validator is not None:
            self.assertEqual(validator.is_valid(values), accepted, values)
        # Compatibility profiles advertise the original schemas intact.
        # Regardless of that vocabulary every negative must fail at runtime.
        if valid or profile is None or not profile.legacy:
            self.assertEqual(accepted, valid, values)

        def normalize():
            if profile is not None:
                return broker_check(profile, op.name, values)
            args = arguments(op.name, values)
            check(op, args)
            return op.name, args

        if valid or signed_offset:
            target, decoded = normalize()
            self.assertEqual(arguments(target, decoded), decoded)
            if profile is not None:
                self.assertEqual((target, decoded), broker_example(profile, op, op.select(values), values))
            if signed_offset:
                self.assertTrue(accepted)
                self.assertEqual(decoded["offset"], values["offset"])
                self.assertEqual(profile.broker_method(target, decoded), "v04_subagents")
        else:
            with self.assertRaises(BridgeError, msg=values):
                normalize()
        return accepted

    def exercise(self, op, schema, profile=None):
        validator = Draft202012Validator(schema) if Draft202012Validator else None
        totals = Counter()
        for selector, choice in op.choices.items():
            with self.subTest(selector=selector):
                self.assertEqual(op.select(choice.example), selector)
                self.assert_case(op, schema, validator, choice.example, True, profile=profile)
                totals["choices"] += 1
                if selector == op.default and selector is not None:
                    implicit = {k: v for k, v in choice.example.items() if k != op.field}
                    self.assert_case(op, schema, validator, implicit, True, profile=profile)
                    if profile is None:
                        self.assertEqual(arguments(op.name, implicit), arguments(op.name, choice.example))
                    else:
                        self.assertEqual(frontend_call(op.name, implicit, profile),
                                         frontend_call(op.name, choice.example, profile))
                for field in choice.exactly:
                    alternative = {k: v for k, v in choice.example.items() if k not in choice.exactly}
                    alternative[field] = sample(field, op.properties[field])
                    # Pre-start skill discovery is new. The old client still
                    # needs a task even though the broker can serve projects.
                    visible = field in schema["properties"]
                    if not visible:
                        self.assertEqual((profile, op.name), (ToolProfile.V04_FULL, "codex_skills"))
                    self.assertEqual(self.assert_case(op, schema, validator, alternative, visible, profile=profile), visible)
                for case, values in denied_cases(op, choice):
                    with self.subTest(variation=case):
                        signed = (profile is not None and profile.legacy and op.name == "codex_subagents"
                                  and selector is True and case == "negative")
                        accepted = self.assert_case(op, schema, validator, values, False,
                                                    profile=profile, signed_offset=signed)
                        totals["negative"] += 1
                        totals["runtime"] += accepted
        return totals["choices"], totals["negative"], totals["runtime"]

    def test_broker_choices_retain_all_original_selectors_and_guards(self):
        self.assertEqual({name for name, op in OPERATIONS.items() if op.field}, MIGRATION["selectors"].keys())
        totals = []
        for name, op in OPERATIONS.items():
            with self.subTest(name=name):
                if op.field:
                    frozen = MIGRATION["selectors"][name]
                    values = frozen["values"] + (["validate"] if name == "codex_plans" else [])
                    self.assertEqual((op.field, list(op.choices), op.default),
                                     (frozen["field"], values, frozen.get("default")))
                totals.append(self.exercise(op, op.input_schema()))
        self.assertEqual(tuple(map(sum, zip(*totals, strict=True))), (72, 535, 0))

    def test_every_selector_every_revision_both_profiles(self):
        self.assertEqual(len(MCP_VERSIONS), 5)
        self.assertEqual(set(COUNTS), set(ToolProfile))
        for profile, revision, catalog in catalogs():
            archived = {t["name"]: t for t in FROZEN[profile.base]}
            expected = archived if profile.legacy else dict.fromkeys(REPLACEMENTS.get(n, n) for n in archived)
            self.assertEqual(list(catalog), list(expected))
            totals = []
            for name, tool in catalog.items():
                op = profile.operations[name]
                schema = tool["inputSchema"]
                with self.subTest(profile=profile, revision=revision, tool=name):
                    self.assertEqual(schema["type"], "object")
                    self.assertIs(schema["additionalProperties"], False)
                    if Draft202012Validator and revision == MCP_VERSIONS[0]:
                        Draft202012Validator.check_schema(schema)
                    if profile.legacy:
                        self.assertEqual(schema, archived[name]["inputSchema"])
                    else:
                        self.assertNotIn("request_id", schema["properties"])
                        self.assertEqual(schema["properties"].keys(), op.properties.keys())
                    if op.field:
                        if not profile.legacy and name in CURRENT_SELECTORS:
                            field, values, default = CURRENT_SELECTORS[name]
                            if name == "codex_list" and profile == ToolProfile.CORE:
                                values = ["bridge"]
                        else:
                            frozen = MIGRATION["selectors"][name]
                            field, values, default = frozen["field"], frozen["values"], frozen.get("default")
                        self.assertEqual((op.field, list(op.choices), op.default), (field, values, default))
                        prop = schema["properties"][field]
                        self.assertEqual(prop.get("enum", [True, False]), values)
                        self.assertEqual(prop.get("default"), default)
                        self.assertEqual(field in schema.get("required", ()), default is None and name != "codex_review_request")
                    totals.append(self.exercise(op, schema, profile))
            self.assertEqual(tuple(map(sum, zip(*totals, strict=True))), COUNTS[profile], (profile, revision))

    def test_effects_key_requirements_and_lost_reply_retryability(self):
        self.assertEqual(DEFAULT_HINTS, {"readOnlyHint": False, "destructiveHint": True,
                                         "idempotentHint": False, "openWorldHint": True})
        for name, op in OPERATIONS.items():
            short = name.removeprefix("codex_")
            expected = PASSIVE.get(short, ())
            with self.subTest(name=name):
                self.assertCountEqual([s for s, c in op.choices.items() if c.passive], expected)
                hints = effective_hints(op.annotations())
                self.assertEqual(hints["readOnlyHint"], len(expected) == len(op.choices))
                self.assertEqual(hints["openWorldHint"], short not in ("list", "events", "requests", "diff"))
                if not hints["readOnlyHint"]:
                    self.assertFalse(hints["idempotentHint"])
                    self.assertEqual(hints["destructiveHint"], short not in ("projects", "rename", "fork"))
            for selector, choice in op.choices.items():
                with self.subTest(name=name, selector=selector):
                    keyed = selector in MIXED_KEYS[short] if short in MIXED_KEYS else name in MIGRATION["operations"]
                    self.assertEqual(choice.keyed, keyed)
                    self.assertEqual("operation_id" in choice.example, keyed)
                    args = arguments(name, choice.example)
                    timeout = BridgeError("lost reply", code="native_timeout", uncertain=True, retryable=False)
                    result = tool_failure(timeout, name, args)["error"]
                    self.assertIs(result["retryable"], selector in expected)
                    self.assertTrue(result["uncertain"])

    def test_identities_are_exact_and_legacy_defaults_are_not_new_instructions(self):
        for name, op in OPERATIONS.items():
            for selector, choice in op.choices.items():
                with self.subTest(name=name, selector=selector):
                    canonical = choice.example
                    private = arguments(name, canonical)
                    self.assertFalse(private.keys() & {"operation_id", "pending_request_id"})
                    if op.identity in canonical:
                        key = canonical[op.identity]
                        old = {k: v for k, v in canonical.items() if k != op.identity}
                        for fields in (old, canonical):
                            self.assertEqual(arguments(name, {**fields, "request_id": key}), private)
                        with self.assertRaises(BridgeError):
                            arguments(name, {**canonical, "request_id": "conflicting"})
                    for key in {"operation_id", "pending_request_id"} - canonical.keys():
                        with self.assertRaises(BridgeError):
                            arguments(name, {**canonical, key: "wrong kind"})
                    # A client applying defaults from every branch must not
                    # prompt a human, set a goal or change the retry identity.
                    injected = {**op.defaults, **canonical}
                    if name == "codex_sessions" and selector == "list":
                        injected["confirm_stopped"] = False
                    if name == "codex_goal" and selector == "get":
                        injected["user_requested"] = False
                    self.assertEqual(arguments(name, injected), private)
                    self.assertFalse((private.keys() - {"request_id"}) - op.allowed(choice))

    def test_each_public_action_keeps_its_effect_identity_and_applicable_defaults(self):
        for profile in ToolProfile:
            catalog = catalog_for(MCP_VERSIONS[-1], profile)
            for descriptor in catalog:
                name = descriptor["name"]
                op = profile.operations[name]
                schema = descriptor["inputSchema"]
                if not profile.legacy:
                    hints = effective_hints(descriptor.get("annotations"))
                    self.assertEqual(hints["readOnlyHint"], all(c.passive for c in op.choices.values()))
                    local = {"codex_events", "codex_requests"} | ({"codex_list"} if profile == ToolProfile.CORE else set())
                    self.assertEqual(hints["openWorldHint"], name not in local)
                for selector, choice in op.choices.items():
                    with self.subTest(profile=profile, name=name, selector=selector):
                        supplied = choice.example
                        original, private = broker_example(profile, op, selector, supplied)
                        target = OPERATIONS[original]
                        action = target.choices[target.select(private)]
                        self.assertEqual((choice.effect, choice.keyed, choice.confirmation),
                                         (action.effect, action.keyed, action.confirmation))
                        self.assertEqual(broker_check(profile, name, supplied), (original, private))
                        if "request_id" in private:
                            key = private["request_id"]
                            self.assertEqual(supplied[target.identity], key)
                            old = {k: v for k, v in supplied.items() if k != target.identity}
                            for spelling in (old, supplied):
                                values = {**spelling, "request_id": key}
                                if profile.legacy:
                                    validate(values, schema)
                                    self.assertEqual(broker_check(profile, name, values), (original, private))
                                else:
                                    with self.assertRaises(BridgeError):
                                        validate(values, schema)
                                    with self.assertRaises(BridgeError):
                                        frontend_call(name, values, profile)
                            with self.assertRaises(BridgeError):
                                frontend_call(name, {**supplied, "request_id": "different"}, profile)
                        for other in {"operation_id", "pending_request_id"} - supplied.keys():
                            with self.assertRaises(BridgeError):
                                broker_check(profile, name, {**supplied, other: "unused"})
                        # Intentionally inject the old registry defaults, even
                        # where they no longer appear in current discovery.
                        injected = {**op.defaults, **supplied}
                        if not profile.legacy and injected.keys() - op.allowed(choice):
                            with self.assertRaises(BridgeError):
                                frontend_call(name, injected, profile)
                        else:
                            self.assertEqual(broker_check(profile, name, injected), (original, private))

    def check_variations(self, name, selector, accepted, rejected):
        # First exercise the original private operation, then the corresponding
        # public route(s), even when the public name or selector changed.
        original = OPERATIONS[name]
        schema = original.input_schema()
        validator = Draft202012Validator(schema) if Draft202012Validator else None
        for valid, group in ((True, accepted), (False, rejected)):
            for changes in group:
                self.assert_case(original, schema, validator, {**original.choices[selector].example, **changes}, valid)
        for profile, revision, catalog in catalogs():
            public, selected = route(profile, name, selector)
            if public not in catalog:
                self.assertNotIn(profile.base, profile.operations[public].profiles)
                continue
            op = profile.operations[public]
            schema = catalog[public]["inputSchema"]
            validator = Draft202012Validator(schema) if Draft202012Validator else None
            if selected not in op.choices:
                self.assertEqual((profile, name, selector), (ToolProfile.V04_FULL, "codex_plans", "validate"))
                self.assertNotIn("validate", schema["properties"]["action"]["enum"])
                continue
            for valid, group in ((True, accepted), (False, rejected)):
                for i, changes in enumerate(group):
                    with self.subTest(profile=profile, revision=revision, name=public, selector=selected, valid=valid, case=i):
                        values = {**op.choices[selected].example, **changes}
                        permitted = self.assert_case(op, schema, validator, values, valid, profile=profile)
                        if profile.legacy and name == "codex_plans":
                            # v0.4 advertised an opaque object. Today's broker
                            # must still catch every invalid graph shape.
                            self.assertTrue(permitted)

    def test_plan_targets_graph_shape_and_canonical_resubmission(self):
        start = {"id": "a", "action": "start", "target": {"project_id": "P1"}, "prompt": "Inspect"}
        follow = {"id": "b", "action": "send", "target": {"node": "a"}, "after": ["a"], "prompt": "Check"}
        review = {"id": "c", "action": "review", "target": {"node": "a"}, "after": ["b"]}
        graph = {"version": 1, "name": "Inspect", "nodes": [start, follow, review]}
        parallel = {**graph, "nodes": [{**start, "id": str(i), "target": {"project_id": str(i)}} for i in range(16)]}
        accepted = [graph, {**graph, "max_parallel": 4}, plans.validate(parallel), plans.validate(graph),
                    {**graph, "nodes": [{**start, "target": {"workdir": "/project"}, "priority": -10,
                                         "on_failure": "continue", "handoff": False}]}]
        invalid = [{**graph, **change} for change in (
            {"version": True}, {"extra": True}, {"max_parallel": 0}, {"max_parallel": 5}, {"nodes": []},
            {"nodes": [start] * 17}, {"name": "n" * 65}, {"needs_resolution": [["a"]]},
        )]
        invalid += [{**graph, "nodes": [node]} for node in (
            {**start, "id": "not an ID"}, {**start, "id": "x" * 33}, {**start, "action": "exec"},
            {**start, "priority": 11}, {**start, "handoff": 1}, {**start, "on_failure": "ignore"},
            {**start, "target": {}}, {**start, "target": {"workdir": "relative"}},
            {**start, "target": {"project_id": "P", "workdir": "/project"}},
            {**start, "target": {"node": "x"}}, {**start, "target": {"task_id": "T"}},
            {**start, "prompt": "p" * 16385}, {**start, "unexpected": "unused"},
            {**follow, "target": {"project_id": "P"}}, {**review, "target": {"workdir": "/project"}},
            {**follow, "after": []}, {**review, "after": [1]}, {k: v for k, v in review.items() if k != "after"},
            *({k: v for k, v in n.items() if k != "prompt"} for n in (start, follow)),
        )]
        for action in ("submit", "validate"):
            self.check_variations("codex_plans", action, [{"spec": spec} for spec in accepted],
                                  [{"spec": spec} for spec in invalid])

    def test_plan_start_settings_are_current_only_and_do_not_leak_to_dependent_nodes(self):
        start = {"id": "a", "action": "start", "prompt": "Read", "target": {"project_id": "P1"}}
        settings = {"access": "read", "approval_mode": "ask", "collaboration_mode": "plan",
                    "model": "small", "effort": "high", "service_tier": "default"}
        spec = {"version": 1, "name": "Test", "nodes": [{**start, "settings": settings}]}
        for profile, revision, catalog in catalogs():
            with self.subTest(profile=profile, revision=revision):
                if profile.base == "core":
                    self.assertNotIn("codex_plans", catalog)
                    with self.assertRaises(BridgeError) as exc:
                        frontend_call("codex_plans", {"action": "validate", "spec": spec}, profile)
                    self.assertEqual(exc.exception.code, "tool_not_in_profile")
                    continue
                op = profile.operations["codex_plans"]
                schema = catalog[op.name]["inputSchema"]
                validator = Draft202012Validator(schema) if Draft202012Validator else None
                for action in ("submit", "validate"):
                    values = {"action": action, "spec": spec}
                    if action == "submit":
                        values["operation_id"] = "plan"
                    accepted = self.assert_case(op, schema, validator, values, not profile.legacy, profile=profile)
                    self.assertEqual(accepted, not profile.legacy or action == "submit")
                    if action == "submit" and profile.legacy:
                        with self.assertRaises(BridgeError) as exc:
                            broker_check(profile, op.name, values)
                        self.assertEqual(exc.exception.details["plan_error"], "invalid_plan")
        bad = [{"spec": {**spec, "nodes": [{**start, "settings": value}]}} for value in (
            {}, None, {"access": "root"}, {"approval_mode": "never"}, {"model": "x" * 129}, {"effort": "x\n"},
            {"service_tier": ""}, {"collaboration_mode": "auto"}, {"unexpected": True})]
        bad.extend({"spec": {**spec, "nodes": [start, {"action": action, "id": "b", "target": {"node": "a"},
                   "after": ["a"], "settings": settings, "prompt": "Read"}]}} for action in ("send", "review"))
        for action in ("submit", "validate"):
            self.check_variations("codex_plans", action, [], bad)

    def test_guidance_is_bounded_and_a_typed_decision_supplements_text(self):
        ref = {"task_id": "T", "turn_id": "U", "result_id": "R", "sha256": "a" * 64}
        contract = {"id": "pick", "version": 1, "goal": "Choose", "options": [{"id": "a", "label": "Inspect"}],
                    "evidence": [ref], "constraints": ["No writes"], "deliverables": ["Report"], "verification": ["Read"]}
        self.check_variations("codex_delegate", None,
            [{"contract": {**contract, "ttl_seconds": seconds}} for seconds in (60, 604800)],
            [{"contract": {**contract, **extra}} for extra in (
                {"version": True}, {"id": "bad id"}, {"authority": "human"}, {"goal": "a" * 4097},
                {"options": [{"id": "b"}]}, {"options": [{"id": "abc", "label": "ok", "extra": 1}]},
                {"ttl_seconds": 59}, {"ttl_seconds": 604801}, {"evidence": [{**ref, "sha256": "x"}]},
                {"constraints": ["a"] * 17}, {"verification": [""]}, {"deliverables": ["b" * 1025]},
            )])
        choice = {"version": 1, "id": "pick", "context_hash": "b" * 64, "option_id": "a", "rationale": "Known"}
        self.check_variations("codex_respond", None, [{"response": value} for value in (
            {"text": "Inspect", "decision": choice}, {"text": "Inspect"}, {"decision": "decline"},
            {"decision": "cancel"}, {"decision": "accept"}, {"permissions": {}},
            {"permissions": {"network": {"enabled": True}}, "scope": "turn"},
            {"answers": {"q": {"answers": ["blue"]}}}, {"action": "accept", "content": {"answer": "ok"}},
        )], [{"response": value} for value in (
            {"decision": choice}, {"text": " ", "decision": choice}, {"text": 1, "decision": choice},
            {"text": "OK", "decision": "accept"}, {"text": "OK", "decision": {**choice, "extra": False}},
            {"text": "OK", "decision": {**choice, "context_hash": "short"}}, {"decision": "acceptForSession"},
        )])

    def test_response_shapes_are_disjoint_without_guessing_the_live_form(self):
        decision = {"version": 1, "id": "choice", "context_hash": "a" * 64}
        accepted = (
            {}, {"scope": "turn"}, {"text": "Go"}, {"text": "Go", "decision": decision},
            {"decision": "accept"}, {"decision": "decline"}, {"decision": "cancel"},
            *({"permissions": denial} for denial in ({}, None, False, [])),
            {"permissions": {"fileSystem": {"read": ["src"]}, "network": {"enabled": False}}, "scope": "turn"},
            {"answers": {"native.id": {"answers": ["A", "B"]}, "另一个问题": {"answers": ["Y"]}}},
            {"action": "accept", "content": {"native": 1, "other": False}},
            {"action": "cancel"}, {"action": "decline", "content": None},
        )
        rejected = (
            {"text": "go", "permissions": {}}, {"decision": "accept", "other": True},
            {"text": "go", "action": "cancel"}, {"text": "go", "decision": "decline"},
            {"text": "go", "decision": decision, "scope": "turn"},
            {"scope": "session"}, {"permissions": {}, "scope": "session"},
            {"permissions": True}, {"permissions": ["etc"]}, {"permissions": {"other": {}}},
            {"answers": {}}, {"answers": {"q": []}}, {"answers": {"q": {"answers": []}}},
            {"answers": {"q": {"answers": [True]}}}, {"answers": {"q": {"answers": ["y"], "extra": False}}},
            {"answers": {"q": {"answers": ["x"] * (forms.MAX_CHOICES + 1)}}},
            {"answers": {str(i): {"answers": ["x"]} for i in range(forms.MAX_FIELDS + 1)}},
            {"action": "accept"}, {"action": "accept", "content": []}, {"action": "deny"},
            {"action": "cancel", "scope": "turn"}, {"content": {}}, {"other": "unknown"},
        )
        self.check_variations("codex_respond", None, [{"response": value} for value in accepted],
                              [{"response": value} for value in rejected])

    def test_identifier_patterns_use_absolute_end_of_input(self):
        start = {"id": "a", "action": "start", "target": {"project_id": "P1"}, "prompt": "Inspect"}
        graph = {"version": 1, "name": "p", "nodes": [start]}
        self.check_variations("codex_plans", "submit", [{"spec": graph}],
            [{"spec": {**graph, "nodes": [start, node]}} for node in (
                {**start, "id": "b\n"}, {**start, "id": "b", "after": ["a\n"]},
                {"id": "b", "action": "review", "target": {"node": "a\n"}, "after": ["a"]},
            )])
        contract = {"version": 1, "id": "abc"}
        self.check_variations("codex_delegate", None, [{"contract": contract}],
            [{"contract": {**contract, "id": "abc\n"}},
             {"contract": {**contract, "options": [{"id": "a\n", "label": "one"}]}}])
        answer = {**contract, "context_hash": "a" * 64}
        self.check_variations("codex_respond", None, [{"response": {"text": "OK", "decision": answer}}],
            [{"response": {"text": "OK", "decision": {**answer, field: "a\n"}}} for field in ("id", "option_id")])
        for action in ("plan", "create"):
            self.check_variations("codex_worktrees", action, [{"name": "a" * 64}],
                [{"name": value} for value in ("a\n", "a.\n", "a..b", ".x", "a.lock", "a" * 65)])

    def test_positive_fragment_offset_requires_a_positive_sequence(self):
        self.check_variations("codex_events", "default", [
            {"event_offset": 0}, {"event_offset": 0, "event_seq": 0}, {"event_offset": 0, "event_seq": 41},
            {"event_offset": 1, "event_seq": 41},
        ], [{"event_offset": 1}, {"event_offset": 1, "event_seq": 0}])

    def test_mixed_scopes_bounds_and_exact_confirmations(self):
        self.check_variations("codex_events", "outcome", [{"task_ids": ["A"] * 50}], [
            {"task_ids": []}, {"task_ids": ["A"] * 51}, {"tasks_offset": 1}, {"tasks_cursor": "C"},
            {"task_id": "A"}, {"event_seq": 1}, {"after": 1}, {"cursors": {"A": "C" * 2049}}])
        self.check_variations("codex_queue", "reorder", [{"ordered_ids": [str(i) for i in range(100)]}],
            [{"ordered_ids": ids} for ids in ([], ["A", "A"], [""], [True], [str(i) for i in range(101)])])
        self.check_variations("codex_start", None, [{"model": "small", "effort": "high", "access": "read"}],
            [{"model": ""}, {"effort": None}, {"access": "full"}, {"approval_mode": "never"},
             {"collaboration_mode": "auto"}, {"images": ["x"] * 11}, {"skills": ["x"] * 11},
             {"context_files": ["x"] * 21}, {"output_schema": False}])
        self.check_variations("codex_settings", "next", [{"budget": {}}, {"budget": {"max_tokens": 10**12}}],
            [{"budget": {"max_tokens": 10**12 + 1}}, {"budget": {"max_turns": True}},
             {"budget": {"extra": 1}}, {"approval_mode": "inherit"}])
        self.check_variations("codex_sessions", "import", [{"confirm_stopped": True}],
            [{"confirm_stopped": 1}, {"confirm_stopped": False}, {"workdir": "/project"}])
        self.check_variations("codex_revert", None, [{"confirm_history_only": True}],
            [{"confirm_history_only": "yes"}, {"confirm_history_only": False}, {"confirm_history_only": 1}])
        for view, maximum in (("result", 200), ("permissions", 200), ("artifact", 262144)):
            self.check_variations("codex_get", view, [{"limit": maximum}], [{"limit": 0}, {"limit": maximum + 1}])

    def test_untrusted_forms_cannot_opt_into_catalog_rules(self):
        for clause in ({"if": True, "then": True}, {"oneOf": [True]}, {"$defs": {"s": {"type": "string"}}},
                       {"propertyNames": {"enum": ["field"]}}, {"maxProperties": 1}, {"$ref": "#/$defs/s"}):
            schema = {"type": "object", "properties": {"field": {"type": "string"}}, **clause}
            req = {"kind": "elicitation", "params": {"mode": "form", "requestedSchema": schema}}
            with self.subTest(clause=clause):
                self.assertIsNotNone(forms.limitation(req))
                with self.assertRaises(BridgeError):
                    forms.validate_response(req, req["params"], {"action": "accept", "content": {"field": "ok"}})


class BrokerMatrixTest(ProfileHarness):
    async def test_invalid_fragment_and_response_shapes_do_not_access_live_state(self):
        changes = self.store.db.total_changes
        with (patch.object(self.service, "events") as events,
              patch.object(self.service, "respond") as respond):
            for fields in ({}, {"event_seq": 0}):
                with self.assertRaisesRegex(BridgeError, "event_offset requires a positive event_seq") as error:
                    await dispatch(self.service, "codex_events", {"event_offset": 1, **fields})
                self.assertEqual(error.exception.code, "invalid_arguments")
            for response in ({"text": "go", "permissions": {}}, {"decision": "accept", "other": True},
                             {"action": "accept"}, {"permissions": {}, "scope": "session"}):
                for spelling in ("pending_request_id", "request_id"):
                    with self.assertRaises(BridgeError) as error:
                        await dispatch(self.service, "codex_respond", {spelling: "R", "response": response})
                    self.assertEqual(error.exception.code, "invalid_response")
            events.assert_not_called()
            respond.assert_not_called()
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_starting_at_zero_and_runtime_fragment_identity_keep_their_old_meanings(self):
        with self.store.transaction():
            seq = self.store.event(None, "fixture", {"text": "content"})
        initial = await dispatch(self.service, "codex_events", {})
        self.assertEqual(initial["events"][0]["seq"], seq)
        for options in ({"event_offset": 0}, {"event_offset": 0, "event_seq": 0},
                        {"event_offset": 0, "event_seq": seq}):
            self.assertEqual(await dispatch(self.service, "codex_events", options), initial)
        page = await dispatch(self.service, "codex_events", {"event_offset": 1, "event_seq": seq})
        self.assertEqual(page["events"][0]["fragment_offset"], 1)
        with self.assertRaisesRegex(BridgeError, "Event fragment identity changed") as stale:
            await dispatch(self.service, "codex_events", {"event_offset": 1, "event_seq": seq + 1})
        self.assertEqual(stale.exception.code, "state_invalid")

    async def test_malformed_typed_answers_do_not_consume_the_live_request(self):
        task = await self.start_task("parent")
        request, = (await self.until(task["id"], ("waiting",)))["pending_requests"]
        key = request["id"]
        original = self.store.get("requests", key)
        decision = {"version": 1, "id": "test", "context_hash": "a" * 64}
        with patch.object(self.service.backend, "respond", wraps=self.service.backend.respond) as reply:
            for response in ({"decision": decision}, {"decision": decision, "text": "  "},
                             {"decision": decision, "text": 42}):
                with self.assertRaises(BridgeError) as direct:
                    await self.service.respond(key, response)
                self.assertEqual(direct.exception.code, "invalid_response")
                for spelling in ("request_id", "pending_request_id"):
                    with self.assertRaises(BridgeError) as error:
                        await dispatch(self.service, "codex_respond", {spelling: key, "response": response})
                    self.assertEqual(error.exception.as_dict(), direct.exception.as_dict())
            reply.assert_not_called()
            self.assertEqual(self.store.get("requests", key), original)
            self.assertIn(key, self.service.raw_requests)
            self.assertFalse(self.store.db.execute("SELECT 1 FROM decision_receipts").fetchone())
            await dispatch(self.service, "codex_respond", {"pending_request_id": key, "response": {"text": "Proceed"}})
            reply.assert_awaited_once()

    async def invoke(self, profile, version, name, values):
        async def local(config):
            self.assertIs(config, self.cfg)

        async def execute(target, args):
            method = profile.broker_method(target, args)
            return await self.exchange(self.cfg, method, name=target, args=args)

        params = {"name": name, "arguments": values}
        return await invoke_tool(self.cfg, profile, version, params, local, execute)

    async def test_all_invalid_choices_fail_before_service_admission_or_native_work(self):
        changes = self.store.db.total_changes
        with (patch.object(self.service.backend, "call") as native,
              patch.object(self.service, "operation") as operation,
              patch.object(self.service, "respond") as respond,
              patch.object(self.service, "review_request") as review):
            attempts = Counter()
            for profile, revision, name, selector in self.matrix():
                op = profile.operations[name]
                for variation, values in denied_cases(op, op.choices[selector]):
                    with self.subTest(profile=profile, revision=revision, name=name, selector=selector, case=variation):
                        try:
                            reply = await self.invoke(profile, revision, name, values)
                        except BridgeError as exc:
                            self.assertLess(revision, "2025-11-25")
                            error = exc.as_dict()
                        else:
                            self.assertTrue(reply["isError"])
                            error = json.loads(reply["content"][0]["text"])["error"]
                        if (profile.legacy and name == "codex_subagents" and selector is True
                                and variation == "negative"):
                            # A v0.4 cursor can assert an offset. The sample's
                            # forged cursor is refused before child discovery.
                            self.assertEqual((error["code"], error["cursor_kind"], error["resume_cursor"]),
                                             ("cursor_expired", "subagents", None))
                        elif selector == "steer" and variation in ("forbidden model", "forbidden effort",
                                                                  "forbidden output_schema"):
                            self.assertEqual(error["code"], "state_conflict")
                        else:
                            self.assertIn(error["code"], {"invalid_arguments", "user_request_required", "stale_turn"})
                        self.assertFalse(error["uncertain"] or error["retryable"])
                        attempts[profile, revision] += 1
            self.assertEqual(attempts, {(p, v): COUNTS[p][1] for p in ToolProfile for v in MCP_VERSIONS})
            native.assert_not_called()
            operation.assert_not_called()
            review.assert_not_called()
            respond.assert_not_called()
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM admissions").fetchone())

    async def test_each_positive_choice_routes_one_call_with_the_declared_identity(self):
        # Record the exact service method and receipt boundary separately
        # from live native cases, without creating additional conversations.
        async def once(key, name, values, run, *, legacy_args):
            self.assertEqual(key, values["request_id"])
            return await run()

        for profile, revision, name, selector in self.matrix():
            with self.subTest(profile=profile, revision=revision, name=name, selector=selector):
                op = profile.operations[name]
                choice = op.choices[selector]
                target, expected = broker_example(profile, op, selector, choice.example)
                method = {"codex_list": "list_tasks", "codex_requests": "request_page"}.get(
                    target, target.removeprefix("codex_"))
                service = Mock(store=self.store)
                service.operation = AsyncMock(side_effect=once)
                sync = method in ("get", "projects", "list_tasks", "request_page", "review_request")
                result = {"sessions": [], "nextCursor": None} if method == "sessions" else {}
                control = Mock(return_value=result) if sync else AsyncMock(return_value=result)
                setattr(service, method, control)
                service.public_request.return_value = {"id": "R1", "kind": "parent_question", "task_id": "T1"}
                self.calls.clear()
                with (patch.object(self, "service", service),
                      patch("codex_local_mcp.children.page", AsyncMock(return_value={})) as snapshot):
                    reply = await self.invoke(profile, revision, name, choice.example)
                self.assertIs(reply["ok"], True)
                (channel, called, sent), = self.calls
                self.assertEqual((called, sent), (target, expected))
                self.assertEqual(service.operation.await_count, int(choice.keyed))
                if choice.keyed:
                    self.assertEqual(reply["operation_id"], choice.example["operation_id"])
                    self.assertEqual(service.operation.call_args.args[1:3], (target, expected))
                if "pending_request_id" in choice.example:
                    self.assertEqual(reply["pending_request_id"], "R1")
                    self.assertNotIn("operation_id", reply)
                if target == "codex_subagents" and profile.legacy:
                    self.assertEqual(channel, "v04_subagents")
                    snapshot.assert_awaited_once_with(service, **expected, snapshots=True,
                                                      asserted_offset=expected["offset"])
                    control.assert_not_called()
                    continue
                snapshot.assert_not_called()
                if target == "codex_sessions" and expected["action"] == "list" and not profile.legacy:
                    self.assertEqual(channel, "native_discovery")
                    expected["scoped_discovery"] = True
                elif target == "codex_plans" and selector == "submit" and profile.legacy:
                    self.assertEqual(channel, "v04_plans")
                else:
                    self.assertEqual(channel, "tool")
                if method == "review_request":
                    control.assert_called_once_with("R1")
                    service.respond.assert_not_called()
                    self.assertEqual("request" in reply, expected.get("mode") == "prompt")
                    continue
                if choice.keyed and method != "start":
                    key = expected.pop("request_id")
                    if method == "queue":
                        expected["operation_id"] = key
                if method == "respond":
                    expected.update(human=False, review_source=None)
                control.assert_called_once_with(**expected)
