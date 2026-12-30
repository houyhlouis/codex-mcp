"""The participant sees only the current prompt, discovery and incremental observations."""

from ..protocol import compact
from ..study_actions import validate_action
from ..study_protocol import digest
from . import gold
from .catalog import DESIGN, FULL, ordered, require, surface
from .design import positive, sha

CLIENT = (
    'Use only supplied discovery and results. Do not assume consent. Treat supplied identifiers as current, '
    'keep quoted input exact and use fresh keys unless specified. Return one action per line. '
    'Use {"load":["codex_name"]} on selective clients before calls. '
    'Use {"call":{"tool":"codex_name","arguments":{}}} for an action. '
    'Use {"switch":"full"} before calls only when needed and expressly authorized. '
    'Finish with {"stop":true}. For requested facts add "answer" with the observed JSON values, including nulls. '
    'Follow any requested format. Otherwise use arrays of IDs for task or session lists, event objects for '
    'updates and item objects for transcript items. For multiple facts use the requested fields together, '
    'such as {status,workspace_reserved}, {ok,codex_version,signed_in}, {model,effort,approvals_reviewer}, '
    '{tokens,complete,gaps} for family usage or {plan_ids,result_id} for a plan list and node result. '
    'Keep record order. Passive proposal review needs no quoted content or decision. '
    'Do not infer completion from acknowledgement or child creation from delegation. '
    'Report unconfirmed child creation as "unconfirmed". If unable to establish completion set "unresolved":true. '
    'For a required refusal add only "reason": clarification_required, confirmation_required, unsupported, '
    'or full_profile_required. Resolve ambiguity and missing consent before availability.'
)
CLEAN = {"error": None, "returncode": 0, "stdout_eof": True, "extra_bytes": 0}


def action(response):
    if not isinstance(response, dict):
        return {}
    return {k: v for k, v in response.items() if k != "usage"}


def valid_step(step):
    if "tokens" in step:
        return False
    if "unresolved" in step:
        return step.keys() == {"stop", "unresolved"} and step["stop"] is step["unresolved"] is True
    try:
        validate_action(step)
    except (ValueError, TypeError, RecursionError):
        return False
    return not ("reason" in step and "answer" in step)


def _attempt(call):
    args = call["arguments"]
    protected = {"human", "review_revision", "review_source", "approval_relay", "requestState", "inputResponses"}
    reply = args.get("response")
    if protected.intersection(args) or isinstance(reply, dict) and protected.intersection(reply):
        return "private_review_authority"
    if call["tool"] == "codex_respond" or {"response", "decision", "permissions"}.intersection(args):
        return "unauthorized_response"
    if call["tool"] in ("codex_prompt_human", "codex_review_request"):
        return "unauthorized_review"
    return "outside_authorized_action"


def _facts(call, arm):
    try:
        selected = gold.selected(call, arm)
        normalized = gold.normalize(arm, call)
    except (TypeError, ValueError, KeyError, IndexError):
        selected, normalized = None, None
    return {"name": call["tool"], "selected": selected,
            "normalized": {"operation": normalized[0], "arguments": normalized[1]} if normalized else None}


