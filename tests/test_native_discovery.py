"""Native discovery is a scoped frontend read. Legacy cursors remain native."""

import json
from unittest.mock import patch

from codex_local_mcp import tools
from codex_local_mcp.backend import OptionalCapabilityUnavailable
from codex_local_mcp.contract import MCP_MODERN_VERSION, MCP_VERSIONS
from codex_local_mcp.native_sessions import RESTART, SOURCES
from codex_local_mcp.profiles import catalog_for
from codex_local_mcp.security import BridgeError
from tests.test_mcp_errors import call
from tests.test_service import ServiceHarness


LIST = "codex_list"
OLD = "codex_sessions"


class NativeDiscoveryTest(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.other = self.base / "another"
        self.other.mkdir()
        options = {"cwd": str(self.root), "runtimeWorkspaceRoots": [str(self.root)]}
        self.scope = {"workdir": str(self.root)}
        self.threads = {tid: {"id": tid, "options": options, "turns": [], "name": "literal codex_sessions"}
                        for tid in ("child", "one", "two", "archived")}
        self.threads["child"].update(parent_id="one", session_id="one")
        self.threads["archived"]["archived"] = True
        (self.state / "fake-history.json").write_text(json.dumps(self.threads), encoding="utf-8")
        await self.service.ensure_backend(passive=True)

    async def exchange(self, config, method, *, name, args):
        self.assertIn(method, ("native_discovery", "tool"))
        if method == "native_discovery":
            self.assertEqual((name, args["action"]), (OLD, "list"))
        return await tools.dispatch(self.service, name, args, native_discovery=method == "native_discovery")

    async def invoke(self, name, values, *, profile="full", version=MCP_MODERN_VERSION, error=None):
        frame, starts, sends = await call(version, {"name": name, "arguments": values}, profile=profile,
                                          exchange=self.exchange)
        self.assertEqual((starts, sends), (1, 1), frame)
        reply = frame["result"]
        self.assertIs(reply["isError"], bool(error), reply)
        body = json.loads(reply["content"][0]["text"])
        if version >= "2025-06-18":
            self.assertEqual(reply["structuredContent"], body)
            descriptor = next(d for d in catalog_for(version, profile) if d["name"] == name)
            tools.validate(body, descriptor["outputSchema"])
        if error:
            self.assertEqual(body["error"]["code"], error)
            return body["error"]
        return body

    async def page(self, *, error=None, **fields):
        return await self.invoke(LIST, {**self.scope, "source": "native", "limit": 1, **fields}, error=error)

    async def test_empty_filtered_page_can_resume_both_dialects_without_registering(self):
        changes = self.store.db.total_changes
        with patch.object(self.service.backend, "call", wraps=self.service.backend.call) as native, \
                patch.object(self.service, "register_project", side_effect=AssertionError("registered project")), \
                patch.object(self.service, "_admit", side_effect=AssertionError("reservation")):
            for version in MCP_VERSIONS:
                for legacy in (False, True):
                    with self.subTest(version=version, legacy=legacy):
                        native.reset_mock()
                        profile, name = ("v0.4-full", OLD) if legacy else ("full", LIST)
                        values = {**self.scope, "limit": 1, **({} if legacy else {"source": "native"})}
                        seen = []
                        for index in range(3):
                            page = await self.invoke(name, values, profile=profile, version=version)
                            self.assertNotIn("tasks", page)
                            if not index:
                                self.assertEqual(page["sessions"], [])
                            for row in page["sessions"]:
                                self.assertNotIn("task_id", row)
                                self.assertEqual(row["name"], "literal codex_sessions")
                                if legacy:
                                    self.assertNotIn("thread_id", row)
                                else:
                                    self.assertEqual(row["thread_id"], row["id"])
                                seen.append(row["id"])
                            if legacy:
                                self.assertNotIn("source", page)
                                self.assertNotIn("next_cursor", page)
                                token = page["nextCursor"]
                                self.assertEqual(token, str(index + 1) if index < 2 else None)
                            else:
                                self.assertEqual(page["source"], "native")
                                self.assertNotIn("nextCursor", page)
                                token = page["next_cursor"]
                                self.assertNotIn(token, ("1", "2"))
                            if index < 2:
                                self.assertTrue(token)
                                values["cursor"] = token
                            else:
                                self.assertIsNone(token)
                        self.assertEqual(seen, ["one", "two"])
                        self.assertEqual([c.args[0] for c in native.await_args_list], ["thread/list"] * 3)
                        self.assertEqual([c.args[1]["cursor"] for c in native.await_args_list], [None, "1", "2"])
                        self.assertTrue(all(c.args[1]["sourceKinds"] == list(SOURCES) for c in native.await_args_list))
        self.assertEqual(self.store.db.total_changes, changes)
        self.assertEqual(self.store.all("projects"), [])
        self.assertEqual(self.store.all("tasks"), [])
        self.assertFalse(self.store.claims(include_inactive=True))

    async def test_changed_scope_generation_and_cross_source_tokens_never_reach_native(self):
        project = self.service.select_project(str(self.root))
        for tid in ("A", "B", "C"):
            self.service.lifecycle.create({"id": tid, "thread_id": "bridge-" + tid, "project": str(self.root),
                "project_id": project["id"], "status": "idle", "turn_id": None})
        queries = {LIST: {"source": "bridge", "limit": 1}, "codex_events": {"view": "outcome", "limit": 1}}
        listing = await self.invoke(LIST, queries[LIST])
        events = await self.invoke("codex_events", queries["codex_events"])
        self.assertEqual(listing["source"], "bridge")
        self.assertNotIn("next_offset", listing)
        self.assertNotIn("tasks_next_offset", events)
        token = (await self.page())["next_cursor"]
        with patch.object(self.service.backend, "call", side_effect=AssertionError("crossed source")) as rpc:
            for change in ({"archived": True}, {"workdir": str(self.other)}, {"cursor": "1"},
                           {"cursor": token + "x"}, {"cursor": listing["next_cursor"]},
                           {"cursor": events["tasks_next_cursor"]}):
                with self.subTest(change=change):
                    error = await self.page(error="cursor_expired", **{"cursor": token, **change})
                    self.assertEqual(error["next_steps"], [RESTART])
                    self.assertIsNone(error["resume_cursor"])
            for name, field in ((LIST, "cursor"), ("codex_events", "tasks_cursor")):
                error = await self.invoke(name, {**queries[name], field: token}, error="cursor_expired")
                self.assertIn("Restart", error["next_steps"][0])
                self.assertNotIn("offset", error["message"])
            with patch.object(self.service.backend, "generation", self.service.backend.generation + 1):
                await self.page(cursor=token, error="cursor_expired")
            with patch.object(self.service.resources, "connection", "replaced"):
                await self.page(cursor=token, error="cursor_expired")
            with self.store.transaction():
                self.store.db.execute("UPDATE supervision_state SET retention_epoch=retention_epoch+1")
            await self.page(cursor=token, error="cursor_expired")
            rpc.assert_not_called()

    async def test_bridge_and_outcome_scans_do_not_acknowledge_hidden_or_new_tasks(self):
        project = self.service.select_project(str(self.root))

        def create(tid):
            self.service.lifecycle.create({"id": tid, "thread_id": "bridge-" + tid, "project": str(self.root),
                "project_id": project["id"], "status": "completed", "turn_id": None})

        for tid in ("oldest", "older", "hidden", "first"):
            create(tid)
        scans = ((LIST, {"view": "compact"}, "tasks", "next_cursor", "cursor"),
                 ("codex_events", {"view": "outcome"}, "outcomes", "tasks_next_cursor", "tasks_cursor"))
        pages = {}
        with patch.object(self.service.backend, "call", side_effect=AssertionError("unexpected native read")):
            for profile in ("full", "core"):
                for name, query, entries, key, _ in scans:
                    page = await self.invoke(name, {**query, "limit": 1}, profile=profile)
                    self.assertEqual([row["id"] for row in page[entries]], ["first"])
                    self.assertIsNotNone(page[key])
                    pages[profile, name] = page
            self.service.lifecycle.archive("hidden", "delete")
            self.service.lifecycle.metadata("older", {"name": "changed"})
            create("new-after-position")
            for (profile, name), page in pages.items():
                _, query, entries, key, field = next(scan for scan in scans if scan[0] == name)
                seen = []
                for _ in range(2):
                    page = await self.invoke(name, {**query, "limit": 1, field: page[key]}, profile=profile)
                    row, = page[entries]
                    seen.append(row["id"])
                    if name == "codex_events":
                        self.assertNotIn("tasks_next_offset", page)
                        self.assertEqual(page["cursors"], {row["id"]: row["cursor"]})
                    else:
                        self.assertNotIn("next_offset", page)
                self.assertEqual(seen, ["older", "oldest"])
                self.assertIsNone(page[key])

    async def test_replaced_directory_and_closed_backend_require_a_fresh_scan(self):
        first = await self.page()
        token = first["next_cursor"]
        held = self.base / "original"
        self.root.rename(held)
        self.root.mkdir()
        with patch.object(self.service.backend, "call", side_effect=AssertionError("replacement")):
            await self.page(cursor=token, error="cursor_expired")
        self.root.rmdir()
        held.rename(self.root)
        await self.service.backend.close()
        with patch.object(self.service.backend, "start", side_effect=AssertionError("stale token started Codex")):
            await self.page(cursor=token, error="cursor_expired")
        self.assertTrue((await self.page())["next_cursor"])

    async def test_optional_scoped_method_failure_and_oversized_tokens_are_not_downgraded(self):
        backend = self.service.backend
        backend.version = "codex-cli 0.180.0"
        unsupported = OptionalCapabilityUnavailable("thread/list", backend.version, {}, field="currentAccountOnly")
        with patch.object(backend, "call", side_effect=unsupported) as native:
            error = await self.page(error="optional_native_capability_unavailable")
            self.assertEqual(error["field"], "currentAccountOnly")
            self.assertTrue(native.await_args.args[1]["currentAccountOnly"])
            native.assert_awaited_once()
        for token, code in (("x" * 100000, "result_too_large"), ("password=SECRET", "scope_unverified")):
            with patch.object(backend, "call", return_value={"data": [], "nextCursor": token}) as native:
                error = await self.page(error=code)
                self.assertEqual(error["next_steps"], [RESTART])
                self.assertNotIn("SECRET", json.dumps(error))
                native.assert_awaited_once()
        with patch.object(tools, "RESULT_BUDGET", 100):
            for name, profile, extra in ((LIST, "full", {"source": "native"}), (OLD, "v0.4-full", {})):
                await self.invoke(name, {**self.scope, **extra}, profile=profile, error="result_too_large")
        self.assertEqual(self.store.all("projects"), [])

    async def test_connection_change_during_listing_and_even_empty_cursor_cycles_stop(self):
        backend = self.service.backend
        generation = backend.generation

        async def changed(*unused):
            backend.generation += 1
            return {"data": [], "nextCursor": "other"}

        with patch.object(backend, "generation", generation), patch.object(backend, "call", changed):
            error = await self.page(error="cursor_expired")
            self.assertEqual(error["next_steps"], [RESTART])
        pages = [{"data": [], "nextCursor": cursor} for cursor in ("A", "B", "A", "B")]
        with patch.object(backend, "call", side_effect=pages) as native:
            token = (await self.page())["next_cursor"]
            for _ in range(2):
                token = (await self.page(cursor=token))["next_cursor"]
            error = await self.page(cursor=token, error="cursor_expired")
            self.assertEqual(error["next_steps"], [RESTART])
            self.assertEqual(native.await_count, 4)
