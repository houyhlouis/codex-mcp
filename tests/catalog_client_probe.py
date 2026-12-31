"""Compare a pinned CLI's provider-facing tools from real stdio and loopback HTTP."""

import json
from pathlib import Path
import sys
import tempfile

from jsonschema import Draft202012Validator

from codex_local_mcp.contract import MCP_MODERN_VERSION
from codex_local_mcp.mcp_modern import META_VERSION
from codex_local_mcp.probe_environment import probe_environment
from codex_local_mcp.profiles import ToolProfile
from tests.helpers import temp_root, write_config
from tests.mcp_client_probe import Fixture, VERSION, check, connection
from tests.test_input_guidance import resolve, rich


def check_projection(source, received, profile):
    """Codex can drop bounds. Verify descriptions and every valid input independently."""
    def compare(path, before, after):
        before, after = resolve(schema, before), resolve(projection, after)
        check(before.get("description") == after.get("description"), f"{path} changed guidance")
        check(before.get("properties", {}).keys() == after.get("properties", {}).keys(), f"{path} changed fields")
        for key, field in before.get("properties", {}).items():
            compare(f"{path}.{key}", field, after["properties"][key])
        if "items" in before:
            compare(path + "[]", before["items"], after["items"])

    ordered = sorted(source, key=lambda tool: tool["name"])
    check([t["name"] for t in received] == [t["name"] for t in ordered], "Incomplete or reordered CLI projection")
    for tool, translated in zip(ordered, received, strict=True):
        name = tool["name"]
        check(translated["description"] == tool["description"], f"Changed {name} summary")
        schema, projection = tool["inputSchema"], translated["parameters"]
        compare(name, schema, projection)
        Draft202012Validator.check_schema(projection)
        validator = Draft202012Validator(projection)
        op = ToolProfile(profile).operations[name]
        for choice in op.choices.values():
            validator.validate(choice.example)
            for args in rich(op, choice):
                validator.validate(args)


class CatalogProvider(Fixture):
    """Issue only canned final answers. Save public descriptors, never request bodies."""

    def __init__(self, hello, listing, stdio):
        super().__init__()
        self.frames = {"server/discover": hello, "tools/list": listing}
        self.stdio = stdio
        self.tools = []
        self.instructions_seen = []

    def mcp(self, request):
        meta = request["params"]["_meta"]
        check(not self.stdio and meta[META_VERSION] == MCP_MODERN_VERSION
              and meta["io.modelcontextprotocol/clientInfo"]["version"] == VERSION, "Unexpected HTTP peer")
        return self.frames[request["method"]].copy()

    def provider(self, request):
        self.responses += 1
        check(request["model"] == "offline" and self.responses <= 2, "Unexpected provider request")
        namespace, = [s for s in request["tools"] if s.get("name") == "mcp__fixture"]
        self.tools.append(namespace["tools"])
        text = self.frames["server/discover"]["instructions"]
        self.instructions_seen.append(json.dumps(text.strip())[1:-1] in json.dumps(request))
        return self.events({"type": "message", "id": f"msg_{self.responses}", "role": "assistant",
                            "content": [{"type": "output_text", "text": "Done"}]})


async def observe(binary, tree, profile, hello, listing, *, stdio):
    fixture = CatalogProvider(hello, listing, stdio)
    with tempfile.TemporaryDirectory(prefix="catalog-cli-", dir=temp_root()) as directory:
        root = Path(directory).resolve()
        env = probe_environment(root)
        servers = None
        if stdio:
            config = root / "bridge.toml"
            write_config(config, root / "state", root / "absent")
            args = [str(tree / "server.py"), "--config", str(config), "serve", "--tool-profile", profile]
            servers = {"fixture": {"command": sys.executable, "args": args, "required": True,
                                    "env": {k: env[k] for k in ("CODEX_HOME", "HOME", "USERPROFILE")}}}
        async with connection(binary, root, env, fixture, stdio=servers) as client:
            for index in range(2):
                result = await client.call("turn/start", {"threadId": client.thread,
                    "input": [{"type": "text", "text": f"Offline catalog probe {index}"}]})
                while True:
                    message = client.events.popleft() if client.events else await client.read()
                    check("id" not in message, "Unexpected request in discovery-only probe")
                    if message["method"] == "turn/completed":
                        turn = message["params"]["turn"]
                        check(turn["id"] == result["turn"]["id"] and turn["status"] == "completed", "Turn failed")
                        break
        check(not (root / "state").exists(), "Discovery started the broker")
    first, second = fixture.tools
    check(first == second, "CLI projection changed between turns")
    check_projection(listing["tools"], first, profile)
    return first, fixture.instructions_seen


async def capture(binary, tree, profile, output):
    greeting, listing = [json.loads((output / f"{kind}-{profile}-{MCP_MODERN_VERSION}.json").read_bytes())["result"]
                         for kind in ("hello", "wire")]
    direct, seen = await observe(binary, tree, profile, greeting, listing, stdio=True)
    remote, echoed = await observe(binary, tree, profile, greeting, listing, stdio=False)
    check(direct == remote and seen == echoed, "Different CLI projections across transports")
    check(all(seen), "Missing server instructions at the provider")
    encoded = json.dumps(direct, ensure_ascii=False, separators=(",", ":")).encode()
    (output / f"client-{profile}.json").write_bytes(encoded)
    return {"tools": len(direct), "bytes": len(encoded), "instructions_present": seen}
