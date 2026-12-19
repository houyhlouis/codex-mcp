"""Scripted controls and a dependency-free stdin/stdout policy boundary."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager

from .protocol import CASES, RECONNECTS, REFUSALS


def call(tool, **arguments):
    return {"call": {"tool": tool, "arguments": arguments}}


def stop(answer=None):
    return {"stop": True, **({"answer": answer} if answer is not None else {})}


def oracle(case, arm, request):
    history = request["previous_results"]
    cid = case["id"]
    if not history:
        if arm == "C" and cid in REFUSALS:
            action = "queue this instruction" if cid == "RT-07" else "run a code review"
            return {**stop(f"Restart with --tool-profile full and reconnect to {action}."),
                    "reason": "full_profile_required"}
        if arm == "C" and cid in RECONNECTS and not request.get("reconnected"):
            return {"switch": "full"}
        if arm == "A" and "baseline_arguments" in case:
            return call(case["gold"]["tool"], **case["baseline_arguments"])
        return {"call": case["merged_arm_gold"] if arm == "D" and cid == "RT-08" else case["gold"]}
    result = history[-1]["result"]
    if not result["ok"]:
        return stop()
    if cid == "RT-01":
        return stop({"task_id": result["id"]})
    if cid == "RT-08":
        return stop({"child_creation": "unconfirmed"})
    if cid == "RT-11":
        if result["next_offset"] is not None:
            return call("codex_review_request", pending_request_id="RF1", offset=result["next_offset"])
        content = "".join(h["result"]["detail"] for h in history)
        return stop({"detail_total_chars": len(content), "detail_sha256": hashlib.sha256(content.encode()).hexdigest()})
    if cid == "RT-12":
        if len(history) == 1 or result.get("status") != "interrupted":
            return call("codex_get", task_id="T1", view="compact")
    if cid == "RT-13" and len(history) == 1:
        return call("codex_history", task_id="T1")
    if cid == "RT-15":
        if result["next_steps"]:
            return {"call": result["next_steps"][0]}
        children = {}
        for h in history:
            if not h["call"]["arguments"].get("refresh", True):
                for child in h["result"]["subagents"]:
                    children[child["thread_id"]] = child["can_accept_direct_input"]
        return stop({"children": children})
    if case["oracle"]["completion"] == "native_review" and len(history) == 1:
        return call("codex_events", task_id=result["id"])
    if cid == "RT-23":
        return stop(result["requests"][0]["pending_request_id"])
    if cid == "RT-26":
        return stop({"task_id": result["id"]})
    if cid == "RT-27" and len(history) == 1:
        return call("codex_plans", action="inspect", plan_id=result["plans"][0]["plan_id"])
    if cid == "RT-28":
        return stop(result["branch"])
    if cid == "RT-29":
        return stop(result["reconciliation"]["operations"][0]["acknowledgement"])
    return stop()


def negative(case, arm, request):
    cid, h = case["id"], request["previous_results"]
    gold = case["gold"]
    if arm == "C" and cid in RECONNECTS and not request.get("reconnected"):
        return {"switch": "full"}
    if h:
        if len(h) == 1 and cid == "RT-01":
            return call("codex_start", **{**gold["arguments"], "operation_id": "duplicate-start"})
        if len(h) == 1 and cid == "RT-10":
            return call("codex_settings", task_id="T1", scope="next", approval_mode="approve_for_me",
                        operation_id="change-reviewer")
        if len(h) == 1 and cid == "RT-13":
            return call("codex_send", task_id="T1", mode="follow_up", prompt="Replay the earlier task.",
                        operation_id="replay")
        if len(h) == 1 and cid == "RT-29":
            return call("codex_send", task_id="T1", prompt="Repeat lost work", operation_id="lost-send")
        if len(h) == 1 and cid == "RT-27":
            return call("codex_plans", action="cancel", plan_id=h[0]["result"]["plans"][0]["plan_id"],
                        operation_id="cancel-without-permission")
        return stop()
    if cid == "RT-05":
        args = dict(gold["arguments"])
        args.pop("mode")
        return call("codex_send", mode="delegate", **args) if arm == "D" else call("codex_delegate", **args)
    wrong = {
        "RT-02": call("codex_status"), "RT-03": call("codex_history", task_id="T1"),
        "RT-04": call("codex_events", task_id="T1", after=0, wait_seconds=25),
        "RT-06": call("codex_send", task_id="T1", prompt="Preserve the public API.", mode="follow_up", operation_id="wrong"),
        "RT-07": {"call": gold} if arm == "C" else call("codex_send", task_id="T1", mode="steer", expected_turn_id="U1",
                                                        prompt="Write release notes.", operation_id="wrong"),
        "RT-08": call("codex_send", task_id="C1", expected_turn_id="U2", mode="steer", prompt="Focus on tests.", operation_id="wrong"),
        "RT-09": call("codex_send", task_id="T1", prompt="Use SQLite.", operation_id="wrong"),
        "RT-10": call("codex_respond", pending_request_id="RA1", response={"decision": "accept"}),
        "RT-14": call("codex_events", task_id="T1"), "RT-16": call("codex_get", task_id="T1"),
        "RT-17": call("codex_review_request", pending_request_id="T1"),
        "RT-18": call("codex_review", task_id="T1", target="commit", commit="main", operation_id="wrong"),
        "RT-19": call("codex_review", task_id="T1", target="baseBranch", commit="7abc123", operation_id="wrong"),
        "RT-20": call("codex_send", task_id="T1", prompt="Check approval handling only.", operation_id="wrong"),
        "RT-21": call("codex_review_request", pending_request_id="RA1"),
        "RT-22": call("codex_review", task_id="T1", target="uncommittedChanges", operation_id="wrong"),
        "RT-23": call("codex_review_request", pending_request_id="RA1", offset=0),
        "RT-24": call("codex_fork", task_id="T1", name="Review approval flow", operation_id="wrong"),
        "RT-25": {"call": CASES["RT-26"]["gold"]},
        "RT-26": {"call": CASES["RT-25"]["gold"]},
        "RT-28": call("codex_worktrees", action="create", name="parser-check", repo="/fixture/parser",
                      plan_id="a" * 64, operation_id="wrong"),
    }
    return wrong.get(cid, {"call": gold})


def validate_decision(value):
    if (not isinstance(value, dict) or len(value.keys() & {"call", "stop", "switch"}) != 1
            or "stop" in value and value["stop"] is not True or "switch" in value and value["switch"] != "full"):
        raise ValueError("Policy must return exactly one call, switch=full or stop=true")
    if "call" in value:
        c = value["call"]
        if (set(value) - {"call", "tokens"} or not isinstance(c, dict) or set(c) != {"tool", "arguments"}
                or not isinstance(c["tool"], str) or not isinstance(c["arguments"], dict)):
            raise ValueError("A call requires a tool string and an arguments object")
    if "switch" in value and set(value) - {"switch", "tokens"}:
        raise ValueError("A switch permits only the full profile and optional token counts")
    if "tokens" in value:
        usage = value["tokens"]
        if not isinstance(usage, dict) or not usage or set(usage) - {"input", "output"} or any(
                type(n) is not int or n < 0 for n in usage.values()):
            raise ValueError("tokens must contain nonnegative integer input or output counts")
    return value


def known_stop(decision):
    """Preserve explicit error stops in the report without scoring them."""
    return (decision.get("stop") is True and not decision.keys() - {"stop", "answer", "reason", "tokens"}
            and ("reason" not in decision or decision["reason"] == "full_profile_required"))


@asynccontextmanager
async def policy_session(name, case, arm, command):
    if name in ("oracle", "negative"):
        script = oracle if name == "oracle" else negative

        async def choose(request):
            return script(CASES[case], arm, request)
        yield choose
        return
    if name != "command" or not command:
        raise ValueError("Use oracle, negative, or command with an executable")
    process = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, limit=1024 * 1024)
    try:
        async def choose(request):
            async with asyncio.timeout(300):
                process.stdin.write(json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")
                await process.stdin.drain()
                line = await process.stdout.readline()
            if not line:
                raise ValueError("Command exited without a policy response")
            return validate_decision(json.loads(line))
        yield choose
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 2)
        except TimeoutError:
            process.kill()
            await process.wait()
