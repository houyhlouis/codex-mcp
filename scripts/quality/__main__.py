"""Offline TDQS checks and independently authorized collection. No publishing or page fetches."""

import argparse
import json
from pathlib import Path
import subprocess

from .plan import prepare
from .public import freeze, inspect, inventory
from .records import collect, replay
from .reference import diagnostics, reference
from .scores import ARCHIVE, HISTORY, digest, historical, read, write


def arguments(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("history", help="Recompute archived panels with Decimal half-up")
    capture = commands.add_parser("freeze", help="Bind raw initialize and tools/list frames before tagging")
    for arg in ("hello", "listing", "artifact", "out"):
        capture.add_argument("--" + arg, type=Path, required=True)
    for arg in ("revision", "tree"):
        capture.add_argument("--" + arg, required=True)
    public = commands.add_parser("public", help="Compare schema.html and every saved tool panel")
    observer = commands.add_parser("inventory", help="Seal original HTML digests and verified acquisition times")
    observer.add_argument("--manifest", type=Path, required=True)
    observer.add_argument("--times", type=Path, required=True, help="JSON map from HTML filename to UTC acquisition time")
    observer.add_argument("--out", type=Path, required=True)
    for command in (observer, public):
        command.add_argument("--pages", type=Path, required=True)
        command.add_argument("--sha256", required=command == observer, help="The pre-tag manifest digest")
        command.add_argument("--published-at", required=command == observer, help="Release UTC timestamp ending in Z")
        command.add_argument("--spec", required=command == observer, help="Reviewed comparison version or unknown")
    modes = public.add_mutually_exclusive_group(required=True)
    modes.add_argument("--archive-v05", action="store_true")
    modes.add_argument("--manifest", type=Path)
    public.add_argument("--retrieval", type=Path, help="Original capture inventory")
    public.add_argument("--retrieval-sha256", help="Separately retained digest from the release observer")
    lint = commands.add_parser("lint", help="Run the reference CLI and hash all prompts, without inference")
    lint.add_argument("--manifest", type=Path)
    plan = commands.add_parser("plan", help="Freeze the full per-judge request schedule without collection")
    plan.add_argument("--config", type=Path, required=True)
    run = commands.add_parser("collect", help="Invoke a separately authorized external provider")
    run.add_argument("--provider", type=Path, required=True)
    run.add_argument("--approve-requests", type=int, required=True)
    check = commands.add_parser("replay", help="Verify raw records offline and check local calibration")
    check.add_argument("--records", type=Path, required=True)
    check.add_argument("--records-sha256", required=True)
    for command in (run, check):
        command.add_argument("--plan", type=Path, required=True)
        command.add_argument("--sha256", required=True, help="Preregistered plan digest")
    for command in (lint, plan, run, check):
        command.add_argument("--wheel", type=Path, required=True)
        if command != check:
            command.add_argument("--out", type=Path, required=True, help="New output path")
    return parser.parse_args(argv)


def execute(args):
    if args.command == "history":
        return {v: historical(v) for v in read(ARCHIVE / "history.json", HISTORY)["releases"]}, 0
    if args.command == "freeze":
        artifact = args.artifact.read_bytes()
        if not artifact:
            raise ValueError("Empty release artifact")
        manifest = freeze(args.hello.read_bytes().decode(), args.listing.read_bytes().decode(),
                          digest(artifact), args.revision, args.tree)
        return {"manifest_sha256": write(args.out, manifest), "version": manifest["version"]}, 0
    if args.command == "inventory":
        capture = inventory(args.pages, manifest=read(args.manifest, args.sha256), manifest_sha256=args.sha256,
                            published_at=args.published_at, spec=args.spec, times=read(args.times))
        return {"retrieval_sha256": write(args.out, capture), "pages": len(capture["pages"])}, 0
    if args.command == "public":
        details = (args.sha256, args.published_at, args.retrieval, args.retrieval_sha256, args.spec)
        if args.archive_v05:
            if any(details):
                raise ValueError("Historical mode cannot verify a new release")
            report = inspect(args.pages, archived=True)
        else:
            if not all(details):
                raise ValueError("Supply --sha256 --published-at --retrieval --retrieval-sha256 --spec")
            report = inspect(args.pages, manifest=read(args.manifest, args.sha256), manifest_sha256=args.sha256,
                             retrieval=read(args.retrieval, args.retrieval_sha256), retrieval_sha256=args.retrieval_sha256,
                             published_at=args.published_at, spec=args.spec)
        return report, {"achieved": 0, "below target": 1, "unverified": 2}[report["status"]]
    if args.command == "lint":
        result = diagnostics(args.wheel, args.out, read(args.manifest) if args.manifest else None)
        return result, int(any(r["hard_gates"] or r["errors"] for r in result["lint"].values()))
    if args.command == "plan":
        plan = prepare(*reference(args.wheel), args.config)
        return {"sha256": write(args.out, plan), "requests": plan["request_count"], "local_prediction": "unrun"}, 0
    if args.command == "collect":
        return collect(args.wheel, args.plan, args.sha256, args.provider, args.approve_requests, args.out), 0
    report = replay(args.wheel, args.plan, args.sha256, args.records, args.records_sha256)
    return report, {"passed": 0, "below target": 1, "inconclusive": 2}[report["local_prediction"]]


def main(argv=None):
    args = arguments(argv)
    try:
        result, status = execute(args)
    except (OSError, ImportError, ValueError, LookupError, TypeError, AttributeError,
            ArithmeticError, RecursionError, subprocess.SubprocessError) as error:
        result, status = {"status": "unverified", "reason": str(error)}, 2
        if args.command in ("plan", "collect", "replay"):
            result["local_prediction"] = "inconclusive"
    print(json.dumps(result, allow_nan=False, sort_keys=True, default=float))
    return status


if __name__ == "__main__":
    raise SystemExit(main())
