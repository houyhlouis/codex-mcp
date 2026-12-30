#!/usr/bin/env python3
"""Check or print the 0.6 migration manifest, or preview a JSON client inventory.

An example inventory is {"version":"0.5.0","profile":"core","allowlist":["codex_send"]}.
A selector restriction is {"name":"codex_send","selector":{"mode":"steer"}}.
The script reads only local files and prints JSON. It never edits a client,
starts a broker, executes a call or transfers permission to a new name.
"""

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __package__ in (None, ""):
    sys.path.insert(0, str(ROOT))

from codex_local_mcp import __version__
from codex_local_mcp.operation_contracts import CORE_OPERATIONS, OPERATIONS, PUBLIC_OPERATIONS

MANIFEST = Path(__file__).with_name("migration-v0.6.0.json")
FIXTURES = ROOT / "tests" / "fixtures"
COUNTS = {"0.4.0": {"full": 71, "core": 31}, "0.5.0": {"full": 71, "core": 33}}
PROFILES = {"0.4.0": ("full", "core"), "0.5.0": ("full", "core", "v0.4-full", "v0.4-core")}
PROFILE_OPERATIONS = {"full": PUBLIC_OPERATIONS, "core": CORE_OPERATIONS}
INBOX = "pending_requests_next_cursor to requests_cursor"
NATIVE = "nextCursor to cursor for the same scope"
OFFSET = "next_offset to offset in records"
SNAPSHOT = INBOX + ", subagents_next_offset to subagents_offset, workspace_claims_next_offset to claims_offset"
JOURNAL = "cursor to after in journal sequences, " + INBOX
CURSORS = {
    ("plans", "list"): OFFSET, ("projects", "list"): OFFSET, ("worktrees", "inspect"): OFFSET,
    ("status", "health"): INBOX, ("options", "models"): NATIVE,
    ("list", "bridge"): "next_cursor to cursor for the same bridge view",
    ("list", "native"): "next_cursor to cursor for the same project and archive filter, even on empty pages",
    ("get", "default"): SNAPSHOT, ("get", "compact"): SNAPSHOT,
    ("get", "permissions"): "receipts_next_offset to offset in records",
    ("events", "default"): JOURNAL + ". Finish event_seq with next_event_offset to event_offset before advancing after.",
    ("events", "compact"): JOURNAL,
    ("events", "outcome"): "cursors per task, tasks_next_cursor to tasks_cursor for a global scan, " + INBOX,
    ("history", "turns"): NATIVE + ". Use returned continuation arguments for deferred records.",
    ("history", "items"): NATIVE + ". Keep the native turn_id and use returned continuation arguments.",
    ("requests", "list"): "next_cursor to cursor for the same scope",
    ("requests", "details"): "next_offset to offset in characters. Verify total characters and UTF-8 SHA-256.",
    ("subagents", True): NATIVE + ". Keep refresh=true through native and cached pages.",
    ("subagents", False): NATIVE + ". Keep refresh=false for cached children only.",
    ("queue", "list"): NATIVE, ("terminals", "list"): NATIVE,
    ("evidence", "result"): "result.next_offset to offset in records. Pin result_id and turn_id.",
    ("evidence", "artifact"): "artifact.next_offset to offset in bytes. Pin artifact_id and verify SHA-256.",
}
OLD_CURSORS = {
    ("list", "bridge"): OFFSET,
    ("list", "native"): NATIVE,
    ("events", "outcome"): "cursors per task, tasks_next_offset to tasks_offset for a global scan, " + INBOX,
    ("subagents", True): "nextCursor to cursor for native discovery, then refresh=false and numeric offsets",
    ("subagents", False): OFFSET,
}
# Response paths are identifiers to retain when present. A Tasks extension
# handle is a separate identity, never a substitute for the bridge task ID.
TASK = ("id", "thread_id", "turn_id")
IDS = {
    "plans": {"list": ("plans[].plan_id",), "submit": ("plan_id",), "cancel": ("plan_id",),
              "validate": ("plan_id", "nodes[].id"),
              "inspect": ("plan_id", "nodes[].task_id", "nodes[].turn_id", "nodes[].result_ref.result_id")},
    "projects": {"list": ("projects[].id",), "select": ("id", "project_id"), "create": ("id", "project_id")},
    "worktrees": {"plan": ("plan_id",), "create": ("project_id",), "inspect": ("project_id",),
                  "handoff": ("artifact_id", "result_id", "turn_id"), "cleanup": ("project_id",)},
    "options": {"models": ("data[].id",), "skills": ("scope.project_id", "scope.task_id")},
    "start": TASK, "send": TASK, "resume": TASK, "interrupt": TASK, "review": TASK, "compact": TASK,
    "fork": TASK, "organize": TASK, "import": TASK, "settings": ("id",),
    "get": {"default": TASK, "compact": TASK,
            "reconciliation": ("id", "reconciliation.thread_id", "reconciliation.turn_id",
                               "reconciliation.operations[].operation_id"),
            "permissions": ("id", "decision_receipts[].receipt_id", "decision_receipts[].request_id")},
    "list": {"bridge": ("tasks[].id",), "native": ("sessions[].thread_id",)},
    "status": {"health": ("pending_requests[].id",)},
    "events": {"outcome": ("outcomes[].id",), "default": ("events[].task_id",), "compact": ("events[].task_id",)},
    "history": {"turns": ("data[].id", "data[].logical_turn_id"), "items": ("data[].item.id", "data[].turnId")},
    "requests": {"list": ("requests[].id", "requests[].task_id"), "details": ("pending_request_id", "task_id")},
    "prompt_human": ("pending_request_id",), "respond": ("pending_request_id",),
    "subagents": ("subagents[].id",), "delete": ("task_id",), "revert": ("task_id",),
    "queue": {"list": ("data[].id",), "add": ("queuedSubmission.id",), "update": ("queuedSubmission.id",),
              "start": TASK},
    "terminals": {"list": ("data[].processId",)},
    "evidence": {"diff": ("task_id", "turn_id", "diff_turn_id"), "result": ("result.task_id", "result.turn_id", "result.result_id"),
                 "artifact": ("artifact.task_id", "artifact.turn_id", "artifact.artifact_id")},
}
GUARDS = {
    ("worktrees", "create"): "Exact preview plan_id and matching checkout arguments",
    ("worktrees", "cleanup"): "Explicit removal intent including branch treatment. keep_branch defaults to false.",
    ("send", "steer"): "Active expected_turn_id",
    ("settings", "current"): "Active expected_turn_id",
    ("interrupt", None): "Active expected_turn_id",
    ("revert", None): "confirm_history_only=true and inclusive logical before_turn_id",
    ("delete", None): "confirm_thread_id must match thread_id, or the task id only for a verified never-started task",
    ("import", None): "Native root thread_id and confirm_stopped=true after checking other clients",
    ("terminals", "clean"): "Explicit intent to stop every process on this task",
    ("prompt_human", None): "Fresh live human review. Never transfer an issued form or an answer.",
    ("respond", None): "Live request and authorized response. Positive file review requires the exact proposal_hash.",
    ("goal", "set"): "user_requested=true only on explicit user instruction",
    ("goal", "clear"): "user_requested=true only on explicit user instruction",
}
# New arguments can broaden authority even on a single-selector destination.
LEGACY_SCOPE_REVIEW = {
    "codex_options": "Review new model and skill scopes. Keep the original task and project restrictions.",
    "codex_plans": "Restrict graph nodes to the original settings policy.",
    "codex_import": "Reauthorize access and approval_mode explicitly. Both settings can persist after import, "
                    "including the approve_for_me reviewer.",
}


