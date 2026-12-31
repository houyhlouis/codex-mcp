"""Offline GitHub and temporary Git fixtures. No dispatch or publishing action."""

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import __version__ as VERSION
from scripts import certify, hosted_evidence, release_artifacts, release_evidence, release_gate as gate
from scripts.quality.scores import canonical, digest
from scripts.release_ci import CANARY, CANARY_JOB, REQUIRED
from tests.test_release_check import write_release_fixture

SHA, OTHER = "a" * 40, "b" * 40
REF = "refs/tags/v" + VERSION
REPO = {"full_name": gate.REPOSITORY, "id": gate.REPOSITORY_ID, "fork": False}


class SyntheticAPI:
    """Generate the complete job set GitHub reports for each run attempt."""

    def __init__(self, sha=SHA):
        self.sha = sha
        self.runs = []
        self.jobs = {}
        self.artifacts = {}
        self.tag = {"ref": REF, "object": {"type": "commit", "sha": sha}}

    def add(self, event="push", attempts=1):
        number = len(self.runs) + 1
        run_id = number + 100
        run = dict(id=run_id, run_number=number, run_attempt=attempts, workflow_id=gate.WORKFLOW_ID,
                   name="Tests", path=gate.WORKFLOW, head_sha=self.sha, head_branch="release", event=event,
                   repository=REPO.copy(), head_repository=REPO.copy(), url=f"{gate.API}/runs/{run_id}",
                   html_url=f"{gate.WEB}/runs/{run_id}", status="completed", conclusion="success")
        self.runs.insert(0, run)
        if event == "workflow_dispatch":
            self.artifacts[run_id] = [
                dict(id=900 + n, name=f"{key}-{self.sha}-{run_id}-{attempts}", size_in_bytes=400,
                     digest="sha256:" + digest(key.encode()), expired=False, created_at="2026-01-01T00:01:01Z",
                     workflow_run=dict(id=run_id, head_sha=self.sha, repository_id=gate.REPOSITORY_ID,
                                       head_repository_id=gate.REPOSITORY_ID))
                for n, key in enumerate(hosted_evidence.UPLOADS)
            ]
        jobs = self.jobs[run_id] = []
        for attempt in range(1, attempts + 1):
            for name, spec in {**REQUIRED, CANARY: CANARY_JOB}.items():
                job_id = run_id * 1000 + len(jobs) + 1
                skipped = (name == CANARY and event == "push") or (name != CANARY and event == "schedule")
                steps = [dict(name=step, number=i, status="completed",
                              conclusion="skipped" if step in spec.skipped else "success")
                         for i, step in enumerate(spec.steps, 1)]
                jobs.append(dict(
                    name=name, id=job_id, run_id=run_id, run_attempt=attempt, workflow_name="Tests",
                    head_sha=self.sha, head_branch=run["head_branch"], labels=[spec.runner], run_url=run["url"],
                    url=f"{gate.API}/jobs/{job_id}", html_url=f"{run['html_url']}/job/{job_id}",
                    status="completed", conclusion="skipped" if skipped else "success", steps=[] if skipped else steps,
                    started_at=f"2026-01-{number:02}T00:{attempt:02}:00Z",
                    completed_at=f"2026-01-{number:02}T00:{attempt:02}:10Z",
                ))
        return run, jobs

    def get(self, path):
        if path == "git/ref/tags/v" + VERSION:
            return self.tag
        if path.endswith("/artifacts?per_page=100&page=1"):
            records = self.artifacts[int(path.split("/")[2])]
            return {"total_count": len(records), "artifacts": records}
        endpoint, page = path.split("&per_page=100&page=")
        if endpoint == f"actions/workflows/tests.yml/runs?head_sha={self.sha}":
            key, records = "workflow_runs", self.runs
        else:
            run_id = int(endpoint.split("/")[2])
            if endpoint != f"actions/runs/{run_id}/jobs?filter=all":
                raise AssertionError(path)
            key, records = "jobs", self.jobs[run_id]
        return {"total_count": len(records), key: records[(int(page) - 1) * 100:int(page) * 100]}


