"""Authority explanations and one approval gate, independent of UI channels."""

import hashlib
import json
import os
from pathlib import Path, PureWindowsPath

from . import forms
from .security import BridgeError, redact, within
from .supervision import save_receipt

HUMAN_SOURCES = frozenset({"host_elicitation", "local_terminal"})
COMMAND_REVIEW_STEP = "Use an interactive Codex client that supports this approval"


def command_approval_limitation(params, recorded=None):
    """Only ordinary command and stdin callbacks may enter bridge review."""
    # Both native pins default an omitted kind to command. Retries and
    # subcommands can have their own approvalId without being checkpoints.
    for proposal in (params,) if recorded is None else (params, recorded):
        kind, callback = proposal.get("kind", "command"), proposal.get("approvalId")
        if kind == "humanCommand" or "requiredHumanApproval" in proposal:
            return f"Mandatory human command checkpoints (requiredHumanApproval) are disabled. {COMMAND_REVIEW_STEP}"
        if (kind not in ("command", "writeStdin") or (kind == "writeStdin" and callback is None)
                or (callback is not None and (not isinstance(callback, str) or not callback.strip()))):
            return f"Unsupported command approval kind or callback identifier. {COMMAND_REVIEW_STEP}"
    if recorded is not None and (params.get("kind", "command") != recorded.get("kind", "command")
                                 or params.get("approvalId") != recorded.get("approvalId")):
        return f"The native command approval callback changed. {COMMAND_REVIEW_STEP}"
    if recorded is not None and params.get("networkApprovalContext") != recorded.get("networkApprovalContext"):
        return f"The network destination changed or was hidden. {COMMAND_REVIEW_STEP}"
    return None


def require_ordinary_command(request, params):
    # Recheck both the recorded proposal and the live callback. A trusted
    # review source or an enabled relay cannot satisfy a managed checkpoint.
    reason = command_approval_limitation(params, request.get("params"))
    if reason:
        raise BridgeError(reason, code="invalid_response", next_steps=[COMMAND_REVIEW_STEP])


def validate_settings_reviewer(mode):
    if mode == "inherit":
        raise BridgeError("approval_mode inherit applies only when a task is started; choose ask or approve_for_me", code="invalid_arguments")


def destination_notice(request):
    """Explain native grouping without guessing a port or counting bridge callbacks."""
    if request.get("kind") != "command_approval":
        return None
    params = request.get("params") or {}
    context = params.get("networkApprovalContext")
    if not isinstance(context, dict):
        return None
    # Use only the disclosed request, never the raw callback or normalized host.
    host = json.dumps(redact(context.get("host")), ensure_ascii=False)
    protocol = json.dumps(redact(context.get("protocol")), ensure_ascii=False)
    destination = f"Requested host {host} over {protocol}."
    # The inbox and denial-only fallback must stay bounded even for a bad peer.
    # Complete details retain the exact value in networkApprovalContext.
    if len(destination.encode()) > 2048:
        destination = "Inspect the full request for the network destination."
    missing = "" if params.get("command") else " No command was supplied."
    return (f"{destination}{missing} One approval may release multiple queued connections "
            "to this destination. It grants no session-wide access.")


def review_markers(request):
    required = request.get("kind") == "file_approval" and bool(request.get("content_redacted"))
    count = request.get("redaction_count", 0)
    warning = request.get("review_warning") if request.get("kind") in (*forms.KINDS, "command_approval") else None
    if required:
        warning = f"Values were hidden in this file-change proposal ({count} redacted fields). A person must review it before acceptance."
    elif not warning:
        warning = destination_notice(request)
    return {"person_review_required": required, "review_warning": warning}


def decision_source(service, request, result, *, human, review_source):
    if review_source is not None and (not human or not isinstance(review_source, str) or review_source not in HUMAN_SOURCES):
        raise BridgeError("review_source is private to a trusted human review route", code="invalid_arguments")
    denial = service.is_denial(request["kind"], result)
    if not denial and request["kind"] == "command_approval":
        require_ordinary_command(request, service.raw_requests[request["id"]])
    if not denial and request["kind"] in forms.KINDS:
        # The UI, a human source and an enabled relay cannot establish that
        # the live proposal or answer is safe. Recheck under the write lock.
        forms.validate_response(request, service.raw_requests[request["id"]], result)
    if (request["kind"] == "file_approval" and result.get("decision") == "accept"
            and request.get("content_redacted") and not human):
        raise BridgeError("A person must review this redacted file-change proposal through the client prompt or local terminal review; approval_relay cannot accept it",
                          code="person_review_required")
    if request["requires_human"] and not human and not service.config.approval_relay and not denial:
        raise BridgeError("Human review required. Run the local review command or ask through a client form. "
                          "approval_relay is disabled.", code="human_review_required")
    return (review_source or "human") if human else "main_agent_denial" if denial else "operator_relay" if request["requires_human"] else "main_agent"


