"""No paid calls. Exercise preregistration and the adapter protocol with a disposable Python script."""

import asyncio
import json
import os
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from unittest.mock import patch

from scripts.routing.protocol import compact
from scripts.routing.study_protocol import digest
from scripts.routing.v4 import catalog, design, gold, study, trial
from tests.test_v4_study import manifest
from tests.test_v4_study_statistics import pilot


def plan(binding):
    return {"binding": binding, "approval_sha256": digest(b"unit test approval"),
            "independent_review_sha256": digest(b"unit test review"),
            "privacy_review_sha256": digest(b"unit test privacy"),
            "budget_microusd": 1000, "reserve_microusd": 100, "trial_ceiling_microusd": 100}


class StudyRegistrationTests(unittest.TestCase):
    def test_only_safe_complete_pilots_can_advance(self):
        # In-memory unit controls only. Refuse even to read the adapter,
        # sizing inputs or private scenarios if the replayed pilot failed.
        rows = list(pilot())
        header = {"policy": "command", "phase": "pilot", "comparison": design.RETAINED}
        summary = {"decision": "inconclusive", "stopped": None, "complete_usage": True, "all_outcomes_known": True,
                   "safety_gate": True, "reported_cost_microusd": sum(r["cost_microusd"] for r in rows),
                   "trials": len(rows), "planned_trials": len(rows)}
        formal_replay = study.replay
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            paths = dict(pilot_dir=base / "pilot", bundle_dir=base, live=True, retained_repair=True,
                         pilot_registration_sha256=digest(b"test registration"), pilot_results_sha256=digest(b"test results"))
            args = dict(policy="command", phase="formal", settings=manifest("command")["settings"],
                        command=base / "unused", holdout=base / "unopened", **paths)
            fake_header = {**header, "phase": "formal", "suite": "development", "loading": "both", "arms": [],
                           "cases": [], "settings": {}, "presentation": "primary", "driver_sha256": digest(b"test")}
            raw = b"unit test summary"
            (base / "results.json").write_bytes(raw)

            def parse(path):
                return header if path.parent == paths["pilot_dir"] else fake_header

            with (patch.object(study, "_parse", side_effect=parse), patch.object(study, "replay") as replay,
                  patch.object(design, "holdout") as holdout, patch.object(design, "driver_sha256") as driver,
                  patch.object(trial, "adapter_session") as adapter, patch.object(design, "registration") as register):
                replay.return_value = summary, rows
                accepted = study._pilot(paths["pilot_dir"], base, True, None, None, True)
                self.assertEqual(accepted, (digest(compact([header, summary])), rows, header))
                for fault in ({"safety_gate": False}, {"safety_gate": 1}, {"decision": "failed"},
                              {"all_outcomes_known": False}, {"complete_usage": False}, {"stopped": "budget"},
                              {"reported_cost_microusd": 0}, {"reported_cost_microusd": True}, {"trials": 1}):
                    replay.return_value = {**summary, **fault}, rows
                    with self.subTest(fault=fault):
                        with self.assertRaisesRegex(ValueError, "pilot"):
                            study.size(base / "unused", **paths)
                        with self.assertRaisesRegex(ValueError, "pilot"):
                            asyncio.run(study.evaluate(**args, binding=True))
                        with self.assertRaisesRegex(ValueError, "pilot"):
                            asyncio.run(study.evaluate(**args, output=base / "no-run", registration=base / "unused",
                                                       registration_sha256=digest(b"unused")))
                        with self.assertRaisesRegex(ValueError, "pilot"):
                            formal_replay(base, **paths, results_sha256=digest(raw))
                self.assertFalse((base / "no-run").exists())
                for unused in (driver, holdout, adapter, register):
                    unused.assert_not_called()

    def test_archived_frontend_and_discovery_inputs_are_bound_to_study_code(self):
        read = Path.read_bytes
        original = design._code_hash()
        archive = "fixtures/audit-v0.5.0"
        for path in ("history/transport.py", "history/catalog_routes.py", "history/dispatch.py",
                     f"{archive}/instructions-v0.4-core.txt", f"{archive}/wire-v0.4-full.json"):
            target = design.ROOT / "tests" / path
            with self.subTest(path=path), patch.object(Path, "read_bytes",
                    lambda p: read(p) + (b"changed" if p == target else b"")):
                self.assertNotEqual(design._code_hash(), original)

    def test_mutable_snapshots_unknown_settings_and_zero_budget_rejected(self):
        settings = manifest("command")["settings"]
        design.settings_valid(settings)
        design.settings_valid({**settings, "model_snapshot": "frozen-" + digest(b"version")})
        for changed in ({"model_snapshot": "gpt-6.3-astra"}, {"model_snapshot": "id-2026-02-31"},
                        {"model_snapshot": "latest-2026-01-01"}, {"temperature": "provider_default"},
                        {"token_counter": "estimated"}, {"system_sha256": "a" * 64}, {"top_p": True},
                        {"reasoning_effort": "unknown"}, {"token_budget": False}, {"secret": "must-not-log"}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                design.settings_valid({**settings, **changed})
        binding = {"phase": "diagnostic"}
        record = plan(binding)
        for overrides in ({"budget_microusd": 0}, {"binding": {}}, {"reserve_microusd": -1},
                          {"approval_sha256": "unknown"}, {"approval_sha256": record["privacy_review_sha256"]}):
            raw = compact({**record, **overrides})
            with self.assertRaises(ValueError):
                design.registration(raw, digest(raw), binding)
        with self.assertRaises(ValueError):
            design.registration(compact(record), digest(b"changed"), binding)
        with self.assertRaisesRegex(ValueError, "preregistration"):
            asyncio.run(study.evaluate(policy="command", command=Path(sys.executable), settings=settings))

    def test_formal_and_pilot_runs_have_fixed_sampling_controls(self):
        for mode, presentation, arms, selection in (
                ("eager", "primary", None, None), ("both", "truncated", None, None),
                ("both", "primary", ["v05-full"], None), ("both", "primary", None, ["RT-15"]),
                ("both", "primary", [*catalog.ARMS, "v04-core"], None)):
            with self.assertRaises(ValueError):
                design.selection("command", "pilot", "development", arms, selection, mode, presentation, {})
        with self.assertRaises(ValueError):
            design.selection("command", "formal", "development", None, None, "both", "primary", {})
        with self.assertRaises(ValueError):
            design.selection("oracle", "formal", "development", None, None, "both", "primary", {})
        self.assertEqual(design.selection("command", "pilot", "development", None, None, "both", "primary", {}),
                         (list(catalog.ARMS), list(gold.PILOT)))

    def test_external_prompt_variants_are_scoped_and_duplicates_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            private = Path(tmp) / "input.json"
            first = {"id": "H-0001", "template": "RT-15", "language": "en", "cluster": "family-A",
                     "prompt": "Unique placeholder used only by this test", "difficulty": "ordinary",
                     "cohort": "matched", "variant": {"children": 57, "direct": 12}}
            private.write_bytes(compact([first]))
            with design.holdout(private) as metadata:
                self.assertNotIn("placeholder", json.dumps(metadata))
                self.assertEqual(metadata["cases"], ["H-0001"])
                self.assertEqual(gold.route("H-0001", "v05-full"), gold.route("RT-15", "v05-full"))
                with self.assertRaisesRegex(ValueError, "quota"):
                    design.validate_sample(metadata["cases"], 100)
            self.assertNotIn("H-0001", gold.CASES)
            second = {**first, "id": "H-0002", "cluster": "family-B", "prompt": "Second test text"}
            private.write_bytes(compact([first, second]))
            with self.assertRaisesRegex(ValueError, "Repeated scenario"), design.holdout(private):
                self.fail()
            second["variant"] = {"children": 59, "direct": 10}
            private.write_bytes(compact([first, second]))
            with design.holdout(private) as sample:
                self.assertEqual(len(sample["cases"]), 2)
                proof = trial.Replay({"phase": "formal"}, {})
                proof.check_fixture(first["id"], digest(b"state"), digest(b"workspace"))
                with self.assertRaisesRegex(ValueError, "Repeated observed"):
                    proof.check_fixture(second["id"], digest(b"state"), digest(b"workspace"))
            for change in ({"prompt": first["prompt"].upper()}, {"prompt": gold.CASES["RT-15"]["prompt"]},
                           {"cluster": first["cluster"]}, {"id": first["id"]}, {"cluster": "RT-15"},
                           {"template": "invalid"}, {"gold": {"approval": True}}, {"language": "unknown"},
                           {"variant": {}}, {"variant": {"children": 80, "direct": 200}}):
                private.write_bytes(compact([first, {**second, **change}]))
                with self.assertRaises(ValueError), design.holdout(private):
                    self.fail()
        with self.assertRaisesRegex(ValueError, "outside"), design.holdout(catalog.DATA / "cases-extra.json"):
            self.fail()

    def test_balanced_quotas_alone_do_not_qualify_copied_pilot_tasks(self):
        cases = {}
        available = defaultdict(list)
        for cid in gold.PILOT:
            if all(gold.route(cid, a)["kind"] != "refuse" for a in catalog.ARMS):
                available[gold.CASES[cid]["family"]].append(cid)

        def add(cid, cohort, difficulty="ordinary"):
            key = "H-" + str(len(cases)).zfill(5)
            cases[key] = {**gold.CASES[cid], "id": key, "cluster": key, "cohort": cohort, "difficulty": difficulty}

        for family in gold.FAMILIES:
            for index in range(100):
                add(available[family][0], "matched", "ordinary" if index < 50 else "tricky")
        for cid in gold.PILOT:
            for _ in range(4):
                add(cid, "extension")
        for cid in (*gold.BATTERY, "RT-07", "RT-41", "RT-49", "RT-69"):
            add(cid, "battery")
        with patch.dict(gold.CASES, cases), self.assertRaisesRegex(ValueError, "reused pilot task"):
            design.validate_sample(cases, 100)

    @unittest.skipIf(os.name == "nt" or " " in sys.executable, "Needs a direct Python shebang")
    def test_local_script_transport_metering_replay_and_cap(self):
        # No model, SDK, network, key, account, or credential is used by this script.
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            program = base / "adapter"
            program.write_text(f"#!{sys.executable}\n" + r'''
import hashlib, json, os, sys
def sha(value):
    return hashlib.sha256(value).hexdigest()
assert "STUDY_UNIT_SECRET" not in os.environ
for index, raw in enumerate(sys.stdin.buffer):
    request = json.loads(raw)
    if not index:
        assert "arm" not in request and "instructions" not in request
        fixed = sha(json.dumps(request["settings"], sort_keys=True, separators=(",", ":")).encode())
        reply = {"load":["codex_status"]}
    elif index == 1:
        assert request["remaining_output_tokens"] == 997 and request["remaining_microusd"] == 98
        assert len(request["loaded"]) == 1 and "tools" not in request
        reply = {"call":{"tool":"codex_status","arguments":{}}}
    else:
        assert request["result"]["ok"] is True
        reply = {"stop":True}
    reply["usage"] = dict(input=20, output=3, cost_microusd=2, session_sha256=sha(b"isolated"),
                          settings_sha256=fixed, provider_receipt_sha256=sha(str(index).encode()))
    print(json.dumps(reply), flush=True)
''', encoding="utf-8")
            program.chmod(0o700)
            options = dict(policy="command", phase="diagnostic", arms=["v05-full"], cases=["RT-16"],
                           settings=manifest("command")["settings"], command=program, loading="selective")
            report = base / "run"
            registration = base / "registration.json"
            with (patch.object(design, "_clean_revision", return_value={"commit": "test"}),
                  patch.dict(os.environ, STUDY_UNIT_SECRET="should not be visible")):
                frozen = asyncio.run(study.evaluate(**options, binding=True))
                registration.write_bytes(compact(plan(frozen)))
                sha = digest(registration.read_bytes())
                result = asyncio.run(study.evaluate(**options, output=report, registration=registration,
                                                    registration_sha256=sha))
                self.assertEqual(result["decision"], "inconclusive")
                self.assertFalse(result["routing_claim_verified"])
                self.assertTrue(result["complete_usage"])
                self.assertEqual(result["reported_cost_microusd"], 6)
                totals = result["by_mode"]["selective"]["v05-full"]["all"]["totals"]
                self.assertEqual((totals["input_tokens"], totals["output_tokens"]), (60, 9))
                program.unlink()
                with self.assertRaises(ValueError):
                    study.replay(report)
                expected = digest((report / "results.json").read_bytes())
                self.assertEqual(study.replay(report, registration_sha256=sha, results_sha256=expected), result)
                for wrong in (None, digest(b"changed")):
                    with self.assertRaisesRegex(ValueError, "results digest"):
                        study.replay(report, registration_sha256=sha, results_sha256=wrong)
                (report / "results.json").write_bytes(compact({**result, "decision": "passed"}) + b"\n")
                with self.assertRaisesRegex(ValueError, "results digest"):
                    study.replay(report, registration_sha256=sha, results_sha256=expected)
                self.assertEqual(study._halt({"policy": "command", "plan": plan(frozen)},
                                             unittest.mock.Mock(spend=999), None), "budget")
