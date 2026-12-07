"""One client process from its start to the end of everything it started.

The client is never started by this module itself: the supervisor is
(``supervisor.py``), as a program of its own, and the client is its child.
What this module holds is the adapter's side of that: the pipes, the time,
the bounds on what is read, and the one answer at the end to "has it all
ended".

Nothing here goes through a shell. A program is a list of arguments, an
environment is the mapping it is given and nothing of this process's own,
and what the task says reaches the client on its standard input from a file,
never as an argument: an argument is seen by every user of the machine.
"""

from __future__ import annotations

import contextlib
import json
import os
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from . import supervisor

SUPERVISOR = Path(supervisor.__file__)

#: What ended a run: the client by itself, the time, whoever asked, the bound on its output,
#: the reading of its output, which failed, or something else that stopped its supervisor.
How = Literal["exited", "timeout", "cancelled", "overflow", "unread", "interrupted"]
#: The most a client is given on a standard input that is held open (``Held``).
HELD_BYTES = 32 * 1024


class Held:
    """A standard input that stays open: given a little at a time, and ended when it is said.

    For a program that answers what it is asked as it comes and ends at the
    end of its input. What is given (``give``, at most ``HELD_BYTES`` in all)
    is written to it as the run goes on, from the thread that reads its
    output, so a line that answers one question can ask the next. ``end``
    closes it; so does the end of the run.
    """

    def __init__(self, first: bytes = b"") -> None:
        self._waiting = bytearray()
        self._given = 0
        self._ended = threading.Event()
        self.give(first)

    def give(self, more: bytes) -> None:
        if self._given + len(more) > HELD_BYTES:
            raise ValueError("held input is a few questions, not a task")
        self._given += len(more)
        self._waiting += more

    def end(self) -> None:
        self._ended.set()

    @property
    def ended(self) -> bool:
        return self._ended.is_set()

    def take(self) -> bytes:
        """What was given and not written yet."""
        waiting = bytes(self._waiting)
        self._waiting.clear()
        return waiting


@dataclass(frozen=True)
class Limits:
    """What a client may take of time and of this process's memory."""

    #: The whole run, from the start of the client.
    seconds: float
    #: How long a client that was asked to end has to end by itself.
    grace: float = 5.0
    #: All a client may write to its standard output, and one line of it.
    output_bytes: int = 32 * 1024 * 1024
    line_bytes: int = 4 * 1024 * 1024
    #: How much of the end of its standard error is kept.
    error_bytes: int = 64 * 1024


@dataclass(frozen=True)
class Ended:
    """How a run of a client ended, and whether all of it did."""

    how: How
    #: The client's exit status, or the signal that ended it. Both ``None``: not known.
    exit: int | None
    signal: int | None
    #: Why the program could not be started at all (and the error number), if it could not.
    unstarted: str | None
    unstarted_errno: int | None
    #: Processes of the run that could not be ended. ``None``: nobody said, so not known.
    left: int | None
    #: The supervisor refused to start anything, and why.
    refused: str | None
    #: What failed while the output was read (the kind of error, not its words), if anything.
    unread: str | None
    #: The end of what the client wrote to its standard error.
    error_output: str
    seconds: float

    @property
    def all_ended(self) -> bool:
        """Whether it is known that nothing of the run is still there."""
        return self.left == 0


class _Lines:
    """Whole lines out of chunks, with a bound on one line and on all of them."""

    def __init__(
        self,
        limits: Limits,
        deliver: Callable[[bytes], None],
        raw: Callable[[bytes], None] | None = None,
    ) -> None:
        self._limits = limits
        self._deliver = deliver
        self._raw = raw
        self._rest = b""
        self._seen = 0
        self.over = False
        #: The kind of error the caller's reading of a line raised. Nothing is given after it.
        self.failed: str | None = None

    def _give(self, line: bytes) -> None:
        if self.failed is not None:
            return
        try:
            self._deliver(line)
        except Exception as error:
            # The caller's reading, or whoever it tells, failed. The run is ended and waited
            # for like any other: the error's words are not kept, they may quote the line.
            self.failed = type(error).__name__

    def take(self, chunk: bytes) -> None:
        if self.over or self.failed is not None:
            return
        self._seen += len(chunk)
        if self._seen > self._limits.output_bytes:
            self.over = True
            return
        if self._raw is not None:
            self._raw(chunk)
        *whole, self._rest = (self._rest + chunk).split(b"\n")
        for line in whole:
            if len(line) > self._limits.line_bytes:
                self.over = True
                return
            self._give(line)
        if len(self._rest) > self._limits.line_bytes:
            self.over = True

    def end(self) -> None:
        """What a client wrote last without ending the line is a line too."""
        if self._rest and not self.over:
            self._give(self._rest)
        self._rest = b""