def require(value, message):
    if not value:
        raise ValueError(message)


def descriptor(name, field, value, default):
    return {"name": name, "selector": {field: value} if field else {}, "old_default": default}


def archived(version):
    directory = FIXTURES / ("audit-v" + version)
    legacy = version == "0.4.0"
    selectors = json.loads((directory / "migration.json").read_bytes())["selectors"] if legacy else {}
    choices = {}
    for profile, expected in COUNTS[version].items():
        catalog = json.loads((directory / f"tools-list-{profile}.json").read_bytes())["tools"]
        for tool in catalog:
            name, schema = tool["name"], tool["inputSchema"]
            if legacy:
                old = selectors.get(name, {})
                field, values, default = old.get("field"), old.get("values", [None]), old.get("default")
                if name == "codex_review_request":
                    default = {"offset_present": "details", "offset_absent": "prompt"}
            else:
                fields = schema["properties"]
                field = "source" if name == "codex_list" else next((key for key in fields if key in {
                    "action", "kind", "view", "mode", "scope", "refresh", "target"}), None)
                rule = fields.get(field, {})
                values = [True, False] if field == "refresh" else rule.get("enum", [None])
                default = rule.get("default")
                require(not field or default is not None or field in schema.get("required", ()), "Unspecified default")
            for selected in values:
                item = descriptor(name, field, selected, default)
                entry = choices.setdefault((name, selected), {**item, "profiles": []})
                require(profile not in entry["profiles"] and all(entry[k] == v for k, v in item.items()),
                        "Duplicate or inconsistent archived selector")
                entry["profiles"].append(profile)
        require(sum(profile in item["profiles"] for item in choices.values()) == expected,
                "Incomplete archived catalog")
    return choices


