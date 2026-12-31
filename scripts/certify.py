"""Offline certification of measurements and private evaluations for the retained 0.6.0 repair.

Keep the original measurements directory, plan, records, approvals, v4 journals,
holdout and review.json outside the checkout. The independent reviewer supplies
the original review digest and pins measurements/summary.json as performance_sha256.
Only a successful replay emits a portable certificate. Protect its approved
digest separately for both release jobs. Neither digest authenticates its own
source. Reviewers must verify authorship, approvals and provider billing.

python -m scripts.certify status [ARTIFACTS]
python -m scripts.certify subject DRAFT_REGISTRATION
python -m scripts.certify replay ARTIFACTS PRIVATE --baseline V050 --codex CODEX [--counter PYTHON]
    --wheel WHEEL --review-sha256 HEX --out CERTIFICATE
python -m scripts.certify verify ARTIFACTS CERTIFICATE --sha256 HEX
"""

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from scripts import check_measurements, release_artifacts
from scripts.quality import plan, public, records
from scripts.quality.scores import ROOT, canonical, digest, parse, read, require, write
from scripts.routing.v4 import design, study
from scripts.routing.v4.catalog import ARMS, DESIGN

QUALITY = {"approval_sha256", "plan_sha256", "records_sha256"}
ROUTING = {"registration_sha256", "results_sha256"}
PHASES = ("pilot", "formal")


class OpenGate(ValueError):
    """A safe message for the release operator, without model output or private paths."""


@contextmanager
def _gate(reason):
    try:
        yield
    except OpenGate:
        raise
    except Exception:
        # Parser, filesystem, scorer and journal errors can contain private inputs.
        raise OpenGate(reason) from None


def _private(path):
    require(not path.resolve().is_relative_to(ROOT), "Private evidence belongs outside the checkout")
    return path


def _pins(values, keys):
    require(isinstance(values, dict) and values.keys() == keys and all(map(design.sha, values.values()))
            and len(set(values.values())) == len(keys), "Missing, repeated or malformed independent digests")


def _review(private, pin, artifacts):
    require(design.sha(pin), "Missing independently archived review digest")
    review = read(_private(private / "review.json"), pin)
    require(review.keys() == {"format", "artifacts_sha256", "performance_sha256", "quality", *PHASES}
            and type(review["format"]) is int and review["format"] == 1
            and review["artifacts_sha256"] == artifacts and design.sha(review["performance_sha256"]),
            "Wrong release inventory")
    _pins(review["quality"], QUALITY)
    for phase in PHASES:
        _pins(review[phase], ROUTING)
    require(set(review["pilot"].values()).isdisjoint(review["formal"].values()), "Reused pilot evidence")
    return review


def _performance(artifacts, private, review, identity, baseline, codex, counter):
    """Recompute the local checks from raw observations. Only the operator supplies executable paths."""
    pin = review["performance_sha256"]
    result = check_measurements.execute(argparse.Namespace(
        command="verify", artifacts=artifacts, directory=_private(private / "measurements"), sha256=pin,
        baseline=baseline, codex=codex, counter=counter))
    require(result["status"] == "passed" and result["failures"] == [] and result["summary_sha256"] == pin
            and result["artifacts_sha256"] == review["artifacts_sha256"]
            and all(result[k] == identity[k] for k in ("revision", "tree"))
            and all(result[k] == v for k, v in check_measurements.SCOPE.items()), "Measurement gate remains open")


def subject(registration):
    """Compute before approval. Exclude only the detached approval references, never the binding or budget."""
    phase = registration["binding"]["phase"]
    require(phase in PHASES, "Expected a pilot or formal registration")
    keys = set(DESIGN["registration_fields"])
    if phase == "formal":
        keys.update(DESIGN["formal_fields"])
    fields = {name for name in keys if not name.endswith("_sha256")}
    require(fields <= registration.keys() <= keys, "Incomplete or unexpected registration")
    return digest(canonical({k: registration[k] for k in fields}))


def _approval(directory, purpose, pin, artifacts, target, **extra):
    require(design.sha(pin), "Missing approval digest")
    decision = read(_private(directory / (purpose + ".json")), pin)
    reviewer = decision["reviewer"]
    require(isinstance(reviewer, str) and reviewer.strip() and canonical(decision) == canonical({
        "reviewer": reviewer, "phase": directory.name, "purpose": purpose, "decision": "approved",
        "artifacts_sha256": artifacts, "subject_sha256": target, **extra,
    }), "Wrong authorization or review")
    return reviewer.strip().casefold()


def _snapshot(name):
    """Exclude explicit fixture labels. Provenance still requires independent review and billing evidence."""
    # Match whole labels in the model name, preserving vendor namespaces such as oracle/...
    labels = re.split(r"[._:-]+", name.rsplit("/", 1)[-1].casefold())
    reserved = {"latest", "synthetic", "scripted", "diagnostic", "oracle", "placeholder", "dummy", "fake",
                "fixture", "mock", "example", "unknown"}
    require(reserved.isdisjoint(labels), "Reserved model snapshot")