class ReleaseGateTest(unittest.TestCase):
    def setUp(self):
        self.api = SyntheticAPI()
        self.get = self.enterContext(patch.object(gate, "api", side_effect=self.api.get))
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.err = self.enterContext(redirect_stderr(io.StringIO()))

    def test_check_only_needs_no_tag_and_keeps_canary_separate(self):
        self.api.add()
        with patch.object(gate, "git", side_effect=AssertionError("local Git")):
            self.assertEqual(gate.main(["--check-ci", SHA]), 0)
        self.assertIn("Tests 101/1 16/16 required jobs passed", self.out.getvalue())
        self.assertIn("Separate CLI canary 101/1 skipped", self.out.getvalue())
        self.assertIn("No release tag checked", self.out.getvalue())
        self.assertEqual(gate.main(["--check-ci", SHA, "--reviewed-canary", "101/1"]), 1)
        self.assertEqual(gate.main(["--check-ci", SHA, "--github-output"]), 1)
        self.assertFalse(any("git/ref" in call.args[0] for call in self.get.call_args_list))

    def checkout(self, *, draft=False, draft_guide=None):
        """Track the real version inputs and bilingual guides in a temporary Git tree."""
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="release test ")))
        root = directory / "fixture"
        root.mkdir()
        write_release_fixture(root, VERSION, draft=draft)
        if draft_guide:
            source = directory / "draft"
            source.mkdir()
            write_release_fixture(source, VERSION, draft=True)
            shutil.copyfile(source / draft_guide, root / draft_guide)
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="")

        def git(*args, data=""):
            return subprocess.check_output(["git", "-c", "core.hooksPath=" + str(root / "no-hooks"), *args],
                                           cwd=root, env=env, input=data.encode("ascii"), timeout=15).decode().strip()

        git("init", "--quiet", "--object-format=sha1")
        git("config", "--local", "core.autocrlf", "false")
        git("add", "--force", "--", ".")
        tree = git("write-tree")
        author = "Fixture <fixture@example.invalid> 1600000000 +0000"
        sha = git("hash-object", "-w", "-t", "commit", "--stdin",
                  data=f"tree {tree}\nauthor {author}\ncommitter {author}\n\nSynthetic test\n")
        git("update-ref", "HEAD", sha)
        git("update-ref", REF, sha)
        self.api = SyntheticAPI(sha)
        self.get.side_effect = self.api.get
        self.enterContext(patch.object(gate, "REPO", root))
        self.enterContext(patch.object(release_evidence, "REPO", root))
        return root, git, sha

    def isolate_proofs(self, root, sha):
        """Stub only the expensive local build and hosted bytes. No certificate is issued."""
        self.identity = dict(revision=sha, version=VERSION, wheel_sha256=digest(b"wheel"), sdist_sha256=digest(b"sdist"))
        self.build = self.enterContext(patch.object(release_artifacts, "build", return_value=self.identity))
        self.rebuild = self.enterContext(patch.object(release_artifacts, "verify", return_value=self.identity))
        def verify(path, run, history, *, pages):
            return hosted_evidence.snapshot(self.api.artifacts[run["id"]])

        self.hosted = self.enterContext(patch.object(hosted_evidence, "verify", side_effect=verify))
        self.prepared = root.parent / "prepared release"
        self.prepared.mkdir()
        self.file = root.parent / "invalid record"
        self.file.write_bytes(b"synthetic-private-marker")
        self.pin = digest(self.file.read_bytes())
        self.inputs = dict(artifacts=self.prepared, certificate=self.file, certificate_sha256=self.pin)
        self.options = ["--artifacts", str(self.prepared), "--certificate", str(self.file),
                        "--certificate-sha256", self.pin]

    def test_wrong_ref_or_sha_never_queries_github(self):
        root, git, sha = self.checkout()
        with patch.object(gate, "git") as local:
            for ref in (git("symbolic-ref", "HEAD"), "refs/heads/v" + VERSION, "refs/tags/v9.8.8",
                        "v" + VERSION, REF + "-rc1", "", REF + "/extra"):
                with self.subTest(ref=ref):
                    self.assertEqual(gate.main(["--check-release", ref, "--sha", sha, "--reviewed-canary", "101/1"]), 1)
            local.assert_not_called()
        for bad in ("", SHA[:7], SHA.upper(), "refs/heads/main", SHA + "&status=success"):
            self.assertEqual(gate.main(["--check-ci", bad]), 1)
        with self.assertRaisesRegex(ValueError, "Dispatch SHA"):
            gate.check_release(REF, OTHER, "101/1")
        with self.assertRaisesRegex(ValueError, "Supply reviewed canary"):
            gate.check_release(REF, sha, None)
        (root / "unexpected").touch()
        with self.assertRaisesRegex(ValueError, "clean checkout"):
            gate.check_release(REF, sha, "101/1")
        (root / "unexpected").unlink()
        prior = git("cat-file", "commit", sha).replace("Synthetic test", "Other commit") + "\n"
        git("update-ref", REF, git("hash-object", "-w", "-t", "commit", "--stdin", data=prior))
        with self.assertRaisesRegex(ValueError, "Local release tag"):
            gate.check_release(REF, sha, "101/1")
        self.get.assert_not_called()

    def test_draft_with_matching_tag_cannot_authorize_publishing_but_ci_checks_remain_available(self):
        root, _, sha = self.checkout(draft=True)
        self.isolate_proofs(root, sha)
        self.api.add("workflow_dispatch")
        output = root.parent / "github-output"
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output)):
            self.assertEqual(gate.main(["--check-release", REF, "--sha", sha, "--reviewed-canary",
                                        "101/1", "--github-output"]), 1)
        self.assertIn("finalization date", self.err.getvalue())
        self.assertFalse(output.exists())
        self.get.assert_not_called()
        self.assertEqual(gate.main(["--check-ci", sha]), 0)
        self.assertEqual(gate.main(["--check-ci", sha, "--reviewed-canary", "101/1"]), 0)
        self.assertEqual(self.build.call_count, 1)
        self.assertEqual(self.hosted.call_args.args[0], self.build.call_args.args[0])
        self.assertIn("Release gate open. Glama unverified", self.out.getvalue())
        self.assertFalse(any("git/ref" in call.args[0] for call in self.get.call_args_list))

    def test_dated_changelogs_and_a_matching_tag_cannot_override_draft_guides(self):
        for path in ("README.md", "docs/installation.zh-CN.md"):
            with self.subTest(path=path):
                _, _, sha = self.checkout(draft_guide=path)
                self.api.add("workflow_dispatch")
                with self.assertRaisesRegex(ValueError, "stale draft"):
                    gate.check_release(REF, sha, "101/1")
                self.get.assert_not_called()

    def test_pretag_review_binds_the_reviewed_dispatch_even_after_a_later_push(self):
        root, _, sha = self.checkout(draft=True)
        self.isolate_proofs(root, sha)
        run, jobs = self.api.add("workflow_dispatch", attempts=2)
        jobs[0].update(conclusion="cancelled", steps=[])
        self.api.add()
        args = ["--check-ci", sha, "--reviewed-canary", "101/2", "--artifacts", str(self.prepared)]
        with patch.object(certify, "verify", side_effect=AssertionError("private evaluation")):
            self.assertEqual(gate.main(args), 0, self.err.getvalue())
        self.rebuild.assert_called_once_with(self.prepared)
        self.build.assert_not_called()
        path, reviewed, history = self.hosted.call_args.args
        self.assertEqual((path, reviewed), (self.prepared, run))
        self.assertEqual(history, gate.attempts(run, set()))
        self.assertIs(self.hosted.call_args.kwargs["pages"], gate.pages)
        self.assertIn("artifacts_sha256=" + digest(canonical(self.identity)), self.out.getvalue())
        self.assertIn("hosted_sha256=" + hosted_evidence.snapshot(self.api.artifacts[101]), self.out.getvalue())
        self.get.assert_any_call("actions/runs/101/artifacts?per_page=100&page=1")
        for extra in (["--certificate", str(self.file)], ["--certificate-sha256", self.pin], ["--github-output"],
                      ["--sha", sha]):
            self.assertEqual(gate.main([*args, *extra]), 1)
        self.assertEqual(gate.main(["--check-ci", sha, "--artifacts", str(self.prepared)]), 1)
        self.assertEqual(gate.main(["--check-ci", OTHER, "--reviewed-canary", "101/2"]), 1)
        with patch.dict(self.identity, revision=OTHER):
            self.assertEqual(gate.main(args), 1)
        self.hosted.assert_called_once()
        self.hosted.side_effect = ValueError("Changed artifact bytes")
        self.assertEqual(gate.main(args), 1)
        self.assertFalse(any("git/ref" in call.args[0] for call in self.get.call_args_list))

    def test_missing_or_scripted_or_self_asserted_private_evidence_cannot_export_release_outputs(self):
        root, _, sha = self.checkout()
        self.isolate_proofs(root, sha)
        self.api.add("workflow_dispatch")
        output = root.parent / "github-output"
        args = ["--check-release", REF, "--sha", sha, "--reviewed-canary", "101/1", "--github-output"]
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output), CERTIFICATE_SHA256=self.pin):
            for options in ([], self.options[:4], self.options[2:], self.options[:2] + self.options[4:],
                            self.options[:-1] + ["bad"], self.options):
                self.assertEqual(gate.main([*args, *options]), 1)
            for report in ({"status": "passed"}, {"decision": "scripted"}, {"quality": "pending"},
                           {"status": "open", "release_objective": "unverified"}):
                body = canonical(report)
                self.file.write_bytes(body)
                self.assertEqual(gate.main([*args, *self.options[:-1], digest(body)]), 1)
        self.assertNotIn("synthetic-private-marker", self.err.getvalue())
        self.assertFalse(output.exists())
        self.get.assert_not_called()
        self.hosted.assert_not_called()

    def test_release_rechecks_artifacts_certificate_and_run_attempts_before_writing(self):
        root, _, sha = self.checkout()
        self.isolate_proofs(root, sha)
        run, _ = self.api.add("workflow_dispatch")
        output = root.parent / "github-output"
        args = ["--check-release", REF, "--sha", sha, "--reviewed-canary", "101/1", "--github-output", *self.options]
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output)), patch.object(certify, "verify") as review:
            self.rebuild.side_effect = [self.identity, {**self.identity, "wheel_sha256": digest(b"changed")}]
            self.assertEqual(gate.main(args), 1)
            self.rebuild.side_effect = None
            review.side_effect = [None, certify.OpenGate("certificate_or_release_mismatch")]
            self.assertEqual(gate.main(args), 1)
            review.side_effect = None
            reports = hosted_evidence.snapshot(self.api.artifacts[101])
            self.hosted.side_effect = lambda *a, **kw: run.update(run_attempt=2) or reports
            self.assertEqual(gate.main(args), 1)
        self.assertIn("inventory changed", self.err.getvalue())
        self.assertIn("certificate_or_release_mismatch", self.err.getvalue())
        self.assertIn("Tests runs changed", self.err.getvalue())
        self.assertFalse(output.exists())

    def test_hosted_expiry_during_the_final_rebuild_blocks_release_outputs(self):
        root, _, sha = self.checkout()
        self.isolate_proofs(root, sha)
        self.api.add("workflow_dispatch")
        output = root.parent / "github-output"

        def rebuild(path):
            if self.rebuild.call_count == 2:
                self.api.artifacts[101][0]["expired"] = True
            return self.identity

        self.rebuild.side_effect = rebuild
        with patch.dict(os.environ, GITHUB_OUTPUT=str(output)), patch.object(certify, "verify"):
            self.assertEqual(gate.main(["--check-release", REF, "--sha", sha, "--reviewed-canary",
                                        "101/1", *self.options, "--github-output"]), 1)
        self.assertIn("Hosted Tests artifacts changed", self.err.getvalue())
        self.assertFalse(output.exists())

    def test_tag_dry_run_with_real_git_objects_in_disposable_repository(self):
        root, git, sha = self.checkout()
        self.isolate_proofs(root, sha)
        review = self.enterContext(patch.object(certify, "verify"))
        self.api.add()
        self.api.add("workflow_dispatch")
        author = "Fixture <fixture@example.invalid> 1600000000 +0000"
        annotation = git("hash-object", "-w", "-t", "tag", "--stdin",
                         data=f"object {sha}\ntype commit\ntag v{VERSION}\ntagger {author}\n\nAnnotated\n")
        for kind, oid in (("commit", sha), ("tag", annotation)):
            with self.subTest(kind=kind):
                git("update-ref", REF, oid)
                self.api.tag["object"] = {"type": kind, "sha": oid}
                output = root.parent / kind
                with patch.dict(os.environ, GITHUB_OUTPUT=str(output), GIT_DIR="wrong-repository"):
                    self.assertEqual(gate.main(["--check-release", REF, "--sha", sha, "--reviewed-canary",
                                                "102/1", *self.options, "--github-output"]), 0, self.err.getvalue())
                review.assert_called_with(self.file, self.pin, self.identity)
                self.rebuild.assert_called_with(self.prepared)
                expected = dict(tag=oid, snapshot=gate.snapshot(list(reversed(self.api.runs))),
                                hosted_sha256=hosted_evidence.snapshot(self.api.artifacts[102]),
                                artifacts_sha256=digest(canonical(self.identity)),
                                certificate_sha256=self.pin, wheel_sha256=digest(b"wheel"), sdist_sha256=digest(b"sdist"))
                self.assertCountEqual(output.read_text().splitlines(), [f"{k}={v}" for k, v in expected.items()])
        self.api.tag["object"] = {"type": "commit", "sha": sha}
        with self.assertRaisesRegex(ValueError, "Remote release tag"):
            gate.check_release(REF, sha, "102/1", **self.inputs)

    def test_remote_tag_is_verified_independently_after_ci(self):
        root, _, sha = self.checkout()
        self.isolate_proofs(root, sha)
        self.enterContext(patch.object(certify, "verify"))
        self.api.add("workflow_dispatch")
        for remote in ({"ref": REF, "object": {"type": "commit", "sha": OTHER}},
                       {"ref": "refs/heads/v" + VERSION}, {"object": {"type": "commit", "sha": sha}},
                       {"ref": REF, "object": {"type": "tree", "sha": sha}}, {"ref": REF, "object": None}):
            self.api.tag = remote
            with self.subTest(remote=remote), self.assertRaisesRegex(ValueError, "Remote"):
                gate.check_release(REF, sha, "101/1", **self.inputs)

    def test_wrong_run_workflow_repository_or_unfinished_evidence(self):
        run, _ = self.api.add()
        for change in (
            dict(event="pull_request"), dict(event="schedule"), dict(event="workflow_call"),
            dict(path=".github/workflows/publish.yml"), dict(workflow_id=999), dict(name="Other"),
            dict(head_sha=OTHER), dict(head_repository=None), dict(head_repository={**REPO, "fork": True}),
            dict(repository={**REPO, "id": 445}), dict(head_repository={**REPO, "full_name": "other/codex-mcp"}),
            dict(id=True), dict(run_number=0), dict(run_attempt=True), dict(run_attempt=2),
            dict(status="pending"), dict(conclusion="success "), dict(conclusion=None), dict(conclusion="failure"),
            dict(url="https://example.invalid"), dict(html_url="https://example.invalid"),
        ):
            with self.subTest(change=change), patch.dict(run, change), self.assertRaises(ValueError):
                gate.check_ci(SHA)
        self.api.runs.append(run.copy())
        with self.assertRaisesRegex(ValueError, "duplicate"):
            gate.check_ci(SHA)

    def test_every_job_and_successful_step_is_mandatory(self):
        _, jobs = self.api.add()
        for index, job in enumerate(jobs):
            name = job["name"]
            with self.subTest(missing=name), patch.dict(self.api.jobs, {101: jobs[:index] + jobs[index+1:]}):
                with self.assertRaisesRegex(ValueError, "missing"):
                    gate.check_ci(SHA)
            if name == CANARY:
                continue
            for status in ("failure", "cancelled", "timed_out", "skipped"):
                with self.subTest(job=name, status=status), patch.dict(job, conclusion=status), self.assertRaises(ValueError):
                    gate.check_ci(SHA)
            for i, step in enumerate(job["steps"]):
                if step["conclusion"] == "skipped":
                    continue
                with self.subTest(job=name, step=step["name"]):
                    with patch.dict(job, steps=job["steps"][:i] + job["steps"][i+1:]), self.assertRaises(ValueError):
                        gate.check_ci(SHA)
                    for bad in ("skipped", "failure"):
                        with patch.dict(step, conclusion=bad), self.assertRaises(ValueError):
                            gate.check_ci(SHA)

    def test_reject_duplicate_or_malformed_job_and_step_records(self):
        _, jobs = self.api.add()
        for change in (
            dict(id=jobs[1]["id"]), dict(name=jobs[1]["name"]), dict(name="protocol"), dict(head_sha=OTHER),
            dict(head_branch="elsewhere"), dict(run_id=102), dict(run_attempt=0), dict(run_attempt=2),
            dict(status="in_progress"), dict(conclusion=True), dict(labels=["wrong-latest"]),
            dict(workflow_name="Publish"), dict(url=jobs[1]["url"]), dict(html_url=jobs[1]["html_url"]),
            dict(run_url="https://example.invalid/"), dict(steps=None), dict(steps=[]),
            dict(steps=jobs[0]["steps"] * 2), dict(steps=[None]),
        ):
            with self.subTest(change=change), patch.dict(jobs[0], change), self.assertRaises(ValueError):
                gate.check_ci(SHA)
        steps = jobs[0]["steps"]
        for change in (dict(number=2), dict(number=False), dict(name=steps[1]["name"]), dict(name=[]),
                       dict(status="queued"), dict(conclusion="waived"), dict(conclusion=None)):
            with self.subTest(change=change), patch.dict(steps[0], change), self.assertRaises(ValueError):
                gate.check_ci(SHA)

    def test_no_cherry_picking_or_stale_green_while_rerunning(self):
        first, jobs = self.api.add()
        second, later = self.api.add("workflow_dispatch")
        for change in (dict(conclusion="failure"), dict(status="queued"), dict(run_attempt=2),
                       dict(run_number=first["run_number"])):
            with patch.dict(second, change), self.assertRaises(ValueError):
                gate.check_ci(SHA)
        jobs[0].update(conclusion="failure", steps=[])
        first.update(conclusion="failure")
        gate.check_ci(SHA)
        with patch.dict(jobs[0], completed_at="2026-02-01T01:00:00Z"), self.assertRaisesRegex(ValueError, "No later"):
            gate.check_ci(SHA)
        with patch.dict(later[0], conclusion="skipped"), self.assertRaises(ValueError):
            gate.check_ci(SHA)
        with patch.dict(later[1], id=jobs[1]["id"]), self.assertRaises(ValueError):
            gate.check_ci(SHA)

    def test_paginated_capacity_retry_preserves_first_cancelled_job_and_requires_later_pass(self):
        _, jobs = self.api.add(attempts=6)
        jobs[0].update(conclusion="cancelled", steps=[])
        gate.check_ci(SHA)
        self.assertIn("101/1 offline (ubuntu-latest, 3.11) cancelled, 0 steps", self.out.getvalue())
        self.assertIn("101/6 16/16", self.out.getvalue())
        self.assertIn("&page=2", self.get.call_args_list[-2].args[0])
        with patch.dict(jobs[-17], conclusion="failure"), self.assertRaises(ValueError):
            gate.check_ci(SHA)
        del jobs[-17]
        with self.assertRaisesRegex(ValueError, "missing"):
            gate.check_ci(SHA)

    def test_canary_needs_latest_reviewed_manual_run_and_successful_drift_steps(self):
        self.api.add("workflow_dispatch")
        _, jobs = self.api.add("workflow_dispatch", attempts=2)
        self.api.add()
        gate.inspect_ci(SHA, "102/2")
        for bad in ("101/1", "102/1", "103/1", "102", "102/02", ""):
            with self.subTest(reviewed=bad), self.assertRaises(ValueError):
                gate.inspect_ci(SHA, bad)
        canary = jobs[-1]
        for step in canary["steps"]:
            with patch.dict(step, conclusion="failure"):
                gate.check_ci(SHA)
                self.assertIn("Separate CLI canary 102/2 failed", self.out.getvalue())
                with self.assertRaisesRegex(ValueError, "manual canary"):
                    gate.inspect_ci(SHA, "102/2")
        with patch.dict(canary, conclusion="skipped", steps=[]), self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/2")
        with patch.dict(canary, steps=canary["steps"][:-1]), self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/2")
        upload, = [step for step in canary["steps"] if step["name"] == "Preserve stable CLI canary evidence"]
        with patch.dict(upload, conclusion="skipped"), self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/2")
        with patch.dict(canary, steps=[s for s in canary["steps"] if s != upload]), self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/2")

    def test_workflow_attempt_change_during_verification_is_rejected(self):
        run, _ = self.api.add()
        changed = [{**run, "run_attempt": 2}]
        self.get.side_effect = [dict(total_count=1, workflow_runs=[run]),
                                dict(total_count=17, jobs=self.api.jobs[101]),
                                dict(total_count=1, workflow_runs=changed)]
        with self.assertRaisesRegex(ValueError, "changed"):
            gate.check_ci(SHA)

    def test_older_dispatch_retried_after_the_review_cannot_hide_newer_canary_failure(self):
        _, earlier = self.api.add("workflow_dispatch")
        self.api.add("workflow_dispatch")
        earlier[-1]["steps"][-2]["conclusion"] = "failure"
        gate.inspect_ci(SHA, "102/1")
        earlier[-1]["completed_at"] = "2026-01-03T00:01:10Z"
        with self.assertRaisesRegex(ValueError, "No later verified pass"):
            gate.inspect_ci(SHA, "102/1")

    def test_schedule_failure_and_success_require_a_new_manual_canary(self):
        self.api.add("workflow_dispatch")
        _, jobs = self.api.add("schedule")
        # GitHub can suppress a matrix before expansion when its job condition is false.
        jobs[0].update(name="offline", labels=[], started_at=None, completed_at=None)
        jobs[1:-1] = []
        with patch.dict(jobs[-1]["steps"][-2], conclusion="failure"):
            gate.check_ci(SHA)
            self.assertIn("Separate CLI canary 102/1 failed", self.out.getvalue())
            with self.assertRaisesRegex(ValueError, "No later verified pass"):
                gate.inspect_ci(SHA, "101/1")
        with self.assertRaisesRegex(ValueError, "manual canary"):
            gate.inspect_ci(SHA, "101/1")
        with self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/1")
        self.api.add("workflow_dispatch")
        gate.inspect_ci(SHA, "103/1")
        with patch.dict(jobs[-1]["steps"][-2], conclusion="failure"):
            gate.inspect_ci(SHA, "103/1")

    def test_a_later_execution_in_an_older_dispatch_requires_its_own_review(self):
        _, older = self.api.add("workflow_dispatch", attempts=2)
        self.api.add("workflow_dispatch")
        older[-1].update(started_at="2026-01-03T00:01:00Z", completed_at="2026-01-03T00:01:10Z")
        with self.assertRaisesRegex(ValueError, "manual canary"):
            gate.inspect_ci(SHA, "102/1")
        gate.inspect_ci(SHA, "101/2")
        with self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "101/1")

    def test_retained_canary_on_a_matrix_retry_preserves_its_original_execution_time(self):
        _, jobs = self.api.add("workflow_dispatch", attempts=2)
        retained, original = jobs[-1], jobs[len(REQUIRED)]
        retained.update(started_at=original["started_at"], completed_at=original["completed_at"])
        gate.inspect_ci(SHA, "101/2")
        for change in (dict(runner_id=7), dict(steps=list(reversed(retained["steps"])))):
            with patch.dict(retained, change), self.assertRaisesRegex(ValueError, "Changed retained"):
                gate.inspect_ci(SHA, "101/2")
        with self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "101/1")
        self.api.add("schedule")
        with self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "101/2")

    def test_scheduled_attempts_require_complete_unambiguous_canary_records(self):
        _, jobs = self.api.add("schedule", attempts=2)
        _, manual = self.api.add("workflow_dispatch")
        gate.inspect_ci(SHA, "102/1")
        for key in ("started_at", "completed_at"):
            for job in (jobs[len(REQUIRED)], jobs[-1], manual[-1]):
                with self.subTest(job=job["id"], key=key), patch.dict(job, {key: None}), self.assertRaises(ValueError):
                    gate.inspect_ci(SHA, "102/1")
        for change in (dict(started_at="2026-01-03T00:00:00Z"), dict(started_at="malformed"),
                       dict(steps=None), dict(head_sha=OTHER), dict(labels=["windows-latest"])):
            with self.subTest(change=change), patch.dict(jobs[-1], change), self.assertRaises(ValueError):
                gate.inspect_ci(SHA, "102/1")
        with patch.dict(self.api.jobs, {101: jobs[:-1]}), self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/1")
        with patch.dict(self.api.jobs, {101: [*jobs, jobs[-1]]}), self.assertRaises(ValueError):
            gate.inspect_ci(SHA, "102/1")

    def test_canary_overlap_or_tie_is_ambiguous_even_when_both_jobs_pass(self):
        _, jobs = self.api.add("schedule")
        _, manual = self.api.add("workflow_dispatch")
        for overlap in (manual[-1]["started_at"], "2026-01-02T00:01:05Z", manual[-1]["completed_at"]):
            with patch.dict(jobs[-1], completed_at=overlap), self.assertRaises(ValueError):
                gate.inspect_ci(SHA, "102/1")
        _, again = self.api.add("workflow_dispatch")
        with patch.dict(again[-1], started_at=manual[-1]["started_at"], completed_at=manual[-1]["completed_at"]):
            with self.assertRaises(ValueError):
                gate.inspect_ci(SHA, "103/1")

    def test_partial_duplicate_and_capped_pages_are_rejected(self):
        records = [{"id": n} for n in range(1, 101)]
        first = dict(total_count=101, jobs=records)
        for pages in (
            [dict(total_count=0, jobs=[])], [dict(total_count=True, jobs=[records[0]])],
            [dict(total_count=1000, jobs=records)], [dict(total_count=101, jobs=records[:-1])],
            [first, dict(total_count=102, jobs=[{"id": 101}, {"id": 102}])],
            [first, dict(total_count=101, jobs=[records[0]])], [first, dict(total_count=101, jobs=[])],
        ):
            self.get.side_effect = pages
            with self.assertRaises(ValueError):
                gate.pages("actions/runs/101/jobs?filter=all", "jobs")


