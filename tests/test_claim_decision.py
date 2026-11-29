"""Compare workspace claim decisions with the inline decision at 9a648bd."""

import unittest
from operator import eq
from unittest.mock import Mock, call

from codex_local_mcp.lifecycle import TERMINAL
from codex_local_mcp.reconciliation import classify_native_claims


def original_decision(task, native, goal, turn, queue, terminals, not_loaded, same_path):
    """Tag the two early returns from the original Service._reconcile_claims block."""
    if (not isinstance(native, dict) or not isinstance(native.get("status"), dict)
            or not isinstance(goal, dict) or any(not isinstance(t, dict) for t in terminals)):
        return "invalid_shape"
    native_status = native.get("status", {}).get("type")
    goal_value = goal.get("goal")
    goal_status = goal_value.get("status") if isinstance(goal_value, dict) else None
    if (native_status not in ("active", "idle", "notLoaded") or "goal" not in goal
            or native.get("id") != task["thread_id"]
            or (task.get("turn_id") is not None and not turn)
            or (turn is not None and (not isinstance(turn, dict) or not turn.get("id")
                or not isinstance(turn.get("status"), str) or turn["status"] not in TERMINAL | {"inProgress"}))
            or not native.get("cwd") or not same_path(native["cwd"], task.get("native_cwd", task["project"]))
            or (goal_value is not None and goal_status not in ("active", "paused", "blocked", "complete"))):
        return "invalid_state"
    running = bool(turn and turn.get("status") == "inProgress")
    background = bool(terminals)
    active_thread = native_status == "active" and not running
    states = {"goal": bool(goal_value and goal_status == "active"), "queue": bool(queue),
              "turn": running, "background": background or active_thread,
              "uncertain": not_loaded and (not turn or turn["status"] not in TERMINAL)}
    return native_status, goal_status, states


class ClaimDecisionTest(unittest.TestCase):
    def test_classify_native_claims(self):
        task = {"thread_id": "thread", "project": "project"}
        native = {"id": "thread", "status": {"type": "idle"}, "cwd": "project"}
        idle = {"task": task, "native": native, "goal": {"goal": None}, "turn": None,
                "queue": [], "terminals": [], "not_loaded": False}
        active = {**native, "status": {"type": "active"}}
        unloaded = {"native": {**native, "status": {"type": "notLoaded"}}, "not_loaded": True}
        running = {"id": "turn", "status": "inProgress"}
        completed = {"id": "turn", "status": "completed"}
        same_project = [call("project", "project")]

        # Each row overrides the idle observation and specifies every expected path comparison.
        cases = [
            ("non-dict thread", {"native": None}, []),
            ("non-dict status", {"native": {**native, "status": "idle"}}, []),
            ("non-dict goal response", {"goal": []}, []),
            ("non-dict terminal", {"terminals": [{}, None]}, []),
            ("unknown thread status", {"native": {**native, "status": {"type": "other"}}}, []),
            ("missing goal key", {"goal": {}}, []),
            ("foreign thread", {"native": {**native, "id": "foreign"}}, []),
            ("missing known turn", {"task": {**task, "turn_id": "turn"}}, []),
            ("non-dict turn", {"turn": "turn"}, []),
            ("missing turn id", {"turn": {"status": "completed"}}, []),
            ("non-string turn status", {"turn": {"id": "turn", "status": []}}, []),
            ("unknown turn status", {"turn": {"id": "turn", "status": "other"}}, []),
            ("missing cwd", {"native": {"id": "thread", "status": {"type": "idle"}}}, []),
            ("different cwd", {"native": {**native, "cwd": "other"}}, [call("other", "project")]),
            ("native cwd overrides project", {"task": {**task, "native_cwd": "worktree"},
                "native": {**native, "cwd": "worktree"}}, [call("worktree", "worktree")]),
            ("non-dict goal value", {"goal": {"goal": "active"}}, same_project),
            ("invalid goal status", {"goal": {"goal": {"status": "other"}}}, same_project),
            ("idle thread", {}, same_project),
            ("active without a turn", {"native": active}, same_project),
            ("active after a terminal turn", {"native": active, "turn": completed}, same_project),
            ("active running turn", {"native": active, "turn": running, "task": {**task, "turn_id": "turn"}}, same_project),
            ("idle with queued work", {"queue": [{"id": "entry"}]}, same_project),
            ("idle with a background terminal", {"terminals": [{}]}, same_project),
            ("running with a background terminal", {"native": active, "turn": running, "terminals": [{}]}, same_project),
            ("not loaded without a turn", unloaded, same_project),
            ("not loaded with a running turn", {**unloaded, "turn": running}, same_project),
            ("uncertainty uses the supplied flag", {"not_loaded": True}, same_project),
        ]
        for status in ("completed", "failed", "interrupted"):
            cases.append((f"not loaded with {status} turn",
                          {**unloaded, "turn": {"id": "turn", "status": status}}, same_project))
        for status in ("active", "paused", "blocked", "complete"):
            cases.append((f"{status} goal", {"goal": {"goal": {"status": status}}}, same_project))

        for name, changes, expected_calls in cases:
            with self.subTest(name=name):
                inputs = {**idle, **changes}
                old_path, new_path = Mock(side_effect=eq), Mock(side_effect=eq)
                expected = original_decision(**inputs, same_path=old_path)
                self.assertEqual(classify_native_claims(**inputs, same_path=new_path), expected)
                self.assertEqual(old_path.call_args_list, expected_calls)
                self.assertEqual(new_path.call_args_list, expected_calls)
