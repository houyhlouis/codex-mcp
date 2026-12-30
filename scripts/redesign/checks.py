"""Cross-check diagnostics against independent cases, Draft 2020-12 and broker normalization."""

from collections import Counter
from functools import lru_cache

from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.operation_arguments import check
from codex_local_mcp.operation_contracts import EXAMPLES, OPERATIONS
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate

from scripts.quality.scores import canonical, digest, parse, read
from scripts.routing.v4 import gold, mapping
from scripts.routing.v4.catalog import require
from .surface import EXAMPLE, LINK


def repair(directory, profile):
    """Require the exact derived D bytes as well as their match to the running frontend."""
    from scripts.quality.treatments import check_experiment

    name = "repaired-" + profile
    folder = directory / name
    source = read(folder / "manifest.json")
    tools = check_experiment(name, source, source)
    instructions = (folder / "instructions.txt").read_bytes()
    require((folder / "tools-list.json").read_bytes() == canonical({"tools": tools})
            and digest(instructions) == source["instructions_sha256"], "Changed repair bundle")
    return tools, instructions.decode(), source


@lru_cache(maxsize=256)
def _validator(raw):
    from jsonschema import Draft202012Validator

    schema = parse(raw)
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def checked(value, validator, valid=True):
    try:
        validate(value, validator.schema)
        owned = True
    except BridgeError:
        owned = False
    require(validator.is_valid(value) == owned == valid, f"Expected valid={valid} in both validators")


def validators(tools, kind):
    return {t["name"]: _validator(canonical(t[kind + "Schema"])) for t in tools}


def _defaults(schema):
    from tests.test_catalog_delivery import field_schema

    return {k: v["default"] for k in schema["properties"] if "default" in (v := field_schema(schema, k))}


def _normalized(profile, call):
    name, args = frontend_call(call["tool"], call["arguments"], profile)
    check(OPERATIONS[name], args)
    return canonical([name, args])


def _example(key, field):
    if "default" in field:
        return field["default"]
    if "enum" in field:
        return field["enum"][0]
    examples = {"contract": {"version": 1, "id": "d"}, "workdir": "/fixture", "repo": "/fixture",
                "task_ids": ["T1"], "budget": {}, "cursors": {"T1": "token"}}
    fallback = {"array": ["x"], "integer": 1, "object": {}, "boolean": True}
    return EXAMPLES.get(key, examples.get(key, fallback.get(field.get("type"), "X")))


def validate_contract(design, profile, tools, instructions):
    inputs = validators(tools, "input")
    validators(tools, "output")
    counts = Counter()
    names = set(LINK.findall(canonical(tools).decode() + "\n" + instructions))
    require(len(inputs) == len(tools) and not names - inputs.keys() - {"codex_version"}, "Duplicate or dangling name")
    require(all(v.schema["additionalProperties"] is False and all(p["description"].strip()
                for p in v.schema["properties"].values()) for v in inputs.values()), "Open or undocumented input")
    defaults = {name: _defaults(v.schema) for name, v in inputs.items()}
    seen = set()

    def positive(call, source):
        name, args = call["tool"], call["arguments"]
        expected = _normalized(profile, source)
        for values in (args, {**defaults[name], **args}):
            checked(values, inputs[name])
            actual = design.project({"tool": name, "arguments": values})
            require(expected == _normalized(profile, actual), f"Projection or prefill changed operation for {call}")
            if design.label == "candidate":
                require(actual == mapping.project({"tool": name, "arguments": values}), "v4 projection mismatch")
        seen.add(name)

    def negative(call, label):
        checked(call["arguments"], inputs[call["tool"]], False)
        counts[label] += 1

    for old, op in ToolProfile(profile).operations.items():
        if profile not in op.profiles:
            continue
        for choice in op.choices.values():
            source = {"tool": old, "arguments": choice.example}
            call = design.propose(source)
            if design.label == "candidate":
                require(call == mapping.propose(source), "v4 selector mismatch")
            positive(call, source)
            counts["choices"] += 1
            if old == "codex_status" and "inbox" in design:
                bad = {**call, "arguments": choice.negative}
            else:
                bad = design.propose({**source, "arguments": choice.negative})
            negative(bad, "rejected_negative_choices")
            args = call["arguments"]
            negative({**call, "arguments": {**args, "unsupported_argument": True}}, "rejected_unknown_fields")
            for key in op.properties.keys() - op.allowed(choice):
                # Include the old siblings even when they moved to another tool.
                sample = _example(key, op.properties[key])
                negative({**call, "arguments": {**args, key: sample}}, "rejected_sibling_fields")
            required = set(inputs[call["tool"]].schema.get("required", ())) | set(op.required(choice))
            for key in required | (set(choice.exactly) & args.keys()):
                negative({**call, "arguments": {k: v for k, v in args.items() if k != key}}, "rejected_missing")
            if choice.change:
                unchanged = {k: v for k, v in args.items() if k not in choice.optional}
                negative({**call, "arguments": unchanged}, "rejected_no_change")
            for key in {"action", "view", "detail", "mode", "scope", "kind", "source", "refresh", "target"} & args.keys():
                negative({**call, "arguments": {**args, key: "unsupported"}}, "rejected_invalid_selectors")
            for key, value in defaults[call["tool"]].items():
                if key in args and args[key] == value:
                    positive({**call, "arguments": {k: v for k, v in args.items() if k != key}}, source)
                    counts["omitted_defaults"] += 1
    for name, text in EXAMPLE.findall(instructions):
        example = {"tool": name, "arguments": parse(text)}
        positive(example, design.project(example))
        counts["instruction_examples"] += 1
    for cid in gold.PILOT:
        route = gold.route(cid, "v05-" + profile)
        if route["kind"] != "execute":
            continue
        if "inbox" in design and gold.CASES[cid]["rule"] == "health_inbox":
            # Health no longer accepts pagination. The actual two-step
            # route and terminal pending ID are checked in v4 proof.py.
            route = {"tool": "codex_status", "arguments": {}}
        positive(design.propose(route), route)
        counts["direct_development_examples"] += 1
    require(seen == inputs.keys(), "Uncovered descriptor")
    require(counts["choices"] == (71 if profile == "full" else 33), "Missing historical choices")
    return dict(counts)
