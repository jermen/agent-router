"""One deadline for everything the hook does once a prompt asked for routing.

A client gives a hook a time of its own and goes on without the hook's answer
when that is up. For a prompt that asked for routing that would be the one
outcome nothing is allowed to have: the prompt let through as an ordinary one.
So the hook stops itself well before, wherever it is, and says what it knows.

Nothing of the router is loaded here. The clock starts before its code does.
"""

from __future__ import annotations

import contextlib
import signal
import threading
import time
from collections.abc import Callable, Iterator

#: How long the hook takes for a prompt that asked for routing, from the moment
#: it was recognized to its answer: loading the router's code, finding the
#: project, finding the router and the whole exchange with it. The installed
#: entry gives the hook three times this, so the client does not have to give
#: up on it.
DEADLINE = 10.0


class Overdue(BaseException):
    """The hook's own time is up. Not an ``Exception``: nothing on the way may swallow it."""


@contextlib.contextmanager
def within(seconds: float) -> Iterator[Callable[[], float]]:
    """Run a block under one deadline, counted from here. Yields what is left of it.

    Where the system has an interval timer and this is the main thread, the
    block is interrupted when the time is up, wherever it is: reading a module,
    looking for the project, waiting for the socket (``Overdue``). Elsewhere
    the deadline still bounds the exchange with the router, which is given
    what is left and no more.
    """
    end = time.monotonic() + seconds

    def left() -> float:
        return end - time.monotonic()

    def overdue(*_: object) -> None:
        raise Overdue

    armed = (
        seconds > 0
        and hasattr(signal, "setitimer")
        and threading.current_thread() is threading.main_thread()
    )
    if armed:
        before = signal.signal(signal.SIGALRM, overdue)
        signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield left
    finally:
        if armed:
            signal.setitimer(signal.ITIMER_REAL, 0)
            # ``None``: the handler before was not one of Python's to put back.
            signal.signal(signal.SIGALRM, before if before is not None else signal.SIG_DFL)
