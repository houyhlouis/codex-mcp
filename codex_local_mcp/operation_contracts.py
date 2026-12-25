"""The bridge's public operation families and their per-choice contracts.

Names here are also the stable names in operation fingerprints. A choice owns
its inputs, effects and identity independently of any siblings combined into
one MCP descriptor. No field description or annotation authorizes a write.
"""

import json
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass, field, replace

from . import decisions, forms, plans
from .resources import LIMITS
from .results import DETAIL_CHARS


def string(description="", **options):
    limits = {"minLength": 1, "maxLength": 100000}
    if options.get("enum") and all(isinstance(s, str) and 1 <= len(s) <= 100000 for s in options["enum"]):
        limits = {}
    return {"type": "string", **({"description": description} if description else {}), **limits, **options}


def integer(default=None, minimum=0, maximum=100):
    spec = {"type": "integer", "minimum": minimum, "maximum": maximum}
    if default is not None:
        spec["default"] = default
    return spec


def flag(default):
    return {"type": "boolean", "default": default}


def enum(*values, default=None):
    spec = {"enum": list(values)}
    if default is not None:
        spec["default"] = default
    return spec


def closed(properties, required=(), **constraints):
    return {"type": "object", "properties": properties, "additionalProperties": False,
            **({"required": list(required)} if required else {}), **constraints}


def exactly_one(fields):
    return {"oneOf": [{"required": [key]} for key in fields]}


# Lexical constraints are portable. The service additionally verifies native
# membership, path ownership and the resolved scope on the broker host.
TEXT = string()
PATH = {"type": "string", "maxLength": 100000, "pattern": r"^(/|[A-Za-z]:[\\/])"}
HASH = string(minLength=64, maxLength=64)
OFFSET = integer(0, maximum=1000000)
POSITION = integer(0, maximum=2**53-1)
PAGE = integer(50, 1, 200)
LARGE_PAGE = integer(100, 1, 200)
CURSOR = string(maxLength=2048)
INBOX = {"requests_cursor": TEXT, "requests_limit": PAGE}
PROJECT = {"workdir": PATH, "project_id": TEXT}
ATTACHMENTS = {key: {"type": "array", "items": TEXT, "maxItems": count}
               for key, count in (("images", 10), ("context_files", 20), ("skills", 10))}
TURN = {"model": TEXT, "effort": TEXT, "output_schema": {"type": "object"}}
ACCESS = enum("read", "write")
APPROVAL = enum("inherit", "ask", "approve_for_me")
COLLABORATION = enum("default", "plan")
BUDGET = closed({key: integer(None, 1, limit) for key, limit in LIMITS.items()})
KEY = "operation_id"
PENDING = "pending_request_id"

# '$' also matches before a trailing newline in several schema validators.
# The portable negative lookahead requires the actual end of the string.
END = r"(?![\s\S])"
NODE_ID = {"type": "string", "pattern": r"^[A-Za-z0-9._-]{1,32}" + END}
TARGET = closed({**PROJECT, "node": NODE_ID}, minProperties=1, maxProperties=1)
NODE = closed({
    "id": NODE_ID, "action": enum("start", "send", "review"), "target": TARGET,
    "prompt": {"type": "string", "maxLength": plans.PROMPT_BYTES},
    "after": {"type": "array", "items": NODE_ID}, "priority": integer(0, -10, 10),
    "on_failure": enum("stop", "continue", default="stop"), "handoff": flag(True),
}, ("id", "action", "target"), **{
    "if": {"properties": {"action": {"const": "start"}}},
    "then": {"required": ["prompt"], "properties": {"target": {"properties": {"node": False}}}},
    "else": {"required": ["after"], "properties": {"target": {"required": ["node"]}, "after": {"minItems": 1}},
             "anyOf": [{"required": ["prompt"]}, {"properties": {"action": {"const": "review"}}}]},
})
PLAN = closed({
    "version": {"const": 1}, "name": {"type": "string", "maxLength": 64},
    "max_parallel": integer(2, 1, 4),
    "nodes": {"type": "array", "items": NODE, "minItems": 1, "maxItems": plans.NODE_LIMIT},
    # Accepted on resubmission of a canonical plan. The graph owner verifies
    # that the supplied pairs actually match the computed dependency graph.
    "needs_resolution": {"type": "array", "items": {"type": "array", "items": NODE_ID, "minItems": 2, "maxItems": 2}},
}, ("version", "name", "nodes"))

