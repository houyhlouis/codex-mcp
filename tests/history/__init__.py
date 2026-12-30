"""Replay archived client contracts against the fake-backed test service only.

The installed package never imports this harness. Current profiles always use
the actual frontend. Old discovery comes from the 0.5 release wire capture,
independently of the 0.4 fixtures used to assert descriptor parity.
"""

import json
from copy import deepcopy
from dataclasses import replace
from enum import StrEnum
from pathlib import Path

from codex_local_mcp import catalog_routes as live_routes, mcp_presentation, operation_arguments, profiles
from codex_local_mcp.operation_contracts import LARGE_PAGE, OPERATIONS, PLAN, TEXT, enum, operation
from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate


def _plans():
    original = OPERATIONS["codex_plans"]
    choices = {key: choice for key, choice in original.choices.items() if key != "validate"}
    spec = deepcopy(PLAN)
    del spec["properties"]["nodes"]["items"]["properties"]["settings"]
    return replace(original, choices=choices, properties={**original.properties, "action": enum(*choices), "spec": spec})


LEGACY_PLANS = _plans()
_OPERATIONS = {
    **OPERATIONS, "codex_plans": LEGACY_PLANS,
    "codex_models": operation("models", {"cursor": TEXT, "limit": LARGE_PAGE}, core=True, negative={"limit": 201}),
}
_ARCHIVE = Path(__file__).resolve().parents[1] / "fixtures" / "audit-v0.5.0"
_CATALOGS = {key: {tool["name"]: tool for tool in json.loads(
    (_ARCHIVE / f"wire-{key}.json").read_bytes())["result"]["tools"]} for key in ("v0.4-full", "v0.4-core")}


class ToolProfile(StrEnum):
    FULL = "full"
    CORE = "core"
    V04_FULL = "v0.4-full"
    V04_CORE = "v0.4-core"

    @property
    def legacy(self):
        return self in _CATALOGS

    @property
    def base(self):
        return self.removeprefix("v0.4-")

    @property
    def operations(self):
        return _OPERATIONS if self.legacy else profiles.ToolProfile(self).operations

    @property
    def restart(self):
        if self.legacy:
            return "Restart the MCP server with --tool-profile v0.4-full and reconnect the client."
        return profiles.ToolProfile(self).restart

    def check_tool(self, name, values=None):
        if not self.legacy:
            return profiles.ToolProfile(self).check_tool(name, values)
        if not isinstance(name, str) or name not in self.operations:
            raise BridgeError("Unknown tool", code="invalid_arguments")
        if name not in _CATALOGS[self]:
            raise BridgeError(f"Tool {name} is not available in the {self} tool profile. {self.restart}",
                              code="tool_not_in_profile", next_steps=[self.restart])

    def broker_method(self, name, args=None):
        if not self.legacy:
            return profiles.ToolProfile(self).broker_method(name, args)
        if self is ToolProfile.V04_FULL and name == "codex_plans" and args and args.get("action") == "submit":
            return "v04_plans"
        return "v04_subagents" if name == "codex_subagents" else "tool"


def catalog_for(version, profile="full"):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return profiles.catalog_for(version, profile)
    tools = deepcopy(list(_CATALOGS[profile].values()))
    if version < "2025-06-18":
        for tool in tools:
            del tool["outputSchema"]
    return tools


def instructions_for(profile="full"):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return mcp_presentation.instructions_for(profile)
    return (_ARCHIVE / f"instructions-{profile}.txt").read_text(encoding="utf-8")


def public_route(name, selector, profile):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return live_routes.public_route(name, selector, profile)
    op = profile.operations[name]
    if name not in _CATALOGS[profile] or selector is not None and selector not in op.choices:
        raise ValueError(f"{name} unavailable in {profile}")
    return op, selector


def frontend_call(name, values, profile):
    profile = ToolProfile(profile)
    if not profile.legacy:
        return live_routes.frontend_call(name, values, profile)
    profile.check_tool(name, values)
    if not isinstance(values, dict):
        raise BridgeError("Tool arguments must be an object", code="invalid_arguments")
    validate(values, _CATALOGS[profile][name]["inputSchema"])
    args = operation_arguments.arguments(name, values, registry=profile.operations)
    if name == "codex_subagents" and "cursor" in args and "offset" not in values:
        args.pop("offset")
    return name, args


def check(op, args):
    operation_arguments.check(op, args)
    if op is LEGACY_PLANS and any("settings" in n for n in args.get("spec", {}).get("nodes", ())):
        raise BridgeError("Plan node settings require --tool-profile full", code="invalid_arguments",
                          details={"plan_error": "invalid_plan"})
