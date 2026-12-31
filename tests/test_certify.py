"""Offline boundary tests using synthetic digests only. No issued certificates or model records."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from scripts import certify
from scripts.quality.scores import ROOT, canonical, digest, parse
from scripts.routing.v4 import catalog, design, study, trial
from scripts.routing.v4.transcript import CLEAN, Transcript
from tests.test_v4_study import manifest, reply


def unit(label):
    return digest(("unit fixture " + label).encode())


def sample_identity():
    profiles = deepcopy(catalog.DESIGN["retained_repair"])
    return {"format": 1, "version": "0.6.0", "revision": unit("head")[:40], "tree": unit("tree")[:40],
            "build": {"toolchain": "private-unit-marker"}, "source_sha256": unit("source"),
            "wheel_sha256": unit("wheel"), "sdist_sha256": unit("sdist"),
            "manifest_sha256": unit("manifest"), "profiles": profiles}


def inventory(identity):
    return {"format": 1, "artifacts_sha256": digest(canonical(identity)),
            "performance_sha256": unit("performance"),
            "quality": {key: unit(key) for key in certify.QUALITY},
            **{phase: {key: unit(phase + key) for key in certify.ROUTING} for phase in certify.PHASES}}


class PrivateGateTest(unittest.TestCase):
    def setUp(self):
        self.private = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.identity = sample_identity()
        self.review = inventory(self.identity)
        self.artifacts = self.review["artifacts_sha256"]

    def invoke(self, args, status=2):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(certify.main(list(map(str, args))), status)
        self.assertNotIn("private-unit-marker", out.getvalue())
        self.assertNotIn(str(self.private), out.getvalue())
        return parse(out.getvalue())

    def test_unrun_or_failed_artifacts_stay_open_without_private_details(self):
        report = self.invoke(["status"])
        self.assertEqual(self.invoke([]), report)
        self.assertEqual(report["status"], "open")
        self.assertEqual(report["release_objective"], "unverified")
        for key in ("quality", "pilot", "formal"):
            self.assertEqual(report[key], "unrun")
        with patch.object(certify.release_artifacts, "verify", return_value=self.identity) as build:
            self.assertEqual(self.invoke(["status", "test"])["artifacts_sha256"], self.artifacts)
            build.side_effect = ValueError("private-unit-marker")
            self.assertEqual(self.invoke(["status", "test"])["reason"], "artifact_verification")

    def test_independent_inventory_rejects_optional_or_invented_inputs(self):
        review = self.private / "review.json"
        body = canonical(self.review)
        review.write_bytes(body)
        self.assertEqual(certify._review(self.private, digest(body), self.artifacts), self.review)
        for pin, artifact in ((None, self.artifacts), (unit("old"), self.artifacts), (digest(body), unit("old"))):
            with self.assertRaises(ValueError):
                certify._review(self.private, pin, artifact)
        for change in ({"format": True}, {"format": 1.0}, {"passed": True}, {"formal": self.review["pilot"]},
                       {"performance_sha256": "0" * 64}, {"performance_sha256": None},
                       {"pilot": {}}, {"formal": {"decision": "passed"}}, {"quality": None},
                       {"quality": {**self.review["quality"], "records_sha256": "0" * 64}}):
            raw = canonical({**self.review, **change})
            review.write_bytes(raw)
            with self.subTest(change=change), self.assertRaises(ValueError):
                certify._review(self.private, digest(raw), self.artifacts)
        raw = canonical({k: v for k, v in self.review.items() if k != "performance_sha256"})
        review.write_bytes(raw)
        with self.assertRaises(ValueError):
            certify._review(self.private, digest(raw), self.artifacts)
        raw = b'{"format":1,' + body[1:]
        review.write_bytes(raw)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            certify._review(self.private, digest(raw), self.artifacts)

    def test_measurements_must_replay_before_private_evaluations(self):
        folder = self.private / "measurements"
        folder.mkdir()
        # A pinned status declaration alone has no raw observations.
        summary = canonical({"status": "passed", "samples": 101})
        (folder / "summary.json").write_bytes(summary)
        self.review["performance_sha256"] = digest(summary)
        review = canonical(self.review)
        (self.private / "review.json").write_bytes(review)
        out = self.private / "unissued"
        measure = certify.check_measurements
        with (patch.object(certify.release_artifacts, "verify", return_value=self.identity),
              patch.object(measure, "execute", wraps=measure.execute) as verify,
              patch.object(measure, "_inputs"), patch.object(measure, "_summary", wraps=measure._summary) as replay,
              patch.object(measure.catalog, "benchmark") as benchmark, patch.object(measure.paired, "run") as paired,
              patch.object(certify, "_quality") as quality, patch.object(certify, "_routing") as routing,
              patch("subprocess.run") as process):
            args = ["replay", "test", self.private, "--wheel", "none", "--out", out, "--review-sha256", digest(review),
                    "--baseline", "base", "--codex", "cli", "--counter", "counter"]
            self.assertEqual(self.invoke(args)["reason"], "performance_replay")
            verify.assert_called_once()
            replay.assert_called_once()
            self.assertEqual(vars(verify.call_args.args[0]), {
                "command": "verify", "directory": folder, "artifacts": Path("test"), "sha256": digest(summary),
                "baseline": Path("base"), "codex": Path("cli"), "counter": Path("counter")})
            for blocked in (benchmark, paired, quality, routing, process):
                blocked.assert_not_called()
        self.assertFalse(out.exists())

    def test_reject_stale_failed_or_misclassified_measurements(self):
        measure = certify.check_measurements
        fields = {**measure.SCOPE, "status": "passed", "failures": [], "revision": self.identity["revision"],
                  "tree": self.identity["tree"], "artifacts_sha256": self.artifacts,
                  "summary_sha256": self.review["performance_sha256"]}
        for key, bad in (("status", "outside_margins"), ("failures", ["dispatch"]), ("scope", "formal"),
                         ("formal_cost_gate", "passed"), ("provider_usage", {}), ("summary_sha256", unit("other")),
                         ("revision", unit("old commit")[:40]), ("tree", unit("other tree")[:40]),
                         ("artifacts_sha256", unit("other build"))):
            with (self.subTest(field=key), patch.object(measure, "execute", return_value={**fields, key: bad}),
                  self.assertRaisesRegex(ValueError, "Measurement gate")):
                certify._performance(None, self.private, self.review, self.identity, None, None, None)

    def test_incomplete_records_never_run_a_provider_or_write_output(self):
        path = self.private / "quality"
        path.mkdir()
        raw = canonical({"status": "passed", "prompt": "private-unit-marker"})
        (path / "plan.json").write_bytes(raw)
        self.review["quality"]["plan_sha256"] = digest(raw)
        review = canonical(self.review)
        (self.private / "review.json").write_bytes(review)
        out = self.private / "unissued"
        with (patch.object(certify.release_artifacts, "verify", return_value=self.identity),
              patch.object(certify, "_performance"),
              patch.object(certify.records, "collect") as collect, patch.object(study, "evaluate") as run,
              patch("subprocess.run") as process):
            args = ["replay", "test", self.private, "--baseline", "base", "--codex", "cli",
                    "--wheel", "none", "--out", out, "--review-sha256"]
            self.assertEqual(self.invoke([*args, unit("changed")])["reason"], "private_review")
            self.assertEqual(self.invoke([*args, digest(review)])["reason"], "quality_plan_or_approval")
            for blocked in (collect, run, process):
                blocked.assert_not_called()
        self.assertFalse(out.exists())
        with self.assertRaises(ValueError):
            certify._private(ROOT / ".venv" / "private-unit-marker")

    def test_subject_can_be_frozen_before_registration_and_binds_all_settings_and_costs(self):
        draft = {"binding": {"phase": "pilot", "settings": manifest("command")["settings"]},
                 "budget_microusd": 1024, "trial_ceiling_microusd": 20, "reserve_microusd": 100}
        path = self.private / "draft.json"
        path.write_text(json.dumps(draft, indent=2), encoding="utf-8")
        target = self.invoke(["subject", path], status=0)["subject_sha256"]
        self.assertEqual(target, digest(canonical(draft)))
        signed = {**draft, "approval_sha256": unit("authorization"), "independent_review_sha256": unit("reader"),
                  "privacy_review_sha256": unit("privacy")}
        self.assertEqual(certify.subject(signed), target)
        for key in ("client_build", "model_snapshot", "system_sha256", "token_budget"):
            changed = deepcopy(signed)
            changed["binding"]["settings"][key] = "changed"
            self.assertNotEqual(certify.subject(changed), target)
        for key in ("budget_microusd", "trial_ceiling_microusd", "reserve_microusd"):
            self.assertNotEqual(certify.subject({**signed, key: 1}), target)
        for invalid in ({**draft, "extra_sha256": unit("forged")}, {**draft, "binding": {"phase": "control"}},
                        {k: v for k, v in draft.items() if k != "budget_microusd"}):
            with self.assertRaises(ValueError):
                certify.subject(invalid)

    def test_detached_approval_binds_predeclared_scope_role_and_exact_request_count(self):
        decision = {"phase": "quality", "purpose": "approval", "reviewer": "private-unit-marker",
                    "subject_sha256": unit("plan"), "artifacts_sha256": self.artifacts,
                    "approved_requests": 1, "decision": "approved"}
        folder = self.private / "quality"
        folder.mkdir()
        for change in ({"approved_requests": True}, {"approved_requests": 2}, {"phase": "pilot"},
                       {"artifacts_sha256": unit("other")}, {"subject_sha256": unit("other")}, {"reviewer": " "},
                       {"decision": "pending"}, {"purpose": "privacy_review"}, {"passed": True}):
            raw = canonical({**decision, **change})
            (folder / "approval.json").write_bytes(raw)
            with self.subTest(change=change), self.assertRaises(ValueError):
                certify._approval(folder, "approval", digest(raw), self.artifacts, unit("plan"), approved_requests=1)

    def quality_stub(self):
        arms = {name: {"format": certify.plan.EXPERIMENT} for name in certify.plan.TREATMENTS[:2]}
        arms[certify.plan.CANDIDATE] = {"format": certify.plan.REDESIGN}
        arms[certify.plan.REPAIR] = {"format": 1}
        judges = [{"snapshot": f"unit-2026-01-0{i}", "endpoint": "http://localhost", "reasoning": "none",
                   "temperature": 0, "top_p": 1, "max_input_tokens": 1, "max_output_tokens": 1} for i in (1, 2)]
        config = {"selected": certify.plan.REPAIR, "arms": arms, "provider_sha256": unit("provider"),
                  "judges": judges, "readiness": {"checks": {}, "manifest_sha256": "", "reviewers": []}}
        self.identity["manifest_sha256"] = digest(canonical(arms[certify.plan.REPAIR]))
        return {"configuration": config, "independent_review": True, "request_count": 1}

    def test_quality_replay_uses_both_independent_pins_and_refuses_inconclusive_results(self):
        # Isolate the orchestration from TDQS. The stub never supplies scores.
        folder = self.private / "quality"
        locked = self.quality_stub()
        pins = self.review["quality"]
        with (patch.object(certify, "read", return_value=locked), patch.object(certify, "_approval"),
              patch.object(certify.records, "replay", return_value={"local_prediction": "inconclusive"}) as replay,
              self.assertRaisesRegex(certify.OpenGate, "quality_calibration")):
            certify._quality(folder, "wheel", self.review, self.identity)
        replay.assert_called_once_with("wheel", folder / "plan.json", pins["plan_sha256"],
                                       folder / "records.jsonl", pins["records_sha256"])

    def pilot_stub(self):
        revision = {"commit": self.identity["revision"], "tree": self.identity["tree"]}
        return {"phase": "pilot", "policy": "command", "comparison": design.RETAINED, "loading": "both",
                "presentation": "primary", "arms": list(catalog.ARMS), "suite": "development",
                "revision": revision, "surfaces": {}, "settings": manifest("command")["settings"]}

    def test_fixture_model_labels_are_ineligible_for_judging_and_routing_even_when_pinned(self):
        locked, frozen = self.quality_stub(), self.pilot_stub()
        for marker in ("scripted", "oracle", "diagnostic", "SYNTHETIC", "fixture", "mock", "vendor.Scripted"):
            for suffix in ("2026-01-01", unit("revision")):
                snapshot = marker + "-" + suffix
                locked["configuration"]["judges"][1]["snapshot"] = snapshot
                frozen["settings"]["model_snapshot"] = snapshot
                with (self.subTest(snapshot=snapshot, phase="quality"),
                      patch.object(certify, "read", return_value=locked),
                      self.assertRaisesRegex(ValueError, "Reserved model snapshot")):
                    certify._quality(self.private / "quality", "wheel", self.review, self.identity)
                with (self.subTest(snapshot=snapshot, phase="pilot"),
                      patch.object(certify, "read", return_value={"binding": frozen}),
                      self.assertRaisesRegex(ValueError, "Reserved model snapshot")):
                    certify._registration(self.private / "pilot", self.review, self.identity)
        for name in ("oracle/chat-2026-01-01", "oraclelabs-2026-01-01", "unscripted-v2-" + unit("rev"),
                     "diagnostics-2026-01-01"):
            certify._snapshot(name)

    def test_scripted_projected_diagnostic_or_stale_registration_cannot_certify(self):
        folder = self.private / "pilot"
        folder.mkdir()
        frozen = self.pilot_stub()
        revision = frozen["revision"]
        for change in ({"policy": "oracle"}, {"policy": "negative"}, {"comparison": design.REDESIGN},
                       {"phase": "diagnostic"}, {"presentation": "client-projection"}, {"loading": "selective"},
                       {"arms": list(catalog.ARMS)[:-1]}, {"revision": {**revision, "tree": unit("other")[:40]}},
                       {"revision": {**revision, "commit": unit("other")[:40]}}, {}):
            raw = canonical({"binding": {**frozen, **change}})
            (folder / "registration.json").write_bytes(raw)
            self.review["pilot"]["registration_sha256"] = digest(raw)
            with self.subTest(change=change), self.assertRaises(ValueError):
                certify._registration(folder, self.review, self.identity)

    def test_formal_replay_requires_independently_pinned_pilot_even_with_a_pass_summary(self):
        for phase in certify.PHASES:
            folder = self.private / phase
            folder.mkdir()
            keys = ("suite", "arms", "cases", "loading", "presentation", "settings", "driver_sha256")
            header = dict.fromkeys(keys)
            (folder / "run.json").write_bytes(canonical({**header, "phase": phase, "policy": "command"}))
            result = canonical({"decision": "passed", "routing_claim_verified": True})
            (folder / "results.json").write_bytes(result)
            self.review[phase]["results_sha256"] = digest(result)
        self.review["pilot"]["results_sha256"] = unit("pinned pilot")
        with (patch.object(certify, "_registration", return_value=unit("settings")),
              patch.object(study, "replay", wraps=study.replay) as replay, patch.object(trial, "run") as execute,
              self.assertRaisesRegex(ValueError, "wrong results digest")):
            certify._routing(self.private, self.review, self.identity)
        self.assertEqual([call.args[0].name for call in replay.call_args_list], ["formal", "pilot"])
        for call in replay.call_args_list:
            self.assertTrue(call.kwargs["live"] and call.kwargs["retained_repair"])
            self.assertEqual(call.kwargs["registration_sha256"], self.review[call.args[0].name]["registration_sha256"])
        execute.assert_not_called()

    def test_git_branch_is_not_part_of_immutable_identity_but_dirt_blocks(self):
        with patch("scripts.release_evidence.git", side_effect=["", "commit tree"]) as git:
            self.assertEqual(design._clean_revision(), {"commit": "commit", "tree": "tree"})
            self.assertEqual(git.call_args.args, ("show", "-s", "--format=%H %T", "HEAD"))
        with patch("scripts.release_evidence.git", return_value="tracked changes"), self.assertRaises(ValueError):
            design._clean_revision()

    def test_formal_replay_rejects_pilot_session_or_receipt_reuse(self):
        info = manifest("command")
        spec = "v05-full", "RT-61", "eager"
        response = reply(Transcript(info, *spec, {}), {"stop": True, "unresolved": True})
        partial = {"calls": [], "steps": [{"response": response, "elapsed_ns": 0}],
                   "elapsed_ns": 1, "adapter_exit": CLEAN}
        for key in ("session_sha256", "provider_receipt_sha256"):
            usage = set(), set()
            pilot = trial.Replay(info, {}, usage)
            (pilot.sessions if key == "session_sha256" else pilot.receipts).add(response["usage"][key])
            pilot.spend = 90
            formal = trial.Replay(info, {}, usage)
            self.assertEqual(formal.spend, 0)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "Reused"):
                formal.check(spec, partial)


class PortableSchemaTest(unittest.TestCase):
    """Exercise the redacted envelope entirely in memory, without issuing a release result."""

    def setUp(self):
        self.identity = sample_identity()
        fields = {"review_sha256", "performance_sha256", "quality_settings_sha256", "routing_settings_sha256",
                  "plan_sha256", "records_sha256", "pilot_registration_sha256", "pilot_results_sha256",
                  "formal_registration_sha256", "formal_results_sha256"}
        self.hashes = {k: unit(k) for k in fields}
        self.body = certify._certificate(self.identity, self.hashes)
        self.raw = canonical(self.body)
        self.pin = digest(self.raw)
        self.file = Mock()
        self.file.read_bytes.return_value = self.raw

    def test_exact_independent_pin_and_redacted_canonical_schema(self):
        self.assertNotIn(b"private-unit-marker", self.raw)
        self.assertEqual(certify.verify(self.file, self.pin, self.identity), self.body)
        for wrong in (None, "", unit("other"), "0" * 64, 1):
            with self.assertRaises(certify.OpenGate):
                certify.verify(self.file, wrong, self.identity)
        old_hashes = {k: v for k, v in self.hashes.items() if k != "performance_sha256"}
        for change in ({"format": True}, {"status": "pending"}, {"release_objective": "achieved"},
                       {"hashes": old_hashes}, {"hashes": {**self.hashes, "performance_sha256": "0" * 64}},
                       {"hashes": {}}, {"hashes": {**self.hashes, "settings": unit("extra")}},
                       {"hashes": {**self.hashes, "plan_sha256": "private-unit-marker"}},
                       {"prompt": "private-unit-marker"}):
            raw = canonical({**self.body, **change})
            self.file.read_bytes.return_value = raw
            with self.subTest(change=change), self.assertRaises(certify.OpenGate):
                certify.verify(self.file, digest(raw), self.identity)

    def test_changed_settings_or_release_identity_invalidates_the_protected_digest(self):
        for key in self.hashes:
            changed = {**self.hashes, key: unit("changed")}
            self.file.read_bytes.return_value = canonical({**self.body, "hashes": changed})
            with self.subTest(key=key), self.assertRaises(certify.OpenGate):
                certify.verify(self.file, self.pin, self.identity)
        self.file.read_bytes.return_value = self.raw
        for key in self.identity:
            with self.subTest(key=key), self.assertRaises(certify.OpenGate):
                certify.verify(self.file, self.pin, {**self.identity, key: None})
        for profile in ("full", "core"):
            for key in ("instructions_sha256", "catalog_sha256"):
                changed = deepcopy(self.identity)
                changed["profiles"][profile][key] = unit("changed")
                with self.subTest(profile=profile, key=key), self.assertRaises(certify.OpenGate):
                    certify.verify(self.file, self.pin, changed)
