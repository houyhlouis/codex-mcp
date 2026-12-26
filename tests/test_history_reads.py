"""Exercise passive history over the actual fake app-server pipes."""

import asyncio
import base64
import hashlib
import json
import struct
import zlib
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.backend import OptionalCapabilityUnavailable
from codex_local_mcp.history_access import ITEMS, READ, IMAGES, METADATA, TURNS
from codex_local_mcp.results import RESULT_BUDGET, result_size
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_result_contract import check_result
from tests.test_service import ServiceHarness


def image(width=1, height=1, rgb=b"\x01\x02\x03"):
    """A valid uncompressed RGB PNG. No filesystem or network input."""
    def record(name, data):
        checksum = zlib.crc32(name + data)
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", checksum)
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    pixels = zlib.compress((b"\x00" + rgb * width) * height, level=0)
    return b"\x89PNG\r\n\x1a\n" + record(b"IHDR", header) + record(b"IDAT", pixels) + record(b"IEND", b"")


def pictures(data):
    encoded = base64.b64encode(data).decode()
    return [{"id": "user", "type": "userMessage", "content": [
                {"type": "text", "text": "Inspect", "text_elements": []},
                {"type": "image", "url": "data:image/png;base64," + encoded}]},
            {"id": "made", "type": "imageGeneration", "status": "completed", "result": encoded}]


def command(text):
    return {"type": "commandExecution", "id": "shell", "command": "run tests", "commandActions": [],
            "cwd": ".", "status": "completed", "aggregatedOutput": text, "exitCode": 0}


def tool(text):
    return {"type": "mcpToolCall", "id": "tool", "server": "fixture", "tool": "inspect", "status": "completed",
            "arguments": {}, "result": {"content": [{"type": "text", "text": text}]}}


class HistoryHarness(ServiceHarness):
    async def setup_history(self, version="0.180.0"):
        fake = Path(self.cfg.codex)
        if version != "0.167.0":
            fake.write_text(fake.read_text(encoding="utf-8").replace("0.167.0", version), encoding="utf-8")
        self.task = await self.start_task()
        self.identity = self.task["id"]
        self.turn = self.task["turn_id"]
        self.thread = self.task["thread_id"]
        self.args = {"task_id": self.identity, "kind": "items", "turn_id": self.turn}
        await self.until(self.identity, ("completed",))
        await self.reconciliation_idle()
        self.assertEqual(self.service.backend.version, "codex-cli " + version)
        self.before = self.store.db.total_changes
        self.calls = []
        native = self.service.backend.call

        async def observed(method, params, **kwargs):
            self.calls.append((method, params))
            return await native(method, params, **kwargs)
        self.service.backend.call = observed

    def saved(self, items=(), *, metadata=None, turns=None, **options):
        if turns is None:
            turns = [{"id": self.turn, "status": "completed", "items": list(items), "metadata": metadata}]
        fixture = {self.thread: {"turns": turns, **options}}
        (self.state / "fixture-history.json").write_text(json.dumps(fixture), encoding="utf-8")

    def sent(self, name):
        return [params for method, params in self.calls if method == name]

    async def read(self, args=None, **options):
        args = args if args is not None else {"task_id": self.identity}
        page = await dispatch(self.service, "codex_history", {**args, **options})
        check_result("codex_history", page)
        self.assertLessEqual(result_size(page), RESULT_BUDGET)
        if page["source"] not in ("item", "image"):
            for row in page["data"]:
                self.assertLessEqual(result_size(row), 16384)
        return page

    async def rejects(self, args, *codes):
        with self.assertRaises(BridgeError) as error:
            await self.read(args)
        if codes:
            self.assertIn(error.exception.code, codes)
        self.assertNotIn("NEVER", json.dumps(error.exception.as_dict()))
        return error.exception

    async def combine(self, link, binary=False):
        output, offset, sha = [], 0, None
        while True:
            page = await self.read(link)
            row, = page["data"]
            self.assertEqual(row["format"], "base64" if binary else "json")
            self.assertEqual(row["offset_unit"], "bytes" if binary else "characters")
            self.assertEqual(row["offset"], offset)
            fragment = base64.b64decode(row["chunk"], validate=True) if binary else row["chunk"]
            self.assertTrue(fragment)
            output.append(fragment)
            offset += len(fragment)
            sha = sha or row["sha256"]
            self.assertEqual(row["sha256"], sha)
            if page["nextCursor"] is None:
                self.assertIsNone(row["next_offset"])
                break
            self.assertEqual(row["next_offset"], offset)
            link = {**link, "cursor": page["nextCursor"]}
        raw = b"".join(output) if binary else "".join(output).encode("utf-8")
        self.assertEqual(row["total_bytes"], len(raw))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), sha)
        if binary:
            self.assertEqual(row["mime_type"], "image/png")
            return raw
        self.assertEqual(row["total_chars"], offset)
        return json.loads(raw)

    def unchanged(self):
        self.assertEqual(self.before, self.store.db.total_changes)
        self.assertLessEqual({name for name, _ in self.calls}, {"thread/read", ITEMS, READ, IMAGES, TURNS, METADATA})
        self.assertTrue(all(p["threadId"] == self.thread for _, p in self.calls))


