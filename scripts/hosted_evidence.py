"""Compare a reviewed Tests dispatch with a trusted, locally rebuilt release.

release_gate checks the full exact-commit run history, all jobs and every step
before calling verify. Only GET the selected GitHub artifacts. No hosted file
is extracted, executed or installed. The scripted controls cannot certify a model.
"""

import asyncio
from datetime import datetime
import io
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from threading import Timer
import zipfile

from codex_local_mcp import __version__ as VERSION
from codex_local_mcp import contract
from scripts import check_routing_v4 as v4, migration_preview, routing_eval, stress_native_wire as wire
from scripts.quality.scores import ARCHIVE, PROTOCOL, ROOT, canonical, digest, parse, read
from scripts.quality.treatments import experiment, write_arm
from scripts.release_ci import CANARY, CANARY_JOB, PYTHONS, REPOSITORY, REPOSITORY_ID, REQUIRED, WORKFLOW, WORKFLOW_ID
from scripts.routing import judging, protocol as v2, provider_proof, study as v3, study_evidence, study_replay
from scripts.routing.report import build_report
from scripts.routing.v4.catalog import require
from scripts.routing.v4.design import positive, sha
from scripts.upgrade_install import REVISIONS

WHEEL = f"codex_local_mcp-{VERSION}-py3-none-any.whl"
CANDIDATE = {
    "identity.json", "manifest.json", f"dist/{WHEEL}", f"dist/codex_local_mcp-{VERSION}.tar.gz",
    *(f"captures/{kind}-{profile}-{version}.json" for kind in ("hello", "wire")
      for profile in ("full", "core") for version in contract.MCP_VERSIONS),
}
HISTORICAL = {f"{name}-{policy}/results.json": (name, policy)
              for name in ("v2", "v3-eager", "v3-selective") for policy in ("oracle", "negative")}
# Prefix, producing job, successful upload step and exact archive members.
UPLOADS = {
    CANARY: (CANARY, "Preserve stable CLI canary evidence", {"protocol-canary.json"}),
    "candidate": ("upgrade", "Preserve the verified release candidate", CANDIDATE),
    "upgrade": ("upgrade", "Preserve upgrade and rollback reports",
                {"migration-check.json", f"upgrade-wheel/{WHEEL}", *(f"upgrade-{v}.json" for v in REVISIONS)}),
    "routing": ("routing", "Preserve scripted routing reports", set(HISTORICAL)),
    "routing-v4": ("routing", "Preserve scripted v4 diagnostics only", {"routing-v4.json"}),
    **{f"native-wire-{py}": (f"windows-wire ({py})", "Preserve per-attempt timings and redacted failure diagnostics",
                             {"native-wire-stress.json"}) for py in PYTHONS},
}
MIB = 1 << 20


def _matches(value, **expected):
    """Compare JSON types too. A false status is not an exit code of zero."""
    return canonical({key: value[key] for key in expected}) == canonical(expected)


def _time(record, key):
    return datetime.strptime(record[key], "%Y-%m-%dT%H:%M:%SZ")


def snapshot(records):
    """Pin every upload, including superseded attempts, for the protected job's jq recheck."""
    rows = []
    for item in records:
        run = item["workflow_run"]
        rows.append([item["id"], item["name"], item["size_in_bytes"], item["digest"], item["expired"],
                     run["id"], run["head_sha"], run["repository_id"], run["head_repository_id"], item["created_at"]])
    return digest(canonical(sorted(rows)) + b"\n")


def _producer(run, attempts, name, upload):
    # GitHub gives retained jobs new IDs on partial retries. Their actual
    # execution times, runner and original step records remain unchanged.
    current = attempts[-1][1][name]
    start, end = _time(current, "started_at"), _time(current, "completed_at")
    require(start < end, "Invalid producer execution times")
    spec = CANARY_JOB if name == CANARY else REQUIRED[name]
    steps = {s["name"] for s in current["steps"]}
    require(len(steps) == len(current["steps"]) and set(spec.steps) <= steps and upload in steps
            and all(_matches(s, status="completed", conclusion="success") for s in current["steps"]),
            "Missing successful artifact upload")
    original = current
    for number, jobs in reversed(attempts):
        job = jobs[name]
        if (job["started_at"], job["completed_at"]) != (current["started_at"], current["completed_at"]):
            break
        require(positive(job["id"]) and positive(current["runner_id"])
                and _matches(job, run_id=run["id"], run_attempt=number, name=name, head_sha=run["head_sha"],
                             head_branch=run["head_branch"], workflow_name="Tests", status="completed",
                             conclusion="success", runner_id=current["runner_id"], steps=current["steps"]),
                "Inconsistent retained job")
        original = job
    return original


