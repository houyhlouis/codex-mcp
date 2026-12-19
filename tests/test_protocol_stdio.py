"""Exercise real pipes with a synthetic child and no installed Codex."""

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import protocol_stdio as stdio


PRELUDE = """
import json, os, sys, time
from pathlib import Path

def emit(value):
    print(json.dumps(value), flush=True)

assert sys.argv[1:4] == ["app-server", "--listen", "stdio://"]
assert all(key == "-c" for key in sys.argv[4::2])
overrides = set(sys.argv[5::2])
assert {'cli_auth_credentials_store="file"', "analytics.enabled=false",
        "check_for_update_on_startup=false", "features.apps=false", "features.plugins=false",
        'web_search="disabled"', 'sandbox_mode="read-only"'} == overrides
assert not ({"OPENAI_API_KEY", "CODEX_PROFILE", "ANY_SENTINEL", "CODEX_API_KEY"} & os.environ.keys())
for key in ("HOME", "CODEX_HOME", "TMPDIR", "TEMP", "TMP", "USERPROFILE"):
    directory = Path(os.environ[key])
    assert directory.is_relative_to(Path.cwd().resolve())
    assert not list(directory.iterdir())
print("stderr-sentinel", file=sys.stderr)
request = json.loads(input())
assert request["method"] == "initialize" and request["id"] == 1
assert request["params"]["capabilities"]["experimentalApi"] is True
"""
ACK = """
emit({"id": 1, "result": {"codexHome": os.environ["CODEX_HOME"], "userAgent": "agent",
                         "platformFamily": "unix", "platformOs": "linux"}})
assert json.loads(input()) == {"method": "initialized", "params": {}}
assert json.loads(input()) == {"id": 2, "method": "config/read", "params": {"includeLayers": False}}
"""
CONFIG = """
emit({"id": 2, "result": {"config": {"sandbox_mode": "read-only", "analytics": {"enabled": False},
                                     "secret": "config-sentinel"}, "origins": {}}})
assert not sys.stdin.read()
"""


class StdioProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.child = self.root / "fixture.py"
        self.enterContext(patch.dict(os.environ, HOME=str(self.root), CODEX_HOME=str(self.root),
                                     ANY_SENTINEL="test", CODEX_PROFILE="test", OPENAI_API_KEY="test", CODEX_API_KEY="test"))
        (self.root / "auth.json").write_text("caller-sentinel")

    async def probe(self, body, *, timeout=5, block_write=False):
        self.child.write_text(PRELUDE + body, encoding="utf-8")
        report = stdio.smoke_report(True)
        spawn = asyncio.create_subprocess_exec
        self.validated = []
        self.process = None

        async def launch(*args, **kwargs):
            self.directory = Path(kwargs["cwd"])
            self.assertEqual(kwargs["stderr"], asyncio.subprocess.DEVNULL)
            self.process = process = await spawn(*args, **kwargs)
            if block_write:
                process.stdin.drain = asyncio.Event().wait
            return process

        def validate(key, _frame):
            self.validated.append(key)
            if key.startswith("inbound:notification:") and key != "inbound:notification:warning":
                raise stdio.ProbeFailure("schema_mismatch")

        with patch.object(stdio, "TIMEOUT", timeout), patch.object(asyncio, "create_subprocess_exec", side_effect=launch):
            await asyncio.wait_for(stdio.run_stdio_smoke([sys.executable, str(self.child)], validate, report), timeout + 5)
        self.assertIsNotNone(self.process.returncode)
        self.assertFalse(self.directory.exists())
        self.assertEqual((self.root / "auth.json").read_text(), "caller-sentinel")
        self.assertNotIn("sentinel", json.dumps(report))
        return report

    async def test_only_handshake_and_local_config_are_sent_and_payloads_are_never_reported(self):
        report = await self.probe('emit({"method": "warning", "params": {"message": "payload-sentinel"}})\n' + ACK + CONFIG)
        self.assertEqual(report, {"status": "passed", "initialize": "passed", "initialized": "sent",
                                  "config/read": "passed", "notifications": 1, "failure": None})
        self.assertEqual(self.validated, ["outbound:request:initialize", "inbound:notification:warning",
                                         "inbound:response:initialize", "outbound:notification:initialized",
                                         "outbound:request:config/read", "inbound:response:config/read"])

    async def test_malformed_frames_requests_and_rpc_errors_stop_before_config(self):
        cases = (
            ("", "unexpected_eof"),
            ("print('not json')", "invalid_frame"),
            ("""print('{"id":1,"id":2,"result":{}}')""", "invalid_frame"),
            ('emit({"id": True, "result": {}})', "unexpected_id"),
            ('emit({"id": 2, "result": {}})', "unexpected_id"),
            ('emit({"id": 1, "error": {"message": "error-sentinel"}})', "rpc_error"),
            ('emit({"id": 1, "method": "unexpected/serverRequest"})', "unexpected_message"),
            ('emit({"id": 1, "result": []})', "invalid_result"),
            ('emit({"id": 1, "result": {"codexHome": "wrong-home"}})', "home_mismatch"),
        )
        for body, reason in cases:
            with self.subTest(reason=reason, body=body):
                report = await self.probe(body)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["failure"], reason)
                self.assertEqual(report["initialized"], "not_sent")
                self.assertEqual(report["config/read"], "not_run")

    async def test_config_override_mismatch_and_nonzero_exit_fail_closed(self):
        report = await self.probe(ACK + 'emit({"id": 2, "result": {"config": {"a":"config-sentinel"}}})')
        self.assertEqual(report["failure"], "config_mismatch")
        self.assertEqual(report["initialize"], "passed")
        self.assertEqual(report["config/read"], "sent")
        report = await self.probe(ACK + CONFIG + "sys.exit(2)")
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["failure"], "process_exit")

    async def test_drain_through_eof_validates_late_frames_and_never_answers_a_server_request(self):
        report = await self.probe(ACK + CONFIG + 'emit({"method": "warning", "params": {}})')
        self.assertEqual(report["status"], "passed")
        self.assertEqual(report["notifications"], 1)
        self.assertEqual(self.validated[-1], "inbound:notification:warning")
        for late, reason in (('emit({"id": 3, "method": "item/tool/call"})', "unexpected_message"),
                             ('emit({"id": 2, "result": {}})', "unexpected_id"),
                             ('emit({"method": "unknown"})', "schema_mismatch"),
                             ("print('not JSON')", "invalid_frame"),
                             ('for i in range(40): emit({"method": "warning"})', "too_many_notifications")):
            with self.subTest(late=late):
                report = await self.probe(ACK + CONFIG + late)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["failure"], reason)
                self.assertEqual(report["config/read"], "passed")

    async def test_oversized_line_and_notification_flood_are_bounded(self):
        report = await self.probe("print('x' * 2000000, flush=True)\ntime.sleep(10)")
        self.assertEqual(report["failure"], "invalid_frame")
        report = await self.probe('for i in range(50): emit({"method": "warning"})\ntime.sleep(10)')
        self.assertEqual(report["failure"], "too_many_notifications")
        self.assertEqual(report["notifications"], stdio.MAX_NOTIFICATIONS)

    async def test_timeout_covers_blocked_read_drain_and_shutdown_and_reaps_the_child(self):
        for body, write in (("time.sleep(10)", False), ("time.sleep(10)", True), (ACK + CONFIG + "time.sleep(10)", False)):
            with self.subTest(body=body, write=write):
                report = await self.probe(body, timeout=0.5, block_write=write)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["failure"], "timeout")
                if write:
                    self.assertEqual(self.validated, ["outbound:request:initialize"])
                elif body.startswith(ACK):
                    self.assertEqual(report["config/read"], "passed")

    @unittest.skipUnless(importlib.util.find_spec("jsonschema"), "Optional development dependency: jsonschema")
    def test_validation_failure_never_exposes_the_configuration(self):
        from scripts.check_protocol import validate_stdio
        class Index:
            def wire_schema(self, key):
                return {"type": "null"}
        with self.assertRaisesRegex(stdio.ProbeFailure, "^schema_mismatch$"):
            validate_stdio(Index(), "inbound:response:config/read", {"config": {"secret": "sentinel"}})
