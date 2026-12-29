"""Build offline development treatments from 2025-11-25 benchmark captures.

Run python -m scripts.quality.treatments --benchmark DIR --out NEW_DIR [--wheel FILE].
Alternatively --frames DIR takes hello- and wire-{full,core}-2025-11-25.json
without a benchmark report or repair projection. Run with the matching frontend
and its jsonschema test dependency. Never runs a model or a server.
"""

import argparse
import json
from pathlib import Path
from statistics import median

from scripts.audit_v050.public import FIELDS, require
from .public import CAPABILITIES, SERVER_NAME, _wire
from .reference import CONTROLS, INVENTORY, control, lint, preparations, reference
from .scores import ARCHIVE, PROTOCOL, canonical, digest, parse, read, write

EXPERIMENT = "quality-experiment-v1"
FIELDS_ONLY = {"annotations": "annotations", "descriptions": "description"}
PROFILES = ("full", "core")


def discovery(hello, listing):
    """Decode one complete raw discovery pair, retaining the exact bytes separately."""
    for frame in (hello, listing):
        require(frame.endswith("\n") and frame.count("\n") == 1, "Expected exactly one stdio frame with LF")
    init, result = _wire(hello), _wire(listing)
    require(init.keys() == {"protocolVersion", "serverInfo", "instructions", "capabilities"}
            and init["protocolVersion"] == PROTOCOL and canonical(init["capabilities"]) == canonical(CAPABILITIES)
            and init["serverInfo"]["name"] == SERVER_NAME and init["serverInfo"]["version"].strip()
            and init["instructions"].strip(), "Unexpected initialize reply")
    tools = result["tools"]
    require(result.keys() == {"tools"} and isinstance(tools, list) and tools
            and len({t["name"] for t in tools}) == len(tools), "Incomplete or duplicate tools")
    for tool in tools:
        require(tool.keys() <= set(FIELDS) and tool["description"].strip()
                and all(isinstance(tool.get(k), dict) for k in ("inputSchema", "outputSchema"))
                and isinstance(tool.get("annotations", {}).get("readOnlyHint"), bool),
                "Incomplete experimental descriptor")
    return tools, init["instructions"]


def historical(version, profile):
    tools, source = control(version, profile)
    path = ARCHIVE.with_name("audit-v" + version) / f"instructions-{profile}.txt"
    text = path.read_bytes()
    require(digest(text) == source["instructions_sha256"], "Changed archived instructions")
    return tools, text.decode(), source


def experiment(arm, hello, listing):
    """Derive each arm from its two inputs. No synthetic RPC frame or release identity."""
    name, profile = arm.rsplit("-", 1)
    require(profile in PROFILES and name in (*FIELDS_ONLY, "repaired"), "Unknown development arm")
    base, original, source = historical("0.5.0", profile)
    tools, text = discovery(hello, listing)
    require([t["name"] for t in tools] == [t["name"] for t in base], f"Names/order drift in {arm}")
    field = FIELDS_ONLY.get(name)
    if field:
        tools = [{**before, field: after[field]} for before, after in zip(base, tools, strict=True)]
        text = original
    payload = canonical({"tools": tools})
    require(digest(payload) != source["catalog_sha256"], f"Unchanged treatment {arm}")
    manifest = {"format": EXPERIMENT, "release_eligible": False, "arm": arm, "profile": profile,
                "protocol": PROTOCOL, "control": source, "field_only": field,
                "input": {"hello": hello, "listing": listing,
                          "hello_sha256": digest(hello.encode()), "listing_sha256": digest(listing.encode())},
                "catalog_sha256": digest(payload), "instructions_sha256": digest(text.encode())}
    return parse(payload)["tools"], text, manifest


def check_experiment(arm, manifest, repair):
    """Replay the derivation. Both isolated fields must come from the registered repair."""
    source = repair["input"] if repair["format"] == EXPERIMENT else repair
    tools, _, expected = experiment(arm, source["hello"], source["listing"])
    require(canonical(expected) == canonical(manifest), f"Changed experimental inputs or treatment {arm}")
    return tools


def _measure(tools, text):
    short = [{k: t[k] for k in ("name", "description")} for t in tools]
    descriptions = [len(t["description"]) for t in tools]
    fields = [f for t in tools for f in t["inputSchema"]["properties"].values()]
    return {"tools": len(tools), "properties": len(fields),
            "described": sum(bool(f.get("description")) for f in fields),
            "missing_annotations": sum(not t.get("annotations") for t in tools),
            "description_chars": sum(descriptions), "description_chars_p50": median(descriptions),
            "description_bytes_p50": median(len(t["description"].encode()) for t in tools),
            "field_bytes": {k: sum(len(canonical(t[k])) for t in tools if k in t)
                            for k in ("inputSchema", "outputSchema", "annotations")},
            "catalog_bytes": len(canonical({"tools": tools})), "instructions_bytes": len(text.encode()),
            "eager_bytes": len(canonical({"tools": tools, "instructions": text})),
            "v3_selective_bytes": len(canonical({"tools": short, "instructions": text})),
            "summaries_only_bytes": len(canonical({"tools": short}))}


