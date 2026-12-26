"""The version subprocess must be retired before startup can fail or be cancelled."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from codex_local_mcp.backend import AppServer
from codex_local_mcp.security import BridgeError


class VersionProbeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.version = SimpleNamespace(returncode=None, kill=Mock(), wait=AsyncMock(return_value=-9),
                                       communicate=AsyncMock(side_effect=asyncio.Event().wait))
        self.spawn = self.enterContext(patch.object(asyncio, "create_subprocess_exec", return_value=self.version))
        self.enterContext(patch("codex_local_mcp.backend.codex_environment", return_value={}))
        config = SimpleNamespace(codex="codex", subprocess_environment=lambda env: env)
        self.backend = AppServer(config, AsyncMock(), AsyncMock())

    def tearDown(self):
        self.spawn.assert_awaited_once()
        self.assertEqual(self.spawn.await_args.args, ("codex", "--version"))
        self.version.wait.assert_awaited_once()
        self.assertIsNone(self.backend.version)
        self.assertIsNone(self.backend.process)

    async def expired(self):
        # Exercise asyncio cancellation and conversion without a wall-clock sleep.
        with (patch.object(asyncio, "timeout_at", return_value=asyncio.timeout(0)),
              self.assertRaises(BridgeError) as error):
            await self.backend.start()
        self.assertEqual(error.exception.code, "native_timeout")
        self.assertIsInstance(error.exception.__cause__, TimeoutError)

    async def test_timeout_after_exit_collects_status_without_signalling(self):
        self.version.returncode = self.version.wait.return_value = 0
        await self.expired()
        self.version.kill.assert_not_called()

    async def test_timeout_racing_exit_preserves_native_timeout(self):
        self.version.kill.side_effect = ProcessLookupError
        await self.expired()
        self.version.kill.assert_called_once()

    async def test_timeout_stops_a_running_process(self):
        await self.expired()
        self.version.kill.assert_called_once()

    async def test_nonzero_exit_never_publishes_a_tested_version_or_starts_a_server(self):
        self.version.returncode = self.version.wait.return_value = 3
        self.version.communicate.side_effect = None
        self.version.communicate.return_value = b"codex-cli 0.180.0", b"private-diagnostic"
        before = self.backend.compatibility.copy()
        with self.assertRaises(BridgeError) as error:
            await self.backend.start()
        self.assertEqual(error.exception.code, "transport_unavailable")
        self.assertFalse(error.exception.uncertain)
        self.assertNotIn("0.180.0", str(error.exception.as_dict()))
        self.assertNotIn("private-diagnostic", str(error.exception.as_dict()))
        self.assertEqual(self.backend.compatibility, before)
        self.assertEqual(self.backend.generation, 0)
        self.version.kill.assert_not_called()

    async def test_valid_reply_at_deadline_cannot_start_app_server(self):
        loop = asyncio.get_running_loop()
        clock = Mock(return_value=loop.time())

        async def late():
            clock.return_value += 10
            self.version.returncode = self.version.wait.return_value = 0
            return b"codex-cli 0.180.0", b""

        self.version.communicate.side_effect = late
        with patch.object(loop, "time", clock), self.assertRaises(BridgeError) as error:
            await self.backend.start()
        self.assertEqual(error.exception.code, "native_timeout")
        self.version.kill.assert_not_called()

    async def test_cancellation_stops_the_process_and_survives_a_stalled_wait(self):
        entered = asyncio.Event()

        async def blocked():
            entered.set()
            await asyncio.Event().wait()

        self.version.communicate.side_effect = blocked
        self.version.wait.side_effect = asyncio.Event().wait
        async with asyncio.timeout(2):
            startup = asyncio.create_task(self.backend.start())
            await entered.wait()
            with (patch.object(asyncio, "timeout", return_value=asyncio.timeout(0)),
                  self.assertRaises(asyncio.CancelledError) as error):
                startup.cancel("stop startup")
                await startup
        self.assertEqual(error.exception.args, ("stop startup",))
        self.version.kill.assert_called_once()
        self.assertIn("exit could not be confirmed", self.backend.stderr[-1])
