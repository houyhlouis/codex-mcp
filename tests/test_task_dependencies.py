"""Exact native ownership, form lifetimes and batch decisions for MCP Tasks."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.protocol_tasks import ProtocolTasks, read_execution, update_execution, INPUT_HISTORY_LIMIT
from codex_local_mcp.security import BridgeError
from codex_local_mcp.store import Store
from codex_local_mcp.tools import arguments, dispatch
from tests.helpers import ControlledService, read_fake_history
from tests.native_wire import RecordingAppServer, wait_for
from tests.test_service import ServiceHarness


ACCEPT = {"action": "accept", "content": {"decision": "accept"}}
DENY = {"action": "accept", "content": {"decision": "decline"}}
PENDING = "codex-local-mcp/pendingRequests"


class InputHarness(ServiceHarness):
    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    async def start(self, prompt="hold", name="test", count=0):
        self.tasks = ProtocolTasks(self.service)
        project = self.root / name
        self.service.projects("create", str(project))
        result = await self.tasks.create("codex_start", {"workdir": str(project), "prompt": prompt, "operation_id": name})
        record = read_execution(self.store, result["taskId"])
        if count:
            await wait_for(self.service, lambda: len(self.service.requests(record["bridge_task_id"])) == count)
        return record

    async def request(self, task, rpc_id, **fields):
        await self.service.on_message({"id": rpc_id, "method": "item/commandExecution/requestApproval", "params": {
            "threadId": task["thread_id"], "turnId": task["turn_id"], "itemId": f"item-{rpc_id}",
            "command": f"printf fixture-{rpc_id}", **fields}})
        req, = [r for _, r in self.store.records("requests", rpc_id=rpc_id)]
        return req

    async def poll(self, record, *, form=True, passive=False):
        pending = await self.tasks.get(record["id"], form=form)
        if passive or not form:
            self.assertEqual(pending["status"], "working")
            self.assertNotIn("inputRequests", pending)
        else:
            self.assertEqual(pending["status"], "input_required")
            self.assertTrue(pending["inputRequests"])
        return pending, pending["_meta"][PENDING]

    async def refused(self, record, answers, code="stale_request", *, form=True):
        with self.assertRaises(BridgeError) as exc:
            await self.tasks.update(record["id"], answers, form=form)
        self.assertEqual(exc.exception.code, code)

    def frames(self, method=None):
        return [frame["message"] for frame in self.service.backend.frames if frame["direction"] == "outbound"
                and frame["message"].get("method") == method]

    def save_inputs(self, record, inputs):
        current = read_execution(self.store, record["id"])
        return update_execution(self.store, record["id"], {"inputs": inputs}, expected=current["revision"])


class DescendantInputTest(InputHarness):
    async def wait_item(self, record, detail, key, *, completed=False):
        owner = self.service.task(detail["task_id"])
        await self.service.on_message({"method": "item/completed" if completed else "item/started", "params": {
            "threadId": record["thread_id"], "turnId": record["turn_id"],
            "item": {"id": key, "type": "collabAgentToolCall", "tool": "wait",
                     "senderThreadId": record["thread_id"], "receiverThreadIds": [owner["thread_id"]],
                     "agentsStates": {}, "status": "completed" if completed else "inProgress"}}})

    async def test_grandchild_capability_dismissal_reissue_and_one_exact_receipt(self):
        record = await self.start("native_grandchildren", count=1)
        first, (detail,) = await self.poll(record, form=False)
        self.assertNotIn("inputRequests", first)
        self.assertNotEqual(detail["parent_task_id"], record["bridge_task_id"])
        self.assertEqual(detail["root_task_id"], record["bridge_task_id"])
        self.assertIn("local review", first["statusMessage"])
        self.service.config = replace(self.service.config, approval_relay=True)
        await self.refused(record, {detail["input_key"]: ACCEPT}, "human_review_required", form=False)
        pending, (live,) = await self.poll(record)
        key, = pending["inputRequests"]
        self.assertEqual(key, live["input_key"])
        self.assertNotEqual(key, detail["input_key"])
        await self.refused(record, {key: ACCEPT}, "human_review_required", form=False)
        await self.tasks.update(record["id"], {key: {"action": "decline"}}, form=True)
        self.assertEqual(self.frames(), [])
        again, _ = await self.poll(record)
        fresh, = again["inputRequests"]
        self.assertNotEqual(key, fresh)
        await self.tasks.update(record["id"], {key: DENY, fresh: ACCEPT}, form=True)
        await self.refused(record, {key: ACCEPT, fresh: ACCEPT})
        await self.until(record["bridge_task_id"], ("completed",))
        owner = self.service.get(live["task_id"], view="permissions")
        receipt, = owner["decision_receipts"]
        req = self.store.get("requests", live["id"])
        self.assertEqual(self.frames(), [{"id": req["rpc_id"], "result": {"decision": "accept"}}])
        self.assertEqual((receipt["task_id"], receipt["thread_id"], receipt["turn_id"], receipt["generation"]),
                         (req["task_id"], req["params"]["threadId"], req["params"]["turnId"], req["generation"]))
        self.assertEqual(receipt["decision_source"], "host_elicitation")
        self.assertEqual(self.service.get(record["bridge_task_id"], view="permissions")["decision_receipts"], [])

    async def test_named_wait_excludes_parallel_sibling_with_the_same_root(self):
        record = await self.start("native_siblings", count=2)
        requests = self.service.requests(record["bridge_task_id"])
        pending, (detail,) = await self.poll(record)
        self.assertEqual(detail["id"], requests[1]["id"])
        self.assertNotIn(requests[0]["id"], json.dumps(pending))
        self.assertNotIn(requests[0]["task_id"], json.dumps(pending))
        await self.tasks.update(record["id"], {detail["input_key"]: DENY}, form=True)
        await self.until(record["bridge_task_id"], ("completed",))
        self.assertEqual(self.store.get("requests", requests[0]["id"])["status"], "pending")
        self.assertEqual(len(self.frames()), 1)
        await self.service.respond(requests[0]["id"], {"decision": "cancel"})

    async def test_timeout_never_reopens_a_sibling_or_reuses_a_previous_wait_key(self):
        record = await self.start("native_siblings", count=2)
        sibling, target = self.service.requests(record["bridge_task_id"])
        _, (detail,) = await self.poll(record)
        old = detail["input_key"]
        await self.wait_item(record, target, "child-call", completed=True)
        await self.wait_item(record, target, "child-call")  # Delayed duplicate start.
        self.assertEqual((await self.tasks.get(record["id"], form=True))["status"], "working")
        await self.wait_item(record, target, "next")
        _, (fresh,) = await self.poll(record)
        self.assertEqual(fresh["id"], target["id"])
        self.assertNotEqual(fresh["input_key"], old)
        await self.refused(record, {old: ACCEPT})
        await self.wait_item(record, target, "next", completed=True)
        await self.wait_item(record, sibling, "other")
        await self.refused(record, {fresh["input_key"]: DENY})
        _, (current,) = await self.poll(record)
        self.assertEqual(current["id"], sibling["id"])
        self.assertEqual(self.frames(), [])

    async def test_wait_replacement_while_answer_waits_for_write_does_not_revive_authority(self):
        record = await self.start("native_wait", count=1)
        _, (detail,) = await self.poll(record)
        original = self.service.backend.respond

        async def replace_wait(*args, **kwargs):
            await self.wait_item(record, detail, "child-call", completed=True)
            await self.wait_item(record, detail, "replacement")
            return await original(*args, **kwargs)

        with patch.object(self.service.backend, "respond", replace_wait):
            await self.refused(record, {detail["input_key"]: ACCEPT})
        self.assertEqual(self.frames(), [])
        self.assertEqual(self.store.get("requests", detail["id"])["status"], "pending")
        _, (fresh,) = await self.poll(record)
        self.assertNotEqual(fresh["input_key"], detail["input_key"])
        await self.tasks.update(record["id"], {fresh["input_key"]: DENY}, form=True)
        self.assertEqual(len(self.frames()), 1)

    async def test_unverified_live_owner_only_exposes_a_passive_route(self):
        record = await self.start("native_children", count=1)
        _, (detail,) = await self.poll(record)
        self.service.raw_requests.pop(detail["id"])
        pending, (passive,) = await self.poll(record, passive=True)
        self.assertEqual(passive["pending_request_id"], detail["id"])
        self.assertNotIn("input_key", passive)
        self.assertNotIn("printf fixture", json.dumps(pending))
        self.assertIn("codex_requests", pending["statusMessage"])
        await self.refused(record, {detail["input_key"]: ACCEPT})
        self.assertEqual(self.frames(), [])

    async def test_expiry_while_waiting_for_the_native_writer_consumes_only_the_old_form(self):
        record = await self.start("native_children", count=1)
        _, (detail,) = await self.poll(record)
        key = detail["input_key"]
        expires = read_execution(self.store, record["id"])["inputs"][key]["expires_at"]
        original = self.service.backend.respond

        async def expire(*args, **kwargs):
            with patch("codex_local_mcp.protocol_tasks.time") as clock:
                clock.time.return_value = expires
                return await original(*args, **kwargs)

        with patch.object(self.service.backend, "respond", expire):
            await self.refused(record, {key: ACCEPT})
        self.assertEqual(self.frames(), [])
        self.assertEqual(self.store.get("requests", detail["id"])["status"], "pending")
        self.assertTrue(read_execution(self.store, record["id"])["inputs"][key]["consumed"])
        _, (fresh,) = await self.poll(record)
        self.assertNotEqual(fresh["input_key"], key)
        await self.tasks.update(record["id"], {fresh["input_key"]: DENY}, form=True)
        self.assertEqual(len(self.frames()), 1)

    async def test_verified_wait_or_spawn_can_correlate_the_first_turn_without_a_root(self):
        for name in ("native_wait", "native_spawn"):
            with self.subTest(name=name):
                record = await self.start(name, name, count=1)
                pending, (detail,) = await self.poll(record)
                self.assertIn(detail["input_key"], pending["inputRequests"])
                await self.tasks.update(record["id"], {detail["input_key"]: DENY}, form=True)
                await self.until(record["bridge_task_id"], ("completed",))

    async def test_unrelated_causal_root_and_nonblocking_input_are_excluded(self):
        record = await self.start("native_unrelated", count=1)
        await self.service.on_message({"id": 72, "method": "item/tool/requestUserInput", "params": {
            "threadId": record["thread_id"], "turnId": record["turn_id"], "itemId": "background", "isBlocking": False,
            "questions": [{"id": "q", "header": "Optional", "question": "Any other details?"}]}})
        self.assertEqual(len(self.service.requests(record["bridge_task_id"])), 2)
        response = await self.tasks.get(record["id"], form=True)
        self.assertEqual(response["status"], "working")
        self.assertNotIn("inputRequests", response)
        self.assertEqual(read_execution(self.store, record["id"])["inputs"], {})

    async def test_wait_without_root_does_not_authorize_a_subsequent_child_turn(self):
        record = await self.start("native_wait", count=1)
        _, (first,) = await self.poll(record)
        owner = self.service.task(first["task_id"])
        await self.service.on_message({"method": "turn/started", "params": {"threadId": owner["thread_id"],
            "turn": {"id": "later", "status": "inProgress", "items": []}}})
        await self.request({**owner, "turn_id": "later"}, 55)
        await self.refused(record, {first["input_key"]: ACCEPT})
        response = await self.tasks.get(record["id"], form=True)
        self.assertEqual(response["status"], "working")
        self.assertNotIn("inputRequests", response)
        self.assertEqual(self.frames(), [])

    async def test_parent_question_has_a_direct_answer_route_without_a_form(self):
        record = await self.start("native_question", count=1)
        for form in (False, True):
            pending, (detail,) = await self.poll(record, form=form, passive=True)
            self.assertIn("codex_respond", pending["statusMessage"])
            self.assertNotIn("inputRequests", pending)
            self.assertEqual(detail["kind"], "parent_question")
            self.assertIn("response.text", detail["next_step"])
            self.assertEqual(detail["params"]["arguments"]["question"], "Which test?")
        await dispatch(self.service, "codex_respond", {"pending_request_id": detail["pending_request_id"],
                                                       "response": {"text": "Only synthetic tests"}})
        await self.until(record["bridge_task_id"], ("completed",))
        self.assertEqual(len(self.frames()), 1)

    async def test_copied_binding_and_a_legacy_child_binding_are_refused(self):
        child = await self.start("native_children", count=1)
        other = await self.start("approval", "other", count=1)
        _, (left,) = await self.poll(child)
        _, (right,) = await self.poll(other)
        key = left["input_key"]
        inputs = read_execution(self.store, child["id"])["inputs"]
        self.save_inputs(other, inputs)
        await self.refused(other, {key: ACCEPT})
        inputs[key].pop("scope_hash")
        self.save_inputs(child, inputs)
        await self.refused(child, {key: DENY})
        self.assertEqual(self.frames(), [])
        for request in (left, right):
            self.assertEqual(self.store.get("requests", request["id"])["status"], "pending")

    async def test_legacy_direct_form_survives_repoll_and_stays_one_shot(self):
        record = await self.start("approval", count=1)
        _, (detail,) = await self.poll(record)
        key = detail["input_key"]
        inputs = read_execution(self.store, record["id"])["inputs"]
        inputs[key].pop("scope_hash")
        self.save_inputs(record, inputs)
        self.assertEqual(list((await self.poll(record))[0]["inputRequests"]), [key])
        await self.tasks.update(record["id"], {key: ACCEPT}, form=True)
        await self.refused(record, {key: DENY})
        self.assertEqual(len(self.frames()), 1)

    async def test_rechecked_parent_revocation_under_the_native_writer_lock(self):
        record = await self.start("native_grandchildren", count=1)
        _, (detail,) = await self.poll(record)
        entered = asyncio.Event()
        original = self.service.backend.respond

        async def responding(*args, **kwargs):
            entered.set()
            return await original(*args, **kwargs)

        with patch.object(self.service.backend, "respond", responding):
            async with self.service.backend.write_lock:
                update = asyncio.create_task(self.tasks.update(record["id"], {detail["input_key"]: ACCEPT}, form=True))
                await asyncio.wait_for(entered.wait(), 5)
                await self.service.on_message({"method": "thread/closed", "params": {"threadId": record["thread_id"]}})
            with self.assertRaises(BridgeError) as failure:
                await asyncio.wait_for(update, 5)
        self.assertEqual(failure.exception.code, "stale_request")
        self.assertEqual(self.store.get("requests", detail["id"])["status"], "pending")
        self.assertEqual(self.frames(), [])
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM decision_receipts").fetchone()[0], 0)

    async def test_same_patch_hash_new_revision_requires_a_fresh_key(self):
        record = await self.start("native_patch", count=1)
        _, (detail,) = await self.poll(record)
        owner = self.service.task(detail["task_id"])
        req = self.store.get("requests", detail["id"])
        params = self.service.raw_requests[detail["id"]]
        self.service.update_proposal(owner, params, params["itemId"], params["proposedChanges"])
        latest = self.store.get("requests", detail["id"])
        self.assertEqual(latest["proposal_hash"], req["proposal_hash"])
        self.assertGreater(latest["proposal_revision"], req["proposal_revision"])
        await self.refused(record, {detail["input_key"]: ACCEPT})
        _, (fresh,) = await self.poll(record)
        self.assertNotEqual(fresh["input_key"], detail["input_key"])
        await self.tasks.update(record["id"], {detail["input_key"]: DENY, fresh["input_key"]: ACCEPT}, form=True)
        await self.until(record["bridge_task_id"], ("completed",))
        self.assertEqual(self.frames(), [{"id": req["rpc_id"], "result": {"decision": "accept"}}])

    async def test_restart_invalidates_descendant_forms_and_never_restarts_work(self):
        record = await self.start("native_children", count=1)
        _, (detail,) = await self.poll(record)
        await self.service.close()
        self.store.close()
        self.store = Store(self.state)
        self.service = self.new_service()
        self.tasks = ProtocolTasks(self.service)
        response = await self.tasks.get(record["id"], form=True)
        self.assertIn("needs recovery", response["statusMessage"])
        await self.refused(record, {detail["input_key"]: ACCEPT})
        self.assertFalse(self.service.backend.alive)
        self.assertEqual(self.frames("turn/start"), [])
        self.assertEqual(self.frames(), [])
        self.assertEqual([len(t["turns"]) for t in read_fake_history(self.state).values()], [1, 1])

    async def test_cancellation_detaches_pending_forms_and_never_interrupts_a_later_turn(self):
        record = await self.start("native_children", count=1)
        _, (detail,) = await self.poll(record)
        gate = self.gate_callback("interrupt", "turn/completed")
        await self.tasks.cancel(record["id"])
        await gate.wait()
        await self.refused(record, {detail["input_key"]: ACCEPT})
        waiting = await self.tasks.get(record["id"], form=True)
        self.assertEqual(waiting["status"], "working")
        self.assertNotIn("inputRequests", waiting)
        self.assertIn("not yet confirmed", waiting["statusMessage"])
        gate.release.set()
        await self.until(record["bridge_task_id"], ("interrupted", "completed"))
        await self.tasks.create("codex_send", {"task_id": record["bridge_task_id"], "operation_id": "next", "prompt": "hold"})
        await self.tasks.cancel(record["id"])
        self.assertEqual([frame["params"] for frame in self.frames("turn/interrupt")],
                         [{"threadId": record["thread_id"], "turnId": record["turn_id"]}])
        self.assertNotEqual(self.service.task(record["bridge_task_id"])["turn_id"], record["turn_id"])
        self.assertEqual(self.frames(), [])


class MixedInputsTest(InputHarness):
    async def test_no_supported_one_shot_decision_is_passive_even_for_a_form_client(self):
        record = await self.start()
        request = await self.request(record, 70, availableDecisions=["acceptForSession"])
        pending, (detail,) = await self.poll(record, passive=True)
        self.assertEqual(detail["pending_request_id"], request["id"])
        self.assertIn("codex_requests", pending["statusMessage"])
        prompt = await self.tasks.review_begin(request["id"], form=True)
        self.assertEqual(prompt["resultType"], "complete")
        self.assertNotIn("inputRequests", prompt)
        self.assertEqual(self.frames(), [])

    async def test_denial_only_fallback_has_only_live_native_choices(self):
        record = await self.start()
        await self.request(record, 72, availableDecisions=["decline"])
        with patch("codex_local_mcp.mcp_presentation.RESULT_BUDGET", 1):
            poll, (detail,) = await self.poll(record)
            form = poll["inputRequests"][detail["input_key"]]["params"]
            self.assertEqual(form["requestedSchema"]["properties"]["decision"]["enum"], ["decline"])
            await self.tasks.update(record["id"], {detail["input_key"]: DENY}, form=True)
        self.assertEqual(self.frames(), [{"id": 72, "result": {"decision": "decline"}}])

    async def test_inflight_answer_has_no_round_and_preserves_the_writers_claim(self):
        record = await self.start("approval", count=1)
        _, (request,) = await self.poll(record)
        key = request["input_key"]
        # A concurrent poll from a different client cannot revoke an issued form.
        await self.poll(record, form=False)
        entered, respond = asyncio.Event(), self.service.backend.respond

        async def waiting(*args, **kwargs):
            entered.set()
            await respond(*args, **kwargs)

        with patch.object(self.service.backend, "respond", waiting):
            async with self.service.backend.write_lock:
                responding = asyncio.create_task(self.tasks.update(record["id"], {key: DENY}, form=True))
                await asyncio.wait_for(entered.wait(), 5)
                _, (passive,) = await self.poll(record, passive=True)
                self.assertEqual(passive["pending_request_id"], request["id"])
                self.assertEqual(passive["status"], "answering")
                self.assertNotIn("input_key", passive)
                self.assertIn("in progress", passive["next_step"])
                await self.refused(record, {key: ACCEPT})
                self.assertEqual(self.frames(), [])
            await asyncio.wait_for(responding, 5)
        await self.until(record["bridge_task_id"], ("completed",))
        self.assertEqual([row["result"] for row in self.frames()], [{"decision": "decline"}])

    async def test_full_passive_page_cannot_hide_later_direct_or_descendant_forms(self):
        record = await self.start("native_question", count=1)
        question, = self.service.requests(record["bridge_task_id"])
        child = self.service.task(question["task_id"])
        for rpc_id in range(100, 133):
            await self.service.on_message({"id": rpc_id, "method": "item/tool/call", "params": {
                "threadId": record["thread_id"], "turnId": record["turn_id"], "tool": "ask_parent",
                "callId": f"parent-{rpc_id}", "arguments": {"question": "Which test?"}}})
        a = await self.request(record, 201)
        b = await self.request(child, 202)
        pending, details = await self.poll(record)
        self.assertEqual(len(details), 32)
        self.assertIn("Page through codex_requests", pending["statusMessage"])
        active = {d["id"]: d["input_key"] for d in details if "input_key" in d}
        self.assertEqual(set(active), {a["id"], b["id"]})
        self.assertEqual(set(active.values()), set(pending["inputRequests"]))
        self.assertIn(question["id"], [d["pending_request_id"] for d in details])
        await self.tasks.update(record["id"], {key: DENY for key in pending["inputRequests"]}, form=True)
        self.assertEqual([f["id"] for f in self.frames()], [201, 202])
        pending, details = await self.poll(record, passive=True)
        self.assertEqual(len(details), 32)
        self.assertTrue(all(d["kind"] == "parent_question" and "input_key" not in d for d in details))
        self.assertIn("codex_respond", pending["statusMessage"])

    async def test_real_consumer_fake_requests_and_responses_match_both_native_pins(self):
        try:
            import jsonschema
        except ImportError:
            self.skipTest("Optional development dependency: jsonschema")
        from codex_local_mcp.contract import CODEX_TESTED_VERSIONS
        from scripts.check_protocol import LOCAL_SCHEMAS, pinned_schema, schema_fixture, wire_shapes

        record = await self.start("native_mixed", count=2)
        pending, (child, parent) = await self.poll(record)
        self.assertEqual((child["kind"], parent["kind"]), ("command_approval", "parent_question"))
        self.assertEqual(list(pending["inputRequests"]), [child["input_key"]])
        self.assertNotIn("input_key", parent)
        await self.tasks.update(record["id"], {child["input_key"]: DENY}, form=True)
        _, (remaining,) = await self.poll(record, passive=True)
        self.assertEqual(remaining["id"], parent["id"])
        await dispatch(self.service, "codex_respond", {"pending_request_id": parent["id"],
                                                       "response": {"text": "Local fixture"}})
        await self.until(record["bridge_task_id"], ("completed",))
        record = await self.start("turnless", name="turnless", count=1)
        _, (detail,) = await self.poll(record, passive=True)
        await dispatch(self.service, "codex_respond", {"pending_request_id": detail["id"],
                                                       "response": {"action": "decline", "content": None}})
        await self.until(record["bridge_task_id"], ("completed",))
        # Capture exactly the fake server requests and their real replies.
        frames = [f for f in self.service.backend.frames if "id" in f["message"] and
                  (f["direction"] == "inbound") == ("method" in f["message"])]
        self.assertEqual(len(frames), 6)
        for pin in CODEX_TESTED_VERSIONS:
            path = Path(__file__).with_name("fixtures") / schema_fixture(pin)
            schema = json.loads(path.read_text(encoding="utf-8"))
            for key, msg in wire_shapes({"messages": frames}):
                with self.subTest(pin=pin, key=key):
                    jsonschema.Draft7Validator(pinned_schema(schema, key), registry=LOCAL_SCHEMAS).validate(msg)

    async def test_expired_form_is_ignored_in_a_mixed_batch_and_reissued_for_its_live_owner(self):
        record = await self.start()
        first, second = [await self.request(record, i) for i in (51, 52)]
        _, (a, b) = await self.poll(record)
        expired, valid = a["input_key"], b["input_key"]
        inputs = read_execution(self.store, record["id"])["inputs"]
        inputs[expired]["expires_at"] = "ambiguous"
        self.save_inputs(record, inputs)
        await self.refused(record, {valid: DENY, expired: ACCEPT})
        self.assertEqual(self.frames(), [])
        inputs[expired]["expires_at"] = 0
        self.save_inputs(record, inputs)
        await self.refused(record, {expired: ACCEPT})
        await self.tasks.update(record["id"], {expired: ACCEPT, valid: DENY}, form=True)
        self.assertEqual(self.frames(), [{"id": second["rpc_id"], "result": DENY["content"]}])
        self.assertEqual(self.store.get("requests", first["id"])["status"], "pending")
        _, (fresh,) = await self.poll(record)
        self.assertEqual(fresh["id"], first["id"])
        self.assertNotEqual(fresh["input_key"], expired)
        self.assertTrue(read_execution(self.store, record["id"])["inputs"][expired]["superseded"])
        await self.tasks.update(record["id"], {fresh["input_key"]: DENY}, form=True)
        self.assertEqual([frame["id"] for frame in self.frames()], [52, 51])

    async def test_expiry_after_the_first_delivery_reports_a_partial_batch(self):
        record = await self.start()
        for rpc_id in (31, 32):
            await self.request(record, rpc_id)
        _, (a, b) = await self.poll(record)
        stamp = read_execution(self.store, record["id"])
        deadline = stamp["inputs"][b["input_key"]]["expires_at"]
        with patch("codex_local_mcp.protocol_tasks.time") as clock:
            clock.time.return_value = stamp["updated_at"]

            async def advance_after_write(*args, **kwargs):
                result = await dispatch(*args, **kwargs)
                clock.time.return_value = deadline
                return result

            with patch("codex_local_mcp.protocol_tasks.dispatch", advance_after_write), self.assertRaises(BridgeError) as error:
                await self.tasks.update(record["id"], {a["input_key"]: DENY, b["input_key"]: ACCEPT}, form=True)
            self.assertEqual((error.exception.code, error.exception.uncertain, error.exception.retryable),
                             ("stale_request", True, False))
            _, (fresh,) = await self.poll(record)
        self.assertEqual(fresh["id"], b["id"])
        self.assertNotEqual(fresh["input_key"], b["input_key"])
        self.assertEqual([frame["id"] for frame in self.frames()], [31])

    async def test_spent_superseded_resolved_and_unknown_keys_are_ignored_around_live_entries(self):
        record = await self.start()
        first, second, third = [await self.request(record, i) for i in (21, 22, 23)]
        _, (a, b, c) = await self.poll(record)
        await self.tasks.update(record["id"], {a["input_key"]: {"action": "cancel"}}, form=True)
        with self.store.transaction():
            self.store.update("requests", second["id"], {"content_redacted": True, "redaction_count": 1})
        await self.service.on_message({"method": "serverRequest/resolved", "params": {
            "threadId": record["thread_id"], "requestId": third["rpc_id"]}})
        _, (new_a, new_b) = await self.poll(record)
        self.assertEqual(new_a["id"], first["id"])
        self.assertNotEqual(a["input_key"], new_a["input_key"])
        self.assertNotEqual(b["input_key"], new_b["input_key"])
        # A stale response need not even validate against the replacement schema.
        mixed = {a["input_key"]: {"action": "accept"}, new_a["input_key"]: DENY,
                 b["input_key"]: ACCEPT, c["input_key"]: DENY, new_b["input_key"]: ACCEPT, "f" * 32: ACCEPT}
        await self.tasks.update(record["id"], mixed, form=True)
        await self.refused(record, mixed)
        self.assertEqual(self.frames(), [{"id": 21, "result": {"decision": "decline"}},
                                         {"id": 22, "result": {"decision": "accept"}}])
        self.assertEqual((await self.tasks.get(record["id"]))["status"], "working")
        self.assertEqual(len(self.frames("turn/start")), 1)

    async def test_bad_shape_or_invalid_later_live_decision_preserves_all_keys(self):
        record = await self.start()
        first = await self.request(record, 22)
        second = await self.request(record, 23, availableDecisions=["decline"])
        _, (a, b) = await self.poll(record)
        before = read_execution(self.store, record["id"])
        for invalid in ({**DENY, "human": True}, {"action": "decline", "content": {}},
                        {"action": "accept", "content": {"decision": "accept", "extra": True}}, ACCEPT):
            await self.refused(record, {a["input_key"]: ACCEPT, "f" * 32: DENY,
                                        b["input_key"]: invalid}, "invalid_arguments")
        await self.refused(record, {a["input_key"]: ACCEPT,
            b["input_key"]: {"action": "accept", "content": {"decision": "cancel"}}}, "invalid_response")
        self.assertEqual(read_execution(self.store, record["id"]), before)
        self.assertEqual(self.frames(), [])
        with self.assertRaises(BridgeError):
            arguments("codex_respond", {"pending_request_id": first["id"], "response": DENY["content"], "guard": True})
        self.assertEqual([self.store.get("requests", req["id"])["status"] for req in (first, second)], ["pending"] * 2)

    async def test_changed_live_proposal_blocks_a_mixed_batch_until_a_new_poll(self):
        record = await self.start()
        await self.request(record, 11)
        changed = await self.request(record, 12)
        _, (a, b) = await self.poll(record)
        with self.store.transaction():
            self.store.update("requests", changed["id"], {"proposal_hash": "b" * 64})
        batch = {a["input_key"]: ACCEPT, "0" * 32: ACCEPT, b["input_key"]: ACCEPT}
        await self.refused(record, batch, "stale_proposal")
        self.assertFalse(any(binding["consumed"] for binding in read_execution(self.store, record["id"])["inputs"].values()))
        self.assertEqual(self.frames(), [])

    async def test_partial_update_lost_ack_is_uncertain_and_exposes_only_outstanding_input(self):
        record = await self.start()
        for rpc_id in (71, 72, 73):
            await self.request(record, rpc_id)
        _, details = await self.poll(record)
        calls = []

        async def lose_reply(*args, **kwargs):
            result = await dispatch(*args, **kwargs)
            calls.append(result["request_id"])
            if len(calls) == 2:
                raise TimeoutError("simulated lost acknowledgement")
            return result

        batch = {detail["input_key"]: DENY for detail in details}
        with patch("codex_local_mcp.protocol_tasks.dispatch", lose_reply), self.assertRaises(BridgeError) as error:
            await self.tasks.update(record["id"], batch, form=True)
        failure = error.exception
        self.assertTrue(failure.uncertain)
        self.assertFalse(failure.retryable)
        self.assertEqual(failure.ids["mcp_task_id"], record["id"])
        self.assertIn("tasks/get", failure.next_steps[0])
        self.assertIn("codex_requests", failure.next_steps[1])
        _, (pending,) = await self.poll(record)
        self.assertEqual(pending["input_key"], details[-1]["input_key"])
        self.assertEqual([frame["id"] for frame in self.frames()], [71, 72])
        await self.tasks.update(record["id"], {pending["input_key"]: DENY}, form=True)
        await self.refused(record, batch)
        self.assertEqual([frame["id"] for frame in self.frames()], [71, 72, 73])
        self.assertEqual(len(self.frames("turn/start")), 1)

    async def test_transition_between_writes_revalidates_remaining_inputs(self):
        record = await self.start()
        await self.request(record, 61)
        second = await self.request(record, 62)
        _, (a, b) = await self.poll(record)

        async def replace_next(*args, **kwargs):
            result = await dispatch(*args, **kwargs)
            self.service.raw_requests[second["id"]]["command"] = "printf replaced"
            return result

        with patch("codex_local_mcp.protocol_tasks.dispatch", replace_next), self.assertRaises(BridgeError) as error:
            await self.tasks.update(record["id"], {a["input_key"]: DENY, b["input_key"]: ACCEPT}, form=True)
        self.assertTrue(error.exception.uncertain)
        self.assertFalse(error.exception.retryable)
        self.assertEqual([frame["id"] for frame in self.frames()], [61])
        self.assertFalse(read_execution(self.store, record["id"])["inputs"][b["input_key"]]["consumed"])
        pending, (detail,) = await self.poll(record)
        self.assertEqual(detail["id"], second["id"])
        form = pending["inputRequests"][detail["input_key"]]["params"]
        self.assertNotIn("accept", form["requestedSchema"]["properties"]["decision"]["enum"])

    async def test_ordinary_decision_named_field_requires_and_forwards_the_exact_human_answer(self):
        record = await self.start()
        await self.service.on_message({"method": "mcpServer/elicitation/request", "id": 42, "params": {
            "threadId": record["thread_id"], "turnId": record["turn_id"], "mode": "form",
            "message": "Select the sample outcome", "serverName": "fixture", "requestedSchema": {
                "type": "object", "properties": {"decision": {"type": "string", "enum": ["decline", "pass"]}},
                "required": ["decision"]}}})
        pending, (detail,) = await self.poll(record)
        key = detail["input_key"]
        self.assertIn(key, pending["inputRequests"])
        await self.refused(record, {key: DENY}, "human_review_required", form=False)
        await self.refused(record, {key: {"action": "accept", "content": {"decision": "cancel"}}}, "invalid_arguments")
        self.assertEqual(self.frames(), [])
        await self.tasks.update(record["id"], {key: DENY}, form=True)
        self.assertEqual(self.frames(), [{"id": 42, "result": DENY}])

    async def test_full_inbox_keeps_a_paged_route_and_exposes_next_blocker_after_an_answer(self):
        record = await self.start()
        for rpc_id in range(33):
            await self.request(record, rpc_id + 200)
        pending, details = await self.poll(record)
        self.assertEqual(len(pending["inputRequests"]), 32)
        self.assertIn("Page through codex_requests", pending["statusMessage"])
        page = self.service.request_page(record["bridge_task_id"], limit=32)
        self.assertTrue(page["has_more"])
        last, = self.service.request_page(record["bridge_task_id"], cursor=page["next_cursor"])["requests"]
        self.assertNotIn(last["id"], [d["id"] for d in details])
        await self.tasks.update(record["id"], {details[0]["input_key"]: DENY}, form=True)
        refreshed, visible = await self.poll(record)
        self.assertEqual(visible[-1]["id"], last["id"])
        self.assertNotIn("Page through", refreshed["statusMessage"])
        await self.tasks.update(record["id"], {visible[-1]["input_key"]: ACCEPT}, form=True)
        self.assertEqual([frame["id"] for frame in self.frames()], [200, 232])

    async def test_exhausted_history_preserves_spent_keys_and_offers_external_review(self):
        record = await self.start("native_children", count=1)
        spent = {f"{i:032x}": {"consumed": True, "request_id": f"old-{i}"} for i in range(INPUT_HISTORY_LIMIT)}
        self.save_inputs(record, spent)
        pending, (detail,) = await self.poll(record, passive=True)
        self.assertIn("codex_requests", pending["statusMessage"])
        self.assertIn("history", detail["next_step"])
        self.assertNotIn("input_key", detail)
        self.assertEqual(read_execution(self.store, record["id"])["inputs"], spent)
        await self.refused(record, {"0" * 32: ACCEPT})
        await self.service.respond(detail["pending_request_id"], {"decision": "decline"})
        await self.until(record["bridge_task_id"], ("completed",))
        self.assertEqual(len(self.frames()), 1)
