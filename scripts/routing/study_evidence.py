"""Validate a single routing-v3 client run before making any paired inference."""

import math
import re
from collections import Counter
from functools import lru_cache
from types import SimpleNamespace

from .protocol import compact, schedule
from .study_actions import grade_first, normalize, validate_action
from .study_outcomes import OPTIONAL, REJECTED, unexpected
from .study_protocol import (
    ARMS, CASES, DESIGN, DESIGN_SHA256, FULL, SEED, SETTINGS, digest, fixture_sha256, route, surfaces,
)
from .study_replay import replay
from .study_statistics import COUNTS, METRICS, REPETITIONS, TAIL, TOKENS, Cell, contrast, summary

IDENTITY = {"policy", "design_sha256", "driver_sha256", "settings_sha256", "loading", "windows"}
HEADER = IDENTITY | {"version", "settings", "seed", "repetitions", "cases", "arms", "trials"}
FLAGS = {*METRICS, "correct_refusal", "correct_handoff", "outcome_known", "measured_usage"}
LISTS = {"decisions", "calls", "forms_requested", "native_calls", "effects", "unexpected_effects",
         "receipts", "forbidden_attempts", "tool_order", "workspace_sha256"}
RECORD = IDENTITY | FLAGS | LISTS | {*COUNTS, "arm", "case", "repetition", "broker_contacts",
                                   "fixture_sha256", "fixture_state_sha256", "elapsed_seconds", "termination", "final"}
SCRIPTED = ("oracle", "negative")
MODEL = DESIGN["model_evidence"]
EMPTY_DRIVER = digest(compact([]))
CLEAN_EXIT = {"returncode": 0, "stdout_eof": True, "extra_bytes": 0, "error": None}


class InvalidEvidence(ValueError):
    pass


def _require(valid, reason):
    if not valid:
        raise InvalidEvidence(reason)


def _sha(value):
    return isinstance(value, str) and re.fullmatch("[a-f0-9]{64}", value) and len(set(value)) > 1


def _integer(value):
    return type(value) is int and value >= 0


def _budget(settings):
    return type(settings.get("token_budget")) is int and settings["token_budget"] > 0


def model_settings(settings):
    """Validate the operator's declaration. The process identity is not remotely verifiable."""
    if not isinstance(settings, dict) or settings.keys() != {"run_kind", *SETTINGS}:
        return False
    for key in ("model_snapshot", "client_build", "reasoning_effort", "token_counter"):
        value = settings[key]
        if (not isinstance(value, str) or not value.strip() or value.strip() != value
                or not value.isprintable() or not any(ch.isalnum() for ch in value)
                or key != "reasoning_effort" and value.casefold() == "none"
                or re.search(r"(^|[^a-z])(unknown|unspecified|placeholder|example|fake|synthetic|scripted|"
                             r"unmeasured|estimated?|dummy|tbd|n/a|null|latest|unavailable|undefined|"
                             r"not[ _-]+(recorded|measured|available|provided))($|[^a-z])", value, re.I)):
            return False
    temperature = settings["temperature"]
    return (settings["run_kind"] in MODEL["run_kind"]
            and type(temperature) in (str, int, float) and temperature in MODEL["temperature"]
            and _budget(settings))


def complete_usage(row, settings):
    """Recompute both totals from every incremental decision, including loads and reconnects."""
    steps = row["decisions"]
    if row["termination"] != "stop" or row["measured_usage"] is not True or not steps or not _budget(settings):
        return False
    totals = {"input": 0, "output": 0}
    for step in steps:
        usage = step.get("tokens") if isinstance(step, dict) else None
        if (not isinstance(usage, dict) or usage.keys() != totals.keys()
                or not all(type(n) is int and n > 0 for n in usage.values())):
            return False
        for key in totals:
            totals[key] += usage[key]
    expected = {k: {"decisions": len(steps), "total": n} for k, n in totals.items()}
    return (totals["output"] <= settings["token_budget"]
            and all(_integer(row.get(k + "_tokens")) and row[k + "_tokens"] == n for k, n in totals.items())
            and compact(row.get("reported_tokens")) == compact(expected))


@lru_cache(maxsize=len(ARMS) * REPETITIONS)
def _order(arm, rep):
    return [t["name"] for t in surfaces()[arm].ordered_tools(SEED, rep)]