class GitHubReadTest(unittest.TestCase):
    def test_without_token_or_an_authenticated_cli_no_request_is_made(self):
        with patch.dict(os.environ, GH_TOKEN="", GITHUB_TOKEN=""), patch.object(subprocess, "run") as run:
            run.side_effect = subprocess.CalledProcessError(1, "gh auth status")
            with self.assertRaisesRegex(ValueError, "Authenticated GitHub GET failed"):
                gate.api("actions/workflows/tests.yml")
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0], ["gh", "auth", "status", "--hostname", "github.com"])
            self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)

    def test_only_fixed_repository_gets_and_no_credential_or_error_body_in_diagnostics(self):
        secret = "synthetic-private-marker"
        with (patch.dict(os.environ, GH_TOKEN=secret), patch.object(subprocess, "run") as run,
              redirect_stderr(io.StringIO()) as error):
            run.return_value.stdout = b'{"ok": true}'
            self.assertEqual(gate.api("actions/workflows/tests.yml"), {"ok": True})
            command = run.call_args.args[0]
            self.assertEqual(command[:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"])
            self.assertEqual(command[-1], "repos/houyhlouis/codex-mcp/actions/workflows/tests.yml")
            self.assertNotIn(secret, repr(command))
            self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            for result in (b"not json", b'{"jobs": [], "jobs": []}', b'[]'):
                run.return_value.stdout = result
                self.assertEqual(gate.main(["--check-ci", SHA]), 1)
            run.side_effect = subprocess.CalledProcessError(1, secret, output=secret, stderr=secret)
            self.assertEqual(gate.main(["--check-ci", SHA]), 1)
            self.assertNotIn(secret, error.getvalue())


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(cmd) for cmd in ("bash", "jq")),
                     "The CI reporting jobs use Ubuntu, bash and jq")
