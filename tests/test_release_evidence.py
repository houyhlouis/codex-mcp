"""Synthetic release records only. No checkout, tag or CI changes."""

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

from scripts import release_evidence as evidence

SHA = "a" * 40
OTHER = "b" * 40
VERSION = "9.8.7"
TAG = "refs/tags/v" + VERSION


def records(*, ci=False):
    data = evidence.template(SHA, VERSION)
    for name, row in data["gates"].items():
        if not row["reference"]:
            row["reference"] = f"checklist.md#{name}"
    if ci:
        for number, name in enumerate([*evidence.CI, "latest"], 1):
            link = f"https://github.com/houyhlouis/codex-mcp/actions/runs/111/job/{number}"
            data["gates"][name].update(status="passed", reference=link)
        for name in ("offline", "packaging", "sdk", "pinned", "upgrade"):
            data["gates"][name]["status"] = "passed"
        for name, char in (("artifacts", "a"), ("performance", "b"), ("quality", "c"), ("routing", "c")):
            data["gates"][name].update(status="passed", reference="sha256:" + char * 64)
        data["gates"]["live"]["status"] = "skipped"
    return data


class ReleaseEvidenceTest(unittest.TestCase):
    def test_candidate_distinguishes_local_checks_missing_ci_live_and_official_scan(self):
        data = records()
        data["gates"]["offline"].update(status="passed", reference="offline.log | run 1")
        data["gates"]["live"].update(status="skipped", reference="decisions.md#no-live-account")
        data["gates"]["upgrade"].update(status="waived", reference="decisions.md#upgrade-waiver")
        with patch.object(evidence, "git") as git:
            table = evidence.report(data, SHA, VERSION)
            git.assert_not_called()
        self.assertIn("Local candidate (no tag checked)", table)
        self.assertIn(SHA, table)
        self.assertIn(VERSION, table)
        self.assertEqual(table.count("CI offline /"), 6)
        self.assertEqual(table.count("CI pinned protocol and contracts /"), 6)
        self.assertIn("CI pinned protocol and contracts / windows / Codex 0.180.0 | pending", table)
        self.assertEqual(table.count("CI Windows wire stress /"), 2)
        self.assertIn("CI routing controls | pending", table)
        self.assertIn("CI upgrade and rollback | pending", table)
        self.assertIn(r"Local offline tests | passed | `offline.log \| run 1`", table)
        self.assertIn("Live account tests | skipped", table)
        self.assertIn("Official Glama inspection | pending", table)
        self.assertIn("Controlled pilot and held-out routing (certificate) | pending", table)
        self.assertIn("Glama is unverified. @houyhlouis checks at publication", table)
        self.assertIn("after 24, 48 and 72 hours, then weekly", table)
        self.assertIn("within two business days", table)
        self.assertIn("explicitly waived | `decisions.md#upgrade-waiver`", table)
        for name in ("latest", "sdk", "packaging", "pinned"):
            self.assertIn("checklist.md#" + name, table)

    def test_tag_dry_run_peels_exact_ref_and_checks_ci_without_claiming_release_readiness(self):
        with patch.object(evidence, "git", side_effect=[OTHER, SHA]) as git:
            table = evidence.report(records(ci=True), SHA, VERSION, TAG)
        self.assertEqual(git.call_args_list, [call("show-ref", "--verify", "--hash", TAG),
                                             call("rev-parse", "--verify", OTHER + "^{commit}")])
        self.assertIn(TAG, table)
        self.assertEqual(table.count("| passed |"), len(evidence.GATES) - 2)
        self.assertIn("unverified", table)
        self.assertIn("does not establish release readiness", table)

    def test_branch_dispatch_wrong_version_and_bare_tag_are_not_tag_refs(self):
        for ref in ("refs/heads/v" + VERSION, "refs/tags/v0.0.1", "v" + VERSION, ""):
            with self.subTest(ref=ref), patch.object(evidence, "git") as git:
                with self.assertRaisesRegex(ValueError, "Expected release ref"):
                    evidence.report(records(ci=True), SHA, VERSION, ref)
                git.assert_not_called()

    def test_wrong_tag_commit_and_stale_package_or_tested_commit_are_rejected(self):
        data = records(ci=True)
        with patch.object(evidence, "git", return_value=OTHER), self.assertRaisesRegex(ValueError, "Local tag"):
            evidence.report(data, SHA, VERSION, TAG)
        for field, value in (("version", "0.0.1"), ("sha", OTHER), ("sha", SHA[:7])):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "full HEAD SHA"):
                evidence.report({**data, field: value}, SHA, VERSION)

    def test_every_required_gate_must_pass_at_the_tested_commit_for_tag_check(self):
        for name in evidence.GATES.keys() - {"live", "glama"}:
            for change in (None, {"sha": OTHER}, {"status": "skipped"}, {"status": "waived"}, {"status": "pending"}):
                with self.subTest(gate=name, change=change), patch.object(evidence, "git", return_value=SHA):
                    data = records(ci=True)
                    if change:
                        data["gates"][name].update(change)
                    else:
                        del data["gates"][name]
                    with self.assertRaises(ValueError):
                        evidence.report(data, SHA, VERSION, TAG)

    def test_live_skip_needs_a_reference_and_glama_never_inherits_a_pass(self):
        with patch.object(evidence, "git", return_value=SHA):
            for change in ({"status": "pending"}, {"status": "waived"}, {"reference": ""}):
                with self.subTest(change=change), self.assertRaises(ValueError):
                    data = records(ci=True)
                    data["gates"]["live"].update(change)
                    evidence.report(data, SHA, VERSION, TAG)
            for tag in (None, TAG):
                for change in ({"status": "passed"}, {"status": "skipped"}, {"status": "waived"},
                               {"reference": "achieved 3.8"}):
                    with self.subTest(change=change, tag=tag), self.assertRaises(ValueError):
                        data = records(ci=True)
                        data["gates"]["glama"].update(change)
                        evidence.report(data, SHA, VERSION, tag)
                for change in ({"owner": ""}, {"check_hours_after_publication": [24, 48, 72]}, {"then": "later"},
                               {"review_within_business_days": 3}, {"status": "achieved"}, {"score": 4}):
                    with self.subTest(change=change, tag=tag), self.assertRaises(ValueError):
                        data = records(ci=True)
                        data["glama_follow_up"].update(change)
                        evidence.report(data, SHA, VERSION, tag)

    def test_digest_rows_require_matching_certificate_and_separate_artifacts_and_measurements(self):
        for name in ("artifacts", "performance", "quality", "routing"):
            for ref in ("scripted.json", "sha256:inconclusive", "sha256:" + "A" * 64,
                        "sha256:" + ("c" if name == "artifacts" else "a") * 64):
                with self.subTest(name=name, ref=ref), self.assertRaises(ValueError):
                    data = records(ci=True)
                    data["gates"][name]["reference"] = ref
                    evidence.report(data, SHA, VERSION)

    def test_a_passed_ci_gate_needs_its_own_job_link(self):
        data = records(ci=True)
        duplicate = data["gates"]["ci-ubuntu-3.11"]["reference"]
        for gate in ("ci-protocol-ubuntu-0.167.0", "ci-windows-wire-3.11", "ci-routing", "ci-upgrade", "latest"):
            for ref in (TAG, "local.log", duplicate, duplicate.replace("codex-mcp", "other"),
                        duplicate.replace("runs/111", "runs/222")):
                with self.subTest(gate=gate, ref=ref), self.assertRaisesRegex(ValueError, "distinct GitHub Actions job"):
                    data = records(ci=True)
                    data["gates"][gate].update(status="passed", reference=ref)
                    evidence.report(data, SHA, VERSION)

    def test_status_references_and_sha_are_required_even_for_non_ci_gates(self):
        for change in ({"sha": OTHER}, {"status": "green"}, {"reference": " "}, {"reference": "x\n| injected |"},
                       {"status": "waived", "reference": ""}, {"status": "passed", "reference": None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                data = records()
                data["gates"]["live"].update(change)
                evidence.report(data, SHA, VERSION)

    def test_cli_template_and_tag_check_support_paths_with_spaces_and_fail_closed(self):
        with (
            tempfile.TemporaryDirectory(prefix="release test ") as directory,
            patch.object(evidence, "REPO", Path(directory)),
            patch.object(evidence, "release_version", return_value=VERSION),
            patch.dict(os.environ, GIT_DIR="elsewhere"),
            patch.object(subprocess, "check_output") as run,
            redirect_stderr(io.StringIO()),
        ):
            path = Path(directory) / "test results.json"
            run.side_effect = ["", "", SHA]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(evidence.main(["--template"]), 0)
            self.assertEqual(run.call_args.kwargs["cwd"], Path(directory))
            self.assertNotIn("GIT_DIR", run.call_args.kwargs["env"])
            self.assertEqual(run.call_args.kwargs["env"]["GIT_ALLOW_PROTOCOL"], "")
            self.assertEqual(json.loads(output.getvalue()), evidence.template(SHA, VERSION))
            path.write_text(output.getvalue(), encoding="utf-8")
            run.side_effect = ["", "", SHA]
            self.assertEqual(evidence.main([str(path)]), 1)
            path.write_text(json.dumps(records()), encoding="utf-8")
            run.side_effect = ["", "", SHA]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(evidence.main([str(path)]), 0)
            self.assertIn("Local candidate", output.getvalue())
            path.write_text(json.dumps(records(ci=True)), encoding="utf-8")
            args = [str(path), "--check-tag", TAG]
            run.side_effect = ["", "", SHA, OTHER, SHA]
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(evidence.main(args), 0)
            self.assertIn(TAG, output.getvalue())
            for replies in (["", " M pyproject.toml"], ["", "", SHA, subprocess.CalledProcessError(1, "git")]):
                run.side_effect = replies
                self.assertEqual(evidence.main(args), 1)
            path.write_text('{"gates": {}, "gates": {}}', encoding="utf-8")
            run.side_effect = ["", "", SHA]
            with redirect_stderr(io.StringIO()) as error:
                self.assertEqual(evidence.main(args), 1)
            self.assertIn("Duplicate evidence field", error.getvalue())
