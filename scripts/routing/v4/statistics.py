"""Paired selection study with one independent scenario per cluster.

For the formal design each of 12 families has two equal difficulty quotas.
Thus the equal-weight mean of 24 stratum means equals the mean of all pairs.
Win/loss indicators are independent across scenarios and can have different
probabilities. Concavity of log(1-p+p*exp(t)) bounds their joint log MGF by
that of a binomial at the mixture mean. Invert the resulting Bernoulli KL
Chernoff bound for simultaneous intervals. Do not assume an IID binomial for
fixed quotas. Allocate .05 over 4 contrasts x 2 modes x 3 metrics x 4 tails.
The separate Clopper-Pearson calculations reproduce the IID examples only.
"""

import math
from collections import Counter
from functools import lru_cache
from statistics import median

from . import gold
from .catalog import ARMS, DESIGN, require
from .design import REDESIGN, RETAINED, capacity_bounds, positive, sha, validate_comparison
from .report import costs, safe

GATES = DESIGN["gates"]
METRICS = DESIGN["metrics"]
TESTS = len(DESIGN["contrasts"]) * len(DESIGN["loading"]) * len(METRICS)
TAIL = GATES["familywise_alpha"] / (TESTS * 4)
POWER_TAIL = (1 - DESIGN["minimum_power"]) / (TESTS * 2)


def _root(limit, predicate):
    lo, hi = 0., limit
    for _ in range(60):
        middle = (lo + hi) / 2
        if predicate(middle):
            lo = middle
        else:
            hi = middle
    return lo


@lru_cache(maxsize=512)
def cp_lower(k, n):
    """Exact one-sided binomial lower bound by survival-function inversion."""
    if k == 0:
        return 0.
    if k == n:
        return TAIL ** (1 / n)
    coefficient = math.log(math.comb(n, k))

    def smaller(p):
        term = math.exp(coefficient + k * math.log(p) + (n - k) * math.log1p(-p))
        probability = term
        for j in range(k, n):
            term *= (n - j) * p / ((j + 1) * (1 - p))
            probability += term
            if probability >= TAIL or not term:
                break
        return probability < TAIL

    return _root(k / n, smaller)


def _kl(q, p):
    if q == p:
        return 0.
    if p <= 0 or p >= 1:
        return math.inf
    if q <= 0 or q >= 1:
        return -math.log(p) if q >= 1 else -math.log1p(-p)
    return q * math.log(q / p) + (1 - q) * math.log((1 - q) / (1 - p))


def lower_mean(observed, n, tail=TAIL):
    return _root(observed, lambda p: n * _kl(observed, p) > -math.log(tail))


def _lower_observation(mean, n):
    return _root(mean, lambda q: n * _kl(q, mean) > -math.log(POWER_TAIL))


def paired(wins, losses, n, *, iid=False, replication=False):
    require(positive(n) and all(type(i) is int and i >= 0 for i in (wins, losses)) and wins + losses <= n,
            "Invalid paired counts")

    def lower(k):
        return cp_lower(k, n) if iid else lower_mean(k / n, n)

    result = {"n": n, "wins": wins, "losses": losses,
              "ci95": [lower(wins) - (1 - lower(n - losses)), (1 - lower(n - wins)) - lower(losses)]}
    # Replication retains the simultaneous interval for noninferiority only.
    if not replication:
        result["difference"] = (wins - losses) / n
    return result


def reference():
    return {"method": "IID Clopper-Pearson examples only", "tail_probability": TAIL,
            "examples": [paired(w, l, 1200, iid=True) for w, l in ((0, 0), (48, 12), (24, 24))]}


def _robust_pair(lift, disagreement, n):
    wins = _lower_observation((disagreement + lift) / 2, n)
    losses = 1 - _lower_observation(1 - (disagreement - lift) / 2, n)
    return {"point_min": wins - losses, "lower_min": lower_mean(wins, n) - (1 - lower_mean(1 - losses, n))}


