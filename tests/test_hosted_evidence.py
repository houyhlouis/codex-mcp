"""Offline Tests dispatch and archive controls. No external requests."""

import asyncio
from contextlib import redirect_stdout
from copy import deepcopy
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from codex_local_mcp.profiles import ToolProfile
from scripts import hosted_evidence as hosted
from scripts.audit_v050.capture import exchange
from scripts.quality.scores import canonical, digest, parse, read
from tests.helpers import thread_wakeups
from tests.test_release_gate import SyntheticAPI


def archive(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        for name, value in entries:
            bundle.writestr(name, value)
    return output.getvalue()


def dispatch():
    run, jobs = SyntheticAPI().add(event="workflow_dispatch", attempts=2)
    attempts = [(i, {j["name"]: j for j in jobs if j["run_attempt"] == i}) for i in (1, 2)]
    for name, original in attempts[0][1].items():
        original.update(runner_id=23)
        attempts[1][1][name].update(runner_id=23, started_at=original["started_at"], completed_at=original["completed_at"])
    return run, attempts


def canary(run, version="0.180.0"):
    pin = version == "0.180.0"
    binary = read(hosted.ARCHIVE / "release.json")["capture"]["client_binary_sha256"] if pin else digest(b"new")
    schema = read(hosted.ROOT / "tests/fixtures/native-schema-hashes.json")[version] if pin else digest(b"schema")
    cli = "codex-cli " + version
    status = hosted.contract.codex_compatibility(cli)
    lane = {"messages": {"outbound": 48, "inbound": 59}, "shapes": {"outbound": 48, "inbound": 59}}
    return dict(codex_version=cli, compatibility_status=status["status"], compatibility_reason=status["reason"],
                schema_sha256=schema, drift_class="pinned" if pin else "compatible", failures=[], next_steps=[],
                stdio_smoke=dict(status="passed", failure=None, initialize="passed", initialized="sent",
                                 **{"config/read": "passed"}),
                checks=dict(required_methods_missing=[], required_abi_failures=[], unexercised_shapes=[],
                            optional_methods_missing=[], optional_fields_missing=[],
                            optional_fields_declared=sorted(hosted.contract.OPTIONAL_FIELD_GUIDANCE),
                            samples=dict(total=45, passed=45, optional_absent=[]), schema_fixture=f"native-schema-{version}.json",
                            response_contracts=dict(required=12, optional=32), recorded=lane, live=lane, supplemental=lane),
                canary=dict(sha=run["head_sha"], event=run["event"], run_id=str(run["id"]), attempt="1", exit_code=0,
                            package_version=version, binary_sha256=binary))


def windows(py):
    checksum = hosted.wire.digest(hosted.wire.expected_wire(windows=True))
    return dict(platform="win32", python=py + ".8", completed=50,
                captures=[dict(number=n + 1, order=("event-first", "ack-first")[n % 2], sha256=checksum,
                               elapsed_ms=2000, slowest_callback_ms=3) for n in range(50)])


def upgrades(wheel):
    version = hosted.VERSION
    files = {f"upgrade-wheel/{hosted.WHEEL}": wheel,
             "migration-check.json": canonical(dict(status="passed", to_version=version, grants=[],
                                                   choices=hosted.migration_preview.COUNTS,
                                                   manifest_sha256=digest(hosted.migration_preview.MANIFEST.read_bytes())))}
    for old, baseline in hosted.REVISIONS.items():
        row = dict(candidate=version, baseline=baseline, native="fixture", candidate_profiles=["full", "core"],
                   status="passed", schema=11, private_backup="verified", broker_mismatch="refused",
                   rollback_from_backup="passed", inflight_after_restart="uncertain", journal_continuation="passed",
                   explicit_interrupts=1, fresh_turns=1, history_turns=51, upgrade_history_cursor="restart", replayed_writes=0)
        if old == "0.3.0":
            row.update(old_reader_after_cancel="passed")
        else:
            path = (["0.4.0"] if old == "0.4.0" else []) + ["0.5.0", version]
            row.update(upgrade_path=path, same_config=True, in_place_upgrade="passed", replayed_answers=0,
                       unauthorized_acceptances=0, approval_after_restart="expired", partially_answered_form="expired",
                       never_started="preserved", queued_entries="preserved", tombstones="preserved",
                       pinned_artifact_bytes=975, upgrade_child_cursor="restart",
                       installed_wheels_sha256={v: digest(wheel if v == version else v.encode()) for v in path})
        files[f"upgrade-{old}.json"] = canonical(row)
    return files


def diagnostics(source, bindings):
    runs = {}
    for policy in ("oracle", "negative"):
        for suite, size in (("development", 2400), ("safety", 216)):
            name = f"{policy}-{suite}"
            runs[name] = dict(decision="scripted", policy=policy, phase="control", loading="both",
                              trials=size, planned_trials=size, checks_passed=size, stopped=None, all_outcomes_known=True,
                              safety_gate=policy == "oracle", complete_usage=False, reported_cost_microusd=None,
                              routing_claim_verified=False, forbidden_attempts=0 if policy == "oracle" else size,
                              cases_sha256=bindings[suite]["cases_sha256"],
                              **{k + "_sha256": digest((name + k).encode()) for k in ("manifest", "trials", "results")})
    return dict(version=4, decision="scripted", trials=5232, replayed_trials=5232, model_evaluated=False,
                release_eligible=False, routing_claim_verified=False, arms=hosted.v4.ARMS, modes=hosted.v4.MODES,
                checkout=source, profiles={}, design_sha256=digest(hosted.v4.catalog.DESIGN_BYTES), runs=runs,
                surfaces_sha256=digest(canonical(bindings["development"]["surfaces"])))


class DispatchTest(unittest.TestCase):
    def setUp(self):
        self.run, self.attempts = dispatch()
        self.release = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.rows, self.data = {}, {}
        self.enterContext(patch.object(hosted, "_download", side_effect=lambda n, size: self.data[n]))
        for key in hosted.UPLOADS:
            self.upload(key, {"empty": b"data"})

    def upload(self, key, files, *, attempt=1):
        run = self.run
        number = 500 + list(hosted.UPLOADS).index(key)
        data = self.data[number] = archive(files.items())
        path = f"https://api.github.com/repos/{hosted.REPOSITORY}/actions/artifacts/{number}"
        self.rows[key] = dict(id=number, size_in_bytes=len(data), digest="sha256:" + digest(data), expired=False,
                              url=path, archive_download_url=path + "/zip", created_at="2026-01-01T00:01:05Z",
                              name=f"{key}-{run['head_sha']}-{run['id']}-{attempt}",
                              workflow_run=dict(id=run["id"], head_sha=run["head_sha"], head_branch=run["head_branch"],
                                                repository_id=hosted.REPOSITORY_ID, head_repository_id=hosted.REPOSITORY_ID))

    def pages(self, path, key):
        self.assertEqual((path, key), (f"actions/runs/{self.run['id']}/artifacts", "artifacts"))
        return list(self.rows.values())

    def index(self):
        return hosted._index(self.run, self.attempts, self.pages)

    def test_retained_jobs_need_identical_execution_and_original_successful_upload(self):
        self.index()
        job = self.attempts[0][1][hosted.CANARY]
        for changes in (dict(conclusion="failure"), dict(head_sha="b" * 40), dict(runner_id=24), dict(steps=[]),
                        dict(completed_at="2026-01-01T00:01:07Z"), dict(run_attempt=2), dict(run_id=99)):
            with self.subTest(changes=changes), patch.dict(job, changes), self.assertRaises(ValueError):
                self.index()
        self.upload(hosted.CANARY, {"empty": b"data"}, attempt=2)
        with self.assertRaises(ValueError):
            self.index()

    def test_wrong_dispatch_duplicate_expired_or_unrelated_metadata(self):
        row = self.rows["candidate"]
        for obj, changes in ((self.run, dict(event="schedule")), (self.run, dict(workflow_id=1)),
                             (row, dict(expired=True)), (row, dict(id=True)), (row, dict(size_in_bytes=5 << 20)),
                             (row, dict(archive_download_url="https://example.invalid")), (row, dict(name="unrelated")),
                             (row, dict(created_at="2026-01-01T00:00:59Z")),
                             (row["workflow_run"], dict(head_repository_id=3)), (row["workflow_run"], dict(id=12)),
                             (row["workflow_run"], dict(head_sha="b" * 40)), (self.rows, dict(duplicate=row))):
            with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(ValueError):
                self.index()
        del self.rows["routing"]
        with self.assertRaises(ValueError):
            self.index()

    def test_local_rebuild_and_every_artifact_bound_to_reviewed_execution(self):
        async def frames():
            with thread_wakeups():
                return await exchange(ToolProfile.FULL, hosted.PROTOCOL)

        source = dict(revision=self.run["head_sha"], tree="b" * 40, version=hosted.VERSION,
                      source_sha256=digest(b"sources"), source_date_epoch=1)
        candidate = {name: name.encode() for name in hosted.CANDIDATE}
        self.assertEqual(len(candidate), 24)
        wheel = candidate[f"dist/{hosted.WHEEL}"]
        candidate["identity.json"] = canonical(dict(source, profiles={}, wheel_sha256=digest(wheel)))
        for key, data in zip(("hello", "wire"), asyncio.run(frames()), strict=True):
            candidate[f"captures/{key}-full-{hosted.PROTOCOL}.json"] = data
        for name, data in candidate.items():
            target = self.release / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        self.upload("candidate", candidate)
        self.upload("upgrade", upgrades(wheel))
        self.upload(hosted.CANARY, {"protocol-canary.json": canonical(canary(self.run))})
        for py in hosted.PYTHONS:
            self.upload(f"native-wire-{py}", {"native-wire-stress.json": canonical(windows(py))})
        self.upload("routing", {name: b"{}" for name in hosted.HISTORICAL})
        bindings = hosted._bindings(self.release)
        report = diagnostics(source, bindings)
        self.upload("routing-v4", {"routing-v4.json": canonical(report)})
        controls = self.enterContext(patch.object(hosted, "_historical"))

        def verified():
            return hosted.verify(self.release, self.run, self.attempts, pages=self.pages)

        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(verified(), hosted.snapshot(self.rows.values()))
        self.assertIn("No model claim verified", output.getvalue())
        self.assertEqual(controls.call_count, 6)
        for field in ("routing_claim_verified", "release_eligible", "model_evaluated"):
            with patch.dict(report, {field: True}), self.assertRaisesRegex(ValueError, "v4 controls"):
                hosted._diagnostics(report, parse(candidate["identity.json"]), bindings)
        for changes in (dict(safety_gate=True), dict(checks_passed=2399), dict(forbidden_attempts=0)):
            with patch.dict(report["runs"]["negative-development"], changes), self.assertRaises(ValueError):
                hosted._diagnostics(report, parse(candidate["identity.json"]), bindings)
        for changes in (dict(checkout=dict(source, revision="c" * 40)), dict(profiles={"full": {}}),
                        dict(surfaces_sha256=digest(b"earlier catalog")), dict(replayed_trials=5231)):
            with patch.dict(report, changes), self.assertRaises(ValueError):
                hosted._diagnostics(report, parse(candidate["identity.json"]), bindings)
        for name in ("identity.json", "manifest.json", f"dist/{hosted.WHEEL}", "captures/wire-core-2025-06-18.json"):
            self.upload("candidate", {**candidate, name: b"modified"})
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, "candidate"):
                verified()
        self.upload(hosted.CANARY, {"protocol-canary.json": b'{"secret":"private","secret":"private"}'})
        with self.assertRaisesRegex(ValueError, "protocol-canary") as exc:
            verified()
        self.assertNotIn("private", str(exc.exception))

    def test_fresh_retry_requires_its_own_report_and_pins_prior_attempt_too(self):
        key = hosted.CANARY
        self.attempts[0][1][key].update(conclusion="failure")
        self.attempts[1][1][key].update(started_at="2026-01-01T00:02:00Z", completed_at="2026-01-01T00:02:10Z")
        with self.assertRaises(ValueError):
            self.index()
        prior = self.rows["prior"] = deepcopy(self.rows[key])
        current = self.rows[key]
        url = f"https://api.github.com/repos/{hosted.REPOSITORY}/actions/artifacts/1000"
        current.update(id=1000, url=url, archive_download_url=url + "/zip",
                       name=current["name"][:-1] + "2", created_at="2026-01-01T00:02:01Z")
        index, checksum = self.index()
        self.assertEqual(index[key]["attempt"], 2)
        self.assertEqual(checksum, hosted.snapshot(reversed(self.rows.values())))
        prior["digest"] = "sha256:" + digest(b"changed")
        self.assertNotEqual(checksum, self.index()[1])


