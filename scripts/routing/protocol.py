"""Paired eager-loading protocol and the four advertised surfaces."""

import copy
import hashlib
import json
import random
from dataclasses import dataclass
from pathlib import Path

from codex_local_mcp import mcp_presentation, profiles

DATA = Path(__file__).resolve().parent
VERSION = "2025-11-25"
AUDIT_SHA256 = "33e9afd5d1e45f31f3945540d10714f780aaa27c2fd7daf9a39671fd1aaf68f5"
CATALOG_SHA256 = "a365e745481ba247a2a5b6fc72c84160167b9507d96cd54e489e76b08b39b293"
INSTRUCTIONS_SHA256 = "0766abe76fb55a9ef5621c597a4a55258658f3d4e0121883c803b33dcceb2757"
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


def load_arms():
    baseline = json.loads((DATA / "unchanged_full.json").read_bytes())["tools"]
    a = Arm("A", baseline, (DATA / "baseline-instructions.txt").read_bytes().decode("utf-8"))
    b = Arm("B", profiles.catalog_for(VERSION, "full"), mcp_presentation.instructions_for("full"))
    c = Arm("C", profiles.catalog_for(VERSION, "core"), mcp_presentation.instructions_for("core"))
    merged = copy.deepcopy([tool for tool in b.tools if tool["name"] != "codex_delegate"])
    send = next(tool for tool in merged if tool["name"] == "codex_send")
    delegate = next(tool for tool in b.tools if tool["name"] == "codex_delegate")
    send["description"] = MERGED_DESCRIPTION
    properties = send["inputSchema"]["properties"]
    properties["mode"]["enum"].append("delegate")
    properties["contract"] = copy.deepcopy(delegate["inputSchema"]["properties"]["contract"])
    d = Arm("D", merged, b.instructions.replace("codex_delegate", 'codex_send with mode="delegate"'))
    return {arm.name: arm for arm in (a, b, c, d)}


def schedule(arms, cases, repetitions, seed):
    trials = [(arm, case, rep) for rep in range(1, repetitions + 1) for case in cases for arm in arms]
    random.Random(seed).shuffle(trials)
    return trials