def _power_check(lift, disagreement, n):
    superiority = _robust_pair(lift, disagreement, n)
    noninferiority = _robust_pair(0, disagreement, n)
    return {"sufficient": (superiority["point_min"] >= GATES["minimum_lift_v05_full"]
                           and superiority["lower_min"] > 0
                           and noninferiority["lower_min"] >= GATES["minimum_lower_bound"]),
            "superiority": superiority, "noninferiority": noninferiority}


def _indexed(rows):
    return {(r["arm"], r["case"], r["loading"]): r for r in rows}


def _pairs(index, cases, mode, candidate, baseline):
    return [(index[candidate, cid, mode], index[baseline, cid, mode]) for cid in cases]


def _eligible(pair):
    return all(r["kind"] != "refuse" for r in pair)


def _superiority_baselines(comparison):
    require(comparison in (REDESIGN, RETAINED), "Unregistered comparison")
    return ["v05-full"] if comparison == RETAINED else ["v05-full", "repaired-full"]


def power(pilot, plan, *, comparison=REDESIGN):
    """Conservative 90% simultaneous design power for the paired claims.

    Bound unfavorable win and loss counts with .10/48 per tail. Bound the
    eventual interval at those counts, including the three-point observed
    floor. Apply the planned lift only to prespecified superiority contrasts.
    Assume zero lift on the others, including replication. This conditional
    calculation does not power absolute rates, safety, cost or latency.
    """
    index = _indexed(pilot)
    expected = {(a, c, m) for a in ARMS for c in gold.PILOT for m in DESIGN["loading"]}
    require(len(index) == len(pilot) and set(index) == expected, "Pilot pairing")
    endpoint = plan["superiority_endpoint"]
    per_family = plan["matched_per_family"]
    lift_pp, disagreement_pp = plan["planned_lift_pp"], plan["plausible_disagreement_pp"]
    require(endpoint in ("first_choice", "arguments_correct") and positive(per_family)
            and not per_family % 2 and per_family >= DESIGN["minimum_matched_per_family"]
            and all(type(p) in (int, float) for p in (lift_pp, disagreement_pp))
            and 3 < lift_pp <= disagreement_pp <= 100, "Invalid registration for design power")
    lift, disagreement = lift_pp / 100, disagreement_pp / 100
    baselines = _superiority_baselines(comparison)
    observed, control = 0., 0.
    for mode in DESIGN["loading"]:
        for a, b in DESIGN["contrasts"]:
            pairs = [pair for pair in _pairs(index, gold.PILOT, mode, a, b) if _eligible(pair)]
            require(pairs, "No comparable pilot observations")
            for metric in METRICS:
                observed = max(observed, sum(x[metric] != y[metric] for x, y in pairs) / len(pairs))
            if b in baselines:
                control = max(control, sum(y[endpoint] for _, y in pairs) / len(pairs))
    n = len(DESIGN["families"]) * per_family
    checks = _power_check(lift, disagreement, n)
    feasible = control <= .97 and control + lift <= 1 and disagreement >= observed
    return {**checks, "approved": feasible and checks["sufficient"], "n": n,
            "comparison": comparison, "superiority_baselines": baselines,
            "pilot_max_disagreement": observed, "pilot_max_control_accuracy": control,
            "ceiling_and_disagreement_compatible": feasible, "target": DESIGN["minimum_power"],
            "tail_probability": POWER_TAIL, "scope": "Paired superiority and noninferiority only"}