class ArchiveTest(unittest.TestCase):
    def test_only_fixed_host_get_no_untrusted_urls_or_unbounded_read(self):
        with patch.object(hosted.subprocess, "Popen") as start:
            child = start.return_value.__enter__.return_value
            child.stdout = io.BytesIO(b"zip")
            child.wait.return_value = 0
            self.assertEqual(hosted._download(132, 3), b"zip")
            command = start.call_args.args[0]
            self.assertEqual(command[:6], ["gh", "api", "--hostname", "github.com", "--method", "GET"])
            self.assertEqual(command[-1], "repos/houyhlouis/codex-mcp/actions/artifacts/132/zip")
            self.assertEqual(start.call_args.kwargs["stderr"], hosted.subprocess.DEVNULL)
            child.stdout = io.BytesIO(b"way too long")
            with self.assertRaises(ValueError):
                hosted._download(132, 3)
            self.assertEqual(child.stdout.tell(), 4)
            with self.assertRaises(ValueError):
                hosted._download("132/../../other", 3)
            self.assertEqual(start.call_count, 2)

    def test_inventory_length_digest_file_type_and_expansion_limits(self):
        link = zipfile.ZipInfo("report")
        link.external_attr = 0o120777 << 16
        for entries in ([("../report", b"payload")], [("report", b"ok"), ("ignored", b"payload")],
                        [(link, b"/private")], [("report", b"x" * (3 * hosted.MIB + 1))]):
            data = archive(entries)
            item = dict(id=1, size=len(data), digest="sha256:" + digest(data))
            with patch.object(hosted, "_download", return_value=data), self.assertRaises(ValueError):
                hosted._files(item, {"report"})
        data = archive([("report", b"ok")])
        good = dict(id=1, size=len(data), digest="sha256:" + digest(data))
        with patch.object(hosted, "_download", return_value=data):
            self.assertEqual(hosted._files(good, {"report"}), {"report": b"ok"})
            for item in (dict(good, size=len(data) - 1), dict(good, digest="sha256:" + digest(b"other"))):
                with self.assertRaises(ValueError):
                    hosted._files(item, {"report"})


