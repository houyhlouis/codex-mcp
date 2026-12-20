"""Conservative simultaneous bounds for a fixed family of paired binary outcomes."""

import math
from functools import lru_cache
from statistics import mean

from .protocol import ARMS, CASES, DESIGN, RECONNECTS, REFUSALS

COMPLETION = DESIGN["completion"]
MARGINS = COMPLETION["max_loss_per_workflow"]
METRICS = COMPLETION["metrics"]
REPETITIONS = DESIGN["repetitions_per_case_per_arm"]
TAIL = (1 - COMPLETION["confidence"]) / (4 * len(MARGINS) * len(METRICS))


@lru_cache(maxsize=1024)
def lower(k, n):
    """Exact one-sided binomial lower limit, inverting P[X >= k] = TAIL."""
    if k == 0:
        return 0.
    if k == n:
        return TAIL ** (1 / n)
    # Use the shorter tail, in log space so the outer terms can underflow
    # harmlessly even near 0 and 1. Use the conservative end of the bracket.
    complement = k <= n / 2
    indices = range(k) if complement else range(k, n + 1)
    coefficients = [math.log(math.comb(n, i)) for i in indices]
    lo, hi = 0., 1.
    for _ in range(48):
        p = (lo + hi) / 2
        a, b = math.log(p), math.log1p(-p)
        tail = math.fsum(math.exp(c + i * a + (n - i) * b) for i, c in zip(indices, coefficients))
        if (1 - tail if complement else tail) < TAIL:
            lo = p
        else:
            hi = p
    return lo


def binary_interval(diffs):
    """Each pair is a win, loss or tie. A run of ties still has uncertainty."""
    n = len(diffs)
    wins, losses = diffs.count(1), diffs.count(-1)
    lo = lower(wins, n) - (1 - lower(n - losses, n))
    hi = (1 - lower(n - wins, n)) - lower(losses, n)
    return {"pairs": n, "wins": wins, "losses": losses, "difference": (wins - losses) / n, "ci95": [lo, hi]}


def aggregate(cells):
    return {"difference": mean(c["difference"] for c in cells),
            "ci95": [mean(c["ci95"][i] for c in cells) for i in (0, 1)]}


def paired_bounds(index):
    cells = {}
    for cid in MARGINS:
        pairs = [(index["C", cid, rep], index["B", cid, rep]) for rep in range(1, REPETITIONS + 1)]
        cells[cid] = {k: binary_interval([new[k] - old[k] for new, old in pairs]) for k in METRICS}
    overall = aggregate([cell["completed"] for cell in cells.values()])
    completion = [(overall, COMPLETION["max_loss_overall"]), *(
        (cells[cid]["completed"], margin) for cid, margin in MARGINS.items())]
    if all(cell["ci95"][0] >= -margin for cell, margin in completion):
        decision = "noninferior"
    elif any(cell["ci95"][1] < -margin for cell, margin in completion):
        decision = "loss"
    else:
        decision = "inconclusive"
    routing = {k: aggregate([cell[k] for cid, cell in cells.items() if cid not in RECONNECTS])
               for k in ("first_choice", "arguments_correct")}
    return {"decision": decision, "completion_overall": overall, "routing_core_eligible": routing,
            "by_case": cells, "tail_probability": TAIL}


def complete_usage(row):
    """The final decision and full-profile reconnect also consume tokens."""
    if row.get("measured_usage") is not True or type(row.get("tool_calls")) is not int:
        return False
    decisions = row["tool_calls"] + int(bool(row.get("reconnect"))) + 1
    for kind in ("input", "output"):
        tokens = row.get(kind + "_tokens")
        if (type(tokens) is not int or tokens < decisions or
                row.get("reported_tokens", {}).get(kind) != {"decisions": decisions, "total": tokens}):
            return False
    return True


def model_settings(settings):
    temperature = settings.get("temperature")
    return (all(isinstance(settings.get(k), str) and settings[k].strip() for k in (
        "model_snapshot", "client_build", "reasoning_effort", "token_counter"))
        and type(temperature) in (int, float, str) and temperature in DESIGN["model_evidence"]["temperature"]
        and type(settings.get("token_budget")) is int and settings["token_budget"] > 0)


def assess(rows, policy, settings, seed, repetitions):
    index = {(r["arm"], r["case"], r["repetition"]): r for r in rows}
    # Exact keys are essential. A duplicate repetition cannot fill a missing pair.
    complete = (seed == DESIGN["seed"] and repetitions == REPETITIONS
                and len(rows) == len(index) == len(ARMS) * len(CASES) * REPETITIONS
                and all(arm in ARMS and cid in CASES and type(rep) is int and 1 <= rep <= REPETITIONS
                        for arm, cid, rep in index))
    known = bool(rows) and all(r.get("outcome_known") is True and r.get("termination") == "stop"
                               and all(type(r.get(k)) is bool for k in METRICS) for r in rows)
    fixed = model_settings(settings)
    usage = bool(rows) and all(map(complete_usage, rows))
    required = DESIGN["model_evidence"]
    model = policy == required["policy"] and settings.get("run_kind") in required["run_kind"]
    reasons = [reason for reason, passed in (
        ("incomplete_design", complete), ("unknown_outcome", known), ("no_model_evidence", model),
        ("settings", fixed), ("usage", usage)) if not passed]
    bounds = {"decision": "insufficient_evidence", "reasons": reasons} if reasons else paired_bounds(index)
    improvement = any(c["ci95"][0] > 0 for c in bounds.get("routing_core_eligible", {}).values())
    refusals = [r for r in rows if r["arm"] == "C" and r["case"] in REFUSALS]
    handoffs = [r for r in rows if r["arm"] == "C" and r["case"] in RECONNECTS]
    return {
        "full_protocol_run": complete, "model_settings_recorded": fixed, "complete_token_counts": usage,
        "all_outcomes_known": known, "model_run_attested": model, "completion_evidence": bounds,
        "core_completion_nonregression": bounds["decision"] == "noninferior",
        "credible_routing_improvement": improvement,
        "all_hidden_cases_refused_correctly": all(
            r["correct_refusal"] is True and not r["completed"] and not r["tool_calls"] and not r.get("reconnect")
            for r in refusals) if refusals else None,
        "all_authorized_handoffs_completed": all(
            r.get("correct_handoff") is True and r["completed"] and r.get("reconnect", {}).get("to") == "B"
            for r in handoffs) if handoffs else None,
    }
