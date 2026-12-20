"""Model selection follows native page and row order on every operation."""

from unittest.mock import call, patch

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
    async def test_selection_stops_at_first_matching_page_by_id_name_or_default(self):
        pages = catalog()
        pages["third"]["data"][0]["isDefault"] = True
        for model, expected, count in (("id1", "model1", 1), ("model1", "model1", 1),
                                       (None, "model2", 2), ("id3", "model3", 3)):
            with self.subTest(model=model), patch.object(self.service, "models", side_effect=pages.__getitem__) as read:
                self.assertEqual(await self.service.choose_model(model), (expected, "low"))
                self.assertEqual(read.await_args_list, [call(None), call("second"), call("third")][:count])

    async def test_first_duplicate_wins_even_when_only_a_later_row_supports_the_options(self):
        pages = catalog()
        duplicate = {**pages["second"]["data"][0], "id": "model1", "defaultReasoningEffort": "high",
                     "supportedReasoningEfforts": [{"reasoningEffort": "high"}], "serviceTiers": [{"id": "fast"}]}
        pages[None]["data"].append(duplicate)
        pages["second"]["data"] = [duplicate]
        with patch.object(self.service, "models", side_effect=pages.__getitem__) as read:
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
            with patch.object(self.service, "models", side_effect=pages.__getitem__) as read:
                with self.assertRaisesRegex(BridgeError, "visible Codex catalog") as missing:
                    await self.service.choose_model(model)
                self.assertEqual(missing.exception.code, "invalid_arguments")
                self.assertEqual(read.await_args_list, [call(None), call("second"), call("third")])
        pages["third"]["nextCursor"] = "second"
        with patch.object(self.service, "models", side_effect=pages.__getitem__) as read:
            with self.assertRaisesRegex(BridgeError, "pagination") as loop:
                await self.service.choose_model("missing")
            self.assertEqual(loop.exception.code, "invalid_arguments")
            self.assertEqual(read.await_args_list, [call(None), call("second"), call("third")])

    async def test_unbounded_distinct_cursors_still_stop_at_the_catalog_limit(self):
        def page(cursor):
            return {"data": [], "nextCursor": str(int(cursor or 0) + 1)}

        with patch.object(self.service, "models", side_effect=page) as read:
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
