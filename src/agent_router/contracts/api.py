"""Asynchronous task interface: submit, status, result, cancel.

These are the payloads of the four MCP tools (``task_submit``, ``task_status``,
``task_result``, ``task_cancel``) and of the troubleshooting CLI. Submission
returns a run ID promptly; a client polls or reconnects with that ID and never
depends on one long request.

Every operation is evaluated for the authenticated caller. A run that belongs
to somebody else is reported as ``not_found``, the same as a run that does not
exist.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import Field

from .base import Contract, Mode, RunId, ShortText, Timestamp, VersionedContract


class RunState(StrEnum):
    ACCEPTED = "accepted"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    BLOCKED = "blocked"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_STATES = frozenset(
    {RunState.COMPLETED, RunState.BLOCKED, RunState.FAILED, RunState.CANCELLED}
)


class ErrorCode(StrEnum):
    UNAUTHENTICATED = "unauthenticated"
    INVALID_REQUEST = "invalid_request"
    PROJECT_NOT_AUTHORIZED = "project_not_authorized"
    WORKSPACE_NOT_AUTHORIZED = "workspace_not_authorized"
    MODE_NOT_ALLOWED = "mode_not_allowed"
    #: The project's own documents at the pinned revision do not validate, ask for
    #: more than the operator allows, or reuse a version for other content.
    INVALID_CONFIGURATION = "invalid_configuration"
    NOT_FOUND = "not_found"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    RECURSION_DENIED = "recursion_denied"
    MODE_VIOLATION = "mode_violation"
    DISPATCH_DENIED = "dispatch_denied"
    NOT_READY = "not_ready"
    RESULT_EXPIRED = "result_expired"
    UNCERTAIN_EXTERNAL_ACTION = "uncertain_external_action"
    ROUTER_UNAVAILABLE = "router_unavailable"
    INTERNAL = "internal"


class RouterError(VersionedContract):
    """An explicit blocker. A failed routing request is never executed another way."""

    code: ErrorCode
    message: ShortText
    retryable: bool
    run_id: RunId | None = None


class SubmitResponse(VersionedContract):
    """``created`` is false when the same request was submitted before."""

    run_id: RunId
    mode: Mode
    state: RunState
    created: bool
    poll_after_s: int = Field(ge=1, le=300)


class RunRef(Contract):
    """Input of ``task_status`` and ``task_result``."""

    run_id: RunId


class CancelRequest(Contract):
    run_id: RunId
    reason: ShortText | None = None


class CancelResponse(VersionedContract):
    """``effective`` is false when the run had already finished, completion won, or when the
    accepted patch is being written into the caller's working tree: the run ends with that
    delivery (ADR 0023)."""

    run_id: RunId
    state: RunState
    effective: bool


class ProgressEvent(Contract):
    seq: int = Field(ge=1)
    at: Timestamp
    phase: Literal[
        "accepted",
        "context",
        "classification",
        "planning",
        "dispatch",
        "integration",
        "validation",
        "review",
        "finalizing",
        "recovery",
    ]
    message: ShortText


class RunStatus(VersionedContract):
    run_id: RunId
    mode: Mode
    state: RunState
    cancel_requested: bool
    result_available: bool
    result_expires_at: Timestamp | None = None
    progress: tuple[ProgressEvent, ...] = ()
    updated_at: Timestamp
