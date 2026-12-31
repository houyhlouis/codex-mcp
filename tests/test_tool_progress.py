"""Native MCP display status is an ephemeral, exactly scoped observation."""

import asyncio
import json
from unittest.mock import AsyncMock, patch

from codex_local_mcp.contract import MCP_TOOL_PROGRESS, OPT_OUT_NOTIFICATIONS
from codex_local_mcp.protocol_tasks import read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch, output_schema, validate
from tests.mcp_wire import RecordingMCP
from tests.native_wire import RecordingAppServer, wait_for
from tests.test_task_dependencies import InputHarness


def frame(task, method=MCP_TOOL_PROGRESS, key="job", message="Checking inputs", **fields):
    params = {"threadId": task["thread_id"], "turnId": task["turn_id"]}
    if method == MCP_TOOL_PROGRESS:
        params.update(itemId=key, message=message)
    elif method in ("item/started", "item/completed"):
        params["item"] = {"type": "mcpToolCall", "id": key, "server": "fixture", "tool": "job",
                          "arguments": {}, "status": "inProgress" if method == "item/started" else "completed"}
    return {"method": method, "params": {**params, **fields}}


class ToolProgressTest(InputHarness):
    async def emit(self, *args, **kwargs):
        await self.service.on_message(frame(*args, **kwargs))

    async def held(self, name="test"):
        # The fake ignores opt-outs. Wait for its final startup notification
        # before taking a baseline of journal and resource projections.
        gate = self.gate_callback("held-" + name, "item/reasoning/textDelta")
        record = await self.start(name=name)
        await gate.wait()
        gate.release.set()
        return record

    async def outcome(self, record, **fields):
        return await dispatch(self.service, "codex_events", {"task_id": record["bridge_task_id"], "view": "outcome", **fields})

    async def test_live_status_reaches_explicit_pollers_without_journaling_or_advancing_replay(self):
        record = await self.held()
        task_id = record["bridge_task_id"]
        await self.emit(record, "item/started")
        first = await self.outcome(record)
        latest = self.store.highwater()
        head = self.store.task_head(task_id)
        before = self.service.resources.usage(task_id)
        entered = asyncio.Event()
        original = self.service.changed.wait
        calls = 0

        async def waiting():
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
            return await original()

        with patch.object(self.service.changed, "wait", waiting):
            async with asyncio.timeout(5), asyncio.TaskGroup() as calls_in_flight:
                changes = calls_in_flight.create_task(self.outcome(record, cursors=first["cursors"], wait_seconds=20))
                journal = calls_in_flight.create_task(self.service.events(task_id=task_id, after=latest, wait_seconds=20))
                await entered.wait()
                await self.emit(record)
        message = "MCP tool is checking inputs"
        row, = changes.result()["outcomes"]
        self.assertEqual((row["id"], row["turn_id"], row["progress_message"]), (task_id, record["turn_id"], message))
        self.assertEqual((journal.result()["events"], journal.result()["cursor"], journal.result()["progress_message"]),
                         ([], latest, message))
        self.assertEqual((await self.outcome(record, cursors=changes.result()["cursors"]))["outcomes"], [])
        self.assertEqual((await self.tasks.get(record["id"]))["statusMessage"], message)
        for view in ("compact", "default"):
            for name in ("codex_get", "codex_events"):
                result = await dispatch(self.service, name, {"task_id": task_id, "view": view})
                validate(result, output_schema(name, expanded=True))
                self.assertEqual(result["progress_message"], message)
        self.assertEqual((self.store.highwater(), self.store.task_head(task_id)), (latest, head))
        after = self.service.resources.usage(task_id)
        self.assertGreaterEqual(after.pop("active_seconds"), before.pop("active_seconds"))
        self.assertEqual(after, before)
        self.assertEqual(read_execution(self.store, record["id"]), record)
        await dispatch(self.service, "codex_send", {"task_id": task_id, "mode": "steer",
            "expected_turn_id": record["turn_id"], "prompt": "Continue", "operation_id": "steer"})
        self.assertNotIn(message, "\n".join(self.store.db.iterdump()))
        await self.emit(record, "item/completed")
        after = await self.outcome(record, cursors=changes.result()["cursors"])
        self.assertNotIn("progress_message", after["outcomes"][0])
        self.assertNotIn("statusMessage", await self.tasks.get(record["id"]))

    async def test_stale_and_wrong_identifiers_cannot_claim_work_or_reopen_completed_items(self):
        record = await self.held()
        other = await self.held("other")
        await self.emit(record, "item/started")
        task_id = record["bridge_task_id"]
        head = self.store.task_head(task_id)
        claims = self.store.claims(task_id=task_id)
        mark = self.store.highwater()
        with patch.object(self.service, "adopt_message_thread", side_effect=AssertionError("no discovery")):
            for fields in ({"threadId": "unknown"}, {"threadId": other["thread_id"]}, {"turnId": "invented"},
                           {"turnId": other["turn_id"]}, {"itemId": "not-running"}):
                await self.emit(record, **fields)
            await self.emit(other)  # Same item id, but only the original owner started it.
        self.assertEqual(self.store.highwater(), mark)
        self.assertEqual(self.store.claims(task_id=task_id), claims)
        self.assertEqual(self.store.task_head(task_id), head)
        self.assertIsNone(self.service.lifecycle.turn(task_id, "invented"))
        for target in (record, other):
            self.assertNotIn("statusMessage", await self.tasks.get(target["id"]))
        await self.emit(record)
        await self.emit(record, "item/started", "parallel")
        await self.emit(record, key="parallel", message="Step 2/5")
        self.assertEqual((await self.tasks.get(record["id"]))["statusMessage"], "MCP tool reports 2 of 5")
        await self.emit(record, "item/completed", "parallel")
        await self.emit(record, "item/started", "parallel")
        await self.emit(record, key="parallel", message="66%")
        self.assertEqual((await self.tasks.get(record["id"]))["statusMessage"], "MCP tool is checking inputs")
        await self.emit(record, "item/completed")
        await self.emit(record)
        await self.emit(record, "item/completed", "early")
        await self.emit(record, "item/started", "early")
        await self.emit(record, key="early")
        self.assertNotIn("statusMessage", await self.tasks.get(record["id"]))

    async def test_errors_and_gaps_retire_known_items_until_the_turn_ends(self):
        for name, method, fields in (
                ("failure", "error", {"error": {"message": "fixture error"}, "willRetry": False}),
                ("retry", "error", {"error": {"message": "fixture retry"}, "willRetry": True}),
                ("gap", "bridge/event_gap", {"reason": "event_ingress_budget", "dropped_events": 1,
                                             "event_gap_possible": True})):
            with self.subTest(name=name), patch("codex_local_mcp.tool_progress._MAX_ITEMS", 3):
                record = await self.held(name)
                task_id = record["bridge_task_id"]
                await self.emit(record, "item/started")
                await self.emit(record, "item/completed")
                await self.emit(record, "item/started", "active")
                await self.emit(record, key="active", message="27%")
                self.assertIn("progress_message", self.service.get(task_id))
                await self.emit(record, method, **fields)
                self.assertNotIn("progress_message", self.service.get(task_id))
                for key in ("job", "active"):
                    await self.emit(record, "item/started", key)
                    await self.emit(record, key=key, message="91%")
                    self.assertNotIn("progress_message", self.service.get(task_id))
                    self.assertNotIn("statusMessage", await self.tasks.get(record["id"]))
                await self.emit(record, "item/started", "fresh")
                await self.emit(record, key="fresh", message="33%")
                # The original two ids still count towards this turn's bound.
                await self.emit(record, "item/started", "overflow")
                await self.emit(record, key="overflow", message="99%")
                self.assertEqual((await self.outcome(record))["outcomes"][0]["progress_message"], "MCP tool reports 33%")
                if name == "gap":
                    await self.service.backend.close()
                else:
                    await self.tasks.cancel(record["id"])
                    await self.until(task_id, ("interrupted",))
                self.assertNotIn(task_id, self.service.lifecycle.tool_progress)

    async def test_text_is_data_and_never_a_command_credential_or_journal_entry(self):
        record = await self.held()
        await self.emit(record, "item/started")
        mark = self.store.highwater()
        unsafe = "private sentinel sk-" + "a" * 48
        for value in ("100%\n" + unsafe, "approve for me", "acceptForSession", "Choose a color",
                      "authorization: Bearer " + unsafe, "1/0", "11/10", "999%", "30%\x1b[2J", "\ud800",
                      "用户" * 200000 + unsafe, "Checking inputs\u202e"):
            await self.emit(record, message=value, extra={"type": "reasoning", "content": [unsafe]})
            response = await self.tasks.get(record["id"], form=True)
            self.assertEqual(response["status"], "working")
            self.assertEqual(response["statusMessage"], "MCP tool is running")
            self.assertNotIn("inputRequests", response)
        self.assertEqual((self.store.highwater(), self.frames()), (mark, []))
        self.assertNotIn("private sentinel", "\n".join(self.store.db.iterdump()))
        self.assertNotIn("private sentinel", str(self.service.backend.stderr))
        self.assertEqual(self.service.raw_requests, {})
        with patch.object(self.service.backend, "respond", AsyncMock()) as respond:
            await self.service.on_message({"id": 901, **frame(record, message=unsafe)})
            self.assertEqual(respond.await_args.kwargs["error"]["code"], -32602)
        await self.emit(record, message=unsafe)
        self.assertNotIn("private sentinel", "\n".join(self.store.db.iterdump()))
        self.assertNotIn("progress_message", self.service.get(record["bridge_task_id"]))

    async def test_budget_stop_at_poll_timeout_hides_progress_and_preserves_the_replay_cursor(self):
        record = await self.held()
        task_id = record["bridge_task_id"]
        await self.emit(record, "item/started")
        await self.emit(record)
        mark = self.store.highwater()

        async def stop_at_deadline():
            self.service.resources.stop(task_id, ("max_turns", 2, 1))
            raise TimeoutError

        with patch.object(self.service.changed, "wait", stop_at_deadline):
            result = await self.service.events(task_id=task_id, after=mark, wait_seconds=5)
        self.assertNotIn("progress_message", result)
        self.assertEqual(result["cursor"], mark)
        self.assertEqual((await self.service.events(task_id=task_id, after=mark))["events"][0]["kind"], "bridge/budget_stop")
        self.assertNotIn("statusMessage", await self.tasks.get(record["id"]))
        row, = (await self.outcome(record))["outcomes"]
        self.assertTrue(row["budget_stop"]["active"])
        self.assertNotIn("progress_message", row)

    async def test_parent_progress_cannot_replace_pending_descendant_decisions(self):
        record = await self.start("native_grandchildren", count=1)
        req, = self.service.requests(record["bridge_task_id"])
        child = self.service.task(req["task_id"])
        for owner, percent in ((record, "30%"), (child, "80%")):
            await self.emit(owner, "item/started")
            await self.emit(owner, message=percent)
            self.assertEqual(self.service.get(owner.get("bridge_task_id", owner["id"]))["progress_message"],
                             "MCP tool reports " + percent)
        for form in (False, True):
            poll, (detail,) = await self.poll(record, form=form)
            self.assertEqual(detail["task_id"], child["id"])
            self.assertIn("subagent", poll["statusMessage"])
            self.assertNotIn("MCP tool", poll["statusMessage"])
            self.assertEqual("inputRequests" in poll, form)
        self.assertEqual(self.frames(), [])
        outcome = await self.outcome(record)
        self.assertEqual(outcome["pending_requests_total"], 1)
        self.assertNotIn("80%", str(outcome))
        await self.emit(child, "item/completed")
        self.assertEqual(self.service.get(record["bridge_task_id"])["progress_message"], "MCP tool reports 30%")

    async def test_reverification_and_account_switch_cannot_adopt_queued_progress(self):
        record = await self.start()
        task_id = record["bridge_task_id"]
        trust = self.service.trust
        await self.emit(record, "item/started")
        await self.emit(record)
        delayed = [frame(record, "item/started", "old"), frame(record, message="78%")]
        for notice in delayed:
            trust.on_ingress(notice)
        await self.emit(record, "thread/closed")
        self.assertNotIn(task_id, self.service.lifecycle.tool_progress)
        self.assertIn("recovery", (await self.tasks.get(record["id"]))["statusMessage"])
        await self.service.resume(task_id)
        await self.emit(record, "item/started")
        for notice in delayed:
            await self.service.on_message(notice)
        await self.emit(record, key="old")
        self.assertNotIn("statusMessage", await self.tasks.get(record["id"]))
        await self.emit(record, message="40%")
        self.assertEqual((await self.tasks.get(record["id"]))["statusMessage"], "MCP tool reports 40%")
        notice = frame(record, message="60%")
        trust.on_ingress(notice)
        trust.account_epoch = getattr(trust, "account_epoch", 0) + 1
        await self.emit(record, "item/started")
        await self.service.on_message(notice)
        self.assertNotIn("statusMessage", await self.tasks.get(record["id"]))
        await self.emit(record)
        await self.service.backend.close()
        self.assertFalse(self.service.lifecycle.tool_progress)
        self.assertFalse(trust.incoming)
        self.assertNotIn("progress_message", self.service.get(task_id))

    async def test_start_and_cancel_progress_in_both_reply_orders(self):
        for first in ("ack", "event"):
            with self.subTest(first=first):
                gate = (self.gate_callback("start", "turn/started") if first == "ack"
                        else self.gate_call("start", "turn/start"))
                async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                    start = group.create_task(self.start(name=first))
                    try:
                        await gate.wait()
                        task_id = self.store.db.execute("SELECT task_id FROM operations WHERE id=?", (first,)).fetchone()[0]
                        await wait_for(self.service, lambda: self.store.task_head(task_id).get("turn_id"))
                        task = self.store.task_head(task_id)
                        await self.emit(task, "item/started")
                        await self.emit(task, message="75%")
                    finally:
                        gate.release.set()
                record = start.result()
                self.assertEqual((await self.tasks.get(record["id"]))["statusMessage"], "MCP tool reports 75%")
                self.assertNotIn("progress_message", self.store.db.execute(
                    "SELECT result FROM operations WHERE id=?", (first,)).fetchone()[0])
                stop = (self.gate_callback("stop", "turn/completed") if first == "ack"
                        else self.gate_call("stop", "turn/interrupt"))
                async with asyncio.timeout(8), asyncio.TaskGroup() as group:
                    cancelling = group.create_task(self.tasks.cancel(record["id"]))
                    try:
                        await stop.wait()
                        if first == "ack":
                            await cancelling
                            state = await self.tasks.get(record["id"])
                            self.assertEqual(state["status"], "working")
                            self.assertIn("Interrupt acknowledged", state["statusMessage"])
                            self.assertTrue(self.store.claims(task_id=task_id))
                        else:
                            await self.until(task_id, ("interrupted",))
                            self.assertEqual((await self.tasks.get(record["id"]))["status"], "cancelled")
                        await self.emit(task, message="99%")
                        self.assertNotIn("progress_message", self.service.get(task_id))
                    finally:
                        stop.release.set()
                await self.until(task_id, ("interrupted",))
                terminal = await self.tasks.get(record["id"])
                self.assertEqual(terminal["status"], "cancelled")
                self.assertNotIn("statusMessage", terminal)
                await self.emit(task, message="100%")
                self.assertEqual(await self.tasks.get(record["id"]), terminal)
        self.assertEqual(len(self.frames("turn/interrupt")), 2)

    async def test_late_completion_and_reused_item_id_stay_on_original_turn(self):
        old = await self.start()
        task_id = old["bridge_task_id"]
        await self.emit(old, "item/started")
        await self.emit(old, message="70%")
        new = {**old, "turn_id": "new-turn"}
        await self.emit(new, "turn/started", turn={"id": new["turn_id"], "status": "inProgress", "items": []})
        self.assertNotIn("progress_message", self.service.get(task_id))
        await self.emit(new, "item/started")
        await self.emit(new, message="15%")
        pending = await self.tasks.get(old["id"])
        hint = pending["_meta"]["codex-local-mcp/recovery"]
        self.assertEqual((pending["statusMessage"], hint["turn_id"]), (hint["next_step"], old["turn_id"]))
        self.assertNotIn("15%", str(pending))
        self.assertNotIn("70%", str(pending))
        await self.emit(old, message="100%")
        await self.emit(old, "item/completed")
        await self.emit(old, "bridge/event_gap", reason="event_ingress_budget", dropped_events=1, event_gap_possible=True)
        await self.emit(old, "turn/completed", turn={"id": old["turn_id"], "status": "failed",
            "error": {"message": "fixture error"}, "items": []})
        done = await self.tasks.get(old["id"])
        self.assertTrue(done["result"]["isError"])
        self.assertNotIn("15%", str(done))
        self.assertEqual(self.service.get(task_id)["progress_message"], "MCP tool reports 15%")
        await self.emit(new, "error", error={"message": "fixture error"}, willRetry=False)
        await self.emit(new, message="88%")
        self.assertNotIn("progress_message", self.service.get(task_id))
        self.assertEqual(await self.tasks.get(old["id"]), done)

    async def test_legacy_token_reports_only_its_own_poll_before_response(self):
        record = await self.start()
        await self.emit(record, "item/started")
        await self.emit(record, message="5%")
        task_id = record["bridge_task_id"]
        adapter = RecordingMCP()
        adapter.version = "2025-11-25"

        async def exchange(config, method, *, name, args):
            return await dispatch(self.service, name, args)

        with patch("codex_local_mcp.mcp.rpc", exchange), patch("codex_local_mcp.mcp.ensure_broker", AsyncMock()):
            for values in ({"task_id": task_id}, {"view": "outcome", "task_ids": [task_id]}, {"view": "outcome"}):
                adapter.frames.clear()
                await adapter.call_tool("poll", {"name": "codex_events", "arguments": values, "_meta": {"progressToken": 0}})
                first, last, reply = [frame["message"] for frame in adapter.frames]
                self.assertEqual([first["method"], last["method"]], ["notifications/progress"] * 2)
                self.assertEqual([x["params"]["progress"] for x in (first, last)], [0, 1])
                self.assertEqual(last["params"]["progressToken"], 0)
                explicit = "task_id" in values or "task_ids" in values
                self.assertEqual(last["params"].get("message"), "MCP tool reports 5%" if explicit else None)
                self.assertEqual(reply["id"], "poll")
            adapter.frames.clear()
            await adapter.call_tool("poll", {"name": "codex_events", "arguments": {"task_id": task_id}})
            self.assertEqual(len(adapter.frames), 1)

    async def test_overload_preserves_controls_and_releases_ingress_records(self):
        backend = self.service.backend
        backend.event_max_count = 10
        backend.event_max_bytes = 4096
        record = await self.start()
        await self.emit(record, "item/started")
        gate = self.gate_callback("notice", MCP_TOOL_PROGRESS)

        def feed(message):
            backend.process.stdout.feed_data(json.dumps(message).encode() + b"\n")

        feed(frame(record))
        await gate.wait()
        for i in range(2000):
            feed(frame(record, turnId=f"foreign-{i}"))
        for method in OPT_OUT_NOTIFICATIONS:
            feed(frame(record, method, delta="hidden" * 4096))
        feed(frame(record, "item/completed"))
        feed(frame(record, message="100%"))
        feed({"id": 9001, **frame(record, "item/commandExecution/requestApproval", itemId="job", command="fixture")})
        await backend.call("thread/read", {"threadId": record["thread_id"]}, timeout=5)
        self.assertGreater(backend.backlog["dropped_events"], 0)
        self.assertLessEqual(len(self.service.trust.incoming), backend.events.maxsize + 1)
        gate.release.set()
        waiting = await self.until(record["bridge_task_id"], ("waiting",))
        self.assertTrue(waiting["evidence_complete"])
        self.assertEqual(waiting["turn_id"], record["turn_id"])
        self.assertNotIn("progress_message", waiting)
        self.assertEqual(waiting["pending_requests_total"], 1)
        self.assertFalse(self.service.trust.incoming)
        self.assertTrue(backend.alive)
        self.assertEqual(self.frames(), [])


