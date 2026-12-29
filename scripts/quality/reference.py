"""Pinned optional TDQS toolchain. The shipped server and offline panel checks never import it."""

from collections import Counter
from io import StringIO
from pathlib import Path
import sys
from zipfile import ZipFile

from scripts.audit_v050.public import require
from .public import SERVER_NAME, check_manifest
from .scores import ARCHIVE, ROOT, SPEC, archive, canonical, digest, parse, read, write

WHEEL = "7acdd5dc2edfe892b647d1f9f64caf672c2c4e9836ed2849ebbd59725dc91f11"
INVENTORY = "ed4c3d06f4b625a377a13e06e1083449df0468af1907ae6991dec957c52eda28"
ORDERS = ("wire", "reverse", "sha256-20261229")
CONTROLS = {"v04-full": "0.4.0", "v05-full": "0.5.0"}


def reference(wheel):
    """Run Python code straight from the verified wheel, ignoring any installed copy."""
    wheel = wheel.resolve()
    require(digest(wheel.read_bytes()) == WHEEL, "Expected the pinned tdqs 0.1.0 wheel")
    sys.path.insert(0, str(wheel))
    try:
        import tdqs
    finally:
        sys.path.pop(0)
    require(tdqs.PACKAGE_VERSION == "0.1.0" and tdqs.SPEC_VERSION == SPEC and
            Path(tdqs.__file__).parents[1] == wheel, "TDQS package or spec mismatch")
    with ZipFile(wheel) as source:
        spec = {p: digest(source.read(p)) for p in source.namelist() if p.startswith("tdqs/spec/")}
    provenance = {"package": tdqs.PACKAGE_VERSION, "wheel_sha256": WHEEL, "spec": SPEC,
                  "spec_sha256": digest(canonical(spec)),
                  "tool_prompt_sha256": digest(tdqs.TOOL_SCORING_SYSTEM_PROMPT.encode()),
                  "server_prompt_sha256": digest(tdqs.SERVER_COHERENCE_SYSTEM_PROMPT.encode())}
    return tdqs, provenance


def control(version, profile="full"):
    inventory = read(ARCHIVE / "digests.json", INVENTORY)
    base = ARCHIVE.with_name("audit-v" + version)
    release, _ = archive(version)

    def checked(name):
        path = base / name
        expected = (inventory["archive"][name] if base == ARCHIVE else
                    inventory["earlier_fixtures"][path.relative_to(ROOT).as_posix()])
        raw = path.read_bytes()
        require(digest(raw) == expected, "Historical control changed")
        return raw

    catalog = checked(f"tools-list-{profile}.json")
    identity = {k: release[k] for k in ("revision", "tree", "panels_sha256")}
    identity.update(version=version, profile=profile, catalog_sha256=digest(catalog),
                    instructions_sha256=digest(checked(f"instructions-{profile}.txt")))
    return parse(catalog)["tools"], identity


def ordered(tools, order):
    if order == ORDERS[0]:
        return tools
    if order == ORDERS[1]:
        return list(reversed(tools))
    require(order == ORDERS[2], "Unregistered sibling ordering")
    return sorted(tools, key=lambda tool: digest(("20261229:" + tool.name).encode()))


def prompt(system, user, contract):
    return {"system": system, "user": user, "response_schema": contract.model_json_schema()}


def inputs(tdqs, tools):
    """Generate only inputs. Recheck them against the scorer's actual calls on every replay."""
    from tdqs.score_server_coherence import CoherenceResponse
    from tdqs.score_tool_definition import ToolScoringResponse

    names = [tool.name for tool in tools]
    requests, summaries = [], []
    for tool in tools:
        signals = tdqs.compute_context_signals(tool)
        user = tdqs.build_tool_scoring_prompt(tool=tool, context_signals=signals,
                                              sibling_tool_names=[n for n in names if n != tool.name])
        requests.append(prompt(tdqs.TOOL_SCORING_SYSTEM_PROMPT, user, ToolScoringResponse))
        summaries.append(tdqs.CoherencePromptTool(signals, tool.description, tool.name))
    candidates = tdqs.find_shadow_candidates(
        tdqs.CostedTool(invocation_cost=t.context_signals.invocation_cost, name=t.name) for t in summaries)
    user = tdqs.build_server_coherence_prompt(server_name=SERVER_NAME, shadow_candidates=candidates, tools=summaries)
    requests.append(prompt(tdqs.SERVER_COHERENCE_SYSTEM_PROMPT, user, CoherenceResponse))
    return {"order": names, "requests_sha256": [digest(canonical(item)) for item in requests]}


def preparations(tdqs, tools):
    parsed = tdqs.parse_tool_definitions(tools).tools
    return {key: inputs(tdqs, ordered(parsed, key)) for key in ORDERS}


def lint(tdqs, tools, path):
    from tdqs.cli.run_cli import run_cli

    write(path, {"tools": tools})
    out, err = StringIO(), StringIO()
    result = run_cli(argv=["lint", "--file", str(path), "--server-name", SERVER_NAME, "--format", "json",
                           "--fail-on", "never"], env={}, stdout=out, stderr=err)
    require(result == 0, err.getvalue() or "Reference lint failed")
    report = parse(out.getvalue())
    require(report["specVersion"] == SPEC and [t["name"] for t in report["tools"]] ==
            [t["name"] for t in tools], "Reference lint omitted tools")
    counts = Counter((r["rule"], r["severity"]) for r in report["findings"])
    return report, {"missing_annotations": counts["missing-annotations", "warning"],
                    "potential_overlap": counts["shadow-candidate", "warning"],
                    "undocumented_warnings": counts["undocumented-parameters", "warning"],
                    "undocumented_notices": counts["undocumented-parameters", "info"],
                    "hard_gates": {t["name"]: t["flags"] for t in report["tools"] if t["flags"]},
                    "errors": sum(r["severity"] == "error" for r in report["findings"])}


def diagnostics(wheel, output, manifest=None):
    tdqs, provenance = reference(wheel)
    output.mkdir(parents=True)
    arms = {k.replace("full", p): control(v, p) for k, v in CONTROLS.items() for p in ("full", "core")}
    if manifest is not None:
        tools = parse(canonical(check_manifest(manifest)[0]))
        arms["candidate-full"] = tools, {"manifest_sha256": digest(canonical(manifest))}
    results = {}
    inventory = read(ARCHIVE / "digests.json", INVENTORY)
    release = read(ARCHIVE / "release.json", inventory["archive"]["release.json"])
    expected = release["toolchain"]["tdqs"]["lint_counts"]
    for name, (tools, identity) in arms.items():
        report, summary = lint(tdqs, tools, output / (name + ".json"))
        if name != "candidate-full":
            key = name.replace("v04-", "v0.4-").removeprefix("v05-")
            require([summary[k] for k in expected["columns"]] == expected[key], f"Changed {name} lint counts")
        write(output / f"{name}.lint.json", report)
        write(output / f"{name}.inputs.json", {"source": identity, "prompts": preparations(tdqs, tools)})
        results[name] = summary
    status = {"reference": provenance, "lint": results, "judge_requests": 0,
              "local_prediction": "unrun", "release_objective": "unverified"}
    write(output / "summary.json", status)
    return status
