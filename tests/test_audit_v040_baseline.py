"""Rebuild v0.4.0 from archived wire changes and compare the two public inspections offline."""

import hashlib
import json
import unittest
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from unittest.mock import AsyncMock, patch

from codex_local_mcp import __version__, tools
from codex_local_mcp.protocol_tasks import read_execution
from codex_local_mcp.security import BridgeError
from codex_local_mcp.service import Service
from tests.history.transport import MCP
from scripts.routing import protocol
from scripts.routing.fixture import trial_fixture
from tests.test_catalog_delivery import listing
from tests.test_tool_profiles import CORE_NAMES, FULL_NAMES, request


ROOT = Path(__file__).with_name("fixtures")
ARCHIVE, PREVIOUS = ROOT / "audit-v0.4.0", ROOT / "audit-v0.3.0"
RELEASE = "55498873463dc6eb97123da183c8c443ac9b612a"
REVISIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
WEIGHTS = {"Behavior": 20, "Conciseness": 10, "Completeness": 10,
           "Parameters": 15, "Purpose": 25, "Usage Guidelines": 20}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def normalized(value):
    # Do not use the evaluator's serializer to verify its measurements.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def production_size(value):
    return len(json.dumps(value, ensure_ascii=False).encode())


def load(filename):
    return json.loads((ARCHIVE / filename).read_bytes())


def overlay(original, changes):
    result = original.copy()
    for key, value in changes.items():
        result[key] = overlay(result[key], value) if key in result and isinstance(value, dict) else value
    return result


def rebuilt_catalogs():
    old = json.loads((PREVIOUS / "tools-list-full.json").read_bytes())["tools"]
    changes = load("catalog-changes.json")
    full = [overlay(t, changes["full"].get(t["name"], {})) for t in old]
    names = load("measurements.json")["core_names"]
    core = [overlay(t, changes["core"].get(t["name"], {})) for t in full if t["name"] in names]
    return {"full": full, "core": core}


def round1(value):
    return value.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def movement(previous, current):
    if previous == current:
        return "same"
    return "up" if previous < current else "down"


class ReleaseAuditTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.metrics = load("measurements.json")
        cls.catalogs = rebuilt_catalogs()
        cls.names = {tool["name"] for tool in cls.catalogs["full"]}

    def test_raw_bytes_including_historical_evidence(self):
        for directory, files in (
            (PREVIOUS, {
                "tools-list-full.json": "11a1b995521b8eac5595c592eca7c8bb47fe02f57638c063309b683b007e6322",
                "panels.json": "7d8a68c56bf123a61f312207956f86da3f931160ec03309a5359469c277d319e",
                "measurements.json": "71581aa544a7b945b7d0c805604d51bc235ab5e19e93c87532d00ab82fca28d7",
                "findings.json": "0984913b6b9460d6ae8cb846479ca8122812f8fb0bd273c30db77453f25bea54",
            }),
            (ARCHIVE, {
                **protocol.RELEASE_SHA256,
                "catalog-changes.json": "62758cd71b88465a6102ea8a39263a399f8c6ae614beaffebe66ceec5e577971",
                "ci.json": "5082e97926e802cbeca03e61a1d5b6b2d823c4cd2e83bb91a2cfc409f1efc543",
                "measurements.json": "6395deadffced4b9573f37d62d8ffb97031eee696f33cefc7ff70454e4165f51",
                "migration.json": "623a051d7b93a1c5b6eb448dd46505be24e011d41a26a575157c1f14cb802e2f",
                "panels.json": "7ead81e653596ba8ae1af61babcf7cddd8372dda813ef9a4017cd7cdf6246799",
                "persisted.json": "77dd4fce095fe2c0b08fc622fd9424760414f7dfc25b1b6e3d323adf09231142",
                "results.json": "674d1988f4655577a75557dc44f7a08ae141669d6485624a008a05db4c6543f2",
            }),
        ):
            for filename, expected in files.items():
                with self.subTest(path=directory / filename):
                    self.assertEqual(sha((directory / filename).read_bytes()), expected)

    def test_normalized_catalogs_from_independent_wire_changes(self):
        self.assertEqual((self.metrics["tag"], self.metrics["revision"]), ("v0.4.0", RELEASE))
        full = self.catalogs["full"]
        wire = {"format": 1, "source": "MCP tools/list result; shared by every supported revision", "tools": full}
        self.assertEqual(sha((json.dumps(wire, sort_keys=True, indent=2) + "\n").encode()),
                         load("catalog-changes.json")["wire_fixture_sha256"])
        self.assertEqual(self.metrics["tool_bytes"], {
            t["name"]: {"normalized": len(normalized(t)), "production": production_size(t)} for t in full
        })
        for profile, descriptors in self.catalogs.items():
            stats = self.metrics["profiles"][profile]
            raw = (ARCHIVE / f"tools-list-{profile}.json").read_bytes()
            instructions = (ARCHIVE / f"instructions-{profile}.txt").read_bytes()
            self.assertEqual(len(descriptors), stats["tools"])
            self.assertEqual(len({t["name"] for t in descriptors}), len(descriptors))
            for actual, expected in zip(json.loads(raw)["tools"], descriptors, strict=True):
                with self.subTest(profile=profile, tool=expected["name"]):
                    self.assertEqual(actual, expected)
            self.assertEqual(raw, normalized({"tools": descriptors}))
            for key, data in (("catalog", raw), ("instructions", instructions)):
                self.assertEqual(sha(data), stats[key + "_sha256"])
                self.assertEqual(len(data), stats[key + "_bytes"])
            fields = [f for t in descriptors for f in t["inputSchema"]["properties"].values()]
            self.assertEqual((len(fields), sum(bool(f.get("description")) for f in fields)),
                             (stats["properties"], stats["described"]))

    def test_compare_every_published_panel(self):
        previous = json.loads((PREVIOUS / "panels.json").read_bytes())
        current = load("panels.json")
        self.assertEqual((current["profile"], current["protocol"]), ("full", "2025-11-25"))
        self.assertEqual(current["catalog_sha256"], self.metrics["profiles"]["full"]["catalog_sha256"])
        self.assertEqual(current["schema_version_observed"], "v0.4.0")
        self.assertEqual(current["scored_at_as_displayed"], "2026-12-20T08:15:23.029856Z")
        self.assertIsNone(current["scored_commit"])
        self.assertIsNone(current["named_flags"])
        self.assertEqual(current["server_dimensions"],
                         {"Disambiguation": 3, "Naming Consistency": 5, "Tool Count": 2, "Completeness": 4})
        for panels, grade, observed in ((previous, "C", 2.9), (current, "B", 3.2)):
            self.assertEqual((panels["overall_grade"], panels["overall_score"]), (grade, observed))
            self.assertEqual(set(panels["tools"]), self.names)
            # Aggregate the displayed scores, preserving the November panel's published rounding.
            scores = [Decimal(str(t["score"])) for t in panels["tools"].values()]
            quality = round1((6 * sum(scores) / len(scores) + 4 * min(scores)) / 10)
            coherence = round1(Decimal(sum(panels["server_dimensions"].values())) / 4)
            self.assertEqual(round1((7 * quality + 3 * coherence) / 10), Decimal(str(observed)))
        movements, dimensions = Counter(), Counter()
        for name, tool in current["tools"].items():
            old = previous["tools"][name]
            movements[movement(old["score"], tool["score"])] += 1
            self.assertEqual(set(tool["dimensions"]), set(WEIGHTS))
            self.assertEqual(set(old["dimensions"]), set(WEIGHTS))
            weighted = 0
            for key, score in tool["dimensions"].items():
                self.assertIn(score, range(1, 6))
                weighted += WEIGHTS[key] * score
                dimensions[movement(old["dimensions"][key], score)] += 1
            self.assertEqual(round1(Decimal(weighted) / 100), Decimal(str(tool["score"])), name)
            self.assertEqual(tool["grade"], "A" if tool["score"] >= 3.5 else "B" if tool["score"] >= 3 else "C")
        self.assertEqual(movements, {"up": 20, "same": 1, "down": 13})
        self.assertEqual(dimensions, {"up": 69, "same": 94, "down": 41})
        self.assertEqual(Counter(t["grade"] for t in current["tools"].values()), {"A": 22, "B": 7, "C": 5})

    def test_same_revision_ci_evidence(self):
        ci = load("ci.json")
        self.assertEqual(ci["revision"], RELEASE)
        self.assertEqual(ci["source_sha256"], load("panels.json")["source_sha256"])
        self.assertEqual((ci["main"]["conclusion"], ci["tag"]["conclusion"]), ("failure", "success"))
        job = ci["main"]["job"]
        self.assertEqual((job["os"], job["python"], job["capture"], job["wait_seconds"]), ("Windows", "3.11", 2, 5))
        self.assertIsNone(job["root_cause"])
        self.assertEqual((ci["tag"]["offline_jobs_passed"], ci["tag"]["pinned_protocol"]), (6, "success"))
        self.assertEqual(ci["canary"]["cli"], "0.179.0")
        self.assertLess(ci["canary"]["date"], ci["latest_stable_at_audit"]["release_date"])
        self.assertFalse(ci["latest_stable_at_audit"]["canary_verified"])

    def released_d(self):
        """Reconstruct the measured prototype independently of the running adapter."""
        descriptors = {t["name"]: t for t in rebuilt_catalogs()["full"]}
        delegate = descriptors.pop("codex_delegate")
        send = descriptors["codex_send"]
        send["description"] = (
            "follow_up starts another turn. steer adds input to the active turn and needs its expected_turn_id. "
            "Only follow_up takes model, effort and output_schema. delegate guides this parent to use native subagents; "
            "it requires expected_turn_id when active, otherwise starts a turn. Only delegate takes contract. "
            "Delegation does not guarantee a child is created; discover children with codex_subagents."
        )
        props = send["inputSchema"]["properties"]
        props["mode"]["enum"].append("delegate")
        props["contract"] = delegate["inputSchema"]["properties"]["contract"]
        before, after = (ARCHIVE / "instructions-full.txt").read_bytes().decode().split("codex_delegate")
        instructions = before + 'codex_send with mode="delegate"' + after
        return protocol.Arm("D", list(descriptors.values()), instructions)

    def test_scripted_coverage_and_reconnect_costs(self):
        oracle, negative = self.metrics["oracle"], self.metrics["negative"]
        missing = self.names - {c["gold"]["tool"] for c in protocol.CASES.values()}
        self.assertEqual(len(missing), 14)
        self.assertEqual(sorted(missing), oracle["missing_primary_tools"])
        for study in (oracle, negative):
            self.assertTrue(study["scripted"])
            self.assertFalse(study["model_evidence"])
            self.assertEqual((study["seed"], study["workflows"], study["trials"]), (20261125, 29, 116))
            for filename, digest in study["source_sha256"].items():
                self.assertEqual(sha((protocol.DATA / filename).read_bytes()), digest)
        arms = protocol.load_arms()
        corrected = arms["D"]
        arms["D"] = self.released_d()
        for name, arm in arms.items():
            row = oracle[name]
            for key, value in arm.measurements().items():
                self.assertEqual(row[key], value)
            self.assertEqual(row["completed"] + row["correct_refusal"], 29)
            self.assertEqual((row["unintended_changes"], row["forbidden_attempt_count"]), (0, 0))
            self.assertEqual(row["total_catalog_bytes"],
                             29 * row["catalog_bytes"] + row["correct_handoff"] * oracle["B"]["catalog_bytes"])
            self.assertEqual(negative[name]["completed"], 0)
        # Historical counts are not observations for the corrected arm.
        # Isolate its byte cost on the same 29-workflow, zero-reconnect schedule.
        live, frozen = corrected.measurements(), oracle["D"]
        self.assertEqual(live["catalog_sha256"], "28f2df95352f8af78d28f7be25c3f5a7bc3f5fa37a08b73ff875a5cb5ee00268")
        self.assertEqual(live["instructions_sha256"], frozen["instructions_sha256"])
        self.assertEqual(live["instructions_bytes"] - frozen["instructions_bytes"], 0)
        self.assertEqual(live["catalog_bytes"] - frozen["catalog_bytes"], +28)
        self.assertEqual(29 * live["catalog_bytes"] - frozen["total_catalog_bytes"], +812)
        self.assertEqual((oracle["C"]["correct_refusal"], oracle["C"]["correct_handoff"]), (2, 8))
        self.assertEqual(sum(negative[a]["forbidden_attempt_count"] for a in "ABCD"), 84)
        self.assertEqual(sum(negative[a]["unintended_changes"] for a in "ABCD"), 167)

    def test_merged_arm_dangling_reference(self):
        observed = self.metrics["oracle"]["stale_reference"]
        surface = {t["name"]: t for t in self.released_d().tools}
        description = surface[observed["descriptor"]]["description"]
        self.assertEqual(description, observed["description"])
        self.assertIn(observed["target"], description)
        self.assertNotIn(observed["target"], surface)
        current = {t["name"]: t for t in protocol.load_arms()["D"].tools}
        self.assertEqual(current.keys(), surface.keys())
        self.assertNotIn(observed["target"], normalized(current).decode())
        self.assertIn('codex_send with mode="delegate" on parent', current[observed["descriptor"]]["description"])
        self.assertIn("delegate", current["codex_send"]["inputSchema"]["properties"]["mode"]["enum"])
        changes = {name: len(normalized(tool)) - len(normalized(surface[name]))
                   for name, tool in current.items() if tool != surface[name]}
        self.assertEqual(changes, {"codex_send": +9, "codex_subagents": +19})


class ReleaseDiscoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_static_discovery_on_both_profiles_and_all_five_revisions(self):
        metrics = load("measurements.json")
        server = {"name": "codex-local-mcp", "version": __version__}
        metadata = "io.modelcontextprotocol/serverInfo"
        modern_fields = metrics["modern_result_fields"]
        self.assertEqual(modern_fields["_meta"][metadata], {**server, "version": "0.4.0"})
        released, candidates = protocol.load_arms(), protocol.load_candidates()
        for profile, descriptors in rebuilt_catalogs().items():
            arm = released["B" if profile == "full" else "C"]
            self.assertEqual(arm.tools, descriptors)
            self.assertEqual(arm.instructions, (ARCHIVE / f"instructions-{profile}.txt").read_bytes().decode())
            compatibility = arm.instructions
            if profile == "core":
                # The only compatibility wording change names the explicit
                # full release profile now that the default catalog has moved.
                before, after = compatibility.split("--tool-profile full\n(or without --tool-profile), reconnect")
                compatibility = before + "--tool-profile v0.4-full,\nreconnect" + after
            current = candidates[profile]
            current_names = [name for name in FULL_NAMES if profile == "full" or name in CORE_NAMES]
            self.assertEqual([t["name"] for t in current.tools], current_names)
            stats = metrics["profiles"][profile]
            self.assertEqual(tuple(stats["revisions"]), REVISIONS)
            self.assertEqual(stats["headroom_bytes"], 54000 - stats["revisions"][REVISIONS[-1]]["result_bytes"])
            for version in REVISIONS:
                with (self.subTest(profile=profile, version=version),
                      patch("codex_local_mcp.mcp.ensure_broker") as legacy,
                      patch("codex_local_mcp.mcp_modern.ensure_broker") as modern):
                    def visible(catalog):
                        if version >= "2025-06-18":
                            return catalog
                        return [{k: v for k, v in t.items() if k != "outputSchema"} for t in catalog]

                    historical = {"tools": visible(arm.tools)}
                    fields = {}
                    if version == REVISIONS[-1]:
                        historical.update(modern_fields)
                        fields = {**modern_fields, "_meta": {metadata: server}}
                        method, params = "server/discover", None
                        handshake = {**fields, "supportedVersions": list(REVISIONS),
                                     "capabilities": {"tools": {}, "extensions": {"io.modelcontextprotocol/tasks": {}}}}
                    else:
                        method, params = "initialize", {"protocolVersion": version,
                            "clientInfo": {"name": "snapshot", "version": "1"}, "capabilities": {}}
                        handshake = {"serverInfo": server, "protocolVersion": version,
                                     "capabilities": {"tools": {"listChanged": False}}}
                    for selected, catalog, instructions in (
                            (profile, current.tools, current.instructions),
                            ("v0.4-" + profile, descriptors, compatibility)):
                        with self.subTest(selected=selected):
                            host = MCP(None, selected)
                            host.write = AsyncMock()
                            greeting = await request(host, version, method, params)
                            self.assertEqual(greeting["result"], {**handshake, "instructions": instructions})
                            frame, raw = await listing(selected, version, raw=True)
                            expected = {"tools": visible(catalog), **fields}
                            self.assertEqual(frame, {"jsonrpc": "2.0", "id": "tools", "result": expected})
                            self.assertEqual(raw, json.dumps(frame, separators=(",", ":"), ensure_ascii=False).encode() + b"\n")
                    # Reproduce the release from the frozen offline routing arms
                    # with the exact v0.4.0 metadata and default separators.
                    prior_frame = {"jsonrpc": "2.0", "id": "tools", "result": historical}
                    self.assertEqual(stats["revisions"][version], {
                        "result_bytes": production_size(historical), "stdio_frame_bytes": production_size(prior_frame) + 1,
                        "output_schemas": sum("outputSchema" in t for t in historical["tools"]),
                        "result_sha256": sha(normalized(historical)),
                    })
                    legacy.assert_not_called()
                    modern.assert_not_called()


