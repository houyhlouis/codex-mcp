"""Live native dependencies of an MCP execution.

Ancestry gives us a search boundary, never a reason to show or answer a
request. Turn.rootTurnId names the first turn in a chain of work. Native
collab items can narrow that chain to explicit wait targets, or establish
the receiver when the turn has no causal root. Nothing here starts work,
adopts threads or survives disconnection.
"""

import hashlib
import json
from dataclasses import dataclass, field

from . import approvals


@dataclass(frozen=True)
class InputScope:
    verified: bool
    digest: str


@dataclass
class _Turn:
    lifetime: tuple
    parent: tuple | None
    root: str | None = None
    waits: dict = field(default_factory=dict)
    spawned: set = field(default_factory=set)
    conflicting: bool = False


class Dependencies:
    def __init__(self, service):
        self.service = service
        self.turns = {}

    def lifetime(self, task):
        return (task["id"], task["thread_id"], task.get("turn_id"), task.get("session_id"),
                task.get("verified_generation"), self.service.trust.revisions.get(task["thread_id"]))

    def observe(self, task, method, params):
        """Run synchronously after the turn projection commits, including adoption."""
        turn = params.get("turn") or {}
        item = params.get("item") or {}
        if method == "turn/started":
            if not task.get("native_child") or turn.get("id") != task.get("turn_id"):
                return
        elif (method not in ("item/started", "item/completed") or item.get("type") != "collabAgentToolCall"
                or params.get("turnId") != task.get("turn_id") or item.get("senderThreadId") != task["thread_id"]):
            return
        if task.get("turn_status") != "inProgress" or not self.service.trust.verified(task):
            return
        lifetime = self.lifetime(task)
        node = self.turns.get(task["id"])
        if not node or node.lifetime != lifetime:
            parent = self.service.store.task_head(task["parent_task_id"]) if task.get("native_child") else None
            node = self.turns[task["id"]] = _Turn(lifetime, self.lifetime(parent) if parent else None)
        if method == "turn/started":
            root = turn.get("rootTurnId")
            if root:
                if node.root and root != node.root:
                    node.conflicting = True
                node.root = root
            return
        receivers = item.get("receiverThreadIds")
        if (not isinstance(receivers, list) or len(receivers) > 1024
                or not all(isinstance(key, str) and key for key in receivers)):
            if item.get("tool") == "wait":
                node.conflicting = True
            return
        if item.get("tool") == "wait":
            key = item["id"]
            if len(node.waits) >= 1024 and key not in node.waits:
                node.conflicting = True
                return
            if method == "item/completed":
                # The last wait can time out with its target still waiting.
                # Never fall back to the wider causal chain, or resurrect a
                # finished wait on a duplicate start for the same item.
                node.waits[key] = None
            elif item.get("status") == "inProgress" and receivers and key not in node.waits:
                # Pin an existing receiver now. A not-yet-adopted receiver
                # can match only its initial turn, never a later follow-up.
                if len(receivers) + sum(len(targets) for targets in node.waits.values() if targets) > 1024:
                    node.conflicting = True
                    return
                node.waits[key] = {target: self.lifetime(child) if (
                    (child := self.service.task_for_thread(target)) and child.get("turn_id")) else None
                    for target in receivers}
        elif (item.get("tool") == "spawnAgent" and method == "item/completed" and item.get("status") == "completed"
              and len(receivers) == 1 and len(node.spawned) < 1024):
            node.spawned.add(receivers[0])

    def _first_turn(self, task):
        first = self.service.store.db.execute("SELECT turn_id FROM turns WHERE task_id=? ORDER BY rowid LIMIT 1",
                                             (task["id"],)).fetchone()
        return first and first[0] == task["turn_id"]

    def _active(self, task):
        if task.get("turn_status") != "inProgress" or task["status"] == "interrupting":
            return False
        turn = self.service.lifecycle.turn(task["id"], task["turn_id"])
        return bool(turn and turn["thread_id"] == task["thread_id"] and turn["status"] == "inProgress")

    def _link(self, record, child, parent, branch):
        node = self.turns.get(child["id"])
        if (not node or node.conflicting or node.lifetime != self.lifetime(child)
                or node.parent != self.lifetime(parent)):
            return None
        origin = node.root
        if origin and origin not in (record["turn_id"], parent["turn_id"]):
            return None
        caller = self.turns.get(parent["id"])
        if not caller or caller.lifetime != self.lifetime(parent):
            return origin
        if caller.conflicting:
            return None
        if caller.waits:
            # A wait can explicitly name a grandchild. Other active
            # branches, even ones sharing a causal root, are independent.
            for key, targets in caller.waits.items():
                if targets:
                    for receiver in branch:
                        thread = receiver["thread_id"]
                        if thread in targets and (targets[thread] == self.lifetime(receiver) or
                                targets[thread] is None and self._first_turn(receiver)):
                            return ("wait", key, thread)
            return None
        if not origin and child["thread_id"] in caller.spawned and self._first_turn(child):
            return ("spawn", child["thread_id"])
        return origin

    def scope(self, record, request):
        """None means unrelated. A related but unverified request is passive only."""
        service = self.service
        owner = service.store.task_head(request["task_id"])
        if (record["cancel_requested"] or request.get("blocking") is not True
                or request["params"].get("threadId") != owner.get("thread_id")
                or service.lifecycle.request_turn(request) != owner.get("turn_id")
                or request.get("parent_task_id") != owner.get("parent_task_id")
                or request.get("root_task_id") != owner.get("root_task_id", owner["id"])):
            return None
        branch, links = [owner], []
        while branch[-1]["id"] != record["bridge_task_id"]:
            child = branch[-1]
            if len(branch) > 16 or not child.get("native_child") or not child.get("parent_task_id"):
                return None
            parent = service.store.task_head(child["parent_task_id"])
            link = self._link(record, child, parent, branch)
            if (parent.get("session_id") != child.get("session_id") or parent["project_id"] != child["project_id"]
                    or child.get("root_task_id") != parent.get("root_task_id", parent["id"])
                    or not link):
                return None
            links.append(link)
            branch.append(parent)
        task = branch[-1]
        if (task.get("turn_id") != record["turn_id"] or task.get("thread_id") != record["thread_id"]
                or not all(self._active(t) for t in branch)):
            return None
        raw = service.raw_requests.get(request["id"])
        root = service.store.task_head(task["root_task_id"]) if task.get("native_child") else task
        verified = (request["generation"] == record["generation"] == service.backend.generation
                    and root.get("thread_id") == root.get("session_id") == owner.get("session_id")
                    and service.trust.current_request(request, owner) and isinstance(raw, dict)
                    and all(raw.get(k) == request["params"].get(k) for k in ("threadId", "turnId", "itemId"))
                    and all(t["status"] in ("running", "waiting") and service.trust.verified(t) for t in branch))
        # Keep full path identity out of the bounded durable form ledger.
        # Each recheck reconstructs the live path, including every intervening
        # task/thread/turn, session, generation and revocation revision.
        identity = [record["id"], request["id"], request["rpc_id"], request["kind"], request.get("proposal_revision"),
                    approvals.proposal_hash(request["generation"], request["method"], raw) if verified else None,
                    [self.lifetime(t) for t in branch], links]
        return InputScope(verified, hashlib.sha256(json.dumps(identity).encode()).hexdigest())
