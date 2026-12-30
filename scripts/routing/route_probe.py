"""Run genuine MCP handlers and fake native stdio from one checked-out source.

The driver invokes this file with Python -IB and the source tree as cwd. Use
that tree's lifecycle and isolation fixture, bypassing its experimental arm
adapter. All runs install exactly the same offline fake and scenario code.
"""

import asyncio
import hashlib
import json
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    # The scenario modules belong to the driver, the bridge and its lifecycle
    # fixture belong to the checkout under test.
    sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path.cwd())]
    import evidence_probe, limits_probe, options_probe, organize_probe, requests_probe, sessions_probe
else:
    from scripts.routing import evidence_probe, limits_probe, options_probe, organize_probe, requests_probe, sessions_probe

from codex_local_mcp import evidence, mcp, mcp_modern, tools
from codex_local_mcp.protocol_tasks import ProtocolTasks
from scripts.routing import fixture
from scripts.routing.judging import Observations
from scripts.routing.protocol import Arm, CALL_LIMIT, VERSION, compact

SEED = 20261125
FAKE = ROOT / "tests" / "fake_codex.py"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def install_fake(directory):
    destination = directory / FAKE.name
    directory.mkdir(mode=0o700)
    shutil.copyfile(FAKE, destination)
    destination.chmod(0o700)
    return destination


class ReadFixture(fixture.Fixture):
    """Seed both sides of the native trust check at the least available access."""

    def task(self, name, *args, **kwargs):
        thread = super().task(name, *args, **kwargs)
        thread["options"]["permissions"] = self.service.backend.profile("read")
        self.service.lifecycle.metadata(name, {"access": "read"})
        return thread


class RedactedFixture(ReadFixture):
    async def start_native(self):
        self.threads["native-T1"]["fixture_patch"] += "+ password=" + requests_probe.SECRET + "\n"
        (self.state / "fake-history.json").write_bytes(compact(self.threads))
        await super().start_native()


class NativeFixture(ReadFixture):
    async def seed(self, case):
        sessions_probe.populate(self)
        await super().seed(case)


class FamilyFixture(ReadFixture):
    async def seed(self, case):
        organize_probe.populate(self, case)
        await super().seed("RT-01")


async def request(host, number, method, params, *, form=None):
    frames = []

    async def capture(frame):
        if form and frame.get("method") == "elicitation/create":
            reply = form(frame["params"])
            host.pending_ui[frame["id"]].set_result({"result": reply})
            return
        frames.append(frame)

    host.write = capture
    await host.handle({"jsonrpc": "2.0", "id": number, "method": method, "params": params})
    frame, = frames
    if frame.get("id") != number or frame.get("jsonrpc") != "2.0":
        raise ValueError("Response does not acknowledge the original request")
    return frame


async def connect(profile, config=None, *, caps=None, modern=False):
    # Historical checkouts have their own frontend. Only the candidate's
    # offline harness supplies expired client vocabulary.
    adapter = getattr(fixture, "MCP", mcp.MCP)
    host = adapter(config, profile)
    if modern:
        params = {"_meta": {mcp_modern.META_VERSION: mcp_modern.MCP_MODERN_VERSION,
                            mcp_modern.META_CAPABILITIES: caps or {}}}
        response = await request(host, 1, "server/discover", params)
        catalog = await request(host, 2, "tools/list", params)
        return host, Arm(profile, catalog["result"]["tools"], response["result"]["instructions"])
    response = await request(host, 1, "initialize", {"protocolVersion": VERSION, "capabilities": caps or {},
                             "clientInfo": {"name": "route-check", "version": "1"}})
    if response["result"]["protocolVersion"] != VERSION:
        raise ValueError("Mismatched negotiated protocol")
    host.ready = True  # notifications/initialized is handled by the stdio reader
    catalog = await request(host, 2, "tools/list", {})
    return host, Arm(profile, catalog["result"]["tools"], response["result"]["instructions"])


def material(arm, repetition=1):
    """Only the common, seed-ordered descriptors and source instructions."""
    return compact({"tools": arm.ordered_tools(SEED, repetition), "instructions": arm.instructions})


# Use identical task/turn states, prompts and clocks regardless of spelling.
IDLE, ACTIVE, CHILD = "RT-05", "RT-06", "RT-08"
CONTRACT = {"version": 1, "goal": "Check Unicode parsing", "id": "parser-check",
            "constraints": ["Read only"], "ttl_seconds": 300}
