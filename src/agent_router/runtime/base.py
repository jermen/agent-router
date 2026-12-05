"""What every runtime adapter is, whatever client it runs.

An adapter runs one vendor client for one dispatch: a whole task in, a
finished ``AgentRun`` out, with what the client answered and what it said of
itself on the way. It is given everything it uses (the program, the login's
home, the model, the tools), and takes nothing from the person's own setup
of the same client.

The same four questions are answered by each adapter:

* ``capabilities``: what the adapter can do at all;
* ``ready``: whether this machine can run this model now, checked against
  the client that is installed and not against a version somebody wrote
  down;
* ``execute``: the run, with its progress as it comes and a way to end it;
* and, in ``execute``'s result, the run's end in the router's own words
  (``NormalizedError``), whatever the client called it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Literal, Protocol

from pydantic import TypeAdapter, ValidationError

from ..config.credentials import Secret
from ..contracts.base import Cost, ShortText
from ..contracts.project import AccountBinding
from ..contracts.registry import ModelEntry
from ..contracts.run import AgentRun, ErrorCode, NormalizedError, Usage
from ..tools.projection import Projected
from .process import Ended

#: Errors after which the same dispatch may be tried again as it is.
RETRYABLE: frozenset[ErrorCode] = frozenset({"timeout", "rate_limited", "interrupted"})

#: How much of a client's own words an error message carries.
_MESSAGE = 300
#: What a run keeps of what its client wrote, in bytes, and what each line costs beside
#: its text: a client that writes empty lines fills the transcript too.
TRANSCRIPT_BYTES = 1024 * 1024
LINE_COST = 64
CUT = "[agent-router] The transcript is cut here: the client wrote more than a run keeps."


@dataclass(frozen=True)
class Seat:
    """Where a client runs and as whom: a registry entry on this machine.

    ``home`` is the directory of the bound login for a subscription, and is
    not read by the router: it is named to the client, which reads its own
    files. ``key`` is the API key for an entry that is paid by key, already
    resolved, for the one process that is started.
    """

    entry: ModelEntry
    #: The client's executable on this machine. Never looked up on a ``PATH``.
    program: Path
    account: AccountBinding | None = None
    key: Secret | None = field(default=None, repr=False)

    @property
    def native(self) -> bool:
        return self.entry.auth.mode == "native_subscription"


@dataclass(frozen=True)
class Task:
    """One dispatch: what was authorized, and what the child is to read and to work on."""

    #: The dispatch as it was authorized, not started yet (``queued``).
    run: AgentRun
    #: Everything the child is told. It reaches the client on its standard input.
    prompt: str
    #: The directory the child works in: a snapshot or a worktree of the run (TCD-69).
    workdir: Path
    #: The run's private directory (``environment.private``).
    scratch: Path
    #: How long the whole run may take.
    seconds: float
    #: The tools of other servers the run was given (TCD-66), or none.
    tools: Projected | None = None
    #: The most the dispatch may read and write, as the budget held it.
    input_tokens: int | None = None
    output_tokens: int | None = None


@dataclass(frozen=True)
class Progress:
    """Something a client said while it worked. For whoever watches; nothing is decided by it."""

    kind: Literal["started", "message", "tool", "denied", "usage"]
    text: str


@dataclass(frozen=True)
class Outcome:
    """A finished dispatch, and what its client left."""

    #: The dispatch with its end: state, error, usage, the model that answered, the times.
    run: AgentRun
    #: The client's last message, as text. ``None`` when it gave none.
    answer: str | None = None
    #: Files the client said it changed, of a run that succeeded, by writes it said were
    #: done. Its word: what changed is read from the working directory by whoever holds
    #: it (TCD-69).
    changed: tuple[str, ...] = ()
    #: Every file the client said it set out to write, whether or not it was written and
    #: whatever became of the run. For finding out what a run may have left; nothing is
    #: handed on by it.
    attempted: tuple[str, ...] = ()
    #: Tool calls the client refused, as it named them.
    denied: tuple[str, ...] = ()
    #: The client's version, as the run itself reported it.
    client_version: str | None = None
    #: What the client wrote, line by line and bounded, with the run's secrets taken out.
    transcript: tuple[str, ...] = ()
    #: Whether every process of the run is known to have ended.
    all_ended: bool = True


@dataclass(frozen=True)
class Capabilities:
    """What an adapter can do, whatever is asked of it."""

    adapter: str
    auth: frozenset[str]
    #: Whether a child can be given a working directory to change.
    writes: bool
    #: Whether a client says which model answered in every run, or only when it was another.
    actual_model: Literal["always", "when_another"]
    #: Whether a client says what a run cost.
    cost: bool
    #: Whether a child can be given tools of MCP servers that are opened by a credential.
    credentialed_tools: bool
    #: Whether the client can be held to a dispatch's token limits (``Task.input_tokens``,
    #: ``Task.output_tokens``). A metered model is run only through a client that can.
    token_limits: bool = False


@dataclass(frozen=True)
class Readiness:
    """Whether this machine can run a model now. Not ready: every reason why."""

    adapter: str
    program: str
    version: str | None = None
    problems: tuple[str, ...] = ()
    #: Said beside a ready answer: nothing that keeps a run from starting.
    notes: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return not self.problems


class Adapter(Protocol):
    """One vendor client."""

    name: str

    def capabilities(self) -> Capabilities: ...

    def ready(self, seat: Seat, scratch: Path) -> Readiness: ...

    def execute(
        self,
        seat: Seat,
        task: Task,
        *,
        progress: Callable[[Progress], None] | None = None,
        cancel: threading.Event | None = None,
    ) -> Outcome: ...


@dataclass
class Deadline:
    """A dispatch's time and its caller's word, from the moment it was asked for.

    Every step of a dispatch is held to it: the questions an adapter asks its
    client before the run as well as the run, each given what is left.
    """

    seconds: float
    cancel: threading.Event | None = None
    began: float = field(default_factory=time.monotonic)

    def left(self) -> float:
        return max(0.0, self.seconds - (time.monotonic() - self.began))

    def most(self, seconds: float) -> float:
        """What one step may take: ``seconds`` or what is left, whichever is less."""
        return min(seconds, self.left())

    def stop(self) -> NormalizedError | None:
        """Why nothing more is started, if nothing is."""
        if self.cancel is not None and self.cancel.is_set():
            return error("cancelled", "the run was cancelled")
        if self.left() <= 0:
            return error("timeout", "the run took longer than it may and was ended")
        return None


class Transcript:
    """What a run keeps of what its client wrote: lines, up to a number of bytes in all."""

    def __init__(self, limit: int = TRANSCRIPT_BYTES) -> None:
        self.lines: list[str] = []
        self._left = limit - len(CUT.encode()) - LINE_COST
        self.cut = False

    def add(self, text: str) -> None:
        if self.cut:
            return
        size = len(text.encode("utf-8", "replace")) + LINE_COST
        if size > self._left:
            self.cut = True
            self.lines.append(CUT)
            return
        self._left -= size
        self.lines.append(text)


_MODEL: TypeAdapter[str] = TypeAdapter(ShortText)


def model_name(value: object) -> str | None:
    """A model's name as a client said it, if a run's record takes it. ``None``: it does not."""
    if not isinstance(value, str):
        return None
    try:
        return _MODEL.validate_python(value)
    except ValidationError:
        return None


def answered(ended: Ended) -> bool:
    """Whether a question to a client was answered: it ended by itself with status 0, and
    nothing of it is left. An answer of any other end is no answer."""
    return ended.how == "exited" and ended.exit == 0 and ended.all_ended


def error(code: ErrorCode, message: str) -> NormalizedError:
    """An error in the router's words, with as much of the client's as fits.

    A client's words are text of any kind: what is not a character of UTF-8
    (half of a surrogate pair, say) is not kept as it is.
    """
    text = " ".join(message.encode("utf-8", "replace").decode("utf-8").split())
    if len(text) > _MESSAGE:
        text = text[: _MESSAGE - 1] + "…"
    return NormalizedError(code=code, message=text or code, retryable=code in RETRYABLE)


def cost(seat: Seat, usd: Decimal | None) -> Cost:
    """What is known of a run's cost.

    A subscription has no price per run, and a client's sum is the client's own.
    """
    if seat.native:
        return Cost(basis="subscription")
    if usd is None:
        return Cost(basis="unknown")
    return Cost(basis="estimated", usd=usd)


def usage(
    seat: Seat,
    *,
    input_tokens: object,
    cached_input_tokens: object,
    output_tokens: object,
    usd: Decimal | None = None,
) -> Usage:
    """A run's usage as the contract takes it. What does not fit is not known.

    A count is a whole number of at least nought or not known; an amount is
    finite, not negative and below what one dispatch may report, or not known.
    Whatever a client said, the run is reported.
    """

    def count(value: object) -> int | None:
        whole = isinstance(value, int) and not isinstance(value, bool)
        return value if whole and value >= 0 else None  # type: ignore[return-value,operator]

    counts = {
        "input_tokens": count(input_tokens),
        "cached_input_tokens": count(cached_input_tokens),
        "output_tokens": count(output_tokens),
    }
    amount = usd if usd is not None and usd.is_finite() and usd >= 0 else None
    for priced in (amount, None):
        try:
            return Usage(**counts, cost=cost(seat, priced))
        except ValidationError:
            continue
    return Usage(cost=cost(seat, None))


def ended_error(ended: Ended) -> NormalizedError | None:
    """What the end of the process alone says, before anything the client wrote is read.

    Something that is decided here is decided whatever the client printed: a
    run that was ended from outside did not finish, however far its output
    got.
    """
    if ended.refused is not None:
        return error("internal", f"nothing was started: {ended.refused}")
    if ended.unstarted is not None:
        return error("runtime_missing", f"the client could not be started: {ended.unstarted}")
    if ended.how == "timeout":
        return error("timeout", "the run took longer than it may and was ended")
    if ended.how == "cancelled":
        return error("cancelled", "the run was cancelled")
    if ended.how == "overflow":
        return error("malformed_output", "the client wrote more than a run may and was ended")
    if ended.how == "unread":
        return error(
            "internal", f"reading what the client wrote failed ({ended.unread}): the run was ended"
        )
    if ended.how == "interrupted":
        return error("interrupted", "the run was ended from outside the router")
    return None


def how_it_ended(ended: Ended) -> str:
    """The end of a client's process in words: its status, or the signal that ended it."""
    if ended.signal is not None:
        return f"signal {ended.signal}"
    if ended.exit is not None:
        return f"status {ended.exit}"
    return "an end nobody reported"