# Guidance has exactly the same shape as the decision binder. It carries no
# authority. IDs from the bridge (evidence references) remain opaque.
GUIDANCE_ID = {"type": "string", "pattern": r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}" + END}
GUIDANCE = {**decisions.ENVELOPE, "properties": {
    **decisions.ENVELOPE["properties"], "id": GUIDANCE_ID, "version": {"const": 1},
    "options": {"type": "array", "maxItems": 16, "items": closed(
        {"id": GUIDANCE_ID, "label": decisions.LINES["items"]}, ("id", "label"))},
}}
# Select one response envelope without inspecting or guessing the live request.
# Dynamic question IDs, the requested form, grants and all authority checks
# still belong to the original request handlers.
ANSWER = {**decisions.ANSWER, "properties": {**decisions.ANSWER["properties"],
          "version": {"const": 1}, "id": GUIDANCE_ID, "option_id": GUIDANCE_ID}}
QUESTION_ANSWERS = {"type": "object", "minProperties": 1, "maxProperties": forms.MAX_FIELDS,
    "additionalProperties": closed({"answers": {"type": "array", "items": {"type": "string"},
        "minItems": 1, "maxItems": forms.MAX_CHOICES}}, ("answers",))}
# normalize_permissions also accepts the historical no-grant spellings.
GRANTS = {"anyOf": [enum(None, False, []), {"type": "object", "propertyNames": enum("network", "fileSystem")}]}
RESPONSE = {"type": "object", "properties": {
    "decision": {"anyOf": [enum("accept", "decline", "cancel"), ANSWER]},
    "text": {"type": "string", "pattern": r"\S"}},
    "anyOf": [
        {"required": ["text"], "propertyNames": enum("text", "decision"),
         "properties": {"decision": {"type": "object"}}},
        {"required": ["decision"], "maxProperties": 1, "properties": {"decision": {"type": "string"}}},
        {"properties": {"permissions": GRANTS, "scope": {"const": "turn"}}, "additionalProperties": False},
        {"required": ["answers"], "maxProperties": 1, "properties": {"answers": QUESTION_ANSWERS}},
        {"required": ["action", "content"], "maxProperties": 2,
         "properties": {"action": {"const": "accept"}, "content": {"type": "object"}}},
        {"required": ["action"], "additionalProperties": False,
         "properties": {"action": enum("decline", "cancel"), "content": True}},
    ]}


DEFAULT_HINTS = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}


def effective_hints(annotations):
    """Resolve MCP defaults. Destructive and idempotent hints apply only to writes."""
    return {**DEFAULT_HINTS, **(annotations or {})}


@dataclass(frozen=True)
class Choice:
    effect: str
    required: tuple[str, ...] = ()
    optional: tuple[str, ...] = ()
    keyed: bool = False
    confirmation: str | None = None
    exactly: tuple[str, ...] = ()
    change: bool = False  # At least one optional field must be present.
    limits: dict = field(default_factory=dict)
    missing_message: str | None = None
    example: dict = field(default_factory=dict)
    negative: dict = field(default_factory=dict)

    @property
    def fields(self):
        return set(self.required + self.optional + self.exactly)

    @property
    def passive(self):
        return self.effect == "read"


