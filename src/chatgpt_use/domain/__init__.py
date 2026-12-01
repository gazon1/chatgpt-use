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
from .turn import (
    ComposerState,
    Fingerprint,
    LoginProbe,
    PageState,
    RefreshOutcome,
    SendOptions,
    ServerTurn,
    SubmitFailure,
    SubmitFailureKind,
    UserTurns,
)

__all__ = [
    "EXIT_CODES",
    "AppError",
    "CommandOutcome",
    "ComposerState",
    "DelegationPacket",
    "DelegationVerdict",
    "ErrorInfo",
    "ErrorKind",
    "Fingerprint",
    "LoginProbe",
    "PageState",
    "PlanStep",
    "Receipt",
    "ReceiptState",
    "RefreshOutcome",
    "RequestStatus",
    "SendOptions",
    "ServerTurn",
    "SubmitFailure",
    "SubmitFailureKind",
    "Submitted",
    "ToolResult",
    "ToolSpec",
    "UserTurns",
]
