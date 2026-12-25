"""Differential checks for the canonical wire surface and private broker calls."""

import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp import forms, plans
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_call import invoke_tool
from codex_local_mcp.operation_arguments import check
from codex_local_mcp.operation_contracts import DEFAULT_HINTS, OPERATIONS, effective_hints
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import arguments, dispatch, tool_failure, validate
from tests.test_service import ServiceHarness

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
    "plans": ("inspect", "list"), "status": (None,), "projects": ("list",), "worktrees": ("plan",),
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
    def assert_case(self, op, schema, validator, values, valid):
        if validator is not None:
            self.assertEqual(validator.is_valid(values), valid)
        if valid:
            validate(values, schema)
            decoded = arguments(op.name, values)
            self.assertEqual(arguments(op.name, decoded), decoded)
            check(op, decoded)
        else:
            with self.assertRaises(BridgeError):
                validate(values, schema)
            with self.assertRaises(BridgeError):
                check(op, arguments(op.name, values))

    def test_every_selector_every_revision_both_profiles(self):
        self.assertEqual(len(MCP_VERSIONS), 5)
        self.assertEqual({name for name, op in OPERATIONS.items() if op.field}, MIGRATION["selectors"].keys())
        for profile, revision, catalog in catalogs():
            archived = json.loads((ARCHIVE / f"tools-list-{profile}.json").read_bytes())["tools"]
            self.assertEqual([t["name"] for t in archived], list(catalog))
            count = 0
            for name, tool in catalog.items():
                op = OPERATIONS[name]
                schema = tool["inputSchema"]
                self.assertEqual(schema["type"], "object")
                self.assertIs(schema["additionalProperties"], False)
                self.assertNotIn("request_id", schema["properties"])
                validator = Draft202012Validator(schema) if Draft202012Validator else None
                if validator and revision == MCP_VERSIONS[0]:
                    validator.check_schema(schema)
                if op.field:
                    frozen = MIGRATION["selectors"][name]
                    self.assertEqual((op.field, list(op.choices), op.default),
                                     (frozen["field"], frozen["values"], frozen.get("default")))
                for selector, choice in op.choices.items():
                    count += 1
                    with self.subTest(profile=profile, revision=revision, tool=name, selector=selector):
                        self.assertEqual(op.select(choice.example), selector)
                        self.assert_case(op, schema, validator, choice.example, True)
                        if selector == op.default and selector is not None:
                            implicit = {k: v for k, v in choice.example.items() if k != op.field}
                            self.assert_case(op, schema, validator, implicit, True)
                            self.assertEqual(arguments(name, implicit), arguments(name, choice.example))
                        for field in choice.exactly:
                            alternative = {k: v for k, v in choice.example.items() if k not in choice.exactly}
                            alternative[field] = sample(field, op.properties[field])
                            self.assert_case(op, schema, validator, alternative, True)
                        for case, values in denied_cases(op, choice):
                            with self.subTest(variation=case):
                                self.assert_case(op, schema, validator, values, False)
            self.assertEqual(count, 71 if profile == "full" else 31)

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

    def check_variations(self, name, selector, accepted, rejected):
        op = OPERATIONS[name]
        for profile, revision, catalog in catalogs():
            if name not in catalog:
                self.assertNotIn(profile, op.profiles)
                continue
            schema = catalog[name]["inputSchema"]
            validator = Draft202012Validator(schema) if Draft202012Validator else None
            for valid, group in ((True, accepted), (False, rejected)):
                for i, changes in enumerate(group):
                    with self.subTest(profile=profile, revision=revision, name=name, selector=selector, valid=valid, case=i):
                        self.assert_case(op, schema, validator, {**op.choices[selector].example, **changes}, valid)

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
        self.check_variations("codex_plans", "submit", [{"spec": spec} for spec in accepted],
                              [{"spec": spec} for spec in invalid])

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


class BrokerMatrixTest(ServiceHarness):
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

    async def test_all_invalid_choices_fail_before_service_admission_or_native_work(self):
        changes = self.store.db.total_changes

        async def execute(name, values):
            return await dispatch(self.service, name, values)

        with (patch.object(self.service.backend, "call") as native,
              patch.object(self.service, "operation") as operation,
              patch.object(self.service, "respond") as respond,
              patch.object(self.service, "review_request") as review):
            for profile, revision, catalog in catalogs():
                for name in catalog:
                    for selector, choice in OPERATIONS[name].choices.items():
                        with self.subTest(profile=profile, revision=revision, name=name, selector=selector):
                            params = {"name": name, "arguments": choice.negative}
                            try:
                                reply = await invoke_tool(self.cfg, profile, revision, params, AsyncMock(), execute)
                            except BridgeError as exc:
                                self.assertLess(revision, "2025-11-25")
                                code = exc.code
                            else:
                                self.assertTrue(reply["isError"])
                                code = json.loads(reply["content"][0]["text"])["error"]["code"]
                            self.assertIn(code, {"invalid_arguments", "user_request_required", "stale_turn"})
            native.assert_not_called()
            operation.assert_not_called()
            review.assert_not_called()
            respond.assert_not_called()
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_each_positive_choice_routes_one_call_with_the_declared_identity(self):
        # Record the exact service method and receipt boundary separately
        # from live native cases, without requiring 510 new conversations.
        async def once(key, name, values, run, *, legacy_args):
            self.assertEqual(key, values["request_id"])
            return await run()

        for profile, revision, catalog in catalogs():
            for name in catalog:
                op = OPERATIONS[name]
                method = {"codex_list": "list_tasks", "codex_requests": "request_page"}.get(
                    name, name.removeprefix("codex_"))
                for selector, choice in op.choices.items():
                    with self.subTest(profile=profile, revision=revision, name=name, selector=selector):
                        service = Mock()
                        service.operation = AsyncMock(side_effect=once)
                        sync = method in ("get", "projects", "list_tasks", "request_page", "review_request")
                        control = Mock(return_value={}) if sync else AsyncMock(return_value={})
                        setattr(service, method, control)
                        service.public_request.return_value = {"id": "R1", "kind": "parent_question", "task_id": "T1"}
                        params = {"name": name, "arguments": choice.example}

                        async def execute(tool, args):
                            return await dispatch(service, tool, args)

                        reply = await invoke_tool(self.cfg, profile, revision, params, AsyncMock(), execute)
                        self.assertIs(reply["ok"], True)
                        self.assertEqual(service.operation.await_count, int(choice.keyed))
                        if choice.keyed:
                            self.assertEqual(reply["operation_id"], choice.example["operation_id"])
                            self.assertEqual(service.operation.call_args.args[1], name)
                        if op.identity == "pending_request_id":
                            self.assertEqual(reply["pending_request_id"], "R1")
                            self.assertNotIn("operation_id", reply)
                        if method == "review_request":
                            control.assert_called_once_with("R1")
                            service.respond.assert_not_called()
                            self.assertEqual("request" in reply, selector == "prompt")
                            continue
                        expected = arguments(name, choice.example)
                        if choice.keyed and method != "start":
                            key = expected.pop("request_id")
                            if method == "queue":
                                expected["operation_id"] = key
                        if method == "respond":
                            expected.update(human=False, review_source=None)
                        control.assert_called_once_with(**expected)