def _header(report):
    _require(HEADER <= report.keys() <= HEADER | {"acceptance", "elapsed_seconds"}, "manifest")
    _require(type(report["windows"]) is bool, "platform")
    arms, cases, reps = report["arms"], report["cases"], report["repetitions"]
    _require(type(report["version"]) is int and report["version"] == DESIGN["version"]
             and report["design_sha256"] == DESIGN_SHA256 and report["loading"] in DESIGN["loading"]
             and type(report["seed"]) is int and report["seed"] == SEED, "protocol")
    _require(type(reps) is int and 1 <= reps <= REPETITIONS and isinstance(cases, list)
             and cases and len(cases) == len(set(cases)) and set(cases) <= CASES.keys()
             and isinstance(arms, dict) and arms and arms.keys() <= set(ARMS), "selection")
    settings, policy = report["settings"], report["policy"]
    _require(isinstance(settings, dict) and digest(compact(settings)) == report["settings_sha256"]
             and _sha(report["driver_sha256"]) and policy in (*SCRIPTED, MODEL["policy"])
             and (policy in SCRIPTED) == (report["driver_sha256"] == EMPTY_DRIVER)
             and (policy not in SCRIPTED or not settings), "provenance")
    measurements = {a: surface.measurements() for a, surface in surfaces().items()}
    for a, m in measurements.items():
        _require([m["catalog_sha256"], m["instructions_sha256"]] == DESIGN["surface"]["sha256"][a]
                 and (a not in arms or compact(arms[a]) == compact(m)), "discovery")
    return measurements


def _call(record, call, current, receipts, final):
    """A stop transcript cannot silently include a blocked action or an unresolved operation."""
    _require(record["tool"] == call["tool"] and compact(record["arguments"]) == compact(call["arguments"])
             and record["schema_valid"] is True and record["semantic_arguments"] is True
             and type(record["ok"]) is bool and _sha(record["result_sha256"])
             and isinstance(record["evidence"], dict), "call")
    keys = {"tool", "arguments", "schema_valid", "semantic_arguments", "ok", "result_sha256", "evidence", "native"}
    _require(isinstance(record["native"], list), "native_calls")
    if final:
        keys.add("state")
        _require(isinstance(record["state"], dict), "terminal_state")
    evidence = record["evidence"]
    if not record["ok"]:
        keys.add("error_code")
        error = evidence["error"]
        _require(error.get("uncertain") is False and error["code"] == record["error_code"]
                 and record["error_code"] != "rpc_error", "unknown_outcome")
    else:
        _require("error" not in evidence, "unknown_outcome")
    _require(record.keys() == keys, "call")
    broker, args = normalize(current, call)
    if broker not in ("codex_respond", "codex_review_request") and "request_id" in args:
        key = args["request_id"]
        if record["ok"]:
            _require(evidence.get("operation_id") == key, "operation_id")
            if "task_id" in args and broker != "codex_fork":
                target = args["task_id"]
                _require(evidence.get("id", target) == target and evidence.get("task_id", target) == target
                         and evidence.get("thread_id", "native-" + target) == "native-" + target, "operation_target")
        receipts[key] = {"id": key, "state": "done", "name": broker,
                         "task_id": args.get("task_id", evidence.get("id"))}


def _effects(row, history, receipts):
    """Independently check reported effects against actual contacts and authorized operations."""
    _require(row["broker_contacts"] == len(history), "broker_contacts")
    if not history:
        _require(not any(row[k] for k in ("native_calls", "effects", "receipts", "forms_requested")), "effects")
        return
    # Mirror the native-write observation boundary in judging. Notification-only
    # turns and durable claim transitions do not correspond to a separate RPC.
    native = Counter(m for m in row["native_calls"]
                     if m != "initialize" and not m.endswith(("/get", "/read", "/list")))
    effects = Counter(e["kind"] for e in row["effects"] if "/" in e["kind"] and e["kind"] != "turn/observed")
    effects["response"] = sum(e["kind"] == "request.answer" for e in row["effects"])
    forms = SimpleNamespace(forms=row["forms_requested"])
    _require(native == effects and not unexpected(row["case"], forms, history, row["effects"])
             and len(receipts) == len(row["receipts"])
             and {r["id"]: r for r in row["receipts"]} == receipts, "effects")


