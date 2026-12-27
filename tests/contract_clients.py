"""Exercise profile-specific MCP handlers with a real local service and fake Codex."""

import json
from dataclasses import replace
from unittest.mock import patch

from codex_local_mcp import mcp, mcp_modern
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.protocol_tasks import ProtocolTasks
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.tools import dispatch
from tests.helpers import ControlledService
from tests.mcp_wire import RecordingMCP
from tests.native_wire import RecordingAppServer
from tests.test_result_contract import check_schema
from tests.test_service import ServiceHarness


# Independent migration expectations. Unlisted choices keep their public
# name and selector. Both bridge list views survive under the same source.
MOVED = {
    ("codex_delegate", None): ("codex_send", "delegate"),
    ("codex_status", None): ("codex_status", "health"),
    ("codex_usage", None): ("codex_status", "limits"),
    ("codex_requests", None): ("codex_requests", "list"),
    ("codex_review_request", "details"): ("codex_requests", "details"),
    ("codex_review_request", "prompt"): ("codex_prompt_human", None),
    ("codex_get", "artifact"): ("codex_evidence", "artifact"),
    ("codex_get", "result"): ("codex_evidence", "result"),
    ("codex_diff", None): ("codex_evidence", "diff"),
    ("codex_list", "default"): ("codex_list", "bridge"),
    ("codex_list", "compact"): ("codex_list", "bridge"),
    ("codex_sessions", "list"): ("codex_list", "native"),
    ("codex_sessions", "import"): ("codex_import", None),
    ("codex_models", None): ("codex_options", "models"),
    ("codex_skills", None): ("codex_options", "skills"),
    ("codex_capabilities", None): ("codex_options", "capabilities"),
    ("codex_rename", None): ("codex_organize", "rename"),
    ("codex_archive", "archive"): ("codex_organize", "archive"),
    ("codex_archive", "unarchive"): ("codex_organize", "restore"),
}


def route(profile, name, selector):
    original = name, selector
    return original if profile.legacy else MOVED.get(original, original)


class Client(RecordingMCP):
    async def write(self, message):
        await super().write(message)
        if message.get("method") == "elicitation/create":
            # An unexpected form must fail the test immediately, without waiting
            # for the host's timeout or conveying any consent.
            self.pending_ui[self.ui_id].set_result({"result": {"action": "cancel"}})


class ProfileHarness(ServiceHarness):
    def new_service(self):
        return ControlledService(replace(self.cfg, worktrees=True), self.store, backend_factory=RecordingAppServer)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = ProtocolTasks(self.service)
        self.calls = []
        self.catalogs = {profile: {t["name"]: t for t in catalog_for(MCP_MODERN_VERSION, profile)}
                         for profile in ToolProfile}

        async def local(config):
            self.assertIs(config, self.cfg)

        for module in (mcp, mcp_modern):
            self.enterContext(patch.object(module, "ensure_broker", local))
            self.enterContext(patch.object(module, "rpc", self.exchange))

    async def exchange(self, config, method, *, name, args):
        self.calls.append((method, name, args))
        if method == "mcp_tasks":
            return await self.manager.handle(name, args)
        if method == "v04_subagents":
            self.assertEqual(name, "codex_subagents")
            return await dispatch(self.service, name, args, child_snapshots=True)
        if method == "v04_plans":
            self.assertEqual(name, "codex_plans")
            return await dispatch(self.service, name, args, legacy_plan=True)
        if method == "native_discovery":
            self.assertEqual(name, "codex_sessions")
            return await dispatch(self.service, name, args, native_discovery=True)
        self.assertEqual(method, "tool")
        return await dispatch(self.service, name, args)

    def outbound(self, start):
        return [f["message"] for f in self.service.backend.frames[start:] if f["direction"] == "outbound"]

    async def request(self, profile, version, name, args, *, forms=True, **extra):
        client = Client()
        client.profile, client.config = profile, self.cfg
        caps = {"elicitation": {"form": {}}} if forms else {}
        params = {"name": name, "arguments": args, **extra}
        if version == MCP_MODERN_VERSION:
            params["_meta"] = {mcp_modern.META_VERSION: version, mcp_modern.META_CAPABILITIES: caps}
        else:
            client.version, client.ready, client.capabilities = version, True, caps
        await client.handle({"jsonrpc": "2.0", "id": "example", "method": "tools/call", "params": params})
        self.assertFalse(client.elicited.is_set(), (profile, version, name))
        frame, = client.frames
        self.assertEqual(frame["message"]["id"], "example")
        return frame["message"]

    def response(self, frame, profile, version, name, *, failed=False):
        if "error" in frame:
            self.assertTrue(failed, frame)
            self.assertNotIn("result", frame)
            self.assertEqual(frame["error"]["code"], -32602, frame)
            value = frame["error"]["data"]
        else:
            result = frame["result"]
            if version == MCP_MODERN_VERSION:
                self.assertEqual(result["resultType"], "complete")
            self.assertIs(result["isError"], failed, frame)
            text, = result["content"]
            self.assertEqual(text["type"], "text")
            value = json.loads(text["text"])
            if version >= "2025-06-18":
                self.assertEqual(result["structuredContent"], value)
            else:
                self.assertNotIn("structuredContent", result)
        self.assertIs(value["ok"], not failed)
        self.assertEqual(value["result_version"], 1)
        if name in self.catalogs[profile]:
            check_schema(value, self.catalogs[profile][name]["outputSchema"])
            if not profile.legacy:
                check_schema(value, output_schema(name, profile=profile, expanded=True))
        if failed:
            self.assertTrue(value["error"]["next_steps"])
        return value

    def matrix(self):
        for profile, catalog in self.catalogs.items():
            for name in catalog:
                for selector in profile.operations[name].choices:
                    for version in MCP_VERSIONS:
                        yield profile, version, name, selector
