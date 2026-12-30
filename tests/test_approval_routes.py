"""Bridge-owned proposal references must be executable, passive and profile-specific."""

import asyncio
import hashlib
import json
import unittest
from copy import deepcopy
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from codex_local_mcp.profiles import ToolProfile as LiveProfile
from codex_local_mcp import approval_routes, mcp, mcp_call, mcp_modern, queries, results, tools
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
from tests.history import ToolProfile, catalog_for, catalog_routes
from tests.history.transport import MCP, archived_frontend
from tests import test_prompt_adapters, test_response_budget
from tests.test_mcp_errors import call
from tests.test_mcp_modern import FORM_CAPS, TASK_CAPS
from tests.test_service import ServiceHarness
from tests.test_tool_profiles import request


REVIEW = "codex_review_request"
INBOX = "codex_requests"
PROMPT = "codex_prompt_human"
PENDING = "codex-local-mcp/pendingRequests"


def link(profile, identity, **extra):
    return {"detail_tool": REVIEW if profile.legacy else INBOX,
            "detail_arguments": {"mode" if profile.legacy else "view": "details",
                                 "pending_request_id": identity, **extra}}


class ApprovalReferencesTest(unittest.TestCase):
    def test_rendered_budget_includes_each_profiles_preserved_fields(self):
        for kind in approval_routes.TEMPLATES:
            for fields in ({}, {"next_reads": [{"unit": "characters", "arguments": {"offset": 1}}] * 12}):
                summary = tools.request_summary({"id": 'R"界', "task_id": "T", "kind": kind, "params": {}})
                summary.update(fields)
                before = deepcopy(summary)
                rendered = [approval_routes.link(summary, profile) for profile in LiveProfile]
                self.assertEqual(tools.result_size(approval_routes.largest_link(summary)),
                                 max(map(tools.result_size, rendered)))
                with patch.object(approval_routes, "ToolProfile", ToolProfile):
                    historical = [catalog_routes.link(summary, profile) for profile in ToolProfile]
                    largest = approval_routes.largest_rendering(summary, lambda p: catalog_routes.link(summary, p))
                    self.assertEqual(tools.result_size(largest), max(map(tools.result_size, historical)))
                self.assertEqual(summary, before)

    def test_any_profile_can_own_the_longest_route_without_changing_a_stored_identity(self):
        summary = tools.request_summary({"id": "R", "kind": "command_approval", "params": {}})
        original = deepcopy(summary)
        for longest in ToolProfile:
            def route(name, mode, profile):
                operation, selector = catalog_routes.public_route(name, mode, profile)
                if profile == longest and mode == "details":
                    # A dedicated read has no selector and can have a longer
                    # rendered name than a combined inbox and prompt.
                    return replace(operation, name="codex_" + "x" * 400, field=None), None
                return operation, selector

            with patch.object(approval_routes, "public_route", route):
                expected = catalog_routes.link(summary, longest)
                self.assertEqual(expected["detail_arguments"], {"pending_request_id": "R"})
                if longest.legacy:
                    with patch.object(approval_routes, "ToolProfile", ToolProfile):
                        self.assertEqual(approval_routes.largest_rendering(
                            summary, lambda p: catalog_routes.link(summary, p)), expected)
                else:
                    self.assertEqual(approval_routes.largest_link(summary), expected)
            self.assertEqual(summary, original)
            self.assertEqual(summary["detail_tool"], REVIEW)
            prompt, _ = catalog_routes.public_route(REVIEW, "prompt", longest)
            if longest.legacy:
                with archived_frontend():
                    self.assertIn(prompt.name, mcp_call.PROMPTS)
            else:
                self.assertIn(prompt.name, mcp_call.PROMPTS)

    def test_only_owned_slots_change_in_snapshots_plans_and_protocol_replies(self):
        opaque = {"detail_tool": REVIEW, "id": "not-a-link", "pending_request_id": "not-a-link",
                  "pending_requests": [{"id": "not-a-request", "detail_tool": REVIEW}],
                  "next_steps": ["codex_review_request"], "detail_arguments": {"mode": "prompt"}}
        summary = tools.request_summary({"id": "R", "task_id": "T", "kind": "parent_question", "params": opaque})
        snapshot = {**opaque, "id": "T", "status": "waiting", "view": "default", "pending_requests": [summary],
                    "workspace_claims": [opaque], "summary": REVIEW, "result": opaque}
        node = {"pending_requests": [summary], "error": opaque, "result_ref": opaque}
        plan = {"nodes": [node], "spec": {"nodes": [node]}, "decision": opaque}
        original = deepcopy((snapshot, plan))
        for profile in ToolProfile:
            shown = {**summary, **link(profile, "R")}
            if not profile.legacy:
                shown.update(response_tool="codex_respond",
                             response_template={"pending_request_id": "R", "response": {"text": ""}})
            for operation in ("codex_start", "codex_send", "codex_delegate", "codex_resume", "codex_interrupt",
                              "codex_get", "codex_review", "codex_rename", "codex_archive", "codex_settings",
                              "codex_fork", "codex_compact", "codex_sessions"):
                self.assertEqual(catalog_routes.present_result(operation, snapshot, profile),
                                 {**snapshot, "pending_requests": [shown]})
            self.assertEqual(catalog_routes.present_result("codex_queue", snapshot, profile, {"action": "start"}),
                             {**snapshot, "pending_requests": [shown]})
            for action in ("list", "add", "update", "reorder", "delete"):
                self.assertIs(catalog_routes.present_result("codex_queue", snapshot, profile, {"action": action}), snapshot)
            for operation in ("codex_history", "codex_diff", "codex_usage", "codex_models"):
                self.assertIs(catalog_routes.present_result(operation, snapshot, profile), snapshot)
            for view in ("artifact", "result", "permissions"):
                evidence = {**snapshot, "view": view}
                self.assertIs(catalog_routes.present_result("codex_get", evidence, profile), evidence)
            self.assertEqual(catalog_routes.present_result("codex_plans", plan, profile),
                             {**plan, "nodes": [{**node, "pending_requests": [shown]}]})
            journal = {"pending_requests": [summary], "events": [{"data": snapshot}], "outcomes": [opaque]}
            self.assertEqual(catalog_routes.present_result("codex_events", journal, profile),
                             {**journal, "pending_requests": [shown]})
            fallback = {"resultType": "complete", **tools.tool_result(snapshot)}
            rendered = catalog_routes.present_protocol(fallback, profile)
            self.assertEqual(rendered["structuredContent"], {**snapshot, "pending_requests": [shown]})
            self.assertEqual(json.loads(rendered["content"][0]["text"]), rendered["structuredContent"])
            self.assertEqual(fallback["structuredContent"], snapshot)
            form = {"resultType": "input_required", "requestState": REVIEW, "inputRequests": {"f": opaque}}
            self.assertIs(catalog_routes.present_protocol(form, profile), form)
        self.assertEqual(original, (snapshot, plan))

    def test_only_registered_error_advice_is_routed_even_after_partial_delivery(self):
        prefix = ["Use tasks/get for outstanding inputs. Do not resend the batch.",
                  "Inspect codex_requests and codex_events before retrying. Earlier input responses may already have been sent."]
        for code in ("invalid_response", "stale_proposal", "person_review_required", "human_review_required"):
            error = BridgeError("native codex_review_request", code=code, uncertain=True)
            error.next_steps[:0] = prefix
            original = tools.error_envelope(error)
            before = deepcopy(original)
            for profile in ToolProfile:
                shown = catalog_routes.present_failure(original, profile)["error"]
                if code in ("invalid_response", "stale_proposal"):
                    target = "codex_review_request mode=details" if profile.legacy else "codex_requests view=details"
                else:
                    target = "codex_review_request mode=prompt" if profile.legacy else "codex_prompt_human"
                self.assertIn(target, shown["next_steps"][-1])
                self.assertEqual(shown["next_steps"][:-1], prefix)
                self.assertEqual({**shown, "next_steps": before["error"]["next_steps"]}, before["error"])
                custom = tools.error_envelope(BridgeError("untouched", code=code, next_steps=["native codex_review_request"]))
                self.assertIs(catalog_routes.present_failure(custom, profile), custom)
            self.assertEqual(original, before)


