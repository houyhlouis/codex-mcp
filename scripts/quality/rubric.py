"""Reconstruct both controls, calibrate each judge, then test stability across all six runs."""

from collections import Counter
from decimal import Decimal
from statistics import median

from scripts.audit_v050.public import DIMENSIONS, SERVER, require
from .public import check_aggregate
from .reference import CONTROLS, ORDERS
from .scores import archive, decision, measure, values


def extract(report):
    """Cross-check the reference scorer from its six tool and four server dimensions."""
    def dimensions(labels, row):
        return {key: row[field] for key, field in labels.items()}

    rows = report.tools
    tools = {row.name: {"score": row.tdqs, "grade": row.tier, "dimensions": dimensions(DIMENSIONS, row.scores)}
             for row in rows}
    server = report.server_score
    require(server.scored_tool_count == server.tool_count == len(rows) == len(tools), "Incomplete scoring")
    result = measure(tools, dimensions(SERVER, vars(server)))
    require(not result["rounding_exceptions"], "Unexpected reference rounding")
    check_aggregate(result, {"definition_quality": [server.description_quality_tier, server.description_quality_score],
                             "coherence": [server.coherence_tier, server.coherence_score],
                             "overall": [server.overall_tier, server.overall_score],
                             "mean": server.mean_tdqs, "minimum": server.min_tdqs})
    return values(tools, result), {row.name: row.flags for row in rows if row.flags}


def calibration(runs):
    references, recognized = {}, []
    for arm, version in CONTROLS.items():
        panels = archive(version)[1]
        require(set(runs[arm]) == set(ORDERS), "Incomplete control orders")
        med = median(row["overall"] for row in runs[arm].values())
        published = Decimal(str(panels["overall_score"]))
        references[arm] = {"median": med, "published": published, "error": abs(med - published)}
        if arm == "v05-full":
            weak = [name for name, row in panels["tools"].items() if row["grade"] == "C"]
            require(len(weak) == 14, "Changed calibration set")
            recognized = sorted(name for name in weak if median(
                row["tool/" + name] for row in runs[arm].values()) <= 3)
    calibrated = (references["v04-full"]["median"] > references["v05-full"]["median"]
                  and all(row["error"] <= Decimal("0.2") for row in references.values())
                  and len(recognized) >= 10)
    return {"controls": references, "recognized_C": recognized, "calibrated": calibrated}


def evaluate(runs, names, flags):
    """Use one median per judge. C recurrence applies even across different judges."""
    require(len(runs) == 2, "Missing judge")
    names = set(names)
    results, bad = [], Counter()
    for judge in runs:
        candidate = judge["selected"]
        require(set(candidate) == set(ORDERS), "Incomplete candidate orders")
        observations = list(candidate.values())
        for row in observations:
            bad.update(name for name in names if row["tool/" + name] < 3)
        targets = decision(observations, names, local=True)
        margin = median(candidate[k]["overall"] - judge["v04-full"][k]["overall"] for k in ORDERS)
        lowest = min(row["overall"] for row in observations)
        stable = lowest >= Decimal("3.7") and margin >= Decimal("0.4")
        results.append({**calibration(judge), "targets": targets, "median_margin": margin, "lowest": lowest,
                        "median": median(row["overall"] for row in observations),
                        "median_floor": median(row["minimum"] for row in observations),
                        "median_mean": median(row["mean"] for row in observations), "stable": stable})
    repeated = sorted(name for name, count in bad.items() if count >= 2)
    calibrated = all(j["calibrated"] for j in results)
    meets = (calibrated and not flags and not repeated and
             all(j["stable"] and j["targets"]["met"] for j in results))
    return {"judges": results, "repeated_C_or_worse": repeated, "flags": flags, "calibrated": calibrated,
            "meets_numeric_gates": meets,
            "including_aspirational": meets and all(j["targets"]["all_objectives_met"] for j in results)}