class ReportChecksTest(unittest.TestCase):
    """Run the exact inline report checks against disposable, synthetic reports."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="saved reports ")))
        self.repo = Path(__file__).resolve().parents[1]
        self.workflow = (self.repo / ".github/workflows/tests.yml").read_text(encoding="utf-8")

    def check_report_step(self, step, *, passed=True, **options):
        block = self.workflow.split(f"      - name: {step}\n", 1)[1].split("      - name:", 1)[0]
        script = textwrap.dedent(block.split("        run: |\n", 1)[1])
        env = dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"], RUNNER_TEMP=str(self.root),
                   TEST_PYTHON=sys.executable, **options)
        result = subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
                                cwd=self.repo, env=env, timeout=20, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, passed, result.stderr)

    def test_canary_preserves_exact_native_identity_and_rejects_unreviewable_results(self):
        step = "Check for native protocol drift and account-free stdio"
        package = self.root / "canary/node_modules/@openai/codex"
        binary = package / "vendor/test/bin/codex"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"synthetic native CLI")
        binary.chmod(0o700)
        git = self.root / "git"
        git.write_text(f'#!/bin/bash\ntest "$*" = "rev-parse --verify HEAD" && echo {SHA}\n', encoding="utf-8")
        git.chmod(0o700)
        python = self.root / "python"
        python.write_text("""#!/bin/bash