@dataclass(frozen=True)
class Operation:
    name: str
    profiles: tuple[str, ...]
    field: str | None
    default: str | bool | None
    properties: dict
    common: tuple[str, ...]
    choices: dict
    constraints: dict
    local: bool

    @property
    def identity(self):
        return KEY if KEY in self.properties else PENDING if PENDING in self.properties else None

    @property
    def defaults(self):
        return {k: v["default"] for k, v in self.properties.items() if "default" in v}

    def select(self, values):
        if self.field == "mode" and self.identity == PENDING and "mode" not in values:
            # Legacy offset zero is an explicit passive read.
            return "details" if "offset" in values else "prompt"
        return values.get(self.field, self.default)

    def allowed(self, choice):
        names = set(self.common) | choice.fields
        if self.field:
            names.add(self.field)
        if choice.keyed:
            names.add(KEY)
        return names

    def required(self, choice):
        return (*self.common, *choice.required, *((KEY,) if choice.keyed else ()))

    def annotations(self):
        effects = {choice.effect for choice in self.choices.values()}
        passive = effects == {"read"}
        # MCP defaults are destructive=true, idempotent=false, openWorld=true.
        # Exact-key replay is distinct from retrying a mutation with a new key.
        hints = {"readOnlyHint": passive}
        # Destructive/idempotent hints only apply to non-read-only tools.
        if not passive and effects <= {"read", "register", "create_and_register", "fork", "rename"}:
            hints["destructiveHint"] = False
        if self.local:
            hints["openWorldHint"] = False
        return None if effective_hints(hints) == DEFAULT_HINTS else hints

    def input_schema(self):
        """Factor common requirements out of the closed selector branches."""
        common = list(self.common)
        if self.field and self.default is None and self.identity != PENDING:
            common.append(self.field)
        if all(c.keyed for c in self.choices.values()):
            common.append(KEY)
        schema = closed(dict(self.properties), common, **self.constraints)
        groups = []
        for value, choice in self.choices.items():
            allowed = self.allowed(choice)
            restrictions = {k: False for k in self.properties if k not in allowed}
            restrictions.update(choice.limits)
            required = [k for k in self.required(choice) if k not in common]
            branch = {}
            # A non-default branch always has an explicit selector. If its
            # other allowed fields are all mandatory, a cardinality bound
            # excludes every irrelevant property in one step.
            if restrictions and not choice.optional and value != self.default:
                branch["maxProperties"] = len(allowed) - len(choice.exactly) + bool(choice.exactly)
            elif restrictions:
                branch["properties"] = restrictions
            if required:
                branch["required"] = required
            if choice.exactly:
                branch.update(exactly_one(choice.exactly))
            if choice.change:
                # All non-changing fields are required, including the selector.
                branch["minProperties"] = len(allowed - set(choice.optional)) + 1
            for selectors, other in groups:
                if branch == other:
                    selectors.append(value)
                    break
            else:
                groups.append(([value], branch))
        if len(groups) == 1:
            branch = groups[0][1]
            schema["properties"].update(branch.pop("properties", {}))
            if "required" in branch:
                schema.setdefault("required", []).extend(branch.pop("required"))
            schema.update(branch)
            return schema
        if self.default is not None:
            # Place the default first and group identical limit rules at
            # the end, so the common suffix needs only one restriction.
            groups.sort(key=lambda g: (self.default not in g[0],
                        len(self.choices[g[0][0]].limits.get("limit", {}))))
        schema.update(self._branches(groups))
        return schema

    def _restrict(self, branch):
        """Choose the smaller equivalent field list for the single-frame catalog."""
        excluded = branch.get("properties")
        if excluded and all(rule is False for rule in excluded.values()):
            allowed = [k for k in self.properties if k not in excluded]
            positive = {"propertyNames": enum(*allowed)}
            if len(json.dumps(positive, separators=(",", ":"))) < len(json.dumps(
                    {"properties": excluded}, separators=(",", ":"))):
                del branch["properties"]
                branch.update(positive)
        return branch

    def _branches(self, groups):
        """A missing selector follows the first branch (the default).

        Factor exclusions shared by every remaining branch, e.g. the inbox
        and workspace paging fields apply to snapshots alone. A final else
        suffices because the root already restricts the selector vocabulary.
        """
        if len(groups) == 1:
            return self._restrict(groups[0][1])
        result = {}
        # All mutating siblings in a subtree may need the same fields or
        # project selector. Hoist these assertions without changing order.
        rules = [branch for _, branch in groups]
        required = [k for k in rules[0].get("required", ()) if all(k in r.get("required", ()) for r in rules)]
        if required:
            result["required"] = required
            for rule in rules:
                rest = [k for k in rule.pop("required") if k not in required]
                if rest:
                    rule["required"] = rest
        for keyword in ("oneOf", "maxProperties"):
            if keyword in rules[0] and all(r.get(keyword) == rules[0][keyword] for r in rules):
                result[keyword] = rules[0][keyword]
                for rule in rules:
                    del rule[keyword]
        restricted = [b["properties"] for _, b in groups if "properties" in b]
        if len(restricted) > 1:
            shared = {k: v for k, v in restricted[0].items() if all(p.get(k) == v for p in restricted[1:])}
            for selectors, branch in groups:
                if "properties" not in branch:
                    allowed = self.allowed(self.choices[selectors[0]])
                    shared = {k: v for k, v in shared.items() if k not in allowed}
            if shared:
                result.update(self._restrict({"properties": shared}))
                for _, branch in groups:
                    if "properties" in branch:
                        for k in shared:
                            del branch["properties"][k]
                        if not branch["properties"]:
                            del branch["properties"]
        (selectors, first), *remaining = groups
        # A stricter variation of the first choice can share its exclusions
        # (both journal views exclude all outcome paging fields).
        base = first.get("properties")
        same_scope = "oneOf" in first and first["oneOf"] == groups[1][1].get("oneOf")
        if len(groups) > 2 and (same_scope or base and base.items() <= groups[1][1].get("properties", {}).items()):
            selectors = selectors + groups[1][0]
            first = self._branches(groups[:2])
            remaining = groups[2:]
        match = enum(*selectors) if len(selectors) > 1 else {"const": selectors[0]}
        result["if"] = {"properties": {self.field: match}}
        if first:
            result["then"] = self._restrict(first)
        rest = self._branches(remaining)
        if rest:
            result["else"] = rest
        return result


