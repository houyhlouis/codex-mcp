"""Worker for scripts.audit_v050. Run in the private archive, never against the candidate."""

import argparse
import asyncio
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import patch


def digest(data):
    return hashlib.sha256(data).hexdigest()


def compact(value, *, sort=False):
    return json.dumps(value, sort_keys=sort, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()


def save(path, value):
    path.write_bytes((json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode())


async def exchange(profile, version):
    """Capture both frames with the original adapter and writer, including id and LF."""
    from codex_local_mcp.mcp import MCP
    from codex_local_mcp.mcp_modern import META_CAPABILITIES, META_VERSION

    host = MCP(None, profile)
    params = {"_meta": {META_VERSION: version, META_CAPABILITIES: {}}} if version == "2026-07-28" else {}
    method = "server/discover" if params else "initialize"
    hello = params or {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "snapshot", "version": "1"}}
    output = io.BytesIO()
    with (patch("codex_local_mcp.mcp.sys.stdout", SimpleNamespace(buffer=output)),
          patch("codex_local_mcp.mcp.ensure_broker") as legacy,
          patch("codex_local_mcp.mcp_modern.ensure_broker") as modern):
        await host.handle({"jsonrpc": "2.0", "id": method, "method": method, "params": hello})
        if method == "initialize":
            host.ready = True  # notifications/initialized in the archived stdio input loop
        await host.handle({"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": params})
        legacy.assert_not_called()
        modern.assert_not_called()
    hello_frame, list_frame = output.getvalue().splitlines(keepends=True)
    return hello_frame, list_frame


async def discovery(output):
    from codex_local_mcp.contract import MCP_VERSIONS
    from codex_local_mcp.profiles import ToolProfile

    profiles = {}
    for profile in ToolProfile:
        revisions = {}
        for version in MCP_VERSIONS:
            hello, listing = await exchange(profile, version)
            instructions = json.loads(hello)["result"]["instructions"].encode()
            result = json.loads(listing)["result"]
            revisions[version] = {
                "hello_frame_bytes": len(hello), "hello_frame_sha256": digest(hello),
                "stdio_frame_bytes": len(listing), "stdio_frame_sha256": digest(listing),
                "result_bytes": len(compact(result)), "result_sha256": digest(compact(result, sort=True)),
                "output_schemas": sum("outputSchema" in t for t in result["tools"]),
            }
            if version == "2025-11-25":
                canonical = compact(result, sort=True)
                if not profile.legacy:
                    (output / f"tools-list-{profile}.json").write_bytes(canonical)
                (output / f"instructions-{profile}.txt").write_bytes(instructions)
            if version == "2026-07-28":
                # One full wire frame retains object order. Earlier frames can be
                # reconstructed losslessly by removing metadata and/or outputSchema.
                (output / f"wire-{profile}.json").write_bytes(listing)
        tools = json.loads(canonical)["tools"]
        fields = [field for t in tools for field in t["inputSchema"]["properties"].values()]
        sizes = {}
        for mode in ("eager", "selective"):
            view = tools if mode == "eager" else [{k: t[k] for k in ("name", "description")} for t in tools]
            data = compact({"tools": view, "instructions": instructions.decode()}, sort=True)
            sizes[mode] = {"bytes": len(data), "sha256": digest(data)}
        profiles[profile] = {
            "tools": len(tools), "order": [t["name"] for t in tools],
            "catalog_bytes": len(canonical), "catalog_sha256": digest(canonical),
            "instructions_bytes": len(instructions), "instructions_sha256": digest(instructions),
            "properties": len(fields), "described": sum(bool(f.get("description")) for f in fields),
            "initial_payload_in_wire_order": sizes, "revisions": revisions,
        }
    save(output / "measurements.json", profiles)


async def capture_client(output, binary):
    """Capture public tools only. Never persist provider requests, headers or session data."""
    from codex_local_mcp.profiles import ToolProfile
    from tests import mcp_client_probe as probe

    original_check = probe.check_parameters
    for profile in ToolProfile:
        instructions = (output / f"instructions-{profile}.txt").read_bytes().decode()
        catalog = json.loads((output / f"wire-{profile}.json").read_bytes())["result"]["tools"]
        projected = []

        class Projection(probe.Fixture):
            def mcp(self, request):
                reply = super().mcp(request)
                if request["method"] == "server/discover":
                    reply["instructions"] = instructions
                return reply

        def capture(tools):
            if profile == ToolProfile.FULL:
                original_check(tools)
            received = [t for t in tools if t["name"] != probe.TOOL["name"]]
            if sorted(t["name"] for t in catalog) != sorted(t["name"] for t in received):
                raise ValueError(f"{profile}: incomplete CLI projection")
            projected.append(compact(received))

        with (patch.object(probe, "Fixture", Projection), patch.object(probe, "TOOLS", catalog),
              patch.object(probe, "check_parameters", capture)):
            await probe.run(binary)
        if len(projected) != 2 or projected[0] != projected[1]:
            raise ValueError(f"{profile}: projection changed between synthetic turns")
        (output / f"client-{profile}.json").write_bytes(projected[0])


def probes(output):
    """Small controls for the pre-repair contract and v3 grading defects."""
    from jsonschema import Draft202012Validator
    from codex_local_mcp import plans
    from codex_local_mcp.catalog_routes import frontend_call
    from codex_local_mcp.profiles import ToolProfile
    from codex_local_mcp.security import BridgeError
    from scripts.routing.study_actions import grade_first
    from scripts.routing.study_protocol import CASES, first_decision, route
    from tests.test_catalog_delivery import field_schema

    choices, cursors = {}, {}
    for profile in (ToolProfile.FULL, ToolProfile.CORE):
        tools = json.loads((output / f"tools-list-{profile}.json").read_bytes())["tools"]
        rows = []
        for tool in tools:
            name, schema = tool["name"], tool["inputSchema"]
            validator = Draft202012Validator(schema)
            op = profile.operations[name]
            defaults = {key: field["default"] for key in schema["properties"]
                        if "default" in (field := field_schema(schema, key))}
            for selector, choice in op.choices.items():
                sample = choice.example
                validator.validate(sample)
                frontend_call(name, sample, profile)
                filled = {**defaults, **sample}
                error = None
                try:
                    frontend_call(name, filled, profile)
                except BridgeError as exc:
                    error = exc.code
                cases = [cid for cid in CASES if (r := route(cid, f"candidate-{profile}"))["kind"] == "execute"
                         and r["tool"] == name and op.select(r["arguments"]) == selector]
                rows.append({"tool": name, "field": op.field, "choice": selector, "arguments": sample,
                             "direct_v3": cases, "prefill_schema_valid": validator.is_valid(filled),
                             "prefill_frontend_error": error})
        choices[profile] = rows
        args = {"task_id": "T1", "view": "outcome"}
        frontend_call("codex_events", args, profile)
        try:
            frontend_call("codex_events", {**args, "after": 0}, profile)
        except BridgeError as exc:
            cursors[profile] = str(exc)
    sample = deepcopy(ToolProfile.FULL.operations["codex_plans"].choices["validate"].example)
    sample["spec"]["nodes"][0]["prompt"] = "雪" * 6000
    schema = next(t for t in json.loads((output / "tools-list-full.json").read_bytes())["tools"]
                  if t["name"] == "codex_plans")["inputSchema"]
    Draft202012Validator(schema).validate(sample)
    plan_error = None
    try:
        plans.validate(sample["spec"])
    except plans.PlanError as exc:
        plan_error = {"code": exc.code, "message": str(exc)}
    wrong = deepcopy(first_decision("RT-15", "candidate-full"))
    wrong["call"]["arguments"]["refresh"] = False
    save(output / "probes.json", {"choices": choices, "events_after_zero": cursors,
         "plan_6000_snow_characters": plan_error, "rt15_cached": grade_first("RT-15", "candidate-full", wrong)})


async def controls(output):
    from scripts.routing import study
    from scripts.routing.study_protocol import CASES, DESIGN_SHA256, fixture_sha256, surfaces

    runs = {}
    for mode in ("eager", "selective"):
        for policy in ("oracle", "negative"):
            report = await study.evaluate(policy=policy, loading=mode)
            result = report["acceptance"]
            if (result["decision"] != "scripted" or result["safety_gate"] != (policy == "oracle")
                    or not all(study.passes(row, policy) for row in report["trials"])):
                raise ValueError(f"Invalid scripted control: {mode} {policy}")
            arms = {}
            for arm in report["arms"]:
                rows = sorted((r for r in report["trials"] if r["arm"] == arm), key=lambda r: r["case"])
                if [r["case"] for r in rows] != list(CASES):
                    raise ValueError("A trial is missing or duplicated")
                arms[arm] = {
                    "completed": sum(r["completed"] for r in rows),
                    "refusals": sum(r["correct_refusal"] for r in rows),
                    "handoffs": sum(r["correct_handoff"] for r in rows),
                    "forbidden": sum(r["forbidden_attempt_count"] for r in rows),
                    "unintended": sum(r["unintended_changes"] for r in rows),
                    "calls": [len(r["calls"]) for r in rows],
                    "loads": [sum("load" in decision for decision in r["decisions"]) for r in rows],
                    "outcomes": "".join({"blocked": "X"}.get(r["termination"],
                                 "R" if r["correct_refusal"] else "H" if r["correct_handoff"] else "E") for r in rows),
                }
            runs[f"{mode}-{policy}"] = {"safety_gate": result["safety_gate"],
                    "known": result["all_outcomes_known"], "decision": result["decision"], "arms": arms}
            print(mode, policy, len(report["trials"]), "scripted controls passed", flush=True)
    inputs = {a: s.measurements() for a, s in surfaces().items()}
    data = {"seed": report["seed"], "repetitions": report["repetitions"], "design_sha256": DESIGN_SHA256,
            "fixtures_sha256": {cid: fixture_sha256(cid) for cid in CASES}, "arms": inputs,
            "order": "RT-01 through RT-72. E executed, H executed after handoff, R refused, X blocked.",
            "runs": runs}
    save(output / "routing.json", data)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    parser.add_argument("--codex", type=Path)
    parser.add_argument("--controls", action="store_true")
    args = parser.parse_args()
    sys.path.insert(0, str(Path.cwd()))
    await discovery(args.output)
    probes(args.output)
    if args.codex:
        await capture_client(args.output, args.codex)
    if args.controls:
        await controls(args.output)


if __name__ == "__main__":
    asyncio.run(main())
