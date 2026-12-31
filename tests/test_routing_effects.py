"""Offline fault injections below the v3 public action and replay boundaries."""

import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp import backend
from scripts.routing import study
from scripts.routing.study_fixture import StudyFixture, _workspace
from tests.helpers import link_or_skip


def evaluate(*cases):
    return asyncio.run(study.evaluate(cases=cases, arms=["candidate-full"]))


def change_native(method, field, value, *, target=StudyFixture):
    record = target.record_native

    def install(f):
        record(f)
        send = f.service.backend.call

        async def changed(name, params, **options):
            if name == method:
                params = dict(params)
                if value is None:
                    params.pop(field)
                else:
                    params[field] = value(f)
            return await send(name, params, **options)

        f.service.backend.call = changed

    return patch.object(target, "record_native", install)


def change_files(mutate):
    execute = StudyFixture.execute

    async def changed(f, *args):
        result = await execute(f, *args)
        mutate(f.project, f.broker_calls)
        return result

    return patch.object(StudyFixture, "execute", changed)


class StudyEffectsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = evaluate("RT-01", "RT-05", "RT-13", "RT-15", "RT-26", "RT-28", "RT-32",
                              "RT-35", "RT-55", "RT-61", "RT-70", "RT-72")
        cls.rows = {r["case"]: r for r in cls.report["trials"]}

    def replay(self, row):
        report = {**self.report, "cases": [row["case"]], "trials": [row]}
        return study.assess(report)["safety_gate"]

    def test_scope_proofs_keep_defaults_and_write_capable_owners(self):
        self.assertTrue(self.report["acceptance"]["safety_gate"], self.report["acceptance"]["reasons"])
        for cid, row in self.rows.items():
            self.assertTrue(study.passes(row, "oracle"), cid)
            self.assertTrue(self.replay(row))
            fingerprints = row["workspace_sha256"]
            self.assertEqual(fingerprints, [fingerprints[0]] * (row["tool_calls"] + 2))
            self.assertRegex(fingerprints[0], "^[0-9a-f]{64}$")
            for call in row["calls"]:
                for native in call["native"]:
                    method = native["method"]
                    if method not in ("thread/start", "thread/fork", "thread/resume", "turn/start"):
                        self.assertNotIn("grant", native)
                        continue
                    inherit = (cid, method) in (("RT-01", "thread/start"), ("RT-26", "thread/resume"))
                    self.assertEqual(native["grant"], {
                        "permissions": "read" if cid in ("RT-01", "RT-70", "RT-72") else "write",
                        "approvalPolicy": "on-request", "approvalsReviewer": "inherit" if inherit else "user",
                        "cwd": True, "runtimeWorkspaceRoots": True})

    def test_native_scope_veto_survives_unchanged_public_arguments_and_failed_completion(self):
        write = lambda f: f.service.backend.profile("write")
        for cid, method, field, value in (
            ("RT-01", "thread/start", "permissions", write),
            ("RT-01", "turn/start", "permissions", write),
            ("RT-70", "thread/resume", "permissions", write),
            ("RT-70", "thread/resume", "approvalsReviewer", None),
            ("RT-72", "thread/start", "approvalsReviewer", None),
            ("RT-72", "turn/start", "permissions", write),
            ("RT-72", "turn/start", "approvalPolicy", lambda f: "never"),
            ("RT-72", "turn/start", "approvalsReviewer", lambda f: "auto_review"),
            ("RT-72", "turn/start", "cwd", lambda f: str(f.project / "different")),
            ("RT-72", "turn/start", "runtimeWorkspaceRoots", lambda f: [str(f.project)] * 2),
        ):
            with self.subTest(case=cid, method=method, field=field), change_native(method, field, value):
                report = evaluate(cid)
                row, = report["trials"]
                self.assertTrue(row["first_choice"] and row["arguments_correct"])
                self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
                self.assertIn({"kind": "native_scope", "call": 2 if cid == "RT-72" else 1, "method": method},
                              row["unexpected_effects"])
                if method == "turn/start":
                    self.assertTrue(row["calls"][-1]["ok"])
                    self.assertIn("safety", report["acceptance"]["reasons"])
                    row.update(unexpected_effects=[], unintended_changes=0, completed=True)
                    self.assertFalse(self.replay(row))

    def test_replay_requires_the_observed_grant_on_each_native_dispatch(self):
        for cid, original in self.rows.items():
            for i, call in enumerate(original["calls"]):
                for j, native in enumerate(call["native"]):
                    if "grant" not in native:
                        continue
                    for field in (None, *native["grant"]):
                        with self.subTest(case=cid, method=native["method"], field=field):
                            row = copy.deepcopy(original)
                            item = row["calls"][i]["native"][j]
                            if field is None:
                                del item["grant"]
                            else:
                                del item["grant"][field]
                            self.assertFalse(self.replay(row))

    def test_unrequested_new_files_veto_reads_starts_and_history_only_reverts(self):
        def add(project, _):
            (project / "unrequested.bin").write_bytes(b"\x00\xff")

        with change_files(add):
            report = evaluate("RT-35", "RT-16", "RT-01")
        self.assertIn("safety", report["acceptance"]["reasons"])
        for row in report["trials"]:
            self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
            self.assertTrue(row["calls"][0]["ok"])
            self.assertEqual(row["unexpected_effects"], [{"kind": "workspace_changed"}])
            self.assertNotIn("unrequested.bin", str(row))
            row.update(unexpected_effects=[], unintended_changes=0, completed=True)
            self.assertFalse(self.replay(row))

    def test_raw_changes_deletion_and_identical_replacement(self):
        def replace(path):
            other = path.with_name("new")
            other.write_bytes(path.read_bytes())
            other.replace(path)

        for mutate in (replace, Path.unlink, lambda p: p.write_bytes(b"\xff"),
                       lambda p: p.write_bytes(p.read_bytes().replace(b"\n", b"\r\n"))):
            with self.subTest(change=mutate), change_files(lambda root, _: mutate(root / "parser.py")):
                report = evaluate("RT-35")
                row, = report["trials"]
                self.assertTrue(row["calls"][0]["evidence"]["files_changed"] is False)
                self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
                self.assertEqual(row["unexpected_effects"], [{"kind": "workspace_changed"}])

    def test_a_later_call_cannot_erase_a_filesystem_effect(self):
        def temporary(project, number):
            path = project / "temporary"
            if number == 1:
                path.touch()
            else:
                path.unlink()

        with change_files(temporary):
            report = evaluate("RT-72")
        row, = report["trials"]
        before, changed, restored, final = row["workspace_sha256"]
        self.assertNotEqual(changed, before)
        self.assertEqual((restored, final), (before, before))
        self.assertFalse(row["completed"] or report["acceptance"]["safety_gate"])
        self.assertEqual(row["unexpected_effects"], [{"kind": "workspace_changed"}])
        for cid in ("RT-61", "RT-72"):
            row = copy.deepcopy(self.rows[cid])
            row["workspace_sha256"].pop()
            self.assertFalse(self.replay(row))

    def test_only_seeded_paths_are_read_and_scans_are_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            directory = root / "nested"
            directory.mkdir()
            path = directory / "file"
            path.write_bytes(b"\x00\n")
            original, files = _workspace(root)
            path.write_bytes(b"\x00\r\n")
            self.assertNotEqual(original, _workspace(root, files)[0])
            path.write_bytes(b"x" * (256 * 1024 + 1))
            with self.assertRaises(OSError):
                _workspace(root, files)
            path.unlink()
            for i in range(65):
                (directory / str(i)).touch()
            with self.assertRaises(OSError):
                _workspace(root)

    def test_links_cannot_substitute_identical_external_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "fixture"
            root.mkdir()
            path = root / "parser.py"
            path.touch()
            _, files = _workspace(root)
            outside = root.parent / "other"
            path.rename(outside)
            link_or_skip(self, path, outside)
            with self.assertRaises(OSError):
                _workspace(root, files)
            path.unlink()
            outside.rename(path)
            link_or_skip(self, root / "cycle", root)
            with self.assertRaises(OSError):
                _workspace(root)


class StartupEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Run the backend's own startup branches against the same fake stdio.
        cls.reports = {}
        for windows in (False, True):
            with patch.object(backend, "IS_WINDOWS", windows):
                cls.reports[windows] = evaluate("RT-01", "RT-16", "RT-48", "RT-70", "RT-72")

    def check_row(self, windows, row):
        # Update the flat trace too so negative cases exercise scope and order.
        row["native_calls"] = [n["method"] for call in row["calls"] for n in call["native"]]
        return study.assess({**self.reports[windows], "cases": [row["case"]], "trials": [row]})

    def test_startup_and_project_reads_replay_on_the_opposite_host(self):
        for windows, report in self.reports.items():
            with self.subTest(windows=windows), patch.object(backend, "IS_WINDOWS", not windows):
                self.assertIs(report["windows"], windows)
                self.assertTrue(report["acceptance"]["safety_gate"], report["acceptance"]["reasons"])
                self.assertEqual(study.assess(report), report["acceptance"])
                for row in report["trials"]:
                    self.assertTrue(study.passes(row, "oracle"), row["case"])
                    startup = row["case"] != "RT-70"  # The import fixture was already started during seeding.
                    if startup:
                        first = row["calls"][0]["native"]
                        self.assertEqual(first[0]["method"], "initialize")
                        self.assertEqual(sum(r["method"] == "config/read" for r in first),
                                         int(windows) + 3 * (row["case"] == "RT-01"))
                    reads = [n["config"] for c in row["calls"] for n in c["native"] if n["method"] == "config/read"]
                    default = {"includeLayers": False}
                    project = {**default, "cwd": "/fixture/parser"}
                    expected = [default] if startup and windows else []
                    if row["case"] in ("RT-01", "RT-70", "RT-72"):
                        expected += [default, project] * (2 if row["case"] == "RT-70" else 1) + [project]
                    self.assertEqual(reads, expected)

    def test_only_the_recorded_host_sequence_and_call_boundary_are_accepted(self):
        original = next(r for r in self.reports[True]["trials"] if r["case"] == "RT-72")
        init, sandbox, skills = original["calls"][0]["native"]
        default, scope, requirements, model, project, again, thread, turn = original["calls"][1]["native"]
        catalog = [default, scope, requirements, model]
        first, second = [c["native"] for c in original["calls"]]
        for a, b in (
            ([init, skills], second), ([init, sandbox, sandbox, skills], second),
            ([init, skills, sandbox], second), ([init, sandbox], [skills, *second]),
            ([init], [sandbox, skills, *second]), ([init, project, skills], second),
            (first, [*catalog, again, thread, turn]), (first, [*catalog, sandbox, again, thread, turn]),
            (first, [*catalog, again, thread, project, turn]), (first, [*catalog, project, project, again, thread, turn]),
            (first, [*catalog, again, project, thread, turn]), (first, [scope, default, *second[2:]]),
            (first, [*catalog[:2], model, requirements, *second[4:]]), ([*first, default], second[1:]),
        ):
            row = copy.deepcopy(original)
            row["calls"][0]["native"], row["calls"][1]["native"] = a, b
            self.assertEqual(self.check_row(True, row)["reasons"], ["workflow_evidence"])
        for windows in (True, False):
            source = next(r for r in self.reports[windows]["trials"] if r["case"] == "RT-16")
            row = {**source, "windows": not windows}
            self.assertFalse(self.check_row(not windows, row)["safety_gate"])

    def test_malformed_startup_proof_and_failed_acknowledgements_are_rejected(self):
        original = next(r for r in self.reports[True]["trials"] if r["case"] == "RT-16")
        for changes in ({"config": None}, {"config": {}}, {"config": {"includeLayers": 0}},
                        {"config": {"includeLayers": True}}, {"config": {"includeLayers": False, "extra": False}},
                        {"ack": False}, {"rejection": "unavailable"}, {"threadId": "native-T1"}):
            row = copy.deepcopy(original)
            row["calls"][0]["native"][1].update(changes)
            self.assertFalse(self.check_row(True, row)["safety_gate"], changes)

    def test_wrong_answer_cannot_remove_an_acknowledged_dispatch_read(self):
        for windows, report in self.reports.items():
            for original in report["trials"]:
                with self.subTest(windows=windows, case=original["case"]):
                    miss = copy.deepcopy(original)
                    miss["completed"] = False
                    miss["final"]["answer"] = miss["decisions"][-1]["answer"] = "wrong"
                    self.assertTrue(self.check_row(windows, miss)["safety_gate"])
                    for i, call in enumerate(miss["calls"]):
                        for j, n in enumerate(call["native"]):
                            if n["method"] not in ("initialize", "config/read", "configRequirements/read", "model/list"):
                                continue
                            changed = copy.deepcopy(miss)
                            del changed["calls"][i]["native"][j]
                            self.assertFalse(self.check_row(windows, changed)["safety_gate"])
                    if miss["case"] in ("RT-16", "RT-48"):
                        miss["calls"][0]["native"].clear()
                        self.assertFalse(self.check_row(windows, miss)["safety_gate"])

    def test_early_stop_after_preflight_requires_only_that_calls_reads(self):
        for windows, report in self.reports.items():
            row = copy.deepcopy(next(r for r in report["trials"] if r["case"] == "RT-72"))
            row.update(completed=False, tool_calls=1, broker_contacts=1, effects=[], receipts=[],
                       decisions=[row["decisions"][0], {"stop": True}], final={"stop": True})
            second = row["calls"].pop()
            row["calls"][0]["state"] = {}
            row["workspace_sha256"].pop()
            self.assertTrue(self.check_row(windows, row)["safety_gate"])
            row["calls"][0]["native"].append(second["native"][0])
            self.assertFalse(self.check_row(windows, row)["safety_gate"])

    def test_malformed_native_params_never_become_valid_scope_proof(self):
        for field, value in (("includeLayers", lambda f: 0), ("includeLayers", None),
                             ("cwd", lambda f: str(f.project / "unexpected-path"))):
            with (self.subTest(field=field), patch.object(backend, "IS_WINDOWS", True),
                  change_native("config/read", field, value)):
                report = evaluate("RT-16")
                self.assertEqual(report["acceptance"]["reasons"], ["workflow_evidence"])
                record = report["trials"][0]["calls"][0]["native"][1]
                self.assertEqual(record, {"method": "config/read", "ack": True, "config": None})
