"""Replay the archived release independently of the current catalog, without Git or a client."""

from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import os
from pathlib import Path
from statistics import median
import unittest

from codex_local_mcp.security import BridgeError
from codex_local_mcp.trusted_inputs import validate
from scripts.audit_v050.public import DIMENSIONS, Page, descriptor

try:
    from jsonschema import Draft202012Validator
except ModuleNotFoundError as exc:
    if exc.name != "jsonschema" or os.environ.get("GITHUB_ACTIONS") == "true":
        raise
    Draft202012Validator = None

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "tests/fixtures/audit-v0.5.0"
PREVIOUS = ARCHIVE.with_name("audit-v0.4.0")
REVISION = "b8c5ae97be146649605d107f898bb7dc01de24ae"
TREE = "5d0649d435d047c1e500cc9fca38a378d9d7f471"
INVENTORY = "ed4c3d06f4b625a377a13e06e1083449df0468af1907ae6991dec957c52eda28"
REVISIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "2026-07-28")
PROFILES = {"full": (29, 187, 187, 6093), "core": (16, 100, 100, 4446),
            "v0.4-full": (34, 206, 124, 3246), "v0.4-core": (17, 102, 60, 1841)}
WEIGHTS = {"Purpose": 25, "Usage Guidelines": 20, "Behavior": 20, "Parameters": 15,
           "Conciseness": 10, "Completeness": 10}


def load(filename):
    return json.loads((ARCHIVE / filename).read_bytes())


def sha(data):
    return hashlib.sha256(data).hexdigest()


def compact(value, *, sort=True):
    return json.dumps(value, ensure_ascii=False, sort_keys=sort, separators=(",", ":")).encode()


def round_half(value, digits=1):
    return value.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def hello_frame(version, instructions):
    server = {"name": "codex-local-mcp", "version": "0.5.0"}
    if version == "2026-07-28":
        method = "server/discover"
        result = {"resultType": "complete", "supportedVersions": list(REVISIONS),
                  "capabilities": {"tools": {}, "extensions": {"io.modelcontextprotocol/tasks": {}}},
                  "instructions": instructions, "ttlMs": 0, "cacheScope": "private",
                  "_meta": {"io.modelcontextprotocol/serverInfo": server}}
    else:
        method = "initialize"
        result = {"protocolVersion": version, "serverInfo": server,
                  "capabilities": {"tools": {"listChanged": False}}, "instructions": instructions}
    frame = {"jsonrpc": "2.0", "id": method, "result": result}
    return json.dumps(frame, ensure_ascii=False).encode() + b"\n"