class LiveApprovalReferencesTest(ServiceHarness):
    exchange = test_prompt_adapters.PromptAdapterTest.exchange
    proposal = test_response_budget.ResponseBudgetTest.proposal

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.manager = ProtocolTasks(self.service)

    async def invoke(self, profile, version, name, args, *, caps=FORM_CAPS, failure=False):
        frame, starts, sends = await call(version, {"name": name, "arguments": args},
            profile=profile, caps=caps, exchange=self.exchange)
        self.assertEqual((starts, sends), (1, 1), frame)
        result = frame["result"]
        self.assertIs(result["isError"], failure, result)
        self.assertNotIn("requestState", result)
        body = json.loads(result["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(body, result["structuredContent"])
        return body

    async def test_inbox_status_events_and_task_links_never_prompt_or_change_proposal_bytes(self):
        task = await self.start_task("hold")
        proposal = await self.proposal(task, 'codex_review_request 界"\\\n' * 250)
        identity = proposal["id"]
        changes = self.store.db.total_changes
        with (patch.object(mcp, "review_form") as legacy, patch.object(self.manager, "plan") as modern,
              patch.object(self.service.backend, "respond") as answer):
            for profile in ToolProfile:
                for version in MCP_VERSIONS:
                    with self.subTest(profile=profile, version=version):
                        schemas = {d["name"]: d["inputSchema"] for d in catalog_for(version, profile)}
                        for name, args in ((INBOX, {}), ("codex_status", {}), ("codex_get", {"task_id": task["id"]}),
                                           ("codex_events", {"after": self.store.highwater()}),
                                           ("codex_events", {"view": "outcome", "task_id": task["id"]})):
                            value = await self.invoke(profile, version, name, args)
                            summary, = value["requests" if name == INBOX else "pending_requests"]
                            self.assertEqual(summary["detail_tool"], link(profile, identity)["detail_tool"])
                            self.assertEqual(summary["detail_arguments"], link(profile, identity)["detail_arguments"])
                        target, values = summary["detail_tool"], summary["detail_arguments"]
                        tools.validate(values, schemas[target])
                        first = await self.invoke(profile, version, target, {**values, "limit": 512})
                        self.assertEqual(first["detail_offset"], 0)
                        self.assertEqual(first["detail_arguments"], {**values, "offset": first["next_offset"]})
                        tools.validate(first["detail_arguments"], schemas[first["detail_tool"]])
                        last = await self.invoke(profile, version, first["detail_tool"], first["detail_arguments"])
                        self.assertEqual(last["detail_offset"], first["next_offset"])
                        self.assertIsNone(last["next_offset"])
                        text = first["detail"] + last["detail"]
                        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), first["detail_sha256"])
                        self.assertEqual(first["detail_sha256"], last["detail_sha256"])
                        self.assertEqual(json.loads(text), proposal)
            legacy.assert_not_called()
            modern.assert_not_called()
            answer.assert_not_awaited()
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_task_forms_and_pending_prompt_fallback_use_the_right_link(self):
        project = self.service.projects("create", str(self.root / "approval"))
        created = await self.manager.create("codex_start", {"project_id": project["id"], "prompt": "approval",
                                                            "operation_id": "task"})
        handle = created["taskId"]
        task = read_execution(self.store, handle)["bridge_task_id"]
        pending, = (await self.until(task, ("waiting",)))["pending_requests"]
        identity = pending["id"]
        for profile in ToolProfile:
            with self.subTest(profile=profile):
                host = MCP(self.cfg, profile)
                host.write = AsyncMock()
                with (patch.object(mcp_modern, "ensure_broker"), patch.object(mcp_modern, "rpc", self.exchange)):
                    for caps in (TASK_CAPS, FORM_CAPS):
                        reply = await request(host, MCP_MODERN_VERSION, "tasks/get", {"taskId": handle}, capabilities=caps)
                        value = reply["result"]
                        detail, = value["_meta"][PENDING]
                        expected = link(profile, identity)
                        self.assertEqual(detail["detail_tool"], expected["detail_tool"])
                        self.assertEqual(detail["detail_arguments"], expected["detail_arguments"])
                        self.assertEqual(value["status"], "input_required" if caps == FORM_CAPS else "working")
                        if caps == FORM_CAPS:
                            self.assertTrue(value["inputRequests"])
                        else:
                            self.assertNotIn("inputRequests", value)
                        self.assertIn("codex_review_request mode=details" if profile.legacy else "codex_requests view=details",
                                      value["statusMessage"])
                        if not profile.legacy:
                            self.assertNotIn(REVIEW, value["statusMessage"])
                args = {"pending_request_id": identity}
                fallback = await self.invoke(profile, MCP_MODERN_VERSION, REVIEW if profile.legacy else PROMPT,
                    {**args, "mode": "prompt"} if profile.legacy else args, caps={})
                self.assertEqual(fallback["status"], "pending")
                self.assertEqual(fallback["request"]["detail_arguments"], expected["detail_arguments"])
                self.assertEqual(fallback["request"]["detail_tool"], expected["detail_tool"])
                refused = await self.invoke(profile, MCP_MODERN_VERSION, "codex_respond",
                    {**args, "response": {"decision": "accept"}}, failure=True)
                self.assertEqual(refused["error"]["code"], "human_review_required")
                self.assertIn("codex_review_request mode=prompt" if profile.legacy else PROMPT,
                              refused["error"]["next_steps"][0])
        self.assertEqual(self.store.get("requests", identity)["status"], "pending")
        bindings = read_execution(self.store, handle)["inputs"]
        self.assertTrue(all(not binding["consumed"] for binding in bindings.values()))
        live, = [key for key, binding in bindings.items() if not binding.get("superseded")]
        self.assertEqual(live, detail["input_key"])
        self.assertEqual(bindings[live]["request_id"], identity)

    async def test_plan_nodes_return_four_profile_compatible_passive_details(self):
        project = self.service.projects("create", str(self.root / "plan"))
        spec = {"version": 1, "name": REVIEW, "nodes": [{"id": "start", "action": "start", "prompt": "approval",
                                                       "target": {"project_id": project["id"]}}]}
        plan = await tools.dispatch(self.service, "codex_plans", {"action": "submit", "spec": spec, "operation_id": "plan"})
        async with self.service.changed:
            await asyncio.wait_for(self.service.changed.wait_for(
                lambda: self.service.scheduler.inspect(plan["plan_id"])["nodes"][0]["pending_requests_total"] == 1), 10)
        for full, core in ((ToolProfile.FULL, ToolProfile.CORE), (ToolProfile.V04_FULL, ToolProfile.V04_CORE)):
            current = await self.invoke(full, MCP_MODERN_VERSION, "codex_plans",
                                        {"action": "inspect", "plan_id": plan["plan_id"]})
            self.assertEqual(current["spec"]["name"], REVIEW)
            summary, = current["nodes"][0]["pending_requests"]
            self.assertNotIn("params", summary)
            for profile in (full, core):
                page = await self.invoke(profile, MCP_MODERN_VERSION, summary["detail_tool"], summary["detail_arguments"])
                self.assertEqual(page["pending_request_id"], summary["id"])
                self.assertEqual(page["detail_offset"], 0)
        self.assertEqual(self.store.get("requests", summary["id"])["status"], "pending")

    async def test_inbox_cursor_budget_includes_added_arguments(self):
        task = await self.start_task("hold")
        for i in range(3):
            await self.proposal(task, "+ editable", item=str(i), rpc_id=9000 + i)
        initial = self.service.request_page()["requests"]
        self.assertEqual(len(initial), 3)
        # Timestamps can have different lengths. Every adjacent pair fits
        # before rendering, and even the shortest pair exceeds the limit after.
        pairs = [{"requests": initial[i:i + 2]} for i in range(len(initial) - 1)]
        budget = min(tools.result_size(catalog_routes.present_result(INBOX, pair, profile))
                     for pair in pairs for profile in ToolProfile) - 1
        self.assertLess(max(map(tools.result_size, pairs)), budget)
        for profile in ToolProfile:
            received, args = [], {}
            with patch.object(queries, "REQUEST_PAGE_BUDGET", budget):
                for _ in range(3):
                    page = await self.invoke(profile, MCP_MODERN_VERSION, INBOX, args)
                    entry, = page["requests"]
                    self.assertLessEqual(tools.result_size({"requests": [entry]}), budget)
                    received.append(entry["id"])
                    if not page["has_more"]:
                        break
                    args = {"cursor": page["next_cursor"]}
            self.assertEqual(received, [row["id"] for row in initial])
            self.assertFalse(page["has_more"])

    async def test_broker_checks_every_public_detail_route_before_returning_the_page(self):
        task = await self.start_task("hold")
        request = await self.proposal(task, "+ editable")
        args = {"request_id": request["id"], "mode": "details", "offset": 0, "limit": 32}
        page = await tools.dispatch(self.service, REVIEW, args)
        before = self.store.db.total_changes
        sizes = [tools.result_size(catalog_routes.present_result(REVIEW, page, profile, args)) for profile in ToolProfile]
        actual = catalog_routes.present_result
        for longest in ToolProfile:
            def present(name, result, profile, values):
                shown = actual(name, result, profile, values)
                return {**shown, "detail_tool": "codex_" + "x" * 4096} if longest == profile else shown

            with (patch.object(catalog_routes, "present_result", present),
                  patch.object(tools, "catalog_routes", catalog_routes),
                  patch.object(approval_routes, "ToolProfile", ToolProfile if longest.legacy else LiveProfile),
                  patch.object(tools, "RESULT_BUDGET", max(sizes) + 1)):
                with self.assertRaises(BridgeError) as rejected:
                    await tools.dispatch(self.service, REVIEW, args)
                self.assertEqual(rejected.exception.code, "result_too_large")
        self.assertEqual(self.store.db.total_changes, before)

    async def test_exact_escaped_inbox_boundary_and_single_encoding_of_shared_detail(self):
        task = await self.start_task("hold")
        for index in range(4):
            await self.proposal(task, '+ 界"\\\n' * 3000, item=str(index), rpc_id=9700 + index)
        entries = self.service.request_page()["requests"]
        budget = tools.result_size({"requests": [approval_routes.largest_link(row) for row in entries[:3]]})
        for allowed, count in ((budget, 3), (budget - 1, 2)):
            with (patch.object(queries, "REQUEST_PAGE_BUDGET", allowed),
                  patch.object(queries, "appended_size", wraps=queries.appended_size) as size):
                page = self.service.request_page()
                self.assertEqual(size.call_count, count + 1)
                self.assertEqual(page["requests"], entries[:count])
                self.assertTrue(page["has_more"])
            remaining = self.service.request_page(cursor=page["next_cursor"])
            self.assertEqual(remaining["requests"], entries[count:])
        with patch.object(results, "tool_result", wraps=results.tool_result) as encoded:
            page = await tools.dispatch(self.service, REVIEW, {"request_id": entries[0]["id"], "mode": "details"})
        self.assertGreater(len(page["detail"]), 10000)
        copies = [call.args[0]["detail"] for call in encoded.call_args_list if "detail" in call.args[0]]
        self.assertEqual(copies, [page["detail"]])

    async def test_first_oversized_rendered_request_rejects_without_advancing_any_cursor(self):
        task = await self.start_task("hold")
        for index in range(2):
            await self.proposal(task, "+ editable", item=str(index), rpc_id=9800 + index)
        rows = self.service.request_page()["requests"]
        self.assertEqual(len(rows), 2)
        cursor = None
        before = self.store.db.total_changes
        for row in rows:
            size = tools.result_size({"requests": [approval_routes.largest_link(row)]})
            self.assertLess(tools.result_size({"requests": [row]}), size)
            with patch.object(queries, "REQUEST_PAGE_BUDGET", size - 1):
                for checkpoint in (False, True):
                    with self.assertRaises(BridgeError) as rejected:
                        self.service.request_page(cursor=cursor, checkpoint=checkpoint)
                    self.assertEqual(rejected.exception.code, "result_too_large")
                    self.assertNotIn("next_cursor", rejected.exception.as_dict())
            # Retrying the exact same position at the boundary recovers the skipped row.
            with patch.object(queries, "REQUEST_PAGE_BUDGET", size):
                page = self.service.request_page(cursor=cursor)
            self.assertEqual(page["requests"], [row])
            cursor = page["next_cursor"]
        self.assertIsNone(cursor)
        self.assertEqual(self.store.db.total_changes, before)

    async def test_no_form_keys_issued_if_even_the_fallback_routes_cannot_fit(self):
        project = self.service.projects("create", str(self.root / "bounded-review"))
        handle = (await self.manager.create("codex_start", {"project_id": project["id"], "prompt": "approval",
                                                            "operation_id": "bounded-review"}))["taskId"]
        record = read_execution(self.store, handle)
        await self.until(record["bridge_task_id"], ("waiting",))
        before = read_execution(self.store, handle)
        with (patch("codex_local_mcp.protocol_tasks.RESULT_BUDGET", 2048),
              self.assertRaises(BridgeError) as rejected):
            await self.manager.get(handle, form=True)
        self.assertEqual(rejected.exception.code, "result_too_large")
        self.assertEqual(read_execution(self.store, handle), before)
        shown = await self.manager.get(handle, form=True)
        self.assertEqual(shown["status"], "input_required")
        self.assertEqual(len(shown["inputRequests"]), 1)