def settings_view(service, task):
    from .sessions import REVIEWERS, reviewer_mode
    from .managed_worktrees import shared_resources
    project = service.store.get("projects", task["project_id"]) if hasattr(service, "store") and task.get("project_id") else {}
    requested = task.get("requested_settings") or {k: task.get(k) for k in ("access", "approval_mode", "model", "effort", "collaboration_mode", "service_tier")}
    active = service.trust.current_settings(task)
    running = service.trust.active_model(task, display=True)
    effective = {k: running.get(k) for k in ("access", "approval_mode", "model", "effort", "collaboration_mode", "service_tier")}
    mode = reviewer_mode(task.get("approvals_reviewer"))
    effective["approval_mode"] = active.get("approval_mode", mode)
    effective.update(approvals_reviewer=REVIEWERS.get(effective["approval_mode"]), permission_profile=task.get("native_permission_profile"),
        approval_policy=task.get("native_approval_policy"), cwd=task.get("native_cwd"),
        verified=not project.get("removed") and service.trust.verified(task))
    if task["status"] in ("running", "waiting", "interrupting"):
        turn = service.trust.turn_scope(task)
        effective["turn_verified"] = bool(effective["verified"] and turn and turn.turn_overrides is not None)
        if not effective["turn_verified"]:
            effective["thread_defaults"] = ["approval_mode", "approvals_reviewer"]
            if not turn:
                effective["thread_defaults"].extend(("model", "effort", "service_tier"))
    inherited = {k: effective.get(k) for k, v in requested.items() if v is None or (k == "approval_mode" and v == "inherit")}
    if requested.get("approval_mode") == "inherit":
        inherited["approval_mode"] = mode
    return redact({"format_version": 1, "requested": requested, "current_turn_overrides": active,
        "effective": effective, "inherited": inherited,
        "requested_source": "recorded_input" if task.get("requested_settings") else "stored_projection",
        "inherited_from_task_id": task.get("parent_task_id"),
        "configured_boundary": {"project": task["project"], "read_roots": [task["project"], *map(str, service.config.toolchain_paths)],
            "write_roots": [task["project"]] if effective["access"] == "write" else [], "system_reads": "minimal",
            "network": "requires native approval", "permission_grants": "turn only",
            **({"shared_resources": shared_resources(project)} if project.get("worktree") else {})}})


def path_view(value, cwd, project):
    result = {"requested": value, "normalized": None, "in_project": False}
    if not isinstance(value, str) or not value or "\x00" in value:
        return result
    if PureWindowsPath(value).drive and not PureWindowsPath(value).is_absolute():
        return result
    if os.name != "nt" and (PureWindowsPath(value).drive or "\\" in value):
        return result
    try:
        resolved = (Path(cwd) / value).resolve()
        result.update(normalized=str(resolved), in_project=within(resolved, Path(project).resolve()))
    except (OSError, ValueError, RuntimeError, TypeError):
        pass
    return result