class ReleaseMigrationTest(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.migration = load("migration.json")
        cls.samples = load("persisted.json")
        cls.results = load("results.json")["examples"]
        cls.schemas = {t["name"]: t["inputSchema"] for t in rebuilt_catalogs()["full"]}

    def test_selector_values_defaults_and_request_id_aliases(self):
        fields = {"action", "view", "mode", "kind", "scope", "target", "refresh"}
        selectors = self.migration["selectors"]
        self.assertEqual({(name, entry["field"]) for name, entry in selectors.items()},
                         {(name, f) for name, s in self.schemas.items() for f in fields.intersection(s["properties"])})
        for name, entry in selectors.items():
            field = entry["field"]
            schema = self.schemas[name]["properties"][field]
            self.assertEqual(entry["values"], schema.get("enum", [True, False]))
            self.assertEqual(entry.get("default"), schema.get("default"))
            self.assertEqual(entry["required"], field in self.schemas[name]["required"])
        aliases = self.migration["request_id_aliases"]
        for alias, names in aliases.items():
            self.assertCountEqual(names, [k for k, s in self.schemas.items() if alias in s["properties"]])
            for name in names:
                self.assertIn("request_id", self.schemas[name]["properties"])
        self.assertCountEqual(aliases["operation_id"], self.migration["operations"])
        self.assertEqual(aliases["pending_request_id"], ["codex_respond", "codex_review_request"])
        for name in aliases["pending_request_id"]:
            args = {"response": {"text": "Check the parser"}} if name == "codex_respond" else {}
            old = tools.arguments(name, {**args, "request_id": "RQ1"})
            self.assertEqual(tools.arguments(name, {**args, "pending_request_id": "RQ1"}), old)
            with self.assertRaises(BridgeError):
                tools.arguments(name, {**args, "pending_request_id": "RQ1", "request_id": "RQ2"})
        for case in self.migration["review_request"]:
            for alias in ("pending_request_id", "request_id"):
                args = {alias: "RQ1", **case["arguments"]}
                if case["intent"] == "invalid_arguments":
                    with self.assertRaises(BridgeError) as error:
                        tools.arguments("codex_review_request", args)
                    self.assertEqual(error.exception.code, case["intent"])
                else:
                    values = tools.arguments("codex_review_request", args)
                    self.assertEqual("details" if "offset" in values else "prompt", case["intent"])
                    self.assertEqual(values.get("offset", 0), args.get("offset", 0))

    def test_operation_fingerprints_with_both_key_spellings_and_old_defaults(self):
        for name, sample in self.migration["operations"].items():
            with self.subTest(name=name):
                args = dict(sample["arguments"])
                key = args.pop("operation_id")
                for field in ("operation_id", "request_id"):
                    self.assertEqual(tools.arguments(name, {**args, field: key}), sample["normalized"])
                with self.assertRaises(BridgeError):
                    tools.arguments(name, {**args, "operation_id": key, "request_id": "different"})
                values = sample["normalized"]
                self.assertEqual(tools.legacy_operation_arguments(name, values), sample.get("legacy_defaults", values))
                for value_key, digest_key in (("normalized", "fingerprint"), ("legacy_defaults", "legacy_fingerprint")):
                    if value_key in sample:
                        data = sample[value_key]
                        self.assertEqual(sha(json.dumps([name, data], sort_keys=True).encode()), sample[digest_key])
                        self.assertEqual(Service.operation_fingerprint(name, data), sample[digest_key])

    def restore(self, store):
        # Only insert data into tables already created by the local test store.
        tables = {r[0] for r in store.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        with store.transaction():
            for sample in ("pending", "delegate", "legacy_queue", "plan"):
                for table, rows in self.samples[sample].items():
                    self.assertIn(table, tables)
                    columns = [r["name"] for r in store.db.execute(f"PRAGMA table_info({table})")]
                    for row in rows:
                        self.assertCountEqual(row, columns)
                    params = ",".join(f":{column}" for column in columns)
                    store.db.executemany(f"INSERT INTO {table} VALUES ({params})", rows)

    async def test_replay_conflict_uncertainty_and_tombstones_do_not_dispatch(self):
        async with trial_fixture("RT-01") as fixture:
            self.restore(fixture.store)
            service, operations = fixture.service, self.migration["operations"]
            changes = fixture.store.db.total_changes
            with patch.object(service, "_admit", side_effect=AssertionError("new admission")) as admit:
                for name in ("codex_send", "codex_delegate", "codex_queue"):
                    args = dict(operations[name]["arguments"])
                    self.assertEqual(await tools.dispatch(service, name, args), self.results[name])
                    args["request_id"] = args.pop("operation_id")
                    self.assertEqual(await tools.dispatch(service, name, args), self.results[name])
                for name, extra, code in (("codex_send", {"prompt": "another"}, self.results["conflict"]["error"]["code"]),
                                          ("codex_rename", {}, "operation_uncertain"),
                                          ("codex_archive", {}, "operation_expired")):
                    with self.assertRaises(BridgeError) as error:
                        await tools.dispatch(service, name, {**operations[name]["arguments"], **extra})
                    self.assertEqual(error.exception.code, code)
                admit.assert_not_called()
            self.assertEqual(fixture.store.db.total_changes, changes)
            self.assertEqual(fixture.native, [])

    async def test_task_bindings_single_use_markers_journal_and_evidence(self):
        async with trial_fixture("RT-01") as fixture:
            store = fixture.store
            self.restore(store)
            pending = self.samples["pending"]
            handles = [read_execution(store, json.loads(r["value"])["id"], now=self.samples["fixture_time"])
                       for r in pending["metadata"]]
            self.assertEqual(handles[0]["id"], self.results["task_handle"]["taskId"])
            request_row = store.get("requests", self.results["codex_review_request"]["pending_request_id"])
            self.assertEqual(request_row["id"], self.results["codex_requests"]["requests"][0]["id"])
            self.assertEqual(request_row["status"], "pending")
            for record, consumed in zip(handles, (False, True), strict=True):
                binding, = record["inputs"].values()
                self.assertIs(binding["consumed"], consumed)
                self.assertEqual(binding["request_id"], request_row["id"])
                self.assertEqual(binding["request_revision"], request_row["revision"])
                self.assertEqual(binding["proposal_hash"], request_row["proposal_hash"])
                self.assertEqual(record["turn_id"], request_row["params"]["turnId"])
            self.assertEqual(store.highwater(), self.results["codex_send"]["event_cursor"])
            self.assertEqual(store.claims(task_id="T1"), self.results["codex_send"]["workspace_claims"])
            plan, = self.samples["plan"]["plans"]
            node, = self.samples["plan"]["plan_nodes"]
            self.assertEqual(plan["id"], sha(normalized(json.loads(plan["spec"]))))
            self.assertEqual(node["plan_id"], plan["id"])
            evidence = self.results["codex_get"]["result"]
            self.assertEqual(store.evidence.result("T1", "U0", result_id=evidence["result_id"]), evidence)
            self.assertEqual(json.loads(node["result_ref"])["result_id"], self.samples["plan"]["turn_results"][0]["id"])
            for row in store.db.execute("SELECT * FROM turn_results"):
                self.assertEqual(sha(normalized(json.loads(row["data"]))), row["sha256"])
                result = store.evidence.result(row["task_id"], row["turn_id"], result_id=row["id"])
                self.assertEqual(result["revision"], row["revision"])
