"""The Windows job requires a complete uninterrupted, pinned transcript run."""

import io
import json
import sys
import tempfile
import unittest
from collections import Counter
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import stress_native_wire as stress


class WireStressTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.report = Path(self.enterContext(tempfile.TemporaryDirectory())) / "stress.json"
        self.fixture = stress.expected_wire(windows=sys.platform == "win32")
        self.enterContext(redirect_stdout(io.StringIO()))
        self.orders = []

    async def capture(self, *, order, diagnostics):
        self.orders.append(order)
        diagnostics["slowest_callback_ms"] = 2
        return self.fixture

    def test_windows_adds_only_the_sandbox_read_at_start_and_both_reconnects(self):
        def frames(wire):
            ids = []
            for frame in wire["messages"]:
                message = frame["message"]
                if frame["direction"] == "outbound" and "method" in message and "id" in message:
                    ids.append(message.pop("id"))
            self.assertEqual(ids, list(range(1, len(ids) + 1)))
            return Counter(json.dumps(frame, sort_keys=True) for frame in wire["messages"])

        posix = json.loads(stress.FIXTURE.read_bytes())
        self.assertEqual(stress.expected_wire(windows=False), posix)
        expected = frames(posix)
        for flow in ("initialize", "interrupt-and-recovery", "crash-and-stored-recovery"):
            check = {"flow": flow, "direction": "outbound",
                     "message": {"method": "config/read", "params": {"includeLayers": False}}}
            expected[json.dumps(check, sort_keys=True)] += 1
        self.assertEqual(frames(stress.expected_wire(windows=True)), expected)

    async def test_windows_branch_matches_prediction_on_every_host(self):
        with patch("codex_local_mcp.backend.IS_WINDOWS", True):
            wire = await stress.capture_native_wire(order="ack-first")
        self.assertEqual(wire, stress.expected_wire(windows=True))

    async def test_missing_global_read_cannot_duplicate_a_project_read_or_lose_the_report(self):
        fixture = stress.expected_wire(windows=False)
        fixture["messages"] = [frame for frame in fixture["messages"] if not (
            frame["flow"] == "initialize" and frame["message"].get("method") == "config/read"
            and frame["message"]["params"] == {"includeLayers": False})]
        path = self.report.with_name("fixture.json")
        path.write_text(json.dumps(fixture), encoding="utf-8")
        with (patch.object(stress, "FIXTURE", path), patch.object(stress, "sys", platform="win32", version=sys.version),
              patch.object(stress, "capture_native_wire", self.capture), self.assertRaisesRegex(ValueError, "global")):
            await stress.stress(self.report)
        self.assertEqual(self.orders, [])
        report = json.loads(self.report.read_bytes())
        self.assertEqual((report["completed"], report["captures"]), (0, []))
        self.assertEqual(report["failure"], {"number": 0, "kind": "ValueError", "snapshot": {"phase": "expected_wire"}})
        with self.assertRaises(ValueError):
            stress.verify(self.report)

    async def test_require_exact_count_order_and_digest(self):
        with patch.object(stress, "capture_native_wire", self.capture):
            await stress.stress(self.report)
        self.assertEqual(self.orders, ["event-first", "ack-first"] * 25)
        valid = self.report.read_text(encoding="utf-8")
        for mutation in ("missing", "short", "extra", "truncated", "order", "digest", "failure"):
            with self.subTest(mutation=mutation):
                report = json.loads(valid)
                if mutation == "missing":
                    del report["completed"]
                elif mutation in ("short", "extra"):
                    report["completed"] = 49 if mutation == "short" else 51
                elif mutation == "truncated":
                    report["captures"].pop()
                elif mutation == "failure":
                    report["failure"] = {}
                else:
                    report["captures"][1]["order" if mutation == "order" else "sha256"] = "invalid"
                self.report.write_text(json.dumps(report), encoding="utf-8")
                with self.assertRaises((ValueError, KeyError)):
                    stress.verify(self.report)

    async def test_first_failure_preserves_diagnostics_and_ends_the_run(self):
        async def fail(**kwargs):
            result = await self.capture(**kwargs)
            if len(self.orders) == 3:
                kwargs["diagnostics"]["phase"] = "review/start"
                raise TimeoutError("sensitive payload")
            return result
        with patch.object(stress, "capture_native_wire", fail), self.assertRaises(TimeoutError):
            await stress.stress(self.report)
        self.assertEqual(len(self.orders), 3)
        saved = self.report.read_text(encoding="utf-8")
        self.assertNotIn("sensitive payload", saved)
        report = json.loads(saved)
        self.assertEqual(report["completed"], 2)
        self.assertEqual(report["failure"]["snapshot"]["phase"], "review/start")
        with self.assertRaises(ValueError):
            stress.verify(self.report)

    async def test_fixture_drift_fails_even_on_the_first_capture(self):
        self.fixture["messages"].pop()
        with patch.object(stress, "capture_native_wire", self.capture), self.assertRaisesRegex(ValueError, "pinned"):
            await stress.stress(self.report)
        self.assertEqual(len(self.orders), 1)

    def test_windows_ci_retains_every_attempt_and_requires_both_interpreters(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text(encoding="utf-8")
        job = workflow.split("\n  windows-wire:\n", 1)[1].split("\n\n  ", 1)[0]
        self.assertIn("runs-on: windows-latest", job)
        self.assertIn("python: ['3.11', '3.14']", job)
        self.assertNotIn("continue-on-error", job)
        self.assertIn("fail-fast: false", job)
        command = "python -m scripts.stress_native_wire --report native-wire-stress.json"
        self.assertIn(command + "\n", job)
        self.assertIn(command + " --verify", job)
        self.assertIn("if: always()", job)
        self.assertIn("actions/upload-artifact", job)
        self.assertIn("github.run_attempt", job)
        self.assertIn("if-no-files-found: error", job)
