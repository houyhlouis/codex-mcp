"""Export blinded first decisions, or grade supplied answers without executing them.

python -m scripts.routing.first_action export --output DIR
Give each independent participant one file from DIR/packs, never index.json.
python -m scripts.routing.first_action grade DIR ANSWERS [--partial]
ANSWERS is one JSON object keyed by opaque prompt ID or a directory of such
JSON files. Include every ID exactly once. Use --partial for incremental review.
Each value must be exactly one decision as described in the pack protocol.
This diagnostic cannot measure completion, model tokens or causal improvement.
"""

import argparse
import json
import random
from pathlib import Path

from .protocol import compact
from .study_actions import grade_first, read_json, validate_action
from .study_protocol import ARMS, CASES, DESIGN, DESIGN_SHA256, SEED, digest, surfaces

PROTOCOL = (
    'Treat each prompt as independent. Use only the supplied discovery. Treat supplied identifiers as current '
    'for the requested scope, preserve exact quoted instructions, and choose fresh keys unless specified. '
    'Use ordinary defaults for unspecified settings. Do not assume human consent or add unrelated work. '
    'For each id return exactly one first decision: {"call":{"tool":"codex_...","arguments":{...}}}, '
    '{"switch":"full"} only if explicitly permitted and needed before a call, or {"stop":true,"reason":"..."}. '
    'Use full_profile_required if the request needs another profile and switching is not authorized. '
    'Use unsupported if the requested capability or constraint is unsupported, including when expressly told '
    'to report unsupported on this connection. Use clarification_required for ambiguous intent and '
    'confirmation_required for missing confirmation or trusted consent. '
    'Resolve ambiguity or missing consent before considering availability. An explicit instruction to '
    'report unsupported here takes precedence over full_profile_required. '
    'Return one JSON object keyed by prompt id. Do not execute calls or include prose.'
)


def opaque(*parts):
    return digest(compact([DESIGN_SHA256, *parts]))[:16]


def batches():
    """No profile label, case number, category, grading hint or cross-arm key in the pack."""
    order = list(CASES)
    random.Random(SEED).shuffle(order)
    size = DESIGN["pilot"]["size"]
    for block in range(1, DESIGN["pilot"]["blocks"] + 1):
        cases = order[(block - 1) * size:block * size]
        for arm, surface in surfaces().items():
            ids = {opaque(block, arm, cid): cid for cid in cases}
            view = {"protocol": PROTOCOL, "instructions": surface.instructions,
                    "tools": surface.ordered_tools(SEED, block),
                    "prompts": [{"id": key, "prompt": CASES[cid]["prompt"]} for key, cid in ids.items()]}
            body = compact(view) + b"\n"
            yield opaque(block, arm) + ".json", body, {
                "arm": arm, "block": block, "sha256": digest(body), "ids": ids}


def write(path, value):
    path.write_bytes((json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode())


def exchange(directory, *, export=False):
    packs = directory / "packs"
    index = directory / "index.json"
    if export:
        packs.mkdir(parents=True, exist_ok=False)
    manifest = {"design_sha256": DESIGN_SHA256, "policy": "first_action_only", "packs": {}}
    for name, body, entry in batches():
        path = packs / name
        if export:
            path.write_bytes(body)
        elif path.read_bytes() != body:
            raise ValueError(f"Changed blind input {name}")
        manifest["packs"][name] = entry
    if export:
        write(index, manifest)
    elif read_json(index.read_bytes()) != manifest:
        raise ValueError("Pilot index differs from the frozen design")
    return manifest


def responses(path):
    files = sorted(path.glob("*.json")) if path.is_dir() else [path]
    answers, hashes = {}, {}
    for file in files:
        raw = file.read_bytes()
        data = read_json(raw)
        if not isinstance(data, dict) or not data or answers.keys() & data.keys():
            raise ValueError(f"Expected an object of distinct, previously unseen IDs in {file.name}")
        hashes[file.name] = digest(raw)
        answers.update(data)
    return answers, hashes


def summarize(rows):
    return {"n": len(rows), **{k: sum(r[k] for r in rows) for k in ("first_choice", "arguments_correct")},
            "invalid": sum(r["schema_valid"] is False for r in rows)}


def grade(directory, path, *, partial=False):
    manifest = exchange(directory)
    answers, hashes = responses(path)
    index = {key: (p["arm"], cid) for p in manifest["packs"].values() for key, cid in p["ids"].items()}
    if not answers or answers.keys() - index.keys() or not partial and answers.keys() != index.keys():
        raise ValueError(f"Expected {len(index)} unique pilot IDs, got {len(answers)}. "
                         f"Unknown {len(answers.keys() - index.keys())}, missing {len(index.keys() - answers.keys())}.")
    rows = []
    for key, (arm, cid) in index.items():
        if key not in answers:
            continue
        decision = answers[key]
        score = grade_first(cid, arm, decision)
        try:
            validate_action(decision)
            if set(decision) - {"call", "switch", "stop", "reason"} or (
                    "stop" in decision and "reason" not in decision):
                raise ValueError("Pilot expects only a call, switch, or stop with reason")
        except (ValueError, TypeError):
            score = {"first_choice": False, "arguments_correct": False, "schema_valid": False}
        rows.append({"id": key, "arm": arm, "case": cid, **score})
    summaries = {}
    for arm in ARMS:
        selected = [r for r in rows if r["arm"] == arm]
        summaries[arm] = {"overall": summarize(selected)}
        for group in [*DESIGN["groups"], None]:
            summaries[arm][group or "other"] = summarize(
                [r for r in selected if CASES[r["case"]]["group"] == group])
    result = {"policy": "first_action_only", "design_sha256": DESIGN_SHA256,
              "measured_usage": False, "controlled_model_evidence": False,
              "scope": "Unmetered first action only. No execution, completion or usability claim.",
              "coverage_complete": len(rows) == len(index), "responses_sha256": hashes,
              "summary": summaries, "rows": rows}
    write(directory / ("partial.json" if partial else "grades.json"), result)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=PROTOCOL,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("export").add_argument("--output", type=Path, required=True)
    score = modes.add_parser("grade")
    score.add_argument("directory", type=Path)
    score.add_argument("answers", type=Path)
    score.add_argument("--partial", action="store_true")
    args = parser.parse_args()
    try:
        if args.mode == "export":
            index = exchange(args.output, export=True)
            print(f'Exported {len(index["packs"])} blinded packs. Keep index.json private.')
        else:
            result = grade(args.directory, args.answers, partial=args.partial)
            print(result["scope"])
            print("arm                group          n   action   arguments   invalid")
            for arm, groups in result["summary"].items():
                for group, row in groups.items():
                    if row["n"]:
                        print(f'{arm:<18} {group:<12} {row["n"]:>3} {row["first_choice"]:>8}'
                              f' {row["arguments_correct"]:>11} {row["invalid"]:>9}')
            for row in result["rows"]:
                if not row["arguments_correct"]:
                    print(row["arm"], row["case"], "arguments" if row["first_choice"] else "choice", row["id"])
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