def finished(
    task: Task,
    *,
    began: datetime,
    ended: datetime,
    failure: NormalizedError | None,
    actual_model: str | None,
    usage: Usage | None,
    all_ended: bool,
) -> AgentRun:
    """The dispatch with its end. What was authorized stays as it was (``AgentRun.as_authorized``).

    A run of which something may still be there is ``uncertain``, whatever
    its client reported: nobody may count on its working directory.
    """
    run = task.run
    requested = run.model.requested_model
    another = actual_model is not None and actual_model != requested
    state: Literal["succeeded", "failed", "cancelled", "uncertain"]
    if not all_ended:
        state = "uncertain"
        if failure is None:
            failure = error("interrupted", "the run ended and something it started may not have")
        if another:
            # The contract keeps the other model's name for a run that failed as a
            # mismatch. Of this run less is known than that.
            actual_model = None
    elif another:
        # Whatever else ended the run: it was answered by a model nobody authorized.
        state = "failed"
        failure = error(
            "model_mismatch", f"the run was answered by '{actual_model}' and not by '{requested}'"
        )
    elif failure is None:
        state = "succeeded"
    else:
        state = "cancelled" if failure.code == "cancelled" else "failed"
    changed = run.model_copy(
        update={
            "state": state,
            "error": failure,
            "usage": usage,
            "model": run.model.model_copy(update={"actual_model": actual_model}),
            "started_at": began,
            "finished_at": ended,
        }
    )
    # Read again as a document: what an adapter reports is held to the contract here.
    try:
        return AgentRun.parse(changed.model_dump(mode="json"))
    except ValidationError:
        if actual_model is None and usage is None:
            raise  # Nothing of the client's is in it: the router's own mistake.
    # What the client reported does not fit a run's record: the run is recorded without it.
    return finished(
        task,
        began=began,
        ended=ended,
        failure=error("malformed_output", "the client reported what a run's record does not take"),
        actual_model=None,
        usage=None,
        all_ended=all_ended,
    )


