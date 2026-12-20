#!/usr/bin/env python3
"""Render a release evidence table offline from a clean checkout.

Run with --template and save the JSON outside the checkout. Fill every reference
with a job, log or decision record and use passed, pending, skipped or waived.
CI passes require distinct GitHub Actions job URLs. Run with the completed JSON
path to print Markdown. --check-tag refs/tags/vX.Y.Z also checks a local tag and
requires passing CI records. Review job contents and provenance independently.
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

from scripts.release_check import REPO, release_version

CI = {
    f"ci-{runner}-{python}": f"CI offline / {runner} / Python {python}"
    for runner in ("ubuntu", "windows", "macos") for python in ("3.11", "3.14")
}
CI["ci-protocol"] = "CI pinned protocol and contracts"
GATES = {
    **CI,
    "offline": "Local offline tests",
    "packaging": "Local packaging and installation",
    "sdk": "Local MCP SDK",
    "pinned": "Local pinned CLI",
    "latest": "Latest CLI canary",
    "upgrade": "Upgrade and rollback",
    "live": "Live account tests",
    "glama": "Official Glama inspection",
}
JOB = re.compile(r"https://github\.com/houyhlouis/codex-mcp/actions/runs/[1-9][0-9]*/job/([1-9][0-9]*)")


def git(*args):
    # Bind Git to this checkout even when invoked from a hook. No remote fetch.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_ALLOW_PROTOCOL="", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
        cwd=REPO, env=env, text=True, timeout=30, stdin=subprocess.DEVNULL,
    ).strip()


def template(sha, version):
    return {"sha": sha, "version": version, "gates": {
        name: {"sha": sha, "status": "pending", "reference": ""} for name in GATES
    }}


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate evidence field")
    return fields


def report(data, sha, version, tag=None):
    if not isinstance(data, dict) or set(data) != {"sha", "version", "gates"}:
        raise ValueError("Expected sha, version and gates")
    if data["sha"] != sha or data["version"] != version:
        raise ValueError("Evidence must match the full HEAD SHA and package version")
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
        "| Gate | Status | Job, log or decision reference |", "|---|---|---|",
    ]
    jobs = set()
    for name, label in GATES.items():
        row = gates[name]
        if not isinstance(row, dict) or set(row) != {"sha", "status", "reference"} or row["sha"] != sha:
            raise ValueError(f"{name} requires status, reference and the tested HEAD SHA")
        status, reference = row["status"], row["reference"]
        if status not in ("passed", "pending", "skipped", "waived"):
            raise ValueError(f"{name} has an invalid status")
        if not isinstance(reference, str) or not reference.strip() or not reference.isprintable() or "`" in reference:
            raise ValueError(f"{name} needs a single-line reference without backticks")
        if name in CI:
            if status == "passed":
                job = JOB.fullmatch(reference)
                if not job or job[1] in jobs:
                    raise ValueError(f"{name} needs a distinct GitHub Actions job URL for this repository")
                jobs.add(job[1])
            elif tag is not None:
                raise ValueError(f"{name} requires passing CI evidence for the tag dry run")
        status = "explicitly waived" if status == "waived" else status
        reference = reference.replace("|", r"\|")
        lines.append(f"| {label} | {status} | `{reference}` |")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path, nargs="?", help="Completed JSON evidence file")
    parser.add_argument("--template", action="store_true", help="Print an unfilled JSON template for HEAD")
    parser.add_argument("--check-tag", metavar="REF", help="Dry-run local tag and required CI evidence checks")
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
