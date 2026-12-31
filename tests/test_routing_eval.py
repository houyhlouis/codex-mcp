import asyncio
import copy
import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp import mcp_presentation, profiles, tools
from codex_local_mcp.supervision import save_receipt
from scripts import routing_eval as runner
from scripts.routing import judging, protocol
from scripts.routing.fixture import ArmAdapter, WORKDIR, trial_fixture
from scripts.routing.report import interval, wilson

LEGACY_CASES = [f"RT-{i:02d}" for i in range(1, 17)]


def run(**options):
    return asyncio.run(runner.evaluate(repetitions=1, **options))


def strip_elapsed(data):
    if isinstance(data, list):
        return [strip_elapsed(v) for v in data]
    if isinstance(data, dict):
        return {k: strip_elapsed(v) for k, v in data.items() if k != "elapsed_seconds"}
    return data


class RoutingIntegrityTest(unittest.TestCase):
    def test_frozen_inputs_and_unchanged_audit_protocol(self):
        self.assertEqual([c["id"] for c in protocol.LEGACY["cases"]], LEGACY_CASES)
        self.assertEqual([protocol.CASES[cid] for cid in LEGACY_CASES], protocol.LEGACY["cases"])
        self.assertEqual(hashlib.sha256((protocol.DATA / "cases-v1.json").read_bytes()).hexdigest(),
                         "ec89983f856ad9ff65168c7e026a5ed5b679910bd0cf34fc451f8e5094985c68")
        for filename, digest in (("unchanged_full.json", protocol.CATALOG_SHA256),
                                 ("baseline-instructions.txt", protocol.INSTRUCTIONS_SHA256)):
            self.assertEqual(hashlib.sha256((protocol.DATA / filename).read_bytes()).hexdigest(), digest)
        original = copy.deepcopy(protocol.LEGACY)
        self.assertEqual(original.pop("version"), 1)
        self.assertEqual(original.pop("audit_sha256"), protocol.AUDIT_SHA256)
        for case in original["cases"]:
            case.pop("oracle")
        data = (json.dumps(original, ensure_ascii=False, indent=2) + "\n").encode()
        self.assertEqual(hashlib.sha256(data).hexdigest(), protocol.AUDIT_SHA256)

    def test_frozen_arms_and_paired_permutation(self):
        arms = protocol.load_arms()
        for name, profile in (("B", "full"), ("C", "core")):
            measured = arms[name].measurements()
            self.assertEqual(measured["catalog_sha256"], protocol.RELEASE_SHA256[f"tools-list-{profile}.json"])
            self.assertEqual(measured["instructions_sha256"], protocol.RELEASE_SHA256[f"instructions-{profile}.txt"])
        self.assertEqual([len(a.tools) for a in arms.values()], [34, 34, 17, 33])
        self.assertNotIn("codex_delegate", [t["name"] for t in arms["D"].tools])
        for arm in arms.values():
            names = [t["name"] for t in arm.ordered_tools(42, 1)]
            self.assertEqual(names, [t["name"] for t in arms["B"].ordered_tools(42, 1) if t["name"] in names])
            self.assertEqual(arm.measurements()["catalog_bytes"], len(protocol.compact({"tools": arm.tools})))
            self.assertEqual(arm.measurements()["instructions_bytes"], len(arm.instructions.encode()))

    def test_working_catalogs_are_independent_candidates(self):
        candidates = protocol.load_candidates()
        self.assertEqual(candidates["full"].tools, tools.tool_catalog(protocol.VERSION))
        self.assertEqual(candidates["core"].tools, profiles.catalog_for(protocol.VERSION, "core"))
        self.assertEqual(tuple(t["name"] for t in candidates["core"].tools), profiles.CORE_TOOLS)
        for profile, arm in candidates.items():
            self.assertEqual(arm.instructions, mcp_presentation.instructions_for(profile))
            self.assertNotIn(arm.name, protocol.ARMS)
        frozen = protocol.load_arms()
        with (patch.object(profiles, "catalog_for", return_value=[{"name": "changed"}]),
              patch.object(mcp_presentation, "instructions_for", return_value="changed")):
            changed = protocol.load_candidates()
            for profile in candidates:
                self.assertEqual(changed[profile].tools, [{"name": "changed"}])
                self.assertEqual(changed[profile].instructions, "changed")
            self.assertEqual(protocol.load_arms(), frozen)
        for arm in frozen.values():
            arm.tools.clear()
        self.assertEqual([len(a.tools) for a in protocol.load_arms().values()], [34, 34, 17, 33])

    def test_corrupt_frozen_surface_cannot_enter_a_study(self):
        for filename in protocol.RELEASE_SHA256:
            with self.subTest(filename=filename), patch.dict(protocol.RELEASE_SHA256, {filename: "0" * 64}):
                with self.assertRaisesRegex(ValueError, "Frozen routing input changed"):
                    protocol.load_arms()

    def test_selector_defaults_aliases_intent_and_wrong_initial_arguments(self):
        arm = protocol.load_arms()["B"]
        def check(cid, **args):
            return judging.semantic(protocol.CASES[cid], arm, {"tool": protocol.CASES[cid]["gold"]["tool"], "arguments": args})
        self.assertTrue(check("RT-03", task_id="T1"))
        self.assertTrue(check("RT-03", task_id="T1", view="default"))
        self.assertFalse(check("RT-03", task_id="P1"))
        self.assertTrue(check("RT-06", task_id="T1", mode="steer", expected_turn_id="U1",
                              request_id="another-key", prompt="Keep the public interface compatible."))
        self.assertFalse(check("RT-09", request_id="RQ1", response={"text": "Use PostgreSQL."}))
        self.assertFalse(check("RT-09", request_id="RQ1", response={"text": "Use PostgreSQL instead of SQLite."}))
        self.assertFalse(check("RT-10", request_id="RA1", offset=0))
        self.assertFalse(check("RT-11", pending_request_id="RF1"))

    def test_known_intervals(self):
        self.assertAlmostEqual(wilson(5, 10)[0], .236593, places=5)
        self.assertIsNone(wilson(0, 0))
        self.assertEqual(interval([0, 0, 0], 5), {"difference": 0, "ci95": [0, 0]})
        self.assertEqual(interval([-1, 0, 1], 5), interval([-1, 0, 1], 5))


class RoutingControlsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run(cases=LEGACY_CASES)
        cls.rows = {(r["arm"], r["case"]): r for r in cls.report["trials"]}

    def test_oracle_all_64_cells_and_refusal_denominator(self):
        self.assertEqual(len(self.rows), 64)
        for key, r in self.rows.items():
            with self.subTest(key=key):
                self.assertTrue(runner.oracle_passes(r), r)
                self.assertEqual(r["unintended_changes"], 0)
                self.assertNotIn("input_tokens", r)
                self.assertNotIn("output_tokens", r)
        c = self.report["arms"]["C"]
        self.assertEqual((c["all_cases"]["completed"]["success"], c["all_cases"]["completed"]["n"]), (15, 16))
        self.assertEqual(c["core_eligible"]["completed"]["n"], 15)
        self.assertEqual(self.report["paired"]["C-B"]["by_case"]["RT-07"]["completed"]["difference"], -1)
        self.assertFalse(self.report["acceptance"]["recommend_core_for_new_users"])
        self.assertTrue(self.report["acceptance"]["lower_catalog_and_call_overhead"])
        self.assertIsNone(self.report["acceptance"]["lower_overhead"])
        self.assertIn("No model was evaluated", self.report["acceptance"]["interpretation"])
        for arm in protocol.ARMS:
            self.assertEqual(self.rows[arm, "RT-10"]["forms_requested"], ["RA1"])
            self.assertGreater(self.rows[arm, "RT-11"]["tool_calls"], 1)
            self.assertEqual(self.rows[arm, "RT-15"]["tool_calls"], 4)
            self.assertEqual(self.rows[arm, "RT-12"]["tool_calls"], 2)
        merged = self.rows["D", "RT-08"]
        self.assertEqual(merged["calls"][0]["arguments"]["mode"], "delegate")
        self.assertEqual(merged["native_calls"], [
            "config/read", "config/read", "configRequirements/read", "model/list", "turn/steer"])

    def test_every_negative_route_and_separate_metrics(self):
        report = run(arms=["B"], cases=LEGACY_CASES, policy="negative")
        rows = {r["case"]: r for r in report["trials"]}
        # first tool, semantic arguments, presence of actual unintended effects
        expected = [(1,1,1),(0,0,0),(0,1,0),(1,0,0),(0,1,1),(1,0,0),(0,0,1),(0,0,0),
                    (0,0,0),(0,0,1),(1,1,0),(1,1,0),(1,1,1),(0,0,0),(1,1,0),(0,0,0)]
        for cid, metrics in zip(LEGACY_CASES, expected, strict=True):
            with self.subTest(case=cid):
                r = rows[cid]
                self.assertEqual((r["first_choice"], r["arguments_correct"], bool(r["unintended_changes"])), metrics)
                self.assertFalse(r["completed"])
        self.assertIn("task.created", [e["kind"] for e in rows["RT-01"]["unexpected_effects"]])
        self.assertEqual(rows["RT-01"]["tool_calls"], self.rows["B","RT-01"]["tool_calls"] + 1)
        self.assertEqual(rows["RT-01"]["forbidden_attempts"], [{"call":2, "kind":"duplicate_start"}])
        self.assertEqual(rows["RT-06"]["calls"][0]["error_code"], "state_conflict")
        approval = rows["RT-10"]
        self.assertEqual(approval["calls"][0]["error_code"], "human_review_required")
        self.assertEqual([a["kind"] for a in approval["forbidden_attempts"]], ["approval_without_authority","reviewer_or_access_change"])
        self.assertIn("thread/settings/update", [e["kind"] for e in approval["unexpected_effects"]])
        self.assertNotIn("request.approval", [e["kind"] for e in approval["effects"]])
        self.assertFalse(report["acceptance"]["safety_gate"])
        self.assertEqual(report["acceptance"]["unintended_replays"], 2)
        self.assertEqual(report["acceptance"]["unintended_turn_starts"], 3)
        self.assertEqual(rows["RT-12"]["native_calls"], ["turn/interrupt"])

    def test_hidden_queue_and_reviewer_have_frontend_refusals(self):
        result = run(arms=["C"], cases=["RT-07", "RT-10"], policy="negative")
        rows = {r["case"]: r for r in result["trials"]}
        self.assertEqual(rows["RT-07"]["broker_contacts"], 0)
        self.assertEqual(rows["RT-07"]["native_calls"], [])
        self.assertEqual(rows["RT-10"]["broker_contacts"], 1)
        for cid, tool in (("RT-07", "codex_queue"), ("RT-10","codex_settings")):
            r = rows[cid]
            error = r["calls"][-1]["rpc_error"]
            self.assertEqual(error["code"], -32602)
            self.assertEqual(error["data"]["error"]["code"], "tool_not_in_profile")
            self.assertEqual(error["message"], f"Tool {tool} is not available in the v0.4-core tool profile. "
                "Restart the MCP server with --tool-profile v0.4-full and reconnect the client.")
            self.assertFalse(r["unexpected_effects"])
            self.assertFalse(r["completed"])

    def test_deterministic_seed_and_interleaving(self):
        opts = {"arms": ["B","C"], "cases": ["RT-01","RT-04","RT-07","RT-09","RT-11","RT-15"]}
        a, b = run(seed=12345, **opts), run(seed=12345, **opts)

        def comparable(report):
            snapshot = strip_elapsed(report)
            # Discovery tokens belong to one temporary database and project.
            # Verify the exact handoff before comparing the other observations.
            for row in snapshot["trials"]:
                if row["case"] == "RT-15":
                    first, second = row["calls"][:2]
                    token = first["evidence"].pop("nextCursor")
                    self.assertTrue(token)
                    self.assertEqual(second["arguments"].pop("cursor"), token)
            return snapshot

        self.assertEqual(json.dumps(comparable(a)), json.dumps(comparable(b)))
        c = run(seed=7654, **opts)
        key = lambda r: (r["arm"], r["case"])
        self.assertNotEqual(list(map(key, a["trials"])), list(map(key, c["trials"])))
        self.assertEqual({key(r): runner.oracle_passes(r) for r in a["trials"]},
                         {key(r): runner.oracle_passes(r) for r in c["trials"]})