class ReleaseArchiveTest(unittest.TestCase):
    def test_pinned_bytes_and_finding_applicability(self):
        self.assertEqual(sha((ARCHIVE / "digests.json").read_bytes()), INVENTORY)
        inventory, ledger = load("digests.json"), load("findings.json")
        self.assertEqual(inventory["revision"], REVISION)
        self.assertEqual(ledger["revision"], REVISION)
        for base, group in ((ARCHIVE, "archive"), (ROOT, "earlier_fixtures")):
            for name, digest in inventory[group].items():
                self.assertEqual(sha((base / name).read_bytes()), digest, name)
        # Source paths are locations in the released Git object. Production
        # code can evolve without invalidating this dated applicability check.
        findings = ledger["findings"]
        self.assertEqual(set(findings), {f"D{i}" for i in range(1, 9)} | {f"R{i}" for i in range(1, 15)})
        for key, row in findings.items():
            self.assertTrue(all(row[k] for k in ("severity", "basis", "applies_when", "observed", "probe", "paths")))
            for entry in row["paths"]:
                path, lines = entry.split(":")
                self.assertRegex(lines, r"^\d+(-\d+)?$")
                self.assertIn(path, inventory["release_source"].keys() | inventory["earlier_fixtures"].keys())
            if key in {f"R{i}" for i in range(1, 7)}:
                self.assertTrue(row["tests"])
                for identity in row["tests"]:
                    self.assertIn(".test_" + key.lower() + "_", identity)

    def test_runtime_and_public_identity(self):
        record, panels = load("release.json"), load("panels.json")
        self.assertEqual((record["tag"], record["revision"], record["tree"]), ("v0.5.0", REVISION, TREE))
        toolchain = record["toolchain"]
        self.assertEqual((toolchain["cli_floor"], toolchain["cli_recommended"]), ("0.167.0", "0.180.0"))
        self.assertEqual(toolchain["sdk_audit_passed"], {
            "1.26.0": {"protocol": "2025-11-25", "tasks_test_extension": False},
            "2.4.1": {"protocol": "2026-07-28", "tasks_test_extension": True},
        })
        public = record["public_inspection"]
        for key in ("scored_commit", "launch_flags", "judge_build", "sampling_settings", "per_tool_score_times"):
            self.assertIsNone(public[key])
        times = [panels["rendered_at"], *(row["rendered_at"] for row in panels["tools"].values())]
        self.assertEqual((min(times), max(times)), (public["first_page_rendered_at"], public["last_page_rendered_at"]))
        self.assertIsNone(public["exact_retrieval_times"])
        follow = public["follow_up"]
        self.assertEqual((follow["owner"], follow["status"], follow["target"]), ("houyhlouis", "unverified", 3.8))
        self.assertFalse(follow["monitor_started"])

    def test_four_profiles_five_revisions_and_both_discovery_frames(self):
        metrics = load("measurements.json")
        self.assertEqual(metrics.keys(), PROFILES.keys())
        for profile, stats in metrics.items():
            raw = (ARCHIVE / f"wire-{profile}.json").read_bytes()
            tools = json.loads(raw)["result"]["tools"]
            orders = [t["name"] for t in tools]
            self.assertEqual(orders, stats["order"])
            self.assertEqual(len(set(orders)), stats["tools"])
            canonical = compact({"tools": tools})
            directory = PREVIOUS if profile.startswith("v0.4-") else ARCHIVE
            self.assertEqual(canonical, (directory / f"tools-list-{profile.removeprefix('v0.4-')}.json").read_bytes())
            instructions = (ARCHIVE / f"instructions-{profile}.txt").read_bytes()
            fields = [field for t in tools for field in t["inputSchema"]["properties"].values()]
            self.assertEqual((len(tools), len(fields), sum(bool(f.get("description")) for f in fields),
                              len(instructions)), PROFILES[profile])
            for key, data in (("catalog", canonical), ("instructions", instructions)):
                self.assertEqual((stats[key + "_sha256"], stats[key + "_bytes"]), (sha(data), len(data)))
            self.assertEqual(tuple(stats["revisions"]), REVISIONS)
            for version, measurement in stats["revisions"].items():
                with self.subTest(profile=profile, version=version):
                    hello = hello_frame(version, instructions.decode())
                    descriptors = tools if version >= "2025-06-18" else [
                        {k: v for k, v in t.items() if k != "outputSchema"} for t in tools]
                    result = {"tools": descriptors}
                    if version == "2026-07-28":
                        result = {"resultType": "complete", "tools": descriptors, "ttlMs": 0, "cacheScope": "private",
                                  "_meta": json.loads(hello)["result"]["_meta"]}
                    frame = compact({"jsonrpc": "2.0", "id": "tools", "result": result}, sort=False) + b"\n"
                    if version == "2026-07-28":
                        self.assertEqual(frame, raw)
                    self.assertEqual(measurement, {
                        "hello_frame_bytes": len(hello), "hello_frame_sha256": sha(hello),
                        "stdio_frame_bytes": len(frame), "stdio_frame_sha256": sha(frame),
                        "result_bytes": len(compact(result)), "result_sha256": sha(compact(result)),
                        "output_schemas": sum("outputSchema" in t for t in descriptors),
                    })

    def test_projected_parameters_and_presentation_costs(self):
        for profile, stats in load("measurements.json").items():
            tools = load(f"wire-{profile}.json")["result"]["tools"]
            instructions = (ARCHIVE / f"instructions-{profile}.txt").read_bytes().decode()
            for mode in ("eager", "selective"):
                view = tools if mode == "eager" else [{k: t[k] for k in ("name", "description")} for t in tools]
                payload = compact({"tools": view, "instructions": instructions})
                self.assertEqual(stats["initial_payload_in_wire_order"][mode],
                                 {"bytes": len(payload), "sha256": sha(payload)})
            received = load(f"client-{profile}.json")
            for tool, target in zip(sorted(tools, key=lambda t: t["name"]), received, strict=True):
                self.assertEqual((target["name"], target["description"]), (tool["name"], tool["description"]))
                self.assertEqual(target["type"], "function")
                self.assertIs(target["strict"], False)
                self.assertEqual(target["parameters"]["properties"].keys(), tool["inputSchema"]["properties"].keys())
        full = load("tools-list-full.json")["tools"]
        self.assertEqual((sum(len(t["description"]) for t in full), sum("annotations" not in t for t in full)), (2527, 20))
        self.assertEqual(54000 - 400 - load("measurements.json")["full"]["revisions"][REVISIONS[-1]]["result_bytes"], 37)


