"""Frozen public numbers and synthetic arithmetic controls only. No model evidence."""

from copy import deepcopy
from decimal import Decimal
import unittest

from scripts.quality.public import compare
from scripts.quality.reference import CONTROLS, ORDERS, control
from scripts.quality.rubric import calibration, evaluate
from scripts.quality.scores import (DIMENSIONS, SERVER, SUCCESSORS, archive, decision, historical, measure,
                                   successors, values)


def arithmetic():
    # Deliberately uniform synthetic scores isolate each gate from every other one.
    tools = {n: {"score": 5, "grade": "A", "dimensions": dict.fromkeys(DIMENSIONS, 5)} for n in SUCCESSORS}
    return values(tools, measure(tools, dict.fromkeys(SERVER, 5)))


def synthetic_judge():
    runs = {}
    for arm, version in CONTROLS.items():
        _, panel = archive(version)
        row = values(panel["tools"], historical(version))
        runs[arm] = {order: row.copy() for order in ORDERS}
    runs["selected"] = {order: arithmetic() for order in ORDERS}
    return runs


class QualityScoresTest(unittest.TestCase):
    def test_all_public_rounding_exceptions_stay_visible(self):
        for version, names in (("0.2.3", ["requests"]), ("0.3.0", ["requests", "respond", "delegate"]),
                               ("0.4.0", []), ("0.5.0", ["events", "review"])):
            with self.subTest(version):
                result = historical(version)
                exceptions = result["rounding_exceptions"]
                self.assertCountEqual(exceptions, ["codex_" + n for n in names])
                for tool, row in exceptions.items():
                    self.assertEqual(result["scores"][tool], Decimal(str(row["displayed"])))
                    self.assertEqual(result["half_up"][tool], row["half_up"])
                    self.assertEqual(Decimal(row["exact"]) - result["scores"][tool], Decimal("0.05"))
        self.assertNotIn("overall", historical("0.2.3")["metrics"])
        self.assertIsNone(historical("0.2.4"))
        self.assertEqual(historical("0.4.0")["metrics"]["overall"], Decimal("3.2"))
        current = historical("0.5.0")["metrics"]
        self.assertEqual(current["overall"], 3)
        self.assertEqual(current["mean"], Decimal("89.8") / 29)
        self.assertEqual((current["cells_below_3"], current["C_or_worse"]), (38, 14))

    def test_missing_cells_booleans_and_grade_disagreement(self):
        _, panel = archive("0.5.0")
        name = "codex_events"
        for value in (True, 5.0, -1, 0, 6, "2", None):
            tools = deepcopy(panel["tools"])
            tools[name]["dimensions"]["Purpose"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "dimensions"):
                measure(tools, panel["server_dimensions"])
        for key, value in (("score", True), ("score", 2.45), ("grade", "B")):
            with self.assertRaises(ValueError):
                measure({name: {**panel["tools"][name], key: value}}, panel["server_dimensions"])
        with self.assertRaises(ValueError):
            measure(panel["tools"], {"Completeness": 5})

    def test_spec_drift_new_rounding_and_both_archived_comparisons(self):
        _, panel = archive("0.5.0")
        for spec in ("2.0", None, "1.2"):
            result = compare(panel, spec=spec)
            self.assertEqual(result["status"], "unverified")
            self.assertEqual(result["calculated"]["half_up"]["codex_events"], 2.5)
        result = compare(panel, spec=None, archived=True)
        self.assertEqual(result["status"], "below target")
        self.assertEqual(result["delta_vs"]["0.4.0"]["metrics"]["overall"], Decimal("-0.2"))
        self.assertEqual(result["delta_vs"]["0.5.0"]["metrics"]["overall"], 0)
        for key, value in (("mean", 3.0), ("minimum", 2.4), ("overall_grade", "A"),
                           ("definition_quality", ["B", 2.8]), ("coherence", ["A", 3.6])):
            self.assertEqual(compare({**panel, key: value}, spec=None, archived=True)["status"], "unverified")

    def test_conjunctive_thresholds_and_aspirations(self):
        row = arithmetic()
        goals = decision([row], SUCCESSORS)
        self.assertTrue(goals["all_objectives_met"])
        self.assertEqual(sum(k.startswith("tool/") for k in goals["required"]), 18)
        self.assertEqual(len([k for k in goals["required"] if k.startswith("mean/")]), 6)
        self.assertEqual(len([k for k in goals["required"] if k.startswith("server/")]), 4)
        for label, target in goals["required"].items():
            if label.startswith("codex_") and not label.startswith("codex_evidence/"):
                continue
            with self.subTest(label):
                bound = Decimal(target)
                self.assertTrue(decision([{**row, label: bound}], SUCCESSORS)["met"])
                fail = bound + (1 if label in goals["maximums"] else -1)
                self.assertEqual(decision([{**row, label: fail}], SUCCESSORS)["missed"], {label: fail})
        row.update(overall=Decimal("3.8"))
        row["tool/codex_revert"] = Decimal("3.8")
        row["tool/codex_organize"] = Decimal("3.9")
        partial = decision([row], SUCCESSORS)
        self.assertTrue(partial["met"])
        self.assertFalse(partial["all_objectives_met"])
        self.assertEqual(len(partial["missed_aspirational"]), 3)
        row["server/Tool Count"] = 2
        self.assertFalse(decision([row], SUCCESSORS)["met"])

    def test_both_sides_of_each_split_and_retained_a(self):
        names = set().union(*SUCCESSORS.values())
        mapping = successors(names)
        for source in ("codex_events", "codex_settings", "codex_options"):
            self.assertEqual(set(mapping[source]), set(SUCCESSORS[source]))
        for name in ("codex_wait", "codex_configure_task", "codex_discover_options"):
            with self.assertRaisesRegex(ValueError, "successor"):
                successors(names - {name})
        row = arithmetic()
        row.update({"tool/" + n: 5 for n in names})
        row.update({n + "/" + k: 5 for n in names for k in DIMENSIONS})
        for name in ("wait", "read_events", "configure_task", "inspect_task", "discover_options"):
            key = "tool/codex_" + name
            self.assertIn(key, decision([{**row, key: Decimal("3.7")}], names)["missed"])
        weaker = {**row, "tool/codex_find_chats": Decimal("3.4")}
        self.assertIn("lowest/codex_find_chats", decision([row, row, weaker], names, local=True)["missed"])
        with self.assertRaises(ValueError):
            successors(t["name"] for t in control("0.5.0", "core")[0])

    def test_each_judge_must_calibrate_including_the_ten_c_boundary(self):
        first, second = synthetic_judge(), synthetic_judge()
        result = evaluate([first, second], SUCCESSORS, {})
        self.assertTrue(result["meets_numeric_gates"])
        weak = calibration(first)["recognized_C"]
        for run in second["v05-full"].values():
            run.update({"tool/" + name: Decimal("3.1") for name in weak[:4]})
        self.assertTrue(calibration(second)["calibrated"])
        for run in second["v05-full"].values():
            run["tool/" + weak[4]] = Decimal("3.1")
        self.assertFalse(evaluate([first, second], SUCCESSORS, {})["calibrated"])
        for low, high, valid in (("3", "3", False), ("3.1", "3.4", True), ("3.1", "3.5", False)):
            for run in first["v04-full"].values():
                run["overall"] = Decimal(high)
            for run in first["v05-full"].values():
                run["overall"] = Decimal(low)
            self.assertIs(calibration(first)["calibrated"], valid)
        del first["v04-full"][ORDERS[0]]
        with self.assertRaises(ValueError):
            calibration(first)

    def test_lowest_run_cross_judge_recurrence_and_median_margins(self):
        judges = [synthetic_judge(), synthetic_judge()]
        first = judges[0]["selected"]
        first[ORDERS[0]]["overall"] = Decimal("3.6")
        self.assertFalse(evaluate(judges, SUCCESSORS, {})["meets_numeric_gates"])
        first[ORDERS[0]]["overall"] = Decimal("3.7")
        self.assertTrue(evaluate(judges, SUCCESSORS, {})["meets_numeric_gates"])
        self.assertFalse(evaluate(judges, SUCCESSORS, {"codex_list": ["Annotation Contradiction"]})
                         ["meets_numeric_gates"])
        for judge in judges:
            judge["selected"][ORDERS[-1]]["tool/codex_evidence"] = Decimal("2.9")
        result = evaluate(judges, SUCCESSORS, {})
        self.assertEqual(result["repeated_C_or_worse"], ["codex_evidence"])
        self.assertFalse(result["meets_numeric_gates"])
        with self.assertRaises(ValueError):
            evaluate([judges[0]], SUCCESSORS, {})
        for run in first.values():
            run.update(overall=Decimal("3.5"), minimum=Decimal("3.4"))
        result = evaluate(judges, SUCCESSORS, {})["judges"][0]
        self.assertEqual(result["median_margin"], Decimal("0.3"))
        self.assertFalse(result["stable"])
        self.assertEqual(set(result["targets"]["missed"]), {"overall", "minimum"})
