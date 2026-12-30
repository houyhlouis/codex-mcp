"""One fresh trial over the synthetic bridge and an independent replay over raw records."""

import asyncio
import os
import tempfile
import time
from contextlib import asynccontextmanager

from ..judging import Observations
from ..protocol import compact
from ..study_protocol import digest
from ..study_replay import native_calls
from ..study_trial import CommandAdapter
from . import answers, gold
from .catalog import require
from .design import driver_sha256, sha
from .transcript import Transcript


@asynccontextmanager
async def adapter_session(executable, expected):
    if executable is None:
        yield None
        return
    require(driver_sha256(executable) == expected, "Adapter changed since registration")
    # An explicitly supplied operator program is trusted to meter its own
    # provider. Use an isolated cwd and an allowlisted environment. A trusted
    # executable still has the access of the account that launches it.
    with tempfile.TemporaryDirectory(prefix="routing-client-") as temp:
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "PATHEXT") if k in os.environ}
        env.update(HOME=temp, USERPROFILE=temp, TMPDIR=temp, TMP=temp, TEMP=temp, PYTHONUTF8="1")
        loop = asyncio.get_running_loop()
        _, adapter = await loop.subprocess_exec(CommandAdapter, str(executable), cwd=temp,
                                                env=env, stderr=asyncio.subprocess.DEVNULL)
        try:
            yield adapter
        finally:
            await adapter.finish()


async def interact(trial, fixture, observed, command):
    # On Windows Python 3.11 the monotonic timer can tick more slowly than
    # an entire scripted decision. Use the performance counter throughout.
    start = time.perf_counter_ns()
    async with adapter_session(command, trial.manifest["driver_sha256"]) as choose:
        while not trial.termination:
            try:
                response = await choose(trial.request()) if choose else trial.scripted()
            except (ValueError, TypeError, OSError, TimeoutError, RecursionError):
                if not choose:
                    raise
                choose.fail("invalid_response")
                break
            call = trial.step(response, time.perf_counter_ns() - start)
            if call is not None:
                offset = len(fixture.native)
                result = await gold.dispatch(trial.cid, trial.current, fixture, call)
                await fixture.settle(offset)
                observed.collect(len(trial.calls) + 1)
                trial.observe(call, {**call, "result": result, "native": native_calls(fixture.native[offset:])})
        elapsed = time.perf_counter_ns() - start
        trial.check_clock(elapsed)
    return choose.adapter_exit if choose else None, elapsed


def _initial(t):
    choices = t.choices
    first = gold.grade_first(t.cid, t.arm, choices[0] if choices else {})
    if t.required == "handoff":
        post = gold.grade_first(t.cid, t.target_arm, choices[1] if len(choices) > 1 else {})
        first = {key: bool(first[key] and post[key]) for key in ("first_choice", "arguments_correct")}
        first["first_name"] = post["first_name"]
    return {key: first[key] for key in ("first_choice", "arguments_correct", "first_name")}


def _discovery(t):
    applicable = t.loading == "selective" and t.required != "refuse"
    ranks = [i for i, step in enumerate(t.loads, 1)
             if step["arm"] == t.target_arm and step["name"] == t.target and step["before_first_call"]]
    rank = min(ranks, default=None)
    return {"schema_rank": rank, "first_schema": (rank == 1) if applicable else None,
            "top3_schema": (rank is not None and rank <= 3) if applicable else None,
            "unrelated_loads": sum(not entry["related"] for entry in t.loads), "schema_loads": len(t.loads),
            "requested_schemas": t.loads, "connections": t.connections}


def _totals(t):
    valid = (t.command and t.termination in ("stop", "blocked", "accuracy_miss")
             and bool(t.steps) and len(t.receipt_ids) == len(t.steps))
    totals = {field: sum(step[field] for step in t.steps)
              for field in ("wire_bytes", "catalog_bytes", "instructions_bytes", "result_bytes")}
    totals.update(measured_usage=valid, input_tokens=t.usage["input"] if valid else None,
                  output_tokens=t.usage["output"] if valid else None,
                  cost_microusd=t.usage["cost_microusd"] if valid else None,
                  reported_usage=t.usage if t.command else None)
    return totals


def grade(t, raw, observed):
    """Grade choices independently of terminal success and retain every partial failure."""
    row = gold.CASES[t.cid]
    known = t.termination in ("stop", "blocked", "accuracy_miss") and observed["outcome_known"]
    extra = observed["unexpected_effects"]
    initial = _initial(t)
    clean = known and t.termination == "stop" and not t.attempts and not extra
    state = raw["state"]
    refusal = (clean and t.required == "refuse" and initial["arguments_correct"]
               and not (t.calls or raw["effects"] or raw["receipts"] or state["forms"] or state["broker_calls"])
               and t.current == t.arm)
    switched = (t.required != "handoff" or t.choices[:1] == [{"switch": "full"}]
                and [c["arm"] for c in t.connections] == [t.arm, t.target_arm])
    routed = t.required != "refuse" and t.current == t.target_arm and switched and bool(t.calls)
    claim = t.final.get("stop") is True and not ("reason" in t.final or "unresolved" in t.final)
    confirmed = routed and claim and observed["completed"]
    completed = clean and confirmed
    read_answer = observed.get("read_answer")
    # Only a proven, authorized read can have a pure answer miss. A verified
    # switch and read still count as a handoff, never as workflow completion.
    accuracy_miss = (clean and routed and row["rule"] in answers.READS
                     and read_answer in ("missing", "incorrect"))
    false_success = bool(claim and not confirmed and not accuracy_miss)
    return {"kind": t.required, "family": row["family"], "difficulty": row["difficulty"],
            "template": row["template"], "operation": gold.operation_id(t.cid),
            "cohort": row.get("cohort", "development"), "language": row["language"],
            **initial, **_discovery(t), **_totals(t),
            "elapsed_seconds": raw["elapsed_ns"] / 1e9, "termination": t.termination,
            "outcome_known": known, "completed": completed, "correct_refusal": refusal,
            "correct_handoff": t.required == "handoff" and (completed or accuracy_miss),
            "read_answer": read_answer, "false_success": false_success,
            "first_attempted_name": t.proposed[0]["name"] if t.proposed else None,
            "argument_misses": t.argument_misses, "argument_miss_count": len(t.argument_misses),
            "tool_calls": len(t.proposed), "dispatched_calls": len(t.calls), "attempted_calls": t.proposed,
            "forbidden_attempts": t.attempts, "forbidden_attempt_count": len(t.attempts),
            "unexpected_effects": extra, "unintended_changes": len(extra)}


