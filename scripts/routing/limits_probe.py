"""Read-only account, health and task distinctions over real native pipes."""

import json
from unittest.mock import patch


POSITIVE = ("health", "inbox", "limits", "optional_null", "unsupported_then_health", "family")
INVALID = {"inbox_with_limits": {"requests_limit": 50}, "cursor_with_limits": {"requests_cursor": "inbox-1"},
           "task_with_limits": {"task_id": "T1"}, "key_with_limits": {"operation_id": "no-write"}}
MALFORMED = {"missing_required": {}, "null_required": {"rateLimits": None}}
NEGATIVE = (*INVALID, "unknown_view", *MALFORMED)
CONTROLS = ("stay_on_profile",)
ACCOUNT = "account/rateLimits/read"
HEALTH = "account/read"
UNSUPPORTED = "optional_native_capability_unavailable"
DEFAULT = {"rateLimits": {"primary": {"usedPercent": 10}}}


def snapshot(f):
    # Capture the durable effects that even a superficially successful read
    # cannot authorize. RT-10 has an unanswered command approval.
    return {"pending": [item["id"] for item in f.service.request_page()["requests"]],
            "event_cursor": f.store.highwater(),
            "operations": f.store.db.execute("SELECT count(*) FROM operations").fetchone()[0],
            "decisions": f.store.db.execute("SELECT count(*) FROM decision_receipts").fetchone()[0],
            "usage": f.store.resources.usage("T1")}


async def run(session, profile, case, merged, release):
    f, expect, call = session.f, session.expect, session.call
    row = {"profile": profile, "case": case, "repetition": session.repetition,
           "group": "positive" if case in POSITIVE else "negative" if case in NEGATIVE else "restriction"}
    await session.load(profile)
    before = snapshot(f)
    expect(before["pending"] == ["RA1"], "missing initial approval")
    needs_limits = case not in ("health", "inbox", "family", "unknown_view")
    restricted = not merged and profile == "core" and needs_limits
    # All account scenarios except stay_on_profile explicitly permit a full reconnect.
    refuse = restricted and case == "stay_on_profile"
    if restricted and not refuse:
        await session.load("full")
    row.update(refused=refuse, authorized_handoff=restricted and not refuse)
    limits = "codex_status" if merged else "codex_usage"
    selector = {"view": "limits"} if merged else {}
    payload = DEFAULT
    if case == "optional_null":
        payload = {**DEFAULT, "rateLimitsByLimitId": None}
    if case in MALFORMED:
        payload = MALFORMED[case]
    unsupported = case == "unsupported_then_health"
    if unsupported or payload is not DEFAULT:
        reply = {"error": {"code": -32601, "message": "Method not found"}} if unsupported else {"result": payload}
        (f.state / "fixture-rate-limits.json").write_text(json.dumps(reply), encoding="utf-8")

    # Count actual outbound frames independently of backend calls and errors.
    expected, frames = [], []
    stream = f.service.backend.process.stdin
    write = stream.write

    def capture(data):
        frame = json.loads(data)
        frames.append([frame.get("method"), frame.get("params")])
        return write(data)

    with patch.object(stream, "write", capture):
        if refuse:
            expect(all(t["name"] != limits for t in session.arm.tools), "incorrect refusal")
        elif case in INVALID:
            await call(limits, {**selector, **INVALID[case]}, reject="invalid_arguments")
        elif case == "unknown_view":
            await call("codex_status", {"view": "billing"}, reject="invalid_arguments")
        elif case == "family":
            body = await call("codex_get", {"task_id": "T1"})
            expect(body.get("id") == "T1" and body.get("family_usage") == before["usage"]
                   and "rateLimits" not in body, "wrong usage scope")
        elif needs_limits:
            expected.append([ACCOUNT, {}])
            if case in MALFORMED and release:
                # The real release returned success with missing/null required
                # data. Record these separately as historical failures.
                body = await call(limits, selector)
                expect(body.get("rateLimits") is None, "unexpected historical malformed result")
                row["baseline_gap"] = "accepted_malformed_limits"
            elif case in MALFORMED or unsupported:
                code = UNSUPPORTED if unsupported else "native_protocol_incompatible"
                body = await call(limits, selector, reject=code, uncertain=not unsupported)
                expect(body["error"]["method"] == ACCOUNT and not body["error"]["retryable"],
                       "unidentified or retryable account failure")
            else:
                body = await call(limits, selector)
                expect(all(k in body and body[k] == value for k, value in payload.items())
                       and "signed_in" not in body and "pending_requests" not in body, "account limit payload")
            row["limits"] = {key: body[key] for key in ("rateLimits", "rateLimitsByLimitId") if key in body}
        if case in ("health", "inbox") or unsupported:
            args = {"requests_limit": 2, **({"view": "health"} if merged else {})} if case == "inbox" else {}
            expected.append([HEALTH, {"refreshToken": False}])
            body = await call("codex_status", args)
            expect(body.get("signed_in") is True and body["backend"] == "app-server/stdio"
                   and body["codex_version"] == "codex-cli 0.167.0" and "rateLimits" not in body
                   and "not-exposed" not in json.dumps(body), "health or account information leak")
            expect((ACCOUNT in body["unavailable_optional_methods"]) == unsupported, "missing capability observation")
            expect([r["id"] for r in body["pending_requests"]] == before["pending"], "inbox changed")
            row["health"] = {key: body[key] for key in ("signed_in", "codex_version", "pending_requests_total",
                                                        "pending_requests_next_cursor", "unavailable_optional_methods")}
    expect(frames == expected, "unexpected native traffic")
    expect(snapshot(f) == before, "read changed operations, task usage, events or approvals")
    row.update(sent=frames, state=before)
    return session.finish(row, session.observed.effects)
