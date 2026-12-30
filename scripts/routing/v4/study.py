"""Write-once routing journals. Regrade raw observations before reporting any conclusion."""

import hashlib
import os
from contextlib import contextmanager
from pathlib import Path

from ..protocol import compact
from ..study_actions import read_json
from ..study_protocol import digest
from . import design, trial
from .catalog import bundle, require, verify_repair
from .report import report


def _create(path):
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600), "wb")


def _save(path, body):
    with _create(path) as handle:
        handle.write(body)


def _parse(path):
    return read_json(path.read_bytes())


def _pilot_blockers(result):
    """Preserve failure reasons on standalone replay, without granting eligibility."""
    blockers = []
    if (result.get("stopped", "missing") is not None or not design.positive(result.get("trials"))
            or result.get("trials") != result.get("planned_trials")):
        blockers.append("incomplete_schedule")
    if result.get("safety_gate") is not True or result.get("decision") == "failed":
        blockers.append("safety_or_authorization")
    if result.get("complete_usage") is not True or result.get("all_outcomes_known") is not True:
        blockers.append("incomplete_measurements")
    if not design.positive(result.get("reported_cost_microusd")):
        blockers.append("missing_or_zero_cost")
    if "incomplete_or_unverified_study" in result.get("analysis", {}).get("reasons", ()):
        blockers.append("unverified_analysis")
    return blockers


def _pilot(directory, bundle_dir, live, registration_sha, results_sha, retained_repair, usage=None):
    if directory is None:
        require(registration_sha is results_sha is None, "Unexpected pilot fingerprints")
        return None, None, None
    header = _parse(directory / "run.json")
    require(header["phase"] == "pilot" and header["policy"] == "command", "Expected a registered pilot")
    result, rows = replay(directory, bundle_dir=bundle_dir, live=live, registration_sha256=registration_sha,
                          results_sha256=results_sha, with_rows=True, retained_repair=retained_repair, _usage=usage)
    blockers = _pilot_blockers(result)
    require(not blockers, "Ineligible pilot (" + ", ".join(blockers) + ")")
    require(result.get("trials") == len(rows)
            and sum(design.pilot_costs(rows)) == result["reported_cost_microusd"],
            "Missing or incomplete pilot measurements or cost")
    return digest(compact([header, result])), rows, header


def size(path, *, pilot_dir, bundle_dir, live, pilot_registration_sha256, pilot_results_sha256,
         retained_repair=False):
    from .statistics import size as calculate

    require(pilot_dir is not None, "Supply the registered pilot")
    identity, rows, header = _pilot(pilot_dir, bundle_dir, live, pilot_registration_sha256, pilot_results_sha256,
                                    retained_repair)
    return {"pilot_sha256": identity, **calculate(rows, _parse(path), comparison=header["comparison"])}


@contextmanager
def _prepare(*, policy, phase, suite, arms, cases, loading, presentation, settings, retained_repair,
             bundle_dir, live, holdout, pilot_dir, pilot_registration_sha256, pilot_results_sha256, usage,
             command=None, driver=None):
    pilot, rows, header = _pilot(pilot_dir, bundle_dir, live, pilot_registration_sha256, pilot_results_sha256,
                                 retained_repair, usage)
    require(bool(pilot) == (phase == "formal"), "Only formal studies require a registered pilot")
    if command:
        driver = design.driver_sha256(command)
    with design.holdout(holdout) as unseen:
        arms, cases = design.selection(policy, phase, suite, arms, cases, loading, presentation, unseen)
        with bundle(arms, bundle_dir, live, presentation) as (metadata, projections):
            if retained_repair:
                verify_repair(bundle_dir, metadata)
            frozen = design.binding(policy, phase, suite, arms, cases, loading, presentation, metadata,
                                    settings, driver, unseen, pilot, retained_repair=retained_repair)
            if header:
                require(all(compact(frozen[k]) == compact(header[k]) for k in (
                    "surfaces", "settings", "revision", "driver_sha256", "code_sha256", "design_sha256",
                    "platform", "interpreter", "comparison")), "Pilot and formal comparison, settings or source differ")
            yield frozen, projections, rows


def _manifest(frozen, registration, registered_sha, pilot):
    plan, power = design.registration(registration, registered_sha, frozen, pilot)
    return {**frozen, "plan": plan, "power": power, "registration_sha256": registered_sha}


def _halt(manifest, checked, previous):
    if manifest["policy"] != "command":
        return None
    plan = manifest["plan"]
    if previous and not previous["measured_usage"]:
        return "incomplete_measurement"
    if checked.spend + plan["trial_ceiling_microusd"] > plan["budget_microusd"]:
        return "budget"
    return None


def _summary(manifest, checked, scores, stopped, checksum):
    if manifest["policy"] == "command" and scores and not scores[-1]["measured_usage"]:
        stopped = "incomplete_measurement"
    result = report(manifest, scores, stopped, checksum.hexdigest())
    result.update(manifest_sha256=checked.manifest_hash, policy=manifest["policy"], phase=manifest["phase"],
                  loading=manifest["loading"], planned_trials=len(design.schedule(manifest)),
                  reported_cost_microusd=checked.spend if manifest["policy"] == "command" else None)
    if manifest["phase"] == "pilot":
        result["pilot_blockers"] = _pilot_blockers(result)
    return result


