"""Live display only. A tool's progress text never enters a journal or decision."""

import re
from dataclasses import dataclass, field

from .contract import MCP_TOOL_PROGRESS

_MAX_ITEMS = 256
_PHASES = ("checking inputs", "processing", "preparing", "waiting", "running")


def _display(message):
    # The payload may contain secrets, private reasoning or instructions.
    # Parse a small, complete grammar and render only bridge-owned words.
    if len(message) <= 64 and message.isascii() and message.isprintable():
        text = message.strip().lower()
        if text in _PHASES:
            return "MCP tool is " + text
        match = re.fullmatch(r"([0-9]{1,3})%", text)
        if match and int(match[1]) <= 100:
            return f"MCP tool reports {int(match[1])}%"
        match = re.fullmatch(r"(?:step )?([0-9]{1,4})(?:/| of )([0-9]{1,4})", text)
        if match and int(match[2]) and int(match[1]) <= int(match[2]):
            return f"MCP tool reports {int(match[1])} of {int(match[2])}"
    return "MCP tool is running"


@dataclass
class _Turn:
    lifetime: tuple
    # Retire completed ids for the rest of the turn, including completions
    # that overtook their start. At capacity ignore further unknown items.
    seen: set = field(default_factory=set)
    active: dict = field(default_factory=dict)


def _lifetime(service, task):
    return service.dependencies.lifetime(task), getattr(service.trust, "account_epoch", 0)


def _active(service, task):
    if (task["status"] not in ("running", "waiting") or task.get("turn_status") != "inProgress"
            or not task.get("turn_id") or task.get("turn_id") != task.get("projection_turn_id")
            or not service.trust.verified(task)):
        return False
    turn = service.lifecycle.turn(task["id"], task["turn_id"])
    return bool(turn and turn["status"] == "inProgress" and turn["thread_id"] == task["thread_id"])


def observe(service, task, method, params, ingress):
    """Called synchronously in native order. Never infer an owner or start a turn."""
    if (not task or not ingress or ingress.progress_epoch != getattr(service.trust, "account_epoch", 0)
            or service.trust.stale(ingress) or params["threadId"] != task.get("thread_id")
            or params["turnId"] != task.get("turn_id") or not _active(service, task)):
        return False
    turns = service.lifecycle.tool_progress
    state = turns.get(task["id"])
    lifetime = _lifetime(service, task)
    if method == MCP_TOOL_PROGRESS:
        key = params["itemId"]
        if not state or state.lifetime != lifetime or key not in state.active:
            return False
        message = _display(params["message"])
        if state.active[key] == message and next(reversed(state.active)) == key:
            return False
        # Preserve simultaneous calls. Completing the latest one reveals the
        # most recent update from another item that is still running.
        del state.active[key]
        state.active[key] = message
        return True
    item = params["item"]
    key = item["id"]
    if not key or len(key) > 256 or not key.isprintable() or key != key.strip():
        return False
    if not state or state.lifetime != lifetime:
        state = turns[task["id"]] = _Turn(lifetime)
    if key not in state.seen and len(state.seen) < _MAX_ITEMS:
        state.seen.add(key)
        if method == "item/started" and item.get("status") == "inProgress":
            state.active[key] = None
    if method == "item/completed":
        state.active.pop(key, None)
    return False


def current(service, task):
    state = service.lifecycle.tool_progress.get(task["id"])
    if state and state.lifetime == _lifetime(service, task) and _active(service, task):
        message = next((value for value in reversed(state.active.values()) if value), None)
        if message and not (service.resources.policy(task.get("root_task_id", task["id"]))[1] or {}).get("active"):
            return message
    return None
