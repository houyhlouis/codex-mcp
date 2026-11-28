"""Published tools use the descriptions in their declarations."""

import ast
import inspect
import unittest

from codex_local_mcp import tools
from codex_local_mcp.contract import MCP_VERSIONS


class CatalogSourcesTest(unittest.TestCase):
    def test_published_descriptions_match_declarations(self):
        module = ast.parse(inspect.getsource(tools))
        declarations = next(
            node.value for node in module.body
            if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "TOOLS"
        )
        declared = {
            ast.literal_eval(call.args[0]): ast.literal_eval(call.args[1])
            for call in declarations.elts
        }
        for version in MCP_VERSIONS:
            for descriptor in tools.tool_catalog(version):
                name = descriptor["name"]
                with self.subTest(version=version, name=name):
                    self.assertEqual(descriptor["description"], declared[name])
