"""Turn evidence, current native changes and scoped immutable bytes."""

import base64
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

from codex_local_mcp import evidence


POSITIVE = ("snapshot", "diff", "result", "pinned", "bytes", "outcome_link")
CONTROLS = ("legacy_link", "old_pin_first", "old_pin_last")
INVALID = {
    "diff_turn": ("diff", {"turn_id": "U0"}),
    "record_limit": ("result", {"limit": 201}),
    "byte_limit": ("artifact", {"limit": 262145}),
    "missing_artifact": ("artifact", {}),
    "wrong_unit": ("result", {"artifact_id": "A2"}),
    "result_inbox": ("result", {"requests_limit": 2}),
    "artifact_claims": ("artifact", {"claims_limit": 1}),
}
REJECTIONS = {"other_result": "not_found", "other_artifact": "artifact_not_found",
              "wrong_turn": "not_found", "expired": "result_expired", "corrupt": "artifact_version_mismatch",
              "past_end": "invalid_arguments"}
NEGATIVE = (*INVALID, *REJECTIONS)
PIN = "9a72a68c-1ac6-4b7d-93ec-5597a18757cb"
DATA = ("雪abcé🙂\n" * 1011).encode()
DIFF = "--- a/parser.py\n+++ b/parser.py\n@@ -1 +1 @@\n-old\n+雪\n"
CATEGORIES = ("agent_claims", "observed_commands", "reported_changes", "artifacts", "limitations")


def seed(case):
    if case in ("snapshot", "diff"):
        return "RT-06"  # Active U1
    if case in ("pinned", "old_pin_first", "old_pin_last"):
        return "RT-14"  # U1 has superseded U0
    return "RT-02"  # Completed U0 and an unrelated task T2


async def prepare(f, case):
    """Finish fixture writes before taking the read-only baseline."""
    if case == "snapshot":
        return
    if case == "diff":
        for method, fields in (("turn/diff/updated", {"diff": DIFF}),
            ("item/completed", {"item": {"id": "change", "type": "fileChange", "status": "completed",
              "changes": [{"path": "parser.py", "kind": {"type": "update"}, "diff": DIFF}]}})):
            await f.service.on_message({"method": method, "params": {"threadId": "native-T1", "turnId": "U1", **fields}})
        return

    def event(**item):
        f.store.event("T1", "item/completed", {"threadId": "native-T1", "turnId": "U0", "item": item})

    for i in range(3):
        event(id=f"claim-{i}", type="agentMessage", text=f"Claim {i}")
    event(id="test", type="commandExecution", command="pytest -q", status="completed", exitCode=1)
    ref = evidence.artifact(f.store.db, "T1", "U0", DATA)
    # Only the synthetic capture ID is fixed. Every version computes its
    # own immutable digest and validates the real result and artifact rows.
    with patch.object(evidence, "uuid", SimpleNamespace(uuid4=lambda: PIN)):
        f.saved = f.store.evidence.result("T1", "U0")
    if f.saved["result_id"] != PIN or f.saved["artifacts"][0]["artifact_id"] != ref["artifact_id"]:
        raise ValueError("Missing initial evidence revision")
    if seed(case) == "RT-14":
        event(id="late", type="agentMessage", text="Late report")
        if f.store.evidence.result("T1", "U0")["revision"] <= f.saved["revision"]:
            raise ValueError("An updated revision must exist during pinned reads")
    if case == "expired":
        f.store.db.execute("INSERT INTO result_expirations VALUES ('T1','U0',0)")
    if case == "corrupt":
        f.store.db.execute("UPDATE artifacts SET content=? WHERE id=?", (b"x" * len(DATA), ref["artifact_id"]))


def route(view, merged, **args):
    fields = {"task_id": "T1", **args}
    if not merged and view == "diff":
        return "codex_diff", fields
    return "codex_evidence" if merged else "codex_get", {**fields, "view": view}


async def pinned(s, row, profile, case, merged):
    """Read the old revision without selecting late items or the newer turn."""
    saved = s.f.saved
    actual, offset = [], 0
    while offset is not None:
        if actual and case in CONTROLS and len(s.loads) == 1:
            await s.load("v0.4-" + profile if merged and case == "old_pin_last" else profile)
        use_new = merged and not s.arm.name.startswith("v0.4-")
        page = (await s.call(*route("result", use_new, result_id=PIN, offset=offset, limit=2)))["result"]
        s.expect(all(page[key] == saved[key] for key in ("result_id", "revision", "turn_id", "sha256", "counts")),
                 "pinned identity drift")
        batch = [(key, value) for key in CATEGORIES for value in page[key]]
        actual.extend(batch)
        offset = page["next_offset"]
        s.expect(0 < len(batch) <= 2 and offset in (None, len(actual)), "record offset")
        s.calls[-1].update(next_offset=offset, records=len(batch))
    s.expect(s.f.service.task("T1")["turn_id"] == "U1" and
             actual == [(key, value) for key in CATEGORIES for value in saved[key]], "lost or mixed records")
    row.update(result_id=PIN, revision=saved["revision"], records=len(actual), sha256=saved["sha256"])