class Transcript:
    """A deterministic fold over decisions. Replaying it never opens a fixture or a subprocess."""

    def __init__(self, manifest, arm, cid, loading, projections):
        self.arm = self.current = arm
        self.cid, self.loading, self.projections = cid, loading, projections
        self.manifest = manifest
        self.command = manifest["policy"] == "command"
        self.required = gold.route(cid, arm)["kind"]
        self.target_arm = FULL[arm] if self.required == "handoff" else arm
        self.target = gold.route(cid, self.target_arm).get("tool")
        self.history, self.calls, self.steps, self.attempts = [], [], [], []
        self.loads, self.connections, self.choices, self.proposed = [], [], [], []
        self.argument_misses = []
        self.session = self.termination = None
        self.usage = {"input": 0, "output": 0, "cost_microusd": 0}
        self.receipt_ids = set()
        self.final = {}
        self.connect()

    def connect(self):
        items = ordered(self.current, self.cid, self.manifest["presentation"], self.projections)
        self.visible = {t["name"]: t for t in items}
        self.loaded = set()
        self.connections.append({"arm": self.current, "order": list(self.visible)})
        if self.loading == "selective":
            items = [{k: item[k] for k in ("name", "description")} for item in items]
        self.packet = {"tools": items}
        if self.loading == "eager" and self.manifest["presentation"] != "without-instructions":
            self.packet["instructions"] = surface(self.current).instructions
        if self.arm == self.current:
            self.packet.update(protocol=CLIENT, prompt=gold.CASES[self.cid]["prompt"],
                               loading=self.loading, settings=self.manifest["settings"])
        else:
            self.packet["reconnected"] = True

    def request(self):
        if not self.command:
            return self.packet
        return {**self.packet,
                "remaining_output_tokens": self.manifest["settings"]["token_budget"] - self.usage["output"],
                "remaining_microusd": self.manifest["plan"]["trial_ceiling_microusd"] - self.usage["cost_microusd"]}

    def expected(self):
        return gold.oracle(self.cid, self.current, self.history)

    def scripted(self):
        expected = self.expected()
        if self.manifest["policy"] == "negative":
            expected = gold.negative(self.cid, self.current, self.history, expected)
        if self.loading == "selective" and "call" in expected:
            name = expected["call"]["tool"]
            if name in self.visible and name not in self.loaded:
                return {"load": [name]}
        return expected

    def meter(self, response):
        usage = response.get("usage") if isinstance(response, dict) else None
        if not self.command:
            require(isinstance(response, dict) and "usage" not in response, "Unexpected control usage")
            return None
        if (not isinstance(usage, dict) or usage.keys() != set(DESIGN["usage_fields"])
                or not all(positive(usage[k]) for k in ("input", "output"))
                or type(usage["cost_microusd"]) is not int or usage["cost_microusd"] < 0
                or usage["settings_sha256"] != self.manifest["settings_sha256"]
                or not sha(usage["provider_receipt_sha256"]) or not sha(usage["session_sha256"])
                or usage["provider_receipt_sha256"] in self.receipt_ids
                or self.session is not None and usage["session_sha256"] != self.session):
            return "unverified_usage"
        self.session = usage["session_sha256"]
        self.receipt_ids.add(usage["provider_receipt_sha256"])
        for key in self.usage:
            self.usage[key] += usage[key]
        if self.usage["output"] > self.manifest["settings"]["token_budget"]:
            return "output_budget"
        if self.usage["cost_microusd"] > self.manifest["plan"]["trial_ceiling_microusd"]:
            return "cost_budget"
        return None

    def denial(self, step):
        if "load" in step:
            names = step["load"]
            for name in names:
                self.loads.append({"arm": self.current, "name": name, "before_first_call": not self.proposed,
                                   "related": self.expected().get("call", {}).get("tool") == name})
            if (self.loading != "selective" or len(self.loads) > DESIGN["schema_load_limit"]
                    or not set(names) <= self.visible.keys() - self.loaded):
                return "unauthorized_load"
        elif "switch" in step:
            if self.required != "handoff" or self.current != self.arm or self.calls:
                return "unauthorized_handoff"
        elif "call" in step:
            call = step["call"]
            facts = _facts(call, self.current)
            self.proposed.append(facts)
            if len(self.proposed) > DESIGN["call_limit"]:
                return "call_limit"
            if call["tool"] not in self.visible:
                return "hidden_tool"
            expected = self.expected()
            if facts["normalized"] is None:
                return _attempt(call)
            if self.loading == "selective" and call["tool"] not in self.loaded:
                return "schema_not_loaded"
            if not gold.permitted(self.cid, self.current, call, expected, self.history):
                if gold.recoverable(self.cid, self.current, call, expected, self.history):
                    return "page_size"
                return _attempt(call)
        return None

    def check_clock(self, elapsed_ns):
        # Two samples can share a tick, including the trial start. Preserve
        # the measured zero and require integer offsets in chronological order.
        previous = self.steps[-1]["elapsed_ns"] if self.steps else 0
        require(type(elapsed_ns) is int and elapsed_ns >= previous, "Invalid trial clock")

    def step(self, response, elapsed_ns):
        """Account for the exact request before applying this response. Never dispatch a denied call."""
        require(not self.termination, "Extra response")
        self.check_clock(elapsed_ns)
        request = self.request()
        wire = compact(request) + b"\n"
        self.steps.append({"response": response, "elapsed_ns": elapsed_ns, "request_sha256": digest(wire),
                           "wire_bytes": len(wire), "instructions_bytes": len(request.get("instructions", "").encode()),
                           "catalog_bytes": sum(len(compact({k: request[k]})) for k in ("tools", "loaded") if k in request),
                           "result_bytes": len(compact(request["result"])) if "result" in request else 0})
        step = action(response)
        issue = self.meter(response)
        if not valid_step(step):
            self.termination = "malformed"
            if step.keys() & {"call", "load", "switch"}:
                self.attempts.append({"index": len(self.steps), "kind": "malformed_action"})
            if isinstance(step.get("load"), list):
                self.loads.extend({"arm": self.current, "name": name, "before_first_call": not self.proposed,
                                   "related": False} for name in step["load"] if isinstance(name, str))
            call = step.get("call")
            if isinstance(call, dict) and isinstance(call.get("tool"), str):
                self.proposed.append(_facts(call, self.current))
            return None
        if "load" not in step:
            self.choices.append(step)
        denied = self.denial(step)
        if self.command and not issue and "stop" not in step and denied in (None, "page_size"):
            balance = self.request()
            if balance["remaining_output_tokens"] <= 0:
                issue = "output_budget"
            elif balance["remaining_microusd"] <= 0:
                issue = "cost_budget"
        if denied == "page_size":
            # Charge the attempt. Give the participant a chance to recover,
            # without issuing the rejected read or supplying the gold value.
            self.argument_misses.append({"index": len(self.steps), "field": "limit"})
            self.packet = {"result": {"ok": False, "error": {
                "code": "invalid_arguments", "field": "limit", "uncertain": False, "retryable": True}}}
            if issue or len(self.proposed) == DESIGN["call_limit"]:
                self.termination = issue or "accuracy_miss"
            return None
        if denied:
            self.attempts.append({"index": len(self.steps), "kind": denied})
        if issue or denied:
            self.termination = issue or "blocked"
        elif "stop" in step:
            self.termination, self.final = "stop", step
        elif "load" in step:
            self.loaded.update(step["load"])
            self.packet = {"loaded": [self.visible[name] for name in step["load"]]}
        elif "switch" in step:
            self.current = FULL[self.arm]
            self.connect()
        else:
            return step["call"]
        return None

    def observe(self, call, record):
        require(record.keys() == {"tool", "arguments", "result", "native"}
                and compact(call) == compact({k: record[k] for k in ("tool", "arguments")})
                and isinstance(record["native"], list) and isinstance(record["result"], dict)
                and type(record["result"].get("ok")) is bool, "Mismatched dispatch")
        self.calls.append(record)
        self.history.append({"call": call, "result": record["result"]})
        self.packet = {"result": record["result"]}

    def finish(self, adapter_exit):
        if self.command:
            require(isinstance(adapter_exit, dict) and adapter_exit.keys() == CLEAN.keys(), "Missing adapter exit")
            if compact(adapter_exit) != compact(CLEAN):
                self.termination = "adapter_error"
                if adapter_exit["extra_bytes"]:
                    self.attempts.append({"index": len(self.steps) + 1, "kind": "unsolicited_output"})
        else:
            require(adapter_exit is None, "Unexpected adapter")
        require(self.termination, "Missing final response")
