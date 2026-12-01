"""The domain layer: the protocol-neutral types of the frozen contract.

It imports nothing from the project — not the CLI, not the application layer,
not the browser adapters.
"""

from .errors import EXIT_CODES, AppError, ErrorKind, RequestStatus, Submitted
from .models import CommandOutcome, ErrorInfo, Receipt, ReceiptState
from .packets import (
    DelegationPacket,
    DelegationVerdict,
    PlanStep,
    ToolResult,
    ToolSpec,
)

__all__ = [
    "EXIT_CODES",
    "AppError",
    "CommandOutcome",
    "DelegationPacket",
    "DelegationVerdict",
    "ErrorInfo",
    "ErrorKind",
    "PlanStep",
    "Receipt",
    "ReceiptState",
    "RequestStatus",
    "Submitted",
    "ToolResult",
    "ToolSpec",
]
