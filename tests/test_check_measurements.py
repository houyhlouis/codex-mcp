"""Offline checks for release-bound benchmarks. No sign-off timings or native client."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import check_measurements as measure
from scripts.quality.scores import ARCHIVE, canonical, digest, parse, read
from tests.test_result_contract import Draft202012Validator


def timed(value=100.0):
    return {**measure.benchmark_metrics.latency([value] * 101), "largest_decode_bytes": 100, "response_bytes": 10,
            "total_decoded_bytes": 100, "vm_steps": 10, "sql_statements": 2, "python_peak_bytes": 1000,
            "ids_sha256": digest(b"page"), "ids": ["R0"], "total": 16}


def worker(version):
    meta = {"version": version, "python": platform.python_version()}
    db = {**meta, "sqlite": sqlite3.sqlite_version, "samples": 101}
    frontend = {**meta, "platform": platform.system(),
                "large_replies": {"active_requests": 12, "wire_sha256": digest(b"replies"), "queued_bytes_peak": 100,
                                  "queued_bytes_limit": 2 ** 26, "python_peak_bytes": 1000},
                "control_to_mock_dispatch": {"active_polls": 8, **timed()},
                "serialization": {"text_fallback": timed(), "frame_encoding": timed()}}
    evidence = {**db, "retained_handles": 1024, "history_pinned_to_original": True, "handle_pinned_to_original": True,
                "first_reply_sha256": measure.FIRST_REPLY, "result_sha256": measure.F19["result_sha256"],
                "first": timed(), "late": timed(), "first_after_reopen": timed(), "rebuild": timed(),
                "terminal_poll": timed(), "poll_after_1024_active_revisions": timed(),
                "rebuild_cpu": {"range_scan": timed(), "digest_check": timed()}}
    pages = {**db, "source_sha256": {}, "historical_tasks": 10000, "retained_handles": 1024, "start_position": 9500,
             "codex_list": timed(), "codex_events": timed(),
             "codex_subagents_1": timed(), "codex_subagents_50": timed()}
    for n in (1, 64):
        pages[f"pending_{n}_projects"] = {"pending": 4096, "projects": n, "tasks": 256, "requests_limit": 5,
            **{k: timed() for k in ("global", "global_exact", "exact", "exact_batch", "root", "subtree",
                                     "overlapping_batch", "after_write")}}
    pages["pending_64_projects"]["inaccessible"] = timed()
    return {"frontend": frontend, "evidence": evidence, "pages": pages}


class MeasurementTest(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.binary = self.base / "codex"
        self.binary.write_bytes(b"fixture codex")
        self.enterContext(patch.dict(measure.RELEASE["capture"], client_binary_sha256=digest(self.binary.read_bytes())))
        self.trees = {arm: self.base for arm in measure.ARMS}

    def test_all_timings_and_allocations_are_required_and_budgets_are_recomputed(self):
        old, new = worker("0.5.0"), worker(measure.release_artifacts.RELEASE)
        report = {"baseline": old, "candidate": new, "checks": measure.paired.checks(old, new, 101)}
        self.assertEqual(measure._performance(self.trees, report, 101)[1], [])
        for corrupt in (lambda d: d["pages"]["pending_64_projects"].pop("inaccessible"),
                        lambda d: d["evidence"]["first"]["elapsed_us"].pop(),
                        lambda d: d["evidence"]["late"].update(p95_us=1000),
                        lambda d: d["evidence"]["rebuild"].pop("python_peak_bytes"),
                        lambda d: d["evidence"].update(handle_pinned_to_original="yes"),
                        lambda d: d["pages"]["codex_subagents_50"].update(sql_statements=-1),
                        lambda d: d["frontend"]["large_replies"].update(python_peak_bytes=True),
                        lambda d: d["pages"].update(source_sha256={"stale": digest(b"stale")})):
            changed = deepcopy(report)
            corrupt(changed["candidate"])
            with self.subTest(corrupt=corrupt), self.assertRaises((ValueError, KeyError)):
                measure._performance(self.trees, changed, 101)

        new["frontend"]["control_to_mock_dispatch"].update(timed(1000.0))
        new["frontend"]["large_replies"].update(python_peak_bytes=1101)
        new["pages"]["codex_list"].update(vm_steps=201)
        new["evidence"]["late"].update(timed(10101.0))
        new["evidence"]["first_reply_sha256"] = old["evidence"]["first_reply_sha256"] = digest(b"wrong")
        with self.assertRaises(ValueError):
            measure._performance(self.trees, report, 101)  # Forged pass bits
        report["checks"] = measure.paired.checks(old, new, 101)
        self.assertCountEqual(measure._performance(self.trees, report, 101)[1],
                              ["dispatch", "allocation", "list", "late/p50", "late/p95", "first_reply_sha256"])

    def test_fresh_output_then_replay_with_separately_retained_pin(self):
        directory = self.base / "measurements"
        source = {"revision": "a" * 40, "tree": "b" * 40, "source_sha256": measure.catalog.source_digest(measure.ROOT)}
        identity = {**source, "wheel_sha256": digest(b"wheel")}
        args = SimpleNamespace(directory=directory, codex=self.binary, command="run", samples=101,
                               baseline=measure.ROOT, artifacts=self.base / "artifacts", counter=None)
        self.enterContext(patch.object(measure.release_artifacts, "verify", return_value=identity))
        self.enterContext(patch.object(measure.release_artifacts, "checkout", return_value=source))
        self.enterContext(patch.object(measure.catalog, "verify_release", return_value=measure.RELEASE["revision"]))
        inputs = measure._inputs(identity, {k: measure.ROOT for k in measure.ARMS}, self.binary)

        async def collect(options, *, origin):
            self.assertEqual(origin, inputs[0]["origin"])
            delivery = options.output.name == "catalog"
            if delivery:
                options.output.mkdir()
            path = options.output / "report.json" if delivery else options.output
            path.write_bytes(canonical({**inputs[0 if delivery else 1], "samples": 101, "private": "secret"}))

        self.enterContext(patch.object(measure.catalog, "benchmark", collect))
        self.enterContext(patch.object(measure.paired, "run", collect))
        self.enterContext(patch.object(measure, "_discovery", side_effect=lambda *a: ({}, [], [])))
        self.enterContext(patch.object(measure, "_performance", return_value=({}, [])))
        result = measure.execute(args)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["formal_cost_gate"], "open")
        self.assertIsNone(result["projected_tokens"])
        self.assertIsNone(result["provider_usage"])
        self.assertNotIn(b"secret", canonical(result))
        with self.assertRaises(FileExistsError):
            measure.execute(args)
        args.command, args.sha256 = "verify", result["summary_sha256"]
        self.assertEqual(result, measure.execute(args))
        with (patch.dict(identity, revision="c" * 40), patch.dict(source, revision="c" * 40),
              self.assertRaises(ValueError)):
            measure.execute(args)  # Empty commit, identical code and tree
        for field in ("wheel_sha256", "tree", "source_sha256"):
            with (self.subTest(field=field), patch.dict(identity, {field: digest(b"wrong")}),
                  self.assertRaises(ValueError)):
                measure.execute(args)
        path = directory / "paired.json"
        original = read(path)
        for field in ("harness_sha256", "source_sha256", "origin", "baseline_revision", "samples", "private"):
            path.write_bytes(canonical({**original, field: "stale"}))
            with self.subTest(field=field), self.assertRaises(ValueError):
                measure.execute(args)
        path.write_bytes(canonical(original))
        self.binary.write_bytes(b"different")
        with self.assertRaisesRegex(ValueError, "Codex binary"):
            measure.execute(args)
        args.sha256 = digest(b"wrong")
        with self.assertRaisesRegex(ValueError, "Digest mismatch"):
            measure.execute(args)

    @unittest.skipUnless(Draft202012Validator, "Optional development dependency: jsonschema")
    def test_discovery_revalidates_raw_frames_projections_and_samples(self):
        profile, version = "full", measure.catalog.MODERN
        key = f"{profile}-{version}"
        wire = (ARCHIVE / "wire-full.json").read_bytes()
        client = (ARCHIVE / "client-full.json").read_bytes()
        instructions = (ARCHIVE / "instructions-full.txt").read_bytes()
        hello = canonical({"result": {"instructions": instructions.decode()}})
        pins = {"instructions_sha256": digest(instructions), "revisions": {version: {
            "hello_sha256": digest(hello), "frame_sha256": digest(wire), "hello_frame_sha256": digest(hello),
            "stdio_frame_sha256": digest(wire)}}}
        identity = {"profiles": {profile: pins}}
        rows = {}
        projections = {}
        for arm in measure.ARMS:
            folder = self.base / arm
            folder.mkdir()
            for name, raw in ((f"hello-{key}.json", hello), (f"wire-{key}.json", wire),
                              ("client-full.json", client), ("instructions-full.txt", instructions)):
                (folder / name).write_bytes(raw)
            times, peaks = [1000] * 101, [100000] * 101
            rows[arm] = {**measure.catalog.check_frame(wire, profile, version, baseline=arm == "baseline"),
                         **measure.catalog.statistics_for(times, peaks), "hello_sha256": digest(hello),
                         "hello_bytes": len(hello), "instructions_sha256": digest(instructions),
                         "instructions_bytes": len(instructions), "elapsed_ns": times, "traced_bytes": peaks}
            projections[arm + "-full"] = {"tools": 29, "bytes": len(client), "sha256": digest(client),
                                           "instructions_present": [True, True]}
        rows.update(measure.catalog.margins(rows))
        report = {"pairs": {key: rows}, "projections": projections, "outside_margins": []}
        self.enterContext(patch.object(measure.catalog, "PROFILES", (profile,)))
        self.enterContext(patch.object(measure.catalog, "VERSIONS", (version,)))
        self.enterContext(patch.object(measure, "read", lambda path: identity["profiles"]
                                      if path.name == "measurements.json" else read(path)))

        def replay():
            return measure._discovery(self.base, report, identity, 101)

        summary, texts, failures = replay()
        self.assertEqual(summary["candidate-full"]["discovery"]["frame_sha256"], digest(wire))
        self.assertEqual(texts, [client.decode(), instructions.decode()] * 2)
        self.assertFalse(failures)
        for key, value in (("elapsed_ns", [1] * 100), ("p95_ms", 0.0), ("traced_bytes", [110001] * 101),
                           ("frame_sha256", digest(b"wrong")), ("python_peak_bytes", 1)):
            with patch.dict(rows["baseline"], {key: value}), self.assertRaises(ValueError):
                replay()
        for name in ("client-full.json", "instructions-full.txt",
                     f"wire-full-{version}.json", f"hello-full-{version}.json"):
            path = self.base / "baseline" / name
            data = path.read_bytes()
            path.write_bytes(data + b" ")
            with self.subTest(file=name), self.assertRaises(ValueError):
                replay()
            path.write_bytes(data)

    def test_optional_counter_requires_separate_exact_strings_and_archived_counts(self):
        texts = ["[]", "hello\n", "[1]", "hello"] * 2
        counts = [6209, 1356, 7251, 595, 3383, 965, 3944, 482]
        self.enterContext(patch.dict(measure.os.environ, TIKTOKEN_CACHE_DIR=str(self.base)))
        with patch.object(subprocess, "check_output", return_value=canonical(counts)) as counter:
            self.assertIsNone(measure._tokens(None, texts))
            counter.assert_not_called()
            result = measure._tokens(self.binary, texts)
            self.assertEqual(parse(counter.call_args.kwargs["input"]), texts)
            self.assertEqual([result[p]["delta"] for p in measure.catalog.PROFILES], [281, 78])
            counter.return_value = canonical([1] * len(counts))
            with self.assertRaisesRegex(ValueError, "Historical"):
                measure._tokens(self.binary, texts)
        with self.assertRaisesRegex(measure.InvalidMeasurement, "TIKTOKEN_CACHE_DIR"):
            measure._tokens(Path(measure.sys.executable), texts)

    def test_counter_uses_only_digest_checked_vocabulary_without_cache_miss_fallback(self):
        data = b"fixture vocabulary"
        fetch = Mock(side_effect=AssertionError("Unexpected online fallback"))
        loader = SimpleNamespace(read_file_cached=fetch)
        tokenizer = SimpleNamespace(__version__="0.12.0", load=loader,
                                    Encoding=lambda **kw: SimpleNamespace(encode=lambda text: text.encode()))

        def encoding():
            self.assertEqual(loader.read_file_cached("fixture"), data)
            return {}

        modules = {"tiktoken": tokenizer, "tiktoken.load": loader,
                   "tiktoken_ext.openai_public": SimpleNamespace(o200k_base=encoding)}
        self.enterContext(patch.dict(measure.sys.modules, modules))
        self.enterContext(patch.dict(measure.os.environ, TIKTOKEN_CACHE_DIR=str(self.base)))
        self.enterContext(patch.object(measure, "BPE_SHA256", digest(data)))
        cache = self.base / measure.CACHE_KEY
        cache.write_bytes(b"wrong")
        with self.assertRaises(measure.InvalidMeasurement):
            measure._encode()
        cache.write_bytes(data)
        source = SimpleNamespace(buffer=io.BytesIO(canonical(["[]", "raw\n"])))
        with patch.object(measure.sys, "stdin", source), redirect_stdout(io.StringIO()) as stdout:
            measure._encode()
        self.assertEqual(parse(stdout.getvalue()), [2, 4])
        fetch.assert_not_called()

    def test_cli_rejects_short_runs_and_does_not_echo_private_inputs(self):
        args = ["run", "/private/secret", "folder", "--baseline", "old", "--codex", "path"]
        with patch.object(measure.release_artifacts, "verify", side_effect=ValueError("private secret")) as verify:
            for n in (100, 101):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(measure.main([*args, "--samples", str(n)]), 2)
                self.assertEqual(json.loads(output.getvalue())["status"], "invalid")
                self.assertNotIn("secret", output.getvalue())
            verify.assert_called_once()
