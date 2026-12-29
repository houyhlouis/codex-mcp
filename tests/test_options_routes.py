"""Canonical option selectors, legacy ownership and intact discovery data."""

import io
import json
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from codex_local_mcp import cli, tools
from codex_local_mcp.catalog_routes import frontend_call, present_result, public_route
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.mcp_presentation import instructions_for
from codex_local_mcp.profiles import ToolProfile
from codex_local_mcp.result_contracts import output_schema
from codex_local_mcp.results import result_envelope, result_size
from codex_local_mcp.security import BridgeError
from tests.test_catalog_delivery import listing
from tests.test_mcp_errors import call
from tests.test_result_contract import Draft202012Validator, check_schema
from tests.test_service import ServiceHarness


OPTIONS = "codex_options"
MODELS, SKILLS, CAPABILITIES = "codex_models", "codex_skills", "codex_capabilities"
ROUTES = {"models": MODELS, "skills": SKILLS, "capabilities": CAPABILITIES}
TASK = {"task_id": "T"}
SCOPES = (TASK, {"project_id": "P"}, {"workdir": "/workspace/雪"})
CONTROLS = {"native_methods": {}, "permission_profiles": {"error": {"code": "unsupported_capability"}},
            "os_process_check": {}, "compatibility": {}, "can_accept_direct_input": None}


class OptionRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def test_all_live_profiles_expose_exactly_their_own_read_choices(self):
        for profile in ToolProfile:
            for revision in MCP_VERSIONS:
                with self.subTest(profile=profile, revision=revision):
                    frame, raw = await listing(profile, revision, raw=True)
                    catalog = {d["name"]: d for d in frame["result"]["tools"]}
                    old = set(ROUTES.values())
                    if profile.legacy:
                        self.assertNotIn(OPTIONS, catalog)
                        self.assertEqual(old & catalog.keys(), old if profile.base == "full" else {MODELS})
                        continue
                    for name in old:
                        self.assertNotIn(name.encode(), raw)
                        self.assertNotIn(name, instructions_for(profile))
                    schema = catalog[OPTIONS]["inputSchema"]
                    self.assertIs(catalog[OPTIONS]["annotations"]["readOnlyHint"], True)
                    self.assertEqual(schema["required"], ["kind"])
                    self.assertEqual(schema["properties"]["kind"]["enum"], list(ROUTES))
                    for kind, target in ROUTES.items():
                        op, selector = public_route(target, None, profile)
                        self.assertEqual((op.name, selector), (OPTIONS, kind))
                    examples = [("models", {}, {"limit": 100}), ("models", TASK, {**TASK, "limit": 100}),
                                ("capabilities", TASK, TASK)]
                    for limit in (1, 200):
                        page = {"limit": limit, "cursor": "x" * 100000}
                        examples.append(("models", page, page))
                    for scope in SCOPES:
                        examples.append(("skills", scope, {**scope, "force_reload": False}))
                        refresh = {**scope, "force_reload": True}
                        examples.append(("skills", refresh, refresh))
                    for kind, args, expected in examples:
                        supplied = {"kind": kind, **args}
                        check_schema(supplied, schema)
                        self.assertEqual(frontend_call(OPTIONS, supplied, profile), (ROUTES[kind], expected))

    async def test_mixed_or_missing_choice_and_legacy_scope_changes_fail_before_broker(self):
        invalid = [{}, TASK, {"kind": "other"}, {"kind": None}, {"kind": "skills"}, {"kind": "capabilities"}]
        for extra in ({"limit": 0}, {"limit": 201}, {"limit": True}, {"cursor": ""}, {"cursor": "x" * 100001},
                      {"operation_id": "K"}, {"request_id": "K"}, {"force_reload": False}, {"task_id": ""},
                      {"provider": "foreign"}, {"model_provider": "foreign"}, {"modelProvider": "foreign"}, *SCOPES[1:]):
            invalid.append({"kind": "models", **extra})
        for extra in ({"limit": 100}, {"cursor": "C"}, {"force_reload": 1}, {"skills": ["name"]},
                      {"project_id": "P"}, {"workdir": "/workspace"}):
            invalid.append({"kind": "skills", **TASK, **extra})
        for extra in ({"workdir": "relative"}, {"project_id": "P", "workdir": "/workspace"}, {"task_id": ""}):
            invalid.append({"kind": "skills", **extra})
        for extra in ({"limit": 100}, {"cursor": "C"}, {"force_reload": False}, {"project_id": "P"},
                      {"workdir": "/workspace"}, {"approval_mode": "ask"}):
            invalid.append({"kind": "capabilities", **TASK, **extra})
        schema = tools.BY_NAME[OPTIONS]["inputSchema"]
        independent = Draft202012Validator(schema) if Draft202012Validator else None
        for values in invalid:
            with self.subTest(fields=list(values), kind=values.get("kind")):
                with self.assertRaises(BridgeError):
                    tools.validate(values, schema)
                if independent:
                    self.assertFalse(independent.is_valid(values))
        for version in MCP_VERSIONS:
            for profile in ToolProfile:
                if profile.legacy:
                    cases = [(OPTIONS, {"kind": "models"})]
                    cases.append((MODELS, TASK))
                    cases.extend((SKILLS, scope) for scope in SCOPES[1:])
                    cases.append((SKILLS, {**TASK, "workdir": "/workspace"}))
                else:
                    cases = [(OPTIONS, args) for args in invalid]
                    cases.extend(((MODELS, {}), (SKILLS, TASK), (CAPABILITIES, TASK)))
                for name, args in cases:
                    with self.subTest(profile=profile, version=version, name=name, fields=list(args)):
                        frame, starts, sends = await call(version, {"name": name, "arguments": args}, profile=profile)
                        self.assertEqual((starts, sends), (0, 0))
                        failure = frame["error"]["data"] if "error" in frame else json.loads(frame["result"]["content"][0]["text"])
                        code = "tool_not_in_profile" if name == SKILLS and profile is ToolProfile.V04_CORE else "invalid_arguments"
                        self.assertEqual(failure["error"]["code"], code)

    def test_results_retain_nullable_flags_but_reject_mixed_controls_and_duplicate_names(self):
        variants = {"models": {"data": [{"id": "M"}], "nextCursor": None},
                    "skills": {"data": [], "scope": {"workdir": "/work"}, "enabled_skills": ["a"], "force_reload": False},
                    "capabilities": CONTROLS}
        for expanded in (False, True):
            schema = output_schema(OPTIONS, expanded=expanded)
            independent = Draft202012Validator(schema) if Draft202012Validator else None
            for kind, fields in variants.items():
                body = result_envelope({"kind": kind, **fields})
                check_schema(body, schema)
                invalid = [{k: v for k, v in body.items() if k != "kind"}]
                invalid.extend({**body, "kind": other} for other in variants if other != kind)
                invalid.extend({**body, **v} for k, v in variants.items() if k != kind)
                if kind == "skills":
                    invalid.extend({**body, "enabled_skills": names} for names in (["a", "a"], [""], [None]))
                if kind == "capabilities":
                    check_schema({**body, "can_accept_direct_input": False}, schema)
                    invalid.append({**body, "can_accept_direct_input": 0})
                for bad in invalid:
                    with self.subTest(expanded=expanded, kind=kind, fields=list(bad)):
                        with self.assertRaises(BridgeError):
                            tools.validate(bad, schema)
                        if independent:
                            self.assertFalse(independent.is_valid(bad))

    async def test_budget_keeps_every_selectable_field_and_native_cursor_or_fails_explicitly(self):
        long = "雪" * 8192
        model = {"id": "M" * 4096, "model": "model", "defaultReasoningEffort": "low", "isDefault": True,
                 "supportedReasoningEfforts": [{"reasoningEffort": "low"}], "serviceTiers": [{"id": "tier"}]}
        native = {"name": "name" * 2048, "enabled": True, "scope": "user", "path": "/work/skill"}
        for kind, fields, args in (
            ("models", {"data": [model, {**model, "id": "B"}], "nextCursor": "token" * 500}, {}),
            ("skills", {"data": [{"cwd": "/work", "skills": [native]}], "scope": {"workdir": "/work"},
                        "enabled_skills": [native["name"]], "force_reload": False}, TASK),
            ("capabilities", CONTROLS, TASK),
        ):
            name = ROUTES[kind]
            backend = AsyncMock(return_value=fields)
            service = SimpleNamespace(**{kind: backend})
            original = result_envelope(fields)
            budget = result_size(present_result(name, original, "full", tools.arguments(name, args)))
            with self.subTest(kind=kind), patch.object(tools, "RESULT_BUDGET", budget):
                self.assertEqual(await tools.dispatch(service, name, args), original)
                # The internal response fits, but the new kind must also fit.
                with patch.object(tools, "RESULT_BUDGET", budget - 1), self.assertRaises(BridgeError) as error:
                    await tools.dispatch(service, name, args)
                self.assertEqual(error.exception.code, "result_too_large")
                self.assertTrue(error.exception.next_steps)
                if kind == "capabilities":
                    continue
                if kind == "models":
                    page = [{**model, "description": long}, fields["data"][1]]
                    path = "/data/0/description"
                else:
                    page = [{"cwd": "/work", "skills": [{**native, "description": long}]}]
                    path = "/data/0/skills/0/description"
                backend.return_value = {**fields, "data": page}
                with patch.object(tools, "RESULT_BUDGET", budget + 3000):
                    reply = await tools.dispatch(service, name, args)
                self.assertTrue(reply["truncated"])
                self.assertEqual(reply["truncated_fields"], [path])
                shown = reply["data"][0] if kind == "models" else reply["data"][0]["skills"][0]
                self.assertEqual(shown.pop("description"), long[:256])
                self.assertEqual({key: reply[key] for key in fields}, fields)
                self.assertEqual((page[0] if kind == "models" else page[0]["skills"][0])["description"], long)


