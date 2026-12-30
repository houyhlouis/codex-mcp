"""Deterministic diagnostics on the public v3 workflows and the same-name repair."""

from collections import Counter
from math import fsum, log
import re
from statistics import median

from scripts.audit_v050.public import require
from scripts.routing import study_protocol as v3
from .reference import INVENTORY, control
from .scores import ARCHIVE, PROTOCOL, canonical, read


def bm25(tools, arm, *, target_for=None):
    """Appendix B. Use only names and summaries, one vote per distinct query term."""
    def terms(text):
        return re.findall("[a-z]+", text.lower())

    docs = {t["name"]: Counter(terms(t["name"] + " " + t["description"])) for t in tools}
    n = len(docs)
    mean = sum(d.total() for d in docs.values()) / n
    df = Counter(term for doc in docs.values() for term in doc)
    idf = {word: log(1 + (n - count + .5) / (count + .5)) for word, count in df.items()}
    ranks = {}
    for cid, case in v3.CASES.items():
        if not case["comparable"] or any(v3.route(cid, a)["kind"] != "execute" for a in ("B", "candidate-full")):
            continue
        query = sorted(set(terms(case["prompt"])))

        def score(name):
            doc = docs[name]
            penalty = 1.5 * (.25 + .75 * doc.total() / mean)
            return fsum(idf[q] * doc[q] * 2.5 / (doc[q] + penalty) for q in query if q in doc)

        route = v3.route(cid, arm)
        target = target_for(cid, route) if target_for else route["tool"]
        order = sorted(docs, key=lambda name: (-score(name), name))
        ranks[cid] = {"target": target, "rank": order.index(target) + 1, "first": order[0]}
    values = [r["rank"] for r in ranks.values()]
    require(len(values) == 62, "Changed common v3 search cohort")
    return {"cases": len(values), "top1": values.count(1), "top3": sum(v <= 3 for v in values),
            "top5": sum(v <= 5 for v in values), "rank_p50": median(values),
            "mrr": fsum(1 / v for v in values) / len(values), "ranks": ranks}


def coverage(arm):
    """Direct choice coverage excludes refusals and authorized profile switches."""
    from tests.history import ToolProfile

    surface = v3.surfaces()[arm]
    ops = ToolProfile(surface.profile).operations
    choices = {(t["name"], value) for t in surface.tools for value in ops[t["name"]].choices}
    rows = [v3.route(cid, arm) for cid in v3.CASES]
    direct = {(r["tool"], ops[r["tool"]].select(r["arguments"])) for r in rows if r["kind"] == "execute"}
    require(direct <= choices, "Unknown registry choice")
    return {"choices": len(choices), "direct_choices": len(direct), **Counter(r["kind"] for r in rows)}


def repair_checks(profile, tools, text):
    """Compare the captured D surface to the current frontend and archived v0.5 probes."""
    from jsonschema import Draft202012Validator
    from codex_local_mcp.catalog_routes import frontend_call
    from codex_local_mcp.mcp_presentation import instructions_for
    from codex_local_mcp.profiles import ToolProfile, catalog_for
    from tests.test_catalog_delivery import field_schema

    def selector(schema, key):
        field = field_schema(schema, key)
        return [key in schema.get("required", []), {k: field[k] for k in ("type", "enum", "default") if k in field}]

    require(canonical(tools) == canonical(catalog_for(PROTOCOL, profile)) and text == instructions_for(profile),
            "Run repair diagnostics with the frontend that produced the capture")
    inventory = read(ARCHIVE / "digests.json", INVENTORY)
    probes = read(ARCHIVE / "probes.json", inventory["archive"]["probes.json"])["choices"][profile]
    old = control("0.5.0", profile)[0]
    ops = ToolProfile(profile).operations
    registry = [(t["name"], ops[t["name"]].field, key) for t in tools for key in ops[t["name"]].choices]
    require(canonical(registry) == canonical([(p["tool"], p["field"], p["choice"]) for p in probes]),
            "Changed v0.5 names or selector choices")
    defaults, validators = {}, {}
    for before, tool in zip(old, tools, strict=True):
        name, schema = tool["name"], tool["inputSchema"]
        op = ops[name]
        require(canonical(tool["annotations"]) == canonical(op.annotations()), "Changed operation hints")
        if op.field:
            require(canonical(selector(before["inputSchema"], op.field)) == canonical(selector(schema, op.field)),
                    f"Changed selector or default for {name}")
        defaults[name] = {k: f["default"] for k in schema["properties"] if "default" in (f := field_schema(schema, k))}
        validators[name] = Draft202012Validator(schema)
    for row in probes:
        name, sample = row["tool"], row["arguments"]
        filled = {**defaults[name], **sample}
        for args in (sample, filled):
            require(validators[name].is_valid(args) and canonical(ops[name].select(args)) == canonical(row["choice"]),
                    f"Invalid or changed choice for {name}")
        require(canonical(frontend_call(name, sample, profile)) == canonical(frontend_call(name, filled, profile)),
                f"Prefill changed dispatch for {name}")
    return {"names_and_hints_checked": len(tools), "choices_checked": len(registry),
            "prefill_schema_valid": len(probes), "prefill_dispatch_unchanged": len(probes),
            "archived_schema_rejections": sum(not p["prefill_schema_valid"] for p in probes),
            "archived_frontend_rejections": sum(p["prefill_frontend_error"] is not None for p in probes)}
