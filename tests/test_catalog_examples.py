"""Exercise literal project and code-review examples from the public tool reference."""

import json
import re
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import AsyncMock, Mock

from codex_local_mcp import tools
from codex_local_mcp.contract import MCP_VERSIONS
from codex_local_mcp.profiles import catalog_for


GUIDE = Path(__file__).resolve().parents[1] / "docs" / "tools.md"


class SelectorExamplesTest(unittest.IsolatedAsyncioTestCase):
    async def test_tool_guide_covers_each_project_action_and_review_target(self):
        source = GUIDE.read_text(encoding="utf-8")
        examples = re.findall(r"`(codex_projects|codex_review) (\{[^`\n]*\})`", source)
        seen, operations = {"codex_projects": set(), "codex_review": set()}, set()
        for name, text in examples:
            with self.subTest(name=name, example=text):
                supplied = json.loads(text)
                rule = tools.SELECTORS[name]
                selector = supplied[rule.field]
                choice = rule.choices[selector]
                seen[name].add(selector)
                for version in MCP_VERSIONS:
                    for profile in ("full", "core"):
                        catalog = {t["name"]: t for t in catalog_for(version, profile)}
                        if name == "codex_review" and profile == "core":
                            self.assertNotIn(name, catalog)
                            continue
                        schema = catalog[name]["inputSchema"]
                        tools.validate(supplied, schema)
                        self.assertEqual(schema["properties"][rule.field]["enum"], list(rule.choices))
                        self.assertEqual(schema["properties"][rule.field]["default"], rule.default)

                args = tools.arguments(name, supplied)
                fields = args.keys() - set(rule.common) - {rule.field, "request_id"}
                self.assertLessEqual(set(choice.required), fields)
                self.assertLessEqual(fields, choice.fields)
                self.assertEqual("request_id" in args, choice.keyed)

                async def run(key, tool_name, normalized, execute, *, legacy_args):
                    self.assertNotIn(key, operations)
                    operations.add(key)
                    self.assertEqual((tool_name, normalized), (name, args))
                    return await execute()

                service = Mock()
                service.operation = AsyncMock(side_effect=run)
                service.review = AsyncMock(return_value={"id": "T", "status": "running", "thread_id": "H", "turn_id": "U"})
                service.projects.return_value = {"projects": []} if selector == "list" else {"id": "P", "path": args.get("path")}
                result = await tools.dispatch(service, name, supplied)
                tools.validate(result, tools.BY_NAME[name]["outputSchema"])
                if name == "codex_projects":
                    self.assertEqual(choice.effect, {"list": "read", "select": "register", "create": "create_and_register"}[selector])
                    if "path" in args:
                        self.assertTrue(PurePosixPath(args["path"]).is_absolute() or PureWindowsPath(args["path"]).is_absolute())
                    service.projects.assert_called_once_with(**args)
                    service.operation.assert_not_awaited()
                    self.assertNotIn("operation_id", result)
                else:
                    self.assertEqual(choice.effect, "start_turn")
                    service.operation.assert_awaited_once()
                    service.review.assert_awaited_once_with(**{k: v for k, v in args.items() if k != "request_id"})
                    self.assertEqual(result["operation_id"], args["request_id"])
        for name, choices in seen.items():
            with self.subTest(name=name):
                self.assertEqual(choices, tools.SELECTORS[name].choices.keys())
