"""Static frontend tool profiles. Broker dispatch always uses the full catalog."""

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


def catalog_for(version, profile):
    catalog = tools.tool_catalog(version)
    if ToolProfile(profile) is ToolProfile.FULL:
        return catalog
    return [tool for tool in catalog if tool["name"] in CORE_TOOLS]