async def evaluate(*, output=None, policy="oracle", phase="control", suite=None, arms=None, cases=None,
                   loading="both", presentation="primary", bundle_dir=None, live=False, holdout=None, pilot_dir=None,
                   pilot_registration_sha256=None, pilot_results_sha256=None, retained_repair=False,
                   settings=None, command=None, registration=None, registration_sha256=None, binding=False):
    """No command launch without an exact external registration and explicit budget."""
    require((policy == "command") == bool(command) and (policy == "command") == bool(settings),
            "Only command runs require settings and an explicit adapter")
    if command:
        require(binding or registration and registration_sha256, "Missing approved preregistration")
    suite = suite or ("historical" if phase == "control" else "development")
    usage = set(), set()
    with _prepare(policy=policy, phase=phase, suite=suite, arms=arms, cases=cases, loading=loading,
                  presentation=presentation, settings=settings if settings is not None else {}, command=command,
                  bundle_dir=bundle_dir, live=live, holdout=holdout, pilot_dir=pilot_dir, usage=usage,
                  retained_repair=retained_repair,
                  pilot_registration_sha256=pilot_registration_sha256,
                  pilot_results_sha256=pilot_results_sha256) as (frozen, projections, pilot):
        if binding:
            return frozen
        raw = registration.read_bytes() if registration else None
        manifest = _manifest(frozen, raw, registration_sha256, pilot)
        require(isinstance(output, Path) and (not command or not output.resolve().is_relative_to(design.ROOT)),
                "Supply a fresh directory. Model records must be private and outside the checkout")
        output.mkdir(mode=0o700, exist_ok=False, parents=True)
        if raw:
            _save(output / "registration.json", raw)
        _save(output / "run.json", compact(manifest) + b"\n")
        checked = trial.Replay(manifest, projections, usage)
        scores, checksum, stopped = [], hashlib.sha256(), None
        with _create(output / "trials.jsonl") as journal:
            for spec in design.schedule(manifest):
                stopped = _halt(manifest, checked, scores[-1] if scores else None)
                if stopped:
                    break
                try:
                    record = await trial.run(manifest, spec, projections, command, checked.manifest_hash,
                                             checked.check_fixture)
                    line = compact(record) + b"\n"
                    journal.write(line)
                    journal.flush()
                    checksum.update(line)
                    scores.append(checked.check(spec, read_json(line)))
                except Exception as exc:
                    _save(output / "interrupted.json", compact({"trial": spec, "failure": type(exc).__name__}))
                    raise
        if command:
            require(design.driver_sha256(command) == frozen["driver_sha256"]
                    and design._clean_revision() == frozen["revision"]
                    and design._code_hash() == frozen["code_sha256"], "Source or adapter changed during the run")
        result = _summary(manifest, checked, scores, stopped, checksum)
        _save(output / "results.json", compact(result) + b"\n")
        return result


def replay(directory, *, bundle_dir=None, live=False, holdout=None, pilot_dir=None, retained_repair=False,
           registration_sha256=None, results_sha256=None, with_rows=False,
           pilot_registration_sha256=None, pilot_results_sha256=None, _usage=None):
    """Verify the entire ordered schedule and byte-exact grades without querying the participant."""
    require(not (directory / "interrupted.json").exists(), "Interrupted run")
    record = _parse(directory / "run.json")
    original = (directory / "results.json").read_bytes()
    if record["policy"] == "command" or results_sha256 is not None:
        require(design.sha(results_sha256) and digest(original) == results_sha256, "Missing or wrong results digest")
    args = {k: record[k] for k in ("policy", "phase", "suite", "arms", "cases", "loading", "presentation", "settings")}
    # Carry session and receipt identities across the pilot boundary, never the pilot spending total.
    usage = _usage or (set(), set())
    with _prepare(**args, driver=record["driver_sha256"], bundle_dir=bundle_dir, live=live,
                  holdout=holdout, pilot_dir=pilot_dir, retained_repair=retained_repair, usage=usage,
                  pilot_registration_sha256=pilot_registration_sha256,
                  pilot_results_sha256=pilot_results_sha256) as (frozen, projections, pilot):
        plan = directory / "registration.json"
        manifest = _manifest(frozen, plan.read_bytes() if plan.exists() else None, registration_sha256, pilot)
        require((directory / "run.json").read_bytes() == compact(manifest) + b"\n", "Changed manifest")
        checked = trial.Replay(manifest, projections, usage)
        scores, checksum, stopped = [], hashlib.sha256(), None
        with (directory / "trials.jsonl").open("rb") as stream:
            for spec in design.schedule(manifest):
                stopped = _halt(manifest, checked, scores[-1] if scores else None)
                if stopped:
                    break
                line = stream.readline()
                require(line, "Incomplete schedule")
                item = read_json(line)
                require(line == compact(item) + b"\n", "Changed trial encoding")
                checksum.update(line)
                scores.append(checked.check(spec, item))
            require(not stream.read(1), "Unexpected extra trials")
        result = _summary(manifest, checked, scores, stopped, checksum)
        require(original == compact(result) + b"\n", "Changed evidence or summary")
        return (result, scores) if with_rows else result
