"""Closed numeric inputs for independently supplied scenario fixtures.

Never evaluate a supplied action, string, directory, key or response. These
parameters change the actual synthetic fixture and, for scoped requests, the
operation or evidence to be verified. Only a reviewer can establish the
independence of the underlying sampling process or a prompt's correspondence.
"""

import json
import uuid
from copy import deepcopy

from .. import evidence_probe
from ..study_actions import read_json
from ..study_protocol import digest
from .catalog import DATA

GROUPS = read_json((DATA / "variants.json").read_bytes())["groups"]
TYPES = {template: name for name, group in GROUPS.items() for template in group["templates"]}


def children(spec):
    return {f"native-C{i}": i > spec["children"] - spec["direct"] for i in range(1, spec["children"] + 1)}


def artifact_data(length):
    return (evidence_probe.DATA * (1 + length // len(evidence_probe.DATA)))[:length]


def artifact_id(length):
    sha = digest(artifact_data(length))
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(["T1", "U0", "captured", None, sha, 0, None, None])))


def instruction(text, examples):
    return f"{text} [{examples} parser examples]"


def _bind(template, args, values):
    """Bind only the typed leaf fields on a deep copy of a reviewed route."""
    if "examples" in values and TYPES[template] == "work":
        target = args["spec"]["nodes"][0] if "spec" in args else args
        if "prompt" in target:  # RT-72 starts only after successful preflight.
            target["prompt"] = instruction(target["prompt"], values["examples"])
    if "after" in values:
        args["after"] = values["after"]
    if template == "RT-36":
        args["token_budget"] = values["goal_tokens"]
    if template == "DV-084":
        args.pop("task_id")
        args["task_ids"] = [f"T{i}" for i in range(1, values["tasks"] + 1)]
    if template == "DV-092":
        args["ordered_ids"] = [f"Q{i}" for i in range(values["queued"], 0, -1)]
    if "position" in values:
        args["queued_id"] = f'Q{values["position"]}'
    if template == "DV-098":
        args["artifact_id"] = artifact_id(values["byte_count"])


def bind_private(base, variant):
    """Reject extra fields, aliases, booleans, impossible relations and pilot inputs."""
    template = base["template"]
    if not isinstance(variant, dict):
        raise ValueError("A scenario requires typed fixture inputs")
    if template.startswith("S-") and not variant and base["rule"] == "refusal":
        return {**deepcopy(base), "variant": {}}
    group = TYPES.get(template)
    if group is None:
        raise ValueError("No approved variation for this template")
    bounds = GROUPS[group]["bounds"]
    if (variant.keys() != bounds.keys()
            or any(type(variant[k]) is not int or not low <= variant[k] <= high
                   for k, (low, high) in bounds.items())):
        raise ValueError("Unexpected scenario parameters or values outside their reviewed bounds")
    if (group == "children" and variant["direct"] >= variant["children"]
            or template == "DV-088" and variant["children"] > 50
            or template == "RT-14" and variant["messages"] > 50
            or group == "queue_target" and variant["position"] > variant["queued"]
            or variant.get("goal_tokens") == 5000 or variant.get("used_percent") == 10
            or variant.get("byte_count") == len(evidence_probe.DATA)
            or group == "children" and variant == {"children": 51, "direct": 50}):
        raise ValueError("Inconsistent scope or unchanged pilot input")
    row = deepcopy(base)
    row["variant"] = dict(variant)
    for key in ("gold", "candidate"):
        if key in row:
            _bind(template, row[key]["arguments"], variant)
    return row


def scenario_identity(row):
    """Identical effective scenarios collide across prompt and template aliases."""
    return {"operation": row["operation"], "objective": row["rule"], "inputs": row.get("variant", {}),
            "policy": row.get("refusal"), "forbidden": row.get("forbidden_operations", [])}


def diff(count):
    return f"--- a/parser.py\n+++ b/parser.py\n@@ -1 +1,{count} @@\n-old\n" + "+雪\n" * count