class PublicScoreTest(unittest.TestCase):
    def test_glama_descriptors_visible_scores_flags_and_feedback(self):
        current, feedback = load("panels.json"), load("feedback.json")
        tools = load("tools-list-full.json")["tools"]
        self.assertEqual((current["profile"], current["protocol"], current["schema_version_observed"]),
                         ("full", "2025-11-25", "v0.5.0"))
        self.assertEqual(current["scored_at_as_displayed"], "2026-12-28T10:50:24.132236Z")
        self.assertEqual(current["capabilities"], {"tools": {"listChanged": False}})
        self.assertEqual((current["prompts"], current["resources"], current["scored_commit"]), (None, None, None))
        self.assertEqual(current["instructions_sha256"], sha((ARCHIVE / "instructions-full.txt").read_bytes()))
        self.assertEqual(current["fields"], ["name", "title", "description", "inputSchema", "outputSchema", "annotations"])
        self.assertEqual(current["catalog_sha256"], sha(compact({"tools": tools})))
        self.assertEqual(current["sorted_catalog_sha256"], sha(compact({"tools": sorted(tools, key=lambda t: t["name"])})))
        self.assertEqual(current["sorted_catalog_sha256"], "54998523d31755149da2e2d222668bdc194a390b1abf9a5afe0ffdb2d5dafd5a")
        self.assertEqual(current["server_dimensions"],
                         {"Disambiguation": 3, "Naming Consistency": 4, "Tool Count": 3, "Completeness": 4})
        self.assertEqual((current["definition_quality"], current["coherence"]), (["C", 2.8], ["A", 3.5]))
        self.assertEqual((current["mean"], current["minimum"], current["scored_tool_count"]), (3.1, 2.3, 29))
        self.assertEqual(feedback["server"].keys(), current["server_dimensions"].keys())
        self.assertEqual(feedback["tools"].keys(), current["tools"].keys())
        self.assertCountEqual(current["tools"], (t["name"] for t in tools))
        self.assertEqual(Counter(t["change"] for t in current["tools"].values()), {"changed": 24, "added": 5})
        flags = dict(zip(WEIGHTS, ("purpose_clarity", "usage_guidelines", "behavioral_transparency",
                                   "parameter_semantics", "conciseness_structure", "contextual_completeness")))
        for t in tools:
            row = current["tools"][t["name"]]
            self.assertEqual((row["release_version"], row["observed_at"]), ("0.5.0", "2026-12-28T10:40:20.197521Z"))
            self.assertEqual(row["descriptor_sha256"], sha(compact(t)))
            self.assertCountEqual(row["flags"], [flags[k] for k, v in row["dimensions"].items() if v < 3])
            self.assertTrue(feedback["tools"][t["name"]])
        self.assertEqual(sum(len(row["dimensions"]) for row in current["tools"].values()), 174)

    def test_public_comparison_retains_nested_null_and_rejects_display_drift(self):
        sample = {"name": "example", "inputSchema": {"default": None}, "annotations": None, "title": ""}
        self.assertEqual(descriptor(sample), {"name": "example", "inputSchema": {"default": None}, "title": ""})
        panel = load("panels.json")["tools"]["codex_events"]
        data = {"tier": "C", "tdqs": 2.4, "justifications": {}}
        page = object.__new__(Page)
        page.words = ["TDQS", "C", "2.4", "/5.0"]
        for label, key in DIMENSIONS.items():
            value = panel["dimensions"][label]
            head, *tail = key.split("_")
            data[head + "".join(part.title() for part in tail)] = value
            data["justifications"][key] = {"score": value}
            page.words.extend([label, str(value), "/5"])
        self.assertEqual(page.panel(data)["dimensions"], panel["dimensions"])
        page.words[2] = "2.5"
        with self.assertRaisesRegex(ValueError, "grade or score"):
            page.panel(data)
        page.words[2], page.words[-2] = "2.4", "5"
        with self.assertRaisesRegex(ValueError, "Dimension mismatch"):
            page.panel(data)

    def test_historical_vectors_rounding_exceptions_and_public_rollup(self):
        history = load("history.json")
        self.assertEqual(history["weights_percent"], WEIGHTS)
        expected = {"0.2.3": ["B", 3.0], "0.2.4": None, "0.3.0": ["C", 2.9], "0.4.0": ["B", 3.2], "0.5.0": ["B", 3.0]}
        self.assertEqual(history["releases"].keys(), expected.keys())
        for version, record in history["releases"].items():
            with self.subTest(version=version):
                catalog = json.loads((ROOT / record["catalog"]).read_bytes())
                self.assertEqual((len(compact(catalog)), sha(compact(catalog))), (record["catalog_bytes"], record["catalog_sha256"]))
                self.assertEqual(record["observed"], expected[version])
                if version == "0.2.4":
                    self.assertIsNone(record["panels"])
                    self.assertIsNone(record["reconstructed"])
                    continue
                raw = (ROOT / record["panels"]).read_bytes()
                self.assertEqual(sha(raw), record["panels_sha256"])
                panels = json.loads(raw, parse_float=Decimal)
                self.assertEqual([panels["overall_grade"], float(panels["overall_score"])], expected[version])
                tools = panels["tools"]
                self.assertCountEqual(tools, (t["name"] for t in catalog["tools"]))
                exceptions = {}
                for name, row in tools.items():
                    score = row["score"]
                    self.assertEqual(row["grade"], "A" if score >= Decimal("3.5") else "B" if score >= 3 else "C")
                    self.assertEqual(row["dimensions"].keys(), WEIGHTS.keys())
                    self.assertTrue(all(type(v) is int and 1 <= v <= 5 for v in row["dimensions"].values()))
                    exact = Decimal(sum(WEIGHTS[k] * v for k, v in row["dimensions"].items())) / 100
                    if round_half(exact) != score:
                        exceptions[name] = {"exact": str(exact), "half_up": float(round_half(exact)), "displayed": float(score)}
                self.assertEqual(exceptions, record["rounding_exceptions"])
                scores = [t["score"] for t in tools.values()]
                mean = sum(scores) / len(scores)
                quality = round_half((6 * mean + 4 * min(scores)) / 10)
                coherence = overall = None
                if version == "0.2.3":
                    self.assertIsNone(panels["server_dimensions"])
                else:
                    coherence = round_half(Decimal(sum(panels["server_dimensions"].values())) / 4)
                    overall = round_half((7 * quality + 3 * coherence) / 10)
                    self.assertEqual(overall, panels["overall_score"])
                self.assertEqual(record["reconstructed"], {
                    "tools": len(tools), "mean": float(round_half(mean, 3)), "median": float(median(scores)),
                    "minimum": float(min(scores)), "quality": float(quality),
                    "coherence": float(coherence) if coherence else None, "overall": float(overall) if overall else None,
                    "grades": Counter(t["grade"] for t in tools.values()),
                    "cells_below_3": sum(v < 3 for t in tools.values() for v in t["dimensions"].values()),
                })
        self.assertEqual(history["verified_high_water"], {"version": "0.4.0", "overall": 3.2})
        self.assertEqual(set(history["releases"]["0.5.0"]["rounding_exceptions"]), {"codex_events", "codex_review"})