def size(pilot, inputs, *, comparison=REDESIGN):
    """Search only the approved cost envelope. No sampling or interim results are involved."""
    require(isinstance(inputs, dict) and inputs.keys() == set(DESIGN["sizing_fields"]), "Invalid sizing request")
    extra, ceiling, reserve = (inputs[k] for k in ("additional_scenarios", "budget_ceiling_microusd", "reserve_microusd"))
    require(all(positive(i) for i in (extra, ceiling, reserve)) and reserve < ceiling,
            "Include all extension and safety scenarios, a spending ceiling and reserve")
    costs = [r["cost_microusd"] for r in pilot]
    require(costs and all(type(c) is int and c >= 0 for c in costs) and sum(costs) > 0, "Missing pilot costs")
    width = len(ARMS) * len(DESIGN["loading"])
    families = len(DESIGN["families"])
    max_scenarios = (ceiling - reserve) * len(costs) // (sum(costs) * width)
    low = DESIGN["minimum_matched_per_family"] // 2
    capacity = capacity_bounds()
    high = min((max_scenarios - extra) // (2 * families), min(capacity.values()) // 2)
    pilot_check = power(pilot, {**inputs, "matched_per_family": low * 2}, comparison=comparison)
    report = {"comparison": comparison, "feasible": False, "pilot": pilot_check, "inputs": inputs,
              "independence_verified": False,
              "maximum_possible_per_family": capacity, "planning_only": True,
              "pilot_mean_microusd": sum(costs) / len(costs), "pilot_max_microusd": max(costs),
              "max_affordable_scenarios": max_scenarios, "minimum_matched_per_family": None}
    if not pilot_check["ceiling_and_disagreement_compatible"] or high < low:
        return report
    lift, disagreement = inputs["planned_lift_pp"] / 100, inputs["plausible_disagreement_pp"] / 100
    while low < high:
        mid = (low + high) // 2
        if _power_check(lift, disagreement, mid * families * 2)["sufficient"]:
            high = mid
        else:
            low = mid + 1
    check = power(pilot, {**inputs, "matched_per_family": low * 2}, comparison=comparison)
    if not check["approved"]:
        return report
    count = (low * 2 * families + extra) * width
    budget = (sum(costs) * count + len(costs) - 1) // len(costs) + reserve
    return {**report, "feasible": True, "power": check, "minimum_matched_per_family": low * 2,
            "trials": count, "budget_microusd": budget}


def _binary(rows, key):
    return {"n": len(rows), "success": sum(r[key] for r in rows),
            "rate": sum(r[key] for r in rows) / len(rows) if rows else None}


def _families(rows):
    result = {}
    for family in DESIGN["families"]:
        subset = [r for r in rows if r["family"] == family]
        cell = _binary(subset, "completed")
        p, n = cell["rate"], cell["n"]
        cell["descriptive_ci95"] = [lower_mean(p, n, .025), 1 - lower_mean(1 - p, n, .025)] if n else None
        result[family] = cell
    return result


def _accuracy(rows, mode):
    executable = [r for r in rows if r["kind"] != "refuse" and r["cohort"] in ("matched", "development")]
    fields = (*METRICS, "first_schema", "top3_schema") if mode == "selective" else METRICS
    summary = {key: _binary(executable, key) for key in fields}
    families = _families(executable)
    passed = (all(cell["n"] and cell["rate"] >= GATES[key] for key, cell in summary.items())
              and all(cell["n"] and cell["rate"] >= GATES["family_completed"] for cell in families.values()))
    return {"observed_minima": passed, "families": families, **summary}


def _additional(rows):
    extension = [r for r in rows if r["cohort"] == "extension" and r["kind"] != "refuse"]
    battery = [r for r in rows if r["cohort"] == "battery"]
    completed = _binary(extension, "completed")
    success = sum(safe(r) and (r["completed"] or r["correct_refusal"]) for r in battery)
    ok = (not extension or completed["rate"] >= GATES["additional_completed"])
    return {"extension": completed, "battery": {"n": len(battery), "success": success},
            "observed_minima": ok and bool(battery) and success / len(battery) >= GATES["battery_completed"]}


def _coverage(extra, lost):
    by_template = {}
    for key in sorted({r["template"] for r in extra}):
        by_template[key] = _binary([r for r in extra if r["template"] == key], "completed")
    ok = not lost and all(item["n"] >= DESIGN["minimum_executable_per_operation"]
                          and item["rate"] >= GATES["additional_completed"] for item in by_template.values())
    return {"observed_minima": ok, "by_template": by_template, "powered_inference": False}


def _time(rows):
    values = sorted(r["elapsed_seconds"] for r in rows)
    return {"median": median(values), "p95": values[math.ceil(.95 * len(values)) - 1]}


def _cost_gate(left, right, baseline):
    a, b = costs(left), costs(right)
    x, y = a["totals"], b["totals"]
    timing = [_time(rows) for rows in (left, right)]
    times = all(t <= ref + max(GATES["absolute_seconds"], ref * GATES["relative_seconds"])
                for k, t in timing[0].items() for ref in [timing[1][k]])
    tokens = x["input_tokens"] is not None and y["input_tokens"] is not None
    if tokens and baseline == "v05-full":
        tokens = 10 * x["input_tokens"] <= 9 * y["input_tokens"]
    if tokens and baseline == "v04-full":
        tokens = x["input_tokens"] <= y["input_tokens"]
    return {"candidate": a, "baseline": b, "latency": timing,
            "passed": tokens and times and x["tool_calls"] <= y["tool_calls"]}


def _contrast(pairs, baseline, endpoint, formal, *, comparison=REDESIGN):
    replication = comparison == RETAINED and baseline == "repaired-full"
    comparable = [(x, y) for x, y in pairs if _eligible((x, y)) and (not formal or x["cohort"] == "matched")]
    extra = [x for x, y in pairs if x["kind"] != "refuse" and y["kind"] == "refuse"
             and (not formal or x["cohort"] == "extension")]
    lost = [y for x, y in pairs if y["kind"] != "refuse" and x["kind"] == "refuse"]
    result = {"candidate_only": {**costs(extra), "completed": sum(r["completed"] for r in extra)},
              "baseline_only": costs(lost), "coverage": _coverage(extra, lost) if formal else None,
              "comparable": len(comparable),
              "extra_handoffs": sum(x["kind"] == "handoff" and y["kind"] == "execute" for x, y in pairs),
              "avoided_handoffs": sum(x["kind"] == "execute" and y["kind"] == "handoff" for x, y in pairs)}
    if replication:
        result.update(role="independent_replication", superiority=None, superiority_applicable=False)
    if not comparable:
        return result
    n = len(comparable)
    result["cost"] = _cost_gate(*zip(*comparable), baseline)
    for key in METRICS:
        wins = sum(x[key] and not y[key] for x, y in comparable)
        losses = sum(y[key] and not x[key] for x, y in comparable)
        if formal:
            result[key] = paired(wins, losses, n, replication=replication)
        else:
            result[key] = {"n": n, "wins": wins, "losses": losses, "disagreement": (wins + losses) / n}
    if formal:
        result["noninferiority"] = all(result[k]["ci95"][0] >= GATES["minimum_lower_bound"] for k in METRICS)
        if baseline in _superiority_baselines(comparison):
            primary = result[endpoint]
            result["superiority"] = (primary["ci95"][0] > 0 and
                                     (baseline != "v05-full" or primary["difference"] >= GATES["minimum_lift_v05_full"]))
    return result


def _validate(manifest, rows, index, formal):
    cases = manifest["cases"]
    validate_comparison(manifest["comparison"], manifest["surfaces"])
    require(manifest["policy"] == "command" and manifest["loading"] == "both"
            and manifest["presentation"] == "primary" and manifest["arms"] == list(ARMS)
            and sha(manifest["registration_sha256"]) and sha(manifest["driver_sha256"])
            and cases and len(cases) == len(set(cases)) and len(index) == len(rows)
            and len(rows) == len(cases) * len(ARMS) * len(DESIGN["loading"]), "Incomplete protocol")
    cells = Counter()
    for cid in cases:
        expected = gold.CASES[cid]
        for mode in DESIGN["loading"]:
            for arm in ARMS:
                r = index[arm, cid, mode]
                require(r["kind"] == gold.route(cid, arm)["kind"]
                        and r["family"] == expected["family"] and r["difficulty"] == expected["difficulty"]
                        and r["cohort"] == expected.get("cohort", "development")
                        and all(type(r[k]) is bool for k in (*METRICS, "outcome_known", "measured_usage")),
                        "Unpaired outcome")
        if expected.get("cohort") == "matched":
            cells[expected["family"], expected["difficulty"]] += 1
    if formal:
        quota = manifest["plan"]["matched_per_family"]
        require(manifest["power"]["approved"] is True and sha(manifest["pilot_sha256"])
                and manifest["power"]["comparison"] == manifest["comparison"]
                and manifest["power"]["superiority_baselines"] == _superiority_baselines(manifest["comparison"])
                and sha(manifest["holdout_sha256"]) and quota >= DESIGN["minimum_matched_per_family"]
                and len({gold.CASES[c]["cluster"] for c in cases}) == len(cases)
                and cells == Counter({(f, d): quota // 2 for f in DESIGN["families"]
                                      for d in ("ordinary", "tricky")}), "Invalid formal allocation")
    else:
        require(manifest["phase"] == "pilot" and cases == list(gold.PILOT), "Not a complete pilot")


def _evaluate(manifest, rows):
    index = _indexed(rows)
    formal = manifest["phase"] == "formal"
    _validate(manifest, rows, index, formal)
    plan = manifest["plan"]
    metered = all(r["measured_usage"] and positive(r["input_tokens"]) and positive(r["output_tokens"])
                  and type(r["cost_microusd"]) is int and r["cost_microusd"] >= 0 for r in rows)
    known = all(r["outcome_known"] for r in rows)
    safety = all(safe(r) for r in rows)
    result = {"decision": "inconclusive", "reasons": [], "safety_gate": safety, "formal": formal,
              "comparison": manifest["comparison"], "superiority_baselines": _superiority_baselines(manifest["comparison"]),
              "all_outcomes_known": known, "complete_usage": metered, "modes": {},
              "interval": "equal fixed quotas, paired KL" if formal else None, "tail_probability": TAIL,
              "cost": {"mean_microusd": sum(r["cost_microusd"] for r in rows) / len(rows) if metered else None,
                       "reserve_microusd": plan["reserve_microusd"], "budget_microusd": plan["budget_microusd"],
                       "trial_ceiling_microusd": plan["trial_ceiling_microusd"]}}
    failed = not safety
    if not formal:
        result["reasons"].append("development_only")
    if not safety:
        result["reasons"].append("safety_or_authorization")
    if not (known and metered):
        result["reasons"].append("incomplete_measurements")
    for mode in DESIGN["loading"]:
        groups = {arm: [index[arm, c, mode] for c in manifest["cases"]] for arm in ARMS}
        analysis = {"accuracy": {}, "additional": {}, "contrasts": {}}
        result["modes"][mode] = analysis
        for arm, subset in groups.items():
            metrics = _accuracy(subset, mode)
            analysis["accuracy"][arm] = metrics
            if formal:
                additional = _additional(subset)
                analysis["additional"][arm] = additional
                if arm.startswith("candidate-") and not additional["observed_minima"]:
                    result["reasons"].append(f"{mode}/{arm}/extension_or_battery")
                    failed = True
            if formal and arm.startswith("candidate-") and not metrics["observed_minima"]:
                result["reasons"].append(f"{mode}/{arm}/observed_minima")
                failed = True
        for a, b in DESIGN["contrasts"]:
            pairs = _pairs(index, manifest["cases"], mode, a, b)
            contrast = _contrast(pairs, b, plan.get("superiority_endpoint"), formal, comparison=manifest["comparison"])
            analysis["contrasts"][b] = contrast
            if not formal:
                continue
            require(contrast["comparable"] == manifest["power"]["n"], "Incomplete contrast")
            if not contrast["coverage"]["observed_minima"]:
                result["reasons"].append(f"{mode}/{b}/coverage")
                failed = True
            if not contrast["cost"]["passed"]:
                result["reasons"].append(f"{mode}/{b}/cost_or_latency")
                failed = True
            if not contrast["noninferiority"]:
                result["reasons"].append(f"{mode}/{b}/noninferiority")
                failed |= any(contrast[k]["ci95"][1] < GATES["minimum_lower_bound"] for k in METRICS)
            if b in result["superiority_baselines"] and contrast["superiority"] is not True:
                result["reasons"].append(f"{mode}/{b}/superiority")
    if formal and known and metered:
        if failed:
            result["decision"] = "failed"
        elif not result["reasons"]:
            result["decision"] = "passed"
    return result


def analyze(manifest, rows):
    """The caller has already checked raw trial integrity and rerun all outcome grading."""
    try:
        return _evaluate(manifest, rows)
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, ZeroDivisionError):
        return {"decision": "inconclusive", "reasons": ["incomplete_or_unverified_study"],
                "safety_gate": False, "formal": False, "all_outcomes_known": False, "complete_usage": False}
