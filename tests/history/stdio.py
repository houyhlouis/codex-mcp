"""Subprocess driver for historical wire tests. Refuse every non-fixture backend."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from codex_local_mcp import broker, cli, mcp, mcp_modern, tools
from codex_local_mcp.config import load_config
from tests.history import LEGACY_PLANS, ToolProfile, catalog_routes, check
from tests.history.dispatch import child_page, known_operation
from tests.history.transport import MCP


async def exchange(config, method, *, name=None, args=None, **kwargs):
    # The current broker has neither historical method. Map the two phases
    # onto ordinary private reads. The in-process tests separately assert the
    # original signed tokens and offset checks against an actual service.
    if method == "v04_subagents":
        assert name == "codex_subagents"
        controls = {k: args[k] for k in ("task_id", "refresh", "archived", "limit")}
        offset = args.get("offset", 0)
        token = None
        if args["refresh"]:
            discovery = {**controls, **({"cursor": args["cursor"]} if "cursor" in args else {})}
            page = await broker.rpc(config, "tool", name=name, args=discovery)
            if not page["discovery_complete"]:
                token = page["nextCursor"]
        cached = await broker.rpc(config, "tool", name=name, args={**controls, "refresh": False, "offset": offset})
        return tools.result_envelope(child_page(**controls, offset=offset, records=cached["subagents"],
                                               cursor=token, next_offset=cached["next_offset"]))
    if method == "v04_plans":
        assert name == "codex_plans" and args["action"] == "submit"
        cfg = getattr(config, "runtime", config)
        uri = (cfg.state_dir / "state.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            if not known_operation(db, args.get("request_id")):
                check(LEGACY_PLANS, args)
        method = "tool"
    return await broker.rpc(config, method, name=name, args=args, **kwargs)


def fixture_config(filename, **kwargs):
    config = load_config(filename)
    binary = Path(config.codex)
    if (binary.name != "fake_codex.py" or config.state_dir.parent != Path(filename).resolve().parent
            or binary.read_bytes() != (ROOT / "tests" / "fake_codex.py").read_bytes()):
        raise ValueError("Archived wire tests require a temporary fake Codex fixture")
    return config


if __name__ == "__main__":
    if len(sys.argv) < 4 or sys.argv[1] != "--config" or sys.argv[3] not in ("serve", "call"):
        raise SystemExit("Expected a test fixture")
    with (patch.object(cli, "load_config", fixture_config), patch.object(cli, "ToolProfile", ToolProfile),
          patch.object(cli, "catalog_routes", catalog_routes), patch.object(cli, "MCP", MCP),
          patch.object(cli, "rpc", exchange), patch.object(mcp, "rpc", exchange),
          patch.object(mcp_modern, "rpc", exchange)):
        cli.main()