class SuppressionTest(InputHarness):
    async def test_pins_and_unreviewed_builds_keep_local_filtering_with_or_without_opt_out(self):
        expected = ["item/reasoning/textDelta", "thread/realtime/outputAudio/delta"]
        for pin in ("0.167.0", "0.180.0", "0.180.0-beta.1"):
            backend = self.service.backend
            backend.reported_version = "codex-cli " + pin
            record = await self.start(name=pin)
            capabilities = self.frames("initialize")[-1]["params"]["capabilities"]
            self.assertEqual(capabilities, {"experimentalApi": True,
                **({} if "beta" in pin else {"optOutNotificationMethods": expected})})
            mark = self.store.highwater()
            for method in (*expected, "codex/event/private"):
                await self.service.on_message(frame(record, method, delta="private sentinel"))
            self.assertEqual(mark, self.store.highwater())
            await self.service.on_message(frame(record, "item/reasoning/summaryTextDelta", itemId="reason", delta="summary"))
            self.assertEqual(self.store.events(mark, 5)["events"][0]["data"]["delta"], "summary")
            self.assertNotIn("private sentinel", "\n".join(self.store.db.iterdump()))
            await backend.close()

    async def test_explicit_named_handshake_refusal_is_the_only_retry(self):
        for field in ("optOutNotificationMethods", "capabilities.optOutNotificationMethods", "experimentalApi", "other"):
            backend = RecordingAppServer(self.cfg, AsyncMock(), AsyncMock())
            backend.method_errors["initialize"] = {"code": -32602, "message": f"unknown field '{field}'"}
            call = backend.call

            async def once(*args, **kwargs):
                try:
                    return await call(*args, **kwargs)
                finally:
                    backend.method_errors.clear()

            retry = field.endswith("optOutNotificationMethods")
            try:
                with patch.object(backend, "call", once):
                    if retry:
                        await backend.start()
                        self.assertIn("initialize.capabilities.optOutNotificationMethods",
                                      backend.compatibility["unavailable_optional_fields"])
                    else:
                        with self.assertRaises(BridgeError):
                            await backend.start()
                sent = [f["message"] for f in backend.frames if f["direction"] == "outbound"]
                initialized = [f for f in sent if f["method"] == "initialized"]
                hello = [f for f in sent if f["method"] == "initialize"]
                self.assertEqual((len(hello), len(initialized)), (2, 1) if retry else (1, 0))
                if retry:
                    self.assertEqual(hello[-1]["params"]["capabilities"], {"experimentalApi": True})
                self.assertFalse(any(f["method"].endswith("/start") for f in sent))
            finally:
                await backend.close()
