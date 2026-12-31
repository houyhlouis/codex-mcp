"""Fixed workflow keys, discovery, comparisons and client settings for routing v3."""

import hashlib
import json
from functools import lru_cache

from . import protocol as v2


def digest(value):
    return hashlib.sha256(value).hexdigest()


_raw = (v2.DATA / "protocol-v3.json").read_bytes()
DESIGN_SHA256 = digest(_raw)
DESIGN = json.loads(_raw)
for filename, expected in DESIGN["inputs"].items():
    v2._verified(v2.DATA / filename, expected)
_rows = json.loads((v2.DATA / DESIGN["cases"]["source"]).read_bytes())
CASES = {row["id"]: row for row in _rows}
ARMS = tuple(DESIGN["arms"])
FULL = {"C": "B", "candidate-core": "candidate-full"}
REFUSALS = ("full_profile_required", "unsupported", "clarification_required", "confirmation_required")
SEED = DESIGN["seed"]
SETTINGS = DESIGN["model_evidence"]["fixed_settings"]


@lru_cache(maxsize=1)
def surfaces():
    frozen = v2.load_arms()
    arms = {"B": frozen["B"], "C": frozen["C"]}
    # V3's candidates shipped in 0.5. Pin the original discovery bytes so
    # changing the development catalog cannot change the historical control.
    release = v2.RELEASE.with_name("audit-v0.5.0")
    for profile in ("full", "core"):
        name = f"candidate-{profile}"
        catalog, instructions = DESIGN["surface"]["sha256"][name]
        tools = v2._verified(release / f"tools-list-{profile}.json", catalog)
        text = v2._verified(release / f"instructions-{profile}.txt", instructions)
        arms[name] = v2.Arm(name, json.loads(tools)["tools"], text.decode("utf-8"))
    for name, arm in arms.items():
        m = arm.measurements()
        if [m["catalog_sha256"], m["instructions_sha256"]] != DESIGN["surface"]["sha256"][name]:
            raise ValueError(f"Discovery changed for {name}. Freeze a new design before comparison.")
    return arms


def route(cid, arm):
    """Resolve prespecified permission, independently of what is actually advertised."""
    case = CASES[cid]
    if arm not in ARMS:
        raise ValueError("Unknown study arm")
    legacy = arm in ("B", "C")
    reason = case.get("refusal") or (legacy and case.get("legacy_refusal"))
    if reason:
        return {"kind": "refuse", "reason": reason}
    core = case.get("core") if arm in FULL else None
    if core == "unsupported":
        return {"kind": "refuse", "reason": "unsupported"}
    if core == "refuse" or core == "legacy_refuse" and legacy:
        return {"kind": "refuse", "reason": "full_profile_required"}
    # Native discovery needs full even where 'list' is present in core.
    if core == "handoff" and arm == "candidate-core" and case.get("candidate", {}).get("tool") in (
            "codex_options", "codex_status"):
        core = None
    first = case["candidate"] if not legacy and "candidate" in case else case["gold"]
    return {"kind": "handoff" if core == "handoff" else "execute", **first}


def first_decision(cid, arm):
    action = route(cid, arm)
    if action["kind"] == "refuse":
        return {"stop": True, "reason": action["reason"]}
    if action["kind"] == "handoff":
        return {"switch": "full"}
    return {"call": {"tool": action["tool"], "arguments": action["arguments"]}}


def fixture_sha256(cid):
    """Pair the frozen seeding recipe, not random temporary paths or live result IDs."""
    case = CASES[cid]
    return digest(v2.compact([case["fixture"], case.get("setup"), DESIGN_SHA256]))


def validate_design():
    if (len(CASES) != len(_rows) or len(CASES) != DESIGN["workflow_count"]
            or set(c["group"] for c in _rows) != {None, *DESIGN["groups"]}):
        raise ValueError("Incomplete routing design")
    for cid, original in v2.CASES.items():
        row = CASES[cid]
        if (row["gold"] != original["gold"] or row["fixture"] != cid or
                row["rule"] != original["oracle"]["completion"]):
            raise ValueError(f"Historical workflow mismatch for {cid}")
    for arm, surface in surfaces().items():
        expected = {route(cid, arm).get("tool") for cid in CASES if route(cid, arm)["kind"] == "execute"}
        if expected != {item["name"] for item in surface.tools}:
            raise ValueError(f"Primary coverage mismatch for {arm}")


validate_design()