def manifest():
    """Join both frozen catalogs to the live broker identities without executing calls."""
    require(__version__ == "0.6.0", "Update the versioned migration manifest")
    past, prior = archived("0.4.0"), archived("0.5.0")
    rows = []
    for name, op in PUBLIC_OPERATIONS.items():
        for selected, choice in op.choices.items():
            current = prior.pop((name, selected))
            profiles = [p for p, registry in PROFILE_OPERATIONS.items() if p in op.profiles
                        and name in registry and selected in registry[name].choices]
            expected = descriptor(name, op.field, selected, op.default)
            require(current == {**expected, "profiles": profiles}, "Public selector, profile or default drift")
            short = name.removeprefix("codex_")
            key = short, selected
            if key == ("options", "models"):
                current["scope_review"] = (
                    "A saved task's provider can differ from the broker default. Explicitly reauthorize "
                    "access to that provider or require the client to omit task_id for models."
                )
            cursor = CURSORS.get(key)
            aliases = []
            broker, selector = choice.target or (name, selected)
            # Bridge list keeps both old view projections under one source.
            projections = ("default", "compact") if key == ("list", "bridge") else (selector,)
            for value in projections:
                if key != ("plans", "validate"):
                    source = past.pop((broker, value))
                    require(set(source["profiles"]) <= set(profiles), "Historical operation lost a profile")
                    if name in LEGACY_SCOPE_REVIEW:
                        source["scope_review"] = LEGACY_SCOPE_REVIEW[name]
                    aliases.append({**source, "cursor": OLD_CURSORS.get(key, cursor)})
            selected_fields = op.allowed(choice)
            defaults = {k: v for k, v in op.defaults.items() if k in selected_fields and k != op.field}
            defaults.update({k: v["default"] for k, v in choice.limits.items() if "default" in v})
            identity = op.identity if op.identity in selected_fields else None
            response = IDS.get(short, ())
            if isinstance(response, dict):
                response = response.get(selected, ())
            ids = list(response) + (["operation_id"] if choice.keyed else [])
            require(not choice.confirmation or choice.confirmation in GUARDS[key], "Missing confirmation rule")
            require(bool(cursor) == bool(selected_fields & {"offset", "cursor", "requests_cursor"}),
                    "Missing pagination contract")
            rows.append({
                "from_0.4.0": aliases, "from_0.5.0": current,
                "to": {"name": name, "selector": current["selector"], "profiles": profiles, "selector_default": op.default, "defaults": defaults},
                "operation": {"name": broker, "selector": {OPERATIONS[broker].field: selector}
                              if selector is not None else {}},
                "effect": choice.effect, "identity": identity, "confirmation": GUARDS.get(key),
                "response_ids": ids, "cursor": cursor,
            })
    require(not prior and not past, "Missing historical operation")
    return {
        "format_version": 1, "to_version": __version__, "profiles": PROFILES,
        "choices": COUNTS,
        "bridge": "Drain 0.4 through 0.5.x using v0.4-full or v0.4-core. Review the new profile before reconnecting.",
        "policy": "Preview only. Retain selector and scope restrictions. Broader names require explicit reauthorization.",
        "identity": "Map the legacy request_id alias to the row's operation_id or pending_request_id. Keep the original "
                    "value and all applicable arguments, including the bridge list view. Remove only known ignored "
                    "legacy defaults, such as limit=50 on codex_queue action=add. Follow the row's pagination mapping "
                    "and restart a scoped scan when its old offset has no cursor equivalent. For legacy reviews with "
                    "mode omitted, any offset including 0 selects passive details. Map details to codex_requests "
                    "view=details. Map prompts to codex_prompt_human with pending_request_id alone. Never transfer "
                    "consent. Never retry changed or uncertain operations. Reconcile delivery before any exact retry.",
        "handles": "MCP taskId identifies an execution. Keep it separate from bridge id, thread_id and turn_id.",
        "cursor": "Restart expired opaque scans in the same scope. Preserve journal sequences, pinned result_id and offsets.",
        "routes": rows,
    }


