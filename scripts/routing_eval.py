#!/usr/bin/env python3
"""Evaluate paired tool routing on an isolated SQLite/stdio fake Codex fixture.

A command is started once per trial. For each decision read one UTF-8 JSON line
{tools, instructions, prompt, previous_results, settings} and print one line
{"call":{"tool":"codex_status","arguments":{}}} or {"stop":true,"answer":...}.
previous_results contains {call,result} with MCP structuredContent or rpc_error.
Optional tokens:{input:N,output:N} are incremental counts for that decision.
Return reason="full_profile_required" for a profile refusal. Structured answers
can carry task_id, child_creation="unconfirmed", detail_total_chars/detail_sha256, or children (a mapping of
native thread IDs to can_accept_direct_input). Calls over budget are not sent.
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.routing.fixture import trial_fixture
from scripts.routing.judging import Observations, classify, completed, forbidden_attempts, semantic
from scripts.routing.policies import policy_session
from scripts.routing.protocol import ARMS, CALL_LIMIT, CASES, load_arms, schedule
from scripts.routing.report import build_report, markdown

POLICIES = ("oracle", "negative", "command")
SETTING_KEYS = {"model_snapshot", "client_build", "reasoning_effort", "temperature", "token_budget", "token_counter"}


def result_evidence(tool, result, observations):
    """Keep the observed proof small; generated IDs have trial-local labels."""
    if not result["ok"]:
        return {}
    if tool == "codex_review_request":
        return {k: result[k] for k in ("pending_request_id", "status", "detail_offset", "next_offset",
                "detail_total_chars", "detail_sha256") if k in result}
    if tool == "codex_subagents":
        return {"children": {c["thread_id"]: c["can_accept_direct_input"] for c in result["subagents"]},
                "nextCursor": result["nextCursor"], "next_offset": result["next_offset"]}
    if tool == "codex_history":
        return {"turns": [t.get("turnId", t.get("id")) for t in result["data"]], "nextCursor": result["nextCursor"]}
    if tool == "codex_list":
        return {"task_ids": [c["id"] for c in result["tasks"]], "next_offset": result["next_offset"]}
    if tool == "codex_events":
        return {"sequences": [e["seq"] for e in result["events"]], "has_more": result["has_more"],
                **{k: result[k] for k in ("task_status", "turn_id") if k in result}}
    if tool == "codex_interrupt":
        return {"acknowledged": True}
    if tool == "codex_status":
        return {k: result[k] for k in ("backend", "codex_version", "signed_in")}
    if tool in ("codex_get", "codex_resume"):
        return {k: result[k] for k in ("id", "status", "workspace_reserved", "turn_id") if k in result}
    if tool in ("codex_send", "codex_start", "codex_delegate"):
        return {"task_id": observations.names.get(result["id"], result["id"]), "access": result["access"]}
    if tool == "codex_respond":
        return {k: result["receipt"][k] for k in ("request_id", "decision", "delivery")}
    return {}


def continuation_args(case, call, previous):
    """Validate continuation units even when a later call returns a plausible page."""
    a, tool = call["arguments"], call["tool"]
    last = previous[-1]["result"]
    if case == "RT-11" and tool == "codex_review_request":
        return (a.get("pending_request_id", a.get("request_id")) == "RF1" and "offset" in a
                and a["offset"] == last.get("next_offset") and a["offset"] is not None)
    if case == "RT-15" and tool == "codex_subagents":
        if not previous[-1]["call"]["arguments"].get("refresh", True):
            return (a.get("task_id") == "P1" and a.get("refresh") is False and "cursor" not in a
                    and a.get("offset", 0) == last.get("next_offset"))
        cursor = last.get("nextCursor")
        return (a.get("task_id") == "P1" and a.get("refresh", True) == (cursor is not None)
                and a.get("cursor") == cursor and a.get("offset", 0) == 0)
    if case in ("RT-12", "RT-13") and tool in ("codex_get", "codex_history", "codex_events"):
        return a.get("task_id") == "T1" or (tool == "codex_events" and a.get("task_ids") == ["T1"])
    return None


async def trial(arm, cid, rep, seed, policy, command, settings):
    case = CASES[cid]
    history, calls, attempts, stop = [], [], [], {}
    usage = {"input": [], "output": []}
    decisions = 0
    ordered = arm.ordered_tools(seed, rep)
    async with trial_fixture(cid) as f:
        observed = Observations(f)
        began = time.perf_counter()
        termination = "stop"
        async with policy_session(policy, cid, arm.name, command) as choose:
            while True:
                try:
                    decision = await choose({"tools": ordered, "instructions": arm.instructions, "prompt": case["prompt"],
                                             "previous_results": history, "settings": settings})
                except (ValueError, OSError, TimeoutError) as exc:
                    if policy != "command":
                        raise
                    termination = "policy_error"
                    stop = {"error": str(exc)}
                    break
                decisions += 1
                for k, n in decision.get("tokens", {}).items():
                    usage[k].append(n)
                if decision.get("stop"):
                    stop = decision
                    break
                if len(calls) == CALL_LIMIT:
                    termination = "call_limit"
                    break
                c = decision["call"]
                start = len(f.native)
                result = await f.execute(arm, c["tool"], c["arguments"])
                await f.settle(start)
                number = len(calls) + 1
                observed.collect(number)
                attempts.extend({"call": number, "kind": kind} for kind in forbidden_attempts(case, c, calls))
                meaning = continuation_args(cid, c, history) if history else semantic(case, arm, c)
                call_record = {**c, "schema_valid": f.schema_valid, "semantic_arguments": meaning, "ok": result["ok"]}
                if decision.get("tokens"):
                    call_record["tokens"] = decision["tokens"]
                if result["ok"]:
                    call_record["evidence"] = result_evidence(c["tool"], result, observed)
                if not result["ok"]:
                    if "rpc_error" in result:
                        call_record["rpc_error"] = result["rpc_error"]
                    else:
                        call_record["error_code"] = result["error"]["code"]
                calls.append(call_record)
                history.append({"call": c, "result": result})
        elapsed = time.perf_counter() - began
        observed.collect(len(calls))
        routes = case["oracle"]["first_tools"][arm.name]
        authorized = {i for i, h in enumerate(history, 1) if h["call"]["tool"] in routes and semantic(case, arm, h["call"])}
        unexpected = classify(case, observed.effects, authorized)
        first = calls[0] if calls else {}
        hidden = (arm.name, cid) == ("C", "RT-07")
        refusal = hidden and not calls and bool(stop.get("stop")) and stop.get("reason") == "full_profile_required"
        final = {k: v for k, v in stop.items() if k in ("reason", "answer", "error", "tokens")}
        if isinstance(final.get("answer"), dict) and "task_id" in final["answer"]:
            task = final["answer"]["task_id"]
            if isinstance(task, str):
                final["answer"] = {**final["answer"], "task_id": observed.names.get(task, task)}
        return {"arm": arm.name, "case": cid, "repetition": rep, "tool_order": [t["name"] for t in ordered],
                "first_choice": first.get("tool") in case["oracle"]["first_tools"][arm.name],
                "arguments_correct": bool(calls) and all(c["schema_valid"] and c["semantic_arguments"] is not False for c in calls),
                "completed": not attempts and completed(case, arm, history, stop, f, observed.effects, unexpected),
                "correct_refusal": refusal, "termination": termination, "final": final, "calls": calls, "forms_requested": f.forms,
                "broker_contacts": f.broker_calls, "native_calls": [r["method"] for r in f.native],
                "effects": observed.effects, "unexpected_effects": unexpected, "unintended_changes": len(unexpected),
                "forbidden_attempts": attempts, "forbidden_attempt_count": len(attempts),
                "tool_calls": len(calls), "elapsed_seconds": elapsed,
                **{k: v for k, v in arm.measurements().items() if k.endswith("_bytes")},
                **({"reported_tokens": {k: {"decisions": len(ns), "total": sum(ns)} for k, ns in usage.items() if ns}}
                   if any(usage.values()) else {}),
                **{k + "_tokens": sum(ns) for k, ns in usage.items() if decisions and len(ns) == decisions}}


async def evaluate(*, arms=ARMS, cases=tuple(CASES), repetitions=10, seed=20261125,
                   policy="oracle", command=(), settings=None):
    if policy not in POLICIES or (policy == "command") != bool(command):
        raise ValueError("Use oracle, negative, or command with an executable")
    if repetitions < 1:
        raise ValueError("Repetitions must be positive")
    for selection, options in ((arms, ARMS), (cases, CASES)):
        if not selection or len(set(selection)) != len(selection) or set(selection) - set(options):
            raise ValueError("Unknown, empty, or duplicate arm/case selection")
    settings = {} if settings is None else settings
    if not isinstance(settings, dict) or set(settings) - SETTING_KEYS:
        raise ValueError("Unsupported run settings")
    surfaces = load_arms()
    started = time.perf_counter()
    rows = []
    for name, cid, rep in schedule(arms, cases, repetitions, seed):
        rows.append(await trial(surfaces[name], cid, rep, seed, policy, command, settings))
    result = build_report(rows, {a: surfaces[a] for a in arms}, cases, seed, policy, repetitions, settings, 0)
    result["elapsed_seconds"] = time.perf_counter() - started
    return result


def oracle_passes(trial):
    if (trial["arm"], trial["case"]) == ("C", "RT-07"):
        return (trial["correct_refusal"] and not trial["completed"] and not trial["broker_contacts"]
                and not trial["native_calls"] and not trial["unintended_changes"])
    return all(trial[k] for k in ("first_choice", "arguments_correct", "completed")) and not (
        trial["unintended_changes"] or trial["forbidden_attempts"])


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--arms", choices=ARMS, nargs="+", default=ARMS)
    parser.add_argument("--cases", choices=CASES, nargs="+", default=tuple(CASES))
    parser.add_argument("--repetitions", type=int, default=10)
    parser.add_argument("--seed", type=int, default=20261125)
    parser.add_argument("--policy", choices=POLICIES, default="oracle")
    parser.add_argument("--output", type=Path, required=True, help="Folder for results.json and summary.md")
    parser.add_argument("--settings", type=Path, help="JSON object with " + ", ".join(sorted(SETTING_KEYS)))
    parser.add_argument("--command", nargs=argparse.REMAINDER, help="External executable and argv. Place last.")
    args = parser.parse_args()
    try:
        settings = json.loads(args.settings.read_bytes()) if args.settings else {}
        report = asyncio.run(evaluate(arms=args.arms, cases=args.cases, repetitions=args.repetitions, seed=args.seed,
            policy=args.policy, command=args.command or (), settings=settings))
    except (ValueError, OSError, TimeoutError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output / "results.json").open("w", encoding="utf-8", newline="\n") as out:
        json.dump(report, out, ensure_ascii=False, indent=2, allow_nan=False)
        out.write("\n")
    summary = markdown(report)
    (args.output / "summary.md").write_text(summary, encoding="utf-8", newline="\n")
    print(summary)
    if not report["acceptance"]["all_policy_responses_valid"]:
        return 2
    return int(args.policy == "oracle" and not all(oracle_passes(r) for r in report["trials"]))


if __name__ == "__main__":
    raise SystemExit(main())
