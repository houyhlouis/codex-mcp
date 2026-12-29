"""Bridge-owned proposal references must be executable, passive and profile-specific."""

import asyncio
import hashlib
import json
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock, patch

from codex_local_mcp import catalog_routes, mcp, mcp_modern, queries, tools
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.profiles import ToolProfile, catalog_for
from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution
from codex_local_mcp.security import BridgeError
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
                host = mcp.MCP(self.cfg, profile)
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
        budget = min(tools.result_size(catalog_routes.present_result(INBOX, pair, "v0.4-full")) for pair in pairs) - 1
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
