"""Real local broker health, using only the fake Codex and throw-away state."""
import asyncio
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import chdir
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from codex_local_mcp.broker import _launch_broker, ensure_broker, read_health
from codex_local_mcp.config import load_config
from codex_local_mcp.diagnostics import diagnose
from codex_local_mcp.security import BridgeError
from tests.helpers import install_fake_codex, stop_test_broker, temp_root, write_config


class DoctorIPCTest(unittest.IsolatedAsyncioTestCase):
    async def test_health_ignores_fingerprint_for_diagnosis_and_never_starts_codex_by_default(self):
        with tempfile.TemporaryDirectory(prefix="dr-ipc-", dir=temp_root()) as directory:
            base = Path(directory).resolve()
            state = base / "state"
            state.mkdir(mode=0o700)
            binary = install_fake_codex(base)
            config_path = base / "config.toml"
            write_config(config_path, state, binary)
            with chdir(base), patch.dict(os.environ, {"CODEX_HOME": "home-a"}):
                config = load_config(str(config_path))
                try:
                    await asyncio.wait_for(ensure_broker(config), 20)
                    health = await asyncio.wait_for(read_health(replace(config, max_tasks=9)), 5)
                    self.assertEqual(health["fingerprint_inputs"]["max_tasks"], 4)
                    self.assertFalse(health["backend_alive"])
                    with patch.dict(os.environ, {"CODEX_HOME": str(base / "home-b"), "CODEX_PROFILE": "different-profile"}):
                        report = await asyncio.wait_for(diagnose(str(config_path)), 15)
                    self.assertIn("broker_environment_mismatch", {f["code"] for f in report["findings"]})
                    self.assertEqual(report["facts"]["broker"]["different_fingerprint_inputs"], ["codex_home"])
                    mismatch = next(f for f in report["findings"] if f["code"] == "broker_identity_mismatch")
                    self.assertIn("The differences are CODEX_HOME.", mismatch["message"])
                    self.assertFalse((await asyncio.wait_for(read_health(config), 5))["backend_alive"])
                    report = await asyncio.wait_for(diagnose(str(config_path), start_broker=True), 45)
                    self.assertIn("signin_ok", {f["code"] for f in report["findings"]})
                    self.assertTrue((await asyncio.wait_for(read_health(config), 5))["backend_alive"])
                    self.assertEqual(report["facts"]["database"]["counts"]["tasks"], 0)
                    self.assertNotIn("different-profile", json.dumps(report))
                finally:
                    await asyncio.wait_for(stop_test_broker(config), 20)

    async def test_launcher_collects_the_broker_exit_without_a_later_spawn(self):
        with tempfile.TemporaryDirectory(prefix="dr-reap-", dir=temp_root()) as directory:
            base = Path(directory).resolve()
            config_path = base / "config.toml"
            write_config(config_path, base / "state", install_fake_codex(base))
            config = load_config(str(config_path))
            processes = []
            popen = subprocess.Popen

            def launch(*args, **kwargs):
                child = popen(*args, **kwargs)
                processes.append(child)
                return child

            try:
                with patch("codex_local_mcp.broker.subprocess.Popen", launch):
                    started = await asyncio.wait_for(ensure_broker(config), 20)
                    existing = await asyncio.wait_for(ensure_broker(config), 5)
                child, = processes
                self.assertEqual(started["pid"], child.pid)
                self.assertEqual(existing["pid"], child.pid)
                self.assertIsNone(child.returncode)
            finally:
                await asyncio.wait_for(stop_test_broker(config), 20)
            # Calling poll() or wait() here would consume the status ourselves.
            async with asyncio.timeout(5):
                while child.returncode is None:
                    await asyncio.sleep(0.01)
            self.assertEqual(child.returncode, 0)

    def test_unavailable_waiter_prevents_broker_start(self):
        with (patch("threading.Thread.start", side_effect=RuntimeError("no thread available")),
              patch("subprocess.Popen") as spawn, self.assertRaises(BridgeError) as caught):
            _launch_broker(["unused"])
        spawn.assert_not_called()
        self.assertEqual(caught.exception.code, "transport_unavailable")
        self.assertFalse(caught.exception.uncertain)
        self.assertTrue(caught.exception.retryable)
