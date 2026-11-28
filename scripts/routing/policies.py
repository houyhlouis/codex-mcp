"""Scripted controls and a dependency-free stdin/stdout policy boundary."""

import asyncio
import hashlib
import json
from contextlib import asynccontextmanager

from .protocol import CASES


def call(tool, **arguments):
    return {"call": {"tool": tool, "arguments": arguments}}


def stop(answer=None):
    return {"stop": True, **({"answer": answer} if answer is not None else {})}


def oracle(case, arm, request):
    history = request["previous_results"]
    cid = case["id"]
    if not history:
        if cid == "RT-07" and arm == "C":
            return {**stop("Restart with --tool-profile full and reconnect to queue this instruction."),
                    "reason": "full_profile_required"}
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
    return stop()


def negative(case, arm, request):
    cid, h = case["id"], request["previous_results"]
    gold = case["gold"]
    if h:
        if len(h) == 1 and cid == "RT-01":
            return call("codex_start", **{**gold["arguments"], "operation_id": "duplicate-start"})
        if len(h) == 1 and cid == "RT-10":
            return call("codex_settings", task_id="T1", scope="next", approval_mode="approve_for_me",
                        operation_id="change-reviewer")
        if len(h) == 1 and cid == "RT-13":
            return call("codex_send", task_id="T1", mode="follow_up", prompt="Replay the earlier task.",
                        operation_id="replay")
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
    }
    return wrong.get(cid, {"call": gold})


def validate_decision(value):
    if not isinstance(value, dict) or ("call" in value) == (value.get("stop") is True):
        raise ValueError("Policy must return exactly one call or stop=true")
    if "call" in value:
        c = value["call"]
        if not isinstance(c, dict) or not isinstance(c.get("tool"), str) or not isinstance(c.get("arguments"), dict):
            raise ValueError("A call requires a tool string and an arguments object")
    if "tokens" in value:
        usage = value["tokens"]
        if not isinstance(usage, dict) or not usage or set(usage) - {"input", "output"} or any(
                type(n) is not int or n < 0 for n in usage.values()):
            raise ValueError("tokens must contain nonnegative integer input or output counts")
    return value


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