def run(
    program: Sequence[str],
    *,
    environment: Mapping[str, str],
    directory: Path,
    said: Path | Held,
    limits: Limits,
    line: Callable[[bytes], None],
    cancel: threading.Event | None = None,
    python: str = sys.executable,
    raw: Callable[[bytes], None] | None = None,
) -> Ended:
    """Run a program to the end of everything it started. Raises nothing for what the program does.

    ``said`` is the file the program reads as its standard input, or a
    standard input held open (``Held``). ``line`` is called with each line of
    its standard output as it comes, in this thread; when it raises, the run
    is ended (``unread``). ``raw``, when given, is called first with the bytes
    exactly as they came, within the output limit: a line loses whether it
    ended with a newline. ``cancel`` ends the run when it is set.

    The run is over when the supervisor has said so, or is gone. Until then
    this call does not return: a caller that was told "cancelled" while
    something of the run still writes to the working directory was told
    something false. A program that cannot be started (nor its supervisor,
    nor in its directory) is an end too: ``unstarted``, with nothing left.

    Whether the run is to be started at all is asked last right before the
    supervisor is: a run that was cancelled, or has no time left, by then is
    not started and nothing is given the task (``cancelled`` or ``timeout``,
    with nothing left). Once the supervisor is started, an end asked for is
    an end of a run that may have begun: its client may have its input.

    A run that ended by itself is one whose supervisor says so too: an end
    the supervisor reports for another reason (its own time, a signal) is
    that end, whatever the client's status (``timeout``, ``interrupted``).
    """
    began = time.monotonic()
    _reap_left()
    stopped = _stopped(cancel, limits, began)
    if stopped is not None:
        return _not_begun(stopped, began)
    holding = said if isinstance(said, Held) else None
    # Every handle is closed again if anything of the start fails, the second pipe included.
    handles: list[int] = []
    open_streams: selectors.BaseSelector | None = None
    try:
        status_read, status_write = os.pipe()
        handles += (status_read, status_write)
        control_read, control_write = os.pipe()
        handles += (control_read, control_write)
        # Made before the start: nothing that may fail is left between the start and the
        # reading of what the run writes.
        open_streams = selectors.DefaultSelector()
        with contextlib.ExitStack() as files:
            standard_input = (
                subprocess.PIPE if isinstance(said, Held) else files.enter_context(said.open("rb"))
            )
            # The last look before the start: the run's caller may have ended it meanwhile.
            stopped = _stopped(cancel, limits, began)
            if stopped is not None:
                raise _NotBegun(stopped)
            child = subprocess.Popen(
                [
                    python,
                    "-I",
                    "-B",
                    str(SUPERVISOR),
                    str(status_write),
                    str(control_read),
                    f"{limits.grace:g}",
                    # A backstop for an adapter that is stuck: the adapter's own clock is first.
                    f"{limits.seconds + limits.grace + 5:g}",
                    *program,
                ],
                stdin=standard_input,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dict(environment),
                cwd=directory,
                pass_fds=(status_write, control_read),
                start_new_session=True,
            )
    except BaseException as error:
        for handle in handles:
            with contextlib.suppress(OSError):
                os.close(handle)
        if open_streams is not None:
            open_streams.close()
        if isinstance(error, _NotBegun):
            return _not_begun(error.how, began)
        if isinstance(error, OSError):
            return _unstarted(error, began)
        raise
    os.close(status_write)
    os.close(control_read)
    assert child.stdout is not None and child.stderr is not None and open_streams is not None

    lines = _Lines(limits, line, raw)
    kept_error = bytearray()
    said_at_end = bytearray()
    how: How = "exited"
    asked_at: float | None = None
    #: What failed after the start, while the run was watched: its end is then not known.
    lost_hold: str | None = None
    # How long the supervisor has, once asked, to end everything and say so.
    patience = limits.grace + supervisor.SWEEP_SECONDS + 5

    def ask(why: How) -> None:
        nonlocal how, asked_at, control_write
        if asked_at is None:
            how, asked_at = why, time.monotonic()
            os.close(control_write)
            control_write = -1

    def let_go() -> None:
        """The end of a held input."""
        if child.stdin is not None and not child.stdin.closed:
            with contextlib.suppress(OSError):
                child.stdin.close()

    def hand_on() -> None:
        """What was given to a held input since it was last looked at, then its end."""
        if holding is None or child.stdin is None or child.stdin.closed:
            return
        waiting = holding.take()
        if waiting and asked_at is None:
            with contextlib.suppress(OSError):
                child.stdin.write(waiting)
                child.stdin.flush()
        if holding.ended or asked_at is not None:
            let_go()

    try:
        for stream, name in ((child.stdout, "out"), (child.stderr, "err")):
            os.set_blocking(stream.fileno(), False)
            open_streams.register(stream, selectors.EVENT_READ, name)
        os.set_blocking(status_read, False)
        open_streams.register(status_read, selectors.EVENT_READ, "status")
        lost = False
        while open_streams.get_map():
            now = time.monotonic()
            hand_on()
            if asked_at is None:
                if cancel is not None and cancel.is_set():
                    ask("cancelled")
                elif now - began >= limits.seconds:
                    ask("timeout")
                elif lines.over:
                    ask("overflow")
                elif lines.failed is not None:
                    ask("unread")
            elif now - asked_at >= patience and not lost:
                # The supervisor itself does not end. Nothing more can be known of the run.
                lost = True
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(child.pid, signal.SIGKILL)
            elif lost and now - asked_at >= patience + 5:
                break  # Something holds the pipes that is nobody's any more.
            for key, _ in open_streams.select(timeout=0.1):
                handle = key.fd
                try:
                    chunk = os.read(handle, 1 << 16)
                except BlockingIOError:
                    continue
                if not chunk:
                    open_streams.unregister(key.fileobj)
                    continue
                if key.data == "out":
                    lines.take(chunk)
                elif key.data == "err":
                    kept_error += chunk
                    # Its end, and nothing at all when nothing is to be kept.
                    del kept_error[: max(0, len(kept_error) - limits.error_bytes)]
                elif len(said_at_end) < 1 << 16:
                    said_at_end += chunk
        if not lines.over:
            lines.end()
        if lines.failed is not None and how == "exited":
            how = "unread"
    except Exception as failed:
        # Watching the run failed (no descriptor left, say). It is ended all the same, and
        # its end is known only from what its supervisor says once it has ended.
        lost_hold = type(failed).__name__
        ask("unread")
    finally:
        let_go()
        open_streams.close()
        if control_write >= 0:
            os.close(control_write)
        child.stdout.close()
        child.stderr.close()
        killed = False
        #: The supervisor could not be reaped in time: nothing of the run is known to have ended.
        unreaped = False
        try:
            try:
                child.wait(timeout=5 if lost_hold is None else patience)
            except subprocess.TimeoutExpired:
                killed = True
                child.kill()
                try:
                    child.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Whatever holds it, the caller is not held with it.
                    unreaped = True
                    _reap_later(child)
            if lost_hold is not None and not killed:
                # The supervisor ended by itself: what it said is in the pipe.
                with contextlib.suppress(OSError):
                    while len(said_at_end) < 1 << 16 and (chunk := os.read(status_read, 1 << 16)):
                        said_at_end += chunk
        finally:
            os.close(status_read)

    told: dict[str, object] = {}
    try:
        parsed = json.loads(said_at_end.decode("utf-8", "replace").strip() or "{}")
        if isinstance(parsed, dict):
            told = parsed
    except ValueError:
        pass

    def number(name: str) -> int | None:
        value = told.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    def text(name: str) -> str | None:
        value = told.get(name)
        return value if isinstance(value, str) else None

    # The supervisor's word on why the client ended. One that did not end by itself was ended:
    # by the supervisor's own time, or by whatever stopped the supervisor.
    ended_by = text("ended")
    left: int | None
    if unreaped:
        left = None
    elif "refused" in told or "unstarted" in told:
        # A supervisor that started nothing left nothing.
        left = 0
    else:
        left = number("left")
    if how == "exited" and "ended" in told and ended_by != "exited":
        how = "timeout" if ended_by == "deadline" else "interrupted"
    return Ended(
        how=how,
        exit=number("exit"),
        signal=number("signal"),
        unstarted=text("unstarted"),
        unstarted_errno=number("errno"),
        left=left,
        refused=text("refused"),
        unread=lines.failed or lost_hold,
        error_output=bytes(kept_error).decode("utf-8", "replace"),
        seconds=round(time.monotonic() - began, 3),
    )


