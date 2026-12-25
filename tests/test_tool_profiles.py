"""Static frontend profiles across legacy and per-request MCP revisions."""

import copy
import io
import json
import re
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp import __version__, cli, mcp_presentation, tools
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_TASKS_EXTENSION, MCP_VERSIONS
from codex_local_mcp.mcp import MCP
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_SERVER, META_VERSION
from tests.mcp_wire import CATALOG_FIXTURE

CORE_NAMES = {
    "codex_status", "codex_projects", "codex_models", "codex_start", "codex_send",
    "codex_interrupt", "codex_resume", "codex_list", "codex_get", "codex_events",
    "codex_history", "codex_diff", "codex_requests", "codex_respond", "codex_review_request",
    "codex_subagents", "codex_delegate",
}
RESTART = "Restart the MCP server with --tool-profile full (or without --tool-profile) and reconnect the client."
FIXTURES = Path(__file__).with_name("fixtures")


def compare_profiles(test, full, core):
    """Only the five sibling mentions pointing outside core may differ."""
    expected = copy.deepcopy([t for t in full if t["name"] in CORE_NAMES])
    by_name = {tool["name"]: tool for tool in core}
    for descriptor in expected:
        name = descriptor["name"]
        other = by_name[name]
        replacements = {"codex_send": ("codex_queue", "Queueing"),
                        "codex_review_request": ("codex_review", "Code review"),
                        "codex_list": ("codex_sessions", "Native discovery")}
        if name in replacements:
            sibling, feature = replacements[name]
            test.assertIn(sibling, descriptor["description"])
            test.assertIn(feature, other["description"])
            test.assertIn("full profile", other["description"])
            descriptor["description"] = other["description"]
        if name in ("codex_start", "codex_send"):
            skills = descriptor["inputSchema"]["properties"]["skills"]
            test.assertIn("codex_skills", skills["description"])
            skills["description"] = other["inputSchema"]["properties"]["skills"]["description"]
            test.assertIn("Discovery needs full profile", skills["description"])
    test.assertEqual(core, expected)


class ProfileCLITest(unittest.TestCase):
    def test_serve_profile_choices_and_default(self):
        config = object()
        for options, expected in (([], "full"), (["--tool-profile", "core"], "core"), (["--tool-profile", "full"], "full")):
            with (self.subTest(options=options), patch("sys.argv", ["server.py", "serve", *options]),
                  patch.object(cli.os, "umask"), patch.object(cli, "load_config", return_value=config),
                  patch.object(MCP, "run", autospec=True) as serve):
                cli.main()
                frontend = serve.await_args.args[0]
                self.assertIs(frontend.config, config)
                self.assertEqual(frontend.profile, expected)

    def test_invalid_profile_and_profile_on_other_command_are_parse_errors(self):
        for args in (["serve", "--tool-profile", "tiny"], ["call", "codex_queue", "--tool-profile", "core"]):
            with (self.subTest(args=args), patch("sys.argv", ["server.py", *args]),
                  redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit) as error):
                cli.main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn("--tool-profile", stderr.getvalue())


async def request(adapter, version, method, params=None, *, capabilities=None):
    params = dict(params or {})
    if version == MCP_MODERN_VERSION:
        params["_meta"] = {META_VERSION: version, META_CAPABILITIES: capabilities or {}}
    await adapter.handle({"jsonrpc": "2.0", "id": method, "method": method, "params": params})
    return adapter.write.await_args.args[0]


