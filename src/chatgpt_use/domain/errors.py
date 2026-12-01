"""The typed error taxonomy and the request statuses of the frozen contract.

`docs/contract/contract.json` is the arbiter: the kinds, the statuses and the
exit codes below are transcribed from it, not invented here. The kind names the
failure; the status is what the envelope says. They are different vocabularies.
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum

__all__ = [
    "EXIT_CODES",
    "AppError",
    "ErrorKind",
    "RequestStatus",
    "Submitted",
]


class ErrorKind(StrEnum):
    """`contract.json` → `errors.kinds`, plus the kinds the envelopes use."""

    login_required = "login_required"
    rate_limited = "rate_limited"
    session_unavailable = "session_unavailable"
    page_blocked = "page_blocked"
    not_submitted = "not_submitted"
    submit_unknown = "submit_unknown"
    busy = "busy"
    timeout = "timeout"
    duplicate_request = "duplicate_request"
    cancelled = "cancelled"
    cancel_requested = "cancel_requested"
    incomplete = "incomplete"
    error = "error"
    unparseable = "unparseable"
    schema_error = "schema_error"
    no_conversation = "no_conversation"


class RequestStatus(StrEnum):
    """`contract.json` → `exit_codes.by_status` — every status the tool reports."""

    completed = "completed"
    busy = "busy"
    failed = "failed"
    incomplete = "incomplete"
    unavailable = "unavailable"
    duplicate = "duplicate"
    cancelled = "cancelled"
    cancel_requested = "cancel_requested"
    submission_unknown = "submission_unknown"
    schema_violation = "schema_violation"
    schema_error = "schema_error"
    unparseable = "unparseable"
    unknown = "unknown"
    already_finished = "already_finished"


class Submitted(StrEnum):
    """`contract.json` → `errors.submitted`: did the prompt reach ChatGPT?"""

    no = "no"
    yes = "yes"
    unknown = "unknown"


#: `contract.json` → `exit_codes.by_status`.
EXIT_CODES: Mapping[RequestStatus, int] = {
    RequestStatus.already_finished: 1,
    RequestStatus.busy: 7,
    RequestStatus.cancel_requested: 12,
    RequestStatus.cancelled: 11,
    RequestStatus.completed: 0,
    RequestStatus.duplicate: 9,
    RequestStatus.failed: 1,
    RequestStatus.incomplete: 5,
    RequestStatus.schema_error: 8,
    RequestStatus.schema_violation: 3,
    RequestStatus.submission_unknown: 10,
    RequestStatus.unavailable: 6,
    RequestStatus.unknown: 1,
    RequestStatus.unparseable: 4,
}

#: `contract.json` → `errors.kinds`: the status a kind reports by default.
#: The kinds that only the envelopes disambiguate (`error`, `unparseable`,
#: `schema_error`, `no_conversation`) have no default and must carry one.
_KIND_STATUS: Mapping[ErrorKind, RequestStatus] = {
    ErrorKind.login_required: RequestStatus.unavailable,
    ErrorKind.rate_limited: RequestStatus.unavailable,
    ErrorKind.session_unavailable: RequestStatus.unavailable,
    ErrorKind.page_blocked: RequestStatus.unavailable,
    ErrorKind.not_submitted: RequestStatus.failed,
    ErrorKind.submit_unknown: RequestStatus.incomplete,
    ErrorKind.busy: RequestStatus.busy,
    ErrorKind.timeout: RequestStatus.failed,
    ErrorKind.duplicate_request: RequestStatus.duplicate,
    ErrorKind.cancelled: RequestStatus.cancelled,
    ErrorKind.cancel_requested: RequestStatus.cancel_requested,
    ErrorKind.incomplete: RequestStatus.incomplete,
}


class AppError(Exception):
    """The one typed application error: a kind, a message and what was submitted."""

    def __init__(
        self,
        kind: ErrorKind,
        message: str,
        *,
        submitted: Submitted | None = None,
        status: RequestStatus | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.submitted = submitted
        self.status = status or _KIND_STATUS.get(kind) or RequestStatus.failed

    @property
    def exit_code(self) -> int:
        return EXIT_CODES[self.status]
