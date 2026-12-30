#!/usr/bin/env python3
"""Render a release evidence table offline from a clean checkout.

Save --template outside the checkout. Fill every reference with a job, log,
digest or decision record and use passed, pending, skipped or waived. Run with
the completed JSON path to print Markdown. --check-tag refs/tags/vX.Y.Z checks
the local tag and requires complete declarations. Public inspection remains
unverified. Only scripts/release_gate.py authenticates release evidence.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import release_metadata, release_status
from scripts.release_check import REPO, release_version
from scripts.release_ci import CANARY_JOB, REQUIRED

CI = {job.key: job.label for job in REQUIRED.values()}
GATES = {
    **CI,
    "offline": "Local offline tests",
    "packaging": "Local packaging and installation",
    "sdk": "Local MCP SDK",
    "pinned": "Local pinned CLI",
    CANARY_JOB.key: CANARY_JOB.label,
    "upgrade": "Upgrade and rollback",
    "artifacts": "Canonical release inventory (identity.json)",
    "performance": "Local performance replay (summary.json)",
    "quality": "Independent definition review (certificate)",
    "routing": "Controlled pilot and held-out routing (certificate)",
    "live": "Live account tests",
    "glama": "Official Glama inspection",
}
JOB = re.compile(r"https://github\.com/houyhlouis/codex-mcp/actions/runs/[1-9][0-9]*/job/([1-9][0-9]*)")
PIN = re.compile(r"sha256:[0-9a-f]{64}")


def git(*args):
    # Bind Git to this checkout even when invoked from a hook. No remote fetch.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=REPO, env=env, text=True, timeout=30, stdin=subprocess.DEVNULL,
    ).strip()


def template(sha, version):
    gates = {name: {"sha": sha, "status": "pending", "reference": ""} for name in GATES}
    gates["glama"]["reference"] = release_status.STATUS
    return {"sha": sha, "version": version, "gates": gates, "glama_follow_up": release_metadata.pending_glama(version)}


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate evidence field")
    return fields


def report(data, sha, version, tag=None):
    if not isinstance(data, dict) or set(data) != {"sha", "version", "gates", "glama_follow_up"}:
        raise ValueError("Expected sha, version, gates and glama_follow_up")
    if data["sha"] != sha or data["version"] != version:
        raise ValueError("Evidence must match the full HEAD SHA and package version")
    follow_up = data["glama_follow_up"]
    release_metadata.validate_glama(follow_up, version)
    gates = data["gates"]
    if not isinstance(gates, dict) or gates.keys() != GATES.keys():
        raise ValueError("Missing or unknown gates. Check --template for the complete list")
    title = "Local candidate (no tag checked)"
    if tag is not None:
        if tag != f"refs/tags/v{version}":
            raise ValueError(f"Expected release ref refs/tags/v{version}")
        tag_object = git("show-ref", "--verify", "--hash", tag)
        if git("rev-parse", "--verify", tag_object + "^{commit}") != sha:
            raise ValueError("Local tag must resolve to the tested HEAD commit")
        title = f"Local tag dry run for `{tag}`"

    lines = [
        f"## {title}", "", f"Package version `{version}` at `{sha}`.", "",
        "Offline consistency check only. Operator-supplied references and CI results "
        "are unverified. This report does not establish release readiness.", "",
        f"Glama is unverified. {follow_up['owner']} checks at publication, after 24, 48 and 72 hours, "
        "then weekly. Open a corrective review within two business days of a miss.", "",
        "| Gate | Declared status | Job, log, digest or decision reference |", "|---|---|---|",
    ]
    jobs = set()
    pins = {}
    for name, label in GATES.items():
        row = gates[name]
        if not isinstance(row, dict) or set(row) != {"sha", "status", "reference"} or row["sha"] != sha:
            raise ValueError(f"{name} requires status, reference and the tested HEAD SHA")
        status, reference = row["status"], row["reference"]
        if status not in ("passed", "pending", "skipped", "waived"):
            raise ValueError(f"{name} has an invalid status")
        if not isinstance(reference, str) or not reference.strip() or not reference.isprintable() or "`" in reference:
            raise ValueError(f"{name} needs a single-line reference without backticks")
        if name == "glama":
            if status != "pending" or reference != release_status.STATUS:
                raise ValueError("Glama must remain pending in the pre-publication record")
        elif tag is not None and status != "passed" and not (name == "live" and status == "skipped"):
            raise ValueError(f"{name} requires passing evidence for the tag dry run")
        if status == "passed" and (name in CI or name == CANARY_JOB.key):
            job = JOB.fullmatch(reference)
            if not job or job[1] in jobs:
                raise ValueError(f"{name} needs a distinct GitHub Actions job URL for this repository")
            jobs.add(job[1])
        if status == "passed" and name in ("artifacts", "performance", "quality", "routing"):
            if not PIN.fullmatch(reference):
                raise ValueError(f"{name} needs a sha256: digest reference")
            report = "certificate" if name in ("quality", "routing") else name
            if pins.setdefault(report, reference) != reference:
                raise ValueError("Quality and routing must reference the same reviewed certificate")
        status = "explicitly waived" if status == "waived" else status
        reference = reference.replace("|", r"\|")
        lines.append(f"| {label} | {status} | `{reference}` |")
    if len(set(pins.values())) != len(pins):
        raise ValueError("Independent reports need distinct digest references")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path, nargs="?", help="Completed JSON evidence file")
    parser.add_argument("--template", action="store_true", help="Print an unfilled JSON template for HEAD")
    parser.add_argument("--check-tag", metavar="REF", help="Check local tag and declarations without approving release")
    args = parser.parse_args(argv)
    if args.template == bool(args.evidence) or (args.template and args.check_tag is not None):
        parser.error("Use --template alone or provide a JSON file with optional --check-tag REF")
    try:
        if git("rev-parse", "--show-prefix") or git("status", "--porcelain", "--untracked-files=normal"):
            raise ValueError("Use a clean Git checkout and keep evidence outside the source tree")
        sha = git("rev-parse", "--verify", "HEAD^{commit}")
        version = release_version()
        if args.template:
            print(json.dumps(template(sha, version), indent=2))
        else:
            data = json.loads(args.evidence.read_text(encoding="utf-8"), object_pairs_hook=unique_fields)
            print(report(data, sha, version, args.check_tag))
        return 0
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"FAIL release evidence: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
