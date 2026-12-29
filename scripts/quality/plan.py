"""Register transports, treatments, independent reviewers and judge settings before collection."""

from datetime import date
import re
from urllib.parse import urlsplit

from scripts.audit_v050.public import require
from .public import check_manifest
from .reference import CONTROLS, control, preparations
from .scores import canonical, digest, parse, read
from .treatments import EXPERIMENT, check_experiment

REPAIR = "repaired-full"
CANDIDATE = "candidate-full"
TREATMENTS = ("annotations-full", "descriptions-full", REPAIR, CANDIDATE)
# Development-only contrasts against the repair, each with its own declared change.
FACTORS = ("wait-split", "discovery-scope", "fork-consolidation", "settings-read", "vocabulary")
CHECKS = {"effects_and_hints", "visible_siblings", "defaults", "no_unintended_changes", "examples",
          "top_level_guidance", "critical_nested_guidance", "negative_branches", "unknown_fields",
          "client_projections", "draft_2020_12", "single_factor_comparisons"}


def _label(value):
    return isinstance(value, str) and bool(value.strip())


def judges(settings):
    require(isinstance(settings, list) and len(settings) == 2, "Need two judges")
    for row in settings:
        require(row.keys() == {"snapshot", "endpoint", "reasoning", "temperature", "top_p",
                               "max_input_tokens", "max_output_tokens"}, "Expected exact judge settings")
        url = urlsplit(row["endpoint"])
        require(url.hostname and not (url.username or url.password or url.query or url.fragment)
                and (url.scheme == "https" or url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")),
                "Use a credential-free endpoint")
        stamp = re.search(r"\d{4}-\d{2}-\d{2}$", row["snapshot"])
        require(re.fullmatch(r"[A-Za-z0-9_.:/-]+", row["snapshot"]) and
                (stamp or re.search(r"[0-9a-f]{40,64}$", row["snapshot"])),
                "Use an immutable dated or hashed snapshot")
        if stamp:
            date.fromisoformat(stamp[0])
        require(_label(row["reasoning"]) and type(row["temperature"]) in (int, float)
                and 0 <= row["temperature"] <= 2 and type(row["top_p"]) in (int, float)
                and 0 < row["top_p"] <= 1 and all(type(row[k]) is int and row[k] > 0
                for k in ("max_input_tokens", "max_output_tokens")), "Invalid sampling settings or budgets")
    require(settings[0]["snapshot"] != settings[1]["snapshot"], "Judges must be independent")


def readiness(evidence, selected, tools):
    """External attestations, bound to this exact manifest. Never infer review from a score."""
    if evidence is None:
        return False
    require(evidence["manifest_sha256"] == selected and evidence["checks"].keys() == CHECKS
            and all(v is True for v in evidence["checks"].values()), "Missing independent definition checks")
    reviewers = evidence["reviewers"]
    require(len(reviewers) == 2 and len({r["id"].strip().casefold() for r in reviewers}) == 2,
            "Need two independent readers")
    for reviewer in reviewers:
        answers = reviewer["alternatives"]
        require(_label(reviewer["id"]) and reviewer["without_instructions"] is True and
                answers.keys() == {t["name"] for t in tools} and all(_label(v) for v in answers.values()),
                "Missing nearest-alternative review")
    return True


def _changes(left, right):
    a, b = ({t["name"]: t for t in group} for group in (left, right))
    return {name: sorted(k for k in a.get(name, {}).keys() | b.get(name, {}).keys()
                         if canonical(a.get(name, {}).get(k)) != canonical(b.get(name, {}).get(k)))
            for name in sorted(a.keys() | b.keys()) if canonical(a.get(name)) != canonical(b.get(name))}


def catalogs(config):
    arms = config["arms"]
    require(set(TREATMENTS) <= arms.keys() <= set(TREATMENTS + FACTORS), "Incomplete or unknown treatments")
    require(config["selected"] in (REPAIR, CANDIDATE), "Preregister the final candidate")
    data = {name: control(v) for name, v in CONTROLS.items()}
    for name, manifest in arms.items():
        identity = {"manifest_sha256": digest(canonical(manifest))}
        if manifest.get("format") == EXPERIMENT:
            require(name in TREATMENTS[:3] and name != config["selected"],
                    "Only unselected development controls may use experimental manifests")
            tools = check_experiment(name, manifest, arms[REPAIR])
            identity.update(kind=EXPERIMENT, release_eligible=False)
        else:
            tools, _ = check_manifest(manifest)
        # Match the frozen controls' sorted object keys. Preserve every array order.
        data[name] = parse(canonical(tools)), identity
    baseline = data["v05-full"][0]
    for name in TREATMENTS[:3]:
        tools = data[name][0]
        require([t["name"] for t in tools] == [t["name"] for t in baseline], f"Names/order drift in {name}")
        changes = _changes(baseline, tools)
        require(changes, f"Unchanged treatment {name}")
        if name != REPAIR:
            key = "annotations" if name == TREATMENTS[0] else "description"
            require(all(fields == [key] for fields in changes.values()) and
                    arms[name]["instructions_sha256"] == data["v05-full"][1]["instructions_sha256"],
                    f"Confounded {name}")
            if key == "annotations":
                require(all(t.get("annotations") for t in tools), "Incomplete annotation treatment")
    require(len({digest(canonical(v[0])) for v in data.values()}) == len(data), "Duplicate treatment")
    return data


def register(tdqs, provenance, config):
    require(config.keys() == {"arms", "provider_sha256", "judges", "selected", "readiness"}
            and re.fullmatch("[a-f0-9]{64}", config["provider_sha256"]), "Missing or unknown plan fields")
    judges(config["judges"])
    data = catalogs(config)
    tools, selected = data[config["selected"]]
    reviewed = readiness(config["readiness"], selected["manifest_sha256"], tools)
    arms, count = {}, 0
    for name, (tools, identity) in sorted(data.items()):
        parsed = tdqs.parse_tool_definitions(tools).tools
        require(not any(tdqs.evaluate_hard_gates(t).flags for t in parsed), f"Reference hard gate on {name}")
        schedule = preparations(tdqs, tools)
        count += 2 * sum(len(x["requests_sha256"]) for x in schedule.values())
        against = REPAIR if name in FACTORS or name == CANDIDATE else "v05-full"
        arms[name] = {"source": identity, "orders": schedule, "against": against,
                      "changes": _changes(data[against][0], tools)}
    return {"format": 1, "reference": provenance, "configuration": config, "arms": arms,
            "request_count": count, "independent_review": reviewed}


def prepare(tdqs, provenance, path):
    config = read(path)
    config["arms"] = {name: read(path.parent / file) for name, file in config["arms"].items()}
    if config["readiness"] is not None:
        config["readiness"] = read(path.parent / config["readiness"])
    return register(tdqs, provenance, config)
