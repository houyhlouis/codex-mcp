"""Typed, local-only fixture variation. This module accepts no prompt or remote input."""

from contextlib import ExitStack, contextmanager
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import supervision
from tests.helpers import read_fake_history

from .. import evidence_probe, fixture
from ..protocol import compact
from ..study_actions import read_json
from ..study_protocol import digest
from . import variants


def prepare_thread(f, thread, name):
    v = f.variant
    if name == "T1" and "messages" in v:
        thread["turns"][0]["items"].extend(
            {"id": f"saved-{n}", "type": "agentMessage", "text": f"Saved parser note {n}"}
            for n in range(1, v["messages"]))
    if name == "C1" and "children" in v and f.rule != "enumerate_children":
        for key, direct in list(variants.children(v).items())[1:]:
            f.task(key.removeprefix("native-"), "idle", parent="P1", direct=direct)
    if name == "T1" and "prior_claims" in v:
        for i in range(v["prior_claims"]):
            f.store.event("T1", "item/completed", {"threadId": "native-T1", "turnId": "U0",
                "item": {"type": "agentMessage", "id": f"prior-{i}", "text": f"Earlier claim {i}"}})


def native_seed(f):
    """Apply any variation after v2 populates threads, before the fake loads them."""
    v = f.variant
    if "saved_turns" in v:
        f.threads["native-root"]["turns"] = [
            {"id": f"N{i}", "status": "completed", "items": [{"id": f"M{i}", "type": "agentMessage",
                                                          "text": f"Saved exchange {i}"}]}
            for i in range(1, v["saved_turns"] + 1)]
    if "lines" in v:
        f.threads["native-T1"]["fixture_patch"] = "+ café parser\n" * v["lines"]
    if "rows" in v:
        thread = next(t for t in f.threads.values() if t.get("fixture_drive_on_read") in ("approval", "parent"))
        thread["fixture_question"] = f"Which database for {v['rows']} rows?"
        thread["fixture_command"] = f"printf fixture-{v['rows']}-rows"
    if "processes" in v and f.rule == "terminals":
        f.threads["native-T1"]["fixture_drive_on_read"] = "hold"
    if v:
        (f.state / "fake-history.json").write_bytes(compact(f.threads))


def fake(f):
    """Only change fixed literals in the installed private test double."""
    path = Path(f.config.codex)
    source = original = path.read_text("utf-8")
    replacements = {}
    if f.rule in ("clean", "terminate") or "processes" in f.variant:
        replacements['thread["background"] = []  # A new app-server'] = "pass  # A new app-server"
    if "rows" in f.variant:
        replacements['"command": "printf fixture"'] = '"command": thread["fixture_command"]'
    for old, new in replacements.items():
        if source.count(old) != 1:
            raise ValueError("Review routing seed after a fake backend change")
        source = source.replace(old, new)
    if source != original:
        path.write_text(source, "utf-8")


def inventory(f):
    """Extend the synthetic catalog returned by the acknowledged fake method."""
    v = f.variant
    original = f.service.backend.call
    first_model = None

    async def read(method, params, **options):
        nonlocal first_model
        reply = await original(method, params, **options)
        if method == "model/list" and "models" in v:
            if first_model is None:
                first_model = reply["data"][0]
            i = int(params.get("cursor") or 0)
            if i >= 2:
                name = f"model-{i}"
                reply["data"] = [{**first_model, "model": name, "id": name, "displayName": name, "isDefault": False}]
            reply["nextCursor"] = str(i + 1) if i + 1 < v["models"] else None
        if method == "skills/list" and "enabled" in v:
            group, = reply["data"]
            skill, = group["skills"]
            group["skills"] = [{**skill, "name": f"fixture-skill-{i}", "enabled": i < v["enabled"],
                                "path": str(Path(f.config.codex).parent / f"fixture-skill-{i}" / "SKILL.md")}
                               for i in range(v["enabled"] + v["disabled"])]
        return reply

    f.service.backend.call = read


