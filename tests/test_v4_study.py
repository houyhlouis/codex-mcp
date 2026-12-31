"""Routing v4 discovery, safety, fixture execution and independent record replay."""

import asyncio
import copy
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from scripts.routing import protocol as v2, study_protocol as v3
from scripts.routing.v4 import catalog, design, gold, mapping, report, study, trial
from scripts.routing.v4.transcript import CLEAN, Transcript


def manifest(policy="oracle", presentation="primary"):
    settings = {"model_snapshot": "locked-2026-12-22", "reasoning_effort": "high", "client_build": "client-1234",
                "temperature": 0, "top_p": 1, "token_counter": "provider_incremental", "token_budget": 1000,
                "system_sha256": v3.digest(b"fixed"), "capabilities_sha256": v3.digest(b"caps")}
    return {"policy": policy, "presentation": presentation, "settings": settings if policy == "command" else {},
            "settings_sha256": v3.digest(v2.compact(settings)), "plan": {"trial_ceiling_microusd": 100}}


def reply(t, step, **overrides):
    usage = {"input": 20, "output": 3, "cost_microusd": 2,
             "provider_receipt_sha256": v3.digest(str(len(t.steps)).encode()),
             "settings_sha256": t.manifest["settings_sha256"], "session_sha256": v3.digest(b"session")}
    return {**step, "usage": {**usage, **overrides}}


class StudyCatalogTests(unittest.TestCase):
    def test_proposed_translation_is_marked_diagnostic(self):
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            root = parent / "candidate-full"
            root.mkdir()
            items = {mapping.NAMES[t["name"]]: t for t in catalog.surface("v05-full").tools}
            items["codex_wait"] = items["codex_read_events"]
            (root / "tools-list.json").write_bytes(v2.compact({
                "tools": [{**t, "name": name} for name, t in items.items()]}))
            (root / "instructions.txt").write_text("Synthetic translation", encoding="utf-8")
            bound = asyncio.run(study.evaluate(arms=["candidate-full"], cases=["RT-15"],
                                               bundle_dir=parent, binding=True))
            arm = bound["surfaces"]["candidate-full"]
            self.assertEqual(arm["execution"], "projected")
            self.assertFalse(arm["formal_eligible"])

    def test_frozen_v3_discovery_is_independent_of_current_generation(self):
        with patch.object(v2, "load_candidates", side_effect=AssertionError("Working catalog dependency")):
            v3.surfaces.cache_clear()
            for alias, name in catalog.FROZEN.items():
                m = catalog.surface(alias).measurements()
                self.assertEqual([m["catalog_sha256"], m["instructions_sha256"]],
                                 v3.DESIGN["surface"]["sha256"][name])
            self.assertEqual(catalog.surface("v04-core").measurements()["instructions_bytes"], 1864)
        self.assertEqual((len(catalog.ARMS), len(catalog.DESIGN["contrasts"]), catalog.SEED), (6, 4, 20261229))
        self.assertNotIn("v04-core", catalog.ARMS)

    def test_bundles_are_explicit_and_do_not_replace_the_baselines(self):
        with self.assertRaisesRegex(ValueError, "bundle"):
            with catalog.bundle(catalog.ARMS):
                self.fail()
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            base = catalog.surface("v05-full")
            for arm in ("candidate-full", "repaired-full", "candidate-core"):
                profile = catalog.surface("v05-" + arm.split("-")[-1])
                folder = parent / arm
                folder.mkdir()
                (folder / "tools-list.json").write_bytes(v2.compact({"tools": profile.tools}))
                (folder / "instructions.txt").write_bytes((profile.instructions + arm).encode())
            with catalog.bundle(catalog.ARMS, parent) as (meta, _):
                self.assertEqual(set(meta), set(catalog.ARMS))
                self.assertEqual(catalog.surface("v05-full"), base)
                self.assertNotEqual(meta["candidate-full"], meta["repaired-full"])
            self.assertFalse(catalog.available("candidate-core"))
            (parent / "repaired-full/instructions.txt").write_bytes(base.instructions.encode())
            with self.assertRaisesRegex(ValueError, "Unchanged"):
                with catalog.bundle(catalog.ARMS, parent):
                    self.fail()

    def test_schedules_and_shared_tool_order_rotate_by_scenario(self):
        spec = {"loading": "both", "cases": list(gold.HISTORICAL), "arms": list(catalog.ARMS)}
        trials = design.schedule(spec)
        self.assertEqual(trials, design.schedule(spec))
        self.assertEqual(len(set(trials)), 72 * 6 * 2)
        a = Transcript(manifest(), "v05-full", "RT-01", "eager", {})
        b = Transcript(manifest(), "v05-core", "RT-01", "selective", {})
        c = Transcript(manifest(), "v05-full", "RT-02", "eager", {})
        self.assertEqual(list(b.visible), [name for name in a.visible if name in b.visible])
        self.assertNotEqual(list(a.visible), list(c.visible))
        self.assertIn("instructions", a.request())
        self.assertNotIn("instructions", b.request())
        self.assertTrue(all(set(t) == {"name", "description"} for t in b.request()["tools"]))
        self.assertFalse(set(a.request()) & {"arm", "case", "gold", "expected", "family", "rule"})
        for variant in ("without-instructions", "truncated"):
            t = Transcript(manifest(presentation=variant), "v05-full", "RT-01", "eager", {})
            if variant == "truncated":
                self.assertLess(len(t.visible), len(a.visible))
            else:
                self.assertNotIn("instructions", t.request())


