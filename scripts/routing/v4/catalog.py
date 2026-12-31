"""Frozen controls and explicitly supplied development surfaces for routing v4."""

import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .. import protocol as v2
from ..study_actions import read_json
from ..study_protocol import digest, surfaces
from .mapping import NAMES

DATA = Path(__file__).resolve().parent
DESIGN_BYTES = (DATA / "protocol-v4.json").read_bytes()
DESIGN = read_json(DESIGN_BYTES)
SEED = DESIGN["seed"]
ARMS = tuple(DESIGN["arms"])
HISTORICAL = tuple(DESIGN["historical"])
FULL = {a: a.replace("-core", "-full") for a in (*ARMS, *HISTORICAL) if a.endswith("-core")}
FROZEN = {"v04-full": "B", "v04-core": "C", "v05-full": "candidate-full", "v05-core": "candidate-core"}
_BUNDLE = ContextVar("routing_v4_bundle", default={})


def require(condition, message):
    if not condition:
        raise ValueError(message)


def available(arm):
    return arm in FROZEN or arm in _BUNDLE.get()


def surface(arm):
    if arm in FROZEN:
        return surfaces()[FROZEN[arm]]
    require(available(arm), "Missing explicit discovery bundle for " + arm)
    return _BUNDLE.get()[arm]


def _check(arm, candidate):
    names = set()
    require(candidate.instructions.strip(), "Empty instructions")
    for tool in candidate.tools:
        require(isinstance(tool, dict) and isinstance(tool.get("name"), str)
                and re.fullmatch("codex_[a-z_]+", tool["name"]) and tool["name"] not in names
                and isinstance(tool.get("description"), str) and tool["description"].strip()
                and isinstance(tool.get("inputSchema"), dict) and tool["inputSchema"].get("type") == "object",
                "Incomplete or duplicate public tool")
        names.add(tool["name"])
    profile = arm.split("-")[-1]
    base = surface("v05-" + profile)
    expected = {t["name"] for t in base.tools}
    require(candidate.measurements() != base.measurements(), "Unchanged control cannot represent a treatment")
    if arm != "repaired-full" and names != expected:
        expected = {NAMES[name] for name in expected} | {"codex_wait"}
    require(names == expected, "Arm does not implement the registered public names")


def verify_repair(directory, metadata):
    """Require both measured D captures and independently generated live discovery."""
    require(directory and set(metadata) == set(ARMS), "Supply both repair captures and all six arms")
    for profile in ("full", "core"):
        arm = "candidate-" + profile
        require(metadata[arm]["source"] == "generated", "Retained repair requires --live-candidate")
        folder = directory / ("repaired-" + profile)
        live = surface(arm)
        files = {"catalog_sha256": "tools-list.json", "instructions_sha256": "instructions.txt",
                 "manifest_sha256": "manifest.json"}
        raw = {key: (folder / name).read_bytes() for key, name in files.items()}
        pins = DESIGN["retained_repair"][profile]
        require({key: digest(body) for key, body in raw.items()} == pins
                and raw["catalog_sha256"] == v2.compact({"tools": live.tools})
                and raw["instructions_sha256"] == live.instructions.encode(),
                f"Retained repair requires the pinned live {profile} catalog and instructions")
        metadata[arm]["repair_manifest_sha256"] = pins["manifest_sha256"]


@contextmanager
def bundle(arms, directory=None, live=False, presentation="primary"):
    """Load once, including the authorized handoff destinations. Never substitute an absent arm."""
    selected = sorted(set(arms) | {FULL[a] for a in arms if a in FULL})
    extra, projections, metadata = {}, {}, {}
    for arm in selected:
        location = directory / arm if directory else None
        if live and arm.startswith("candidate-"):
            current = v2.load_candidates()[arm.split("-")[-1]]
            extra[arm] = current
            source = "generated"
        elif arm in FROZEN:
            current = surface(arm)
            source = "frozen"
        else:
            require(location, "Supply --bundle-dir with " + arm)
            catalog = read_json((location / "tools-list.json").read_bytes())
            text = (location / "instructions.txt").read_bytes().decode("utf-8")
            require(isinstance(catalog, dict) and catalog.keys() == {"tools"}
                    and isinstance(catalog["tools"], list), "Expected a tools/list result")
            current = v2.Arm("candidate-" + arm.split("-")[-1], catalog["tools"], text)
            extra[arm] = current
            source = "bundle"
        if arm in extra:
            _check(arm, current)
        metadata[arm] = {"source": source, **current.measurements()}
        if presentation == "client-projection":
            require(location, "Supply --bundle-dir with the client projections")
            projection = read_json((location / "projection.json").read_bytes())
            require(isinstance(projection, list) and
                    all(isinstance(t, dict) and isinstance(t.get("description"), str)
                        and isinstance(t.get("parameters"), dict) for t in projection)
                    and sorted(t["name"] for t in projection) == sorted(t["name"] for t in current.tools),
                    "Incomplete client projection")
            projections[arm] = projection
            metadata[arm]["projection_sha256"] = digest(v2.compact(projection))
    token = _BUNDLE.set(extra)
    try:
        yield metadata, projections
    finally:
        _BUNDLE.reset(token)


def ordered(arm, cid, presentation, projections):
    """A different permutation per scenario. Shared names retain their relative ordering."""
    tools = surface(arm).ordered_tools(SEED, cid)
    if presentation == "client-projection":
        items = {t["name"]: t for t in projections[arm]}
        return [items[t["name"]] for t in tools]
    if presentation == "truncated":
        # A diagnostic for hosts clipping the end of a list.
        return tools[:(len(tools) + 1) // 2]
    return tools