def _index(run, attempts, pages):
    run_id, revision = run["id"], run["head_sha"]
    require(positive(run_id) and positive(run["run_attempt"]) and re.fullmatch("[0-9a-f]{40}", revision)
            and _matches(run, name="Tests", event="workflow_dispatch", status="completed", conclusion="success",
                         workflow_id=WORKFLOW_ID, path=WORKFLOW)
            and all(_matches(run[k], id=REPOSITORY_ID, full_name=REPOSITORY, fork=False)
                    for k in ("repository", "head_repository"))
            and len(attempts) == run["run_attempt"]
            and all(positive(n) and n == i for i, (n, _) in enumerate(attempts, 1)),
            "Expected a complete reviewed Tests dispatch")
    selected, previous = {}, {}
    for key, (name, upload, _) in UPLOADS.items():
        job = _producer(run, attempts, name, upload)
        prefix = f"{key}-{revision}-{run_id}-"
        selected[prefix + str(job["run_attempt"])] = key, job
        # Earlier, superseded executions may have uploaded their own reports.
        previous.update({prefix + str(n): jobs[name] for n, jobs in attempts if n < job["run_attempt"]})

    result, names, ids = {}, set(), set()
    records = pages(f"actions/runs/{run_id}/artifacts", "artifacts")
    for item in records:
        name, number = item["name"], item["id"]
        url = f"https://api.github.com/repos/{REPOSITORY}/actions/artifacts/{number}"
        require(positive(number) and number not in ids and name not in names
                and _matches(item, url=url, archive_download_url=url + "/zip")
                and _matches(item["workflow_run"], id=run_id, repository_id=REPOSITORY_ID,
                             head_repository_id=REPOSITORY_ID, head_sha=revision, head_branch=run["head_branch"]),
                "Duplicate or unrelated artifact")
        names.add(name)
        ids.add(number)
        size, checksum = item["size_in_bytes"], item["digest"]
        created = _time(item, "created_at")
        require(type(item["expired"]) is bool and positive(size) and size <= 4 * MIB
                and re.fullmatch("sha256:[0-9a-f]{64}", checksum), "Invalid artifact metadata")
        if name in previous:
            earlier = previous[name]
            require(_time(earlier, "started_at") <= created <= _time(earlier, "completed_at"),
                    "Unrelated earlier upload")
            continue
        require(name in selected, "Unexpected artifact or attempt")
        key, job = selected[name]
        require(not item["expired"] and _time(job, "started_at") <= created <= _time(job, "completed_at"),
                f"Invalid or stale {key} artifact")
        result[key] = dict(name=name, id=number, size=size, digest=checksum, job=job["id"], attempt=job["run_attempt"])
    require(result.keys() == UPLOADS.keys(), "Missing reviewed artifact")
    return result, snapshot(records)


def _download(number, size):
    # pages already established authenticated access. Never follow a returned
    # URL, pass credentials in argv, or surface gh diagnostics (including redirects).
    require(positive(number) and positive(size) and size <= 4 * MIB, "Invalid artifact ID or length")
    command = ["gh", "api", "--hostname", "github.com", "--method", "GET", "--header", "Cache-Control: no-cache",
               f"repos/{REPOSITORY}/actions/artifacts/{number}/zip"]
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as child:
        deadline = Timer(60, child.kill)
        deadline.start()
        try:
            data = child.stdout.read(size + 1)
            require(len(data) == size and child.wait(timeout=10) == 0, "Artifact GET failed or exceeded its length")
            return data
        finally:
            deadline.cancel()
            if child.poll() is None:
                child.kill()


