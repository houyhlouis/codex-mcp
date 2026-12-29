"""Normalize MCP and broker inputs, then check the selected public contract.

The private broker spelling is request_id. Keep this decoding independent of
the published spelling: stored fingerprints and plan-node bindings use it.
An old *outcome* takes precedence over any newly tightened input rule.
"""

from .authority import validate_settings_reviewer
from .operation_contracts import CORE_OPERATIONS, KEY, LEGACY_PLANS, OPERATIONS, PENDING, PUBLIC_OPERATIONS, SCOPE, TURN
from .security import BridgeError
from .trusted_inputs import validate


_FIELDS = {"request_id", *(field for op in OPERATIONS.values() for field in op.properties)}
_SCHEMAS = {name: op.input_schema() for name, op in OPERATIONS.items()}
_LEGACY_PLAN_SCHEMA = LEGACY_PLANS.input_schema()
_LEGACY_DEFAULTS = {"confirm_stopped": False, "user_requested": False}


def _decode_field(key, rule):
    """Retain the former wire types until the broker can check receipts."""
    if key in ("spec", "contract"):
        return {"type": "object"}
    if rule.get("const") is True:
        return {"type": "boolean"}
    if key == "ordered_ids":
        return {k: v for k, v in rule.items() if k not in ("minItems", "uniqueItems")}
    if "pattern" in rule:
        return {k: v for k, v in rule.items() if k != "pattern"}
    return rule


def _error(message, code="invalid_arguments", **extra):
    return BridgeError(message, code=code, **extra)


def _identity(op, result):
    identity = op.identity
    if identity and "request_id" in result:
        if identity in result and result[identity] != result["request_id"]:
            raise _error(f"{identity} and request_id must match when both are supplied")
        result[identity] = result.pop("request_id")


def _inapplicable(op, selector, key):
    if op.name == "codex_events" and selector == "outcome":
        # A correction can retain the caller's exact scope and opaque tokens
        # without echoing untrusted task IDs, map keys or cursor contents.
        return _error("For codex_events view=outcome omit after, event_seq and event_offset, even when zero. "
                      "Reuse per-task tokens in cursors.",
                      next_steps=["Retry the same outcome read without after, event_seq or event_offset. "
                                  "Keep the selection and any returned cursors."],
                      details={"omit_fields": ["after", "event_seq", "event_offset"]})
    if op.name == "codex_send" and key == "contract":
        return _error("Use contract only with codex_send mode=delegate")
    if op.name == "codex_send" and selector == "steer" and key in TURN:
        return _error("Change model/effort on a follow-up turn, not during steering", "state_conflict")
    return _error(f"{op.name} {op.field}={selector}: argument {key} does not apply")


def _missing(op, selector, choice, key):
    if key == KEY:
        return _error("This mutation requires a unique operation_id")
    if choice.missing_message and key in choice.required:
        return _error(choice.missing_message, "stale_turn" if op.name == "codex_send" else "invalid_arguments")
    scope = f" {op.field}={selector}" if op.field else ""
    return _error(f"{op.name}{scope}: argument {key} is required")


def arguments(name, values, *, registry=OPERATIONS):
    """Normalize once per boundary. Only the broker can authorize a new call."""
    op = registry.get(name)
    if not op:
        raise _error("Unknown tool")
    if not isinstance(values, dict):
        raise _error("arguments: expected object")
    result = dict(values)
    _identity(op, result)
    if name == "codex_settings":
        validate_settings_reviewer(result.get("approval_mode"))
    for key, value in result.items():
        if key not in op.properties:
            suffix = f" {key}" if key in _FIELDS else ""
            raise _error(f"arguments: unknown field{suffix}")
        try:
            validate(value, _decode_field(key, op.properties[key]), f"arguments.{key}")
        except BridgeError:
            if key == "response" and isinstance(value, dict):
                if "text" in value or isinstance(value.get("decision"), dict):
                    text = value.get("text")
                    if not isinstance(text, str) or not text.strip():
                        raise _error("Parent response requires nonempty text", "invalid_response") from None
                    raise _error("Use text with an optional typed ask_parent decision or send one approval decision",
                                 "invalid_response") from None
                raise _error("Supply one matching approval, turn permission, answer set or form response",
                             "invalid_response") from None
            raise
    selector = op.select(result)
    if selector not in op.choices:
        raise _error(f"{name}: argument {op.field} is required")
    choice = op.choices[selector]
    if choice.target:
        for field, rule in choice.limits.items():
            if field in result:
                validate(result[field], rule, f"arguments.{field}")
    # Skill reads have no prior mutation to recover. Reject even a malformed
    # path before the frontend starts a broker or the broker loads a backend.
    if "task_id" in choice.exactly:
        if sum(k in result for k in choice.exactly) != 1:
            raise _error("Skill discovery requires exactly one task_id, project_id or absolute workdir")
        if "workdir" in result:
            validate(result["workdir"], op.properties["workdir"], "arguments.workdir")
    elif choice.target and choice.exactly and sum(k in result for k in choice.exactly) != 1:
        raise _error("Supply exactly one existing workdir or selected project_id")
    if choice.target and choice.confirmation == "confirm_stopped" and result.get("confirm_stopped") is not True:
        raise _error("Confirm that this conversation is stopped in other Codex clients before importing it")
    if op.field is not None and op.default is not None:
        result[op.field] = selector
    if op.identity == PENDING and result.get("mode") == "details":
        result.setdefault("offset", 0)
    allowed, defaults = op.allowed(choice), op.defaults
    # Today's schemas publish only applicable defaults. Reject explicit
    # sibling fields even when equal to a default. The private decoder and
    # v0.4 retain their historical normalization for old receipt identities.
    public = registry is PUBLIC_OPERATIONS or registry is CORE_OPERATIONS
    for key in sorted(result.keys() - allowed):
        if not public and not choice.target and result[key] == defaults.get(key, _LEGACY_DEFAULTS.get(key)):
            del result[key]
        # Only historical send/review fields may reach receipt lookup on
        # an inapplicable branch. A new public sibling has no such receipts.
        elif choice.target or name not in ("codex_review", "codex_send") or key not in OPERATIONS[name].properties:
            raise _inapplicable(op, selector, key)
    if choice.confirmation == "user_requested" and result.get("user_requested") is not True:
        raise _error("Goal mutations require an explicit user request; do not infer one from a coding task",
                     "user_request_required")
    for key in op.common:
        if key not in result:
            raise _missing(op, selector, choice, key)
    # Review target and steering guards formerly failed inside the service.
    # Even a missing guard can have an existing operation receipt.
    if not choice.missing_message:
        for key in choice.required:
            if key not in result:
                raise _missing(op, selector, choice, key)
    if choice.change and not any(k in result for k in choice.optional):
        raise _error("Provide at least one setting to change" if name == "codex_settings"
                     else "Provide an objective, status or budget")
    if choice.keyed and KEY not in result and all(c.keyed for c in op.choices.values()):
        raise _missing(op, selector, choice, KEY)
    for key, value in defaults.items():
        if key in allowed:
            result.setdefault(key, value)
    if op.identity in result:
        result["request_id"] = result.pop(op.identity)
    return result


