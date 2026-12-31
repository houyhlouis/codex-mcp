"""TDQS 1.2 arithmetic. Keep displayed values, exact checks and decisions separate."""

from decimal import Decimal, ROUND_HALF_UP
import json
from pathlib import Path
from statistics import median

from scripts.audit_v050.capture import compact, digest
from scripts.audit_v050.public import DIMENSIONS, SERVER, require
from scripts.routing.v4.mapping import SUCCESSORS

ROOT = Path(__file__).resolve().parents[2]
ARCHIVE = ROOT / "tests/fixtures/audit-v0.5.0"
HISTORY = "c35905b8024f86edf78b57a3fea5aba211ac2163eae132e2d060315e9b372d8c"
PROTOCOL = "2025-11-25"
SPEC = "1.2"
WEIGHTS = dict(zip(DIMENSIONS, (25, 20, 20, 15, 10, 10), strict=True))
REQUIRED = set(("settings options events goal terminals respond send resume get plans projects worktrees "
                "compact queue start import prompt_human interrupt").split())
# Reviewed independently of readOnlyHint. Mixed-effect tools and output budget
# enforcement count as consequential. Restrict the exception to known reads.
PASSIVE = set(("status list options get events history requests check_server find_chats discover_options "
               "inspect_task wait read_events read_history read_requests").split())


def parse(data):
    def unique(pairs):
        result = dict(pairs)
        require(len(pairs) == len(result), "Duplicate JSON key")
        return result

    value = json.loads(data, object_pairs_hook=unique)
    compact(value)  # Also reject non-finite numbers and broken Unicode.
    return value


def read(path, sha256=None):
    raw = path.read_bytes()
    require(sha256 is None or digest(raw) == sha256, f"Digest mismatch for {path.name}")
    return parse(raw)


def canonical(value):
    return compact(value, sort=True)


def write(path, value):
    raw = canonical(value)
    with path.open("xb") as out:
        out.write(raw)
    return digest(raw)


def archive(version):
    history = read(ARCHIVE / "history.json", HISTORY)
    require(history["weights_percent"] == WEIGHTS and history["version"] == SPEC, "Historical spec mismatch")
    release = history["releases"][version]
    panels = read(ROOT / release["panels"], release["panels_sha256"]) if release["panels"] else None
    return release, panels


def grade(number):
    return "A" if number >= Decimal("3.5") else "B" if number >= 3 else "C" if number >= 2 else "D"


def tenth(value):
    return value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def vector(dimensions, labels):
    require(dimensions.keys() == labels.keys() and
            all(type(v) is int and 1 <= v <= 5 for v in dimensions.values()), "Incomplete or invalid dimensions")


def measure(tools, server):
    """Use the unrounded mean of displayed tenths, even when a half-tie differs."""
    scores, exceptions, recomputed = {}, {}, {}
    require(tools, "Missing tool scores")
    for name, row in tools.items():
        dims = row["dimensions"]
        vector(dims, WEIGHTS)
        exact = Decimal(sum(weight * dims[k] for k, weight in WEIGHTS.items())) / 100
        recomputed[name] = float(tenth(exact))
        require(type(row["score"]) in (int, float), f"Invalid score for {name}")
        score = Decimal(str(row["score"]))
        require(score.is_finite() and 1 <= score <= 5 and score == tenth(score)
                and row["grade"] == grade(score), f"Invalid grade or score for {name}")
        scores[name] = score
        if score != tenth(exact):
            exceptions[name] = {"exact": str(exact), "half_up": recomputed[name], "displayed": float(score)}

    n = len(scores)
    total, floor = sum(scores.values()), min(scores.values())
    quality = tenth((6 * total + 4 * n * floor) / (10 * n))
    metrics = {"mean": total / n, "minimum": floor, "quality": quality,
               "C_or_worse": sum(v < 3 for v in scores.values()),
               "cells_below_3": sum(v < 3 for row in tools.values() for v in row["dimensions"].values())}
    if server is not None:
        vector(server, SERVER)
        coherence = tenth(Decimal(sum(server.values())) / 4)
        metrics.update(coherence=coherence, overall=tenth((7 * quality + 3 * coherence) / 10))
        metrics.update({"server/" + label: value for label, value in server.items()})
    for key in WEIGHTS:
        metrics["mean/" + key] = Decimal(sum(row["dimensions"][key] for row in tools.values())) / n
    return {"metrics": metrics, "scores": scores, "half_up": recomputed, "rounding_exceptions": exceptions}


