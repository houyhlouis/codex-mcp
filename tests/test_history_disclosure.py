"""History boundary, visibility and error disclosure through real fake-backend pipes."""

import json
import unittest
from unittest.mock import patch

from codex_local_mcp import broker
from codex_local_mcp.history_access import ITEMS, METADATA
from codex_local_mcp.security import BridgeError, redact
from codex_local_mcp.tools import tool_failure
from tests import test_broker_deadlines, test_mcp
from tests.test_history_reads import HistoryHarness, command, image, pictures, tool


SECRET = ("opaque?token=NEVER", "postgresql://alice:NEVER@host/db", "Cookie: sessionid=NEVER",
          "https://alice:NEVER@example.org/public", "abc?token%3DNEVER", "ghp_NEVERabcdefghijk")
ORDINARY = "item #18:α/slot+1@local"


class DisclosureTest(HistoryHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.setup_history()

    async def test_binary_pixels_are_not_uri_credentials(self):
        data = image(rgb=b"//@")
        self.saved(pictures(data))
        link = (await self.read(self.args))["data"][0]["images"][0]["read"]
        self.assertEqual(await self.combine(link, binary=True), data)
        self.unchanged()

    async def test_hidden_metadata_row_record_files_activity_and_errors(self):
        records = [{"type": "webSearch", "query": "NEVER", "hidden": True, "queries": [], "links": []},
                   {"type": "fileEdits", "files": [{"path": "NEVER", "private": True}, {"path": "shown.py"}]},
                   {"type": "agent", "activity": {"visibility": "hidden", "type": "NEVER"}},
                   {"type": "webSearch", "query": "NEVER"}, {"type": "command"}]
        facts = [{"turnId": self.turn, "firstSeenOrdinal": n, "record": record} for n, record in enumerate(records)]
        facts[3]["hidden"] = True
        items = [{**tool("ok"), "error": {"hidden": True, "message": "NEVER"}},
                 {"id": "outer", "type": "agentMessage", "text": "ok"}]
        turn = {"id": self.turn, "items": items, "status": "completed",
                "error": {"private": True, "message": "NEVER"}, "metadata": {"data": facts[:1], "nextCursor": "1"}}
        self.saved(turns=[turn], facts=facts)
        summary = await self.read()
        more = await self.read(summary["data"][0]["metadata"]["next"])
        listing = await self.read(self.args)
        detail = await self.read(listing["data"][0]["read"])
        self.assertNotIn("NEVER", json.dumps(redact([summary, more, listing, detail])))
        self.assertEqual(more["data"][0]["record"]["files"], [{"path": "shown.py"}])
        self.assertEqual(detail["data"][0]["item"]["result"]["content"][0]["text"], "ok")
        native = self.service.backend.call

        async def hidden(method, params, **kwargs):
            page = await native(method, params, **kwargs)
            if method == ITEMS:
                page["data"][1].update(hidden=True, item={"id": "outer", "type": "agentMessage", "text": "NEVER"})
            return page

        with patch.object(self.service.backend, "call", hidden):
            hidden_row = (await self.read(self.args))["data"][1]
            self.assertNotIn("NEVER", json.dumps(hidden_row))
            self.assertNotIn("read", hidden_row)
        self.unchanged()

    async def test_project_paths_uri_credentials_cookies_arithmetic_and_visible_web_actions(self):
        project = self.task["project"]
        sample = ('n = a /2\nvalue /width\nurl = "https://docs.example.org/tutorial?q=test"\n'
                  f'file "{project}/directory with spaces/source.py"\n')
        path = "/Users/Other Name/private/NEVER.txt"
        private = ('DATABASE_URL=postgresql://alice:NEVER@host/db\nCookie: sessionid=NEVER; login=NEVER\n'
                   'Set-Cookie: user=NEVER; Path=/\nfile "' + path + '"')
        url = "https://docs.example.org/tutorial?q=test"
        self.saved([command(sample + private), {"type": "imageView", "id": ORDINARY, "path": path},
                    {"type": "webSearch", "id": "web", "query": "example", "action": {"type": "openPage", "url": url}},
                    {"type": "fileChange", "id": "edit", "changes": [{"path": path, "diff": "+ safe",
                        "kind": {"type": "update", "move_path": path}}]},
                    {"type": "dynamicToolCall", "id": "dynamic", "tool": "display", "arguments": {},
                     "status": "completed", "contentItems": [{"type": "inputImage",
                        "imageUrl": pictures(image())[0]["content"][1]["url"]}]}])
        listing = await self.read(self.args)
        items = [(await self.read(row["read"]))["data"][0]["item"] for row in listing["data"]]
        self.assertNotIn("NEVER", json.dumps(redact([await self.read(), listing, items])))
        self.assertTrue(items[0]["aggregatedOutput"].startswith(sample))
        self.assertEqual(items[1], {"id": ORDINARY, "type": "imageView", "path": "[PATH]"})
        self.assertEqual(items[2]["action"], {"type": "openPage", "url": url})
        self.assertEqual(items[3]["changes"][0]["kind"]["move_path"], "[PATH]")
        self.assertIn("Codex", items[4]["contentItems"][0]["limitation"])
        self.assertIn("structured", items[4]["disclosure"])
        self.unchanged()

    async def test_source_literals_and_quoted_paths_in_messages_and_diffs(self):
        project = self.task["project"]
        source = (r'''message = "\n".join(records); base.split('/'); re.search(r'\d+', t)''' + "\n"
                  r'''re.search("\\d+", t); root = "/"; base.split("\\"); x = n /2''' + "\n"
                  f'keep "  {project}/directory with spaces/source.py  " and https://docs.example.org/test\n')
        private = ('''file "file:///Users/Other Name/private/NEVER.txt" and '/Users/Other Name/NEVER'\n'''
                   r'''file "C:\Users\Other Name\NEVER" and '\\fileserver\private share\NEVER' ''' + "\n"
                   '''item `FILE:///C:/Other Name/NEVER` then "  /Users/O'Neil Name/NEVER  " end''')
        masked = ('''file "[PATH]" and '[PATH]'\n'''
                  '''file "[PATH]" and '[PATH]' \n'''
                  '''item `[PATH]` then "[PATH]" end''')
        text = source + private + "\n" + source
        expected = source + masked + "\n" + source
        self.saved([{"id": "message", "type": "agentMessage", "text": text},
                    {"id": "patch", "type": "fileChange", "changes": [
                        {"path": "src/test.py", "kind": {"type": "update"}, "diff": text}]},
                    {"id": "literal", "type": "imageView", "path": "/"},
                    {"id": "structured", "type": "imageView", "path": r"\d+"}])
        summary = await self.read()
        rows = (await self.read(self.args))["data"]
        for items in (summary["data"][0]["items"], [row["item"] for row in rows],
                      [redact((await self.read(row["read"]))["data"][0]["item"]) for row in rows]):
            self.assertEqual(items[0]["text"], expected)
            self.assertEqual(items[1]["changes"][0]["diff"], expected)
            self.assertEqual(items[1]["changes"][0]["path"], "src/test.py")
            self.assertEqual([item["path"] for item in items[2:]], ["[PATH]", "[PATH]"])
        self.unchanged()

    async def test_collaboration_shows_visible_peer_messages_only_for_owned_receivers(self):
        task = self.service.task(self.identity)
        for receiver, session in (("peer", self.thread), ("private-peer", self.thread), ("unrelated", "not-ours")):
            self.service.lifecycle.create({**task, "id": receiver, "thread_id": receiver, "session_id": session,
                "parent_task_id": self.identity, "native_child": True, "root_task_id": self.identity, "turn_id": None})
        self.before = self.store.db.total_changes
        states = {key: {"message": "NEVER", "status": "completed"}
                  for key in ("unknown", "unrelated", "private-peer", "not-a-receiver")}
        states["private-peer"]["hidden"] = True
        states["peer"] = {"message": "Visible test report. Cookie: sid=NEVER", "status": "completed"}
        self.saved([{"type": "collabAgentToolCall", "id": "join", "tool": "wait", "status": "completed",
                    "senderThreadId": self.thread, "receiverThreadIds": ["peer", "private-peer", "unknown", "unrelated"],
                    "agentsStates": states, "prompt": "NEVER"}])
        listing = await self.read(self.args)
        detail = await self.read(listing["data"][0]["read"])
        self.assertNotIn("NEVER", json.dumps([await self.read(), listing, detail]))
        shown = detail["data"][0]["item"]["agentsStates"]
        self.assertEqual(set(shown), {"peer"})
        self.assertIn("Visible test report", shown["peer"]["message"])
        self.unchanged()

    async def test_opaque_positions_and_identity_fallbacks_never_sign_or_echo_credentials(self):
        self.saved([command("ok")])
        native = self.service.backend.call
        for secret in SECRET:
            async def supplied(method, params, **kwargs):
                page = await native(method, params, **kwargs)
                if method == ITEMS:
                    page["nextCursor"] = secret
                return page
            with patch.object(self.service.backend, "call", supplied):
                await self.rejects(self.args, "scope_unverified")
            invalid = {**self.args, "turn_id": secret}
            error = await self.rejects(invalid, "scope_unverified")
            self.assertEqual(error.ids["turn_id"], "[REDACTED]")
            reply = tool_failure(BridgeError("fixture"), "codex_history", invalid)
            self.assertEqual(reply["error"]["ids"], {"task_id": self.identity, "turn_id": "[REDACTED]"})
            self.saved([{**command("ok"), "id": secret}])
            await self.rejects(self.args, "scope_unverified")
            self.saved([command("ok")])
        self.unchanged()

    async def test_equal_projections_cannot_join_changed_native_entries(self):
        # Neither the private arguments nor this file path may be disclosed.
        # Nevertheless they distinguish a different invocation of the same tool.
        self.saved([{**tool("ok"), "arguments": {"key": "previous"}},
                    {**command("ok"), "cwd": "/other/one"}])
        a, b = (await self.read(self.args))["data"]
        self.saved([{**tool("NEVER"), "arguments": {"key": "next"}},
                    {**command("NEVER"), "cwd": "/other/two"}])
        for row in (a, b):
            await self.rejects(row["read"], "cursor_expired")
            await self.rejects(row["after"], "cursor_expired")
        large = tool("visible" * 160000)
        large["result"]["_meta"] = {"private": "one"}
        self.saved([large])
        link = (await self.read(self.args))["data"][0]["read"]
        first = await self.read(link)
        large["result"]["_meta"] = {"private": "two"}
        self.saved([large])
        await self.rejects({**link, "cursor": first["nextCursor"]}, "cursor_expired")
        self.unchanged()

    async def test_terminal_and_interpage_anchors_do_not_restart_when_both_directions_are_ignored(self):
        self.saved([command("first"), tool("middle"), *pictures(image())])
        full = await self.read(self.args)
        first = await self.read(self.args, limit=1)
        second = await self.read(self.args, cursor=first["nextCursor"], limit=1)
        self.assertEqual(second["data"][0]["item"]["id"], "tool")
        native = self.service.backend.call

        async def ignore(method, params, **kwargs):
            return await native(method, {**params, "cursor": None} if method == ITEMS else params, **kwargs)

        with patch.object(self.service.backend, "call", ignore):
            for row in (full["data"][1], full["data"][-1], second["data"][0]):
                await self.rejects({**row["after"], "limit": 1}, "scope_unverified")
            await self.rejects({**self.args, "cursor": second["nextCursor"]}, "scope_unverified")

        async def false_continuation(method, params, **kwargs):
            page = await native(method, params, **kwargs)
            if method == ITEMS and params.get("sortDirection") == "asc":
                page["nextCursor"] = "bogus"
            return page
        with patch.object(self.service.backend, "call", false_continuation):
            await self.rejects(full["data"][-1]["after"], "scope_unverified")
            await self.rejects(full["data"][-2]["after"], "scope_unverified")
        self.unchanged()

    async def test_metadata_uses_whole_fact_and_detects_restarts_even_at_end(self):
        facts = [{"turnId": self.turn, "sourceItemId": "shell", "firstSeenOrdinal": 1,
                  "record": {"type": "webSearch", "query": text}} for text in ("one", "two", "three")]
        self.saved([command("ok")], metadata={"data": facts[:1], "nextCursor": "1"}, facts=facts)
        link = (await self.read())["data"][0]["metadata"]["next"]
        second = await self.read(link, limit=1)
        third = await self.read(self.args, cursor=second["nextCursor"])
        self.assertEqual([p["data"][0]["record"]["query"] for p in (second, third)], ["two", "three"])
        native = self.service.backend.call

        async def ignore(method, params, **kwargs):
            return await native(method, {**params, "cursor": None} if method == METADATA else params, **kwargs)

        with patch.object(self.service.backend, "call", ignore):
            await self.rejects(link, "scope_unverified")
            await self.rejects({**self.args, "cursor": second["nextCursor"]}, "scope_unverified")
        self.unchanged()


class HistoryErrorIpcTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_mcp.MCPTest.asyncSetUp
    client = test_mcp.MCPTest.client

    async def test_frontend_and_direct_broker_argument_errors_keep_only_safe_identities(self):
        client = await self.client()
        await client.tool("codex_projects")
        for secret in SECRET:
            args = {"task_id": ORDINARY, "turn_id": secret}
            with self.assertRaises(BridgeError) as native:
                await broker.rpc(self.config, "tool", name="codex_history", args=args)
            self.assertEqual(native.exception.ids, {"task_id": ORDINARY, "turn_id": "[REDACTED]"})
            self.assertNotIn("NEVER", json.dumps(native.exception.as_dict()))
            message = await client.request("tools/call", {"name": "codex_history",
                "arguments": {"task_id": secret, "kind": "items", "turn_id": ORDINARY}})
            self.assertTrue(message["result"]["isError"])
            self.assertNotIn("NEVER", json.dumps(message))


class HistoryTimeoutTest(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_broker_deadlines.MockDeadlineTest.asyncSetUp

    async def test_transport_fallback_only_changes_unsafe_history_ids(self):
        args = {"task_id": ORDINARY, "turn_id": SECRET[0]}
        for name in ("codex_history", "codex_get"):
            with self.assertRaises(BridgeError) as raised:
                await broker.rpc(self.config, "tool", name=name, args=args, timeout=0)
            self.assertEqual(raised.exception.code, "transport_unavailable")
            expected = {**args, "turn_id": "[REDACTED]"} if name == "codex_history" else args
            self.assertEqual(raised.exception.ids, expected)