class ToolProfileTest(unittest.IsolatedAsyncioTestCase):
    async def test_discovery_and_catalog_for_every_profile_and_revision(self):
        pinned_tools = json.loads((FIXTURES / CATALOG_FIXTURE).read_text(encoding="utf-8"))["tools"]
        for version in MCP_VERSIONS:
            fixture = json.loads((FIXTURES / f"mcp-{version}.json").read_text(encoding="utf-8"))
            results = {frame["message"]["id"]: frame["message"]["result"] for frame in fixture["messages"]
                       if frame["direction"] == "outbound" and "result" in frame["message"]}
            modern = version == MCP_MODERN_VERSION
            handshake = results["discover" if modern else "initialize"]
            catalog = results["tools"]
            if modern:
                for result in (handshake, catalog):
                    result["_meta"][META_SERVER]["version"] = __version__
            else:
                handshake["serverInfo"]["version"] = __version__
            reference = catalog["tools"]
            self.assertEqual(reference["$fixture"], CATALOG_FIXTURE)
            catalog["tools"] = [{k: v for k, v in t.items() if k not in reference.get("omit", [])} for t in pinned_tools]
            full, core = tools.tool_catalog(version), catalog_for(version, "core")
            self.assertEqual(catalog["tools"], full)
            self.assertEqual(handshake["instructions"], mcp_presentation.INSTRUCTIONS)
            compare_profiles(self, full, core)
            self.assertEqual(len(full), 34)
            self.assertEqual({t["name"] for t in core}, CORE_NAMES)
            for options in ((), ("full",), ("core",)):
                with self.subTest(version=version, profile=options):
                    adapter = MCP(None, *options)
                    adapter.write = AsyncMock()
                    if modern:
                        greeting = await request(adapter, version, "server/discover")
                    else:
                        greeting = await request(adapter, version, "initialize", {"protocolVersion": version,
                            "clientInfo": {"name": "profile-test", "version": "1"}, "capabilities": {}})
                        adapter.ready = True
                    listing = (await request(adapter, version, "tools/list"))["result"]
                    if options == ("core",):
                        self.assertEqual(greeting["result"], {**handshake, "instructions": mcp_presentation.CORE_INSTRUCTIONS})
                        self.assertEqual(listing, {**catalog, "tools": core})
                        text = json.dumps(listing["tools"])
                        self.assertEqual(text, json.dumps(core))
                        # codex_version is a field in the status output schema.
                        fields = {"codex_version"} if version >= "2025-06-18" else set()
                        self.assertEqual(set(re.findall(r"\bcodex_\w+\b", text)), CORE_NAMES | fields)
                        self.assertNotIn("profile_request", text)
                    else:
                        self.assertEqual(greeting["result"], handshake)
                        self.assertEqual(greeting["result"]["instructions"], mcp_presentation.INSTRUCTIONS)
                        self.assertEqual(listing, catalog)
                        self.assertEqual(listing["tools"], full)
                    error = (await request(adapter, version, "tools/list", {"cursor": "another-page"}))["error"]
                    self.assertEqual((error["code"], error["message"]), (-32602, "No tools/list cursor is available"))

    def test_filtered_list_is_separate_and_unknown_profiles_are_rejected(self):
        full = tools.tool_catalog(MCP_MODERN_VERSION)
        self.assertIs(catalog_for(MCP_MODERN_VERSION, "full"), full)
        core = catalog_for(MCP_MODERN_VERSION, "core")
        self.assertIsNot(core, full)
        core.clear()
        self.assertEqual(len(full), 34)
        self.assertEqual(len(catalog_for(MCP_MODERN_VERSION, "core")), 17)
        for lookup in (lambda: MCP(None, "tiny"), lambda: catalog_for(MCP_MODERN_VERSION, "tiny"),
                       lambda: mcp_presentation.instructions_for("tiny")):
            with self.assertRaises(ValueError):
                lookup()

    def test_core_instructions_give_a_handoff_without_invoking_hidden_tools(self):
        text = " ".join(mcp_presentation.instructions_for("core").split())
        self.assertEqual(set(re.findall(r"\bcodex_\w+\b", text)), CORE_NAMES)
        self.assertIn(RESTART, text)
        self.assertIn("Refresh its cached tools", text)
        self.assertIn("leave the requested operation pending", text)
        self.assertIn("Never infer approval from silence", text)
        self.assertIn("Reuse only with identical arguments", text)
        self.assertIn("codex_resume and inspect codex_history before more work", text)

    async def test_visible_calls_keep_their_results_and_modern_tasks_route(self):
        args = {"task_id": "task", "mode": "follow_up", "prompt": "follow up", "operation_id": "continue"}
        normalized = tools.arguments("codex_send", args)
        task_capabilities = {"extensions": {MCP_TASKS_EXTENSION: {}}}
        for version, caps in [*((v, {}) for v in MCP_VERSIONS), (MCP_MODERN_VERSION, task_capabilities)]:
            module = "codex_local_mcp.mcp_modern" if version == MCP_MODERN_VERSION else "codex_local_mcp.mcp"
            broker_result = {"resultType": "task", "taskId": "execution"} if caps else {"task_id": "task"}
            replies = []
            for profile in ("full", "core"):
                with (self.subTest(version=version, caps=caps, profile=profile),
                      patch(module + ".ensure_broker", new_callable=AsyncMock) as ensure,
                      patch(module + ".rpc", AsyncMock(return_value=broker_result)) as rpc):
                    adapter = MCP(None, profile)
                    adapter.version, adapter.ready, adapter.write = version, True, AsyncMock()
                    reply = await request(adapter, version, "tools/call", {"name": "codex_send", "arguments": args}, capabilities=caps)
                    replies.append(reply["result"])
                    ensure.assert_awaited_once_with(None)
                    if caps:
                        rpc.assert_awaited_once_with(None, "mcp_tasks", name="create", args={"name": "codex_send", "arguments": normalized})
                    else:
                        rpc.assert_awaited_once_with(None, "tool", name="codex_send", args=normalized)
            self.assertEqual(replies[0], replies[1])

    async def test_shared_tools_send_the_same_arguments_and_results_in_both_profiles(self):
        from tests.test_mcp_errors import call
        task = {"task_id": "T"}
        keyed = {**task, "operation_id": "K"}
        examples = {
            "codex_status": {}, "codex_projects": {"action": "select", "path": "/work/project"},
            "codex_models": {}, "codex_list": {}, "codex_get": {**task, "view": "result", "turn_id": "U"},
            "codex_start": {"project_id": "P", "prompt": "Go", "skills": ["test"], "operation_id": "K"},
            "codex_send": {**keyed, "prompt": "Adjust", "mode": "steer", "expected_turn_id": "U", "skills": ["test"]},
            "codex_interrupt": {**keyed, "expected_turn_id": "U"}, "codex_resume": keyed,
            "codex_events": {**task, "include_descendants": False, "view": "outcome", "cursors": {"T": "opaque"}},
            "codex_history": {**task, "kind": "items", "turn_id": "U", "cursor": "native"},
            "codex_requests": task, "codex_review_request": {"pending_request_id": "R", "mode": "details"},
            "codex_respond": {"pending_request_id": "R", "response": {"text": "Use SQLite"}},
            "codex_subagents": task, "codex_delegate": {**keyed, "prompt": "Delegate testing"}, "codex_diff": task,
        }
        self.assertEqual(examples.keys(), CORE_NAMES)
        for version in MCP_VERSIONS:
            for name, values in examples.items():
                with self.subTest(version=version, name=name):
                    seen = []

                    async def exchange(config, method, *, name, args):
                        seen.append((method, name, args))
                        return {"id": "T", "status": "test"}

                    replies = []
                    for profile in ("full", "core"):
                        reply, starts, calls = await call(version, {"name": name, "arguments": values},
                                                          profile=profile, exchange=exchange)
                        self.assertEqual((starts, calls), (1, 1))
                        self.assertIs(reply["result"]["isError"], False)
                        replies.append(reply)
                    self.assertEqual(seen, [("tool", name, tools.arguments(name, values))] * 2)
                    self.assertEqual(*replies)

    async def test_hidden_calls_and_unknown_names_never_reach_the_broker(self):
        for version, caps in ((MCP_VERSIONS[0], {}), (MCP_MODERN_VERSION, {}),
                              (MCP_MODERN_VERSION, {"extensions": {MCP_TASKS_EXTENSION: {}}})):
            module = "codex_local_mcp.mcp_modern" if version == MCP_MODERN_VERSION else "codex_local_mcp.mcp"
            with (patch(module + ".ensure_broker", new_callable=AsyncMock) as ensure,
                  patch(module + ".rpc", new_callable=AsyncMock) as rpc):
                for profile in ("full", "core"):
                    adapter = MCP(None, profile)
                    adapter.version, adapter.ready, adapter.write = version, True, AsyncMock()
                    with self.subTest(version=version, caps=caps, profile=profile):
                        reply = await request(adapter, version, "tools/call", {"name": "codex_unknown"}, capabilities=caps)
                        error = reply["error"]
                        self.assertEqual((error["code"], error["message"], error["data"]["error"]["code"]),
                                         (-32602, "Unknown tool", "invalid_arguments"))
                    if profile == "core":
                        for name in sorted(set(tools.BY_NAME) - CORE_NAMES):
                            with self.subTest(version=version, caps=caps, tool=name):
                                # Valid for both hidden Tasks creators (review and compact).
                                args = {"task_id": "task", "operation_id": "hidden"}
                                reply = await request(adapter, version, "tools/call", {"name": name, "arguments": args}, capabilities=caps)
                                message = f"Tool {name} is not available in the core tool profile. {RESTART}"
                                self.assertEqual(reply["error"], {"code": -32602, "message": message, "data": {
                                    "result_version": 1, "ok": False, "error": {"code": "tool_not_in_profile",
                                    "message": message, "retryable": False, "uncertain": False, "ids": {}, "next_steps": [RESTART]}}})
                ensure.assert_not_awaited()
                rpc.assert_not_awaited()