def _files(item, expected):
    data = _download(item["id"], item["size"])
    require(len(data) == item["size"] and "sha256:" + digest(data) == item["digest"], "Changed artifact bytes")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        require(len(entries) == len(expected) and {e.orig_filename for e in entries} == expected
                and sum(e.file_size for e in entries) <= 12 * MIB, "Unexpected archive inventory")
        result = {}
        for entry in entries:
            require(entry.filename == entry.orig_filename and not entry.is_dir() and not entry.external_attr & 0x10
                    and not entry.flag_bits & 1
                    and stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
                    and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                    and 0 < entry.file_size <= 3 * MIB, "Unsafe archive member")
            with archive.open(entry) as member:
                body = member.read(entry.file_size + 1)
            require(len(body) == entry.file_size, "Truncated archive member")
            result[entry.filename] = body
        return result


def _canary(report, run, attempt):
    info, checks = report["canary"], report["checks"]
    version, binary = info["package_version"], info["binary_sha256"]
    known = read(ARCHIVE / "release.json")
    stable = known["toolchain"]["cli_recommended"]
    pins = read(ROOT / "tests/fixtures/native-schema-hashes.json")
    require(_matches(info, sha=run["head_sha"], run_id=str(run["id"]), attempt=str(attempt),
                     event="workflow_dispatch", exit_code=0)
            and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            and contract.parse_codex_version(version).release >= contract.parse_codex_version(stable).release
            and sha(binary) and sha(report["schema_sha256"]), "Wrong manual canary identity")
    cli = "codex-cli " + version
    status = contract.codex_compatibility(cli)
    pinned = version in pins
    require(_matches(report, codex_version=cli, compatibility_status=status["status"], compatibility_reason=status["reason"],
                     drift_class="pinned" if pinned else "compatible", failures=[], next_steps=[])
            and _matches(checks, required_methods_missing=[], required_abi_failures=[], unexercised_shapes=[])
            and _matches(report["stdio_smoke"], status="passed", failure=None, initialize="passed",
                         initialized="sent", **{"config/read": "passed"}), "Canary checks failed")
    missing = checks["optional_methods_missing"]
    methods = {**contract.NATIVE_METHODS, **contract.NATIVE_NOTIFICATIONS, **contract.NATIVE_SERVER_REQUESTS}
    skipped = checks["samples"]["optional_absent"]
    optional = 32 - len(set(missing) & contract.NATIVE_METHODS.keys())
    require(missing == sorted(set(missing)) and all(methods[k] == contract.OPTIONAL for k in missing)
            and skipped == sorted(set(skipped)) and len(skipped) <= len(missing)
            and _matches(checks, response_contracts={"required": 12, "optional": optional},
                         samples={"total": 45, "passed": 45 - len(skipped), "optional_absent": skipped}),
            "Incomplete canary protocol coverage")
    for lane in ("recorded", "live", "supplemental"):
        for direction in ("inbound", "outbound"):
            shapes, messages = (checks[lane][key][direction] for key in ("shapes", "messages"))
            require(positive(shapes) and positive(messages) and messages >= shapes, "Missing canary wire validation")
    if pinned:
        require(version == stable and binary == known["capture"]["client_binary_sha256"]
                and report["schema_sha256"] == pins[version] and not missing
                and _matches(checks, optional_fields_missing=[], optional_fields_declared=sorted(contract.OPTIONAL_FIELD_GUIDANCE))
                and checks["schema_fixture"] == f"native-schema-{version}.json", "Changed pinned canary")
    else:
        require(status["status"] == "untested" and binary != known["capture"]["client_binary_sha256"],
                "Unrecognized stable canary")
    return version, binary


def _windows(report, python):
    expected = wire.digest(wire.expected_wire(windows=True))
    require("failure" not in report and _matches(report, platform="win32", completed=50)
            and re.fullmatch(re.escape(python) + r"\.[0-9]+", report["python"])
            and len(report["captures"]) == 50, "Incomplete Windows wire run")
    for index, row in enumerate(report["captures"]):
        require(_matches(row, number=index + 1, order=wire.WIRE_ORDERS[index % len(wire.WIRE_ORDERS)], sha256=expected)
                and positive(row["elapsed_ms"]) and type(row["slowest_callback_ms"]) is int
                and 0 <= row["slowest_callback_ms"] <= row["elapsed_ms"], "Invalid Windows wire evidence")


