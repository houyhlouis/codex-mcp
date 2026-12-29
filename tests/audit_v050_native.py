"""Observe the fake Codex pipe without replacing native calls or their guards."""

from tests.helpers import ControlledService
from tests.native_wire import RecordingAppServer
from tests.test_service import ServiceHarness


class AuditNativeHarness(ServiceHarness):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        # Select the fixture's ordered wire mode, which omits simulated work delays.
        (self.state / "wire-order").write_text("ack-first", encoding="ascii")

    def new_service(self):
        return ControlledService(self.cfg, self.store, backend_factory=RecordingAppServer)

    def outbound(self, method):
        return [frame["message"] for frame in self.service.backend.frames
                if frame["direction"] == "outbound" and frame["message"].get("method") == method]