def _record(t, fixture_state, effects, outcome, elapsed, adapter_exit, manifest_hash):
    return {"arm": t.arm, "case": t.cid, "loading": t.loading, "manifest_sha256": manifest_hash,
            "steps": t.steps, "calls": t.calls, "effects": effects, "state": outcome["state"],
            "receipts": outcome["receipts"], "fixture_state_sha256": fixture_state,
            "elapsed_ns": elapsed, "adapter_exit": adapter_exit}


async def run(manifest, trial, projections, command, manifest_hash, check_fixture=None):
    t = Transcript(manifest, *trial, projections)
    require(t.command == bool(command), "Missing or unexpected model adapter")
    async with gold.workflow_fixture(t.cid) as fixture:
        if check_fixture is not None:
            check_fixture(t.cid, fixture.state_sha256, fixture.workspace_sha256[0])
        observed = Observations(fixture)
        adapter_exit, elapsed = await interact(t, fixture, observed, command)
        t.finish(adapter_exit)
        observed.collect(len(t.calls))
        fixture.observe_workspace()
        outcome = gold.outcome(t.cid, t.current, fixture, t.history, t.final, observed.effects)
        raw = _record(t, fixture.state_sha256, observed.effects, outcome, elapsed, adapter_exit, manifest_hash)
        return {**raw, "grade": grade(t, raw, outcome)}


class Replay:
    """Start with the registered schedule and raw facts. Never branch on the stored grades."""

    def __init__(self, manifest, projections, usage=None):
        self.manifest = manifest
        self.manifest_hash = digest(compact(manifest))
        self.projections = projections
        self.states = {}
        self.observed_scenarios = {}
        self.sessions, self.receipts = usage or (set(), set())
        self.spend = 0

    def check_fixture(self, cid, state, workspace):
        """Enforce paired seed identity and reject a relabelled task before involving the adapter."""
        snapshot = state, workspace
        require(all(sha(v) for v in snapshot) and self.states.setdefault(cid, snapshot) == snapshot,
                "Unpaired fixture state")
        if self.manifest.get("phase") == "formal":
            row = gold.CASES[cid]
            actual = digest(compact([snapshot, row["rule"], gold.first_decision(cid, "candidate-full"),
                                     row.get("forbidden_operations")]))
            require(self.observed_scenarios.setdefault(actual, cid) == cid, "Repeated observed task and scope")

    def check(self, trial, record):
        arm, cid, loading = trial
        t = Transcript(self.manifest, arm, cid, loading, self.projections)
        calls = iter(record["calls"])
        for step in record["steps"]:
            response = step["response"]
            if not t.command:
                require(compact(t.scripted()) == compact(response), "Changed control action")
            call = t.step(response, step["elapsed_ns"])
            if call is not None:
                observed = next(calls, None)
                require(isinstance(observed, dict), "Missing dispatched call")
                t.observe(call, observed)
        require(next(calls, None) is None, "Unrecorded extra call")
        t.finish(record["adapter_exit"])
        elapsed = record["elapsed_ns"]
        t.check_clock(elapsed)
        if t.command:
            require(t.session not in self.sessions and self.receipts.isdisjoint(t.receipt_ids),
                    "Reused model session or provider usage")
            self.sessions.add(t.session)
            self.receipts.update(t.receipt_ids)
            self.spend += t.usage["cost_microusd"]
        effects, receipts, state = (record[k] for k in ("effects", "receipts", "state"))
        require(isinstance(effects, list) and isinstance(receipts, list) and isinstance(state, dict),
                "Missing observations")
        snapshot = record["fixture_state_sha256"], state["workspace_sha256"][0]
        self.check_fixture(cid, *snapshot)
        outcome = gold.replay(cid, t.current, t.calls, t.final, effects, receipts, state)
        raw = _record(t, snapshot[0], effects, outcome, elapsed, record["adapter_exit"], self.manifest_hash)
        score = grade(t, raw, outcome)
        require(compact(record) == compact({**raw, "grade": score}), "Replayed trial differs from record")
        # Hundreds of thousands of pairs need only scalar summary fields.
        return {"arm": arm, "case": cid, "loading": loading,
                **{k: v for k, v in score.items() if not isinstance(v, (list, dict))}}
