"""In-memory delivery evidence for one operation and its child tasks."""

from dataclasses import dataclass
from typing import Literal

from .decisions import DecisionError
from .managed_worktrees import WorktreeOperationError
from .security import BridgeError


@dataclass(slots=True)
class OperationContext:
    # ContextVar copies share this record. A rejection must also fence children
    # that were already waiting to write when their parent returned.
    key: str
    phase: Literal["admission", "control", "rejected", "uncertain", "acknowledged"] = "admission"
    native_write: bool = False
    local_write: bool = False
    pending_execution: bool = False
    execution_write: bool = False
    process_admission_project: str | None = None
    delete_preflight: str | None = None

    @property
    def write_state(self) -> Literal["before_write", "write_attempted", "acknowledged"]:
        if self.phase == "acknowledged":
            return "acknowledged"
        return "write_attempted" if self.native_write or self.local_write else "before_write"

    def check_write(self, target: Literal["native", "local"]) -> None:
        if self.phase == "rejected":
            raise BridgeError(f"Operation was rejected before {target} execution; use a new operation_id",
                              code="state_conflict")

    def record_native_write(self) -> bool:
        """Consume a successful execution guard exactly once, at the write boundary."""
        self.check_write("native")
        self.native_write = True
        if not self.pending_execution:
            return False
        self.pending_execution = False
        self.execution_write = True
        return True

    def record_local_write(self) -> None:
        if self.phase == "control":
            self.local_write = True

    def finish_failure(self, error: BaseException) -> bool:
        """Return whether this failure can be cached as a definite refusal."""
        if self.phase == "admission":
            rejected = isinstance(error, Exception)
        elif isinstance(error, BridgeError):
            rejected = (self.write_state == "before_write"
                or error.code == "budget_exceeded" and not self.execution_write
                or isinstance(error, (DecisionError, WorktreeOperationError)) and error.before_write)
        else:
            rejected = False
        self.phase = "rejected" if rejected else "uncertain"
        return rejected