def write_arm(path, tools, text, source, *, tdqs=None, projection=None):
    """Write a v4 bundle and optional offline reference diagnostics. No arm aliases."""
    path.mkdir()
    data = _measure(tools, text)
    instructions = text.encode()
    catalog = path / "tools-list.json"
    if tdqs is None:
        write(catalog, {"tools": tools})
    else:
        report, data["lint"] = lint(tdqs, tools, catalog)
        data["invocation_cost_p50"] = median(t["contextSignals"]["invocationCost"] for t in report["tools"])
        write(path / "lint.json", report)
        data["inputs_sha256"] = write(path / "inputs.json", preparations(tdqs, tools))
    data.update(catalog_sha256=digest(catalog.read_bytes()), instructions_sha256=digest(instructions))
    for key in ("catalog_sha256", "instructions_sha256"):
        require(source[key] == data[key], f"Incorrect {key} for {path.name}")
    (path / "instructions.txt").write_bytes(instructions)
    experimental = source.get("format") == EXPERIMENT
    label = "manifest" if experimental else "source"
    data[label + "_sha256"] = write(path / (label + ".json"), source)
    if projection is not None:
        projected = parse(projection)
        require(sorted((t["name"], t["description"]) for t in projected)
                == sorted((t["name"], t["description"]) for t in tools)
                and all(isinstance(t["parameters"], dict) for t in projected), "Mismatched client projection")
        (path / "projection.json").write_bytes(projection)
        # Both CLI probes negotiate modern discovery independently of the TDQS input.
        data["projection_protocol"] = "2026-07-28"
        data["projection_sha256"] = digest(projection)
    return data


def materialize(frames, out, *, benchmark=None, wheel=None):
    from scripts.routing import study_protocol as v3
    from scripts.routing.v4.catalog import FROZEN
    from .diagnostics import bm25, coverage, repair_checks

    inventory = read(ARCHIVE / "digests.json", INVENTORY)["archive"]
    release = read(ARCHIVE / "release.json", inventory["release.json"])
    expected = release["toolchain"]["tdqs"]["lint_counts"]
    tdqs, provenance = reference(wheel) if wheel else (None, None)
    arms, search, checks = {}, {}, {}
    result = {"protocol": PROTOCOL, "reference": provenance, "arms": arms, "repair": checks,
              "v3_design_sha256": v3.DESIGN_SHA256, "v3_coverage": {k: coverage(v) for k, v in FROZEN.items()},
              "bm25_names_and_descriptions": search, "judge_requests": 0, "local_prediction": "unrun",
              "release_eligible": False, "release_objective": "unverified"}
    if benchmark:
        data = benchmark.read_bytes()
        report = parse(data)
        result["benchmark"] = {"report_sha256": digest(data), "source_sha256": report["source_sha256"]["candidate"],
                               "client_sha256": report.get("client_sha256")}
    out.mkdir(parents=True)
    for profile in PROFILES:
        key = f"{profile}-{PROTOCOL}"
        hello, listing = [(frames / f"{kind}-{key}.json").read_bytes() for kind in ("hello", "wire")]
        projections = {}
        if benchmark:
            row = report["pairs"][key]["candidate"]
            require(digest(hello) == row["hello_sha256"] and digest(listing) == row["frame_sha256"],
                    "Discovery frames differ from benchmark")
            if "projections" in report:
                projection = (frames / f"client-{profile}.json").read_bytes()
                require(digest(projection) == report["projections"]["candidate-" + profile]["sha256"],
                        "Client projection differs from benchmark")
                projections["repaired-" + profile] = projection
        client = f"client-{profile}.json"
        raw = (ARCHIVE / client).read_bytes()
        require(digest(raw) == inventory[client], "Historical client projection changed")
        projections["v05-" + profile] = raw

        items = {k.replace("full", profile): historical(version, profile) for k, version in CONTROLS.items()}
        for name in (*FIELDS_ONLY, "repaired"):
            arm = f"{name}-{profile}"
            items[arm] = experiment(arm, hello.decode(), listing.decode())
        checks[profile] = repair_checks(profile, *items["repaired-" + profile][:2])
        for arm, (tools, text, source) in items.items():
            arms[arm] = write_arm(out / arm, tools, text, source, tdqs=tdqs, projection=projections.get(arm))
            if tdqs and arm in FROZEN:
                baseline = arm.replace("v04-", "v0.4-").removeprefix("v05-")
                require([arms[arm]["lint"][k] for k in expected["columns"]] == expected[baseline],
                        f"Changed {arm} lint counts")
            if profile == "full":
                ranks = bm25(tools, FROZEN.get(arm, FROZEN["v05-full"]))
                ranks["ranks_sha256"] = write(out / arm / "bm25.json", ranks.pop("ranks"))
                search[arm] = ranks
    write(out / "summary.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--frames", type=Path, help="Directory containing raw hello and wire captures")
    group.add_argument("--benchmark", type=Path, help="Output directory of scripts/benchmark_catalog.py")
    parser.add_argument("--out", type=Path, required=True, help="New output directory")
    parser.add_argument("--wheel", type=Path, help="Optional pinned TDQS 0.1.0 wheel for offline lint")
    args = parser.parse_args(argv)
    try:
        result = materialize(args.frames or args.benchmark / "candidate", args.out, wheel=args.wheel,
                             benchmark=args.benchmark and args.benchmark / "report.json")
    except (OSError, ImportError, ValueError, LookupError, TypeError, AttributeError) as error:
        parser.error(str(error))
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return int(any(row["lint"]["errors"] or row["lint"]["hard_gates"]
                   for row in result["arms"].values() if "lint" in row))


if __name__ == "__main__":
    raise SystemExit(main())