class HistoryReadTest(HistoryHarness):
    async def compare(self, version, ignored=False):
        await self.setup_history(version)
        output = '雪"\\\n' * 20000
        response = "tool output\n" * 18000
        self.saved([command(output), tool(response), *pictures(image())], ignore_options=ignored)
        turn, = (await self.read())["data"]
        self.assertEqual(turn["logical_turn_id"], self.turn)
        self.assertIsNone(turn["metadata"])
        self.assertIn("items_read", turn["limitation"])
        self.assertFalse(self.sent(ITEMS))
        listing = await self.read(turn["items_read"])
        self.assertFalse(self.sent(READ))
        first, second, user, made = listing["data"]
        options, = self.sent(ITEMS)
        modern = version == "0.180.0"
        self.assertEqual("deferImages" in options, modern)
        self.assertEqual("deferOutput" in options, modern)
        if modern:
            self.assertEqual(options["deferOutput"], {"commandExecution": True, "mcpToolCall": True})
            self.assertTrue(self.sent(TURNS)[0]["deferImages"])
        deferred = modern and not ignored
        for row in (first, second):
            self.assertEqual(bool(row.get("outputDeferred")), deferred)
            self.assertEqual(bool(row.get("truncated")), not deferred)
        recovered = await self.combine(first["read"])
        self.assertEqual(recovered["item"]["aggregatedOutput"], output)
        self.assertEqual(recovered["item"]["exitCode"], 0)
        recovered = await self.combine(second["read"])
        self.assertEqual(recovered["item"]["result"]["content"][0]["text"], response)
        self.assertEqual([p["itemIds"] for p in self.sent(READ)], [["shell"], ["tool"]])
        for index, row in ((1, user), (0, made)):
            ref, = row["images"]
            self.assertEqual((ref["index"], ref["deferred"]), (index, deferred))
            self.assertEqual(await self.combine(ref["read"], binary=True), image())
        self.assertTrue(all("deferOutput" not in p and p["turnId"] == self.turn for p in self.sent(READ)))
        self.assertEqual([p["index"] for p in self.sent(IMAGES)], [1, 0] if deferred else [])
        self.assertFalse(any("sourceKey" in p for p in self.sent(IMAGES)))
        after = await self.read(first["after"], limit=1)
        self.assertEqual(after["data"][0]["item"]["id"], "tool")
        self.assertEqual(self.sent(ITEMS)[-1]["cursor"], {"type": "item", "itemId": "shell"})
        more = await self.read(self.args, cursor=after["nextCursor"])
        self.assertEqual(self.sent(ITEMS)[-1]["cursor"], "2")
        self.assertEqual([row["item"]["id"] for row in more["data"]], ["user", "made"])
        self.assertIsNone(more["nextCursor"])
        self.unchanged()

    async def test_same_history_minimum_inline(self):
        await self.compare("0.167.0")

    async def test_same_history_current_deferred(self):
        await self.compare("0.180.0")

    async def test_current_may_ignore_both_flags(self):
        await self.compare("0.180.0", ignored=True)

    async def test_sized_image_pages_use_full_content_index_and_private_source_key(self):
        await self.setup_history()
        data = image(2048, 350)
        self.assertGreater(len(data), 2 * 1024 * 1024)
        self.saved(pictures(data)[:1], sourceKey="fixture-message-key:0")
        listing = await self.read(self.args)
        self.assertNotIn("fixture-message-key", json.dumps(listing))
        link = listing["data"][0]["images"][0]["read"]
        self.assertEqual(await self.combine(link, binary=True), data)
        self.assertEqual(len(self.sent(READ)), 3)
        self.assertEqual(self.sent(IMAGES), [{"threadId": self.thread, "turnId": self.turn, "itemId": "user",
                                            "index": 1, "sourceKey": "fixture-message-key:0"}] * 3)
        self.unchanged()

    async def test_passive_ascending_root_preview_and_opaque_continuation(self):
        await self.setup_history()
        self.saved(turns=[{"id": "first", "status": "completed", "items": []},
            {"id": self.turn, "status": "completed", "items": []},
            {"id": "nested", "rootTurnId": self.turn, "status": "completed", "items": [command("ok")]},
            {"id": "last", "status": "interrupted", "items": []}])
        page = await self.read(limit=2)
        self.assertNotEqual(page["nextCursor"], "2")
        more = await self.read(cursor=page["nextCursor"], limit=2)
        self.assertIsNone(more["nextCursor"])
        removal = (page["data"] + more["data"])[1:]
        self.assertEqual([(r["id"], r["logical_turn_id"]) for r in removal],
                         [(self.turn, self.turn), ("nested", self.turn), ("last", "last")])
        self.assertEqual([p["cursor"] for p in self.sent(TURNS)], [None, "2"])
        self.assertTrue(all(p["sortDirection"] == "asc" for p in self.sent(TURNS)))
        item, = (await self.read(more["data"][0]["items_read"]))["data"]
        self.assertEqual(item["turnId"], "nested")
        self.assertEqual(self.sent(ITEMS)[-1]["turnId"], "nested")
        self.unchanged()

    async def test_null_and_empty_are_different_and_facts_keep_the_exact_turn(self):
        await self.setup_history()
        original = [command("actual")]
        facts = [{"firstSeenOrdinal": n, "turnId": self.turn, "sourceItemId": "shell",
                  "record": {"type": "command", "hidden": "NEVER"}} for n in (1, 2, 3)]
        self.saved(original, metadata={"data": [], "nextCursor": None})
        row, = (await self.read())["data"]
        self.assertEqual(row["metadata"], {"data": [], "complete": True})
        self.assertFalse(self.sent(ITEMS))
        meta = {"data": facts[:1], "nextCursor": "1"}
        self.saved(original, metadata=meta, facts=facts)
        row, = (await self.read())["data"]
        self.assertNotIn("NEVER", json.dumps(row))
        link = row["metadata"]["next"]
        more = await self.read(link, limit=1)
        self.assertEqual((more["source"], more["data"][0]["firstSeenOrdinal"]), ("metadata", 2))
        final = await self.read(self.args, cursor=more["nextCursor"], limit=200)
        self.assertEqual(final["data"][0]["firstSeenOrdinal"], 3)
        self.assertIsNone(final["nextCursor"])
        self.assertEqual([(p["turnId"], p["cursor"], p["limit"]) for p in self.sent(METADATA)],
                         [(self.turn, "1", 1), (self.turn, "2", 128)])
        for options in ({"metadata": meta}, {"metadata": meta, "unsupported": [METADATA]}, {"metadata": None}):
            self.saved(original, **options)
            replacement = await self.read(link)
            self.assertEqual(replacement["source"], "items")
            self.assertEqual(replacement["data"][0]["item"]["id"], "shell")
            self.assertIsNone(self.sent(ITEMS)[-1]["cursor"])
        self.unchanged()