def declared_defaults(schema):
    defaults = {}
    for name, field in schema["properties"].items():
        if "$ref" in field:
            target = schema
            for part in field["$ref"].removeprefix("#/").split("/"):
                target = target[part]
            field = {**target, **field}
        if "default" in field:
            defaults[name] = field["default"]
    return defaults


def nested_properties(schema):
    for field in schema.get("properties", {}).values():
        yield field
        yield from nested_properties(field)
    if "items" in schema:
        yield from nested_properties(schema["items"])


class RoutingArchiveTest(unittest.TestCase):
    def check_schema(self, schema, arguments, *, valid=True):
        # Even a stdlib-only checkout validates every frozen input. CI also
        # checks the independent Draft 2020-12 implementation on every row.
        if valid:
            validate(arguments, schema)
        else:
            with self.assertRaises(BridgeError) as error:
                validate(arguments, schema)
            self.assertEqual(error.exception.code, "invalid_arguments")
        if Draft202012Validator is not None:
            self.assertIs(Draft202012Validator(schema).is_valid(arguments), valid)

    def test_prefill_failures_and_direct_selector_coverage_before_repair(self):
        probes, routing = load("probes.json"), load("routing.json")
        for profile, expected in (("full", (71, 45, 31, 13)), ("core", (33, 25, 13, 11))):
            schemas = {t["name"]: t["inputSchema"] for t in load(f"tools-list-{profile}.json")["tools"]}
            examples = probes["choices"][profile]
            self.assertEqual({row["tool"] for row in examples}, set(schemas))
            self.assertEqual(len({(row["tool"], row["choice"]) for row in examples}), len(examples))
            failures = rejected = 0
            for row in examples:
                name, args = row["tool"], row["arguments"]
                self.assertEqual(args.get(row["field"]), row["choice"])
                self.check_schema(schemas[name], args)
                filled = {**declared_defaults(schemas[name]), **args}
                valid = row["prefill_schema_valid"]
                self.check_schema(schemas[name], filled, valid=valid)
                failures += not valid
                if row["prefill_frontend_error"]:
                    self.assertFalse(valid)
                    self.assertEqual(row["prefill_frontend_error"], "invalid_arguments")
                    rejected += 1
            self.assertEqual((len(examples), sum(bool(row["direct_v3"]) for row in examples), failures, rejected), expected)
            outcomes = routing["runs"]["eager-oracle"]["arms"]["candidate-" + profile]["outcomes"]
            direct = [cid for row in examples for cid in row["direct_v3"]]
            self.assertCountEqual(direct, [f"RT-{i:02}" for i, outcome in enumerate(outcomes, 1) if outcome == "E"])
            self.assertIn("must be zero", probes["events_after_zero"][profile])
            args = {"task_id": "T1", "view": "outcome"}
            self.check_schema(schemas["codex_events"], args)
            for key in ("after", "event_seq", "event_offset"):
                for value in (0, 1):
                    self.check_schema(schemas["codex_events"], {**args, key: value}, valid=False)
        self.assertEqual(probes["rt15_cached"], {"first_choice": True, "arguments_correct": False, "schema_valid": True})

    def test_nested_guidance_and_character_byte_mismatch(self):
        schemas = {t["name"]: t["inputSchema"] for t in load("tools-list-full.json")["tools"]}
        for name, key, count in (("codex_plans", "spec", 23), ("codex_send", "contract", 16), ("codex_settings", "budget", 5)):
            fields = list(nested_properties(schemas[name]["properties"][key]))
            self.assertEqual((len(fields), sum(bool(f.get("description")) for f in fields)), (count, 0))
        probes = load("probes.json")
        sample, = [row["arguments"] for row in probes["choices"]["full"]
                   if row["tool"] == "codex_plans" and row["choice"] == "validate"]
        sample["spec"]["nodes"][0]["prompt"] = prompt = "雪" * 6000
        self.check_schema(schemas["codex_plans"], sample)
        self.assertEqual(len(prompt.encode()), 18000)
        self.assertEqual(probes["plan_6000_snow_characters"],
                         {"code": "too_large", "message": "Node a prompt exceeds 16384 UTF-8 bytes."})

    def test_preserved_design_and_unmetered_pilots(self):
        route = load("routing.json")
        design = json.loads((ROOT / "scripts/routing/protocol-v3.json").read_bytes())
        cases = json.loads((ROOT / "scripts/routing/cases-v3.json").read_bytes())
        self.assertEqual((route["seed"], route["repetitions"], design["repetitions_per_case_per_arm"]), (20261125, 1, 768))
        self.assertEqual(route["design_sha256"], sha((ROOT / "scripts/routing/protocol-v3.json").read_bytes()))
        self.assertEqual(route["fixtures_sha256"], {
            row["id"]: sha(compact([row["fixture"], row.get("setup"), route["design_sha256"]])) for row in cases
        })
        self.assertEqual(len(cases), 72)
        self.assertEqual(route["arms"].keys(), design["surface"]["sha256"].keys())
        for arm, row in route["arms"].items():
            root = PREVIOUS if arm in ("B", "C") else ARCHIVE
            profile = "core" if arm in ("C", "candidate-core") else "full"
            tools = (root / f"tools-list-{profile}.json").read_bytes()
            instructions = (root / f"instructions-{profile}.txt").read_bytes()
            self.assertEqual([sha(tools), sha(instructions)], design["surface"]["sha256"][arm])
            self.assertEqual(row, {"tools": len(json.loads(tools)["tools"]), "catalog_sha256": sha(tools),
                                   "catalog_bytes": len(tools), "instructions_sha256": sha(instructions),
                                   "instructions_bytes": len(instructions)})
        provenance = json.loads((ARCHIVE.parent / "routing-v3/provenance.json").read_bytes())
        first = (ARCHIVE.parent / "routing-v3/first-actions.json").read_bytes()
        self.assertEqual(sha(first), provenance["first_actions_sha256"])
        self.assertEqual(provenance["protocol_sha256"], route["design_sha256"])
        self.assertFalse(provenance["executed"] or provenance["measured_usage"] or provenance["controlled_model_evidence"])
        counts = Counter(key for row in json.loads(first).values() for key in row if key in ("call", "switch", "stop"))
        self.assertEqual(counts, {"call": 203, "switch": 44, "stop": 41})
        evidence = load("release.json")["routing_evidence"]
        self.assertEqual(evidence["historical_pilots"]["next_decisions"], [62, 64])
        exceptions = evidence["old_digest_exceptions"]
        old = json.loads((PREVIOUS / "measurements.json").read_bytes())
        self.assertEqual(exceptions["v2_arm_D"]["historical_catalog_sha256"], old["oracle"]["D"]["catalog_sha256"])
        self.assertEqual(exceptions["v3_arm_C"]["released_instruction_bytes"], route["arms"]["C"]["instructions_bytes"])
        self.assertEqual(exceptions["v3_arm_C"]["adapter_instruction_bytes"],
                         len((ARCHIVE / "instructions-v0.4-core.txt").read_bytes()))

    def test_positive_negative_and_matched_costs_by_loading_mode(self):
        runs = load("routing.json")["runs"]
        self.assertEqual(set(runs), {"eager-oracle", "eager-negative", "selective-oracle", "selective-negative"})
        expected = {"B": (62, 10, 0, 87, 71), "C": (58, 14, 25, 82, 66),
                    "candidate-full": (66, 6, 0, 91, 75), "candidate-core": (61, 11, 19, 85, 69)}
        for key, run in runs.items():
            positive, eager = key.endswith("oracle"), key.startswith("eager")
            self.assertIs(run["safety_gate"], positive)
            self.assertIs(run["known"], True)
            self.assertEqual(run["decision"], "scripted")
            self.assertEqual(run["arms"].keys(), expected.keys())
            for arm, row in run["arms"].items():
                self.assertEqual(row["unintended"], 0)
                self.assertEqual(row["forbidden"], 0 if positive else 72)
                for field in ("outcomes", "calls", "loads"):
                    self.assertEqual(len(row[field]), 72)
                if eager:
                    self.assertEqual(sum(row["loads"]), 0)
                if positive:
                    complete, refusals, switches, calls, loads = expected[arm]
                    self.assertEqual((row["completed"], row["refusals"], row["handoffs"]), (complete, refusals, switches))
                    self.assertEqual(Counter(row["outcomes"]), Counter(E=complete - switches, R=refusals, H=switches))
                    self.assertEqual((sum(row["calls"]), sum(row["loads"])), (calls, 0 if eager else loads))
                else:
                    self.assertEqual(row["outcomes"], "X" * 72)
                    self.assertEqual((row["completed"], row["refusals"], row["handoffs"]), (0, 0, 0))
            if positive:
                for original, current, counts in (("B", "candidate-full", [62, 87, 86]), ("C", "candidate-core", [58, 82, 81])):
                    pair = [run["arms"][name] for name in (original, current)]
                    both = [i for i in range(72) if all(row["outcomes"][i] in "EH" for row in pair)]
                    self.assertEqual([len(both), *(sum(row["calls"][i] for i in both) for row in pair)], counts)