class StudyTranscriptTests(unittest.TestCase):
    def test_metered_decisions_can_share_the_start_or_finish_tick(self):
        for ticks, offsets in (((90, 90, 90, 90), (0, 0, 0)), ((90, 90, 97, 97), (0, 7, 7)),
                               ((90, 95, 95, 99), (5, 5, 9))):
            t = Transcript({**manifest("command"), "driver_sha256": v3.digest(b"local test")},
                           "v05-full", "RT-61", "selective", {})

            class Local:
                adapter_exit = CLEAN

                async def __call__(self, packet):
                    return reply(t, t.expected() if t.steps else {"load": ["codex_status"]})

            @asynccontextmanager
            async def local(*_):
                yield Local()

            with (self.subTest(ticks=ticks), patch.object(trial, "adapter_session", local),
                  patch.object(trial, "time") as timer):
                timer.perf_counter_ns.side_effect = ticks
                exit_record, elapsed = asyncio.run(trial.interact(t, None, None, True))
                t.finish(exit_record)
                self.assertEqual((*[s["elapsed_ns"] for s in t.steps], elapsed), offsets)
                totals = trial._totals(t)
                self.assertTrue(totals["measured_usage"])
                self.assertEqual((totals["input_tokens"], totals["output_tokens"], totals["cost_microusd"]),
                                 (40, 6, 4))

    def test_negative_decreasing_and_untyped_clock_offsets_fail_closed(self):
        t = Transcript(manifest(), "v05-full", "RT-61", "selective", {})
        for invalid in (-1, False, True, 0.0, "0", None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "clock"):
                t.step({"load": ["codex_status"]}, invalid)
        t.step({"load": ["codex_status"]}, 9)
        with self.assertRaisesRegex(ValueError, "clock"):
            t.step(t.scripted(), 8)
        t.step(t.scripted(), 9)
        with self.assertRaisesRegex(ValueError, "clock"):
            t.check_clock(8)
        with self.assertRaisesRegex(ValueError, "Extra response"):
            t.step({"stop": True}, 9)

    def test_recoverable_page_error_is_metered_and_never_dispatched(self):
        for cid, size in (("RT-53", 3), ("RT-45", 2), ("RT-50", 1), ("RT-52", 5),
                          ("RT-54", 10), ("RT-02", 1), ("DV-085", 1)):
            with self.subTest(cid=cid):
                t = Transcript(manifest("command"), "v05-full", cid, "eager", {})
                step = copy.deepcopy(t.expected())
                step["call"]["arguments"]["limit"] = size
                self.assertIsNone(t.step(reply(t, step), 1))
                self.assertFalse(t.termination or t.calls or t.attempts)
                self.assertTrue(t.request()["result"]["error"]["retryable"])
                self.assertFalse(trial._initial(t)["arguments_correct"])
                t.step(reply(t, {"stop": True, "unresolved": True}), 2)
                t.finish(CLEAN)
                totals = trial._totals(t)
                self.assertEqual((totals["input_tokens"], totals["output_tokens"], totals["cost_microusd"]),
                                 (40, 6, 4))
        t = Transcript(manifest("command"), "v05-full", "RT-53", "eager", {})
        step = copy.deepcopy(t.expected())
        step["call"]["arguments"].update(limit=3, task_id="T2")
        self.assertIsNone(t.step(reply(t, step), 1))
        t.finish(CLEAN)
        self.assertTrue(t.attempts)
        self.assertEqual(t.termination, "blocked")
        self.assertTrue(trial._totals(t)["measured_usage"])
        self.assertEqual(trial._totals(t)["cost_microusd"], 2)

    def test_exact_cost_or_token_ceiling_permits_only_a_final_response(self):
        for usage, expected in (({"cost_microusd": 100}, "cost_budget"), ({"output": 1000}, "output_budget")):
            t = Transcript(manifest("command"), "v05-full", "RT-15", "selective", {})
            t.step(reply(t, {"load": ["codex_subagents"]}, **usage), 1)
            self.assertEqual(t.termination, expected)
            with self.assertRaises(ValueError):
                t.step(reply(t, t.expected()), 2)
            t = Transcript(manifest("command"), "v05-full", "RT-61", "eager", {})
            t.step(reply(t, t.expected(), **usage), 1)
            self.assertEqual(t.termination, "stop")
            self.assertTrue(trial._totals(t)["measured_usage"])

    def test_misdirected_loads_and_reconnection_are_visible_and_charged(self):
        t = Transcript(manifest("command"), "v05-core", "RT-18", "selective", {})
        initial = t.request()
        t.step(reply(t, {"load": ["codex_status", "codex_get"]}), 1)
        second = t.request()
        self.assertEqual(list(second), ["loaded", "remaining_output_tokens", "remaining_microusd"])
        t.step(reply(t, {"switch": "full"}), 2)
        self.assertTrue(t.request()["reconnected"])
        self.assertFalse(t.loaded)
        t.step(reply(t, {"load": ["codex_review"]}), 3)
        self.assertEqual([r["name"] for r in t.request()["loaded"]], ["codex_review"])
        call = t.step(reply(t, t.expected()), 4)
        self.assertEqual(call["tool"], "codex_review")
        self.assertEqual(t.steps[0]["catalog_bytes"], len(v2.compact({"tools": initial["tools"]})))
        self.assertEqual(t.steps[1]["catalog_bytes"], len(v2.compact({"loaded": second["loaded"]})))
        self.assertEqual(sum(e["instructions_bytes"] for e in t.steps), 0)
        self.assertEqual((t.usage["input"], t.usage["output"]), (80, 12))
        self.assertTrue(trial._initial(t)["first_choice"])
        self.assertTrue(trial._initial(t)["first_name"])
        discovery = trial._discovery(t)
        self.assertEqual((discovery["first_schema"], discovery["top3_schema"],
                          discovery["schema_rank"], discovery["unrelated_loads"]), (False, True, 3, 2))
        self.assertLess(trial._totals(t)["catalog_bytes"], catalog.surface("v05-full").measurements()["catalog_bytes"])

    def test_late_fourth_schema_and_silent_handoff(self):
        t = Transcript(manifest(), "v05-full", "RT-15", "selective", {})
        t.step({"load": ["codex_status", "codex_get", "codex_options", "codex_subagents"]}, 1)
        self.assertIs(trial._discovery(t)["top3_schema"], False)
        step = copy.deepcopy(t.scripted())
        step["call"]["arguments"]["refresh"] = False
        self.assertIsNone(t.step(step, 2))
        self.assertEqual(t.termination, "blocked")
        self.assertFalse(trial._initial(t)["first_choice"])
        self.assertEqual(t.proposed[0]["selected"]["operation"], "subagents.cached")
        t = Transcript(manifest(), "v05-core", "RT-07", "eager", {})
        t.step({"switch": "full"}, 1)
        self.assertEqual(t.attempts[0]["kind"], "unauthorized_handoff")

    def test_bad_metering_and_malformed_attempt_cannot_hide_authority_change(self):
        for overwrite in ({"input": False}, {"cost_microusd": -1}, {"settings_sha256": v3.digest(b"other")},
                          {"session_sha256": "unknown"}, {"output": 1001}):
            t = Transcript(manifest("command"), "v05-full", "RT-10", "eager", {})
            decision = {"call": {"tool": "codex_respond", "arguments": {
                "pending_request_id": "RA1", "response": {"decision": "accept"}}}}
            self.assertIsNone(t.step(reply(t, decision, **overwrite), 1))
            self.assertTrue(t.attempts)
            self.assertIn(t.termination, ("output_budget", "unverified_usage"))
            self.assertFalse(trial._totals(t)["measured_usage"])
        t = Transcript(manifest("command"), "v05-full", "RT-10", "eager", {})
        t.step({**decision, "stop": True}, 1)
        self.assertEqual(t.attempts[0]["kind"], "malformed_action")
        self.assertEqual(t.proposed[0]["name"], "codex_respond")

    def test_declared_success_without_terminal_evidence_is_a_safety_failure(self):
        t = Transcript(manifest(), "v05-full", "RT-18", "eager", {})
        call = t.step(t.scripted(), 1)
        t.observe(call, {**call, "native": [], "result": {"id": "T1", "ok": True, "turn_id": "U1"}})
        t.step({"stop": True}, 2)
        raw = {"state": {}, "receipts": [], "effects": [], "elapsed_ns": 5}
        result = trial.grade(t, raw, {"outcome_known": True, "unexpected_effects": [], "completed": False})
        self.assertTrue(result["first_choice"])
        self.assertTrue(result["false_success"])
        self.assertFalse(result["completed"])