class HistoryGuardTest(HistoryHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_history()

    async def test_disabled_fields_retry_the_identical_selection_and_unknown_reader_is_explicit(self):
        self.saved([command("real")], unsupported=["deferImages", "deferOutput", READ])
        row, = (await self.read(self.args))["data"]
        requests = self.sent(ITEMS)
        self.assertEqual(len(requests), 3)
        self.assertTrue(all(p["turnId"] == self.turn and p["threadId"] == self.thread for p in requests))
        self.assertEqual(row["item"]["aggregatedOutput"], "real")
        self.assertTrue(requests[0]["deferImages"] and requests[0]["deferOutput"])
        self.assertNotIn("deferImages", requests[-1])
        self.assertNotIn("deferOutput", requests[-1])
        with self.assertRaises(OptionalCapabilityUnavailable) as error:
            await self.read(row["read"])
        self.assertIn("inline items", str(error.exception.next_steps))
        row, = (await self.read(self.args))["data"]
        self.assertNotIn("read", row)
        self.assertIn("inline items", row["limitation"])
        self.assertEqual(len(self.sent(ITEMS)), 4)
        self.unchanged()

    async def test_unsupported_images_reader_restarts_inline_only(self):
        self.saved(pictures(image()), unsupported=[IMAGES])
        link = (await self.read(self.args))["data"][0]["images"][0]["read"]
        await self.rejects(link, "optional_native_capability_unavailable")
        row = (await self.read(self.args))["data"][0]
        self.assertNotIn("deferImages", self.sent(ITEMS)[-1])
        self.assertTrue(self.sent(ITEMS)[-1]["deferOutput"])
        self.assertEqual(await self.combine(row["images"][0]["read"], binary=True), image())
        self.assertEqual(len(self.sent(IMAGES)), 1)
        self.unchanged()

    async def test_private_fields_never_enter_a_preview_detail_chunk_or_token(self):
        project = self.task["project"]
        code = ("n = (a + b) / 2\npage = n // 3\nhttps://docs.example.org/items/v1?q=source\n"
                "--- a/src/file.py\n+++ b/src/file.py\n--- /dev/null\n" + project + "/src/file.py")
        private = ("Authorization: Bearer NEVER\nAuthorization: Basic NEVER\n"
                   "password=NEVER api_key=NEVER secret=NEVER sk-NEVERxxxxxxxxxxxxxxxx\n"
                   "OPENAI_API_KEY=NEVER GITHUB_TOKEN=NEVER AWS_SECRET_ACCESS_KEY=NEVER\n"
                   "https://user:NEVER@example.org/path https://example.org/api?token=NEVER "
                   "/another/NEVER/attachment C:\\other\\NEVER")
        item = tool(private)
        item["arguments"] = {"accessToken": "NEVER"}
        item["result"].update(_meta={"hidden": "NEVER"}, structuredContent={"reasoning": "NEVER"})
        item["result"]["content"].append({"type": "reasoning", "summary": "NEVER", "text": "NEVER"})
        item["result"]["content"].append({"type": "text", "hidden": True, "text": "NEVER"})
        self.saved([{"id": "message", "type": "agentMessage", "text": code, "rawReasoning": "NEVER",
                     "encryptedContent": "NEVER", "fileEnvironment": {"cwd": "/NEVER"}},
                    {"id": "thought", "type": "reasoning", "summary": ["NEVER"], "content": ["NEVER"]},
                    {"id": "hidden", "type": "rawReasoning", "text": "NEVER"},
                    {"id": "hidden2", "type": "functionCallOutput",
                     "output": [{"type": "encrypted_content", "encrypted_content": "NEVER"}]},
                    {"id": "file", "type": "fileChange", "changes": [{"path": "src/file.py", "diff": code}]},
                    {**command(private), "cwd": project, "encrypted_content": "NEVER",
                     "commandActions": [{"type": "read", "path": project + "/src/file.py", "command": "read file",
                                         "name": "file.py", "hiddenDetail": "NEVER"}]}, item,
                    {"type": "agentMessage", "id": "internal", "phase": "analysis", "text": "NEVER"},
                    {"type": "agentMessage", "id": "moderated", "text": "NEVER",
                     "moderation": {"moderated": True, "display": {"mode": "hide"}}},
                    {"id": "image", "type": "userMessage", "content": [
                        {"type": "image", "url": "https://NEVER/path"}, {"type": "localImage", "path": "/NEVER"},
                        {"type": "image", "fileId": "NEVER"}]}])
        summary, items = await self.read(), await self.read(self.args)
        self.assertNotIn("NEVER", json.dumps([summary, items]))
        self.assertEqual(items["data"][0]["item"]["text"], code)
        self.assertEqual(items["data"][4]["item"]["changes"][0]["diff"], code)
        self.assertEqual(items["data"][5]["item"]["cwd"], project)
        self.assertEqual(items["data"][5]["item"]["commandActions"][0]["path"], project + "/src/file.py")
        for row in items["data"]:
            detail = await self.read(row["read"])
            encoded = json.dumps(detail)
            self.assertNotIn("NEVER", encoded)
            self.assertNotIn("encrypted_content", encoded)
            position = base64.urlsafe_b64decode(row["read"]["cursor"].split(".")[0][5:])
            self.assertNotIn(b"NEVER", position)
            self.assertNotIn(b"docs.example", position)
        self.assertFalse(self.sent(IMAGES))
        self.unchanged()

    async def test_credential_crossing_page_boundary_and_changed_deferred_content(self):
        original = "x" * (1024 * 1024 - 95) + " Bearer NEVER01234567890 " + '雪"\\\n' * 1000
        self.saved([command(original)])
        link = (await self.read(self.args))["data"][0]["read"]
        result = await self.combine(link)
        self.assertNotIn("NEVER", json.dumps(result))
        self.assertEqual(result["item"]["aggregatedOutput"], original.replace("Bearer NEVER01234567890", "[REDACTED]"))
        self.assertEqual(len(self.sent(READ)), 2)
        first = await self.read(link)
        self.saved([command(original + "changed")])
        await self.rejects({**link, "cursor": first["nextCursor"]}, "cursor_expired")
        self.unchanged()

    async def test_missing_changed_out_of_order_and_mismatched_items(self):
        self.saved([command("real"), tool("another")])
        row, other = (await self.read(self.args))["data"]
        self.saved([tool("another")])
        await self.rejects(row["read"], "not_found")
        self.saved([command(None)])
        await self.rejects(row["read"], "state_conflict")
        self.saved([{**command("real"), "command": "changed"}])
        await self.rejects(row["read"], "cursor_expired")
        self.saved([command("real"), tool("another")])
        entry = {"turnId": self.turn, "item": command("real")}
        wrong = {"turnId": self.turn, "item": tool("NEVER")}
        native = self.service.backend.call
        for rows in ([wrong], [wrong, entry], [entry, entry], [{**entry, "turnId": "foreign"}],
                     [{**entry, "threadId": "foreign"}], [{**entry, "item": {**entry["item"], "turnId": "other"}}],
                     [{**entry, "outputDeferred": True}], [{"item": command("NEVER")}]):
            async def reply(method, params, **kwargs):
                if method == READ:
                    return {"data": rows}
                return await native(method, params, **kwargs)
            with patch.object(self.service.backend, "call", reply):
                await self.rejects(row["read"])
        self.assertEqual((await self.read(other["read"]))["data"][0]["item"]["id"], "tool")
        self.unchanged()

    async def test_signed_positions_cannot_switch_owner_session_turn_or_method(self):
        self.saved([command("real"), tool("another")])
        page = await self.read(self.args, limit=1)
        row, = page["data"]
        alternative = await self.start_task(path="other", key="other")
        await self.until(alternative["id"])
        self.calls.clear()
        for token in (row["read"]["cursor"], row["after"]["cursor"], page["nextCursor"]):
            for params in ({"kind": "items"}, {"kind": "turns"}, {"kind": "items", "turn_id": "other"},
                           {"task_id": alternative["id"], "kind": "items", "turn_id": self.turn}):
                await self.rejects({"task_id": self.identity, **params, "cursor": token}, "cursor_expired")
            await self.rejects({**self.args, "cursor": token + "x"}, "cursor_expired")
        self.assertFalse(self.calls)
        self.saved(turns=[{"id": alternative["turn_id"], "status": "completed", "items": [command("NEVER")]}])
        await self.rejects({**self.args, "turn_id": alternative["turn_id"]}, "scope_unverified")
        self.assertFalse(self.sent(ITEMS))
        await self.rejects({**self.args, "turn_id": "unknown"}, "not_found")
        self.assertFalse(self.sent(ITEMS))
        self.store.update("tasks", self.identity, {"session_id": "other"})
        self.calls.clear()
        await self.rejects(row["read"], "cursor_expired")
        self.assertFalse(self.calls)

    async def test_unfiltered_rows_are_checked_and_native_cursor_or_anchor_cannot_be_ignored(self):
        self.saved([command("real"), tool("another")])
        unscoped = {"task_id": self.identity, "kind": "items"}
        page = await self.read(unscoped, limit=1)
        self.assertNotIn("turnId", self.sent(ITEMS)[0])
        self.assertNotIn("deferOutput", self.sent(ITEMS)[0])
        self.assertEqual(page["data"][0]["read"]["turn_id"], self.turn)
        native = self.service.backend.call
        for entry, cursor in (({"turnId": "absent", "item": command("NEVER")}, None),
                              ({"turnId": self.turn, "item": command("NEVER")}, "1"),
                              ({"turnId": self.turn, "item": command("NEVER")}, "changed"),
                              ({"turnId": self.turn, "item": command("NEVER")}, "password=NEVER")):
            async def repeated(method, params, **kwargs):
                if method == ITEMS:
                    return {"data": [entry], "nextCursor": cursor}
                return await native(method, params, **kwargs)
            with patch.object(self.service.backend, "call", repeated):
                await self.rejects({**unscoped, "cursor": page["nextCursor"]})
                await self.rejects(page["data"][0]["after"])
        self.unchanged()

    async def test_ref_and_body_recheck_including_content_index(self):
        original, = pictures(image())[:1]
        self.saved([original], sourceKey="first")
        row = (await self.read(self.args))["data"][0]
        link = row["images"][0]["read"]
        self.saved([original], sourceKey="changed")
        await self.rejects(link, "cursor_expired")
        self.assertFalse(self.sent(IMAGES))
        self.saved([original], sourceKey="first")
        real = self.service.backend.call
        for changes in ({"threadId": "foreign"}, {"turnId": "other"}, {"index": 0}, {"index": True},
                        {"itemId": "wrong"}, {"sourceKey": "password=NEVER"}):
            async def changed(method, params, **kwargs):
                page = await real(method, params, **kwargs)
                if method == READ:
                    page["data"][0]["item"]["content"][1]["imageRef"].update(changes)
                return page
            with patch.object(self.service.backend, "call", changed):
                await self.rejects(link)
        self.assertFalse(self.sent(IMAGES))
        for reply in ({"result": "NEVER"}, {"url": "https://user:NEVER@example.org/image"},
                      {"url": "data:image/png;base64,***"}, {"url": "data:image/png;base64," +
                       base64.b64encode(image() + b"password=NEVER").decode()}):
            async def body(method, params, **kwargs):
                if method == IMAGES:
                    return reply
                return await real(method, params, **kwargs)
            with patch.object(self.service.backend, "call", body):
                await self.rejects(link)
        self.unchanged()

    async def test_closure_account_generation_and_replaced_project_fence_inflight_reads(self):
        self.saved([command("real")])
        for index, change in enumerate(("account", "close", "generation", "project")):
            link = (await self.read(self.args))["data"][0]["read"]
            gate = self.gate_call(f"hold-read-{index}", READ)
            pending = asyncio.create_task(self.read(link))
            await gate.wait()
            service = self.service
            generation = service.backend.generation
            if change == "account":
                service.trust.account_epoch = getattr(service.trust, "account_epoch", 0) + 1
            elif change == "close":
                service.trust.on_ingress({"method": "thread/closed", "params": {"threadId": self.thread}})
            elif change == "generation":
                service.backend.generation += 1
            else:
                project = Path(self.task["project"])
                project.rename(project.with_name("old-project"))
                project.mkdir()
            try:
                gate.release.set()
                with self.assertRaises(BridgeError):
                    await pending
                await self.rejects(link, "cursor_expired")
            finally:
                service.backend.generation = generation

    async def test_restarted_native_connection_rejects_cursor_without_start_or_read(self):
        self.saved([command("real")])
        link = (await self.read(self.args))["data"][0]["read"]
        await self.service.backend.close()
        self.calls.clear()
        await self.rejects(link, "cursor_expired")
        self.assertFalse(self.calls)
        self.assertFalse(self.service.backend.alive)
        await self.service.ensure_backend()
        self.calls.clear()
        await self.rejects(link, "cursor_expired")
        self.assertFalse(self.calls)

    async def test_after_boundary_checks_exclusive_position_before_following_opaque_cursor(self):
        self.saved([command("real"), tool("second"), *pictures(image())])
        first = await self.read(self.args, limit=1)
        after = await self.read(first["data"][0]["after"], limit=1)
        self.assertEqual(after["data"][0]["item"]["id"], "tool")
        self.assertEqual(self.sent(ITEMS)[-1]["sortDirection"], "desc")
        self.assertEqual(self.sent(ITEMS)[-1]["cursor"], {"type": "item", "itemId": "tool"})
        last = await self.read(self.args, cursor=after["nextCursor"])
        self.assertEqual(self.sent(ITEMS)[-1]["cursor"], "2")
        end = await self.read(last["data"][-1]["after"])
        self.assertEqual(end["data"], [])
        self.assertIsNone(end["nextCursor"])
        self.unchanged()

    async def test_list_and_read_support_different_image_fields(self):
        self.saved(pictures(image()))
        row = (await self.read(self.args))["data"][0]
        self.assertTrue(row["images"][0]["deferred"])
        self.saved(pictures(image()), unsupported=["deferImages"])
        await self.rejects(row["images"][0]["read"], "cursor_expired")
        refreshed = (await self.read(self.args))["data"][0]
        self.assertFalse(refreshed["images"][0]["deferred"])
        self.assertNotIn("deferImages", self.sent(ITEMS)[-1])
        self.assertEqual(await self.combine(refreshed["images"][0]["read"], binary=True), image())
        self.assertFalse(self.sent(IMAGES))
        self.unchanged()

    async def test_large_import_can_enter_by_signed_turn_page_after_manual_search_ceiling(self):
        turns = [{"id": f"saved-{n}", "status": "completed", "items": []} for n in range(500)]
        self.saved(turns=[*turns, {"id": "older", "status": "completed", "items": [command("intended")]}])
        await self.rejects({**self.args, "turn_id": "older"}, "not_found")
        self.assertEqual(len(self.sent(TURNS)), 5)
        self.assertFalse(self.sent(ITEMS))
        first = await self.read(limit=200)
        second = await self.read(cursor=first["nextCursor"], limit=200)
        last = await self.read(cursor=second["nextCursor"], limit=200)
        link = last["data"][-1]["items_read"]
        row = (await self.read(link))["data"][0]
        self.assertEqual(self.sent(TURNS)[-1]["cursor"], "400")
        self.assertEqual((await self.read(row["read"]))["data"][0]["item"]["aggregatedOutput"], "intended")
        self.unchanged()

    async def test_quarantine_only_exposes_previously_owned_boundary(self):
        self.saved([command("NEVER")])
        self.service.protocol_quarantine.add(self.identity)
        local = await self.read()
        self.assertEqual(local["source"], "local")
        self.assertEqual(local["data"], [{"id": self.turn, "logical_turn_id": self.turn, "status": "completed"}])
        self.assertIsNone(local["nextCursor"])
        self.assertNotIn("NEVER", json.dumps(local))
        await self.rejects(self.args, "scope_unverified")
        self.assertFalse(self.calls)
        self.unchanged()

    async def test_newer_turn_and_same_account_refresh_leave_saved_selection_intact(self):
        self.saved([command("intended")])
        link = (await self.read(self.args))["data"][0]["read"]
        self.service.trust.on_ingress({"method": "account/updated", "params": {"reason": "workspaceRoutingReady"}})
        self.saved(turns=[{"id": self.turn, "status": "completed", "items": [command("intended")]},
                          {"id": "later", "status": "inProgress", "items": [command("NEVER")]}])
        page = await self.read(link)
        self.assertEqual(page["data"][0]["item"]["aggregatedOutput"], "intended")
        self.assertEqual(self.sent(READ)[0]["turnId"], self.turn)
        self.unchanged()

    async def test_changed_or_malformed_metadata_and_missing_source_item_are_distinct(self):
        fact = {"turnId": self.turn, "record": {"type": "reasoning", "query": "NEVER"}, "firstSeenOrdinal": 7}
        meta = {"data": [fact], "nextCursor": "1"}
        self.saved(metadata=meta, facts=[fact])
        row = (await self.read())["data"][0]
        self.assertNotIn("NEVER", json.dumps(row))
        link = row["metadata"]["next"]
        self.saved(metadata={**meta, "nextCursor": "2"})
        await self.rejects(link, "cursor_expired")
        self.assertFalse(self.sent(METADATA))
        self.saved(metadata=meta, facts=[fact])
        real = self.service.backend.call
        for response in ({"data": []}, {"data": [], "unavailableTurnIds": ["foreign"]},
                         {"data": [{**fact, "turnId": "foreign"}], "unavailableTurnIds": []},
                         {"data": [], "nextCursor": "1", "unavailableTurnIds": []}):
            async def altered(method, params, **kwargs):
                if method == METADATA:
                    return response
                return await real(method, params, **kwargs)
            with patch.object(self.service.backend, "call", altered):
                await self.rejects(link)
        self.assertFalse(self.sent(ITEMS))
        self.unchanged()
