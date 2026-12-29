"""Development-only Tasks bindings for the official Python SDK 2.4.1.

That SDK provides ClientExtension, ResultClaim and Method, but no Python
Tasks client. This test client only follows tools/call handles. Its wire
models use the 2026-07-28 Tasks schema pinned in check_mcp_schemas.py.
"""
import asyncio
from typing import Literal

from mcp import Method, types
from mcp.client import ClientExtension, ResultClaim
from pydantic import Field, StrictInt, model_validator


class TaskId(types.RequestParams):
    task_id: str


class TaskUpdate(TaskId):
    input_responses: types.InputResponses = Field(min_length=1)


class Task(types.Result):
    task_id: str
    status: Literal["working", "input_required", "completed", "cancelled", "failed"]
    status_message: str | None = None
    created_at: str
    last_updated_at: str
    ttl_ms: StrictInt | None
    poll_interval_ms: StrictInt | None = None


class Handle(Task):
    # Handles carry no forms. Only a poll can issue an actionable round.
    status: Literal["working", "completed", "cancelled", "failed"]
    result_type: Literal["task"]


class Report(Task):
    result_type: Literal["complete"]
    input_requests: types.InputRequests | None = None
    result: types.CallToolResult | None = None
    error: types.ErrorData | None = None

    @model_validator(mode="after")
    def check_payload(self):
        if self.status == "input_required" and not self.input_requests:
            raise ValueError("An input round must have at least one actionable request")
        for status, payload in (("input_required", self.input_requests), ("completed", self.result),
                                ("failed", self.error)):
            if (self.status == status) != (payload is not None):
                raise ValueError(f"Wrong Tasks payload for {self.status}")
        if self.result is not None and ("result_type" not in self.result.model_fields_set
                                        or self.result.result_type != "complete"):
            raise ValueError("A completed tool must contain a final modern CallToolResult")
        return self


class Acknowledgement(types.Result):
    result_type: Literal["complete"]


GET = Method("tasks/get", TaskId, Report, name_param="taskId")
UPDATE = Method("tasks/update", TaskUpdate, Acknowledgement, name_param="taskId")
CANCEL = Method("tasks/cancel", TaskId, Acknowledgement, name_param="taskId")


async def poll(client, handle, status, *, pending=False):
    async with asyncio.timeout(25):
        while True:
            report = await client.request(GET, TaskId(task_id=handle.task_id))
            assert report.task_id == handle.task_id and report.created_at == handle.created_at
            if report.status == status and (not pending or (report.meta or {}).get("codex-local-mcp/pendingRequests")):
                return report
            assert report.status == "working", report
            await asyncio.sleep((report.poll_interval_ms or 1000) / 1000)


class Tasks(ClientExtension):
    identifier = "io.modelcontextprotocol/tasks"

    def __init__(self):
        self.resolved = []

    def claims(self):
        return [ResultClaim(result_type="task", model=Handle, resolve=self.resolve)]

    async def resolve(self, handle, context):
        """Exercise the SDK's automatic resolver on a non-interactive turn."""
        report = await poll(context.session, handle, "completed")
        self.resolved.append(report)
        return report.result