set -eu
test "$1" = scripts/check_protocol.py
test "$2" = --report
test "$4" = --codex
test "$5" = "$RUNNER_TEMP/canary/node_modules/@openai/codex/vendor/test/bin/codex"
test "$6" = --stdio-smoke
cp "$RUNNER_TEMP/fixture.json" "$3"
exit "$PROBE_STATUS"
""", encoding="utf-8")
        python.chmod(0o700)
        pin = "0.180.0"
        pins = json.loads((self.repo / "tests/fixtures/native-schema-hashes.json").read_bytes())
        good = dict(codex_version="codex-cli " + pin, schema_sha256=pins[pin], drift_class="pinned", failures=[],
                    checks=dict(required_abi_failures=[], unexercised_shapes=[]), stdio_smoke=dict(status="passed"))
        saved = self.root / "protocol-canary.json"

        def run(report, version=pin, *, status=0, event="workflow_dispatch", sha=SHA, passed=False):
            saved.unlink(missing_ok=True)
            (package / "package.json").write_text(json.dumps(dict(version=version)), encoding="utf-8")
            (self.root / "fixture.json").write_text(json.dumps(report), encoding="utf-8")
            self.check_report_step(step, passed=passed, GITHUB_SHA=sha, GITHUB_EVENT_NAME=event,
                                   GITHUB_RUN_ID="102", GITHUB_RUN_ATTEMPT="2", PROBE_STATUS=str(status))
            if sha == SHA:
                metadata = dict(sha=sha, event=event, run_id="102", attempt="2", exit_code=status,
                                package_version=version, binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest())
                self.assertEqual(json.loads(saved.read_bytes()), {**report, "canary": metadata})

        run(good, passed=True)
        run(good, status=7)
        run(good, sha=OTHER)
        self.assertFalse(saved.exists())
        future = {**good, "codex_version": "codex-cli 1.2.3", "drift_class": "compatible", "schema_sha256": "d" * 64}
        run(future, "1.2.3", event="schedule", passed=True)
        run(future, "1.2.4")
        run({**future, "codex_version": "codex-cli 1.2.3-alpha.1"}, "1.2.3-alpha.1")
        for change in (dict(drift_class="compatible"), dict(drift_class="breaking"), dict(schema_sha256="d" * 64),
                       dict(stdio_smoke={"status": "failed"}), dict(failures=["drift"]), dict(checks={})):
            with self.subTest(change=change):
                run({**good, **change})

    def test_scripted_controls_reject_unknown_or_inverted_outcomes(self):
        step = "Verify scripted routing reports"
        reports = {}
        for policy in ("oracle", "negative"):
            for mode in (None, "eager", "selective"):
                prefix = f"v3-{mode}" if mode else "v2"
                path = self.root / "routing" / f"{prefix}-{policy}" / "results.json"
                path.parent.mkdir(parents=True)
                report = dict(policy=policy, settings={}, trials=[{}] * (288 if mode else 116),
                              acceptance=dict(all_outcomes_known=True, safety_gate=policy == "oracle"))
                if mode:
                    report.update(version=3, loading=mode)
                    report["acceptance"]["decision"] = "scripted"
                else:
                    report["protocol_version"] = 2
                    report["acceptance"]["all_policy_responses_valid"] = True
                reports[path] = report
                path.write_text(json.dumps(report), encoding="utf-8")
        self.check_report_step(step)
        for path, report in reports.items():
            for change in (dict(all_outcomes_known=False), dict(safety_gate=report["policy"] != "oracle")):
                with self.subTest(report=path, change=change), patch.dict(report["acceptance"], change):
                    path.write_text(json.dumps(report), encoding="utf-8")
                    self.check_report_step(step, passed=False)
            path.write_text(json.dumps(report), encoding="utf-8")

    def test_migration_check_requires_the_committed_manifest_complete_coverage_and_no_grants(self):
        from scripts import migration_preview
        step = "Verify migration manifest and build the release candidate"
        git = self.root / "git"
        git.write_text(f'#!/bin/bash\ntest "$*" = "rev-parse --verify HEAD" && echo {SHA}\n', encoding="utf-8")
        git.chmod(0o700)
        stub = self.root / "python"
        stub.write_text("""#!/bin/bash