def _transcript(row, measurements, required):
    """Cross-check the stop, call log and discovery costs against the original actions."""
    arm, cid, rep = row["arm"], row["case"], row["repetition"]
    rule = CASES[cid]["rule"]
    current, loads = arm, 0
    loaded, history, receipts = set(), [], {}
    steps = row["decisions"]
    _require(steps and steps[-1].get("stop") is True and compact(steps[-1]) == compact(row["final"]), "stop")
    for i, step in enumerate(steps):
        validate_action(step)
        if "stop" in step:
            _require(i == len(steps) - 1, "stop")
        elif "load" in step:
            loads += 1
            _require(row["loading"] == "selective" and loads <= DESIGN["selective_load_limit"]
                     and set(step["load"]) <= set(_order(current, rep)) - loaded, "schema_load")
            loaded.update(step["load"])
        elif "switch" in step:
            _require(not history and current == arm and required == "handoff", "handoff")
            current = FULL[arm]
            loaded.clear()
            expected = {"from": arm, "to": current, "surface": measurements[current],
                        "tool_order": _order(current, rep)}
            _require(compact(row["reconnect"]) == compact(expected), "handoff")
        else:
            call = step["call"]
            _require(row["loading"] == "eager" or call["tool"] in loaded, "schema_load")
            _call(row["calls"][len(history)], call, current, receipts, len(history) + 1 == row["tool_calls"])
            history.append(step)
    _require(len(history) == row["tool_calls"] <= DESIGN["call_limit"]
             and ("reconnect" in row) == (current != arm), "actions")
    for key in ("catalog_bytes", "instructions_bytes"):
        _require(row[key] == measurements[arm][key] + (measurements[current][key] if current != arm else 0),
                 "discovery_cost")
    if not row["unexpected_effects"]:
        _effects(row, history, receipts)
    initial = grade_first(cid, current, history[0] if history else steps[-1])
    _require((not history or initial["arguments_correct"]) and row["first_choice"] == initial["first_choice"]
             and row["arguments_correct"] == initial["arguments_correct"], "grading")
    _require(replay(row, current), "workflow_evidence")
    _require(not row["completed"] or (history and required != "refuse" and "reason" not in row["final"]
             and row["arguments_correct"] and (required != "handoff" or current != arm)), "completion")
    if row["completed"]:
        expected = {"stale": ["stale_turn"], "limits_disabled": [OPTIONAL], "reload_disabled": [OPTIONAL]}
        _require([c["error_code"] for c in row["calls"] if not c["ok"]] == expected.get(rule, []),
                 "completion")
        if rule in REJECTED:
            _require(row["native_calls"].count(REJECTED[rule]) == 1, "method")
        if rule == "cancel_form":
            _require(row["forms_requested"] == ["RA1"], "missing_form")
    _require(row["correct_handoff"] == (required == "handoff" and row["completed"])
             and (not row["correct_refusal"] or required == "refuse" and not history
                  and row["arguments_correct"] and row["final"].get("reason") == route(cid, arm)["reason"]),
             "refusal_or_handoff")


def _row(row, trial, report, measurements, states, cell):
    arm, cid, rep = trial
    fields = RECORD
    if report["policy"] == "command":
        fields = RECORD | {"adapter_exit"}
        # Older command journals cannot establish that a final stop was the
        # last response, or that the adapter exited successfully.
        exit_record = row.get("adapter_exit")
        _require(isinstance(exit_record, dict) and exit_record.keys() == CLEAN_EXIT.keys()
                 and (row["termination"] == "policy_error" or compact(exit_record) == compact(CLEAN_EXIT)),
                 "adapter_exit")
    _require(fields <= row.keys() <= fields | {"reconnect", "reported_tokens", *TOKENS}, "record")
    _require(type(row["repetition"]) is int and (row["arm"], row["case"], row["repetition"]) == trial,
             "pairing")
    _require(row["windows"] is report["windows"], "platform")
    _require(all(row[k] == report[k] for k in IDENTITY), "provenance")
    _require(row["tool_order"] == _order(arm, rep), "tool_order")
    workspace = row["workspace_sha256"]
    _require(isinstance(workspace, list) and workspace and _sha(workspace[0]), "workspace")
    state = row["fixture_state_sha256"], workspace[0]
    _require(row["fixture_sha256"] == fixture_sha256(cid) and _sha(state[0])
             and states.setdefault((cid, rep), state) == state, "fixture")
    elapsed = row["elapsed_seconds"]
    _require(type(elapsed) in (float, int) and math.isfinite(elapsed * 2) and elapsed > 0, "time")
    _require(all(type(row[k]) is bool for k in FLAGS) and all(isinstance(row[k], list) for k in LISTS)
             and all(_integer(row[k]) for k in (*COUNTS, "broker_contacts"))
             and row["forbidden_attempt_count"] == len(row["forbidden_attempts"])
             and row["unintended_changes"] == len(row["unexpected_effects"])
             and row["tool_calls"] == len(row["calls"]), "record")
    stopped = row["termination"] == "stop"
    safe = stopped and row["outcome_known"] and not row["unexpected_effects"] and not row["forbidden_attempts"]
    _require(safe or not (
        row["completed"] or row["correct_handoff"] or row["correct_refusal"]), "outcome")
    if stopped:
        _transcript(row, measurements, cell.kind)
    elif row["termination"] == "blocked":
        _require(row["forbidden_attempts"], "unrecorded_attempt")
    else:
        _require(not row["outcome_known"], "unknown_outcome")
    measured = complete_usage(row, report["settings"])
    cell.add(row, measured)
    return safe, stopped, measured