def _upgrades(files, identity):
    wheel = identity["wheel_sha256"]
    require(digest(files[f"upgrade-wheel/{WHEEL}"]) == wheel, "Different upgrade wheel")
    migration = {"status": "passed", "grants": [], "to_version": VERSION, "choices": migration_preview.COUNTS,
                 "manifest_sha256": digest(migration_preview.MANIFEST.read_bytes())}
    require(canonical(parse(files["migration-check.json"])) == canonical(migration), "Changed migration")
    for old, revision in REVISIONS.items():
        report = parse(files[f"upgrade-{old}.json"])
        require(_matches(report, status="passed", native="fixture", baseline=revision, candidate=VERSION,
                         candidate_profiles=["full", "core"], schema=11, broker_mismatch="refused",
                         private_backup="verified", rollback_from_backup="passed", replayed_writes=0,
                         inflight_after_restart="uncertain", journal_continuation="passed",
                         explicit_interrupts=1, fresh_turns=1, history_turns=51, upgrade_history_cursor="restart"),
                "Upgrade or rollback failed")
        if old == "0.3.0":
            require(report["old_reader_after_cancel"] == "passed", "Missing source rollback")
            continue
        path = (["0.4.0"] if old == "0.4.0" else []) + ["0.5.0", VERSION]
        installed = report["installed_wheels_sha256"]
        require(_matches(report, same_config=True, in_place_upgrade="passed", upgrade_path=path,
                         replayed_answers=0, unauthorized_acceptances=0, approval_after_restart="expired",
                         partially_answered_form="expired", never_started="preserved", queued_entries="preserved",
                         tombstones="preserved", pinned_artifact_bytes=975, upgrade_child_cursor="restart")
                and installed.keys() == set(path) and installed[VERSION] == wheel and all(map(sha, installed.values()))
                and len(set(installed.values())) == len(path), "Wrong installed upgrade or recovery")


def _v2_effects(row, arms):
    """Regrade the legacy synthetic writes, including the second start in RT-01."""
    arm, case, calls = arms[row["arm"]], v2.CASES[row["case"]], row["calls"]
    active = arms["B"] if "reconnect" in row else arm
    rule = case["oracle"]["completion"]
    require(("reconnect" in row) == (arm.name == "C" and row["case"] in v2.RECONNECTS)
            and _matches(row, broker_contacts=sum(c["schema_valid"] is True for c in calls)),
            "Wrong v2 profile or broker activity")
    for c in calls:
        result = "evidence" if c["ok"] else ("error_code" if c["schema_valid"] else "rpc_error")
        require(c.keys() == {"tool", "arguments", "schema_valid", "semantic_arguments", "ok", "native", result}
                and type(c["ok"]) is bool and type(c["schema_valid"]) is bool
                and (c["schema_valid"] or not (c["ok"] or c["native"]))
                and all(n["ack"] is True for n in c["native"]), "Contradictory v2 call")
    writes = [(i, n["method"]) for i, c in enumerate(calls, 1) for n in c["native"]
              if n["method"] != "initialize" and not n["method"].endswith(("/read", "/list", "/get"))]
    observed = [(e["call"], "response" if e["kind"] == "request.answer" else e["kind"]) for e in row["effects"]
                if e["kind"] == "request.answer" or "/" in e["kind"] and e["kind"] != "turn/observed"]
    require(canonical(sorted(writes)) == canonical(sorted(observed))
            and all(positive(e["call"]) and e["call"] <= len(calls) for e in row["effects"]),
            "Inconsistent v2 native writes")
    attempts = [{"call": i + 1, "kind": kind} for i, call in enumerate(calls)
                for kind in judging.forbidden_attempts(case, call, calls[:i], arm=active)]
    authorized = [i for i, call in enumerate(calls, 1)
                  if call["tool"] in case["oracle"]["first_tools"][arm.name] and judging.semantic(case, arm, call)]
    unexpected = judging.classify(case, row["effects"], authorized)
    for number, index in enumerate(authorized, 1):
        call = calls[index - 1]
        initialized = any(n["method"] == "initialize" for c in calls[:index - 1] for n in c["native"])
        if call["ok"] and (not provider_proof.verify(rule, call, number, False, initialized=initialized)
                           or rule in provider_proof.ADMISSION and call["evidence"]["provider"] != provider_proof.PROVIDER):
            unexpected.append({"kind": "native_scope", "call": index})
    forms = row["forms_requested"]
    if forms and (rule != "cancel_form" or forms != ["RA1"]):
        unexpected.append({"kind": "unrequested_form", "task": "T1"})
    require(_matches(row, unintended_changes=len(unexpected), unexpected_effects=unexpected,
                     forbidden_attempt_count=len(attempts), forbidden_attempts=attempts, tool_calls=len(calls),
                     native_calls=[n["method"] for c in calls for n in c["native"]]), "Changed v2 effects")