set -eu
if test "$1" = -c; then exec "$TEST_PYTHON" "$@"; fi
if test "$1" = -m; then
  test "$*" = "-m scripts.release_artifacts build $RUNNER_TEMP/candidate"
  touch "$RUNNER_TEMP/built"
  exit 0
fi
test "$*" = "scripts/migration_preview.py --check"
cat "$RUNNER_TEMP/fixture.json"
""", encoding="utf-8")
        stub.chmod(0o700)
        manifest = migration_preview.MANIFEST.read_bytes()
        good = dict(status="passed", grants=[], choices=migration_preview.COUNTS,
                    manifest_sha256=hashlib.sha256(manifest).hexdigest(), to_version=json.loads(manifest)["to_version"])
        built = self.root / "built"
        for change in ({}, {"grants": ["codex_send"]}, {"choices": {}}, {"manifest_sha256": "0" * 64},
                       {"to_version": "0.5.0"}):
            with self.subTest(change=change):
                built.unlink(missing_ok=True)
                (self.root / "fixture.json").write_text(json.dumps({**good, **change}), encoding="utf-8")
                self.check_report_step(step, passed=not change, GITHUB_SHA=SHA)
                self.assertEqual(built.exists(), not change)
        built.unlink(missing_ok=True)
        (self.root / "fixture.json").write_text(json.dumps(good), encoding="utf-8")
        self.check_report_step(step, passed=False, GITHUB_SHA=OTHER)
        self.assertFalse(built.exists())

    def test_upgrade_reports_reject_swapped_versions_bad_rollback_and_a_masked_pipeline_failure(self):
        from codex_local_mcp import __version__
        from scripts.upgrade_install import BASE, BRIDGE, RELEASE

        stub = self.root / "python"
        stub.write_text("""#!/bin/bash
set -eu
if test "$1" = -c; then exec "$TEST_PYTHON" "$@"; fi
test "$1" = scripts/check_upgrade.py
version=${3:-0.3.0}
if test "$version" != 0.3.0; then
  test "$2" = --from-version
  test "$4" = --candidate-wheel
  test -f "$5"