def legacy_operation_arguments(name, args):
    """Restore only for comparing older fingerprints, never for execution."""
    op = OPERATIONS[name]
    defaults = {k: v for k, v in _LEGACY_DEFAULTS.items() if k in op.properties}
    return {**defaults, **op.defaults, **args}


def _event_refusal(values):
    if values.get("event_offset") and not values.get("event_seq"):
        return _error("A positive event_offset requires a positive event_seq from the same fragment. "
                      "Restart at offset 0 if the sequence is unavailable")
    if "task_id" in values and "task_ids" in values:
        return _error("Use task_id or between 1 and 50 task_ids for outcome observation")
    if "task_id" in values or "task_ids" in values:
        if values.get("tasks_offset"):
            return _error("tasks_offset applies only to outcome observation without task_id or task_ids")
        if "tasks_cursor" in values:
            from .outcomes import RESTART
            return _error(RESTART, "cursor_expired", next_steps=[RESTART],
                          details={"cursor_kind": "outcome_tasks", "resume_cursor": None})
    return _error("Use tasks_cursor or tasks_offset separately")


def _diagnose(op, selector, choice, values, failure):
    """Explain a failed schema without echoing untrusted values or map keys."""
    for key in op.required(choice):
        if key not in values:
            return _missing(op, selector, choice, key)
    for key in op.properties:
        if key in values and key not in op.allowed(choice):
            return _inapplicable(op, selector, key)
    if op.name in ("codex_start", "codex_sessions") and sum(key in values for key in SCOPE) != 1:
        return _error("Supply exactly one existing workdir or selected project_id")
    if choice.exactly and sum(key in values for key in choice.exactly) != 1:
        return _error(f"{op.name} {op.field}={selector}: supply exactly one {' or '.join(choice.exactly)}")
    if choice.confirmation == "confirm_stopped" and values["confirm_stopped"] is not True:
        return _error("Confirm that this conversation is stopped in other Codex clients before importing it")
    if choice.confirmation == "confirm_history_only":
        return _error("Confirm that this removes conversation history, not filesystem changes")
    if op.name == "codex_events":
        return _event_refusal(values)
    if op.name in ("codex_list", "codex_subagents"):
        return _error(f"{op.name}: use cursor or offset separately")
    if op.name == "codex_get" and selector in ("permissions", "result"):
        prefix = "Permission receipt" if selector == "permissions" else "Result record"
        return _error(f"{prefix} limit must be between 1 and 200")
    if op.name == "codex_queue" and selector == "reorder":
        return _error("Provide a nonempty list of unique ordered_ids")
    if op.name == "codex_plans" and selector in ("validate", "submit"):
        # Recover specific graph diagnostics for malformed node targets.
        from . import plans
        try:
            canonical = plans.validate(values["spec"])
        except plans.PlanError as exc:
            return _error(str(exc), details=exc.details)
        if op is LEGACY_PLANS and any("settings" in n for n in canonical["nodes"]):
            return _error("Plan node settings require --tool-profile full", details={"plan_error": "invalid_plan"})
        if any(n["action"] != "start" and "node" not in n["target"] for n in canonical["nodes"]):
            return _error("send and review nodes must name an earlier start node as target",
                          details={"plan_error": "invalid_target"})
    for key in ("path", "workdir", "repo"):
        if key in values and str(failure).startswith(f"arguments.{key}:"):
            return _error(f"{op.name}: supply an absolute local {key}")
    return failure


def check(op, args):
    """Enforce the same closed object published to clients, including defaults."""
    values = dict(args)
    _identity(op, values)
    selector = op.select(values)
    choice = op.choices[selector]
    try:
        validate(values, _LEGACY_PLAN_SCHEMA if op is LEGACY_PLANS else _SCHEMAS[op.name])
    except BridgeError as exc:
        raise _diagnose(op, selector, choice, values, exc) from None
    if op.name == "codex_events" and selector == "outcome":
        # A schema can constrain map value types, but cannot compare the
        # dynamic set of map keys with IDs supplied in a different property.
        selected = [values["task_id"]] if "task_id" in values else values.get("task_ids")
        if selected and set(values.get("cursors", {})).difference(selected):
            raise _error("Outcome cursors must name only the selected task_ids")