def unstarted(
    task: Task, began: datetime, failure: NormalizedError, all_ended: bool = True
) -> Outcome:
    """A dispatch that ended before its run was started, by ``failure``."""
    run = finished(
        task,
        began=began,
        ended=datetime.now(UTC),
        failure=failure,
        actual_model=None,
        usage=None,
        all_ended=all_ended,
    )
    return Outcome(run=run, all_ended=all_ended)


def mismatch(seat: Seat, task: Task, adapter: str) -> str | None:
    """Why a task is not this seat's to run: a caller's mistake, not a run's failure.

    Asked before anything else, before a credential is looked at or a program
    started: the model the dispatch was authorized for, by every name it
    records, the login the seat's model names, and tools projected for this
    client and for the run's own profile.
    """
    asked, entry = task.run.model, seat.entry
    if asked.runtime_adapter != adapter or entry.runtime_adapter != adapter:
        return f"the dispatch is not one of {adapter}"
    if (asked.registry_id, asked.manufacturer, asked.requested_model) != (
        entry.id,
        entry.manufacturer,
        entry.model,
    ):
        return "the dispatch names another model than the seat's"
    if seat.native and (
        seat.account is None
        or (seat.account.name, seat.account.runtime_adapter, seat.account.tenant)
        != (entry.account, entry.runtime_adapter, entry.tenant)
        or seat.account.credential != entry.auth.credential
    ):
        return "the seat's login is not the one its model names"
    if not seat.native and seat.account is not None:
        return "a model that is paid by key runs on no login"
    if task.run.state != "queued":
        return "the dispatch was started before"
    tools = task.tools
    if tools is not None and tools.client != adapter:
        return "the run's tools were projected for another client"
    if tools is not None and tools.profile != task.run.mcp_profile:
        return (
            f"the run's tools were projected for profile '{tools.profile}' and the dispatch "
            f"is one of '{task.run.mcp_profile}'"
        )
    return None