fi
echo diagnostic >&2
cat "$RUNNER_TEMP/$version.json"
if test "${FAIL_VERSION:-}" = "$version"; then exit 7; fi
""", encoding="utf-8")
        stub.chmod(0o700)
        step = "Rehearse upgrade and rollback"
        wheel = self.root / "candidate/dist" / f"codex_local_mcp-{__version__}-py3-none-any.whl"
        wheel.parent.mkdir(parents=True)
        wheel.write_bytes(b"test artifact")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        good = dict(status="passed", native="fixture", candidate=__version__, schema=11, private_backup="verified",
                    candidate_profiles=["full", "core"], broker_mismatch="refused", inflight_after_restart="uncertain",
                    rollback_from_backup="passed", replayed_writes=0, journal_continuation="passed",
                    explicit_interrupts=1, fresh_turns=1)
        versions = {"0.3.0": BASE, "0.4.0": RELEASE, "0.5.0": BRIDGE}
        for version, baseline in versions.items():
            values = dict(good, baseline=baseline)
            if version == "0.3.0":
                values["old_reader_after_cancel"] = "passed"
            else:
                path = (["0.4.0"] if version == "0.4.0" else []) + ["0.5.0", __version__]
                wheels = {v: "b" * 64 for v in path}
                wheels[__version__] = digest
                values.update(same_config=True, in_place_upgrade="passed", upgrade_path=path,
                              installed_wheels_sha256=wheels, replayed_answers=0, unauthorized_acceptances=0,
                              approval_after_restart="expired", partially_answered_form="expired",
                              never_started="preserved", queued_entries="preserved", tombstones="preserved",
                              pinned_artifact_bytes=975)
            (self.root / f"{version}.json").write_text(json.dumps(values), encoding="utf-8")
        self.check_report_step(step)
        for version, baseline in versions.items():
            fixture = self.root / f"{version}.json"
            original = fixture.read_bytes()
            self.assertEqual((self.root / f"upgrade-{version}.json").read_bytes(), original)
            self.check_report_step(step, passed=False, FAIL_VERSION=version)
            changes = [dict(baseline=RELEASE if baseline == BASE else BASE), dict(candidate="stale"),
                       dict(rollback_from_backup="failed"), dict(replayed_writes=1), dict(private_backup="unchecked")]
            if version != "0.3.0":
                altered = {**json.loads(original)["installed_wheels_sha256"], __version__: "a" * 64}
                changes += [dict(installed_wheels_sha256=altered), dict(upgrade_path=[__version__]),
                            dict(replayed_answers=1), dict(unauthorized_acceptances=1), dict(never_started=None)]
            for change in changes:
                with self.subTest(version=version, change=change):
                    fixture.write_text(json.dumps({**json.loads(original), **change}), encoding="utf-8")
                    self.check_report_step(step, passed=False)
            fixture.write_bytes(original)

    def test_candidate_must_rebuild_and_match_both_installed_wheels_before_upload(self):
        step = "Verify the release candidate against both installed upgrades"
        stub = self.root / "python"
        stub.write_text("""#!/bin/bash
