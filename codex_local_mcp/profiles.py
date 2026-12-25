"""Static frontend tool profiles. Broker dispatch always uses the full catalog."""

from enum import StrEnum

from .operation_contracts import CORE_OPERATIONS, OPERATIONS, PUBLIC_OPERATIONS
from .security import BridgeError, FULL_PROFILE_RESTART


CORE_TOOLS = tuple(name for name, op in PUBLIC_OPERATIONS.items() if "core" in op.profiles)


class ToolProfile(StrEnum):
    FULL = "full"
    CORE = "core"
    V04_FULL = "v0.4-full"
    V04_CORE = "v0.4-core"

    @property
    def legacy(self):
        return self in (ToolProfile.V04_FULL, ToolProfile.V04_CORE)

    @property
    def base(self):
        return self.value.removeprefix("v0.4-")

    @property
    def operations(self):
        if self.legacy:
            return OPERATIONS
        return CORE_OPERATIONS if self is ToolProfile.CORE else PUBLIC_OPERATIONS

    @property
    def restart(self):
        if self.legacy:
            return "Restart the MCP server with --tool-profile v0.4-full and reconnect the client."
        return FULL_PROFILE_RESTART

    def check_tool(self, name, values=None):
        if not isinstance(name, str) or name not in self.operations:
            raise BridgeError("Unknown tool", code="invalid_arguments")
        if self.base not in self.operations[name].profiles:
            raise BridgeError(f"Tool {name} is not available in the {self} tool profile. {self.restart}",
                              code="tool_not_in_profile", next_steps=[self.restart])
        if self is ToolProfile.CORE and name == "codex_list" and isinstance(values, dict) and values.get("source") == "native":
            raise BridgeError(f"Native discovery needs the full tool profile. {self.restart}",
                              code="tool_not_in_profile", next_steps=[self.restart])

    def broker_method(self, name, args=None):
        if self is ToolProfile.FULL and name == "codex_sessions" and args and args.get("action") == "list":
            return "native_discovery"
        # A v0.4 child page needs a local snapshot in the same scope as
        # discovery. Keep this choice outside public tool arguments.
        return "v04_subagents" if self.legacy and name == "codex_subagents" else "tool"


def catalog_for(version, profile):
    from . import tools

    return tools.tool_catalog(version, ToolProfile(profile))