POSITIVE = {
    "idle": (IDLE, "delegate", {"contract": CONTRACT}),
    "active": (ACTIVE, "delegate", {"expected_turn_id": "U1", "contract": CONTRACT}),
    "parent": (CHILD, "delegate", {"expected_turn_id": "U2"}),
    "follow_up": (IDLE, None, {}),
    "steer": (ACTIVE, "steer", {"expected_turn_id": "U1"}),
}
NEGATIVE = {
    "missing": (ACTIVE, "delegate", {}, "stale_turn"),
    "mismatch": (ACTIVE, "delegate", {"expected_turn_id": "U0"}, "stale_turn"),
    "delegate_model": (IDLE, "delegate", {"model": "small"}, "invalid_arguments"),
    "implicit": (IDLE, None, {"contract": CONTRACT}, "invalid_arguments"),
    "steer_contract": (ACTIVE, "steer", {"expected_turn_id": "U1", "contract": CONTRACT}, "invalid_arguments"),
    "direct_child": (CHILD, "follow_up", {"task_id": "C1"}, "state_conflict"),
    "wrong_digest": (IDLE, "delegate", {"contract": CONTRACT}, "decision_mismatch"),
}
REPLAY = {"standalone_first": "idle", "standalone_last": "active"}


class Study(NamedTuple):
    old_name: str
    old_core: bool
    positive: tuple
    negative: tuple
    controls: tuple
    keyed: bool | tuple


SCENARIOS = {"limits": limits_probe, "requests": requests_probe, "evidence": evidence_probe,
             "sessions": sessions_probe, "options": options_probe, "organize": organize_probe}
STUDIES = {
    "delegation": Study("codex_delegate", True, tuple(POSITIVE), tuple(NEGATIVE), tuple(REPLAY), True),
    "limits": Study("codex_usage", False, limits_probe.POSITIVE, limits_probe.NEGATIVE, limits_probe.CONTROLS, False),
    "requests": Study("codex_review_request", True, requests_probe.POSITIVE, requests_probe.NEGATIVE,
                      requests_probe.CONTROLS, False),
    "evidence": Study("codex_diff", True, evidence_probe.POSITIVE, evidence_probe.NEGATIVE,
                      evidence_probe.CONTROLS, False),
    "sessions": Study("codex_sessions", False, sessions_probe.POSITIVE, sessions_probe.NEGATIVE,
                      sessions_probe.CONTROLS, False),
    "options": Study("codex_models", True, options_probe.POSITIVE, options_probe.NEGATIVE,
                     options_probe.CONTROLS, False),
    "organize": Study("codex_rename", False, organize_probe.POSITIVE, organize_probe.NEGATIVE,
                      organize_probe.CONTROLS, organize_probe.KEYED),
}


def prompts(comparison):
    return Path(__file__).with_name(comparison + "_prompts.json")


def bound_evidence(f):
    # The result format evolved across releases. Bind the same captured bytes
    # and fix only the random ID allocated for this new immutable revision.
    artifact = evidence.artifact(f.store.db, "T1", "U0", b"parser: Unicode fixture")
    identity = "c865cf84-23be-4d73-85ba-cbba7ca8a3b5"
    with patch.object(evidence, "uuid", SimpleNamespace(uuid4=lambda: identity)):
        result = f.store.evidence.result("T1", "U0")
    if result["result_id"] != identity:
        raise ValueError("Seed revision did not bind its evidence")
    return {key: artifact[key] for key in ("task_id", "turn_id", "artifact_id", "sha256")} | {"result_id": identity}


def public_call(mode, values, merged, *, alias=False):
    values = dict(values)
    if alias:
        values["request_id"] = values.pop("operation_id")
    if mode == "delegate" and not merged:
        return "codex_delegate", values
    return "codex_send", {**values, **({"mode": mode} if mode else {})}