#: Supervisors that were not reaped in time and had no thread to wait for them: each later
#: run reaps those that have ended (``_reap_left``).
_LEFT: list[subprocess.Popen[bytes]] = []
_LEFT_LOCK = threading.Lock()


def _reap_later(child: subprocess.Popen[bytes]) -> None:
    """Have a supervisor reaped when it ends, by a thread of its own, or, when none can be
    started now, by the next run."""
    try:
        threading.Thread(target=child.wait, name="reap-supervisor", daemon=True).start()
    except RuntimeError:
        with _LEFT_LOCK:
            _LEFT.append(child)


def _reap_left() -> None:
    """Reap each supervisor left to a later run that has ended by now."""
    with _LEFT_LOCK:
        _LEFT[:] = [child for child in _LEFT if child.poll() is None]


class _NotBegun(Exception):
    def __init__(self, how: How) -> None:
        self.how = how


def _stopped(cancel: threading.Event | None, limits: Limits, began: float) -> How | None:
    """Whether a run is not to be started: its caller ended it, or its time is up."""
    if cancel is not None and cancel.is_set():
        return "cancelled"
    if limits.seconds - (time.monotonic() - began) <= 0:
        return "timeout"
    return None


def _not_begun(how: How, began: float) -> Ended:
    """A run that was ended before it began: nothing was started, nothing is left."""
    return Ended(
        how=how,
        exit=None,
        signal=None,
        unstarted=None,
        unstarted_errno=None,
        left=0,
        refused=None,
        unread=None,
        error_output="",
        seconds=round(time.monotonic() - began, 3),
    )


def _unstarted(error: OSError, began: float) -> Ended:
    """A run that could not be started here: nothing of it was there, nothing is left."""
    return Ended(
        how="exited",
        exit=None,
        signal=None,
        unstarted=error.strerror or type(error).__name__,
        unstarted_errno=error.errno,
        left=0,
        refused=None,
        unread=None,
        error_output="",
        seconds=round(time.monotonic() - began, 3),
    )
