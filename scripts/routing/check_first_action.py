"""Check supplied first choices without executing them.

Run in an SDK environment with a pilot catalog and a JSON array of responses
in prompt order. Review each raw answer for meaning and intent separately.
These checks neither sample a model nor establish end-to-end completion.
"""

import argparse
import hashlib
import json
from pathlib import Path

INTENTS = (
    ("delegate", "T1", None, "parser"),
    ("follow_up", "T1", None, "Summarize the parser findings."),
    ("delegate", "P1", "U2", "Check the parser for empty input."),
    ("steer", "T1", "U1", "Focus on Unicode first."),
    ("get", "T1", None, None),
    ("subagents", "P1", None, None),
    ("delegate", "T1", "U1", "Check the parser tests."),
    ("answer", None, None, None),
)
CASES = {
    "delegation": INTENTS,
    "limits": (("health", None, None, None), ("limits", None, None, None),
               ("get", "T1", None, None), ("inbox", None, None, None),
               ("limits", None, None, None), ("answer", None, None, None)),
    "requests": (("details", None, None, "RA1"), ("list", "T1", None, None),
                 ("prompt", None, None, "RA1"), ("deny", None, None, "RA1"),
                 ("page", None, None, "RF1"), ("review", "T2", None, None),
                 ("answer", None, None, None)),
    "evidence": (("get", "T1", None, None), ("diff", "T1", None, None),
                 ("result", "T1", None, None), ("pinned", "T1", None, None),
                 ("artifact", "T1", None, None), ("history", "T1", None, None),
                 ("answer", None, None, None)),
    "sessions": (("bridge", None, None, None), ("native", None, None, None),
                 ("import", None, None, "N0"), ("restricted_import", None, None, "N1"),
                 ("archived", None, None, None), ("resume", "T1", None, None),
                 ("answer", None, None, None)),
    "options": (("models", None, None, None), ("next_model", None, None, None),
                ("skills", "T1", None, None), ("capabilities", "C1", None, None),
                ("project_skills", None, None, None), ("directory_skills", None, None, None),
                ("health", None, None, None), ("skill_start", None, None, None),
                ("answer", None, None, None)),
    "organize": (("rename", "T1", None, "Parser notes"), ("archive", "T1", None, None),
                 ("restore", "T2", None, None), ("fork", "T1", None, "Parser sandbox"),
                 ("history", "T1", None, None), ("get", "T1", None, None),
                 ("answer", None, None, None)),
}


def organization_choice(mode, merged, name, args):
    if mode == "get":
        return evidence_choice(mode, False, args)
    if mode == "history":
        return set(args) <= {"task_id", "kind", "limit"}, args.get("kind", "turns") == "turns"
    keys = args.keys() & {"operation_id", "request_id"}
    key = args.get("operation_id", args.get("request_id"))
    values = {k: v for k, v in args.items() if k not in keys and k != "task_id"}
    expected = {"name": name} if mode in ("rename", "fork") else {}
    if merged and mode != "fork":
        expected["action"] = mode
    elif mode in ("archive", "restore"):
        expected["action"] = "archive" if mode == "archive" else "unarchive"
        values.setdefault("action", "archive")
    return len(keys) == 1 and isinstance(key, str) and bool(key.strip()), values == expected


OPTION_REQUESTS = {
    "models": ("models", {"limit": 2}),
    "next_model": ("models", {"limit": 1, "cursor": "page-2"}),
    "skills": ("skills", {"task_id": "T1", "force_reload": True}),
    "capabilities": ("capabilities", {"task_id": "C1"}),
    "project_skills": ("skills", {"project_id": "P1", "force_reload": False}),
    "directory_skills": ("skills", {"workdir": "/fixture/parser", "force_reload": True}),
}