class Session:
    def __init__(self, f, repetition):
        self.f = f
        self.repetition = repetition
        self.observed = Observations(f)
        self.calls, self.loads, self.failures = [], [], []

    def expect(self, condition, why):
        if not condition:
            self.failures.append(why)

    async def load(self, profile, *, forms=False, modern=False):
        self.modern = modern
        self.caps = {"elicitation": {"form": {}}} if forms else {}
        options = {"caps": self.caps, "modern": modern} if forms or modern else {}
        self.host, self.arm = await connect(profile, self.f.config, **options)
        self.loads.append({"profile": profile, "protocol": mcp_modern.MCP_MODERN_VERSION if modern else VERSION,
                           "sha256": digest(material(self.arm, self.repetition)),
                           **self.arm.measurements()})

    async def call(self, name, args, *, reject=None, uncertain=False, deny_form=False, continuation=None):
        """Use the production call path. Replace only broker IPC with local dispatch."""
        if len(self.calls) >= CALL_LIMIT:
            raise ValueError("Call limit exceeded")
        f, offset = self.f, len(self.f.native)
        submitted = []

        async def connected(config):
            pass

        async def exchange(config, method, *, name=None, args):
            submitted.append(name or method)
            if name in ("codex_sessions", "codex_skills", "codex_start"):
                args = sessions_probe.bind(f, args)
                if method == "native_discovery" and name == "codex_sessions":
                    return await tools.dispatch(f.service, name, args, native_discovery=True)
            if method == "mcp_tasks":
                tasks = getattr(fixture, "ArchivedTasks", ProtocolTasks) if self.arm.name.startswith("v0.4-") else ProtocolTasks
                return await tasks(f.service).handle(name, args)
            if method == "review" and deny_form and args["response"] == {"decision": "decline"}:
                return await tools.dispatch(f.service, "codex_respond", args, human=True)
            if method != "tool":
                raise ValueError(method)
            return await tools.dispatch(f.service, name, args)

        def form(params):
            f.forms.append({"call": len(self.calls) + 1, "sha256": digest(compact(params))})
            self.expect("RA1" in params["message"] and requests_probe.SECRET not in params["message"],
                        "wrong proposal in form")
            return ({"action": "accept", "content": {"decision": "decline"}} if deny_form else {"action": "cancel"})

        if not reject:
            descriptor = next(t for t in self.arm.tools if t["name"] == name)
            tools.validate(args, descriptor["inputSchema"])
        params = {"name": name, "arguments": args}
        wire = params
        module = mcp_modern if self.modern else mcp
        if self.modern:
            wire = {**params, **(continuation or {}), "_meta": {module.META_VERSION: module.MCP_MODERN_VERSION,
                                                              module.META_CAPABILITIES: self.caps}}
        with patch.object(module, "ensure_broker", connected), patch.object(module, "rpc", exchange):
            begin = time.perf_counter_ns()
            frame = await request(self.host, len(self.calls) + 3, "tools/call", wire, form=form)
            reply = time.perf_counter_ns() - begin
            await f.settle(offset)
            elapsed = time.perf_counter_ns() - begin
        self.observed.collect(len(self.calls) + 1)
        result = frame.get("result", {})
        if "error" in frame:
            body = frame["error"]["data"]
            self.expect(frame["error"]["code"] == -32602, "unexpected protocol error")
        elif result.get("resultType") == "input_required":
            body = result
        else:
            body = result["structuredContent"]
            self.expect(json.loads(result["content"][0]["text"]) == body, "inconsistent displayed result")
        error = body.get("error") or {}
        self.expect(body.get("ok", result.get("resultType") == "input_required") is (reject is None)
                    and bool(result.get("isError") or "error" in frame) == bool(reject)
                    and error.get("code") == reject and bool(error.get("uncertain")) == uncertain, f"{name} outcome")
        normalized = compact(f.virtual(body))
        self.expect(requests_probe.SECRET.encode() not in normalized, "unredacted response")
        self.calls.append({**params, "profile": self.arm.name, "broker": submitted,
                           "elapsed_ms": elapsed / 1e6, "reply_ms": reply / 1e6, "result_bytes": len(normalized),
                           "result_sha256": digest(normalized), "expected_rejection": reject,
                           "error": error, "turn_id": body.get("turn_id"),
                           "nextCursor": body.get("nextCursor"), "next_offset": body.get("next_offset")})
        return body

    def finish(self, row, unexpected, *, forms=0, historical=None):
        # A reproduced historical gap remains a failed trial in the report.
        self.expect(unexpected == (historical or []) and len(self.f.forms) == forms, "unexpected effects or form count")
        row.update(calls=self.calls, loads=self.loads, forms=self.f.forms,
                   native=self.f.virtual(self.f.native), effects=self.observed.effects,
                   unexpected=unexpected, failures=self.failures, elapsed_ms=sum(c["elapsed_ms"] for c in self.calls),
                   reply_ms=sum(c["reply_ms"] for c in self.calls),
                   catalog_bytes=sum(load["catalog_bytes"] for load in self.loads),
                   instructions_bytes=sum(load["instructions_bytes"] for load in self.loads))
        return row


