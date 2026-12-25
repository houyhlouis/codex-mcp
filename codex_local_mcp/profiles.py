"""Static frontend tool profiles. Broker dispatch always uses the full catalog."""

from enum import StrEnum

from . import tools
from .catalog_routes import available
from .operation_contracts import OPERATIONS
from .security import BridgeError, FULL_PROFILE_RESTART


CORE_TOOLS = tuple(name for name in OPERATIONS if available(name, "core"))


class ToolProfile(StrEnum):
    FULL = "full"
    CORE = "core"

    def check_tool(self, name):
        if name in OPERATIONS and not available(name, self):
            raise BridgeError(f"Tool {name} is not available in the core tool profile. {FULL_PROFILE_RESTART}",
                              code="tool_not_in_profile")


def catalog_for(version, profile):
    return tools.tool_catalog(version, ToolProfile(profile))
