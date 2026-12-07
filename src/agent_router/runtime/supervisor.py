"""Run one program so that everything it starts ends with it. Standard library only, Linux only.

This file is started as a program of its own, by path, between an adapter
and a vendor's client (``python -I supervisor.py STATUS CONTROL GRACE
DEADLINE PROGRAM [ARGUMENT ...]``). It imports nothing of the router: what
it does has to hold whatever the router's process is doing, and after the
router's process is gone.

Why a process in between. A client starts helpers in sessions and process
groups of their own (a tool's shell, a sandbox, whatever a command leaves
behind), and neither a signal to the client nor a kill of its process group
reaches them. A process that has made itself a child subreaper
(``PR_SET_CHILD_SUBREAPER``) is the parent every orphan below it comes to,
whatever session it made for itself, so the chain of parents in ``/proc``
leads from each of them to this process. Ending "the run" is then ending
every process on such a chain until there is none.

What it is told and what it says:

* its standard input, output and error are the client's: it reads and writes
  none of them;
* ``CONTROL`` is the reading end of a pipe the adapter holds. When it ends
  (the adapter closed it, or is gone) the run is ended;
* ``STATUS`` is the writing end of a pipe. One line of JSON is written to it
  when everything has ended, and nothing before. No line means that this
  process did not get that far, and whoever reads says the run's end is not
  known.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37
#: How long what is left is killed again before it is said to be left.
SWEEP_SECONDS = 5.0
_PAUSE = 0.02
#: This program could not do what it is for, and started nothing.
REFUSED = 70


def adopt_orphans() -> str | None:
    """Make this process the parent of every orphan below it. Returns why not, if not."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
            return f"prctl: {os.strerror(ctypes.get_errno())}"
        is_set = ctypes.c_int(0)
        if (
            libc.prctl(PR_GET_CHILD_SUBREAPER, ctypes.byref(is_set), 0, 0, 0) != 0
            or not is_set.value
        ):
            return "prctl: the attribute is not set"
    except (OSError, AttributeError) as error:
        return f"prctl: {error}"
    return None


def parents(proc: Path = Path("/proc")) -> dict[int, int]:
    """Every process there is with its parent, zombies included.

    The leader of a process with several threads reads as a zombie while its
    other threads still hold its children. Left out, it breaks the chain to
    them, and they are found by nobody.
    """
    found: dict[int, int] = {}
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # The name of a program may hold anything, also a ")": the fields after the
            # last one are the state and the parent.
            fields = (entry / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
            found[int(entry.name)] = int(fields[1])
        except (OSError, IndexError, ValueError):
            continue
    return found


def descendants(of: int, proc: Path = Path("/proc")) -> set[int]:
    """Every process whose chain of parents leads to ``of``."""
    by_parent = parents(proc)
    found: set[int] = set()
    frontier = {of}
    while frontier:
        frontier = {pid for pid, parent in by_parent.items() if parent in frontier} - found
        found |= frontier
    return found


def reap() -> bool:
    """Wait for every child that has ended. Whether one is still there.

    ``False`` is the kernel's word that this process has no child at all.
    """
    try:
        while True:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid == 0:
                return True
    except ChildProcessError:
        return False


def sweep(
    of: int,
    seconds: float = SWEEP_SECONDS,
    proc: Path = Path("/proc"),
    children: Callable[[], bool] = reap,
) -> tuple[int, int]:
    """Kill everything below ``of`` until nothing is left. Returns (rounds, processes left).

    ``of`` is this process, a child subreaper, and ``children`` says whether
    it still has a child (``reap``). Nothing is left only when it has none:
    every process of the run leads to this one through a child of it. The
    look at ``/proc`` finds what to kill, and is not taken for that answer: it
    skips an entry it cannot read and one that ends while it looks. A process
    that started another between the look and the kill is found in the next
    round. When the time is up and a child is still there (a process this user
    may not signal, or one no look found) what is left is counted, and at
    least one.
    """
    until = time.monotonic() + seconds
    rounds = 0
    while True:
        running = children()
        left = descendants(of, proc)
        if not running:
            return rounds, 0
        if time.monotonic() >= until:
            return rounds, max(len(left), 1)
        rounds += 1
        for pid in left:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)
        time.sleep(_PAUSE)


def _readable(handle: int, seconds: float) -> bool:
    """Whether a descriptor can be read (its end counts) within some seconds.

    ``poll`` and not ``select``: ``select`` takes no descriptor above 1023, and
    the router's own process may well have that many open.
    """
    waiting = select.poll()
    waiting.register(handle, select.POLLIN | select.POLLHUP | select.POLLERR)
    return bool(waiting.poll(int(seconds * 1000)))


def _say(status: int, line: dict[str, object]) -> None:
    # Nobody may read any more. What had to end has ended all the same.
    with contextlib.suppress(OSError):
        os.write(status, (json.dumps(line, sort_keys=True) + "\n").encode())


def main(arguments: list[str]) -> int:
    try:
        status, control = int(arguments[0]), int(arguments[1])
        grace, deadline = float(arguments[2]), float(arguments[3])
        program = arguments[4:]
        if not program:
            raise ValueError
    except (IndexError, ValueError):
        print("usage: supervisor.py STATUS CONTROL GRACE DEADLINE PROGRAM [ARGUMENT ...]")
        return REFUSED
    for kept in (status, control):
        os.set_inheritable(kept, False)
    # "Ignore" is inherited across exec, and with it the kernel reaps every child by itself:
    # the client's status would be lost (``subprocess`` reads it as 0), and its own children
    # would inherit it too.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    refused = adopt_orphans()
    if refused is not None:
        # Without it a helper in a session of its own is nobody's to find. Nothing is started.
        _say(status, {"refused": refused})
        return REFUSED

    asked: list[str] = []
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda *_: asked.append("signal"))
    try:
        if _readable(control, 0) and not os.read(control, 1):
            asked.append("cancelled")
    except OSError:
        asked.append("cancelled")
    if asked:
        # Ended before it began: the client is not given its input at all.
        _say(status, {"ended": asked[0], "exit": None, "signal": None, "swept": 0, "left": 0})
        return 0
    try:
        client = subprocess.Popen(program, start_new_session=True)
    except OSError as error:
        _say(status, {"unstarted": error.strerror or type(error).__name__, "errno": error.errno})
        return 0
    began = time.monotonic()
    while client.poll() is None and not asked:
        if deadline and time.monotonic() - began >= deadline:
            asked.append("deadline")
            break
        try:
            readable = _readable(control, 0.05)
        except InterruptedError:
            continue
        if readable and not os.read(control, 1):
            asked.append("cancelled")

    if client.poll() is None:
        # Asked to end: the client first and in its own way, then whatever is left.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(client.pid, signal.SIGTERM)
        until = time.monotonic() + grace
        while client.poll() is None and time.monotonic() < until:
            time.sleep(_PAUSE)
        if client.poll() is None:
            client.kill()
        client.wait()
    code = client.returncode
    rounds, left = sweep(os.getpid())
    _say(
        status,
        {
            "ended": asked[0] if asked else "exited",
            "exit": code if code >= 0 else None,
            "signal": -code if code < 0 else None,
            "swept": rounds,
            "left": left,
            "seconds": round(time.monotonic() - began, 3),
        },
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