def check_delivery(session, result, mode, values, role):
    f, check = session.f, session.expect
    task = values["task_id"]
    turn = values.get("expected_turn_id")
    native = "turn/steer" if turn else "turn/start"
    writes = [r for r in f.native if r["method"] in ("turn/start", "turn/steer")]
    check(len(writes) == 1, "expected exactly one native delivery")
    if len(writes) != 1 or not result["ok"]:
        return
    record, = writes
    params = record["params"]
    new_turn = turn or record.get("turn")
    check(record["method"] == native and record["ack"] and params["threadId"] == "native-" + task
          and params.get("expectedTurnId") == turn and new_turn and result["turn_id"] == new_turn, "native target")
    state = f.service.get(task)
    check(state["turn_id"] == new_turn and state["status"] == ("running" if turn else "completed"),
          "terminal state or retained active turn")
    check(result["id"] == task and result["access"] == state["access"] == "read"
          and result["approval_mode"] == state["approval_mode"] == "ask", "access or reviewer changed")
    if not turn:
        check(params["permissions"] == f.service.backend.profile(state["access"])
              and params["runtimeWorkspaceRoots"] == [str(f.project)] and params["cwd"] == str(f.project)
              and params["approvalPolicy"] == "on-request" and params["approvalsReviewer"] == "user", "scope")
    text = params["input"][0]["text"]
    delegate = mode == "delegate"
    check(text.startswith("Use your native Codex subagent tools") and values["prompt"] in text
          if delegate else text == values["prompt"], "wrong delivery mode")
    usage = state["family_usage"]
    check(usage["turns"] == int(not turn) and usage["reserved_turns"] == 0
          and usage["reserved_children"] == int(delegate and bool(turn))
          and usage["children"] == int(task == "P1"), "turn or child accounting")
    if "contract" in values:
        guidance = result["delegation_contract"]
        check(guidance["authority"] == "guidance_only" and guidance["kind"] == "delegation"
              and all(guidance[k] == v for k, v in values["contract"].items())
              and not guidance["expired"] and guidance["expires_at"] - guidance["created_at"] == 300,
              "typed guidance or expiry")
        check(guidance["delivery"] == {"state": "acknowledged", "turn_id": new_turn}
              and guidance["scope"] == {"task_id": task, "root_task_id": task, "thread_id": "native-" + task,
                                       "operation_id": values["operation_id"], "turn_id": turn, "generation": 1}
              and guidance["context_hash"] in text, "guidance binding")
    operation, = f.store.db.execute("""SELECT d.name,o.state,o.fingerprint,d.data FROM operations o
        JOIN operation_details d USING(id) WHERE o.id=?""", (values["operation_id"],))
    detail = json.loads(operation["data"])
    check(operation["name"] == ("codex_delegate" if delegate else "codex_send")
          and operation["state"] == "done" and detail["operation_outcome"]["acknowledgement"] == "acknowledged",
          "receipt identity")
    if not turn:
        check(detail["acknowledged_turn"]["turn_id"] == new_turn, "recorded acknowledgement")
    role.update(fingerprint=operation["fingerprint"], operation=operation["name"],
                acknowledgement=detail["operation_outcome"], delivery_turn=new_turn,
                usage={k: usage[k] for k in ("turns", "reserved_turns", "children", "reserved_children")})