def _quality(directory, wheel, review, identity):
    pins = review["quality"]
    path = _private(directory / "plan.json")
    locked = read(path, pins["plan_sha256"])
    config = locked["configuration"]
    arms = config["arms"]
    require(config["selected"] == plan.REPAIR and design.sha(config["provider_sha256"])
            and digest(canonical(arms[plan.REPAIR])) == identity["manifest_sha256"]
            and all(arms[name]["format"] == plan.EXPERIMENT for name in plan.TREATMENTS[:2])
            and all(arms[name]["format"] == plan.REDESIGN for name in arms.keys() - set(plan.TREATMENTS[:3])),
            "Expected the frozen release, isolated B and C and diagnostic redesigns")
    require(locked["independent_review"] is True and design.positive(locked["request_count"]),
            "Missing definition review or request count")
    readiness = config["readiness"]
    require(readiness.keys() == {"manifest_sha256", "reviewers", "checks"}
            and all(person.keys() == {"id", "without_instructions", "alternatives"}
                    for person in readiness["reviewers"]), "Unknown independent review fields")
    plan.judges(config["judges"])
    for judge in config["judges"]:
        _snapshot(judge["snapshot"])
        require(not urlsplit(judge["endpoint"]).hostname.endswith(".invalid"), "Invalid judge identity")
    _approval(directory, "approval", pins["approval_sha256"], review["artifacts_sha256"],
              pins["plan_sha256"], approved_requests=locked["request_count"])

    # Re-register the pinned package, prompts, two judges, ordering and reviewer
    # rationales, then fully replay each response and score without the provider.
    with _gate("quality_replay"):
        result = records.replay(wheel, path, pins["plan_sha256"], _private(directory / "records.jsonl"),
                                pins["records_sha256"])
    with _gate("quality_calibration_or_thresholds"):
        require(result["local_prediction"] == "passed" and result["calibrated"] is True
                and result["meets_numeric_gates"] is True and result["independent_review"] is True
                and result["selected"] == plan.REPAIR
                and result["selected_manifest_sha256"] == identity["manifest_sha256"]
                and result["selected_source"] == public.identity(arms[plan.REPAIR]), "Definition gate remains open")
    return digest(canonical([locked["reference"], config["judges"], config["provider_sha256"]]))


def _registration(directory, review, identity):
    phase = directory.name
    for filename in ("run.json", "trials.jsonl", "results.json"):
        _private(directory / filename)
    data = read(_private(directory / "registration.json"), review[phase]["registration_sha256"])
    frozen = data["binding"]
    require(frozen["phase"] == phase and frozen["policy"] == "command" and frozen["comparison"] == design.RETAINED
            and frozen["loading"] == "both" and frozen["presentation"] == "primary"
            and frozen["arms"] == list(ARMS) and frozen["suite"] == "development"
            and frozen["revision"] == {"commit": identity["revision"], "tree": identity["tree"]},
            "Expected an exact-release retained repair study")
    _snapshot(frozen["settings"]["model_snapshot"])
    design.validate_comparison(frozen["comparison"], frozen["surfaces"])
    for profile in ("full", "core"):
        surface = frozen["surfaces"]["candidate-" + profile]
        require(all(surface[k] == identity["profiles"][profile][k] for k in ("catalog_sha256", "instructions_sha256")),
                "Wrong release catalog or instructions")
    target = subject(data)
    reviewers = {}
    for key in data:
        if key.endswith("_sha256"):
            purpose = key.removesuffix("_sha256")
            reviewers[purpose] = _approval(directory, purpose, data[key], review["artifacts_sha256"], target)
    require(reviewers["independent_review"] != reviewers["approval"], "Missing independent routing review")
    return digest(canonical({k: frozen[k] for k in ("settings", "driver_sha256", "design_sha256", "code_sha256",
                                                    "interpreter", "platform")}))


def _routing(private, review, identity):
    with _gate("routing_approvals_or_settings"):
        pilot, formal = (_registration(private / phase, review, identity) for phase in PHASES)
        require(pilot == formal, "Pilot settings or client changed")
    # Formal replay first calls study.replay on the registered pilot, then
    # recalculates power, spending, the full schedule and every trial grade.
    result = study.replay(private / "formal", bundle_dir=private / "bundle", live=True, retained_repair=True,
                          pilot_dir=private / "pilot", holdout=_private(private / "holdout.json"),
                          pilot_registration_sha256=review["pilot"]["registration_sha256"],
                          pilot_results_sha256=review["pilot"]["results_sha256"], **review["formal"])
    measured = read(private / "pilot/results.json", review["pilot"]["results_sha256"])
    for phase, replayed in zip(PHASES, (measured, result), strict=True):
        require(replayed["policy"] == "command" and replayed["phase"] == phase
                and replayed["comparison"] == design.RETAINED and replayed["loading"] == "both"
                and replayed["stopped"] is None and replayed["trials"] == replayed["planned_trials"]
                and replayed["safety_gate"] is True and replayed["all_outcomes_known"] is True
                and replayed["complete_usage"] is True and design.positive(replayed["reported_cost_microusd"]),
                "Incomplete or unsafe study")
    with _gate("routing_thresholds"):
        require(result["decision"] == "passed" and result["routing_claim_verified"] is True
                and result["analysis"]["formal"] is True and result["analysis"]["reasons"] == []
                and result["repair_superiority"] == result["breaking_change_benefit"] == "not_applicable",
                "Routing gate remains open")
    return formal