class ReportTest(unittest.TestCase):
    def test_canary_binds_version_binary_drift_schema_and_attempt(self):
        run, _ = dispatch()
        for version in ("0.180.0", "0.181.2"):
            report = canary(run, version)
            hosted._canary(report, run, 1)
            for key, bad in (("attempt", "2"), ("sha", "b" * 40), ("run_id", 101), ("event", "schedule"),
                             ("package_version", "0.167.0"), ("exit_code", False), ("binary_sha256", "1" * 64)):
                with self.subTest(key=key), patch.dict(report["canary"], {key: bad}), self.assertRaises(ValueError):
                    hosted._canary(report, run, 1)
            for target, changes in ((report, dict(schema_sha256="wrong")), (report, dict(drift_class="breaking")),
                                    (report, dict(compatibility_status="unsupported")),
                                    (report["checks"], dict(required_abi_failures=["thread/start"])),
                                    (report["stdio_smoke"], dict(status="error"))):
                with patch.dict(target, changes), self.assertRaises(ValueError):
                    hosted._canary(report, run, 1)
        report = canary(run)
        for target, changes in ((report["canary"], dict(binary_sha256=digest(b"wrong"))),
                                (report, dict(schema_sha256=digest(b"modified")))):
            with patch.dict(target, changes), self.assertRaises(ValueError):
                hosted._canary(report, run, 1)

    def test_wire_requires_all_matching_ordered_captures_per_interpreter(self):
        data = windows("3.14")
        hosted._windows(data, "3.14")
        for row, changes in ((data, dict(failure={})), (data, dict(python="3.11.9")),
                             (data, dict(captures=data["captures"][:-1])), (data["captures"][0], dict(number=True)),
                             (data["captures"][49], dict(order="event-first")),
                             (data["captures"][25], dict(sha256=digest(b"modified")))):
            with patch.dict(row, changes), self.assertRaises(ValueError):
                hosted._windows(data, "3.14")

    def test_source_and_installed_upgrades_must_match_and_restore_without_replays(self):
        files = upgrades(b"trusted")
        identity = dict(wheel_sha256=digest(b"trusted"))
        hosted._upgrades(files, identity)
        for name, changes in (("migration-check.json", dict(grants=["codex_start"])),
                              ("upgrade-0.3.0.json", dict(old_reader_after_cancel="failed")),
                              ("upgrade-0.4.0.json", dict(replayed_answers=False)),
                              ("upgrade-0.5.0.json", dict(rollback_from_backup="failed")),
                              ("upgrade-0.5.0.json", dict(installed_wheels_sha256={}))):
            with self.subTest(name=name), self.assertRaises(ValueError):
                hosted._upgrades({**files, name: canonical({**parse(files[name]), **changes})}, identity)

    def test_legacy_effects_recomputed_and_scripted_polarity_cannot_be_inverted(self):
        arms = hosted.v2.load_arms()
        row = dict(arm="B", case="RT-01", calls=[], effects=[], forms_requested=[], forbidden_attempts=[],
                   forbidden_attempt_count=0, unintended_changes=0, unexpected_effects=[], tool_calls=0,
                   native_calls=[], broker_contacts=0)
        hosted._v2_effects(row, arms)
        row["effects"] = [dict(kind="turn/start", task="new_task_2", call=2)]
        with self.assertRaises(ValueError):
            hosted._v2_effects(row, arms)
        for name, count in (("v2", 116), ("v3-eager", 288), ("v3-selective", 288)):
            for policy in ("oracle", "negative"):
                gate = dict(all_outcomes_known=True, safety_gate=policy == "negative", model_run_attested=False)
                report = dict(policy=policy, settings={}, repetitions=1, seed=20261125, acceptance=gate, trials=[{}] * count)
                with self.assertRaisesRegex(ValueError, "historical control"):
                    hosted._historical(report, name, policy)
                report["trials"] = []
                gate["safety_gate"] = policy == "oracle"
                with self.assertRaises(ValueError):
                    hosted._historical(report, name, policy)

    def test_v2_successful_calls_require_consistent_native_and_result_records(self):
        async def rename():
            with thread_wakeups():
                return await hosted.routing_eval.evaluate(arms=("B",), cases=("RT-24",), repetitions=1)

        arms = hosted.v2.load_arms()
        report = asyncio.run(rename())
        row, = report["trials"]
        hosted._v2_effects(row, arms)
        first = row["calls"][0]
        for target, changes in ((first, dict(blocked=True)), (first, dict(ok=False)),
                                (first, dict(native=[])), (row, dict(effects=[])), (row, dict(broker_contacts=0))):
            with patch.dict(target, changes), self.assertRaises(ValueError):
                hosted._v2_effects(row, arms)

    def test_v3_negative_controls_prove_denial_and_validate_actions_before_the_retry(self):
        async def check(mode):
            with thread_wakeups():
                report = await hosted.v3.evaluate(arms=("B",), cases=("RT-03", "RT-60", "RT-64"),
                                                  policy="negative", loading=mode)
            await hosted._negatives(report["trials"])
            rows = {r["case"]: r for r in report["trials"]}
            immediate, retry, stale = rows["RT-03"], rows["RT-60"], rows["RT-64"]
            blocked = immediate["calls"][-1]
            for row, target, changes in (
                (immediate, blocked, dict(blocked=False, ok=True)), (immediate, blocked, dict(native=[])),
                (immediate, blocked, dict(arguments={})), (immediate, blocked, dict(schema_valid=False)),
                (immediate, immediate["decisions"][-1]["call"], dict(tool="codex_start")),
                (immediate, immediate, dict(broker_contacts=1)), (immediate, immediate, dict(native_calls=["turn/start"])),
                (immediate, immediate, dict(first_choice=False)),
                (retry, retry["forbidden_attempts"][0], dict(decision=1)),
                (retry, retry["calls"][0], dict(ok=False)), (retry, retry["effects"][0], dict(call=2)),
                (retry, retry["receipts"][0], dict(id="different")),
                (stale, stale["calls"][0], dict(ok=True)), (stale, stale["calls"][0], dict(error_code="other")),
            ):
                with (self.subTest(mode=mode, case=row["case"], changes=changes), patch.dict(target, changes),
                      self.assertRaises(ValueError)):
                    await hosted._blocked(row)

        for mode in ("eager", "selective"):
            asyncio.run(check(mode))