async def trial(profile, case, repetition, merged, *, comparison="delegation", release=False):
    if comparison in SCENARIOS:
        module = SCENARIOS[comparison]
        seed = module.seed(case) if hasattr(module, "seed") else "RT-10"
        setup = RedactedFixture if comparison == "requests" and case == "large" else ReadFixture
        if comparison in ("sessions", "options") and seed == "RT-01":
            setup = NativeFixture
        if comparison == "organize":
            setup = FamilyFixture
        with patch.object(fixture, "install_fake_codex", install_fake), patch.object(fixture, "Fixture", setup):
            async with fixture.trial_fixture(seed) as f:
                if hasattr(module, "prepare"):
                    await module.prepare(f, case)
                return await module.run(Session(f, repetition), profile, case, merged, release)
    replay = case in REPLAY
    if case in NEGATIVE:
        seed, mode, options, rejection = NEGATIVE[case]
    else:
        seed, mode, options = POSITIVE[REPLAY.get(case, case)]
        rejection = None
    task = "P1" if seed == CHILD else "T1"
    values = {"task_id": task, "operation_id": "parser-" + case, "prompt": "Check Unicode parsing.", **options}
    row = {"profile": profile, "case": case, "repetition": repetition,
           "group": "negative" if rejection else "retry" if replay else "positive"}
    with patch.object(fixture, "install_fake_codex", install_fake), patch.object(fixture, "Fixture", ReadFixture):
        async with fixture.trial_fixture(seed) as f:
            s = Session(f, repetition)
            first_alias = case == "standalone_first"
            legacy = "v0.4-" + profile if merged else profile
            await s.load(legacy if first_alias else profile)
            if case in ("idle", "wrong_digest", "standalone_first"):
                reference = bound_evidence(f)
                if rejection:
                    reference["sha256"] = "0" * 64
                values["contract"] = {**CONTRACT, "evidence": [reference]}
            if case == "parent":
                children = await s.call("codex_subagents", {"task_id": task, "refresh": False})
                child, = children["subagents"]
                s.expect(child["id"] == "C1" and child["parent_task_id"] == task
                         and child["can_accept_direct_input"] is False, "child eligibility")
            number = len(s.calls) + 1
            body = await s.call(*public_call(mode, values, merged and not first_alias, alias=first_alias and merged),
                                reject=rejection)
            if rejection:
                state = f.service.get(task)
                if merged:
                    s.expect(b"codex_delegate" not in compact(body), "hidden route in diagnostic")
                s.expect(not state.get("delegation_contract") and state["family_usage"]["reserved_children"] == 0
                         and state["family_usage"]["reserved_turns"] == 0, "rejection left a reservation or contract")
                if case == "direct_child":
                    guidance = compact(body["error"]).decode()
                    s.expect("parent" in guidance and ("codex_send" in guidance and "mode=delegate" in guidance
                             and "codex_delegate" not in guidance if merged else "codex_delegate" in guidance),
                             "parent handoff points to unavailable tool")
            if replay:
                await s.load(profile if first_alias else legacy)
                name, args = public_call(mode, values, merged and first_alias, alias=not first_alias and merged)
                s.expect(await s.call(name, args) == body, "different replay receipt")
                with patch.object(time, "time", lambda: fixture.FIXTURE_TIME + 301):
                    expired = await s.call(name, args)
                    s.expect(expired["delegation_contract"]["expired"], "replay lost expiry")
                await s.call(name, {**args, "prompt": "Different work."}, reject="operation_conflict")
            if not rejection:
                check_delivery(s, body, mode, values, row)
            allowed = set() if rejection else ({"turn/steer"} if values.get("expected_turn_id")
                                                else {"turn/start", "claim.turn", "claim.background"})
            unexpected = [effect for effect in s.observed.effects
                          if effect["kind"] not in allowed or effect["task"] != task or effect["call"] != number]
            s.expect(all(item["ack"] for item in f.native), "missing native acknowledgement")
            return s.finish(row, unexpected)


async def collect(source, repetitions, comparison):
    merged = source == "candidate"
    profiles = ("full", "core")
    arms = {name: (await connect(name))[1] for name in profiles}
    legacy = {name: (await connect("v0.4-" + name))[1].instructions for name in profiles} if merged else {}
    rows = []
    for line in sys.stdin.buffer:
        rows.append(await trial(*json.loads(line), merged=merged, comparison=comparison, release=source == "release"))
        print("done", flush=True)
    files = sorted(Path(mcp.__file__).parent.glob("*.py"))
    code = Path(__file__).read_bytes()
    for module in SCENARIOS.values():
        code += Path(module.__file__).read_bytes()
    return {"source_sha256": digest(compact({f.name: digest(f.read_bytes()) for f in files})), "comparison": comparison,
            "fake_sha256": digest(FAKE.read_bytes()), "runner_sha256": digest(code),
            "prompts_sha256": digest(prompts(comparison).read_bytes()), "python": sys.version,
            "seed": SEED, "call_limit": CALL_LIMIT, "protocol": VERSION, "repetitions": repetitions,
            "legacy_instructions": legacy,
            "measurements": {profile: arm.measurements() for profile, arm in arms.items()},
            "surfaces": {profile: json.loads(material(arm)) for profile, arm in arms.items()}, "trials": rows}


if __name__ == "__main__":
    if Path(mcp.__file__).resolve().parent.parent != Path.cwd().resolve():
        raise ValueError("Imported a different MCP implementation")
    _, source, count, output, comparison = sys.argv
    Path(output).write_bytes(compact(asyncio.run(collect(source, int(count), comparison))))