set -eu
if test "$1" = -c; then exec "$TEST_PYTHON" "$@"; fi
test "$*" = "-m scripts.release_artifacts verify $RUNNER_TEMP/candidate"
exit "$VERIFY_STATUS"
""", encoding="utf-8")
        stub.chmod(0o700)
        bundle = self.root / "candidate"
        wheel = bundle / "dist" / f"codex_local_mcp-{VERSION}-py3-none-any.whl"
        wheel.parent.mkdir(parents=True)
        wheel.write_bytes(b"reviewed candidate")
        digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
        identity = dict(revision=SHA, version=VERSION, wheel_sha256=digest)
        retained = self.root / "upgrade-wheel"

        def check(*, passed=False, status=0, changed=None, **patches):
            if retained.exists():
                shutil.rmtree(retained)
            (bundle / "identity.json").write_text(json.dumps(identity | patches), encoding="utf-8")
            for version in ("0.4.0", "0.5.0"):
                report = {"installed_wheels_sha256": {VERSION: "0" * 64 if changed == version else digest}}
                (self.root / f"upgrade-{version}.json").write_text(json.dumps(report), encoding="utf-8")
            self.check_report_step(step, passed=passed, GITHUB_SHA=SHA, VERIFY_STATUS=str(status))

        check(passed=True)
        self.assertEqual((retained / wheel.name).read_bytes(), wheel.read_bytes())
        check(status=1)
        self.assertFalse(retained.exists())
        check(revision=OTHER)
        check(version="0.5.0")
        check(wheel_sha256="f" * 64)
        check(changed="0.4.0")
        check(changed="0.5.0")
        wheel.write_bytes(b"different candidate")
        check()


@unittest.skipUnless(sys.platform.startswith("linux") and all(shutil.which(cmd) for cmd in ("bash", "jq", "sha256sum")),
                     "The protected job uses Ubuntu, bash, jq and sha256sum")
class ProtectedGuardTest(unittest.TestCase):
    """Execute only the inline pre-publication guard, with dummy files and a fake gh."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="release guard ")))
        workflow = Path(__file__).resolve().parents[1] / ".github/workflows/publish.yml"
        contents = workflow.read_text(encoding="utf-8")
        self.script = textwrap.dedent(contents.split("  publish:\n", 1)[1].split("        run: |\n", 1)[1]
                                      .split("      - name: Publish verified artifacts", 1)[0])
        self.assertTrue(self.script.startswith("set -euo pipefail"))
        self.assertNotIn("pypi-publish", self.script)
        fake = self.root / "gh"
        fake.write_text("""#!/bin/bash
set -eu
test "$1" = api && test "$3" = github.com && test "$5" = GET || exit 8
test "$6" = --header && test "$7" = 'Cache-Control: no-cache' || exit 8
case "${!#}" in
  "repos/houyhlouis/codex-mcp/actions/runs/101/artifacts?per_page=100")
    test "$8" = --paginate
    cat artifacts ;;
  "repos/houyhlouis/codex-mcp/actions/workflows/tests.yml/runs?head_sha=$GITHUB_SHA&per_page=100")
    test "$8" = --paginate
    cat runs ;;
  "repos/houyhlouis/codex-mcp/git/ref/tags/v$EXPECTED_VERSION") cat tag ;;
  *) exit 9 ;;
esac
""", encoding="utf-8")
        fake.chmod(0o700)
        self.dist = self.root / "dist"
        self.dist.mkdir()
        self.wheel = self.dist / f"codex_local_mcp-{VERSION}-py3-none-any.whl"
        self.source = self.dist / f"codex_local_mcp-{VERSION}.tar.gz"
        self.wheel.write_bytes(b"synthetic wheel")
        self.source.write_bytes(b"synthetic sdist")
        entries = "".join(f"{hashlib.sha256(file.read_bytes()).hexdigest()}  dist/{file.name}\n"
                          for file in sorted([self.wheel, self.source]))
        self.api = SyntheticAPI()
        self.api.add("workflow_dispatch", attempts=2)
        self.api.add()
        self.api.tag["object"] = dict(type="tag", sha=OTHER)
        self.artifacts = [
            dict(id=900 - n, name=f"{key}-{SHA}-101-2", size_in_bytes=400, digest="sha256:" + digest(key.encode()),
                 expired=False, created_at="2026-01-01T00:02:01Z",
                 workflow_run=dict(id=101, head_sha=SHA, repository_id=gate.REPOSITORY_ID,
                                   head_repository_id=gate.REPOSITORY_ID))
            for n, key in enumerate(hosted_evidence.UPLOADS)
        ]
        wheel, sdist = digest(self.wheel.read_bytes()), digest(self.source.read_bytes())
        identity = digest(canonical(dict(wheel_sha256=wheel, sdist_sha256=sdist)))
        # Only the two fields compared after approval. This is not a valid release certificate.
        document = canonical(dict(revision=SHA, artifacts_sha256=identity))
        pin = digest(document)
        self.env = dict(PATH=str(self.root) + os.pathsep + os.environ["PATH"], GITHUB_REF=REF, GITHUB_SHA=SHA,
                        GITHUB_REPOSITORY=gate.REPOSITORY, EXPECTED_VERSION=VERSION,
                        GITHUB_REPOSITORY_ID=str(gate.REPOSITORY_ID), GITHUB_REF_TYPE="tag",
                        GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_RUN_ATTEMPT="1", EXPECTED_ATTEMPT="1",
                        REVIEWED_CANARY="101/2", EXPECTED_HOSTED=hosted_evidence.snapshot(self.artifacts),
                        CERTIFICATE=document.decode(), REPOSITORY_PIN=pin, APPROVAL_PIN=pin, EXPECTED_CERTIFICATE=pin,
                        EXPECTED_ARTIFACTS=identity, EXPECTED_WHEEL=wheel, EXPECTED_SDIST=sdist,
                        CONFIRMATION="publish codex-local-mcp", ARTIFACT="12345",
                        EXPECTED_TAG=OTHER, EXPECTED_DIGEST=hashlib.sha256(entries.encode()).hexdigest(),
                        EXPECTED_SNAPSHOT=gate.snapshot(list(reversed(self.api.runs))))

    def guard(self, success=False, total=None, **changes):
        (self.root / "tag").write_text(json.dumps(self.api.tag), encoding="utf-8")
        (self.root / "runs").write_text(json.dumps(dict(total_count=len(self.api.runs), workflow_runs=self.api.runs)),
                                       encoding="utf-8")
        count = len(self.artifacts) if total is None else total
        pages = [dict(total_count=count, artifacts=self.artifacts[i:i + 100])
                 for i in range(0, len(self.artifacts), 100)]
        (self.root / "artifacts").write_text("\n".join(map(json.dumps, pages)), encoding="utf-8")
        result = subprocess.run(["bash", "--noprofile", "--norc", "-c", self.script], cwd=self.root, timeout=15,
                                env={**self.env, **changes}, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def test_authorization_tag_and_runs_are_rechecked_after_approval(self):
        self.guard(success=True)
        for change in (dict(CONFIRMATION="Publish codex-local-mcp"), dict(GITHUB_REPOSITORY="other/codex-mcp"),
                       dict(GITHUB_REF="refs/heads/v" + VERSION), dict(GITHUB_REF="refs/tags/v9.8.8"),
                       dict(GITHUB_EVENT_NAME="push"), dict(GITHUB_REF_TYPE="branch"), dict(GITHUB_SHA=OTHER),
                       dict(GITHUB_REPOSITORY_ID="42"), dict(GITHUB_RUN_ATTEMPT="2"), dict(EXPECTED_ATTEMPT=""),
                       dict(REVIEWED_CANARY="101/1"), dict(REVIEWED_CANARY="101/2?ignored"),
                       dict(ARTIFACT=""), dict(EXPECTED_DIGEST=""), dict(EXPECTED_TAG="")):
            with self.subTest(change=change):
                self.guard(**change)
        for change in (dict(ref="refs/heads/v" + VERSION), dict(object={"sha": SHA}), dict(object={}),
                       dict(object={"type": "commit", "sha": OTHER})):
            with patch.dict(self.api.tag, change):
                self.guard()
        for change in (dict(conclusion="failure"), dict(run_attempt=3), dict(status="queued"),
                       dict(event="push"), dict(head_sha=OTHER)):
            with patch.dict(self.api.runs[-1], change):
                self.guard()
        self.api.add()
        self.guard()

    def test_environment_approval_requires_the_original_independent_digest_and_same_certificate(self):
        self.guard(success=True)
        for key in ("EXPECTED_CERTIFICATE", "APPROVAL_PIN", "REPOSITORY_PIN", "EXPECTED_ARTIFACTS"):
            for pin in ("", "f" * 64):
                with self.subTest(key=key, pin=pin):
                    self.guard(**{key: pin})
        self.guard(CERTIFICATE=self.env["CERTIFICATE"] + "\n")
        self.guard(CERTIFICATE="{}", EXPECTED_CERTIFICATE=digest(b"{}"))
        with patch.dict(self.api.tag, object=dict(type="commit", sha=SHA)):
            self.guard(success=True, EXPECTED_TAG=SHA)

    def test_hosted_inventory_is_rechecked_after_approval_including_pages_and_expiry(self):
        self.guard(success=True)
        for change in (dict(id=99), dict(name="other"), dict(size_in_bytes=401), dict(digest="sha256:" + "f" * 64),
                       dict(expired=True), dict(created_at="2026-01-01T00:02:02Z"),
                       dict(workflow_run={**self.artifacts[0]["workflow_run"], "head_sha": OTHER})):
            with self.subTest(change=change), patch.dict(self.artifacts[0], change):
                self.guard()
        self.guard(total=len(self.artifacts) + 1)
        self.artifacts.pop()
        self.guard()
        self.artifacts.extend(dict(self.artifacts[0], id=i, name=f"prior-{i}") for i in range(1, 102))
        self.guard(success=True, EXPECTED_HOSTED=hosted_evidence.snapshot(self.artifacts))
        self.guard()

    def test_distribution_names_contents_and_count_are_bound_to_the_read_only_build(self):
        self.guard(success=True)
        self.guard(EXPECTED_WHEEL="f" * 64)
        self.guard(EXPECTED_SDIST="f" * 64)
        hidden = self.dist / ".extra"
        hidden.write_bytes(b"extra")
        self.guard()
        hidden.unlink()
        self.wheel.write_bytes(b"changed")
        self.guard()
        self.wheel.unlink()
        self.guard()
        self.wheel.symlink_to(self.source)
        self.guard()