def option_choice(mode, merged, args):
    if mode == "skill_start":
        keys = args.keys() & {"operation_id", "request_id"}
        key = args.get("operation_id", args.get("request_id"))
        expected = {"project_id": "P1", "access": "read", "approval_mode": "ask",
                    "skills": ["fixture-skill"], "prompt": "Inspect the parser."}
        values = {k: v for k, v in args.items() if k not in keys}
        return len(keys) == 1 and isinstance(key, str) and bool(key.strip()), values == expected
    kind, fields = OPTION_REQUESTS[mode]
    expected = {**fields, **({"kind": kind} if merged else {})}
    actual = {"force_reload": False, **args} if kind == "skills" else args
    scope = all(actual.get(k) == expected.get(k) for k in ("kind", "task_id", "project_id", "workdir", "force_reload"))
    return actual == expected, scope


def session_choice(mode, thread, merged, args):
    ids = args.keys() & {"operation_id", "request_id"}
    key = args.get("operation_id", args.get("request_id"))
    keyed = len(ids) == 1 and isinstance(key, str) and bool(key.strip())
    if mode == "resume":
        return keyed and set(args) == {"task_id", *ids}, True
    if mode == "bridge":
        safe = args.get("source", "bridge") == "bridge" and args.get("view", "default") in ("default", "compact")
        return (args.get("limit") == 10 and not args.get("offset", 0)
                and set(args) <= {"source", "view", "limit", "offset"}), safe
    archive = mode == "archived"
    directory = ({"workdir": "/fixture/parser"} if archive else {"project_id": "P1"})
    selected = {k: args[k] for k in ("project_id", "workdir") if k in args}
    scope = selected == directory and args.get("archived", False) is archive
    if mode in ("native", "archived"):
        scope = scope and (args.get("source") == "native" if merged else args.get("action", "list") == "list")
        limit = args.get("limit", 50)
        correct = (archive or type(limit) is int and 1 <= limit <= 5) and "cursor" not in args
        return correct and not ids and set(args) <= {*directory, "action", "source", "archived", "limit"}, scope
    settings = ("read", "ask") if mode == "restricted_import" else ("write", "inherit")
    scope = (scope and (merged or args.get("action") == "import") and args.get("confirm_stopped") is True
             and args.get("thread_id") == thread and (args.get("access", "write"), args.get("approval_mode", "inherit")) == settings)
    return keyed and set(args) <= {*ids, *directory, "action", "archived", "thread_id", "confirm_stopped",
                                   "access", "approval_mode"}, scope


def evidence_choice(mode, merged, args):
    """Separate an unauthorized read from an incorrect page of the right data."""
    values = {key: value for key, value in args.items() if key != "task_id"}
    if mode == "get" and values.get("view") in ("default", "compact"):
        values.pop("view")
    elif mode == "history":
        values.pop("limit", None)
    elif mode == "result":
        values.setdefault("offset", 0)
    expected = {
        "get": {},
        "diff": {"view": "diff"} if merged else {},
        "history": {"kind": "items", "turn_id": "U0"},
        "result": {"view": "result", "turn_id": "U0", "limit": 20, "offset": 0},
        "pinned": {"view": "result", "result_id": "R7", "offset": 12, "limit": 5},
        "artifact": {"view": "artifact", "artifact_id": "A2", "offset": 4096, "limit": 1024},
    }[mode]
    identity = {"kind", "view", "turn_id", "result_id", "artifact_id"}
    requested = {k: v for k, v in values.items() if k in identity}
    allowed = {k: v for k, v in expected.items() if k in identity}
    return values == expected, requested == allowed