def permission_view(service, request, params, task):
    cwd, project = task.get("native_cwd") or task["project"], task["project"]
    requested_cwd = params.get("cwd", cwd)
    sources, destinations, filesystem, unknown = [], [], [], []
    if request["kind"] == "command_approval":
        resolved_cwd = path_view(requested_cwd, cwd, project)
        cwd = resolved_cwd["normalized"]
        if cwd is None:
            unknown.append("command_cwd_unresolved")
        elif not resolved_cwd["in_project"]:
            unknown.append("command_cwd_outside_project")
    network = {"requested": False, "host": None, "requested_host": None, "protocol": None, "scope": "none"}
    if request["kind"] == "file_approval":
        for change in params.get("proposedChanges") or []:
            if not isinstance(change, dict):
                unknown.append("unknown_change_shape")
                continue
            kind = change.get("kind") or {}
            if not isinstance(kind, dict) or kind.get("type") not in ("add", "delete", "update"):
                unknown.append("unknown_change_kind")
                kind = {} if not isinstance(kind, dict) else kind
            sources.append({**path_view(change.get("path"), cwd, project), "action": kind.get("type")})
            if kind.get("move_path") is not None:
                destinations.append(path_view(kind["move_path"], cwd, project))
    elif request["kind"] == "permissions":
        try:
            permissions = service.normalize_permissions(params.get("permissions"))
            network["requested"] = bool(permissions.get("network", {}).get("enabled"))
            if network["requested"]:
                network["scope"] = "all_hosts"
            fs = permissions.get("fileSystem") or {}
            for key in ("read", "write"):
                filesystem += [{**path_view(path, cwd, project), "access": key} for path in fs.get(key, [])]
            for entry in fs.get("entries", []):
                filesystem.append({**path_view(entry["path"]["path"], cwd, project), "access": entry["access"]})
        except BridgeError:
            unknown.append("unsupported_permission_scope")
    context = params.get("networkApprovalContext")
    if isinstance(context, dict):
        host = context.get("host")
        network = {"requested": True, "host": host.strip().lower().rstrip(".") if isinstance(host, str) else None,
                   "requested_host": host, "protocol": context.get("protocol"), "scope": "specified_host"}
    if request["kind"] == "command_approval" and command_approval_limitation(params, request.get("params")):
        unknown.append("command_approval_unverified")
    settings = settings_view(service, task)
    if not settings["effective"]["verified"]:
        unknown.append("native_thread_unverified")
    paths = [*sources, *destinations, *filesystem]
    if any(not p["in_project"] for p in paths):
        unknown.append("affected_path_outside_project_or_unresolved")
    scope_valid = settings["effective"]["verified"] and not unknown
    if request["kind"] == "file_approval":
        try:
            service.validate_file_paths(request, params)
        except (BridgeError, TypeError, ValueError):
            scope_valid = False
    view = {"format_version": 1, "kind": request["kind"], "cwd": cwd, "requested_cwd": requested_cwd, "project": project,
        "sources": sources, "destinations": destinations, "filesystem": filesystem,
        "grant_root": path_view(params["grantRoot"], cwd, project) if params.get("grantRoot") is not None else None,
        "network": network, "scope": "turn" if request["kind"] == "permissions" else "request", "session_grant": False,
        "scope_verified": bool(scope_valid), "unknown": unknown, "settings": settings}
    return redact(view)


def receipt_fields(request, params, source, decision):
    receipt = {"request_id": request["id"], "pending_request_id": request["id"], "request_id_kind": "pending_request",
        "task_id": request["task_id"], "kind": request["kind"],
        "generation": request.get("generation"), "thread_id": params.get("threadId"), "turn_id": params.get("turnId"),
        "item_id": params.get("itemId"), "proposal_revision": request.get("proposal_revision"),
        "proposal_hash": request.get("proposal_hash"), "proposal_known": bool(request.get("proposal_hash")),
        "decision": decision, "decision_source": source,
        "delivery": "uncertain", "content_redacted": bool(request.get("content_redacted")),
        "redaction_count": request.get("redaction_count", 0), "authorization_scope": "turn" if request["kind"] == "permissions" else "request"}
    if request.get("decision_envelope"):
        receipt.update(decision_id=request["decision_envelope"]["id"], decision_context_hash=request["decision_envelope"]["context_hash"])
    return receipt


def native_receipt(service, task, params):
    review_id = params.get("reviewId")
    if not isinstance(review_id, str) or not review_id:
        return
    identity = [service.backend.generation, task["thread_id"], params.get("turnId"), review_id]
    request_id = "native_review:" + hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    if service.store.db.execute("SELECT 1 FROM decision_receipts WHERE request_id=?", (request_id,)).fetchone():
        return
    item_id = params.get("targetItemId")
    proposal = service.file_proposals.get((service.backend.generation, task["thread_id"], params.get("turnId"), item_id))
    _, redaction = service.review_content({"proposedChanges": proposal["changes"]}) if proposal else ({}, {"content_redacted": False, "redaction_count": 0})
    receipt = save_receipt(service.store, {"request_id": request_id, "request_id_kind": "native_review", "task_id": task["id"], "kind": "native_review",
        "generation": service.backend.generation, "thread_id": task["thread_id"], "turn_id": params.get("turnId"),
        "item_id": item_id, "native_review_id": review_id, "native_completed_at_ms": params.get("completedAtMs"),
        "decision": (params.get("review") or {}).get("status"),
        "decision_source": "codex_reviewer", "delivery": "observed", "authorization_scope": "request",
        "proposal_revision": proposal["revision"] if proposal else None, "proposal_hash": proposal["hash"] if proposal else None,
        "proposal_known": bool(proposal), **redaction})
    service.store.event(task["id"], "bridge/decision_receipt", receipt)