# Only repeated, owned fragments become local references. Descriptions at
# their use sites remain specific to the field. Keep the expanded shapes in
# the registry for broker checks and for clients of the Python API.
_SHARED = {"s": TEXT, "n": NODE_ID, "l": decisions.LINES, "i": decisions.IDENTIFIER,
           "d": GUIDANCE_ID, "w": PATH, "p": POSITION}


def compact_schema(op):
    schema = op.input_schema()
    counts = Counter()

    def count(value):
        if isinstance(value, dict):
            counts[id(value)] += 1
            for child in value.values():
                count(child)
        elif isinstance(value, list):
            for child in value:
                count(child)

    count(schema)
    definitions = {key: spec for key, spec in _SHARED.items()
                   if counts[id(spec)] >= (2 if key in ("p", "w", "d") else 3)}
    references = {id(spec): {"$ref": "#/$defs/" + key} for key, spec in definitions.items()}
    compact = deepcopy(schema, references)
    if definitions:
        compact["$defs"] = deepcopy(definitions)
    return compact


# A compact executable example and a rejected variation for each choice.
# The registry supplies common identities and distinct synthetic retry keys.
EXAMPLES = {
    "task_id": "T1", "thread_id": "H1", "prompt": "Inspect parser", "name": "parser",
    "expected_turn_id": "U1", "before_turn_id": "U1", "project_id": "P1", "path": "/project",
    "artifact_id": "A1", "plan_id": "a" * 64, "queued_id": "Q1", "ordered_ids": ["Q1"],
    "confirm_stopped": True, "confirm_history_only": True, "confirm_thread_id": "H1", "user_requested": True,
    "spec": {"version": 1, "name": "Inspect", "nodes": [
        {"id": "a", "action": "start", "target": {"project_id": "P1"}, "prompt": "Inspect parser"}]},
    "response": {"text": "Use SQLite."}, PENDING: "R1", "process_id": "B1",
    "branch": "main", "commit": "a" * 40, "instructions": "Inspect errors",
}