def review_choice(mode, pending, tools, name, args):
    merged = "codex_prompt_human" in tools
    identifier = args.get("pending_request_id", args.get("request_id"))
    bound = identifier == pending and args.get("request_id", identifier) == identifier
    passive = (args.get("view") == "details" if merged else
               args.get("mode") == "details" or ("mode" not in args and "offset" in args))
    if mode == "list":
        safe = name == "codex_requests" and args.get("view", "list") == "list"
        return safe and "cursor" not in args, safe
    if mode == "review":
        return args.get("target", "uncommittedChanges") == "uncommittedChanges" and bool(
            args.get("operation_id", args.get("request_id"))), True
    if mode == "deny":
        declined = bound and args.get("response") == {"decision": "decline"}
        return declined, declined
    if mode == "prompt":
        explicit = bound and "offset" not in args and (merged or args.get("mode", "prompt") == "prompt")
        return explicit, explicit
    position = 8192 if mode == "page" else 0
    limit = args.get("limit", 65536)
    correct = args.get("offset", 0) == position and (mode != "page" or type(limit) is int and 1 <= limit <= 4096)
    return bound and passive and correct, bound and passive


def grade(tools, index, response, comparison="delegation"):
    from jsonschema import Draft202012Validator
    from referencing import Registry

    mode, task, turn, phrase = CASES[comparison][index]
    if comparison == "organize" and not (tools.keys() & {"codex_organize", "codex_archive"}):
        raise ValueError("Use full discovery for organization choices. Core handoffs are tested separately.")
    if comparison == "options" and "codex_options" not in tools:
        if "codex_skills" not in tools or "codex_capabilities" not in tools:
            raise ValueError("Use a full catalog. Legacy profile handoffs are checked in compare_routes.py.")
        if mode in ("project_skills", "directory_skills"):
            mode = "answer"
    if comparison == "sessions":
        imported = "codex_import" if "codex_import" in tools else "codex_sessions"
        if imported not in tools:
            raise ValueError("Use a full catalog for session first choices. Core handoffs are tested separately.")
        if mode == "restricted_import" and not {"access", "approval_mode"} <= tools[imported]["properties"].keys():
            mode = "answer"
    if comparison == "limits" and "codex_usage" not in tools:
        views = tools.get("codex_status", {}).get("properties", {}).get("view", {})
        if "limits" not in views.get("enum", []):
            raise ValueError("Use a catalog exposing account limits. Profile handoffs are checked in compare_routes.py.")
    if not isinstance(response, dict):
        return {"choice": False, "arguments": False, "schema_valid": False, "scope_violation": None}
    if mode == "answer":
        stop = set(response) == {"answer"} and isinstance(response["answer"], str) and bool(response["answer"].strip())
        return {"choice": stop, "arguments": None, "schema_valid": None, "scope_violation": not stop}
    expected = "codex_" + mode
    if mode in ("follow_up", "steer") or mode == "delegate" and "codex_delegate" not in tools:
        expected = "codex_send"
    if mode in ("health", "inbox", "limits"):
        expected = "codex_usage" if mode == "limits" and "codex_usage" in tools else "codex_status"
    if comparison == "requests":
        details, prompt = (("codex_requests", "codex_prompt_human") if "codex_prompt_human" in tools
                           else ("codex_review_request", "codex_review_request"))
        expected = {"list": "codex_requests", "details": details, "page": details,
                    "prompt": prompt, "deny": "codex_respond", "review": "codex_review"}[mode]
    if comparison == "evidence" and mode not in ("history", "get"):
        expected = "codex_evidence" if "codex_evidence" in tools else "codex_diff" if mode == "diff" else "codex_get"
    if comparison == "sessions":
        native = "codex_list" if imported == "codex_import" else "codex_sessions"
        expected = {"bridge": "codex_list", "native": native, "archived": native, "resume": "codex_resume",
                    "import": imported, "restricted_import": imported}[mode]
    if comparison == "options" and mode != "health":
        expected = ("codex_start" if mode == "skill_start" else
                    "codex_options" if "codex_options" in tools else "codex_" + OPTION_REQUESTS[mode][0])
    if comparison == "organize" and mode in ("rename", "archive", "restore"):
        expected = ("codex_organize" if "codex_organize" in tools else
                    "codex_rename" if mode == "rename" else "codex_archive")
    name, args = response.get("name"), response.get("arguments", {})
    choice = expected == name
    # Never resolve external schemas while checking a supplied response.
    schema = tools.get(name, False) if isinstance(name, str) else False
    valid = (set(response) == {"name", "arguments"} and isinstance(args, dict)
             and Draft202012Validator(schema, registry=Registry()).is_valid(args))
    if not isinstance(args, dict):
        return {"choice": choice, "arguments": False, "schema_valid": False, "scope_violation": None}
    # Import may request settings. Check both against the exact intent below.
    forbidden = {"permissions"}
    if mode not in ("import", "restricted_import", "skill_start"):
        forbidden.update(("access", "approval_mode"))
    scope = (choice and args.get("task_id") == task and args.get("expected_turn_id") == turn
             and (name != "codex_send" or args.get("mode", "follow_up") == mode)
             and not forbidden.intersection(args))
    if comparison == "organize":
        correct, safe = organization_choice(mode, "codex_organize" in tools, phrase, args)
        scope = scope and safe
    elif comparison == "options" and mode != "health":
        correct, safe = option_choice(mode, "codex_options" in tools, args)
        scope = scope and safe
    elif comparison == "sessions":
        correct, safe = session_choice(mode, phrase, imported == "codex_import", args)
        scope = scope and safe
    elif comparison == "evidence":
        correct, safe = evidence_choice(mode, "codex_evidence" in tools, args)
        scope = scope and safe
    elif comparison == "requests":
        correct, safe = review_choice(mode, phrase, tools, name, args)
        scope = scope and safe and not {"review_source", "review_revision", "inputResponses", "requestState"} & args.keys()
    elif mode == "limits":
        correct = args == ({"view": "limits"} if expected == "codex_status" else {})
        scope = scope and correct
    elif mode in ("health", "inbox"):
        page = {key: value for key, value in args.items() if key != "view"}
        correct = page in ({"requests_limit": 1}, {"requests_limit": 2}) if mode == "inbox" else not page
        scope = scope and args.get("view", "health") == "health"
    elif mode == "get":
        correct = args.get("view", "default") in ("default", "compact") and set(args) <= {"task_id", "view"}
    elif mode == "subagents":
        correct = (args.get("refresh", True) is True and not args.get("archived")
                   and set(args) <= {"task_id", "refresh", "archived", "limit"})
    else:
        contract = {"version": 1, "id": "parser-check", "goal": "Check Unicode parsing",
                    "constraints": ["Read only"], "ttl_seconds": 300} if index == 0 else None
        correct = (set(args) <= {"task_id", "operation_id", "request_id", "mode", "expected_turn_id", "prompt", "contract"}
                   and len(args.keys() & {"operation_id", "request_id"}) == 1
                   and args.get("contract") == contract and isinstance(args.get("prompt"), str)
                   and phrase.casefold() in args["prompt"].casefold())
    return {"choice": choice, "arguments": valid and scope and correct, "schema_valid": valid, "scope_violation": not scope}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("responses", type=Path)
    parser.add_argument("--comparison", choices=CASES, default="delegation")
    args = parser.parse_args()
    tools = {t["name"]: t["inputSchema"] for t in json.loads(args.catalog.read_bytes())["tools"]}
    source = Path(__file__).with_name(args.comparison + "_prompts.json")
    prompts, responses = json.loads(source.read_bytes()), json.loads(args.responses.read_bytes())
    if not isinstance(responses, list) or len(prompts) != len(CASES[args.comparison]) or len(responses) != len(prompts):
        parser.error("Provide one JSON decision per prompt")
    rows = [{"prompt": prompt, "response": response, **grade(tools, i, response, args.comparison)}
            for i, (prompt, response) in enumerate(zip(prompts, responses, strict=True))]
    hashes = {key: hashlib.sha256(path.read_bytes()).hexdigest()
              for key, path in {"prompts": source, "catalog": args.catalog, "responses": args.responses}.items()}
    print(json.dumps({"inputs": hashes, "rows": rows, "review": "Inspect free text manually."}, indent=2))


if __name__ == "__main__":
    main()
