"""In-memory delivery evidence for one operation and its child tasks."""

from dataclasses import dataclass
from enum import Enum
from typing import Literal

from .backend import OptionalCapabilityUnavailable, RpcError
from .contract import NATIVE_OBSERVATIONS
from .decisions import DecisionError
from .managed_worktrees import WorktreeOperationError
from .security import BridgeError


class Delivery(Enum):
    """Evidence for this operation, independent of the error code and retry policy."""
    REJECTED = "before_write"
    REFUSED = "native_refusal"
    ACKNOWLEDGED = "acknowledged"
    UNKNOWN = "unknown"
    PARTIAL = "partial_effect"

    @property
    def uncertain(self):
        return self in (Delivery.UNKNOWN, Delivery.PARTIAL)


@dataclass(slots=True)
class OperationContext:
    # ContextVar copies share this record. A rejection must also fence children
    # that were already waiting to write when their parent returned.
    key: str
    phase: Literal["admission", "control", "finished"] = "admission"
    delivery: Delivery | None = None
    native_attempts: int = 0
    native_effect: bool = False
    native_refusal: bool = False
    local_write: bool = False
    provisional: bool = False
    reservation_attempts: int = 0
    reservation_restored: bool = False
    pending_execution: bool = False
    execution_write: bool = False
    process_admission_project: str | None = None
    delete_preflight: str | None = None
    account_epoch: int | None = None

    @property
    def native_write(self) -> bool:
        return self.native_attempts > 0

    @property
    def write_state(self) -> Literal["before_write", "write_attempted", "acknowledged"]:
        if self.delivery is Delivery.ACKNOWLEDGED:
            return "acknowledged"
        return "write_attempted" if self.native_write or self.local_write else "before_write"

    def check_write(self, target: Literal["native", "local"]) -> None:
        if self.delivery is Delivery.REJECTED:
            raise BridgeError(f"Operation was rejected before {target} execution; use a new operation_id",
                              code="state_conflict")
        if self.delivery in (Delivery.REFUSED, Delivery.UNKNOWN, Delivery.PARTIAL):
            raise BridgeError("Operation has already failed; inspect its receipt before starting new work",
                              code="state_conflict", uncertain=self.delivery.uncertain)

    def record_native_write(self, method: str | None = None) -> bool:
        """Consume a successful execution guard exactly once, at the write boundary."""
        self.check_write("native")
        if method in NATIVE_OBSERVATIONS:
            return False
        self.native_attempts += 1
        if not self.pending_execution:
            return False
        self.pending_execution = False
        self.execution_write = True
        return True

    def record_local_write(self) -> None:
        if self.phase == "control":
            self.local_write = True

    def begin_reservation(self) -> None:
        # Reversing a claim can only account for this control's provisional
        # writes. Never erase a prior project, task or other committed effect.
        self.provisional = not self.local_write
        self.reservation_attempts = self.native_attempts
        self.reservation_restored = False

    def unsent_control(self, error: BaseException) -> bool:
        """No write of the guarded control since reserving it, even after an earlier RPC."""
        if self.native_attempts != self.reservation_attempts or not isinstance(error, Exception):
            return False
        if isinstance(error, RpcError):
            return isinstance(error, OptionalCapabilityUnavailable)
        return not (isinstance(error, BridgeError) and error.uncertain)

    def record_native_ack(self, method: str, result: dict) -> None:
        # A successful mutation remains a partial effect even if a subsequent
        # native call is explicitly refused. Reads cannot prove such an effect.
        if method == "turn/settings/update" and result["status"] == "targetUnavailable":
            self.native_refusal = True
        elif method not in NATIVE_OBSERVATIONS:
            self.native_effect = True

    def finish(self, error: BaseException | None = None) -> Delivery:
        if error is None:
            self.delivery = Delivery.ACKNOWLEDGED
        elif not isinstance(error, Exception):
            self.delivery = Delivery.UNKNOWN
        elif self.native_effect or isinstance(error, (DecisionError, WorktreeOperationError)) and not error.before_write:
            self.delivery = Delivery.PARTIAL
        elif self.phase == "admission" and not self.native_write:
            self.delivery = Delivery.REJECTED
        elif not self.native_write and isinstance(error, (DecisionError, WorktreeOperationError)) and error.before_write:
            # These guards supply explicit evidence for local effects that
            # would otherwise be indistinguishable from committed changes.
            self.delivery = Delivery.REJECTED
        elif self.local_write and not self.reservation_restored:
            self.delivery = Delivery.PARTIAL
        elif self.native_refusal and self.native_attempts == 1:
            self.delivery = Delivery.REFUSED
        elif isinstance(error, RpcError):
            # An error from a read or a subsequent call proves nothing about
            # an earlier mutation whose acknowledgement was lost.
            if (getattr(error, "method", None) in NATIVE_OBSERVATIONS
                    or isinstance(error, OptionalCapabilityUnavailable) and not error.error):
                self.delivery = Delivery.UNKNOWN if self.native_write else Delivery.REJECTED
            elif self.native_attempts > 1:
                self.delivery = Delivery.UNKNOWN
            else:
                self.delivery = Delivery.REFUSED
        elif not self.native_write:
            self.delivery = Delivery.REJECTED
        else:
            self.delivery = Delivery.UNKNOWN
        self.phase = "finished"
        return self.delivery
