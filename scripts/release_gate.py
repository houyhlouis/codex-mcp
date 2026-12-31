#!/usr/bin/env python3
"""Read-only GitHub verification for both manual publishers. Never publish or dispatch.

Use --check-ci SHA for the matrix. Add --reviewed-canary RUN_ID/ATTEMPT to
replay the reviewed dispatch against clean HEAD with the pinned release tools.
Optionally supply --artifacts DIR to compare a prepared candidate.

For a release, use --check-release refs/tags/vX.Y.Z --sha SHA
--reviewed-canary RUN_ID/ATTEMPT --artifacts DIR --certificate FILE
--certificate-sha256 HEX. Use the redacted certificate only and get its
digest separately from the release owner. Requires an authenticated gh CLI.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import release_metadata
from scripts.release_check import REPO, release_version
from scripts.release_ci import CANARY, CANARY_JOB, REPOSITORY, REPOSITORY_ID, REQUIRED, WORKFLOW, WORKFLOW_ID
from scripts.release_evidence import git, unique_fields

API = f"https://api.github.com/repos/{REPOSITORY}/actions"
WEB = f"https://github.com/{REPOSITORY}/actions"
SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
REVIEW = re.compile(r"[1-9][0-9]*/[1-9][0-9]*")
RESULTS = ("success", "failure", "cancelled", "timed_out", "skipped")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def positive(value):
    return type(value) is int and value > 0


def api(path):
    """Use fixed-host GETs only. Never echo credentials, response bodies or gh diagnostics."""
    command = ["gh", "api", "--hostname", "github.com", "--method", "GET",
               "--header", "Cache-Control: no-cache", f"repos/{REPOSITORY}/{path}"]
    try:
        if not (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")):
            subprocess.run(["gh", "auth", "status", "--hostname", "github.com"], check=True, timeout=30,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        result = subprocess.run(command, check=True, timeout=45, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        data = json.loads(result.stdout, object_pairs_hook=unique_fields)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError(f"Authenticated GitHub GET failed for {path} ({type(exc).__name__})") from None
    require(isinstance(data, dict), "Expected GitHub API object")
    return data


def pages(path, key):
    # Never follow a response-supplied URL. Refuse truncated, changing or capped searches.
    records = []
    total = None
    separator = "&" if "?" in path else "?"
    while total is None or len(records) < total:
        response = api(f"{path}{separator}per_page=100&page={len(records) // 100 + 1}")
        count, page = response.get("total_count"), response.get(key)
        require(positive(count) and count < 1000 and (total is None or count == total),
                f"Missing, changing or capped {key} count")
        total = count
        require(isinstance(page, list) and len(page) == min(100, total - len(records))
                and all(isinstance(entry, dict) for entry in page), f"Incomplete {key} page")
        records.extend(page)
    ids = [entry.get("id") for entry in records]
    require(all(map(positive, ids)) and len(set(ids)) == total, f"Invalid or duplicate {key} IDs")
    return records


def result(record):
    require(record.get("status") == "completed" and record.get("conclusion") in RESULTS,
            "Expected completed record with a known conclusion")
    return record["conclusion"]


def runs_for(sha):
    require(isinstance(sha, str) and SHA.fullmatch(sha), "Expected full commit SHA")
    runs = pages(f"actions/workflows/tests.yml/runs?head_sha={sha}", "workflow_runs")
    numbers = set()
    for run in runs:
        for key in ("repository", "head_repository"):
            repo = run.get(key)
            require(isinstance(repo, dict) and repo.get("full_name") == REPOSITORY
                    and positive(repo.get("id")) and repo["id"] == REPOSITORY_ID and repo.get("fork") is False,
                    "Wrong or forked repository")
        number, run_id = run.get("run_number"), run["id"]
        require(positive(number) and number not in numbers and positive(run.get("run_attempt")),
                "Invalid run number or attempt")
        numbers.add(number)
        require(positive(run.get("workflow_id")) and run["workflow_id"] == WORKFLOW_ID and run.get("name") == "Tests"
                and run.get("path") == WORKFLOW and run.get("head_sha") == sha
                and run.get("url") == f"{API}/runs/{run_id}" and run.get("html_url") == f"{WEB}/runs/{run_id}"
                and isinstance(run.get("head_branch"), str) and run["head_branch"]
                and run.get("event") in ("push", "workflow_dispatch", "pull_request", "schedule"),
                "Wrong Tests workflow, event or commit")
        result(run)
    return sorted(runs, key=lambda run: run["run_number"])


def snapshot(runs):
    # Recomputed independently in the protected job after environment approval.
    rows = [[run[key] for key in ("run_number", "id", "run_attempt", "status", "conclusion")] for run in runs]
    return hashlib.sha256((json.dumps(rows, separators=(",", ":")) + "\n").encode()).hexdigest()


def attempts(run, seen):
    run_id = run["id"]
    jobs = pages(f"actions/runs/{run_id}/jobs?filter=all", "jobs")
    groups = {}
    for job in jobs:
        job_id, number, name = job["id"], job.get("run_attempt"), job.get("name")
        require(job_id not in seen and positive(number) and number <= run["run_attempt"],
                "Duplicate job or invalid attempt")
        seen.add(job_id)
        attempt = groups.setdefault(number, {})
        if run["event"] == "schedule" and name != CANARY:
            # A false job condition can skip a matrix before expansion. Such
            # placeholders have no runner and never supply release evidence.
            require(result(job) == "skipped" and job.get("steps") == [], "Unexpected scheduled job")
            continue
        require(isinstance(name, str) and (name in REQUIRED or name == CANARY) and name not in attempt,
                "Unexpected or duplicate job name")
        spec = CANARY_JOB if name == CANARY else REQUIRED[name]
        require(positive(job.get("run_id")) and job["run_id"] == run_id and job.get("head_sha") == run["head_sha"]
                and job.get("head_branch") == run["head_branch"] and job.get("workflow_name") == "Tests"
                and job.get("run_url") == run["url"] and job.get("labels") == [spec.runner]
                and job.get("url") == f"{API}/jobs/{job_id}"
                and job.get("html_url") == f"{WEB}/runs/{run_id}/job/{job_id}", f"Wrong job provenance for {name}")
        attempt[name] = job
    require(len(groups) == run["run_attempt"], "Missing run attempt")
    return sorted(groups.items())


def check_steps(job, spec):
    steps, numbers = {}, set()
    require(isinstance(job.get("steps"), list), "Missing job steps")
    for step in job["steps"]:
        require(isinstance(step, dict), "Malformed job step")
        name, number = step.get("name"), step.get("number")
        require(isinstance(name, str) and name and name not in steps and positive(number) and number not in numbers,
                "Invalid or duplicate job step")
        numbers.add(number)
        steps[name] = result(step)
    if result(job) != "success":
        return False
    # Only the two explicitly conditional steps may be skipped on their other matrix legs.
    return (set(spec.steps) <= steps.keys()
            and all(status == ("skipped" if name in spec.skipped else "success") for name, status in steps.items()))


def timestamp(job, key):
    value = job.get(key)
    require(isinstance(value, str), f"Missing job {key}")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")


def verify_canary_review(canaries, reviewed):
    """Only a manual pass after every other canary execution is current."""
    require(reviewed in canaries, "No matching exact-SHA manual canary to review")
    run, job, passed = canaries[reviewed]
    require(run["event"] == "workflow_dispatch" and job["run_attempt"] == run["run_attempt"] and passed,
            "Review the latest passing exact-SHA manual canary run and attempt")
    start, end = timestamp(job, "started_at"), timestamp(job, "completed_at")
    require(start <= end, "Invalid reviewed manual canary execution times")
    for ref, (other, prior, ok) in canaries.items():
        if ref == reviewed:
            continue
        began, finished = timestamp(prior, "started_at"), timestamp(prior, "completed_at")
        require(began <= finished, f"Invalid canary execution times for {ref}")
        # GitHub gives retained jobs new IDs but keeps their original execution
        # times when a different matrix leg is retried in the same workflow run.
        if ok and other["id"] == run["id"] and (began, finished) == (start, end):
            require(prior["steps"] == job["steps"] and prior.get("runner_id") == job.get("runner_id"),
                    "Changed retained canary execution")
            continue
        if not ok:
            require(finished < start, f"No later verified pass after the unsuccessful {ref} canary")
        require(finished < start, f"Review a manual canary that starts after {ref} finishes")


def inspect_ci(sha, reviewed_canary=None):
    """Collect the exact execution history. A green matrix alone cannot authorize release."""
    if reviewed_canary is not None:
        require(REVIEW.fullmatch(reviewed_canary), "Expected reviewed RUN_ID/ATTEMPT")
    runs = runs_for(sha)
    # PR jobs can exercise a merge commit. Scheduled runs only exercise the canary.
    eligible = [run for run in runs if run["event"] in ("push", "workflow_dispatch")]
    require(eligible, "No matching Tests push or dispatch")
    seen, previous_red, errors, canaries = set(), {}, [], {}
    reviewed_run, reviewed_attempts = None, None
    for run in runs:
        if run["event"] == "pull_request":
            continue
        history = attempts(run, seen)
        for number, jobs in history:
            ref = f"{run['id']}/{number}"
            require(CANARY in jobs, f"{ref} missing canary record")
            canary = jobs[CANARY]
            ok = check_steps(canary, CANARY_JOB)
            state = "passed" if ok else ("skipped" if result(canary) == "skipped" else "failed")
            print(f"Separate CLI canary {ref} {state} {canary['html_url']}")
            if run["event"] == "schedule":
                require(state != "skipped", f"{ref} scheduled canary was skipped")
                canaries[ref] = run, canary, ok
                continue
            if run["event"] == "workflow_dispatch" and state != "skipped":
                canaries[ref] = run, canary, ok
            current = number == run["run_attempt"]
            selected = current and run == eligible[-1]
            reviewed = current and ref == reviewed_canary
            if reviewed:
                reviewed_run, reviewed_attempts = run, history
            passed = 0
            for name, spec in REQUIRED.items():
                job = jobs.get(name)
                if not job:
                    errors.append(f"{ref} missing {name}")
                    continue
                if check_steps(job, spec):
                    passed += 1
                    if selected:
                        print(f"PASS {name} {job['html_url']}")
                    if name in previous_red and timestamp(job, "started_at") > previous_red[name]:
                        del previous_red[name]
                else:
                    print(f"{ref} {name} {result(job)}, {len(job['steps'])} steps {job['html_url']}")
                    if selected or reviewed or result(job) == "success":
                        errors.append(f"{ref} {name} requires a passing job and all required steps")
                    failed = timestamp(job, "completed_at")
                    previous_red[name] = max(previous_red.get(name, failed), failed)
            print(f"Tests {ref} {passed}/{len(REQUIRED)} required jobs passed")
            if current and result(run) != "success" and (selected or reviewed or passed == len(REQUIRED)):
                errors.append(f"{ref} workflow did not succeed")
    for name in previous_red:
        errors.append(f"No later verified pass after the last unsuccessful {name} job")
    if reviewed_canary is not None:
        verify_canary_review(canaries, reviewed_canary)
    require(not errors, ", ".join(errors))
    return snapshot(runs), reviewed_run, reviewed_attempts


def require_head(sha):
    require(isinstance(sha, str) and SHA.fullmatch(sha) and git("rev-parse", "--verify", "HEAD^{commit}") == sha,
            "Dispatch SHA must match checked-out HEAD")
    require(not git("status", "--porcelain", "--untracked-files=normal"), "Expected a clean checkout")


def check_ci(sha, reviewed_canary=None, *, artifacts=None):
    """Verify available engineering checks without requiring a tag or approving a release."""
    if reviewed_canary is None:
        require(artifacts is None, "Use --artifacts with a reviewed manual canary")
        digest, _, _ = inspect_ci(sha)
        require(snapshot(runs_for(sha)) == digest, "Tests runs changed during verification")
        return digest
    require(REVIEW.fullmatch(reviewed_canary), "Expected reviewed RUN_ID/ATTEMPT")
    require_head(sha)
    from scripts import release_artifacts

    with tempfile.TemporaryDirectory(prefix="codex-preflight-") as work:
        if artifacts is None:
            artifacts = Path(work) / "candidate"
            identity = release_artifacts.build(artifacts)
        else:
            identity = release_artifacts.verify(artifacts)
        proofs = check_candidate(sha, reviewed_canary, artifacts, identity)
    require_head(sha)
    recheck_ci(sha, reviewed_canary, proofs)
    for key, value in proofs.items():
        print(f"{key}={value}")
    return proofs["snapshot"]


def check_candidate(sha, reviewed_canary, artifacts, identity):
    """Bind the reviewed manual dispatch to fresh checkout, build and wire bytes."""
    from scripts import hosted_evidence
    from scripts.quality.scores import canonical, digest

    require(identity["revision"] == sha, "Candidate must match the tested commit")
    state, run, history = inspect_ci(sha, reviewed_canary)
    require(run is not None and history, "Missing reviewed Tests dispatch")
    hosted = hosted_evidence.verify(artifacts, run, history, pages=pages)
    require(isinstance(hosted, str) and SHA256.fullmatch(hosted), "Missing verified hosted evidence")
    return {"snapshot": state, "hosted_sha256": hosted, "artifacts_sha256": digest(canonical(identity)),
            "wheel_sha256": identity["wheel_sha256"], "sdist_sha256": identity["sdist_sha256"]}


def recheck_ci(sha, reviewed_canary, proofs):
    """Uploads can expire or disappear during the final local checks without a run changing."""
    from scripts import hosted_evidence

    run_id = int(reviewed_canary.split("/")[0])
    records = pages(f"actions/runs/{run_id}/artifacts", "artifacts")
    try:
        current = hosted_evidence.snapshot(records)
    except (KeyError, TypeError, ValueError):
        raise ValueError("Invalid hosted Tests artifact inventory") from None
    require(current == proofs["hosted_sha256"], "Hosted Tests artifacts changed during verification")
    require(snapshot(runs_for(sha)) == proofs["snapshot"], "Tests runs changed during verification")


def check_release(ref, sha, reviewed_canary, *, artifacts=None, certificate=None, certificate_sha256=None):
    """The shared mandatory preflight. Neither local reports nor hosted controls can replace the certificate."""
    from scripts import certify, release_artifacts

    version = release_version(REPO)
    require(ref == "refs/tags/v" + version, "Expected version-matching release tag")
    require(reviewed_canary and REVIEW.fullmatch(reviewed_canary), "Supply reviewed canary RUN_ID/ATTEMPT")
    require_head(sha)
    tag = git("show-ref", "--verify", "--hash", ref)
    require(SHA.fullmatch(tag) and git("rev-parse", "--verify", tag + "^{commit}") == sha,
            "Local release tag must resolve to HEAD")
    release_metadata.require_finalized(REPO, version)
    require(artifacts is not None, "Supply --artifacts with the prepared release")
    require(certificate is not None and certificate.is_file() and not certificate.is_symlink(),
            "Supply --certificate with the redacted private evaluation certificate")
    require(isinstance(certificate_sha256, str) and SHA256.fullmatch(certificate_sha256),
            "Supply the independently protected --certificate-sha256 digest")
    identity = release_artifacts.verify(artifacts)
    require(identity["revision"] == sha and identity["version"] == version, "Wrong release identity")
    certify.verify(certificate, certificate_sha256, identity)
    proofs = check_candidate(sha, reviewed_canary, artifacts, identity)
    # The prepared files and checkout remain mutable while GitHub is queried.
    require(release_artifacts.verify(artifacts) == identity, "Reviewed inventory changed")
    certify.verify(certificate, certificate_sha256, identity)
    recheck_ci(sha, reviewed_canary, proofs)
    require(git("show-ref", "--verify", "--hash", ref) == tag, "Local release tag changed during verification")
    # Match the immutable Git object itself, including the annotation, then pin
    # that object across environment approval. Git peeled it to HEAD above.
    remote = api(f"git/ref/{ref.removeprefix('refs/')}")
    target = remote.get("object")
    require(remote.get("ref") == ref and isinstance(target, dict) and target.get("sha") == tag
            and target.get("type") == ("commit" if tag == sha else "tag"), "Remote release tag differs from checkout")
    return {"tag": tag, **proofs, "certificate_sha256": certificate_sha256}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--check-ci", metavar="SHA")
    action.add_argument("--check-release", metavar="REF")
    parser.add_argument("--sha")
    parser.add_argument("--reviewed-canary", metavar="RUN_ID/ATTEMPT")
    parser.add_argument("--artifacts", type=Path, metavar="DIR", help="Prepared release_artifacts directory")
    parser.add_argument("--certificate", type=Path, metavar="FILE", help="Redacted private evaluation certificate")
    parser.add_argument("--certificate-sha256", metavar="HEX", help="Separately protected approved digest")
    parser.add_argument("--github-output", action="store_true", help="Record verified objects for the manual publishers")
    args = parser.parse_args(argv)
    try:
        if args.check_ci is not None:
            require(not args.github_output and args.sha is None and args.certificate is None
                    and args.certificate_sha256 is None, "Use release-only inputs with --check-release")
            check_ci(args.check_ci, args.reviewed_canary, artifacts=args.artifacts)
            print(f"Verified Tests at {args.check_ci}. No release tag checked. "
                  "Private evaluation unchecked. Release gate open. Glama unverified.")
        else:
            proofs = check_release(args.check_release, args.sha, args.reviewed_canary, artifacts=args.artifacts,
                                   certificate=args.certificate, certificate_sha256=args.certificate_sha256)
            if args.github_output:
                with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="ascii") as output:
                    for key, value in proofs.items():
                        print(f"{key}={value}", file=output)
            print(f"Verified {args.check_release} at {args.sha} and reviewed canary {args.reviewed_canary}. "
                  "Glama unverified.")
        return 0
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tarfile.TarError, zipfile.BadZipFile) as exc:
        print(f"FAIL release gate: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