@contextmanager
def prepare(f, case):
    """All global overrides are scoped to seed construction."""
    v = f.variant
    fake(f)
    if "models" in v or "enabled" in v:
        inventory(f)
    if "models" in v:
        (f.state / "models.json").write_bytes(compact([
            "test-model", "small", *(f"model-{i}" for i in range(2, v["models"]))]))
    if "examples" in v:
        (f.project / "samples.txt").write_bytes(b"".join(f"a,{n}\n".encode() for n in range(v["examples"])))
    if "enabled" in v:
        (f.project / "skills.json").write_bytes(compact([i < v["enabled"] for i in range(v["enabled"] + v["disabled"])]))
    if "registered" in v:
        for n in range(1, v["registered"]):
            path = f.project.parent / f"existing-{n}"
            path.mkdir()
            f.path_aliases[str(path)] = f"/fixture/existing-{n}"
            f.path_aliases[f.service.register_project(path)["id"]] = f"existing-project-{n}"
    if "tasks" in v:
        for i in range(3 if case == "RT-02" else 2, v["tasks"] + 1):
            f.task(f"T{i}", "completed", f"U{i}")
    if "used_percent" in v:
        (f.state / "fixture-rate-limits.json").write_bytes(compact({
            "result": {"rateLimits": {"primary": {"usedPercent": v["used_percent"]}}}}))
    if f.rule == "plan_worktree" and "source_lines" in v:
        (f.project / "parser.py").write_bytes(f.source)
    with ExitStack() as stack:
        if "children" in v:
            stack.enter_context(patch.object(fixture, "CHILDREN", variants.children(v)))
        if "additions" in v:
            stack.enter_context(patch.object(evidence_probe, "DIFF", variants.diff(v["additions"])))
        if "byte_count" in v:
            stack.enter_context(patch.object(evidence_probe, "DATA", variants.artifact_data(v["byte_count"])))
        if case == "RT-27" and "examples" in v:
            submit = f.service.scheduler.submit

            def seed_plan(spec):
                spec = deepcopy(spec)
                node, = spec["nodes"]
                node["prompt"] = variants.instruction(node["prompt"], v["examples"])
                return submit(spec)

            stack.enter_context(patch.object(f.service.scheduler, "submit", seed_plan))
        yield


def finish(f):
    v = f.variant
    if "events" in v or "after" in v:
        end = v["events"] if "events" in v else v["after"] + v["records"]
        with f.store.transaction():
            while f.store.highwater() < end:
                f.store.event("T1" if "after" in v else None, "fixture/progress", {"step": f.store.highwater() + 1})
    for n in range(v.get("prior_decisions", 0)):
        supervision.save_receipt(f.store, {"request_id": f"past-{n}", "task_id": "T1", "turn_id": "U0",
                                           "decision": "decline", "delivery": "not_sent"})


def facts(f):
    """Evidence read back from actual fixture data, never from operator labels."""
    v, result = f.variant, {}
    if "examples" in v:
        result["examples"] = len((f.project / "samples.txt").read_bytes().splitlines())
    if "enabled" in v:
        skills = read_json((f.project / "skills.json").read_bytes())
        result.update(enabled=skills.count(True), disabled=skills.count(False))
    if "models" in v:
        result["models"] = len(read_json((f.state / "models.json").read_bytes()))
    if "used_percent" in v:
        limits = read_json((f.state / "fixture-rate-limits.json").read_bytes())
        result["used_percent"] = limits["result"]["rateLimits"]["primary"]["usedPercent"]
    if "byte_count" in v:
        result["byte_count"] = f.saved["artifacts"][0]["size_bytes"]
    if "prior_claims" in v:
        result["prior_claims"] = sum(e["reported"]["id"].startswith("prior-") for e in f.saved["agent_claims"])
    if "additions" in v:
        result["additions"] = f.store.get("tasks", "T1")["diff"].count("+雪\n")
    if "messages" in v:
        items = read_fake_history(f.state)["native-T1"]["turns"][0]["items"]
        result["messages"] = sum(i["id"].startswith(("item-", "saved-")) for i in items)
    if "saved_turns" in v:
        turns = read_fake_history(f.state)["native-root"]["turns"]
        result["saved_turns"] = len(turns)
        result["transcript"] = digest(compact(turns))
    if "rows" in v or "lines" in v:
        req = f.store.all("requests")[0]
        params = req["params"]
        if "rows" in v:
            result["proposal"] = params["arguments"]["question"] if "arguments" in params else params["command"]
        else:
            result["lines"] = len(params["proposedChanges"][0]["diff"].splitlines())
    if "registered" in v:
        result["registered"] = sorted(f.virtual(p["path"]) for p in f.store.all("projects"))
    if "source_lines" in v:
        path = f.project / "parser.py" if f.rule == "plan_worktree" else f.repo / "tracked.txt"
        result["source_lines"] = len(path.read_bytes().splitlines())
    if "tasks" in v:
        result["tasks"] = len(f.store.all("tasks"))
    if "children" in v:
        result["children"] = len([t for t in f.store.all("tasks") if t.get("parent_task_id") == "P1"])
        result["direct"] = sum(t["direct"] for t in f.threads.values() if t.get("parent_id") == "native-P1")
    if "processes" in v and f.rule == "terminals":
        result["processes"] = [p["processId"] for p in read_fake_history(f.state)["native-T1"]["background"]]
    if "events" in v or "after" in v:
        result["highwater"] = f.store.highwater()
    if "prior_decisions" in v:
        result["prior_decisions"] = f.store.db.execute("SELECT count(*) FROM decision_receipts").fetchone()[0]
    return result