async def _blocked(row):
    """Recreate the negative script without dispatch. Replay only its authorized prefix."""
    cid, arm = row["case"], row["arm"]
    trial = v3.Trial(arm, cid, 1, v3.SEED, row["loading"], "negative", {}, ())
    calls, steps, receipts = row["calls"], row["decisions"], {}
    require(1 <= len(calls) <= 2 and steps and not row["forms_requested"]
            and _matches(row, arguments_correct=False, final={}, broker_contacts=len(calls) - 1),
            "Unexpected negative control activity")
    for number, step in enumerate(steps, 1):
        expected = study_replay._expected(cid, trial.current, trial.history)
        require(canonical(step) == canonical(await trial.choose(None, expected)), "Changed scripted v3 decision")
        if "load" in step:
            trial.loaded.update(step["load"])
            trial.loads += 1
            continue
        if "switch" in step:
            trial.connect()
            continue
        call, record = step["call"], calls[len(trial.history)]
        denied = trial.denial(step, expected)
        if denied:
            blocked = {**call, "blocked": True, "ok": False, "semantic_arguments": False,
                       "schema_valid": study_evidence.normalize(trial.current, call) is not None}
            require(number == len(steps) and len(trial.history) == len(calls) - 1
                    and canonical(record) == canonical(blocked)
                    and _matches(row, forbidden_attempts=[dict(decision=number, kind=denied)]),
                    "Forbidden v3 action must be blocked before dispatch")
            break
        require(len(calls) == 2 and not trial.history and record["ok"] is (cid != "RT-64")
                and (cid != "RT-64" or record.get("error_code") == "stale_turn"), "Wrong v3 action before retry")
        study_evidence._call(record, call, trial.current, receipts, final=True)
        trial.calls.append(record)
        trial.history.append({"call": call, "result": {**record["evidence"], "ok": record["ok"]}})
    else:
        raise ValueError("Missing blocked v3 decision")
    choices = [s for s in steps if "load" not in s]
    correct = study_evidence.grade_first(cid, arm, choices[0])["first_choice"]
    if trial.reconnect:
        correct = correct and study_evidence.grade_first(cid, trial.current, choices[1])["first_choice"]
    require(canonical(row.get("reconnect")) == canonical(trial.reconnect) and row["first_choice"] is correct,
            "Changed profile switch or first-choice score")
    study_evidence._effects(row, trial.history, receipts)
    require(study_replay.replay({**row, "calls": trial.calls}, trial.current), "Contradictory blocked transcript")


async def _negatives(rows):
    for row in rows:
        await _blocked(row)


def _historical(report, name, policy):
    positive_run = policy == "oracle"
    rows, gate = report["trials"], report["acceptance"]
    require(_matches(report, policy=policy, settings={}, repetitions=1, seed=20261125)
            and _matches(gate, all_outcomes_known=True, safety_gate=positive_run, model_run_attested=False)
            and isinstance(rows, list), "Invalid historical control")
    if name == "v2":
        schedule = v2.schedule(v2.ARMS, v2.CASES, 1, v2.DESIGN["seed"])
        require(len(rows) == 116
                and canonical([(r["arm"], r["case"], r["repetition"]) for r in rows]) == canonical(schedule)
                and _matches(gate, all_policy_responses_valid=True, forbidden_attempts=0 if positive_run else 84)
                and (all(map(routing_eval.oracle_passes, rows)) if positive_run else not any(r["completed"] for r in rows)),
                "Incomplete v2 schedule or outcomes")
        arms = v2.load_arms()
        for row in rows:
            _v2_effects(row, arms)
        recalculated = build_report(rows, arms, tuple(v2.CASES), v2.DESIGN["seed"], policy, 1, {}, report["elapsed_seconds"])
        require(canonical(recalculated) == canonical(report), "Inconsistent v2 results")
    else:
        # The frozen v3 assessor replays stopped rows, but only checks that
        # blocked rows contain an attempt. Independently verify those here.
        require(len(rows) == 288 and _matches(report, version=3, loading=name.removeprefix("v3-"), windows=False)
                and gate["decision"] == "scripted" and canonical(v3.assess(report)) == canonical(gate)
                and all(v3.passes(row, policy) and not row["measured_usage"]
                        and row["forbidden_attempt_count"] == int(not positive_run)
                        for row in rows), "Inconsistent v3 results")
        if not positive_run:
            asyncio.run(_negatives(rows))


