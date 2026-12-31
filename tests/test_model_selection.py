"""Model selection follows native page and row order on every operation."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, call, patch

from codex_local_mcp.model_catalog import Context
from codex_local_mcp.security import BridgeError
from codex_local_mcp.tools import dispatch
from tests.test_service import ServiceHarness


def catalog():
    pages = {}
    for i, cursor in enumerate((None, "second", "third"), 1):
        row = {"id": f"id{i}", "model": f"model{i}", "isDefault": i == 2,
               "defaultReasoningEffort": "low", "supportedReasoningEfforts": [{"reasoningEffort": "low"}]}
        pages[cursor] = {"data": [row], "nextCursor": {1: "second", 2: "third"}.get(i)}
    return pages


class ModelSelectionTest(ServiceHarness):
    @contextmanager
    def model_pages(self, pages):
        # Exercise the same config and requirements reads as production.
        # Supply only synthetic model pages, never a synthetic session grant.
        models = AsyncMock(side_effect=pages)
        native = self.service.backend.call

        async def lookup(method, params, **kwargs):
            if method in ("config/read", "configRequirements/read"):
                return await native(method, params, **kwargs)
            self.assertEqual(method, "model/list")
            kwargs["before_send"]()
            return await models(method, params)

        with patch.object(self.service.backend, "call", lookup):
            yield models

    async def test_model_page_rejects_invalid_rows_and_unusable_continuations_before_presentation(self):
        await self.service.ensure_backend(passive=True)
        row, = catalog()[None]["data"]
        cases = [None, {}, {"data": None}, {"data": [None]}, {"data": ["PRIVATE"]},
                 {"data": [{**row, "id": 1}]}, {"data": [{**row, "model": None}]},
                 {"data": [{**row, "supportedReasoningEfforts": [{"reasoningEffort": False}]}]}]
        cases.extend({"data": [row], "nextCursor": value} for value in
                     ("", 0, False, [], {}, "x" * 100001, "password=PRIVATE", "previous", "\ud800"))
        cases.extend({"data": [{**row, "inputModalities": v}]} for v in (None, "image", [True], ["unknown"]))
        changes = self.store.db.total_changes
        with self.model_pages([{"data": [], "nextCursor": "previous"}]):
            first = await dispatch(self.service, "codex_models", {"limit": 1})
        self.assertNotIn("previous", first["nextCursor"])
        for i, page in enumerate(cases):
            with (self.subTest(case=i), self.model_pages([page]) as read,
                  self.assertRaises(BridgeError) as caught):
                await dispatch(self.service, "codex_models", {"cursor": first["nextCursor"], "limit": 1})
            self.assertEqual(caught.exception.code, "native_protocol_incompatible")
            self.assertIn("without a cursor", str(caught.exception))
            self.assertNotIn("PRIVATE", str(caught.exception.as_dict()))
            read.assert_awaited_once_with("model/list", {"cursor": "previous", "limit": 1})
        self.assertEqual(self.store.db.total_changes, changes)

    async def test_terminal_absence_and_null_and_exact_cursor_limit_are_preserved(self):
        await self.service.ensure_backend(passive=True)
        after = "雪" * 100000
        for terminal in ({}, {"nextCursor": None}):
            first = {"data": [], "nextCursor": after}
            final = {"data": catalog()["second"]["data"], **terminal}
            with self.model_pages([first, final, first, final]) as read:
                result = await dispatch(self.service, "codex_models", {})
                self.assertNotEqual(result["nextCursor"], after)
                self.assertLess(len(result["nextCursor"]), 128)
                last = await dispatch(self.service, "codex_models", {"cursor": result["nextCursor"]})
                self.assertEqual("nextCursor" in last, "nextCursor" in terminal)
                self.assertIsNone(last.get("nextCursor"))
                self.assertEqual(await self.service.choose_model(), ("model2", "low"))
                self.assertEqual([r.args[1]["cursor"] for r in read.await_args_list], [None, after] * 2)

    async def test_even_a_matching_model_on_a_bad_or_cyclic_page_cannot_start_work(self):
        project = self.service.projects("select", str(self.root))
        await self.service.ensure_backend(passive=True)
        row, = catalog()["second"]["data"]
        for i, tokens in enumerate((("",), ("password=PRIVATE",), ("0", "0"), ("a", "b", "a"))):
            pages = [{"data": [], "nextCursor": token} for token in tokens]
            pages[-1]["data"] = [row]
            with self.subTest(case=i), self.model_pages(pages) as read:
                args = {"operation_id": f"bad-cursor-{i}", "prompt": "Do not start", "project_id": project["id"]}
                for _ in range(2):
                    with self.assertRaises(BridgeError) as rejected:
                        await dispatch(self.service, "codex_start", args)
                    expected = "invalid_arguments" if len(tokens) == 3 else "native_protocol_incompatible"
                    self.assertEqual(rejected.exception.code, expected)
                    self.assertNotIn("PRIVATE", str(rejected.exception.as_dict()))
                self.assertEqual(read.await_args_list,
                                 [call("model/list", {"cursor": c, "limit": 100}) for c in (None, *tokens[:-1])])
                self.assertFalse(self.store.all("tasks"))

    async def test_selection_stops_at_first_matching_page_by_id_name_or_default(self):
        pages = catalog()
        pages["third"]["data"][0]["isDefault"] = True
        for model, expected, count in (("id1", "model1", 1), ("model1", "model1", 1),
                                       (None, "model2", 2), ("id3", "model3", 3)):
            with self.subTest(model=model), patch.object(Context, "page", side_effect=pages.__getitem__) as read:
                self.assertEqual(await self.service.choose_model(model), (expected, "low"))
                self.assertEqual(read.await_args_list, [call(None), call("second"), call("third")][:count])

    async def test_first_duplicate_wins_even_when_only_a_later_row_supports_the_options(self):
        pages = catalog()
        duplicate = {**pages["second"]["data"][0], "id": "model1", "defaultReasoningEffort": "high",
                     "supportedReasoningEfforts": [{"reasoningEffort": "high"}], "serviceTiers": [{"id": "fast"}]}
        pages[None]["data"].append(duplicate)
        pages["second"]["data"] = [duplicate]
        with patch.object(Context, "page", side_effect=pages.__getitem__) as read:
            self.assertEqual(await self.service.choose_model("model1", service_tier="default"), ("model1", "low"))
            for option, message in (({"effort": "high"}, "reasoning effort"), ({"service_tier": "fast"}, "tier")):
                with self.assertRaisesRegex(BridgeError, message) as rejected:
                    await self.service.choose_model("model1", **option)
                self.assertEqual(rejected.exception.code, "invalid_arguments")
            self.assertEqual(read.await_args_list, [call(None)] * 3)

    async def test_missing_explicit_or_default_model_and_nonterminating_cursor(self):
        pages = catalog()
        pages["second"]["data"] = []
        for model in ("missing", None):
            with patch.object(Context, "page", side_effect=pages.__getitem__) as read:
                with self.assertRaisesRegex(BridgeError, "visible Codex catalog") as missing:
                    await self.service.choose_model(model)
                self.assertEqual(missing.exception.code, "invalid_arguments")
                self.assertEqual(read.await_args_list, [call(None), call("second"), call("third")])
        pages["third"]["nextCursor"] = "second"
        with patch.object(Context, "page", side_effect=pages.__getitem__) as read:
            with self.assertRaisesRegex(BridgeError, "pagination") as loop:
                await self.service.choose_model("missing")
            self.assertEqual(loop.exception.code, "invalid_arguments")
            self.assertEqual(read.await_args_list, [call(None), call("second"), call("third")])

    async def test_unbounded_distinct_cursors_still_stop_at_the_catalog_limit(self):
        def page(cursor):
            return {"data": [], "nextCursor": str(int(cursor or 0) + 1)}

        with patch.object(Context, "page", side_effect=page) as read:
            with self.assertRaisesRegex(BridgeError, "pagination") as loop:
                await self.service.choose_model("missing")
            self.assertEqual(loop.exception.code, "invalid_arguments")
            self.assertEqual(read.await_count, 100)

    async def test_start_settings_and_follow_up_read_the_current_catalog(self):
        pages, cursors = catalog(), []
        native = self.service.backend.call

        async def backend(method, params, **kwargs):
            if method == "model/list":
                cursors.append(params["cursor"])
                return pages[params["cursor"]]
            return await native(method, params, **kwargs)

        with patch.object(self.service.backend, "call", backend):
            started = await dispatch(self.service, "codex_start", {"workdir": str(self.root),
                "model": "id1", "prompt": "echo", "operation_id": "start"})
            task_id = started["id"]
            await self.until(task_id, ("completed",))
            self.assertEqual((started["model"], started["effort"]), ("model1", "low"))
            pages[None]["data"][0]["supportedReasoningEfforts"].append({"reasoningEffort": "high"})
            changed = await dispatch(self.service, "codex_settings", {"task_id": task_id, "scope": "next",
                "model": "id1", "effort": "high", "operation_id": "settings"})
            self.assertEqual((changed["model"], changed["effort"]), ("model1", "high"))
            sent = await dispatch(self.service, "codex_send", {"task_id": task_id,
                "prompt": "again", "operation_id": "follow-up"})
            self.assertEqual((sent["model"], sent["effort"]), ("model1", "high"))
            await self.until(task_id, ("completed",))
            self.assertEqual(cursors, [None, None, None])