def historical(version):
    release, panels = archive(version)
    if panels is None:
        return None
    result = measure(panels["tools"], panels["server_dimensions"])
    require(result["rounding_exceptions"] == release["rounding_exceptions"], "Changed historical exceptions")
    if "overall" in result["metrics"]:
        require(result["metrics"]["overall"] == Decimal(str(panels["overall_score"])), "Historical mismatch")
    return result


def successors(names):
    """Resolve the same-name control, proposal or a partial adoption of its changes."""
    old = set(SUCCESSORS)
    names = set(names)
    mapping = {}
    for source, targets in SUCCESSORS.items():
        found = names.intersection((source, *targets))
        require(source in found or set(targets) <= found, f"No full successor for {source}")
        if source == "codex_fork" and source in found:
            found = {source}
        mapping[source] = sorted(found)
    require(old == archive("0.5.0")[1]["tools"].keys() and
            set().union(*mapping.values()) == names, "Unmapped full catalog")
    return mapping


def targets(tools, *, local=False):
    """Attach each threshold to every successor. Multiple roles use the strictest floor."""
    mapping = successors(tools)
    limits = {"overall": "3.9" if local else "3.8", "quality": "3.7", "coherence": "4.0",
              "mean": "4.0" if local else "3.90", "minimum": "3.5" if local else "3.4",
              "C_or_worse": "0", "cells_below_3": "4"}
    for prefix, keys, floors in (("server/", SERVER, ("4", "5", "3", "4")),
                                 ("mean/", WEIGHTS, ("4.2", "4", "3.9", "3.6", "4", "3.8"))):
        limits.update({prefix + key: floor for key, floor in zip(keys, floors, strict=True)})
    extra = {"overall": "4.0"}
    retained = set()
    baseline = archive("0.5.0")[1]["tools"]
    for source, names in mapping.items():
        role = source.removeprefix("codex_")
        for name in names:
            if role in REQUIRED:
                limits["tool/" + name] = "3.8"
            if role in ("organize", "revert"):
                extra["tool/" + name] = "4.0" if role == "organize" else "3.9"
            if local and baseline[source]["grade"] == "A":
                retained.add(name)
    for name in tools:
        if name.removeprefix("codex_") not in PASSIVE:
            for label in ("Purpose", "Usage Guidelines", "Behavior"):
                limits[name + "/" + label] = "3"
    return limits, extra, retained


def values(tools, result):
    metrics = result["metrics"].copy()
    metrics.update({"tool/" + name: score for name, score in result["scores"].items()})
    for name, row in tools.items():
        metrics.update({name + "/" + label: v for label, v in row["dimensions"].items()})
    return metrics


def decision(runs, names, *, local=False):
    limits, extra, retained = targets(names, local=local)
    observed = {k: median(run[k] for run in runs) for k in limits.keys() | extra.keys()}
    for name in retained:
        key = "lowest/" + name
        limits[key] = "3.5"
        observed[key] = min(run["tool/" + name] for run in runs)

    def missed(criteria):
        failures = {}
        for k, target in criteria.items():
            bound = Decimal(target)
            maximum = k in ("cells_below_3", "C_or_worse")
            if (observed[k] > bound if maximum else observed[k] < bound):
                failures[k] = observed[k]
        return failures

    failed, stretch = missed(limits), missed(extra)
    return {"required": limits, "maximums": ["cells_below_3", "C_or_worse"], "missed": failed,
            "aspirational": extra, "missed_aspirational": stretch, "met": not failed,
            "all_objectives_met": not (failed or stretch)}
