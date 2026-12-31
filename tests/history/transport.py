"""Use the real MCP parsers and writers with an archived, fixture-only frontend."""

from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import cli, mcp, mcp_call, mcp_modern, mcp_presentation, profiles
from codex_local_mcp.operation_contracts import REVIEW_OPERATION

from . import ToolProfile, catalog_for, frontend_call, instructions_for
from . import catalog_routes


def server_script(profile):
    """Only historical test clients select the archived front end."""
    if ToolProfile(profile or "full").legacy:
        return str(Path(__file__).with_name("stdio.py"))
    return str(Path(__file__).resolve().parents[2] / "server.py")


def prompts(name, args):
    return name == REVIEW_OPERATION and args.get("mode", "prompt") == "prompt" and "offset" not in args


@contextmanager
def archived_calls():
    with (patch.object(mcp_call, "prompts", prompts),
          patch.object(mcp_call, "frontend_call", frontend_call),
          patch.object(mcp_call, "present_failure", catalog_routes.present_failure),
          patch.object(mcp_call, "PROMPTS", (REVIEW_OPERATION,))):
        yield


async def invoke_tool(config, profile, *args):
    if ToolProfile(profile).legacy:
        with archived_calls():
            return await mcp_call.invoke_tool(config, profile, *args)
    return await mcp_call.invoke_tool(config, profile, *args)


@contextmanager
def archived_frontend():
    with ExitStack() as stack:
        stack.enter_context(archived_calls())
        stack.enter_context(patch.object(mcp, "PROMPTS", (REVIEW_OPERATION,)))
        stack.enter_context(patch.object(mcp_modern, "ToolProfile", ToolProfile))
        stack.enter_context(patch.object(mcp_modern, "present_protocol", catalog_routes.present_protocol))
        for adapter in (mcp, mcp_modern):
            stack.enter_context(patch.object(adapter, "prompts", prompts))
            if adapter.catalog_for is profiles.catalog_for:
                stack.enter_context(patch.object(adapter, "catalog_for", catalog_for))
            if adapter.instructions_for is mcp_presentation.instructions_for:
                stack.enter_context(patch.object(adapter, "instructions_for", instructions_for))
            stack.enter_context(patch.object(adapter, "present_result", catalog_routes.present_result))
            stack.enter_context(patch.object(adapter, "present_failure", catalog_routes.present_failure))
        yield


class MCP(mcp.MCP):
    """Current sessions run the shipped code. Old sessions run only in tests."""

    def __init__(self, config, profile="full", **kwargs):
        profile = ToolProfile(profile)
        super().__init__(config, profile.base, **kwargs)
        if profile.legacy:
            self.profile = profile

    async def run(self):
        if ToolProfile(self.profile).legacy:
            # Keep one binding for the entire concurrent stdio session.
            with archived_frontend():
                return await super().run()
        return await super().run()

    async def handle(self, message):
        if ToolProfile(self.profile).legacy and mcp_modern.ToolProfile is not ToolProfile:
            with archived_frontend():
                return await super().handle(message)
        return await super().handle(message)


@contextmanager
def cli_profile(profile):
    if not ToolProfile(profile).legacy:
        yield
        return
    with (patch.object(cli, "ToolProfile", ToolProfile), patch.object(cli, "catalog_routes", catalog_routes),
          patch.object(cli, "MCP", MCP)):
        yield


async def execute(args):
    with cli_profile(getattr(args, "tool_profile", "full")):
        return await cli.execute(args)