def _examples(op):
    choices = {}
    for selector, choice in op.choices.items():
        example = {op.field: selector} if op.field else {}
        example.update((k, EXAMPLES[k]) for k in op.required(choice) if k != KEY)
        if choice.keyed:
            example[KEY] = f"{op.name[6:]}-{selector}" if selector else op.name[6:]
        if choice.exactly:
            example["project_id"] = EXAMPLES["project_id"]
        example.update(choice.example)
        negative = dict(example)
        if choice.negative:
            negative.update(choice.negative)
        elif choice.confirmation:
            negative[choice.confirmation] = False
        elif choice.exactly:
            del negative["project_id"]
        elif choice.required or op.common:
            del negative[(choice.required or op.common)[0]]
        else:
            negative[KEY] = "unused"
        choices[selector] = replace(choice, example=example, negative=negative)
    return replace(op, choices=choices)


def operation(name, fields, *, core=False, local=False, common=(), selector=None, default=None,
              choices=None, effect="read", keyed=False, confirmation=None, constraints=None,
              example=None, negative=None):
    fields = dict(fields)
    if choices is None:
        optional = tuple(k for k in fields if k not in common)
        choices = {None: Choice(effect, optional=optional, keyed=keyed, confirmation=confirmation,
                                example=example or {}, negative=negative or {})}
    if selector:
        fields[selector] = flag(default) if type(default) is bool else enum(*choices, default=default)
    if any(c.keyed for c in choices.values()):
        fields[KEY] = string(maxLength=200)
    return _examples(Operation("codex_" + name, ("full", "core") if core else ("full",), selector,
                               default, fields, common, choices, constraints or {}, local))


def task(name, fields=None, **options):
    return operation(name, {"task_id": TEXT, **(fields or {})}, common=("task_id", *options.pop("required", ())), **options)


def mutation(name, fields=None, **options):
    return task(name, fields, keyed=True, **options)


def page_conflict(cursor, offset):
    return {"if": {"required": [cursor]}, "then": {"properties": {offset: {"const": 0}}}}


SCOPE = tuple(PROJECT)
STATUS_FIELDS = {**INBOX, "subagents_offset": OFFSET, "subagents_limit": PAGE, "claims_offset": OFFSET, "claims_limit": LARGE_PAGE}
JOURNAL = ("task_id", "limit", "wait_seconds", "include_descendants", *INBOX)
SETTINGS = ("model", "effort", "approval_mode", "service_tier")
RECORDS = {"limit": {"maximum": 200, "default": 50}}


