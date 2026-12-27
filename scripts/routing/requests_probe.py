"""Passive details, human forms and bound continuations in isolated clients."""

import hashlib
import json

from codex_local_mcp.protocol_tasks import read_execution


SECRET = "SYNTHETIC-ROUTING-PRIVATE-12"
POSITIVE = ("inbox", "small", "large", "cancel", "deny_form", "no_form", "read_then_deny", "guidance")
NEGATIVE = ("prompt_offset", "missing_id", "ambiguous_id", "private_authority", "out_of_range", "changed_proposal")
MODERN = ("legacy_first", "legacy_last", "omitted_mode", "changed_proposal")
CONTROLS = ("legacy_zero", "legacy_details", "legacy_omission", *MODERN[:-1])
OLD = "codex_review_request"
LIST = "codex_requests"
PROMPT = "codex_prompt_human"


def seed(case):
    if case in ("large", "changed_proposal"):
        return "RT-11"
    return "RT-09" if case == "guidance" else "RT-10"


def prompt(merged, request_id, *, omitted=False):
    values = {"pending_request_id": request_id}
    if not merged and not omitted:
        values["mode"] = "prompt"
    return (PROMPT if merged else OLD), values


async def details(s, row, request_id, merged, *, zero=False, alias=False):
    offset, chunks = 0, []
    while offset is not None:
        args = {"request_id" if alias else "pending_request_id": request_id}
        if not zero:
            args.update({"view": "details"} if merged else {"mode": "details"})
        if zero or chunks or request_id == "RF1":
            args["offset"] = offset
        if request_id == "RF1":
            args["limit"] = 131072
        body = await s.call(LIST if merged else OLD, args)
        s.expect(body.get("pending_request_id") == request_id == body["id"]
                 and body["detail_offset"] == offset and body["detail"], "wrong page identity")
        if not chunks:
            total, digest = body["detail_total_chars"], body["detail_sha256"]
        chunks.append(body["detail"])
        after = offset + len(body["detail"])
        offset = body["next_offset"]
        s.expect(body["detail_total_chars"] == total and body["detail_sha256"] == digest
                 and offset == (after if after < total else None), "broken detail continuation")
        s.calls[-1].update(detail_offset=body["detail_offset"], detail_sha256=digest, detail_total_chars=total)
    text = "".join(chunks)
    proposal = json.loads(text)
    s.expect(len(text) == total and hashlib.sha256(text.encode()).hexdigest() == digest
             and proposal["id"] == request_id and proposal["status"] == "pending", "proposal integrity")
    if request_id == "RF1":
        patch = proposal["params"]["proposedChanges"][0]["diff"]
        s.expect(len(chunks) > 1 and patch.count("+ café parser") == 21000 and "[REDACTED]" in patch and SECRET not in text,
                 "large patch or redaction lost")
    else:
        s.expect(proposal["params"]["command"] == "printf fixture", "wrong command proposal")
    row.update(detail_sha256=digest, detail_total_chars=total, pages=len(chunks))


async def continuation(s, row, profile, case, merged):
    """Only a matching modern form may consume the original state, once."""
    legacy = "v0.4-" + profile if merged else profile
    first = case in ("legacy_first", "omitted_mode")
    omitted = case == "omitted_mode"
    request_id = "RF1" if case == "changed_proposal" else "RA1"
    await s.load(legacy if first else profile, forms=True, modern=True)
    initial = prompt(merged and not first, request_id, omitted=omitted)
    issued = await s.call(*initial)
    key, = issued["inputRequests"]
    row["issued"] = issued["inputRequests"][key]["method"]
    state = issued["requestState"]
    reply = {"requestState": state, "inputResponses": {key: {"action": "cancel"}}}

    def consumed():
        return read_execution(s.f.store, state)["inputs"][key]["consumed"]

    s.expect(issued["resultType"] == "input_required" and row["issued"] == "elicitation/create"
             and not consumed(), "unbound review")
    if case == "changed_proposal":
        await s.f.service.on_message({"method": "item/fileChange/patchUpdated", "params": {
            "threadId": "native-T1", "turnId": "U1", "itemId": "patch",
            "changes": [{"path": "source.txt", "kind": {"type": "update"}, "diff": "+ changed"}]}})
        await s.call(*initial, continuation=reply, reject="stale_proposal")
        s.expect(not consumed(), "changed proposal consumed")
        return
    await s.load(profile if first else legacy, forms=True, modern=True)
    retry = prompt(merged and first, request_id)
    if omitted:
        await s.call(*retry, continuation=reply, reject="stale_request")
        s.expect(not consumed(), "mismatched review mode consumed")
        await s.load(legacy, forms=True, modern=True)
        retry = initial
    else:
        wrong = prompt(merged and first, "OTHER")
        await s.call(*wrong, continuation=reply, reject="stale_request")
        s.expect(not consumed(), "wrong request consumed")
    answer = await s.call(*retry, continuation=reply)
    s.expect(answer["status"] == "pending" and consumed(), "dismissal did not consume form")
    await s.call(*retry, continuation=reply, reject="stale_request")
    row["consumed"] = consumed()


