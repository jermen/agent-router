"""The task interface as code: four operations, and one way to call them.

``Tasks`` is the interface of ADR 0004 for one authenticated caller: submit,
status, result, cancel. Everything that reaches a router goes through one: the
tools of the MCP server, the troubleshooting command line and the activation
hook. An operation returns its contract or raises ``Refused`` with the
``RouterError`` to show. Nothing else comes out of it, so a failure is never
something a caller could take for a reason to do the work another way.

``OPERATIONS`` is the one definition of the four operations: their names, what
they take and what they answer. The MCP tools, the socket protocol and the
command line are made from it and cannot come to differ.

Who the caller is does not appear here. An implementation is made for a caller
it has verified (``LedgerTasks``), or reaches a router that verifies the
connection (``wire.SocketTasks``). No argument of an operation names one.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, overload

from pydantic import ValidationError

from ..contracts.api import (
    CancelRequest,
    CancelResponse,
    ErrorCode,
    RouterError,
    RunRef,
    RunStatus,
    SubmitResponse,
)
from ..contracts.base import Contract
from ..contracts.lifecycle import Caller, Ledger, LedgerError
from ..contracts.result import TaskResult
from ..contracts.task import TaskRequest

#: The codes a caller may simply try again on. Everything else needs a person.
RETRYABLE = frozenset({ErrorCode.ROUTER_UNAVAILABLE, ErrorCode.NOT_READY})


class Refused(Exception):
    """An operation the router refused, or that did not reach it: the blocker to report."""

    def __init__(self, error: RouterError) -> None:
        self.error = error
        super().__init__(f"{error.code.value}: {error.message}")


class Unsent(Refused):
    """A request that never left: no router was asked, so none can have acted on it."""


class Unanswered(Refused):
    """A request that may have reached the router and got no answer that can be used.

    Nobody can say from here whether it was carried out. Every operation is
    idempotent (ADR 0004), so the way to find out is to ask again with the same
    arguments, for a submission with the same idempotency key: the answer is
    then the run the router has, and none is started twice. Asking with another
    key is how a task gets started a second time.
    """


@overload
def refusal(code: ErrorCode, message: str, *, run_id: str | None = None) -> Refused: ...
@overload
def refusal[R: Refused](
    code: ErrorCode, message: str, *, run_id: str | None = None, kind: type[R]
) -> R: ...
def refusal(
    code: ErrorCode, message: str, *, run_id: str | None = None, kind: type[Refused] = Refused
) -> Refused:
    """A refusal with this code. Whether it may be retried follows from the code.

    ``kind`` says how far the request got (``Unsent``, ``Unanswered``).
    """
    return kind(
        RouterError(
            contract_version="1",
            code=code,
            message=message[:500],
            retryable=code in RETRYABLE,
            run_id=run_id,
        )
    )


class Tasks(Protocol):
    """The four operations, for the one caller this object was made for."""

    def submit(self, request: TaskRequest) -> SubmitResponse: ...
    def status(self, run_id: str) -> RunStatus: ...
    def result(self, run_id: str) -> TaskResult: ...
    def cancel(self, run_id: str, reason: str | None = None) -> CancelResponse: ...


@dataclass(frozen=True)
class Operation:
    """One operation: its tool name, its input and output contracts, and how it behaves."""

    name: str
    takes: type[Contract]
    answers: type[Contract]
    description: str
    #: It changes nothing, whatever it is given. Every operation is idempotent (ADR 0004).
    read_only: bool
    run: Callable[[Tasks, Any], Contract]


OPERATIONS: Mapping[str, Operation] = {
    operation.name: operation
    for operation in (
        Operation(
            "task_submit",
            TaskRequest,
            SubmitResponse,
            "Hand a task to the agent router. Returns a run id at once; the work goes on "
            "without this session. The same idempotency key and task return the same run.",
            read_only=False,
            run=lambda tasks, given: tasks.submit(given),
        ),
        Operation(
            "task_status",
            RunRef,
            RunStatus,
            "The state and progress of a run of the caller. Poll with it; it never waits.",
            read_only=True,
            run=lambda tasks, given: tasks.status(given.run_id),
        ),
        Operation(
            "task_result",
            RunRef,
            TaskResult,
            "The result of a finished run of the caller: its answer, or its patch and what "
            "became of it in the working tree; by which models, at what cost, with what "
            "evidence, and what is blocked. not_ready while it runs.",
            read_only=True,
            run=lambda tasks, given: tasks.result(given.run_id),
        ),
        Operation(
            "task_cancel",
            CancelRequest,
            CancelResponse,
            "Ask a run of the caller to stop. A run that already finished stays finished.",
            read_only=False,
            run=lambda tasks, given: tasks.cancel(given.run_id, given.reason),
        ),
    )
}


def invalid(error: ValidationError) -> Refused:
    """What is wrong with a document, by field and rule. Never by its content.

    A validation error can quote the input. An argument can be a task's text,
    and the answer may be read by a model or end up in a log.
    """
    problems = [
        f"{'.'.join(str(part) for part in problem['loc']) or 'document'}: {problem['type']}"
        for problem in error.errors(include_input=False, include_url=False, include_context=False)
    ]
    shown = "; ".join(problems[:5]) + (f"; and {len(problems) - 5} more" if problems[5:] else "")
    return refusal(ErrorCode.INVALID_REQUEST, f"the arguments do not validate: {shown}")


def call(tasks: Tasks, name: str, arguments: Any) -> Contract:
    """Carry out one operation by its name on decoded arguments.

    The one way from a document somebody sent to an operation: the arguments
    are the operation's contract or the call is refused, and what comes back
    is the operation's contract or the call fails. Raises ``Refused``.
    """
    operation = OPERATIONS.get(name) if isinstance(name, str) else None
    if operation is None:
        raise refusal(ErrorCode.INVALID_REQUEST, "no such operation")
    if not isinstance(arguments, dict):
        raise refusal(ErrorCode.INVALID_REQUEST, "the arguments of an operation are an object")
    try:
        given = operation.takes.parse(arguments)
    except ValidationError as error:
        raise invalid(error) from None
    answer = operation.run(tasks, given)
    if type(answer) is not operation.answers:
        raise refusal(ErrorCode.INTERNAL, f"{name} was not answered with its contract")
    return answer


class LedgerTasks:
    """The interface over a ledger, for a caller that was verified by whoever made this.

    It is what a supervisor serves on its socket and behind the gateway
    (TCD-69). The caller and the clock are the supervisor's: nothing a request
    says can change either.
    """

    def __init__(self, ledger: Ledger, caller: Caller, clock: Callable[[], datetime]) -> None:
        self._ledger = ledger
        self._caller = caller
        self._clock = clock

    def _ask[T](self, operation: Callable[[], T], run_id: str | None = None) -> T:
        try:
            return operation()
        except LedgerError as error:
            raise refusal(error.code, str(error), run_id=run_id) from None

    def submit(self, request: TaskRequest) -> SubmitResponse:
        return self._ask(lambda: self._ledger.submit(self._caller, request, self._clock()))

    def status(self, run_id: str) -> RunStatus:
        return self._ask(lambda: self._ledger.status(self._caller, run_id, self._clock()), run_id)

    def result(self, run_id: str) -> TaskResult:
        return self._ask(lambda: self._ledger.result(self._caller, run_id, self._clock()), run_id)

    def cancel(self, run_id: str, reason: str | None = None) -> CancelResponse:
        # The ledger keeps that a run was cancelled, not why. The reason is the
        # caller's note for whoever serves the interface, and goes no further here.
        return self._ask(lambda: self._ledger.cancel(self._caller, run_id, self._clock()), run_id)


__all__ = [
    "OPERATIONS",
    "RETRYABLE",
    "LedgerTasks",
    "Operation",
    "Refused",
    "Tasks",
    "Unanswered",
    "Unsent",
    "call",
    "invalid",
    "refusal",
]