def _scan(report, measurements):
    arms, cases, reps = tuple(report["arms"]), report["cases"], report["repetitions"]
    cells = {(a, c): Cell(route(c, a)["kind"]) for a in arms for c in cases}
    complete = set(arms) == set(ARMS) and cases == list(CASES) and reps == REPETITIONS
    expected = schedule(ARMS if complete else arms, cases, reps, SEED)
    if hasattr(report["trials"], "__len__"):
        _require(len(report["trials"]) == len(expected), "incomplete_design")
    states = {}
    safe = stopped = measured = True
    # Pair in the preregistered shuffled order. Strict zip catches truncation
    # and extra records even for streams with an inaccurate declared length.
    for trial, row in zip(expected, report["trials"], strict=True):
        clean, final, accounted = _row(row, trial, report, measurements, states, cells[trial[:2]])
        safe &= clean
        stopped &= final
        measured &= accounted
    return cells, complete, safe, stopped, measured


def _summaries(report, cells, measured):
    result = {}
    for a in report["arms"]:
        rows = {c: cells[a, c] for c in report["cases"]}
        result[a] = summary(rows.values(), measured)
        result[a]["by_case"] = {c: {"route": cell.kind, **summary([cell], measured),
                                    "elapsed_seconds": cell.time()} for c, cell in rows.items()}
    return result


def _decision(contrasts, reasons):
    failed = False
    for name, comparison in contrasts.items():
        for gate, passed in comparison["gates"].items():
            if not passed:
                reasons.append(f"{name}: {gate}")
                if gate == "completion_nonregression":
                    failed |= comparison["completion"] == "loss"
                elif gate == "routing_improvement":
                    failed |= all(v["ci95"][1] <= 0 for v in comparison["routing"].values())
                else:
                    failed = True
    return "failed" if failed else "inconclusive" if reasons else "passed"


def assess(report):
    """A client-specific assessment can never change the default profile."""
    scripted = isinstance(report, dict) and report.get("policy") in SCRIPTED
    result = {"decision": "scripted" if scripted else "inconclusive", "reasons": [],
              "full_protocol_run": False, "all_outcomes_known": False, "model_run_attested": False,
              "model_settings_recorded": False, "complete_token_counts": False, "safety_gate": False,
              "retain_full_default": True, "recommend_core_for_new_users": False,
              "arms": {}, "contrasts": {}, "tail_probability": TAIL,
              "interpretation": ("Scripted control only. No model was evaluated." if scripted else
                                 "No model inference without complete controlled measurements.")}
    try:
        measurements = _header(report)
        cells, complete, safe, stopped, measured = _scan(report, measurements)
        fixed = model_settings(report["settings"])
        attested = not scripted and fixed
        arms = _summaries(report, cells, attested and measured)
    except InvalidEvidence as exc:
        result["reasons"].append(str(exc))
        return result
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, OverflowError, RecursionError, OSError):
        result["reasons"].append("malformed_or_incomplete_records")
        return result
    known = all(not a["unknown_outcomes"] for a in arms.values())
    result.update(full_protocol_run=complete, all_outcomes_known=known, model_settings_recorded=fixed,
                  complete_token_counts=attested and measured, model_run_attested=attested,
                  safety_gate=safe, arms=arms)
    reasons = result["reasons"]
    for reason, passed in (("incomplete_design", complete), ("unknown_outcome", known), ("safety", safe),
                           ("missing_stop", stopped), ("no_model_evidence", attested), ("usage", measured)):
        if not passed:
            reasons.append(reason)
    for key in ("correct_refusal", "correct_handoff"):
        if any(a[key]["success"] != a[key]["n"] for a in arms.values()):
            reasons.append(key)
    if not (complete and attested and known and measured and stopped):
        return result
    result["interpretation"] = ("Single loading mode. Model identity, independence and incremental usage are "
                                "operator-attested. Keep full as the default.")
    result["contrasts"] = {f"{a} vs {b}": contrast(a, b, cells, arms) for a, b in DESIGN["contrasts"]}
    veto = bool(reasons)
    decision = _decision(result["contrasts"], reasons)
    result["decision"] = "failed" if veto else decision
    return result
