"""Build a fresh diagnostic bundle from scripts.quality.treatments output.

python -m scripts.redesign --repair DIR --out NEW_DIR [--wheel tdqs-0.1.0-py3-none-any.whl]
Requires jsonschema. Lint uses only the optional verified reference wheel. No model calls.
"""

import argparse
import asyncio
import json
from pathlib import Path

from codex_local_mcp.contract import MCP_LEGACY_CATALOG_BUDGET, MCP_MODERN_CATALOG_BUDGET, MCP_MODERN_VERSION
from scripts.audit_v050.capture import exchange
from scripts.quality.diagnostics import bm25, repair_checks
from scripts.quality.plan import _changes
from scripts.quality.reference import reference
from scripts.quality.scores import PROTOCOL, canonical, digest, parse, write
from scripts.quality.treatments import PROFILES, write_arm
from scripts.routing import study_protocol as v3
from scripts.routing.v4.catalog import require
from .checks import repair, validate_contract
from .contracts import build
from .surface import AGAINST_E, VARIANTS, Design


QUESTIONS = {
    "wait-split": "Poll for a blocker or replay a journal without mixing offsets and tokens.",
    "discovery-scope": "Inspect controls on an existing task separately from models and skills.",
    "fork-consolidation": "Copy history or manage a chat under one name. Name-only access expands prior permissions.",
    "settings-read": "Inspect stored defaults without opening a settings writer.",
    "vocabulary": "Find the intended resource from a verb-led name despite the migration cost.",
    "inbox": "Separate sign-in and limits from the inbox at the cost of a second read.",
    "register": "Distinguish registering an existing project from creating a directory.",
    "state-detail": "Request compact task state by default and detailed state explicitly.",
    "explicit-mode": "Distinguish follow-up, steer and delegate even when the old mode was omitted.",
    "explicit-refresh": "Distinguish cache reads from adoption or resume before calling.",
    "candidate": "Choose an operation, supply valid arguments and complete the workflow safely.",
    "separate-fork": "Keep copy authority separate from rename, archive and restore.",
    "models-skills": "Choose model discovery or scoped skill discovery by name.",
    "parent-answer": "Answer a parent without also exposing an approval path through that name.",
}


def _sizes(tools, overhead):
    # Compute sizes from the measured envelope delta. No synthetic wire
    # frame, metadata, delivery result or client projection is attributed to E.
    text = [{k: v for k, v in t.items() if k != "outputSchema"} for t in tools]
    old = len(canonical({"tools": text}))
    modern = len(canonical({"tools": tools})) + overhead
    return {"text_only_bytes": old, "with_modern_overhead_bytes": modern,
            "modern_remaining_bytes": MCP_MODERN_CATALOG_BUDGET - modern,
            "fits_size_and_reserve": old <= MCP_LEGACY_CATALOG_BUDGET and modern + 400 <= MCP_MODERN_CATALOG_BUDGET}


def _compare(before, after, descriptors):
    fields = ("tools", "catalog_bytes", "instructions_bytes", "summaries_only_bytes", "text_only_bytes",
              "with_modern_overhead_bytes")
    delta = {k: after[k] - before[k] for k in fields}
    if "lint" in after:
        delta["potential_overlap"] = after["lint"]["potential_overlap"] - before["lint"]["potential_overlap"]
    if "bm25" in after:
        delta["bm25"] = {k: after["bm25"][k] - before["bm25"][k] for k in ("top1", "top3", "top5", "mrr")}
    return {"delta": delta, "changes": _changes(*descriptors)}


def generate(directory, out, wheel=None):
    tdqs, provenance = reference(wheel) if wheel else (None, None)
    rows = {}
    result = {"format": "redesign-development-v1", "protocol": PROTOCOL, "release_eligible": False,
              "selected": "repaired", "selection_reason": "Keep established names and permissions absent a "
              "demonstrated paired benefit from a breaking change.",
              "measurements": {"bm25": "Name and description retrieval on the same 62 public full workflows.",
                               "delivery": "Derived sizes use measured D envelope overhead. No client ingest claim.",
                               "choices": "Direct input, prefill and broker normalization. Execution is separate."},
              "authorization": {"changed": False, "fork-consolidation": "Keep a separate fork unless selectors "
                                "can be enforced or the broader permission is explicitly approved."},
              "excluded": {"25-name": "Combines distinct ownership, quota and irreversible actions without "
                           "independent authorization or per-action safety evidence."},
              "judge_requests": 0, "local_prediction": "unrun", "routing_claim_verified": False,
              "reference": provenance, "v3_design_sha256": v3.DESIGN_SHA256, "arms": rows,
              "questions": QUESTIONS, "unaffected_profiles": [], "release_objective": "unverified"}
    out.mkdir(parents=True)
    for profile in PROFILES:
        base, original, source = repair(directory, profile)
        repair_checks(profile, base, original)
        _, frame = asyncio.run(exchange(profile, MCP_MODERN_VERSION))
        modern = parse(frame)["result"]
        require(modern["tools"] == base, "Unexpected modern descriptor drift")
        overhead = len(canonical(modern)) - len(canonical({"tools": base}))
        controls = {}
        for label in VARIANTS:
            name = label + "-" + profile
            design = Design(label)
            descriptors, text = build(design, profile, base, original)
            against = ("candidate" if label in AGAINST_E else "repaired") + "-" + profile
            if label == "repaired":
                require((descriptors, text) == (base, original), "Unchanged repair did not reproduce")
            elif (descriptors, text) == controls[against]:
                require(profile == "core" and label in ("separate-fork", "settings-read", "fork-consolidation"),
                        "Unchanged treatment " + name)
                result["unaffected_profiles"].append(name)
                continue
            require(len(descriptors) == len({t["name"] for t in descriptors}), "Duplicate descriptor")
            if label == "candidate":
                require(len(descriptors) == (29 if profile == "full" else 17), "Proposal size changed")
            checks = validate_contract(design, profile, descriptors, text)
            manifest = source if label == "repaired" else design.source(
                profile, descriptors, text, digest(canonical(source)))
            row = write_arm(out / name, descriptors, text, manifest, tdqs=tdqs)
            row.update(_sizes(descriptors, overhead), checks=checks)
            if profile == "full":
                ranks = bm25(descriptors, "candidate-full", target_for=design.target)
                ranks["ranks_sha256"] = write(out / name / "bm25.json", ranks.pop("ranks"))
                row["bm25"] = ranks
            if label != "repaired":
                row.update(_compare(rows[against], row, (controls[against][0], descriptors)),
                           against=against, decision="do not migrate")
            rows[name] = row
            if label in ("repaired", "candidate"):
                controls[name] = descriptors, text
    write(out / "summary.json", result)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repair", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--wheel", type=Path)
    args = parser.parse_args(argv)
    result = generate(args.repair, args.out, args.wheel)
    print(json.dumps({k: result[k] for k in ("selected", "routing_claim_verified", "local_prediction")}))
    return int(any(row["lint"]["errors"] or row["lint"]["hard_gates"] for row in result["arms"].values()
                   if "lint" in row))


if __name__ == "__main__":
    raise SystemExit(main())
