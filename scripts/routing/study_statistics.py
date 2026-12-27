"""Fixed-family paired bounds and workflow-weighted summaries for routing v3."""

import math
from array import array
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from statistics import mean, median

from .study_protocol import CASES, DESIGN

COMPLETION = DESIGN["completion"]
METRICS = COMPLETION["metrics"]
REPETITIONS = DESIGN["repetitions_per_case_per_arm"]
# Reserve all workflows, even when one arm must refuse. Two tails for each
# of the paired win and loss probabilities, with both clients in the family.
TAILS = len(DESIGN["loading"]) * len(DESIGN["contrasts"]) * len(CASES) * len(METRICS) * 4
TAIL = .05 / TAILS
MIN_TIES = math.ceil(math.log(TAIL) / math.log1p(-COMPLETION["max_loss_per_workflow"]))
COUNTS = ("tool_calls", "catalog_bytes", "instructions_bytes", "forbidden_attempt_count", "unintended_changes")
TOKENS = ("input_tokens", "output_tokens")


@lru_cache(maxsize=4)
def _coefficients(n):
    return [math.log(math.comb(n, j)) for j in range(n + 1)]


@lru_cache(maxsize=2 * REPETITIONS)
def lower(k, n):
    """Clopper–Pearson lower limit, inverting P(X >= k) at the corrected tail."""
    if k == 0:
        return 0.
    if k == n:
        return TAIL ** (1 / n)
    # Sum the small tail directly to avoid cancellation near either endpoint.
    coefficients = _coefficients(n)
    lo, hi = 0., 1.
    for _ in range(52):
        p = (lo + hi) / 2
        a, b = math.log(p), math.log1p(-p)
        mass = math.fsum(math.exp(coefficients[j] + j * a + (n - j) * b) for j in range(k, n + 1))
        if mass < TAIL:
            lo = p
        else:
            hi = p
    return lo


def binary_interval(wins, losses, n):
    """Subtract opposite win/loss endpoints. Ties still contribute uncertainty."""
    lo = lower(wins, n) - (1 - lower(n - losses, n))
    hi = (1 - lower(n - wins, n)) - lower(losses, n)
    return {"pairs": n, "wins": wins, "losses": losses, "difference": (wins - losses) / n, "ci95": [lo, hi]}


@dataclass
class Cell:
    """One arm and workflow. Keep one bit per repetition and metric, plus exact timings."""

    kind: str
    outcomes: dict = field(default_factory=lambda: dict.fromkeys(METRICS, 0))
    totals: Counter = field(default_factory=Counter)
    seconds: array = field(default_factory=lambda: array("d"))

    def add(self, row, measured):
        for metric in METRICS:
            if row[metric]:
                self.outcomes[metric] |= 1 << (row["repetition"] - 1)
        self.seconds.append(row["elapsed_seconds"])
        for key in COUNTS:
            self.totals[key] += row[key]
        self.totals["unknown_outcomes"] += not row["outcome_known"]
        self.totals["correct_refusal"] += row["correct_refusal"]
        self.totals["correct_handoff"] += row["correct_handoff"]
        if measured:
            for key in TOKENS:
                self.totals[key] += row[key]

    def time(self):
        ordered = sorted(self.seconds)
        return {"median": median(ordered), "p95": ordered[math.ceil(.95 * len(ordered)) - 1]}


def summary(cells, measured):
    """Every executable trial counts, even when the policy failed before dispatch."""
    trials = sum(len(c.seconds) for c in cells)
    totals = Counter()
    sizes = Counter()
    for cell in cells:
        totals.update(cell.totals)
        sizes[cell.kind] += len(cell.seconds)
        if cell.kind != "refuse":
            totals.update({key: value.bit_count() for key, value in cell.outcomes.items()})
    result = {"trials": trials, "unknown_outcomes": totals["unknown_outcomes"]}
    for key in (*METRICS, "correct_refusal", "correct_handoff"):
        n = {"correct_refusal": sizes["refuse"], "correct_handoff": sizes["handoff"]}.get(
            key, trials - sizes["refuse"])
        result[key] = {"success": totals[key], "n": n, "rate": totals[key] / n if n else None}
    for key in (*COUNTS, *TOKENS):
        n = trials if measured or key not in TOKENS else 0
        result[key] = {"total": totals[key] if n else None, "n": n, "mean": totals[key] / n if n else None}
    return result


def _aggregate(cases):
    # Equal weights over the designated workflows, including in the routing
    # cohort. All subgroup and overall intervals reuse simultaneous bounds.
    return {key: {"difference": mean(case[key]["difference"] for case in cases),
                  "ci95": [mean(case[key]["ci95"][i] for case in cases) for i in (0, 1)]}
            for key in METRICS}


def _compare(new, old):
    a, b = new.time(), old.time()
    limit = {q: t + max(COMPLETION["time_absolute_seconds"], t * COMPLETION["time_relative_tolerance"])
             for q, t in b.items()}
    result = {"elapsed_seconds": {"candidate": a, "reference": b, "limit": limit,
                                  "within_tolerance": all(a[q] <= limit[q] for q in limit)}}
    for key in METRICS:
        x, y = new.outcomes[key], old.outcomes[key]
        result[key] = binary_interval((x & ~y).bit_count(), (y & ~x).bit_count(), REPETITIONS)
    return result


def _completion(overall, cases):
    checks = [(overall["completed"], COMPLETION["max_loss_overall"])]
    checks.extend((case["completed"], COMPLETION["max_loss_per_workflow"]) for case in cases)
    if all(cell["ci95"][0] >= -margin for cell, margin in checks):
        return "noninferior"
    if any(cell["ci95"][1] < -margin for cell, margin in checks):
        return "loss"
    return "inconclusive"


def contrast(new, old, cells, arms):
    """Compute only for complete, attested, matched observations in a single client."""
    pairs, excluded = {}, {}
    for cid in CASES:
        a, b = cells[new, cid], cells[old, cid]
        if not CASES[cid]["comparable"] or "refuse" in (a.kind, b.kind):
            excluded[cid] = {new: a.kind, old: b.kind}
        else:
            pairs[cid] = _compare(a, b)
    overall = _aggregate(pairs.values())
    grouped = {group: [cid for cid in pairs if CASES[cid]["group"] == group] for group in DESIGN["groups"]}
    groups = {group: {"cases": ids, **_aggregate([pairs[cid] for cid in ids])} for group, ids in grouped.items()}
    cohort = _aggregate([pairs[cid] for ids in grouped.values() for cid in ids])
    routing = {key: cohort[key] for key in ("first_choice", "arguments_correct")}
    completion = _completion(overall, pairs.values())
    # All arms have exactly the same fixed trial count. Compare integer sums
    # before rounding means, including refusals and both sides of reconnects.
    gates = {
        "absolute_accuracy": all(arms[new][k]["rate"] >= .95 for k in METRICS),
        "completion_nonregression": completion == "noninferior",
        "routing_improvement": any(cell["ci95"][0] > 0 for cell in routing.values()),
        "lower_input_tokens": arms[new]["input_tokens"]["total"] < arms[old]["input_tokens"]["total"],
        "no_more_calls": arms[new]["tool_calls"]["total"] <= arms[old]["tool_calls"]["total"],
        "latency": all(case["elapsed_seconds"]["within_tolerance"] for case in pairs.values()),
    }
    return {"candidate": new, "reference": old, "by_case": pairs, "not_comparable": excluded,
            "overall": overall, "routing": routing, "groups": groups, "completion": completion, "gates": gates}