def encoded(data):
    # Emit one complete mapping per line for reviewable diffs.
    header = json.dumps({k: v for k, v in data.items() if k != "routes"}, indent=2)
    rows = ",\n".join("    " + json.dumps(item) for item in data["routes"])
    return header[:-2] + ',\n  "routes": [\n' + rows + '\n  ]\n}\n'


def unique_object(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "Duplicate JSON field")
    return result


def inventory(path):
    require(path.is_file(), "Expected a regular inventory file")
    with path.open("rb") as source:
        raw = source.read(65537)
    require(len(raw) <= 65536, "Inventory exceeds 65536 bytes")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)


def sources(row, legacy):
    return row["from_0.4.0"] if legacy else [row["from_0.5.0"]]


def matched(entry, available):
    if isinstance(entry, str):
        name, selected = entry, None
    else:
        require(isinstance(entry, dict) and entry.keys() == {"name", "selector"}
                and isinstance(entry["name"], str) and isinstance(entry["selector"], dict)
                and len(entry["selector"]) == 1 and all(type(v) in (str, bool) for v in entry["selector"].values()),
                "Use a tool name or a name with one exact selector")
        name, selected = entry["name"], entry["selector"]
    rows = [(old, row) for old, row in available if old["name"] == name
            and (selected is None or old["selector"] == selected)]
    require(rows, "Unknown or unavailable tool or selector in this profile")
    return rows


def preview(config, data):
    require(isinstance(config, dict) and config.keys() == {"version", "profile", "allowlist"},
            "Inventory requires exactly version, profile and allowlist")
    version, profile, allowlist = config["version"], config["profile"], config["allowlist"]
    require(isinstance(version, str) and version in PROFILES and profile in PROFILES[version],
            "Unsupported source version or profile")
    require(isinstance(allowlist, list), "Allowlist must be an array")
    base = profile.removeprefix("v0.4-")
    legacy = version == "0.4.0" or profile != base
    available = [(old, row) for row in data["routes"] for old in sources(row, legacy) if base in old["profiles"]]
    seen, changes = set(), []
    for entry in allowlist:
        pairs = matched(entry, available)
        for old, row in pairs:
            source = old["name"], tuple(old["selector"].items())
            require(source not in seen, "Duplicate or overlapping allowlist entries")
            seen.add(source)
            target = row["to"]
            require(base in target["profiles"], "Target would switch profiles")
            name = target["name"]
            # Evaluate each old permission independently. Two overlapping
            # source names do not authorize their union on the new client.
            extras = [r["to"]["selector"] for r in data["routes"]
                      if r["to"]["name"] == name and base in r["to"]["profiles"]
                      and not any(r is permitted for _, permitted in pairs)]
            scope = old.get("scope_review")
            selected = dict(target["selector"])
            if legacy and old["name"] == "codex_list":
                selected.update(old["selector"])
                if isinstance(entry, dict):
                    scope = "Keep the original bridge view restriction."
            changes.append({
                "from": {"name": old["name"], "selector": old["selector"]},
                "to": {"name": name, "selector": selected},
                "effect": row["effect"], "identity": row["identity"], "confirmation": row["confirmation"],
                "additional_selectors_by_name": extras, "scope_review": scope,
                "requires_reauthorization": bool(extras or scope),
            })
    return {
        "status": "preview", "from_version": version, "from_profile": profile,
        "to_version": data["to_version"], "to_profile": base, "changes": changes, "grants": [],
        "requires_reauthorization": any(c["requires_reauthorization"] for c in changes),
        "requires_review": True, "policy": data["policy"], "identity": data["identity"],
        "bridge": data["bridge"] if legacy else None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    options = parser.add_mutually_exclusive_group(required=True)
    options.add_argument("--check", action="store_true", help="Check the committed manifest against both frozen releases")
    options.add_argument("--manifest", action="store_true", help="Print the generated manifest to stdout")
    options.add_argument("--config", type=Path, help="Read a JSON inventory and preview changes without applying them")
    args = parser.parse_args(argv)
    try:
        data = manifest()
        rendered = encoded(data)
        if args.manifest:
            print(rendered, end="")
            return 0
        require(MANIFEST.read_text(encoding="utf-8") == rendered, "Migration manifest differs from the verified routes")
        if args.check:
            result = {"status": "passed", "to_version": __version__, "choices": COUNTS, "grants": [],
                      "manifest_sha256": hashlib.sha256(rendered.encode()).hexdigest()}
        else:
            result = preview(inventory(args.config), data)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, RecursionError, KeyError) as exc:
        reason = str(exc) if type(exc) is ValueError else "Invalid inventory or release data"
        print(json.dumps({"status": "failed", "reason": reason, "grants": []}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