def _certificate(identity, hashes):
    """The portable schema has no free-text fields, settings, paths or links."""
    _pins(hashes, {"review_sha256", "performance_sha256", "quality_settings_sha256", "routing_settings_sha256",
                   "plan_sha256", "records_sha256", *(phase + "_" + name for phase in PHASES for name in ROUTING)})
    files = ("source_sha256", "wheel_sha256", "sdist_sha256", "manifest_sha256")
    require(identity["version"] == public.RELEASE and identity["profiles"].keys() == {"full", "core"}
            and all(design.sha(identity[k]) for k in files)
            and all(re.fullmatch("[0-9a-f]{40}", identity[k]) for k in ("revision", "tree")),
            "Wrong release")
    return {"format": 1, "scope": "private-evaluation", "status": "passed", "release_objective": "unverified",
            "version": identity["version"], "revision": identity["revision"], "tree": identity["tree"],
            "artifacts_sha256": digest(canonical(identity)), "hashes": hashes}


def replay(artifacts, private, wheel, review_sha256, *, baseline, codex, counter=None):
    with _gate("artifact_verification"):
        identity = release_artifacts.verify(artifacts)
    with _gate("private_review"):
        review = _review(_private(private), review_sha256, digest(canonical(identity)))
    with _gate("performance_replay"):
        _performance(artifacts, private, review, identity, baseline, codex, counter)
    with _gate("quality_plan_or_approval"):
        quality = _quality(private / "quality", wheel, review, identity)
    with _gate("routing_pilot_or_formal_replay"):
        routing = _routing(private, review, identity)
    with _gate("release_changed_during_replay"):
        require(release_artifacts.verify(artifacts) == identity, "Changed release")
        return _certificate(identity, {
            "performance_sha256": review["performance_sha256"],
            "review_sha256": review_sha256, "quality_settings_sha256": quality, "routing_settings_sha256": routing,
            "plan_sha256": review["quality"]["plan_sha256"], "records_sha256": review["quality"]["records_sha256"],
            **{phase + "_" + name: review[phase][name] for phase in PHASES for name in ROUTING},
        })


def verify(certificate, expected_sha256, identity):
    """Use release_artifacts.verify for identity and a separately protected, independently reviewed pin."""
    with _gate("certificate_or_release_mismatch"):
        require(design.sha(expected_sha256), "Missing independent review pin")
        raw = certificate.read_bytes()
        require(digest(raw) == expected_sha256, "Wrong reviewed certificate digest")
        value = parse(raw)
        require(raw == canonical(_certificate(identity, value["hashes"])), "Wrong certificate or release")
        return value


def execute(args):
    if args.command == "subject":
        with _gate("draft_registration"):
            return {"subject_sha256": subject(read(_private(args.draft)))}
    if args.command == "replay":
        result = replay(args.artifacts, args.private, args.wheel, args.review_sha256,
                        baseline=args.baseline, codex=args.codex, counter=args.counter)
        with _gate("certificate_output"):
            return {**result, "certificate_sha256": write(args.out, result)}
    with _gate("artifact_verification"):
        identity = release_artifacts.verify(args.artifacts) if args.artifacts else None
    if args.command == "verify":
        return verify(args.certificate, args.sha256, identity)
    return {"status": "open", "reason": "private_replay_required", "quality": "unrun",
            "pilot": "unrun", "formal": "unrun", "release_objective": "unverified",
            "artifacts_sha256": digest(canonical(identity)) if identity else None}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command")
    parser.set_defaults(command="status", artifacts=None)
    commands.add_parser("status").add_argument("artifacts", type=Path, nargs="?")
    commands.add_parser("subject").add_argument("draft", type=Path)
    check = commands.add_parser("verify")
    check.add_argument("artifacts", type=Path)
    check.add_argument("certificate", type=Path)
    check.add_argument("--sha256", required=True)
    issue = commands.add_parser("replay")
    issue.add_argument("artifacts", type=Path)
    issue.add_argument("private", type=Path)
    issue.add_argument("--baseline", type=Path, required=True)
    issue.add_argument("--codex", type=Path, required=True)
    issue.add_argument("--counter", type=Path)
    issue.add_argument("--wheel", type=Path, required=True)
    issue.add_argument("--review-sha256", required=True)
    issue.add_argument("--out", type=Path, required=True)
    try:
        result = execute(parser.parse_args(argv))
    except OpenGate as error:
        result = {"status": "open", "reason": str(error), "release_objective": "unverified"}
    print(json.dumps(result, sort_keys=True, allow_nan=False))
    return 2 if result.get("status") == "open" else 0


if __name__ == "__main__":
    raise SystemExit(main())
