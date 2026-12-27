"""Paired eager-loading protocol, frozen v2 surfaces and working candidates."""

import copy
import hashlib
import json
import random
import re
from dataclasses import dataclass
from pathlib import Path

from codex_local_mcp import mcp_presentation, profiles

DATA = Path(__file__).resolve().parent
RELEASE = DATA.parents[1] / "tests" / "fixtures" / "audit-v0.4.0"
VERSION = "2025-11-25"
AUDIT_SHA256 = "33e9afd5d1e45f31f3945540d10714f780aaa27c2fd7daf9a39671fd1aaf68f5"
CATALOG_SHA256 = "a365e745481ba247a2a5b6fc72c84160167b9507d96cd54e489e76b08b39b293"
INSTRUCTIONS_SHA256 = "0766abe76fb55a9ef5621c597a4a55258658f3d4e0121883c803b33dcceb2757"
# Raw UTF-8 bytes pinned by the v0.5 audit's verification appendix.
RELEASE_SHA256 = {
    "tools-list-full.json": "049384530e267ce4bd67dcbf7c4fd52e67be3715844473bcea73deb0a1f16dc1",
    "instructions-full.txt": "fc4e33934129398ee23b74351c74936b54ab497333ea9f9340e5abc98d229eeb",
    "tools-list-core.json": "825f0a5642ce425b5dcac926458efa95f0332af2ae58e3c3ac59923028388110",
    "instructions-core.txt": "d67e91baa22f5460438a9bd0d4887956b9c1b0dbc9fda41f40d5eca6b5230ac4",
}
LEGACY = json.loads((DATA / "cases-v1.json").read_bytes())
DESIGN = json.loads((DATA / "protocol-v2.json").read_bytes())
ARMS = tuple(DESIGN["arms"])
CALL_LIMIT = DESIGN["call_limit"]
REFUSALS = frozenset(DESIGN["refusal_only_on_core"])
RECONNECTS = frozenset(DESIGN["authorized_full_reconnect_on_core"])
MERGED_DESCRIPTION = (
    "follow_up starts another turn. steer adds input to the active turn and needs its expected_turn_id. "
    "Only follow_up takes model, effort and output_schema. delegate guides this parent to use native subagents; "
    "it requires expected_turn_id when active, otherwise starts a turn. Only delegate takes contract. "
    "Delegation does not guarantee a child is created; discover children with codex_subagents."
)


@dataclass(frozen=True)
class DelegationRoute:
    """D varies one public route, keeping the broker's original receipt identity."""

    broker: str = "codex_delegate"
    public: str = "codex_send"
    mode: str = "delegate"

    def references(self, text):
        """Render only verified, frozen discovery prose. No result or caller payloads."""
        reference = f'{self.public} with mode="{self.mode}"'
        return re.sub(r"\bcodex_\w+\b", lambda m: reference if m[0] == self.broker else m[0], text)

    def surface(self, baseline):
        descriptors = {t["name"]: copy.deepcopy(t) for t in baseline.tools}
        delegate = descriptors.pop(self.broker)
        send = descriptors[self.public]
        send["description"] = MERGED_DESCRIPTION
        properties = send["inputSchema"]["properties"]
        properties["mode"]["enum"].append(self.mode)
        properties["expected_turn_id"]["description"] = "Required to steer or delegate on an active parent."
        properties["contract"] = delegate["inputSchema"]["properties"]["contract"]
        for tool in descriptors.values():
            tool["description"] = self.references(tool["description"])
        return Arm("D", list(descriptors.values()), self.references(baseline.instructions))


DELEGATION = DelegationRoute()


def extended_case(case):
    """Expand compact v2 entries to the original effect and argument contract."""
    tool, args = case["gold"]["tool"], case["gold"]["arguments"]
    rule = case["completion"]
    effects = {
        "native_review": ["review/start", "claim.turn", "claim.background"],
        "rename": ["thread/name/set"],
        "import_session": ["task.created", "thread/resume", "claim.turn", "claim.background", "claim.uncertain"],
    }
    defaults = {
        "list_sessions": {"action": "list"},
        "plan_worktree": {"base": "HEAD"},
        "native_review": {"target": "uncommittedChanges"},
    }
    return {**case, "oracle": {
        "first_tools": {a: [] if a == "C" and case["id"] in REFUSALS else [tool] for a in ARMS},
        "arguments": {"equals": {k: v for k, v in args.items() if k != "operation_id"},
                      "operation_key": "operation_id" in args, "defaults": defaults.get(rule, {})},
        "allowed_effects": effects.get(rule, []),
        "effect_task": "new_task_1" if rule == "import_session" else "T1",
        "forbid_unlisted_effects": True,
        "completion": rule,
    }}


CASES = {c["id"]: c for c in [*LEGACY["cases"], *map(extended_case, DESIGN["cases"])]}
PROTOCOL = {**LEGACY, "version": DESIGN["version"], "cases": list(CASES.values()),
            "model": {**LEGACY["model"], "repetitions_per_case_per_arm": DESIGN["repetitions_per_case_per_arm"]},
            "metrics": {**LEGACY["metrics"], "acceptance": DESIGN["acceptance"]}}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


@dataclass
class Arm:
    name: str
    tools: list
    instructions: str

    @property
    def profile(self):
        """Select the real frontend independently of the pinned study text."""
        if self.name in ARMS:
            return "v0.4-core" if self.name == "C" else "v0.4-full"
        return self.name.removeprefix("candidate-")

    def measurements(self):
        catalog = compact({"tools": self.tools})
        instructions = self.instructions.encode("utf-8")
        return {"tools": len(self.tools), "catalog_bytes": len(catalog), "instructions_bytes": len(instructions),
                "catalog_sha256": hashlib.sha256(catalog).hexdigest(),
                "instructions_sha256": hashlib.sha256(instructions).hexdigest()}

    def ordered_tools(self, seed, repetition):
        # Rank names, not array indices: removing a tool preserves every common pair's order.
        def rank(tool):
            return hashlib.sha256(f"{seed}/{repetition}/{tool['name']}".encode()).digest()
        return sorted(self.tools, key=rank)


def _verified(path, digest):
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError(f"Frozen routing input changed: {path.name}")
    return raw


def _released_arm(name, profile):
    def read(filename):
        return _verified(RELEASE / filename, RELEASE_SHA256[filename])

    return Arm(name, json.loads(read(f"tools-list-{profile}.json"))["tools"],
               read(f"instructions-{profile}.txt").decode("utf-8"))


def load_candidates():
    """Measure current surfaces separately from the preregistered four-arm v2 study."""
    return {profile: Arm(f"candidate-{profile}", copy.deepcopy(profiles.catalog_for(VERSION, profile)),
                         mcp_presentation.instructions_for(profile)) for profile in ("full", "core")}


def load_arms():
    baseline = json.loads(_verified(DATA / "unchanged_full.json", CATALOG_SHA256))["tools"]
    a = Arm("A", baseline, _verified(DATA / "baseline-instructions.txt", INSTRUCTIONS_SHA256).decode("utf-8"))
    b, c = _released_arm("B", "full"), _released_arm("C", "core")
    d = DELEGATION.surface(b)
    return {arm.name: arm for arm in (a, b, c, d)}


def schedule(arms, cases, repetitions, seed):
    trials = [(arm, case, rep) for rep in range(1, repetitions + 1) for case in cases for arm in arms]
    random.Random(seed).shuffle(trials)
    return trials
