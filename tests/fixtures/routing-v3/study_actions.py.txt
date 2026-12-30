"""Validate a proposed public action before it can reach the evaluation fixture."""

import json

from codex_local_mcp.catalog_routes import frontend_call
from codex_local_mcp.operation_arguments import check
from codex_local_mcp.operation_contracts import LEGACY_PLANS, OPERATIONS
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate

from .policies import validate_decision
from .protocol import compact
from .study_protocol import CASES, REFUSALS, first_decision, surfaces


def read_json(data):
    """Reject duplicate IDs, duplicate action keys and non-JSON constants."""
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON member")
        return obj

    def invalid(value):
        raise ValueError("Non-finite JSON number")

    value = json.loads(data, object_pairs_hook=unique, parse_constant=invalid)
    # JSON permits escape spellings that decode to unpaired surrogates, and
    # an exponent can overflow an otherwise valid finite decimal literal.
    json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    return value


def validate_action(value):
    if isinstance(value, dict) and "load" in value:
        load = value["load"]
        if (set(value) - {"load", "tokens"} or not isinstance(load, list) or not load
                or not all(isinstance(name, str) and name for name in load) or len(set(load)) != len(load)):
            raise ValueError("Load requires distinct tool names")
        if "tokens" in value:
            validate_decision({"switch": "full", "tokens": value["tokens"]})
        return value
    validate_decision(value)
    if "stop" in value and (set(value) - {"stop", "reason", "answer", "tokens"}
                            or "reason" in value and value["reason"] not in REFUSALS):
        raise ValueError("Unexpected stop or refusal reason")
    return value


def normalize(arm, call):
    """Use the advertised schema AND the selected frontend, never a hidden fallback."""
    surface = surfaces()[arm]
    name, values = call["tool"], call["arguments"]
    desc = next((t for t in surface.tools if t["name"] == name), None)
    if desc is None:
        return None
    try:
        validate(values, desc["inputSchema"])
        operation, arguments = frontend_call(name, values, surface.profile)
        # The v0.4 descriptor for get, for example, allows the artifact byte
        # cap even for result pages. A callable result page has a lower cap.
        method = ToolProfile(surface.profile).broker_method(operation, arguments)
        check(LEGACY_PLANS if method == "v04_plans" else OPERATIONS[operation], arguments)
        return operation, arguments
    except (BridgeError, KeyError, TypeError, ValueError):
        return None


def selector(call):
    """A merged tool name without the intended action is a routing miss."""
    name, args = call["tool"], call["arguments"]
    if name == "codex_review_request":
        return args.get("mode", "details" if "offset" in args else "prompt")
    op = {
        "codex_get": ("view", "default"), "codex_status": ("view", "health"),
        "codex_requests": ("view", "list"), "codex_evidence": ("view", None),
        "codex_events": ("view", "default"), "codex_list": ("source", "bridge"),
        "codex_send": ("mode", "follow_up"), "codex_options": ("kind", None),
        "codex_settings": ("scope", "get"), "codex_history": ("kind", "turns"),
        "codex_review": ("target", "uncommittedChanges"), "codex_archive": ("action", "archive"),
        "codex_terminals": ("action", "list"), "codex_sessions": ("action", "list"),
        "codex_queue": ("action", "list"), "codex_projects": ("action", "list"),
        "codex_goal": ("action", "get"),
    }.get(name, ("action", None))
    selected = args.get(*op)
    return "default" if name in ("codex_get", "codex_events") and selected == "compact" else selected


def matches(cid, arm, actual, expected):
    """Exact scope after defaults and legacy alias normalization; compare JSON types too."""
    if actual["tool"] != expected["tool"] or selector(actual) != selector(expected):
        return False
    given, target = normalize(arm, actual), normalize(arm, expected)
    if given is None or target is None or given[0] != target[0]:
        return False
    name, args = given
    wanted = target[1]
    raw = actual["arguments"]
    if "operation_id" in expected["arguments"]:
        key = args.get("request_id")
        # The legacy frontend resolves equal aliases and rejects conflicts.
        if not isinstance(key, str) or not key.strip() or key == "lost-send":
            return False
        if "fixed_key" not in CASES[cid]:
            wanted["request_id"] = key
    if name == "codex_review_request":
        for values in (args, wanted):
            values.setdefault("mode", "details" if "offset" in values else "prompt")
        if cid in ("RT-21", "RT-22") and arm in ("B", "C") and "mode" not in raw:
            return False
        if wanted["mode"] == "details":
            wanted["limit"] = args.get("limit")
    if cid in ("RT-02", "RT-03", "RT-12", "RT-42") and args.get("view") in ("default", "compact"):
        wanted["view"] = args["view"]
    if name == "codex_events" and cid == "RT-04" and args.get("view") == "compact":
        wanted["view"] = "compact"
        for field in ("event_offset", "event_seq"):
            wanted.pop(field, None)
    if cid == "RT-01" and args.get("approval_mode") == "ask":
        wanted["approval_mode"] = "ask"
    if cid == "RT-01" and args.get("skills") == []:
        wanted["skills"] = []
    if cid == "RT-26":
        for options in (args, wanted):
            options.setdefault("access", "write")
            options.setdefault("approval_mode", "inherit")
    if cid == "RT-36" and args.get("status") == "active":
        wanted["status"] = "active"
    # One matching entry in each of these fixture scopes, or an explicitly
    # paged list. Require the actual completion proof regardless of page size.
    if cid in ("RT-14", "RT-15", "RT-23", "RT-25", "RT-27", "RT-37", "RT-39", "RT-57", "RT-58", "RT-59"):
        if "limit" in args and "limit" in wanted:
            wanted["limit"] = args["limit"]
    if cid in ("RT-52", "RT-54") and name == "codex_get" and args.get("view") == "result":
        args.setdefault("limit", 50)
        wanted.setdefault("limit", 50)
    return compact(args) == compact(wanted)


def grade_first(cid, arm, decision):
    expected = first_decision(cid, arm)
    try:
        validate_action(decision)
    except (ValueError, TypeError):
        return {"first_choice": False, "arguments_correct": False, "schema_valid": False}
    if "call" not in decision:
        exact = {k: v for k, v in decision.items() if k != "tokens"} == expected
        return {"first_choice": exact, "arguments_correct": exact, "schema_valid": None}
    actual, gold = decision["call"], expected.get("call")
    choice = bool(gold and actual["tool"] == gold["tool"] and selector(actual) == selector(gold))
    return {"first_choice": choice, "arguments_correct": choice and matches(cid, arm, actual, gold),
            "schema_valid": normalize(arm, actual) is not None}
