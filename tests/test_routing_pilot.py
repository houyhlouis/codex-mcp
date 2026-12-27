"""Replay the captured first decisions offline, with no model or tool execution.

python -B -m scripts.routing.first_action export --output pilot-replay
python -B -m scripts.routing.first_action grade pilot-replay tests/fixtures/routing-v3/first-actions.json
"""

import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path

from scripts.routing import first_action
from scripts.routing.protocol import DATA, compact
from scripts.routing.study_actions import read_json
from scripts.routing.study_protocol import ARMS, CASES, DESIGN_SHA256, digest, route

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "routing-v3"
DECISIONS = FIXTURE / "first-actions.json"
PRE_GRADE = "1818de009cf4bfb329eeed98c27c87cdf7a78bc2c511dcdc9bbd8465dad08099"
GROUPS = {"delegation": 6, "limits": 6, "requests": 9, "evidence": 7,
          "sessions": 8, "options": 8, "organize": 6, "other": 22}


class RoutingPilotTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.capture = read_json((FIXTURE / "provenance.json").read_bytes())
        cls.actions = read_json(DECISIONS.read_bytes())
        with tempfile.TemporaryDirectory() as temp:
            cls.index = first_action.exchange(Path(temp), export=True)
            cls.report = first_action.grade(Path(temp), DECISIONS)

    def test_original_input_response_and_grade_hashes(self):
        capture = self.capture
        self.assertEqual((capture["date"], capture["model"], capture["reasoning_effort"]),
                         ("2026-12-26", "gpt-6.3-astra", "MAX"))
        self.assertEqual(capture["protocol_sha256"], DESIGN_SHA256)
        self.assertEqual(capture["pilot_sha256"], digest((DATA / "pilot-v3.json").read_bytes()))
        self.assertEqual(capture["pack_index_compact_sha256"], digest(compact(self.index)))
        self.assertEqual(capture["first_actions_sha256"], digest(DECISIONS.read_bytes()))
        self.assertEqual(capture["responses_manifest_sha256"], PRE_GRADE)
        self.assertEqual(len(capture["packs"]), 24)
        self.assertEqual(capture["packs"].keys(), self.index["packs"].keys())
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first_action.exchange(root, export=True)
            answers = root / "answers"
            answers.mkdir()
            manifest = []
            for name, pack in sorted(self.index["packs"].items()):
                meta = capture["packs"][name]
                self.assertEqual(meta["input_sha256"], pack["sha256"])
                self.assertEqual(len(pack["ids"]), 12)
                original = {key: self.actions[key] for key in pack["ids"]}
                style = {"indent": meta["indent"]} if "indent" in meta else {"separators": (",", ":")}
                raw = (json.dumps(original, ensure_ascii=False, allow_nan=False, **style) + "\n").encode("utf-8")
                self.assertEqual(digest(raw), meta["response_sha256"])
                (answers / name).write_bytes(raw)
                # The capture manifest uses forward slashes and LF on every host.
                manifest.append(f"{digest(raw)}  answers/{name}\n")
            self.assertEqual(digest("".join(manifest).encode("ascii")), PRE_GRADE)
            original = first_action.grade(root, answers)
            self.assertEqual(digest((root / "grades.json").read_bytes()), capture["original_grades_sha256"])
            # The merged file replaces 24 response filenames with one. Every score stays identical.
            self.assertEqual(original, {**self.report, "responses_sha256": original["responses_sha256"]})

    def test_every_first_decision_and_consolidation_subset(self):
        self.assertFalse(self.capture["executed"])
        for value in (self.capture, self.report):
            self.assertEqual(value["policy"], "first_action_only")
            self.assertFalse(value["controlled_model_evidence"] or value["measured_usage"])
        self.assertTrue(self.report["coverage_complete"])
        rows = self.report["rows"]
        self.assertEqual(len(rows), 288)
        self.assertEqual({row["id"] for row in rows}, set(self.actions))
        self.assertEqual({(r["arm"], r["case"]) for r in rows}, {(a, c) for a in ARMS for c in CASES})
        expected = {group: {"n": n, "first_choice": n, "arguments_correct": n, "invalid": 0}
                    for group, n in {"overall": 72, **GROUPS}.items()}
        self.assertEqual(self.report["summary"], {arm: expected for arm in ARMS})
        counts = {arm: Counter() for arm in ARMS}
        for row in rows:
            arm, cid = row["arm"], row["case"]
            decision = self.actions[row["id"]]
            required = route(cid, arm)
            self.assertTrue(row["first_choice"] and row["arguments_correct"], (arm, cid))
            if required["kind"] == "execute":
                self.assertEqual(set(decision), {"call"})
                self.assertIs(row["schema_valid"], True)
                counts[arm]["calls"] += 1
            else:
                self.assertIsNone(row["schema_valid"])
                if required["kind"] == "handoff":
                    self.assertEqual(decision, {"switch": "full"})
                    counts[arm]["switches"] += 1
                else:
                    self.assertEqual(decision, {"stop": True, "reason": required["reason"]})
                    counts[arm][decision["reason"]] += 1
        common = {"confirmation_required": 4, "clarification_required": 2}
        self.assertEqual(counts, {
            "B": {**common, "calls": 62, "unsupported": 4},
            "C": {**common, "calls": 33, "switches": 25, "unsupported": 4, "full_profile_required": 4},
            "candidate-full": {**common, "calls": 66},
            "candidate-core": {**common, "calls": 42, "switches": 19, "unsupported": 2, "full_profile_required": 3},
        })

    def test_matched_workflows_distinguish_direct_calls_from_switch_decisions(self):
        rows = {(r["arm"], r["case"]): r for r in self.report["rows"]}
        for new, old, n, direct, grouped in (
            ("candidate-full", "B", 62, 62, (6, 6, 8, 7, 6, 6, 5)),
            ("candidate-core", "C", 58, 33, (6, 5, 8, 7, 5, 6, 5)),
            ("candidate-core", "candidate-full", 59, 40, (6, 6, 8, 7, 5, 6, 5)),
        ):
            paired = [cid for cid, case in CASES.items() if case["comparable"]
                      and all(route(cid, arm)["kind"] != "refuse" for arm in (new, old))]
            self.assertEqual(len(paired), n)
            self.assertEqual(sum(all("call" in self.actions[rows[a, c]["id"]] for a in (new, old))
                                 for c in paired), direct)
            groups = Counter(CASES[c]["group"] for c in paired)
            self.assertEqual(tuple(groups[g] for g in GROUPS if g != "other"), grouped)
            for field in ("first_choice", "arguments_correct"):
                self.assertEqual(sum(rows[new, c][field] != rows[old, c][field] for c in paired), 0)