class OptionCliTest(ServiceHarness):
    async def test_unusable_model_cursors_do_not_escape_to_any_supported_client(self):
        await self.service.ensure_backend(passive=True)
        native = self.service.backend.process
        sent = []

        def reply(data):
            request = json.loads(data)
            sent.append(request["method"])
            result = {"config/read": {"config": {"model_provider": "test"}},
                      "configRequirements/read": {"requirements": None},
                      "model/list": {"data": [], "nextCursor": token}}[request["method"]]
            response = {"id": request["id"], "result": result}
            native.stdout.feed_data((json.dumps(response) + "\n").encode("utf-8"))

        async def exchange(config, method, *, name, args):
            self.assertEqual((method, name), ("tool", MODELS))
            return await tools.dispatch(self.service, name, args)

        with (patch.object(native.stdin, "write", reply), patch.object(cli, "ensure_broker"),
              patch.object(cli, "rpc", side_effect=exchange)):
            for profile in ToolProfile:
                name = MODELS if profile.legacy else OPTIONS
                values = {} if profile.legacy else {"kind": "models"}
                for token in ("password=PRIVATE", False):
                    for version in MCP_VERSIONS:
                        with self.subTest(profile=profile, version=version, cursor_type=type(token)):
                            frame, _, _ = await call(version, {"name": name, "arguments": values},
                                                     profile=profile, exchange=exchange)
                            result = frame["result"]
                            self.assertTrue(result["isError"])
                            value = json.loads(result["content"][0]["text"])
                            if version >= "2025-06-18":
                                self.assertEqual(result["structuredContent"], value)
                            error = value["error"]
                            self.assertEqual(error["code"], "native_protocol_incompatible")
                            self.assertIn("without a cursor", error["next_steps"][0])
                            self.assertNotIn("PRIVATE", str(frame))
                            self.assertNotIn("[REDACTED]", str(frame))
                    cmd = SimpleNamespace(command="call", config=str(self.config_file), tool_profile=profile,
                                          tool=name, args=json.dumps(values))
                    with redirect_stdout(io.StringIO()) as out, self.assertRaises(BridgeError) as caught:
                        await cli.execute(cmd)
                    self.assertEqual(out.getvalue(), "")
                    self.assertEqual(str(caught.exception), error["message"])
            self.assertEqual(sent, ["config/read", "configRequirements/read", "model/list"]
                             * (len(ToolProfile) * 2 * (len(MCP_VERSIONS) + 1)))

    async def test_profile_selection_precedes_startup_and_only_projects_the_returned_scope(self):
        async def exchange(config, method, *, name, args):
            self.assertEqual(method, "tool")
            return await tools.dispatch(self.service, name, args)

        async def run(profile, name, **values):
            command = SimpleNamespace(command="call", config=str(self.config_file), tool_profile=profile,
                                      tool=name, args=json.dumps(values))
            with redirect_stdout(io.StringIO()) as stdout:
                await cli.execute(command)
            return json.loads(stdout.getvalue())

        workdir = str(self.root)
        with patch.object(cli, "ensure_broker") as start, patch.object(cli, "rpc", side_effect=exchange) as rpc:
            for profile, name, fields in (("v0.4-core", SKILLS, TASK), ("v0.4-full", SKILLS, {"workdir": workdir}),
                                          ("core", MODELS, {}), ("full", OPTIONS, {"kind": "capabilities"})):
                with self.subTest(profile=profile), self.assertRaises(BridgeError):
                    await run(profile, name, **fields)
            start.assert_not_awaited()
            rpc.assert_not_awaited()
            for profile in ("core", "full"):
                result = await run(profile, OPTIONS, kind="skills", workdir=workdir)
                self.assertEqual(result["scope"], {"workdir": workdir})
                self.assertEqual(result["enabled_skills"], ["fixture-skill"])
                self.assertEqual(result["kind"], "skills")
            current = await run("core", OPTIONS, kind="models", limit=1)
            for profile in ("v0.4-core", "v0.4-full"):
                previous = await run(profile, MODELS, limit=1)
                self.assertNotIn("kind", previous)
                self.assertEqual(current, {**previous, "kind": "models", "next_reads": [{
                    "tool": OPTIONS, "unit": "cursor",
                    "arguments": {"kind": "models", "cursor": previous["nextCursor"], "limit": 1}}]})
            self.assertEqual(self.service.projects()["projects"], [])
            self.assertEqual(self.service.list_tasks()["tasks"], [])
            self.assertEqual(list(self.root.iterdir()), [])