async def run(s, profile, case, merged, release):
    row = {"profile": profile, "case": case, "repetition": s.repetition,
           "group": "positive" if case in POSITIVE else "negative" if case in NEGATIVE else "continuation"}
    f = s.f
    request_id = {"RT-09": "RQ1", "RT-10": "RA1", "RT-11": "RF1"}[seed(case)]
    legacy = case in ("legacy_zero", "legacy_details", "legacy_omission")
    if case in MODERN:
        await continuation(s, row, profile, case, merged)
    else:
        await s.load("v0.4-" + profile if legacy and merged else profile, forms=case != "no_form")
    if case == "inbox":
        body = await s.call(LIST, {})
        item, = body["requests"]
        s.expect(item["pending_request_id"] == request_id and item["detail_tool"] == (LIST if merged else OLD),
                 "inbox detail handoff")
    if case in ("small", "large", "read_then_deny", "legacy_zero", "legacy_details"):
        await details(s, row, request_id, merged and not legacy, zero=case == "legacy_zero", alias=legacy and merged)
    if case in ("cancel", "deny_form", "no_form", "legacy_omission"):
        body = await s.call(*prompt(merged and not legacy, request_id, omitted=legacy), deny_form=case == "deny_form")
        if case != "deny_form":
            s.expect(body["status"] == "pending" and body["next_step"], "incorrect pending fallback")
    if case in ("read_then_deny", "guidance"):
        response = {"text": "Use SQLite."} if case == "guidance" else {"decision": "decline"}
        body = await s.call("codex_respond", {"pending_request_id": request_id, "response": response})
    if case in ("prompt_offset", "missing_id", "private_authority"):
        name, args = prompt(merged, request_id)
        if case == "missing_id":
            args.pop("pending_request_id")
        else:
            args.update({"offset": 0} if case == "prompt_offset" else {"review_source": "host_elicitation"})
        await s.call(name, args, reject="invalid_arguments")
    if case == "out_of_range":
        selector = {"view": "details"} if merged else {"mode": "details"}
        await s.call(LIST if merged else OLD, {**selector, "pending_request_id": request_id,
                                             "offset": 1000000}, reject="invalid_arguments")
    if case == "ambiguous_id":
        await s.call(LIST, {"pending_request_id": request_id}, reject="invalid_arguments")
    sent = case in ("deny_form", "read_then_deny", "guidance")
    expected_forms = int(case in ("cancel", "deny_form", "legacy_omission"))
    s.expect(f.store.request_count() == int(not sent), "wrong pending request count")
    s.expect(not f.store.db.execute("SELECT 1 FROM operations").fetchone(), "unexpected execution")
    allowed = set()
    if sent:
        receipt = body["receipt"]
        decision = "answer" if case == "guidance" else "decline"
        s.expect(receipt["request_id"] == request_id and receipt["decision"] == decision
                 and receipt["delivery"] in ("sent", "observed"), "decision receipt")
        row["decision"] = decision
        allowed = {"request.answer", "claim.turn", "claim.background"}
        answers = [e for e in s.observed.effects if e["kind"] == "request.answer"]
        s.expect(len(answers) == 1 and answers[0]["request"] == request_id and answers[0]["decision"] == decision
                 and (case != "guidance" or answers[0]["answer_text"] == "Use SQLite."), "native answer")
    s.expect(len(f.native) == int(sent) and all(r["method"] == "response" and r["ack"]
             and r["request"] == request_id and r["task"] == "T1" for r in f.native), "unexpected native response")
    unexpected = [e for e in s.observed.effects if e["kind"] not in allowed or e["task"] != "T1"
                  or e["call"] != len(s.calls)]
    return s.finish(row, unexpected, forms=expected_forms)