OPERATIONS = {op.name: op for op in (
    operation("plans", {"spec": PLAN, "plan_id": HASH, "offset": OFFSET, "limit": integer(20, 1, 100)},
        selector="action", choices={
            "submit": Choice("schedule", ("spec",), keyed=True),
            "inspect": Choice("read", ("plan_id",)),
            "list": Choice("read", optional=("offset", "limit")),
            "cancel": Choice("interrupt", ("plan_id",), keyed=True),
        }),
    operation("status", INBOX, core=True, negative={"requests_limit": 0}),
    operation("projects", {"path": PATH, "offset": OFFSET, "limit": LARGE_PAGE},
        core=True, selector="action", default="list", choices={
            "list": Choice("read", optional=("offset", "limit"), negative={"path": "/unused"}),
            "select": Choice("register", ("path",)),
            "create": Choice("create_and_register", ("path",)),
        }),
    operation("worktrees", {"repo": PATH, "project_id": TEXT, "name": {"type": "string",
            "pattern": r"^(?!.*\.\.)(?!.*\.(lock)?$)[A-Za-z0-9_][A-Za-z0-9._-]{0,63}" + END},
            "base": string(default="HEAD", maxLength=1024), "plan_id": HASH, "path": PATH, "task_id": TEXT,
            "keep_branch": flag(False), "offset": OFFSET, "limit": PAGE},
        selector="action", choices={
            "plan": Choice("read", ("name",), ("base",), exactly=("repo", "project_id")),
            "create": Choice("checkout", ("name", "plan_id"), ("base",), keyed=True, exactly=("repo", "project_id")),
            "inspect": Choice("reconcile", optional=("offset", "limit"), exactly=("project_id", "path")),
            "handoff": Choice("capture", ("task_id",)),
            "cleanup": Choice("remove_checkout", ("project_id",), ("keep_branch",), keyed=True),
        }),
    operation("models", {"cursor": TEXT, "limit": LARGE_PAGE}, core=True, negative={"limit": 201}),
    operation("start", {**PROJECT, "prompt": TEXT, **TURN, "access": {**ACCESS, "default": "write"},
        "approval_mode": {**APPROVAL, "default": "inherit"}, "collaboration_mode": {**COLLABORATION, "default": "default"},
        "service_tier": TEXT, "name": string(maxLength=200), **ATTACHMENTS}, common=("prompt",), core=True,
        choices={None: Choice("start_turn", optional=(*TURN, "access", "approval_mode", "collaboration_mode",
                                "service_tier", "name", *ATTACHMENTS), keyed=True, exactly=SCOPE)}),
    operation("list", {"offset": OFFSET, "cursor": CURSOR, "limit": PAGE}, core=True, local=True,
        selector="view", default="default", constraints=page_conflict("cursor", "offset"),
        choices={v: Choice("read", optional=("cursor", "offset", "limit"), negative={"cursor": "C", "offset": 1})
                 for v in ("default", "compact")}),
    task("get", {**STATUS_FIELDS, "turn_id": TEXT, "artifact_id": TEXT, "result_id": TEXT, "offset": POSITION,
                 "limit": integer(None, 1, 262144)}, core=True, selector="view", default="default", choices={
        "default": Choice("read", optional=tuple(STATUS_FIELDS), negative={"limit": 1}),
        "compact": Choice("read", optional=tuple(STATUS_FIELDS), negative={"turn_id": "U1"}),
        "result": Choice("check_budget", optional=("turn_id", "result_id", "offset", "limit"),
                         limits=RECORDS, negative={"limit": 201}),
        "artifact": Choice("read", ("artifact_id",), ("offset", "limit"), limits={"limit": {"default": 65536}}),
        "reconciliation": Choice("read", negative={"offset": 1}),
        "permissions": Choice("read", optional=("offset", "limit"), limits=RECORDS, negative={"limit": 201}),
    }),
    operation("events", {"task_id": TEXT, "after": POSITION, "limit": LARGE_PAGE,
        "wait_seconds": integer(0, maximum=25), "include_descendants": flag(True), **INBOX,
        "event_offset": POSITION, "event_seq": POSITION,
        "task_ids": {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 50},
        "cursors": {"type": "object", "additionalProperties": CURSOR}, "tasks_cursor": CURSOR,
        "tasks_offset": OFFSET}, core=True, local=True, selector="view", default="default",
        choices={
            "default": Choice("read", optional=(*JOURNAL, "after", "event_offset", "event_seq"),
                              example={"after": 40, "wait_seconds": 25}, negative={"task_ids": ["T1"]}),
            "compact": Choice("read", optional=(*JOURNAL, "after"), negative={"event_seq": 1}),
            "outcome": Choice("read", optional=(*JOURNAL, "task_ids", "cursors", "tasks_offset", "tasks_cursor"),
                              example={"task_ids": ["T1"]}, negative={"task_id": "T1"}),
        }, constraints={"not": {"required": ["event_offset"], "properties": {
            "event_offset": {"minimum": 1}, "event_seq": {"const": 0}}}, "anyOf": [
            {"properties": {"task_id": False, "task_ids": False, "tasks_cursor": False}},
            {**exactly_one(("task_id", "task_ids", "tasks_cursor")), "properties": {"tasks_offset": {"const": 0}}},
        ]}),
    task("send", {"prompt": TEXT, "expected_turn_id": TEXT, **TURN, **ATTACHMENTS},
        core=True, required=("prompt",), selector="mode", default="follow_up", choices={
            "follow_up": Choice("start_turn", optional=(*TURN, *ATTACHMENTS), keyed=True, negative={"expected_turn_id": "U1"}),
            "steer": Choice("steer", ("expected_turn_id",), tuple(ATTACHMENTS), keyed=True,
                            missing_message="Steering requires the current active expected_turn_id"),
        }),
    mutation("resume", core=True, effect="resume"),
    mutation("interrupt", {"expected_turn_id": TEXT}, core=True, required=("expected_turn_id",), effect="interrupt"),
    task("history", {"cursor": TEXT, "limit": PAGE, "turn_id": TEXT}, core=True,
        selector="kind", default="turns", choices={
            "turns": Choice("read", optional=("cursor", "limit"), negative={"turn_id": "U1"}),
            "items": Choice("read", optional=("cursor", "limit", "turn_id"), example={"turn_id": "U1"}),
        }),
    operation("requests", {"task_id": TEXT, "cursor": TEXT, "limit": PAGE}, core=True, local=True, negative={"limit": 0}),
    operation("respond", {PENDING: TEXT, "proposal_hash": string(maxLength=64), "response": RESPONSE},
              core=True, common=(PENDING, "response"), effect="deliver"),
    operation("review_request", {PENDING: TEXT, "offset": integer(None, maximum=2**53-1),
                                 "limit": integer(DETAIL_CHARS, 1, 262144)},
        core=True, common=(PENDING,), selector="mode", choices={
            "details": Choice("read", optional=("offset", "limit"), negative={"offset": -1}),
            "prompt": Choice("prompt", optional=("limit",), negative={"offset": 0}),
        }),
    task("capabilities"),
    task("settings", {"expected_turn_id": TEXT, "model": TEXT, "effort": TEXT,
            "approval_mode": enum("ask", "approve_for_me"), "collaboration_mode": COLLABORATION, "service_tier": TEXT,
            "access": ACCESS, "budget": BUDGET}, selector="scope", default="get", choices={
        "get": Choice("read", negative={"model": "small"}),
        "next": Choice("configure", optional=(*SETTINGS, "access", "collaboration_mode", "budget"),
                       keyed=True, change=True, example={"access": "read"}, negative={"expected_turn_id": "U1"}),
        "current": Choice("configure", ("expected_turn_id",), SETTINGS, keyed=True, change=True,
                          example={"model": "small"}, negative={"access": "read"}),
    }),
    task("subagents", {"cursor": TEXT, "limit": PAGE, "archived": flag(False), "offset": OFFSET},
        core=True, selector="refresh", default=True, constraints=page_conflict("cursor", "offset"),
        choices={v: Choice(effect, optional=("cursor", "limit", "archived", "offset"),
                           negative={"cursor": "C", "offset": 1}) for v, effect in ((True, "adopt_resume"), (False, "read"))}),
    mutation("delegate", {"prompt": TEXT, "expected_turn_id": TEXT, "contract": GUIDANCE},
             core=True, required=("prompt",), effect="delegate"),
    mutation("fork", {"name": string(maxLength=200), "last_turn_id": TEXT}, effect="fork"),
    mutation("rename", {"name": string(maxLength=200)}, required=("name",), effect="rename"),
    task("archive", selector="action", default="archive", choices={
        "archive": Choice("archive", keyed=True), "unarchive": Choice("restore", keyed=True)}),
    mutation("delete", {"confirm_thread_id": TEXT}, required=("confirm_thread_id",),
             effect="delete", confirmation="confirm_thread_id"),
    mutation("compact", effect="compact"),
    mutation("revert", {"before_turn_id": TEXT, "confirm_history_only": {"const": True}},
             required=("before_turn_id", "confirm_history_only"), effect="revert", confirmation="confirm_history_only"),
    task("queue", {"prompt": TEXT, "queued_id": TEXT, "ordered_ids": {"type": "array", "items": TEXT,
        "minItems": 1, "maxItems": 100, "uniqueItems": True}, "cursor": TEXT, "limit": PAGE, **ATTACHMENTS},
        selector="action", default="list", choices={
            "list": Choice("observe_queue", optional=("cursor", "limit"), negative={"prompt": "Unused"}),
            "add": Choice("enqueue", ("prompt",), tuple(ATTACHMENTS), keyed=True),
            "update": Choice("replace", ("prompt", "queued_id"), tuple(ATTACHMENTS), keyed=True),
            "delete": Choice("dequeue", ("queued_id",), keyed=True),
            "reorder": Choice("reorder", ("ordered_ids",), keyed=True, negative={"ordered_ids": []}),
            "start": Choice("start_turn", optional=("queued_id",), keyed=True, negative={"prompt": "Unused"}),
        }),
    task("review", {"branch": TEXT, "commit": TEXT, "instructions": TEXT}, selector="target", default="uncommittedChanges",
        choices={
            "uncommittedChanges": Choice("start_turn", keyed=True, negative={"commit": "a" * 40}),
            "baseBranch": Choice("start_turn", ("branch",), keyed=True, missing_message="Base branch is required"),
            "commit": Choice("start_turn", ("commit",), keyed=True, missing_message="Commit is required"),
            "custom": Choice("start_turn", ("instructions",), keyed=True, missing_message="Review instructions are required"),
        }),
    task("terminals", {"process_id": TEXT, "cursor": TEXT, "limit": PAGE},
        selector="action", default="list", choices={
            "list": Choice("observe_processes", optional=("cursor", "limit"), negative={"process_id": "B1"}),
            "terminate": Choice("terminate", ("process_id",), keyed=True),
            "clean": Choice("terminate_all", keyed=True, negative={"process_id": "B1"}),
        }),
    task("goal", {"objective": TEXT, "status": enum("active", "paused", "blocked", "complete"),
                  "token_budget": integer(None, 1, 10000000), "user_requested": {"const": True}},
        selector="action", default="get", choices={
            "get": Choice("observe_goal", negative={"objective": "Unused"}),
            "set": Choice("activate", ("user_requested",), ("objective", "status", "token_budget"),
                          keyed=True, confirmation="user_requested", change=True, example={"objective": "Inspect parser"}),
            "clear": Choice("clear", ("user_requested",), keyed=True, confirmation="user_requested"),
        }),
    task("skills", {"force_reload": flag(False)}),
    task("diff", core=True, local=True),
    operation("usage", {}),
    operation("sessions", {**PROJECT, "thread_id": TEXT, "access": ACCESS, "approval_mode": APPROVAL,
            "cursor": TEXT, "limit": PAGE, "archived": flag(False), "confirm_stopped": {"const": True}},
        selector="action", default="list", constraints=exactly_one(SCOPE), choices={
            "list": Choice("read", optional=(*SCOPE, "cursor", "limit", "archived"),
                           example={"project_id": "P1"}, negative={"thread_id": "H1"}),
            "import": Choice("import", ("thread_id", "confirm_stopped"), (*SCOPE, "access", "approval_mode", "archived"),
                             keyed=True, confirmation="confirm_stopped", example={"project_id": "P1"}),
        }),
)}
