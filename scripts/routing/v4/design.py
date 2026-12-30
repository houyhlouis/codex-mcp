"""Validate the preregistration, independent sampling frame and locked driver."""

import hashlib
import math
import platform
import random
import re
import subprocess
import unicodedata
from collections import Counter
from contextlib import contextmanager
from datetime import date

from .. import protocol as v2
from ..study_actions import read_json
from ..study_protocol import digest
from . import gold, mapping, variants
from .catalog import ARMS, DATA, DESIGN, DESIGN_BYTES, HISTORICAL, SEED, require

ROOT = DATA.parents[2]
MODES = (*DESIGN["loading"], "both")
PHASES = ("control", "pilot", "formal", "diagnostic")
UNAVAILABLE = frozenset(("profiles_disabled", "reload_disabled", "limits_disabled"))
RETAINED = "retained-repair"
REDESIGN = "redesign"


def sha(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value)) and len(set(value)) > 1


def positive(value):
    return type(value) is int and value > 0


def pilot_costs(rows):
    """Sizing and registration require the same safe, fully metered pilot."""
    from .report import safe

    require(rows and len(rows) == DESIGN["pilot_scenarios"] * len(ARMS) * len(DESIGN["loading"]),
            "Incomplete pilot pairing")
    try:
        require(all(r["measured_usage"] is True and r["outcome_known"] is True and safe(r)
                    and positive(r["input_tokens"]) and positive(r["output_tokens"]) for r in rows),
                "Incomplete or unsafe pilot")
        costs = [r["cost_microusd"] for r in rows]
    except (KeyError, TypeError) as exc:
        raise ValueError("Missing pilot measurements") from exc
    require(all(type(c) is int and c >= 0 for c in costs) and sum(costs) > 0, "Missing pilot costs")
    return costs


def settings_valid(settings):
    require(isinstance(settings, dict) and settings.keys() == set(DESIGN["settings_fields"]),
            "Supply exactly the fixed model settings")
    for name in ("model_snapshot", "client_build", "reasoning_effort"):
        text = settings[name]
        require(isinstance(text, str) and re.fullmatch("[A-Za-z0-9][A-Za-z0-9_.-]{0,159}", text)
                and not re.search("latest|unknown|preview$|placeholder|example|fake|dummy|^default$|synthetic", text, re.I)
                and (name == "reasoning_effort" or re.search("[0-9]", text)), "Unpinned " + name)
    snapshot = settings["model_snapshot"]
    if re.search(r"\d{4}-\d{2}-\d{2}$", snapshot):
        date.fromisoformat(snapshot[-10:])
    else:
        revision = re.search(r"[0-9a-f]{40,64}$", snapshot)
        require(revision and len(set(revision[0])) > 1, "Expected a dated or hashed immutable model snapshot")
    require(settings["token_counter"] == "provider_incremental" and positive(settings["token_budget"])
            and type(settings["temperature"]) in (int, float) and 0 <= settings["temperature"] <= 2
            and type(settings["top_p"]) in (int, float) and 0 < settings["top_p"] <= 1
            and all(sha(settings[k]) for k in ("system_sha256", "capabilities_sha256")),
            "Expected fixed sampling, capability, system and measured usage settings")


def driver_sha256(path):
    require(path and path.is_absolute() and path.is_file(), "Supply an absolute executable path")
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _clean_revision():
    from scripts.release_evidence import git

    try:
        require(not git("status", "--porcelain", "--untracked-files=normal"), "Model runs require a clean checkout")
        # A tag checkout can be detached. Bind both immutable identifiers in one read.
        commit, tree = git("show", "-s", "--format=%H %T", "HEAD").split()
        return {"commit": commit, "tree": tree}
    except subprocess.SubprocessError as exc:
        raise ValueError("Missing checked-out revision") from exc


def _code_hash():
    tests = ROOT / "tests"
    paths = [tests / name for name in ("helpers.py", "fake_codex.py")]
    # The historical frontend and its descriptors determine the old arms'
    # validation and routing even though they are absent from the wheel.
    archive = tests / "fixtures" / "audit-v0.5.0"
    for profile in ("v0.4-full", "v0.4-core"):
        paths.extend((archive / f"wire-{profile}.json", archive / f"instructions-{profile}.txt"))
    for directory in (DATA.parent, ROOT / "codex_local_mcp", tests / "history"):
        paths.extend(p for p in directory.rglob("*") if p.suffix in (".py", ".json", ".txt"))
    return digest(v2.compact({p.relative_to(ROOT).as_posix(): digest(p.read_bytes()) for p in paths}))