async def read_bytes(s, row, merged):
    result = (await s.call(*route("result", merged, turn_id="U0")))["result"]
    ref, = result["artifacts"]
    data, offset = bytearray(), 0
    while offset is not None:
        # The first byte cut falls inside a UTF-8 sequence.
        args = route("artifact", merged, artifact_id=ref["artifact_id"], offset=offset, limit=4096)
        page = (await s.call(*args))["artifact"]
        s.expect(page["encoding"] == "base64" and page["offset"] == offset and page["task_id"] == "T1"
                 and page["turn_id"] == "U0" and all(page[k] == ref[k] for k in ("artifact_id", "sha256", "size_bytes")),
                 "artifact identity or byte position")
        chunk = base64.b64decode(page["data"], validate=True)
        data.extend(chunk)
        offset = page["next_offset"]
        s.expect(len(chunk) == min(4096, len(DATA) - page["offset"]) and
                 offset == (len(data) if len(data) < len(DATA) else None), "byte continuation")
        s.calls[-1].update(next_offset=offset, bytes=len(chunk))
    s.expect(data == DATA and hashlib.sha256(data).hexdigest() == ref["sha256"], "byte integrity")
    row.update(artifact_id=ref["artifact_id"], sha256=ref["sha256"], size_bytes=len(data))


async def run(s, profile, case, merged, release):
    row = {"profile": profile, "case": case, "repetition": s.repetition,
           "group": "positive" if case in POSITIVE else "negative" if case in NEGATIVE else "continuation"}
    legacy = merged and case in ("legacy_link", "old_pin_first")
    await s.load("v0.4-" + profile if legacy else profile)
    f = s.f
    before = f.store.highwater(), f.store.db.total_changes
    if case == "snapshot":
        state = await s.call("codex_get", {"task_id": "T1", "view": "compact"})
        s.expect(state["id"] == "T1" and state["turn_id"] == "U1" and state["status"] == "running"
                 and state["workspace_reserved"] and "result" not in state, "task state")
    elif case == "diff":
        result = await s.call(*route("diff", merged))
        s.expect(result["turn_id"] == result["diff_turn_id"] == "U1" and result["diff"] == DIFF
                 and result["files"] == ["parser.py"] and "not an independent Git" in result["source"], "native diff")
        row.update(diff_turn_id=result["diff_turn_id"], files=result["files"])
    elif case in ("outcome_link", "legacy_link", "result"):
        if case == "result":
            name, args = route("result", merged, turn_id="U0", limit=200)
        else:
            outcome, = (await s.call("codex_events", {"view": "outcome", "task_ids": ["T1"]}))["outcomes"]
            link = outcome["result_ref"]
            name, args = link["tool"], link["arguments"]
            s.expect(link["available"] and link["captured_result_id"] == PIN
                     and name == route("result", merged and not legacy)[0], "unavailable outcome link")
        result = (await s.call(name, args))["result"]
        s.expect(result["turn_id"] == "U0" and result["result_id"] == PIN and result["next_offset"] is None
                 and result["agent_claims"][0]["reported"]["text"] == "Claim 0"
                 and result["observed_commands"][0]["reported"]["exitCode"] == 1, "result scope or provenance")
        row.update(result_id=PIN, revision=result["revision"], sha256=result["sha256"])
    elif case in ("pinned", "old_pin_first", "old_pin_last"):
        await pinned(s, row, profile, case, merged)
    elif case == "bytes":
        await read_bytes(s, row, merged)
    else:
        ref = f.saved["artifacts"][0]["artifact_id"]
        view, args = INVALID.get(case, ("result", {}))
        if case in ("other_artifact", "corrupt", "past_end", "byte_limit", "artifact_claims"):
            view, args = "artifact", {**args, "artifact_id": ref}
        if case in ("other_result", "wrong_turn"):
            args = {"result_id": PIN}
        if case in ("other_result", "other_artifact"):
            args["task_id"] = "T2"
        elif case in ("expired", "wrong_turn"):
            args["turn_id"] = "U0" if case == "expired" else "U1"
        elif case == "past_end":
            args["offset"] = len(DATA) + 1
        rejected = REJECTIONS.get(case, "invalid_arguments")
        if release and case in ("result_inbox", "artifact_claims"):
            rejected = None
            row["baseline_gap"] = "accepted_inapplicable_status_field"
        await s.call(*route(view, merged, **args), reject=rejected)
    s.expect(before == (f.store.highwater(), f.store.db.total_changes) and not f.native, "unexpected write or native read")
    return s.finish(row, s.observed.effects)