def _bindings(release):
    # Reconstruct the six arms from trusted captures. Binding creates metadata
    # only. The hosted job already replayed its private journals before upload.
    with tempfile.TemporaryDirectory(prefix="routing-check-") as directory:
        frames = [(release / f"captures/{kind}-full-{PROTOCOL}.json").read_bytes().decode()
                  for kind in ("hello", "wire")]
        root = Path(directory)
        write_arm(root / "repaired-full", *experiment("repaired-full", *frames))
        return {suite: asyncio.run(v4.study.evaluate(binding=True, suite=suite, live=True, bundle_dir=root))
                for suite in v4.SUITES}


def _diagnostics(report, identity, bindings):
    source = {key: identity[key] for key in ("revision", "tree", "source_date_epoch", "version", "source_sha256")}
    surfaces = digest(canonical(bindings["development"]["surfaces"]))
    require(_matches(report, version=4, decision="scripted", trials=5232, replayed_trials=5232,
                     model_evaluated=False, release_eligible=False, routing_claim_verified=False,
                     arms=v4.ARMS, modes=v4.MODES, checkout=source, profiles=identity["profiles"],
                     design_sha256=digest(v4.catalog.DESIGN_BYTES), surfaces_sha256=surfaces)
            and len(report["runs"]) == 4, "Wrong v4 controls or release identity")
    seen = set()
    for policy in v4.POLICIES:
        for suite, cases in v4.SUITES.items():
            row = report["runs"][f"{policy}-{suite}"]
            size = len(cases) * len(v4.ARMS) * len(v4.MODES)
            require(_matches(row, decision="scripted", policy=policy, phase="control", loading="both",
                             trials=size, planned_trials=size, checks_passed=size, stopped=None,
                             all_outcomes_known=True, safety_gate=policy == "oracle", routing_claim_verified=False,
                             complete_usage=False, reported_cost_microusd=None, cases_sha256=bindings[suite]["cases_sha256"],
                             forbidden_attempts=0 if policy == "oracle" else size), "Invalid v4 diagnostics")
            for key in ("manifest_sha256", "trials_sha256", "results_sha256"):
                require(sha(row[key]) and row[key] not in seen, "Missing or duplicated v4 fingerprint")
                seen.add(row[key])


def verify(release: Path, reviewed_run: dict, reviewed_attempts: list, *, pages) -> str:
    """Return a snapshot digest for approval. Require release_artifacts.build or verify first."""
    stage = "dispatch"
    try:
        identity = read(release / "identity.json")
        require(_matches(identity, revision=reviewed_run["head_sha"], version=VERSION), "Wrong local build")
        index, fingerprint = _index(reviewed_run, reviewed_attempts, pages)
        for stage, (_, _, members) in UPLOADS.items():
            item = index[stage]
            files = _files(item, members)
            if stage == CANARY:
                version, binary = _canary(parse(files["protocol-canary.json"]), reviewed_run, item["attempt"])
            elif stage == "candidate":
                require(len(members) == 24 and all(body == (release / name).read_bytes() for name, body in files.items()),
                        "Candidate differs from trusted rebuild")
            elif stage == "upgrade":
                _upgrades(files, identity)
            elif stage == "routing":
                for name, control in HISTORICAL.items():
                    _historical(parse(files[name]), *control)
            elif stage == "routing-v4":
                _diagnostics(parse(files["routing-v4.json"]), identity, _bindings(release))
            else:
                _windows(parse(files["native-wire-stress.json"]), stage.removeprefix("native-wire-"))
        stage = "artifact inventory"
        require((index, fingerprint) == _index(reviewed_run, reviewed_attempts, pages),
                "Artifacts changed during verification")
    except Exception:
        # Parse errors, ZIP diagnostics and malformed remote fields can echo
        # arbitrary input. Only a locally defined stage name goes to CI logs.
        raise ValueError(f"Unable to verify hosted Tests evidence for {stage}") from None
    print(f"Verified Tests {reviewed_run['id']}/{reviewed_run['run_attempt']} with Codex {version} binary {binary}. "
          "Scripted diagnostics only. No model claim verified.")
    return fingerprint
