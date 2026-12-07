"""What several programs of the router have to agree on, with the standard library alone.

The hook is started for every prompt and has to say something true even when
the rest of the router cannot be loaded in its time. So the few rules it shares
with everything else live here, where importing them costs nothing: which
installation is meant, how a path is spelled, how an amount is spelled.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from decimal import (
    MAX_EMAX,
    MIN_EMIN,
    ROUND_HALF_EVEN,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
)
from pathlib import Path, PurePosixPath

#: Where the sockets and the hook's notes of a user are, below the home
#: directory. Not an XDG location on purpose: a client hands only a few
#: variables on to what it starts, and every front end of one user has to
#: arrive at the same place.
RUN_DIRECTORY = ".local/state/agent-router/run"

#: Where a program the router starts finds programs: a child client, a check, the program
#: that reads a ``vault:`` reference. Not the person's ``PATH``: a directory of theirs before
#: ``/usr/bin`` would decide what such a program's ``git`` is.
PATH = "/usr/local/bin:/usr/bin:/bin"


def home_of(environ: Mapping[str, str] | None = None) -> str:
    """The home directory a process with this environment has, as ``~`` is read there.

    A variable that is set counts, also when it is empty: ``HOME=`` is the
    root directory, as it is for ``os.path.expanduser``. Only a process
    without the variable is asked for its user's own directory.
    """
    if environ is None or "HOME" not in environ:
        return os.path.expanduser("~")
    return environ["HOME"].rstrip("/") or "/"


def installed_directory(
    named: str | os.PathLike[str] | None = None, *, environ: Mapping[str, str] | None = None
) -> Path:
    """The configuration directory of this installation.

    The one that was named, or ``AGENT_ROUTER_CONFIG_DIR``, or ``agent-router``
    under the user's configuration directory. Every program of the router
    finds it the same way: the command line, the MCP front end and the hook.

    ``environ`` is the environment to read instead of this process's own: what
    a program started by somebody else would find (``client status``).
    """
    if named:
        return Path(named)
    if environ is None:
        environ = os.environ
    config = environ.get("XDG_CONFIG_HOME") or str(Path(home_of(environ)) / ".config")
    return Path(environ.get("AGENT_ROUTER_CONFIG_DIR") or Path(config) / "agent-router")


def is_canonical_path(path: str) -> bool:
    """Absolute, normalized POSIX path without traversal or a trailing slash."""
    pure = PurePosixPath(path)
    return (
        pure.is_absolute() and ".." not in pure.parts and str(pure) == path and "\x00" not in path
    )


#: The arithmetic of amounts: exact for every amount a contract can hold, and rounded one
#: way where it rounds, whatever decimal context the caller has set. What is digested is
#: what this gives, so that a document counted under one context reads the same in another.
#: Every field is given: one left out is taken from ``decimal.DefaultContext``, which is the
#: process's to set.
DECIMAL = Context(
    prec=40,
    rounding=ROUND_HALF_EVEN,
    Emin=MIN_EMIN,
    Emax=MAX_EMAX,
    capitals=1,
    clamp=0,
    flags=[],
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def canonical_usd(amount: Decimal) -> Decimal:
    """One amount, one wire form: no exponent, no trailing zeros ("1.00" and 1.0 are "1").

    Digests and request fingerprints are taken over the serialized document, so
    equal amounts must serialize equally.
    """
    if amount == 0:
        return Decimal(0)  # zero has one spelling, whatever its sign or exponent
    return Decimal(format(amount.normalize(DECIMAL), "f"))