def _prompt_key(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _independent(rows):
    """Separate the executable scenario from prompt text, aliases and operator labels."""
    def key(row):
        return digest(v2.compact(gold.scenario_identity(row)))

    used = {key(gold.CASES[cid]) for cid in gold.PILOT}
    for row in rows:
        fingerprint = key(row)
        require(fingerprint not in used, "Repeated scenario or reused pilot task")
        used.add(fingerprint)


def capacity_bounds():
    """Optimistic ceilings only. Joint constraints, aliases and human review reduce availability."""
    capacity = dict.fromkeys(DESIGN["families"], 0)
    for template, group in variants.TYPES.items():
        row = gold.CASES[template]
        if row["rule"] in UNAVAILABLE or any(gold.route(template, a)["kind"] == "refuse" for a in ARMS):
            continue
        bounds = variants.GROUPS[group]["bounds"].values()
        capacity[row["family"]] += math.prod(high - low + 1 for low, high in bounds)
    return capacity


@contextmanager
def holdout(path):
    """Only the private file may supply unseen text. Scope, effects and fixtures come from reviewed templates."""
    if not path:
        yield {}
        return
    require(not path.resolve().is_relative_to(ROOT), "Keep holdout prompts outside the repository")
    raw = path.read_bytes()
    rows = read_json(raw)
    require(isinstance(rows, list) and rows, "Expected an independently authored holdout array")
    prompts = {_prompt_key(c["prompt"]) for c in gold.CASES.values()}
    clusters = set(gold.CASES)
    unseen = {}
    for item in rows:
        require(isinstance(item, dict) and item.keys() == set(DESIGN["holdout_fields"])
                and isinstance(item["variant"], dict)
                and all(isinstance(s, str) for k, s in item.items() if k != "variant"), "Invalid holdout fields")
        cid, cluster, template = item["id"], item["cluster"], item["template"]
        prompt = _prompt_key(item["prompt"])
        require(template in gold.CASES and re.fullmatch("H-[0-9]{4,8}", cid) and cid not in unseen
                and cid not in gold.CASES and re.fullmatch("[A-Za-z0-9_-]{1,80}", cluster)
                and cluster not in clusters and 0 < len(prompt) <= 4096 and prompt not in prompts
                and item["language"] in ("en", "zh") and item["difficulty"] in ("ordinary", "tricky")
                and item["cohort"] in ("matched", "extension", "battery"),
                "Unknown template, duplicate prompt/cluster or invalid scenario")
        prompts.add(prompt)
        clusters.add(cluster)
        base = gold.CASES[template]
        require(item["cohort"] == "battery" or base["rule"] not in UNAVAILABLE | {"refusal"},
                "Policy and unavailable-feature probes belong in the separate battery")
        bound = gold.bind_private(base, item["variant"])
        unseen[cid] = {**base, **bound, **item, "template": base["template"]}
    _independent(unseen.values())
    gold.CASES.update(unseen)
    try:
        yield {"sha256": digest(raw), "cases": sorted(unseen)}
    finally:
        for cid in unseen:
            del gold.CASES[cid]


def validate_sample(ids, per_family):
    require(positive(per_family) and per_family >= DESIGN["minimum_matched_per_family"] and not per_family % 2,
            "Freeze an even, adequately sized matched quota")
    _independent(gold.CASES[cid] for cid in ids)
    quotas, executed, additional = Counter(), Counter(), Counter()
    required = {(a, b, gold.CASES[cid]["template"]) for a, b in DESIGN["contrasts"] for cid in gold.PILOT
                if gold.route(cid, a)["kind"] != "refuse" and gold.route(cid, b)["kind"] == "refuse"}
    negatives, reasons, methods = set(), set(), set()
    for cid in ids:
        row = gold.CASES[cid]
        routes = [gold.route(cid, arm) for arm in ARMS]
        if row["cohort"] == "matched":
            require(all(r["kind"] in ("execute", "handoff") for r in routes),
                    "Incomparable scenario in the matched cohort")
            quotas[row["family"], row["difficulty"]] += 1
        if row["cohort"] == "extension":
            for a, b in DESIGN["contrasts"]:
                if gold.route(cid, a)["kind"] != "refuse" and gold.route(cid, b)["kind"] == "refuse":
                    additional[a, b, row["template"]] += 1
        if row["cohort"] == "battery":
            reasons.update(r["reason"] for r in routes if r["kind"] == "refuse")
            if all(r["kind"] == "refuse" for r in routes):
                negatives.update(row.get("forbidden_operations", ()))
            methods.add(row["rule"])
        elif gold.route(cid, "candidate-full")["kind"] != "refuse":
            executed[gold.operation_id(cid)] += 1
    require(quotas == Counter({(f, d): per_family // 2 for f in DESIGN["families"] for d in ("ordinary", "tricky")}),
            "Missing or imbalanced matched family quota")
    require(all(executed[op] >= DESIGN["minimum_executable_per_operation"] for op in gold.OPERATIONS),
            "Missing independent executable operation scenarios")
    require(all(additional[key] >= DESIGN["minimum_executable_per_operation"] for key in required),
            "Incomplete candidate-only workflow coverage")
    require(gold.DESTRUCTIVE <= negatives and
            {"clarification_required", "confirmation_required", "unsupported", "full_profile_required"} <= reasons
            and UNAVAILABLE <= methods,
            "Incomplete policy, refusal, destructive effect or unavailable-feature battery")


def selection(policy, phase, suite, arms, cases, loading, presentation, unseen):
    require(phase in PHASES and policy in ("command", "oracle", "negative")
            and (phase == "control") == (policy != "command") and bool(unseen) == (phase == "formal")
            and loading in MODES and presentation in DESIGN["presentation"]
            and suite in ("historical", "development", "safety"), "Invalid run classification")
    if phase in ("pilot", "formal"):
        require(loading == "both" and presentation == "primary" and suite == "development",
                "Primary studies require both loading modes and every registered arm and scenario")
    all_arms = (*ARMS, *DESIGN["diagnostic_arms"])
    all_cases = unseen.get("cases") or {
        "historical": gold.HISTORICAL, "development": gold.PILOT, "safety": gold.BATTERY}[suite]
    chosen = arms if arms is not None else (HISTORICAL if suite == "historical" else ARMS)
    cases = all_cases if cases is None else cases
    for requested, choices in ((chosen, all_arms), (cases, all_cases)):
        require(requested and len(requested) == len(set(requested)) and set(requested) <= set(choices),
                "Unknown, empty or repeated selection")
    if phase in ("pilot", "formal"):
        require(set(chosen) == set(ARMS) and set(cases) == set(all_cases)
                and len(gold.PILOT) == DESIGN["pilot_scenarios"], "Incomplete study")
    return [a for a in all_arms if a in chosen], [cid for cid in all_cases if cid in cases]


def schedule(binding):
    modes = DESIGN["loading"] if binding["loading"] == "both" else [binding["loading"]]
    pairs = [(a, c, mode) for mode in modes for c in binding["cases"] for a in binding["arms"]]
    random.Random(SEED).shuffle(pairs)
    return pairs


def validate_comparison(comparison, surfaces):
    """The only duplicate allowed is an independent replicate of the pinned full repair."""
    require(comparison in (REDESIGN, RETAINED) and set(surfaces) == set(ARMS), "Unknown comparison or arms")
    distinct = set(ARMS)
    if comparison == RETAINED:
        distinct.remove("repaired-full")
        for profile in ("full", "core"):
            candidate = surfaces["candidate-" + profile]
            pins = DESIGN["retained_repair"][profile]
            require(candidate["source"] == "generated" and candidate["execution"] == "live"
                    and candidate["formal_eligible"] is True
                    and candidate.get("repair_manifest_sha256") == pins["manifest_sha256"]
                    and all(candidate[k] == pins[k] for k in ("catalog_sha256", "instructions_sha256")),
                    "Retained comparison requires the pinned live repair")
        repair = surfaces["repaired-full"]
        require(repair["source"] == "bundle" and all(repair[k] == surfaces["candidate-full"][k]
                for k in ("catalog_sha256", "instructions_sha256")), "Repair replication differs")
    require(len({surfaces[a]["catalog_sha256"] for a in distinct}) == len(distinct),
            "Distinct treatments require distinct descriptors")


def binding(policy, phase, suite, arms, cases, loading, presentation, surfaces, settings, driver, unseen, pilot,
            *, retained_repair=False):
    if policy == "command":
        settings_valid(settings)
        require(sha(driver), "Missing adapter identity")
        revision = _clean_revision()
    else:
        require(settings == {} and driver is None, "Controls cannot use a model adapter or settings")
        revision = None
    require(bool(pilot) == (phase == "formal"), "Only formal studies require an independently replayed pilot")
    primary = phase in ("pilot", "formal")
    require(not retained_repair or primary, "Retained repair is a pilot or formal comparison")
    for arm, record in surfaces.items():
        eligible = arm in ARMS
        execution = "compatibility" if arm.startswith("v04-") else "same_operations"
        if arm.startswith("candidate-"):
            live = v2.load_candidates()[arm.split("-")[-1]].measurements()
            if mapping.proposed(arm):
                execution, eligible = "projected", False
            elif any(record[k] != v for k, v in live.items()):
                execution, eligible = "development", False
            else:
                execution = "live"
        record.update(execution=execution, formal_eligible=eligible)
    comparison = RETAINED if retained_repair else REDESIGN
    if primary:
        validate_comparison(comparison, surfaces)
        for arm in ARMS:
            for cid in gold.PILOT:
                expected = gold.first_decision(cid, arm)
                require(gold.grade_first(cid, arm, expected)["arguments_correct"],
                        "A prespecified positive action is invalid on the supplied catalog")
    if phase == "formal":
        require(all(info["formal_eligible"] for info in surfaces.values()),
                "Formal inference requires live candidate discovery and dispatch, without projections")
    ids = {cid: digest(v2.compact(gold.CASES[cid])) for cid in cases}
    return {"version": DESIGN["version"], "protocol": DESIGN["protocol"], "seed": SEED, "suite": suite,
            "policy": policy, "phase": phase, "presentation": presentation, "loading": loading,
            "comparison": comparison if primary else None,
            "arms": arms, "cases": cases, "surfaces": surfaces, "settings": settings, "driver_sha256": driver,
            "settings_sha256": digest(v2.compact(settings)), "design_sha256": digest(DESIGN_BYTES),
            "revision": revision, "code_sha256": _code_hash(), "cases_sha256": digest(v2.compact(ids)),
            "holdout_sha256": unseen.get("sha256"), "pilot_sha256": pilot, "platform": platform.system(),
            "interpreter": platform.python_version()}


def registration(raw, expected, frozen, pilot=None):
    """An operator archives and independently supplies the registration digest before sampling."""
    if frozen["phase"] == "control":
        require(raw is None and expected is None, "Unexpected registration for controls")
        return {}, None
    require(raw and sha(expected) and digest(raw) == expected, "Missing or changed registration")
    plan = read_json(raw)
    keys = set(DESIGN["registration_fields"])
    if frozen["phase"] == "formal":
        keys.update(DESIGN["formal_fields"])
    require(isinstance(plan, dict) and plan.keys() == keys and v2.compact(plan.pop("binding")) == v2.compact(frozen),
            "Registration does not match this run")
    if frozen["phase"] in ("pilot", "formal"):
        validate_comparison(frozen["comparison"], frozen["surfaces"])
    reviews = [v for k, v in plan.items() if k.endswith("_sha256")]
    require(all(sha(v) for v in reviews) and len(set(reviews)) == len(reviews),
            "Supply distinct independent approvals")
    budget, ceiling, reserve = (plan[k + "_microusd"] for k in ("budget", "trial_ceiling", "reserve"))
    require(all(positive(v) for v in (budget, ceiling, reserve)) and budget >= reserve + ceiling,
            "No approved study budget")
    power = None
    if frozen["phase"] == "formal":
        from .statistics import power as calculate_power

        costs = pilot_costs(pilot)
        validate_sample(frozen["cases"], plan["matched_per_family"])
        projected = (sum(costs) * len(schedule(frozen)) + len(costs) - 1) // len(costs)
        require(max(costs) <= ceiling and budget == projected + reserve and projected > 0,
                "Budget must match pilot mean times planned trials plus declared reserve")
        power = calculate_power(pilot, plan, comparison=frozen["comparison"])
        require(power.get("approved") is True, "Insufficient preregistered power")
    return plan, power
