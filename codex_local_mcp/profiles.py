"""Static frontend tool profiles. Broker dispatch always uses the full catalog."""

from copy import deepcopy
from enum import StrEnum

from . import tools
from .security import BridgeError, FULL_PROFILE_RESTART


CORE_TOOLS = (
    "codex_status", "codex_projects", "codex_models", "codex_start",
    "codex_list", "codex_get", "codex_events", "codex_send", "codex_resume",
    "codex_interrupt", "codex_history", "codex_requests", "codex_respond",
    "codex_review_request", "codex_subagents", "codex_delegate", "codex_diff",
)


class ToolProfile(StrEnum):
    FULL = "full"
    CORE = "core"

    def check_tool(self, name):
        if self is ToolProfile.CORE and name in tools.BY_NAME and name not in CORE_TOOLS:
            raise BridgeError(f"Tool {name} is not available in the core tool profile. {FULL_PROFILE_RESTART}",
                              code="tool_not_in_profile")


def _core_tool(descriptor):
    """Keep inputs and dispatch identical, but route unavailable work to a full connection."""
    name = descriptor["name"]
    if name not in ("codex_start", "codex_send", "codex_review_request"):
        return descriptor
    tool = deepcopy(descriptor)
    if name in ("codex_start", "codex_send"):
        tool["inputSchema"]["properties"]["skills"]["description"] = (
            "Enabled project skill names. Discovery requires the full profile.")
    if name == "codex_send":
        tool["description"] = tool["description"].replace(
            "Queue later work via codex_queue.", "Queueing later work requires the full profile.")
    if name == "codex_review_request":
        tool["description"] = tool["description"].replace(
            "Start code reviews via codex_review.", "Starting code reviews requires the full profile.")
    return tool


def catalog_for(version, profile):
    catalog = tools.tool_catalog(version)
    if ToolProfile(profile) is ToolProfile.FULL:
        return catalog
    return [_core_tool(tool) for tool in catalog if tool["name"] in CORE_TOOLS]