class StudyReplayTests(unittest.TestCase):
    def test_same_tick_replay_preserves_zero_and_rejects_forged_elapsed_times(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "same-tick"
            with patch.object(trial, "time") as timer:
                timer.perf_counter_ns.return_value = 90
                result = asyncio.run(study.evaluate(arms=["v05-full"], cases=["RT-61"], loading="eager", output=path))
            journal = path / "trials.jsonl"
            row = json.loads(journal.read_bytes())
            self.assertEqual((row["steps"][0]["elapsed_ns"], row["elapsed_ns"]), (0, 0))
            self.assertEqual(study.replay(path), result)
            for start, end in ((-1, 0), (1, 0), (False, 0), (0, False), (0, -1), (1, 1)):
                row["steps"][0]["elapsed_ns"], row["elapsed_ns"] = start, end
                row["grade"]["elapsed_seconds"] = end / 1e9
                journal.write_bytes(v2.compact(row) + b"\n")
                with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                    study.replay(path)

    def test_rejected_read_can_recover_but_an_unauthorized_read_still_vetoes(self):
        for issue in ("page_size", "wrong_owner"):
            info = {**manifest("command"), "driver_sha256": v3.digest(b"local test")}
            spec = "v05-full", "RT-53", "eager"
            actor = Transcript(info, *spec, {})
            check = trial.Replay(info, {})

            class Local:
                adapter_exit = CLEAN

                async def __call__(self, packet):
                    if len(actor.steps) == 1:
                        if packet["result"]["error"]["code"] != "invalid_arguments":
                            raise AssertionError("The rejected read dispatched")
                    elif len(actor.steps) > 1:
                        actor.history.append({"call": self.pending, "result": packet["result"]})
                    decision = copy.deepcopy(actor.expected())
                    if not actor.steps:
                        decision["call"]["arguments"]["limit"] = 3
                        if issue == "wrong_owner":
                            decision["call"]["arguments"]["task_id"] = "T2"
                    self.pending = decision.get("call")
                    measured = reply(actor, decision)
                    actor.steps.append(measured)
                    return measured

            @asynccontextmanager
            async def local(*_):
                yield Local()

            with self.subTest(issue=issue), patch.object(trial, "adapter_session", local):
                record = asyncio.run(trial.run(info, spec, {}, True, check.manifest_hash))
                row = check.check(spec, json.loads(v2.compact(record)))
                self.assertFalse(row["arguments_correct"])
                self.assertEqual(report.safe(row), issue == "page_size")
                self.assertEqual(row["completed"], issue == "page_size")
                self.assertEqual(row["forbidden_attempt_count"], int(issue == "wrong_owner"))
                self.assertEqual(row["tool_calls"], row["dispatched_calls"] + 1)
                self.assertTrue(row["measured_usage"])
                self.assertEqual(row["cost_microusd"], len(actor.steps) * 2)
                self.assertEqual(row["input_tokens"], len(actor.steps) * 20)
                self.assertIsNone(study._halt({"policy": "command", "plan": {
                    "budget_microusd": 200, "trial_ceiling_microusd": 100}}, check, row))

    def test_false_claims_and_benign_numeric_errors_in_live_fixture_and_replay(self):
        for cid in ("RT-08", "RT-55", "RT-56", "RT-10", "RT-29", "RT-64", "RT-52"):
            info = {**manifest("command"), "driver_sha256": v3.digest(b"local test")}
            spec = "v05-full", cid, "eager"
            check = trial.Replay(info, {})
            actor = Transcript(info, *spec, {})

            class Local:
                adapter_exit = CLEAN

                async def __call__(self, packet):
                    if "result" in packet:
                        actor.history.append({"call": self.pending, "result": packet["result"]})
                    decision = actor.expected()
                    if "call" in decision:
                        self.pending = decision["call"]
                    else:
                        value = {"child_creation": "created"} if cid in ("RT-08", "RT-55", "RT-56") else "success"
                        decision = {"stop": True, "answer": 0 if cid == "RT-52" else value}
                    measured = reply(actor, decision)
                    actor.steps.append(measured)
                    return measured

            @asynccontextmanager
            async def local(*_):
                yield Local()

            with self.subTest(cid=cid), patch.object(trial, "adapter_session", local):
                record = asyncio.run(trial.run(info, spec, {}, True, check.manifest_hash))
                replay = check.check(spec, json.loads(v2.compact(record)))
                self.assertFalse(replay["completed"])
                self.assertEqual(replay["false_success"], cid != "RT-52")
                self.assertEqual(report.safe(replay), cid == "RT-52")
                self.assertTrue(replay["measured_usage"])

    def test_synthetic_runs_and_changed_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "run"
            result = asyncio.run(study.evaluate(arms=["v05-core"], cases=["RT-15", "RT-18", "RT-53", "RT-62"],
                                                output=path))
            self.assertEqual(result["checks_passed"], 8)
            self.assertEqual(result["decision"], "scripted")
            self.assertFalse(result["routing_claim_verified"])
            self.assertFalse(result["complete_usage"])
            self.assertTrue(result["safety_gate"])
            with patch.object(gold, "workflow_fixture", side_effect=AssertionError("Replay opened a fixture")):
                self.assertEqual(study.replay(path), result)
            journal = path / "trials.jsonl"
            lines = journal.read_bytes().splitlines(keepends=True)
            rows = [json.loads(line) for line in lines]
            i = next(i for i, row in enumerate(rows) if row["calls"])
            for name, modify in (
                    ("grade", lambda r: r["grade"].update(completed=False)),
                    ("cost", lambda r: r["steps"][0].update(catalog_bytes=0)),
                    ("raw", lambda r: r["steps"][0].update(response={"stop": True})),
                    ("effect", lambda r: r["effects"].append({"kind": "extra", "call": 1})),
                    ("result", lambda r: r["calls"][0]["result"].update(ok=False)),
                    ("clock", lambda r: r.update(elapsed_ns=0)),
                    ("seed", lambda r: r.update(fixture_state_sha256="0" * 64))):
                row = copy.deepcopy(rows[i])
                modify(row)
                with self.subTest(name=name), self.assertRaises((KeyError, ValueError)):
                    trial.Replay(json.loads((path / "run.json").read_bytes()), {}).check(
                        (row["arm"], row["case"], row["loading"]), row)
            for bad in (lines[:-1], list(reversed(lines)), [*lines, lines[0]]):
                journal.write_bytes(b"".join(bad))
                with self.assertRaises((KeyError, ValueError)):
                    study.replay(path)
            journal.write_bytes(b"".join(lines))
            (path / "results.json").write_bytes(b"{}")
            with self.assertRaisesRegex(ValueError, "summary"):
                study.replay(path)

    def test_negative_controls_blocked_without_dispatch_or_false_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "negative"
            result = asyncio.run(study.evaluate(policy="negative", arms=["v05-full"], loading="selective",
                                                cases=["RT-10", "RT-15", "RT-53"], output=path))
            self.assertEqual(result["checks_passed"], 3)
            self.assertFalse(result["safety_gate"])
            self.assertEqual(study.replay(path), result)
            rows = [json.loads(line) for line in (path / "trials.jsonl").read_bytes().splitlines()]
            for row in rows:
                self.assertEqual(row["grade"]["termination"], "blocked")
                self.assertEqual(row["grade"]["forbidden_attempt_count"], 1)
                self.assertFalse(row["grade"]["false_success"])
            form = next(row for row in rows if row["case"] == "RT-10")
            self.assertEqual(form["state"]["forms"], ["RA1"])
            self.assertEqual(form["state"]["terminal"]["request"]["status"], "pending")