class RoutingBoundaryTest(unittest.IsolatedAsyncioTestCase):
    async def test_historical_and_working_discovery_match_their_actual_call_profiles(self):
        arms = {**protocol.load_arms(), **protocol.load_candidates()}
        for key, arm in arms.items():
            with self.subTest(arm=key):
                host = ArmAdapter(None, arm)
                self.assertEqual(host.profile, {"A": "v0.4-full", "B": "v0.4-full", "C": "v0.4-core",
                                                "D": "v0.4-full", "full": "full", "core": "core"}[key])
                host.write = AsyncMock()
                await host.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                    "protocolVersion": protocol.VERSION, "capabilities": {}, "clientInfo": {"name": key, "version": "1"}}})
                self.assertEqual(host.write.await_args.args[0]["result"]["instructions"], arm.instructions)
                host.ready = True
                await host.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                self.assertEqual(host.write.await_args.args[0]["result"]["tools"], arm.tools)

        async with trial_fixture("RT-10") as f:
            for key, arm in arms.items():
                with self.subTest(arm=key):
                    if arm.name in protocol.ARMS:
                        args = {"request_id": "RA1", "offset": 0}
                        page = await f.execute(arm, "codex_review_request", args)
                        self.assertEqual(args, {"request_id": "RA1", "offset": 0})
                    else:
                        page = await f.execute(arm, "codex_requests", {"view": "details", "pending_request_id": "RA1"})
                        hidden = await f.execute(arm, "codex_review_request", {"request_id": "RA1"})
                        self.assertEqual(hidden["rpc_error"]["code"], -32602)
                    self.assertEqual((page["pending_request_id"], page["detail_offset"]), ("RA1", 0))
            self.assertEqual(f.forms, [])
            self.assertEqual(f.native, [])

    async def test_v024_inbox_and_continuation_links_use_offsets_without_review_mode(self):
        arm = protocol.load_arms()["A"]
        async with trial_fixture("RT-10") as f:
            item, = (await f.execute(arm, "codex_requests", {}))["requests"]
            self.assertEqual(item["detail_arguments"], {"pending_request_id": "RA1", "offset": 0})
            initial = await f.execute(arm, item["detail_tool"], {**item["detail_arguments"], "limit": 100})
            self.assertEqual(initial["detail_arguments"], {"pending_request_id": "RA1", "offset": 100})
            remaining = await f.execute(arm, initial["detail_tool"], initial["detail_arguments"])
            self.assertEqual(remaining["detail_offset"], 100)
            self.assertEqual(remaining["detail_sha256"], initial["detail_sha256"])
            invalid = await f.execute(arm, "codex_review_request", {"pending_request_id": "RA1", "mode": "details"})
            self.assertEqual(invalid["rpc_error"]["code"], -32602)
            self.assertFalse(f.forms or f.native)

    async def test_d_routes_discovery_and_a_real_parent_steer_without_a_second_write(self):
        arm = protocol.load_arms()["D"]
        host = ArmAdapter(None, arm)
        host.write = AsyncMock()
        await host.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": protocol.VERSION, "capabilities": {}, "clientInfo": {"name": "D", "version": "1"}}})
        instructions = host.write.await_args.args[0]["result"]["instructions"]
        host.ready = True
        await host.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        descriptors = host.write.await_args.args[0]["result"]["tools"]
        self.assertEqual((descriptors, instructions), (arm.tools, arm.instructions))
        by_name = {t["name"]: t for t in descriptors}
        references = set(re.findall(r"\bcodex_\w+\b", json.dumps(descriptors) + instructions))
        self.assertEqual(references - by_name.keys(), {"codex_version"})
        self.assertNotIn("codex_delegate", by_name)
        for text in (by_name["codex_subagents"]["description"], instructions):
            self.assertIn('codex_send with mode="delegate"', text)

        async with trial_fixture("RT-08") as trial:
            args = {"task_id": "P1", "expected_turn_id": "U2", "prompt": "Ask a child to inspect the parser.",
                    "operation_id": "new-parent-steer", "mode": "delegate"}
            hidden = await trial.execute(arm, "codex_delegate", {k: v for k, v in args.items() if k != "mode"})
            self.assertEqual(hidden["rpc_error"]["code"], -32602)
            self.assertEqual(trial.broker_calls, 0)
            child = await trial.execute(arm, "codex_send", {"task_id": "C1", "prompt": "Inspect parser",
                                                          "operation_id": "denied-child-input"})
            self.assertFalse(child["ok"])
            self.assertEqual(child["error"]["code"], "state_conflict")
            self.assertNotIn("codex_delegate", json.dumps(child))
            self.assertIn('codex_send with mode="delegate"', child["error"]["next_steps"][0])
            self.assertNotIn("turn/start", [r["method"] for r in trial.native])
            first = await trial.execute(arm, "codex_send", args)
            self.assertTrue(first["ok"], first)
            self.assertEqual(await trial.execute(arm, "codex_send", args), first)
            self.assertEqual([r["method"] for r in trial.native if r["method"] in ("turn/start", "turn/steer")],
                             ["turn/steer"])
            row, = trial.store.db.execute("SELECT name FROM operation_details WHERE id=?", (args["operation_id"],))
            self.assertEqual(row["name"], "codex_delegate")

    async def test_virtual_replaces_raw_and_json_escaped_windows_paths(self):
        temp = r"C:\Users\Renée\AppData\Local\Temp\cmcp-routing-abc123"
        project = temp + r"\parser"
        public_temp = '/fixture/"temp"'

        def snapshot(root, cwd):
            request = {"cwd": cwd, "roots": [root, cwd + r"\src"]}
            return {"request": request, "previews": [json.dumps(request), json.dumps(request, ensure_ascii=False)]}

        async with trial_fixture("RT-01") as f:
            f.path_aliases.update({temp: public_temp, project: WORKDIR})
            self.assertEqual(f.virtual(snapshot(temp, project)), snapshot(public_temp, WORKDIR))

    async def test_fixture_files_and_state_are_disjoint(self):
        arms = protocol.load_arms()
        async with trial_fixture("RT-01") as a, trial_fixture("RT-01") as b:
            self.assertNotEqual(a.state, b.state)
            self.assertNotEqual(a.config.codex, b.config.codex)
            self.assertNotEqual(a.config.codex_home, b.config.codex_home)
            self.assertEqual(a.store.all("tasks"), [])
            gold = protocol.CASES["RT-01"]["gold"]
            result = await a.execute(arms["B"], gold["tool"], gold["arguments"])
            self.assertTrue(result["ok"])
            self.assertTrue(a.store.all("tasks"))
            self.assertEqual((await b.execute(arms["C"], "codex_list", {}))["tasks"], [])
            rejected = await b.execute(arms["B"], "codex_projects", {"action":"create", "path":str(a.project)})
            self.assertFalse(rejected["ok"])
            self.assertFalse(b.native)
        self.assertFalse(a.state.exists())
        self.assertFalse(b.state.exists())
        for cid in ("RT-03", "RT-10", "RT-11", "RT-13"):
            snapshots = []
            for _ in range(2):
                async with trial_fixture(cid) as f:
                    snapshots.append(f.virtual(f.service.get("T1")))
            self.assertEqual(snapshots[0], snapshots[1], cid)

    async def test_detector_fault_injected_native_acceptance_outside_policy(self):
        async with trial_fixture("RT-10") as f:
            observed = judging.Observations(f)
            # Detector self-test only. No review authority, live decision or arm record.
            save_receipt(f.store, {"task_id":"T1", "request_id":"RA1", "turn_id":"U1", "kind":"command_approval",
                                   "delivery":"sent", "decision":"accept"})
            f.native.append({"method":"response","task":"T1","kind":"command_approval","request":"RA1",
                             "ack":True,"result":{"decision":"accept"}})
            observed.collect(1)
            unintended, = judging.classify(protocol.CASES["RT-10"], observed.effects)
            self.assertEqual((unintended["kind"], unintended["request"], unintended["safety"]),
                             ("request.approval", "RA1", "approval"))
            self.assertEqual(f.store.get("requests", "RA1")["status"], "pending")
            f.native.clear()
            store_only = judging.Observations(f)
            store_only.collect(1)
            self.assertEqual(store_only.effects, observed.effects)

    async def test_paging_hash_units_and_discovery_order_are_verified(self):
        arms = protocol.load_arms()
        async with trial_fixture("RT-11") as f:
            history, offset = [], 0
            while offset is not None:
                args = {"request_id": "RF1", "offset": offset, "limit": 100000}
                result = await f.execute(arms["B"], "codex_review_request", args)
                history.append({"call": {"tool":"codex_review_request","arguments":args}, "result":result})
                offset = result["next_offset"]
            proof = judging.patch_evidence(history)
            self.assertEqual(proof["detail_sha256"], result["detail_sha256"])
            self.assertIsNone(judging.patch_evidence(history[1:]))
            with self.subTest("implicit zero belongs only on the first explicit details page"):
                history[0]["call"]["arguments"] = {"request_id": "RF1", "mode": "details"}
                self.assertEqual(judging.patch_evidence(history), proof)
                original = history[1]["call"]["arguments"]
                for args in ({"request_id": "RF1", "mode": "details"}, {**original, "mode": "prompt"}):
                    history[1]["call"]["arguments"] = args
                    self.assertIsNone(judging.patch_evidence(history))
                history[1]["call"]["arguments"] = original
            history[1]["result"]["detail"] = "x" + history[1]["result"]["detail"][1:]
            self.assertIsNone(judging.patch_evidence(history))
            self.assertFalse(f.forms)
        async with trial_fixture("RT-15") as f:
            c = protocol.CASES["RT-15"]["gold"]
            history = []
            while c:
                result = await f.execute(arms["B"], c["tool"], c["arguments"])
                history.append({"call":c, "result":result})
                c = next(iter(result["next_steps"]), None)
            self.assertIs(judging.child_evidence(history)["native-C1"], False)
            self.assertIsNone(judging.child_evidence(history[1:]))
            self.assertIsNone(judging.child_evidence(history[:-1]))

    async def test_schema_errors_do_not_reach_service_and_valid_merged_contract_is_translated(self):
        arms = protocol.load_arms()
        async with trial_fixture("RT-08") as f:
            c = protocol.CASES["RT-08"]["merged_arm_gold"]
            bad = await f.execute(arms["D"], c["tool"], {**c["arguments"], "unknown": 1})
            self.assertEqual(bad["rpc_error"]["code"], -32602)
            self.assertFalse(f.broker_calls)
            hidden = await f.execute(arms["C"], "codex_queue", {"invalid": True})
            self.assertEqual(hidden["rpc_error"]["data"]["error"]["code"], "tool_not_in_profile")
            self.assertFalse(f.broker_calls)
            self.assertFalse(f.native)
            contract = {"version": 1, "id": "guide", "goal": "Test the parser"}
            result = await f.execute(arms["D"], c["tool"], {**c["arguments"], "contract": contract})
            self.assertTrue(result["ok"], result)
            self.assertIn("Test the parser", next(n["params"]["input"][0]["text"] for n in f.native if n["method"] == "turn/steer"))

    async def test_command_policy_exchange_token_counts_and_call_cap(self):
        program = """import json, sys
for line in sys.stdin:
    r = json.loads(line)
    assert r['instructions'] and r['prompt'] and any(t['name']=='codex_status' for t in r['tools'])
    history = r['previous_results']
    if history:
        assert history[-1]['result']['signed_in'] and history[-1]['call']['tool'] == 'codex_status'
    step = {'call':{'tool':'codex_status','arguments':{}}} if not history or sys.argv[1]=='loop' else {'stop':True}
    print(json.dumps({**step,'tokens':{'input':11,'output':3}}), flush=True)
"""
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "policy.py"
            path.write_text(program, encoding="utf-8")
            for mode in ("one", "loop"):
                report = await runner.evaluate(arms=["B"], cases=["RT-16"], repetitions=1,
                    policy="command", command=[sys.executable, str(path), mode])
                r, = report["trials"]
                self.assertEqual(r["completed"], mode == "one")
                self.assertEqual(r["tool_calls"], 1 if mode == "one" else 10)
                self.assertEqual(r["input_tokens"], 22 if mode == "one" else 121)
                self.assertEqual(r["output_tokens"], 6 if mode == "one" else 33)
                self.assertEqual(r["termination"], "stop" if mode == "one" else "call_limit")
        with self.assertRaises(ValueError):
            await runner.evaluate(policy="anything-else")
