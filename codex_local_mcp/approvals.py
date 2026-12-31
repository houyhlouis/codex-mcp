"""Native approval intake, proposal binding and one-shot delivery.

Service owns the live maps and drains its per-request response tasks on close.
Intake and proposal changes commit synchronously with the affected request
revision. Delivery claims a pending row before yielding, then rechecks authority
and records its receipt under the native write lock. No SQLite transaction
crosses an await and these paths never take admission or family locks.
"""

import hashlib
import json
import os
import time
import uuid
from pathlib import Path, PureWindowsPath

from . import authority, decisions, forms
from .contract import NATIVE_FORM_REQUESTS
from .lifecycle import TERMINAL
from .security import BridgeError, same_path, within
from .supervision import save_receipt

REQUEST_KINDS = {
    "item/commandExecution/requestApproval": "command_approval",
    "item/fileChange/requestApproval": "file_approval",
    "item/permissions/requestApproval": "permissions",
    **NATIVE_FORM_REQUESTS,
    "item/tool/call": "parent_question",
}


def proposal_hash(generation, method, params):
    return hashlib.sha256(json.dumps([generation, method, params], sort_keys=True,
        ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def public_request(service, req):
    result = {k: v for k, v in req.items() if k not in ("rpc_id", "generation", "session_revision")}
    result.update(authority.review_markers(req))
    if req.get("kind") in forms.KINDS:
        return forms.public(result, service.raw_requests.get(req["id"]))
    if req.get("kind") in ("file_approval", "command_approval", "permissions"):
        task = service.task(req["task_id"], allow_deleted=True)
        params = service.raw_requests.get(req["id"], req.get("params", {}))
        result["permission_view"] = authority.permission_view(service, req, params, task)
        if req["kind"] == "command_approval" and (reason := authority.command_approval_limitation(params, req["params"])):
            # A pre-existing unsupported request must not block the inbox
            # or offer acceptance in an otherwise ordinary review form.
            offered = params.get("availableDecisions")
            choices = [d for d in ("decline", "cancel") if offered is None or isinstance(offered, list) and d in offered]
            if notice := authority.destination_notice(req):
                reason = f"{notice} {reason}"
            result.update(review_warning=reason, params={**req["params"], "availableDecisions": choices})
            result["permission_view"]["scope_verified"] = False
    return decisions.public_request(result)


async def intake(service, msg, task, method, params, turn_id):
    verified = bool(task and service.trust.verified(task))
    # An owned request can precede verification. Keep the observation
    # visible without binding it to this or a future grant. A revoked
    # session cannot supply new requests until it has been reverified.
    observation = task and task.get("thread_id") not in service.trust.revisions
    reason = authority.command_approval_limitation(params) if method == "item/commandExecution/requestApproval" else None
    if reason or not task or method not in REQUEST_KINDS or not (verified or observation):
        await service.backend.respond(msg["id"], error={"code": -32601,
            "message": reason or "Unsupported or unowned request; no permission granted"})
        rejection = {"method": method}
        if reason:
            # Item ids can be shared. Record each refusal independently
            # without retaining the raw command or native callback id.
            rejection.update(reason=reason, request_id=str(uuid.uuid4()))
        with service.store.transaction():
            service.store.event(task["id"] if task else None, "bridge/request_rejected", rejection)
        await service.wake()
        return
    if method == "item/tool/call" and params.get("tool") != "ask_parent":
        await service.backend.respond(msg["id"], {"success": False,
            "contentItems": [{"type": "inputText", "text": "Unknown bridge tool"}]})
        return
    if method == "item/fileChange/requestApproval":
        proposal = service.file_proposals.get(service.proposal_key(params))
        # Request-supplied patches cannot replace the current native item.
        params = {**params, "proposedChanges": proposal["changes"] if proposal else []}
    # Omit the entire unsupported prompt (including defaults and URLs) before
    # the inbox projection, event journal or even the live map can retain it.
    kind = REQUEST_KINDS[method]
    form = forms.public({"kind": kind, "params": params}) if kind in forms.KINDS else None
    if form and form.get("review_warning"):
        params = content = form["params"]
        redaction = {k: form[k] for k in ("review_warning", "content_redacted", "redaction_count")}
    else:
        content, redaction = service.review_content(params)
    request = {"id": str(uuid.uuid4()), "task_id": task["id"], "method": method,
               "kind": kind, "params": content, **redaction,
               "rpc_id": msg["id"], "generation": service.backend.generation,
               "session_revision": service.trust.revisions[task["thread_id"]] if verified else None,
               "status": "pending", "created_at": time.time()}
    request["parent_task_id"] = task.get("parent_task_id")
    request["root_task_id"] = task.get("root_task_id", task["id"])
    request["requires_human"] = request["kind"] != "parent_question"
    request["blocking"] = params.get("isBlocking", True)
    if request["kind"] == "file_approval":
        request.update(proposal_hash=proposal["hash"] if proposal else None,
                       proposal_revision=proposal["revision"] if proposal else None)
    elif request.get("review_warning"):
        request.update(proposal_hash=None, proposal_revision=1)
    else:
        request.update(proposal_hash=proposal_hash(service.backend.generation, method, params), proposal_revision=1)
    rejected = None
    with service.store.transaction():
        if turn_id:
            task = service.begin_turn(task["id"], turn_id, source="implicit")
        if request["kind"] == "elicitation":
            # Keep optional correlation out of native params, hashes and
            # decision receipts. It only bounds the lifetime of this form.
            request.update(protocol_scope="thread" if params.get("turnId") is None else "turn",
                           observed_turn_id=service.lifecycle.active_turn(task))
        # A request may be the first observation of a new turn. Check its
        # native identity after begin_turn has resolved late or duplicate IDs.
        if params.get("turnId") is not None and params["turnId"] != service.lifecycle.active_turn(task):
            request["status"] = "expired"
        elif request["kind"] == "parent_question" and "envelope" in params["arguments"]:
            try:
                record = decisions.bind(service, task, params["arguments"]["envelope"], kind="question", request_id=request["id"],
                    question=params["arguments"]["question"], context=params["arguments"].get("context"))
            except decisions.DecisionError as exc:
                rejected = exc
            else:
                request.update(decision_envelope=record, decision_summary=decisions.summary(record))
        if request["status"] == "expired":
            service.store.save("requests", request)
            service.store.event(task["id"], "bridge/request_rejected", {"method": method,
                "reason": "stale_turn", "turnId": params["turnId"], "request_id": request["id"]})
        elif rejected is not None:
            service.store.event(task["id"], "bridge/decision_rejected", {"code": rejected.code, "turnId": turn_id})
        else:
            request.update(request_authority(service, request, params, task))
            request = service.store.save("requests", request)
            service.raw_requests[request["id"]] = params
            service.store.event(task["id"], "bridge/request", service.public_request(request))
            service.lifecycle.wait(task["id"], service.lifecycle.request_turn(request), request["blocking"])
    if rejected is not None:
        await service.backend.respond(msg["id"], {"success": False, "contentItems": [{"type": "inputText", "text": json.dumps(rejected.as_dict())}]})
    service.schedule_budget_check(task["id"])
    await service.wake()
    return


def proposal_key(service, params):
    return (service.backend.generation, params.get("threadId"), params.get("turnId"), params.get("itemId"))


def update_proposal(service, task, params, item_id, changes):
    if not service.trust.verified(task) or task.get("turn_id") != params.get("turnId") or task.get("turn_status") in TERMINAL:
        return
    params = {**params, "itemId": item_id}
    key = service.proposal_key(params)
    if not all(part is not None for part in key):
        return
    service.proposal_revision += 1
    content = {"generation": key[0], "thread_id": key[1], "turn_id": key[2], "item_id": key[3],
               "cwd": task.get("native_cwd"), "changes": changes}
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    proposal = {"hash": digest, "revision": service.proposal_revision, "changes": changes}
    service.file_proposals[key] = proposal
    with service.store.transaction():
        for _, req in service.store.records("requests", kind="file_approval", generation=key[0], thread_id=key[1], turn_id=key[2], item_id=key[3], statuses=("pending", "answering")):
            if (req["kind"] == "file_approval" and req["status"] in ("pending", "answering")
                    and req["generation"] == key[0] and service.proposal_key(req["params"]) == key):
                raw = service.raw_requests.get(req["id"])
                if raw is not None:
                    service.raw_requests[req["id"]] = {**raw, "proposedChanges": changes}
                content, redaction = service.review_content({**service.raw_requests.get(req["id"], req["params"]), "proposedChanges": changes})
                fields = {"proposal_hash": digest, **redaction, "proposal_revision": proposal["revision"], "params": content}
                fields.update(request_authority(service, {**req, **fields}, service.raw_requests.get(req["id"], content), task))
                service.store.update("requests", req["id"], fields)


def request_authority(service, request, params, task):
    fields = authority.review_markers(request)
    if request["kind"] in ("file_approval", "command_approval", "permissions"):
        view = authority.permission_view(service, request, params, task)
        fields["permission_summary"] = {"scope": view["scope"], "scope_verified": view["scope_verified"],
            "sources": len(view["sources"]), "destinations": len(view["destinations"]),
            "filesystem": len(view["filesystem"]), "network_requested": view["network"]["requested"],
            "session_grant": False}
    return fields


def review_request(service, request_id):
    req = service.store.get("requests", request_id)
    task = service.task(req["task_id"], allow_deleted=True, light=True)
    if (task.get("deleted") or req["status"] != "pending" or req["generation"] != service.backend.generation
            or not service.backend.alive or not service.trust.current_request(req, task)):
        raise BridgeError("Request is resolved, expired, or disconnected; refresh codex_requests", code='stale_request')
    return req


def validate_proposal(service, req, proposal_hash):
    current = service.store.get("requests", req["id"])
    params = service.raw_requests.get(req["id"])
    task = service.task(req["task_id"])
    proposal = service.file_proposals.get(service.proposal_key(params)) if params is not None else None
    if (not proposal or not proposal_hash or proposal_hash != proposal["hash"]
            or req.get("proposal_revision") != proposal["revision"]
            or current.get("proposal_revision") != proposal["revision"]
            or current.get("proposal_hash") != proposal_hash or current["status"] not in ("pending", "answering")
            or current["generation"] != service.backend.generation or not service.backend.alive
            or task.get("turn_id") != params.get("turnId") or not service.trust.verified(task)
            or not service.trust.current_request(current, task)):
        raise BridgeError("File approval proposal is stale or unknown. Read the current proposal and review its proposal_hash.",
                          code="stale_proposal")
    service.validate_file_paths(req, params)


def shown_guard(service, request_id, revision):
    """Bind a terminal or negotiated UI answer to the displayed request."""
    def verify(current, *, claimed=True):
        # Only our pending -> answering claim may have advanced the revision.
        if (type(revision) is not int or revision < 1 or current["id"] != request_id
                or current["revision"] != revision + int(claimed)):
            raise BridgeError("The displayed request changed. Review the current proposal again",
                              code="stale_proposal" if current["kind"] == "file_approval" else "stale_request")
        if current["kind"] in ("command_approval", "permissions"):
            live = service.raw_requests.get(request_id)
            if (not live or current.get("proposal_hash") != proposal_hash(
                    current["generation"], current["method"], live)):
                raise BridgeError("The live approval differs from the displayed request", code="stale_proposal")

    verify(service.review_request(request_id), claimed=False)
    return verify


async def deliver(service, request_id, response, *, human=False, proposal_hash=None, review_source=None, guard=None):
    account = service.trust.account_epoch
    req = service.review_request(request_id)
    params = service.raw_requests.get(request_id)
    if params is None:
        raise BridgeError("Live request is unavailable; resume and request fresh approval", code='state_conflict')
    positive_file = req["kind"] == "file_approval" and isinstance(response, dict) and response.get("decision") == "accept"
    if positive_file:
        service.validate_proposal(req, proposal_hash)
    result = service.validate_response(req, params, response)
    denial = service.is_denial(req["kind"], result)
    authority.decision_source(service, req, result, human=human, review_source=review_source)
    with service.store.transaction():
        claimed = service.store.update("requests", request_id, {"status": "answering"}, expected={"status": "pending"})
        if claimed is None:
            raise BridgeError("Request is resolved, expired, or disconnected; refresh codex_requests", code='state_conflict')
    stale, decision_receipt = False, None
    def before_send():
        nonlocal stale, decision_receipt
        service.trust.check_epoch(account)
        current = service.store.get("requests", request_id)
        task = service.task(req["task_id"])
        if (current["status"] != "answering" or current["generation"] != service.backend.generation
                or not service.backend.alive or request_id not in service.raw_requests
                or service.lifecycle.request_turn(current) != service.lifecycle.active_turn(task)
                or (params.get("turnId") is not None and (params["turnId"] != task.get("turn_id")
                    or task.get("turn_status") in TERMINAL))):
            raise BridgeError("Request is resolved, expired, or disconnected; refresh codex_requests", code='state_conflict')
        try:
            if positive_file:
                service.validate_proposal(req, proposal_hash)
            if guard is not None:
                guard(current)
            if current["kind"] != req["kind"] or current["rpc_id"] != req["rpc_id"] or current["task_id"] != req["task_id"]:
                raise BridgeError("The native request changed before delivery", code="stale_request")
            if not denial:
                if not service.trust.verified(task) or not service.trust.current_request(current, task):
                    raise BridgeError("Native thread scope is unverified; resume before answering this request", code='state_conflict')
                if current["revision"] != claimed["revision"]:
                    raise BridgeError("The request changed before delivery. Review it again", code="stale_request")
                if req["kind"] in ("permissions", "command_approval"):
                    service.validate_response(current, service.raw_requests[request_id], result)
                if req["kind"] == "parent_question":
                    service.validate_response(current, service.raw_requests[request_id], response)
            source = authority.decision_source(service, current, result, human=human, review_source=review_source)
        except BridgeError:
            stale = True
            raise
        # The receipt contains a closed set of decisions, never answer content.
        if req["kind"] in ("command_approval", "file_approval"):
            decision = result["decision"]
        elif req["kind"] == "elicitation":
            decision = result["action"]
        elif req["kind"] == "permissions":
            decision = "deny" if denial else "grant"
        else:
            decision = "answer"
        with service.store.transaction():
            decision_receipt = save_receipt(service.store, authority.receipt_fields(current, params, source, decision))
    try:
        await service.backend.respond(req["rpc_id"], result, before_send=before_send)
        service.trust.check_epoch(account, sent=True)
        sent = confirm_delivery(service, req, params, decision_receipt, human)
    except Exception as exc:
        release_claim(service, req, exc, decision_receipt, rejected=stale)
        await service.wake()
        raise
    service.raw_requests.pop(request_id, None)
    await service.wake()
    return sent


def release_claim(service, req, error, receipt, *, rejected):
    """Only a verified pre-write failure can return an answering row to pending."""
    # The receipt is committed by the last guard under the native write lock.
    # After that point even a local confirmation rollback cannot prove no send.
    if receipt is not None and isinstance(error, BridgeError):
        error.uncertain, error.retryable = True, False
    unsent_timeout = isinstance(error, BridgeError) and error.code == "native_timeout" and not error.uncertain
    pending = (receipt is None and (rejected or unsent_timeout) and service.backend.alive
               and req["generation"] == service.backend.generation)
    with service.store.transaction():
        service.store.update("requests", req["id"], {"status": "pending" if pending else "expired"},
                             expected={"status": "answering"})
    if not pending:
        service.raw_requests.pop(req["id"], None)


def confirm_delivery(service, req, params, decision_receipt, human):
    """Commit and return the native decision without consulting any UI lifetime."""
    request_id = req["id"]
    if decision_receipt is None:
        raise BridgeError("Missing native decision receipt", code="state_invalid", uncertain=True)
    with service.store.transaction():
        service.store.update("requests", request_id, {"status": "answered"}, expected={"status": "answering"})
        # Store the one-shot receipt without copying the answer to the journal.
        decision_receipt = {**decision_receipt, "delivery": "sent"}
        changed = service.store.db.execute("UPDATE decision_receipts SET data=? WHERE id=? AND request_id=?",
            (json.dumps(decision_receipt), decision_receipt["receipt_id"], request_id))
        if changed.rowcount != 1:
            raise BridgeError("Decision receipt changed during native delivery", code="state_invalid", uncertain=True)
        receipt = {"request_id": request_id, "kind": req["kind"], "human_review": human,
                   "receipt_id": decision_receipt["receipt_id"], "decision_source": decision_receipt["decision_source"], "decision": decision_receipt["decision"],
                   "decided_at": decision_receipt["decided_at"]}
        if req["kind"] == "file_approval":
            receipt.update(generation=req["generation"], thread_id=params.get("threadId"),
                turn_id=params.get("turnId"), item_id=params.get("itemId"),
                proposal_revision=req.get("proposal_revision"), proposal_hash=req.get("proposal_hash"))
        service.store.event(req["task_id"], "bridge/response_sent", receipt)
        service.lifecycle.answered(req["task_id"], service.lifecycle.request_turn(req), service.blocking_requests(req["task_id"]))
    return {"request_id": request_id, "status": "sent", "receipt": decision_receipt, "note": "Codex remains responsible for enforcing its policies"}


def validate_response(service, req, params, response):
    if not isinstance(response, dict):
        raise BridgeError("Response must be an object", code='invalid_response')
    kind = req["kind"]
    if kind != "parent_question" and isinstance(response.get("decision"), dict):
        raise BridgeError("Structured decisions are only accepted for ask_parent questions", code="invalid_response")
    if kind in ("command_approval", "file_approval"):
        if set(response) != {"decision"} or response["decision"] not in ("accept", "decline", "cancel"):
            raise BridgeError("Only one-shot accept, decline, or cancel decisions are supported", code='invalid_response')
        offered = params.get("availableDecisions")
        if offered is not None and response["decision"] not in offered:
            raise BridgeError("Decision was not offered by Codex", code='invalid_response')
        if kind == "command_approval" and response["decision"] == "accept":
            authority.require_ordinary_command(req, params)
        if kind == "file_approval" and response["decision"] == "accept":
            service.validate_file_paths(req, params)
        return {"decision": response["decision"]}
    if kind == "parent_question":
        return decisions.answer(service, req, response)
    if kind in forms.KINDS:
        return forms.validate_response(req, params, response)
    if kind == "permissions":
        if set(response) - {"permissions", "scope"} or response.get("scope", "turn") != "turn":
            raise BridgeError("Only turn-scoped permission subsets are supported", code='invalid_response')
        grants = service.normalize_permissions(response.get("permissions", {}))
        if not isinstance(grants, dict) or not subset(grants, params["permissions"]):
            raise BridgeError("Grant must be a subset of the requested permissions", code='invalid_response')
        task = service.task(req["task_id"])
        fs = grants.get("fileSystem") or {}
        paths = list(fs.get("read") or []) + list(fs.get("write") or [])
        for entry in fs.get("entries") or []:
            if entry["path"].get("type") != "path":
                raise BridgeError("Special/glob permission grants are not exposed", code='invalid_response')
            paths.append(entry["path"]["path"])
        if grants:
            project = Path(task["project"]).resolve()
            cwd = Path(task.get("native_cwd", task["project"])).resolve()
            if not within(cwd, project) or (params.get("cwd") is not None and not same_path(params["cwd"], cwd)):
                raise BridgeError("Permission request has an unverified native working directory", code='invalid_response')
            for path in paths:
                if PureWindowsPath(path).drive and not PureWindowsPath(path).is_absolute():
                    raise BridgeError("Drive-relative approval paths are not supported", code='invalid_response')
                if "\x00" in path or (os.name != "nt" and (PureWindowsPath(path).drive or "\\" in path)):
                    raise BridgeError("Filesystem grants must stay within this task's project", code='invalid_response')
                try:
                    allowed = within((cwd / path).resolve(), project)
                except (OSError, RuntimeError, ValueError) as exc:
                    raise BridgeError("Permission path cannot be resolved", code='invalid_response') from exc
                if not allowed:
                    raise BridgeError("Filesystem grants must stay within this task's project", code='invalid_response')
        return {"permissions": grants, "scope": "turn"}
    raise BridgeError("Unsupported response kind", code='invalid_response')


def validate_file_paths(service, req, params):
    task = service.task(req["task_id"])
    project = Path(task["project"]).resolve()
    cwd = Path(task.get("native_cwd", task["project"])).resolve()
    if not within(cwd, project) or (params.get("cwd") is not None and (
            not isinstance(params["cwd"], str) or not same_path(params["cwd"], cwd))):
        raise BridgeError("File approval has an unverified native working directory", code='scope_unverified')
    changes = params.get("proposedChanges")
    if not isinstance(changes, list) or not changes:
        raise BridgeError("File approval lacks a known in-project patch", code='scope_unverified')
    paths = []
    for change in changes:
        if not isinstance(change, dict) or set(change) - {"path", "kind", "diff"}:
            raise BridgeError("File approval has an unknown change shape", code='scope_unverified')
        kind = change.get("kind")
        if (not isinstance(kind, dict) or kind.get("type") not in ("add", "delete", "update")
                or set(kind) - {"type", "move_path"} or not isinstance(change.get("diff"), str)):
            raise BridgeError("File approval has an unknown change kind or shape", code='scope_unverified')
        paths.append(change.get("path"))
        if kind.get("move_path") is not None:
            if kind["type"] != "update":
                raise BridgeError("File approval has an unknown rename shape", code='scope_unverified')
            paths.append(kind["move_path"])
    if params.get("grantRoot") is not None:
        paths.append(params["grantRoot"])
    for value in paths:
        if not isinstance(value, str) or not value or "\x00" in value:
            raise BridgeError("File approval has an unknown affected path", code='scope_unverified')
        if PureWindowsPath(value).drive and not PureWindowsPath(value).is_absolute():
            raise BridgeError("Drive-relative approval paths are not supported", code='scope_unverified')
        if os.name != "nt" and (PureWindowsPath(value).drive or "\\" in value):
            raise BridgeError("File approval path is outside the native project path syntax", code='scope_unverified')
        try:
            allowed = within((cwd / value).resolve(), project)
        except (OSError, RuntimeError, ValueError) as exc:
            raise BridgeError("File approval affected path cannot be resolved", code='scope_unverified') from exc
        if not allowed:
            raise BridgeError("File approval would grant access outside this project", code='scope_unverified')


def normalize_permissions(grants):
    if grants is None or grants is False or grants == []:
        return {}
    if not isinstance(grants, dict) or set(grants) - {"network", "fileSystem"}:
        raise BridgeError("Unsupported permission keys or shape", code='invalid_response')
    result = {}
    has_grant = False
    network = grants.get("network")
    if network is not None and network is not False and network != [] and network != {}:
        if not isinstance(network, dict) or set(network) - {"enabled"}:
            raise BridgeError("Unsupported network permission shape", code='invalid_response')
        enabled = network.get("enabled")
        if enabled is True:
            result["network"] = {"enabled": True}
            has_grant = True
        elif enabled is not None and enabled is not False:
            raise BridgeError("Network enabled must be a boolean or null", code='invalid_response')
    fs = grants.get("fileSystem")
    if fs is not None and fs is not False and fs != [] and fs != {}:
        if not isinstance(fs, dict) or set(fs) - {"read", "write", "entries"}:
            raise BridgeError("Unsupported filesystem permission shape", code='invalid_response')
        positive = {}
        for key, value in fs.items():
            if value is None or value is False or value == [] or value == {}:
                continue
            if not isinstance(value, list):
                raise BridgeError("Filesystem permissions require arrays", code='invalid_response')
            if key in ("read", "write"):
                if any(not isinstance(p, str) or not p for p in value):
                    raise BridgeError("Filesystem permissions require nonempty paths", code='invalid_response')
                positive[key] = value
                has_grant = True
            else:
                entries = []
                for entry in value:
                    if (not isinstance(entry, dict) or set(entry) != {"path", "access"}
                            or entry.get("access") not in ("read", "write", "deny")
                            or not isinstance(entry.get("path"), dict)
                            or set(entry["path"]) != {"type", "path"}
                            or entry["path"].get("type") != "path"
                            or not isinstance(entry["path"].get("path"), str) or not entry["path"]["path"]):
                        raise BridgeError("Unsupported filesystem entry shape", code='invalid_response')
                    entries.append(entry)
                    has_grant |= entry["access"] != "deny"
                if entries:
                    positive[key] = entries
        if positive:
            result["fileSystem"] = positive
    return result if has_grant else {}


def is_denial(kind, result):
    """True for a validated response that grants nothing."""
    if kind in ("command_approval", "file_approval"):
        return result.get("decision") in ("decline", "cancel")
    if kind == "permissions":
        return not normalize_permissions(result.get("permissions", {}))
    if kind == "elicitation":
        return result.get("action") in ("decline", "cancel")
    return False


def subset(granted, requested):
    if isinstance(granted, dict):
        return isinstance(requested, dict) and all(k in requested and subset(v, requested[k]) for k, v in granted.items())
    if isinstance(granted, list):
        return isinstance(requested, list) and all(v in requested for v in granted)
    return granted == requested or (granted is False and requested is True)
