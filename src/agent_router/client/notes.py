"""What a front end remembers of a request from one of its runs to the next.

A prompt can reach the hook more than once: a client delivers an event again,
or two hook entries of one client both run for it. Every run makes the same
key from the event. Without a memory each of them would start from nothing,
and a run that reached no router would say that nothing was started of a
prompt whose earlier run handed it over and never learned what became of it.

So a request is noted before its first byte is sent, under its key. A note
says which request it is of (its fingerprint, which is what a router compares
a repeated asking by), where the request went, the installation and the
router that greeted there, and one of two things: ``asked``, the request is
on its way or was and nothing settled it; or ``run``, the router answered
with this run. It goes
when nothing was ever sent, or when the router refused the first asking. A
run that finds a note goes on where the note says the request went, whichever
installation its own environment selects, and starts from what the note says:
from "not known", or from "this prompt is that run".

The router is still asked every time it can be, and its answer is what is
said. The note speaks only when the router cannot be reached or refuses the
later asking.

The notes are files of the user alone, in one place for all installations of
that user (``~/.local/state/agent-router/run/asked``). A note holds the two
words, a run's id, a router's name, an installation's directory and the
digest of a request, and nothing of the task. It is only ever added to: what
it said stays whole when a later line cannot be written, and the last whole
line is what it says. A line that was cut short is no JSON document and is
passed over; a line that is one and is not a line this version writes was
written by a version that knows more, and makes the note one this version
cannot read. That goes for what lies after the last end of a line as well: a
whole document there lacks only its end of line, and the next line that is
added would give it one. One
run at a time holds a note (``flock``): two runs for one prompt take their
turns, and the second one sees how the first one ended. A note is forgotten
thirty days after it was last written or confirmed.

Four things hold for a note whoever uses it, the hook or the command a
person runs with a request's key, and they are kept here and not by the
callers:

* **A note is of one request.** A key that was used for one request is not
  used for another: a request with another fingerprint is not written into
  the note (``Other``), and so it is not sent. Otherwise a second task
  under an old key would go where the first one went, and be started there
  when the first one never arrived.
* **A note names one destination.** Once it says where a request went, no
  line is added that says it went to another installation or another router,
  and a receipt from another one is not written into it. A run that it names
  is not replaced by another run.
* **Only a note that held nothing is ever removed** by the run that made it.
  What an earlier run wrote is not this run's to remove.
* **A note that cannot be read says nothing, and that is not "nothing was
  sent".** A note that holds something and no line of a note, a line this
  version does not know, or more than a note ever holds, cannot be taken
  (``Unreadable``): whoever cannot take it sends nothing. Only a file of no
  bytes at all is a note in which nothing was written. A note is never made
  to hold more than a note holds either: a line that would is not written.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import json
import os
import re
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ..basics import RUN_DIRECTORY, home_of
from ..interface.wire import own_directory

#: The directory of the notes, beside the directories of the sockets.
NOTES = "asked"
#: A note is forgotten after this long. No client delivers a prompt again that
#: late, and a person who still has the command it was given can run it all
#: the same: the router knows the key or it does not.
KEPT_S = 30 * 24 * 3600
#: A note is a few lines. One that grew past this is not one: it is not read,
#: and no line is added that would make it so.
LIMIT = 1024 * 1024
_NAME = re.compile(r"[0-9a-f]{32}")
_ROUTER = re.compile(r"[0-9a-f]{32}")
_RUN = re.compile(r"run_[0-9a-f]{32}")
_OF = re.compile(r"sha256:[0-9a-f]{64}")
_FIELDS = frozenset({"said", "to", "of", "router", "run"})
_STEP = 0.05


class Busy(Exception):
    """Another run holds the note of this request and did not let go of it in time."""


class Unreadable(OSError):
    """A note is there and cannot be read as one. Where the request went is not known."""


class Other(OSError):
    """The note is of another request than the one that is asked for under its key."""


@dataclass(frozen=True)
class Said:
    """One line of a note."""

    state: Literal["asked", "run"]
    #: Where the request went.
    installation: Path
    #: Which request: its fingerprint (``TaskRequest.fingerprint``).
    of: str
    router: str | None = None
    run: str | None = None

    def line(self) -> bytes:
        document = {
            "said": self.state,
            "to": os.fsdecode(self.installation),
            "of": self.of,
            "router": self.router,
            "run": self.run,
        }
        return json.dumps(document, separators=(",", ":")).encode("ascii") + b"\n"

    @classmethod
    def read(cls, document: object) -> Said | None:
        """A document as the line of a note it is, or ``None`` for anything else."""
        if not isinstance(document, dict) or set(document) != _FIELDS:
            return None
        state, to, of, router, run = (
            document[name] for name in ("said", "to", "of", "router", "run")
        )
        if (
            state not in ("asked", "run")
            or not isinstance(to, str)
            or not os.path.isabs(to)
            or "\x00" in to
            or not (isinstance(of, str) and _OF.fullmatch(of))
            or not (router is None or (isinstance(router, str) and _ROUTER.fullmatch(router)))
            or (state == "run") != (isinstance(run, str) and bool(_RUN.fullmatch(run)))
            or (state == "asked" and run is not None)
        ):
            return None
        return cls(state, Path(to), of, router, run)


def directory(*, make: bool = False) -> Path:
    """Where this user's notes are. With ``make``, made for this user alone, or ``OSError``."""
    path = Path(home_of(os.environ)) / RUN_DIRECTORY / NOTES
    if make:
        own_directory(path)
    return path


def _last(handle: int) -> Said | None:
    """What a note says: its last whole line. ``None``: nothing was ever written in it.

    All of it is read. Lines that were cut short can lie after the last whole
    one, however many, and they do not hide it: a line that was cut short is
    the beginning of a JSON document and never a whole one. A line that is a
    whole document and not a line of a note as this version writes it was
    written by another version, and what it says cannot be passed over.
    Raises ``Unreadable`` for that, for a line the reader gives up on
    without saying where it ends, and for a note that holds something and no
    line of a note.

    What lies after the last end of a line is read by the same rule. A whole
    document there is a line that lacks nothing but its end, and the next
    line that is added gives it one (``Note._say``): so it says now what it
    would say then, and a document of another version stops the reader before
    anything is sent or added, not after.
    """
    size = os.fstat(handle).st_size
    if size > LIMIT:
        raise Unreadable(errno.EFBIG, "the note is larger than a note gets")
    data = b""
    while len(data) < size:
        more = os.pread(handle, size - len(data), len(data))
        if not more:
            break
        data += more
    last: Said | None = None
    for line in data.split(b"\n"):
        try:
            document = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # Cut short, or nothing at all between two ends of a line.
            continue
        except (ValueError, RecursionError):
            # The reader gave up on it: nested too deep, or a number too long
            # for it. That says nothing of bytes that are missing, so the
            # line may be a whole one, and what it says is not known.
            raise Unreadable(
                errno.ENOTSUP, "the note holds a line this version of the router cannot read"
            ) from None
        said = Said.read(document)
        if said is None:
            raise Unreadable(
                errno.ENOTSUP, "the note holds a line this version of the router does not know"
            )
        last = said
    if last is None and data:
        raise Unreadable(errno.EILSEQ, "the note holds no line of a note")
    return last


class Note:
    """The note of one request.

    ``take`` first. Then ``write`` before the request is sent, and at the end
    one of ``settle`` (the router's receipt), ``drop`` (never sent, or refused
    at the first asking) and ``close`` (left as it is for the next run).
    """

    def __init__(self, key: str) -> None:
        self._name = hashlib.sha256(key.encode()).hexdigest()[:32]
        self._path: Path | None = None
        self._handle: int | None = None
        #: The last whole line, when there is one.
        self.says: Said | None = None
        #: An earlier run sent the request, or was about to, and nothing settled it.
        self.earlier = False
        #: The note held nothing when this run took it: no earlier run wrote in it.
        self.fresh = False

    @property
    def taken(self) -> bool:
        return self._handle is not None

    @property
    def run(self) -> str | None:
        """The run an earlier run of the hook, or the person's command, got a receipt for."""
        return self.says.run if self.says is not None else None

    @property
    def router(self) -> str | None:
        """The router the request went to, when one had greeted."""
        return self.says.router if self.says is not None else None

    @property
    def installation(self) -> Path | None:
        """The installation the request went to."""
        return self.says.installation if self.says is not None else None

    @property
    def of(self) -> str | None:
        """The fingerprint of the request the note is of."""
        return self.says.of if self.says is not None else None

    @property
    def path(self) -> Path:
        """Where the note is, for a message to a person."""
        return self._path or directory() / self._name

    def _read(self, handle: int) -> None:
        self.says = _last(handle)
        # An empty note was made by a run that ended before it sent anything.
        self.earlier = self.says is not None and self.says.state != "run"

    def take(self, left: Callable[[], float], margin: float = 0.5) -> bool:
        """Take the note for this run. Returns whether an earlier run left it unsettled.

        Waits for a run that holds it while ``left()`` is more than ``margin``,
        then raises ``Busy``. Raises ``OSError`` when no note can be kept
        here. A note that cannot be read as one is not taken (``Unreadable``).
        """
        self._path = directory() / self._name
        kept = directory(make=True)
        _forget_old(kept)
        path = kept / self._name
        flags = os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW | os.O_CLOEXEC
        while self._handle is None:
            handle: int | None = os.open(path, flags | os.O_CREAT, 0o600)
            assert handle is not None
            try:
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if left() < margin:
                            raise Busy from None
                        time.sleep(_STEP)
                # The run that held it may have dropped it: then this is a file
                # nobody finds any more, and the note is made anew.
                with contextlib.suppress(FileNotFoundError):
                    if os.fstat(handle).st_ino == os.lstat(path).st_ino:
                        self._handle, handle = handle, None
            finally:
                if handle is not None:
                    os.close(handle)
        self._path = path
        try:
            self._read(self._handle)
        except OSError:
            self.close()
            raise
        self.fresh = self.says is None
        return self.earlier

    def peek(self) -> None:
        """Read what the note says without taking it: for a run that could not take it.

        Whoever holds the note only adds whole lines to it, so what is read is
        something the note said. Nothing is made. A note that is not there
        says nothing; one that is there and cannot be read as a note is taken
        for a request on its way, which is what its holder is about.
        """
        with contextlib.suppress(OSError):
            handle = os.open(directory() / self._name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                self._read(handle)
            except Unreadable:
                self.says, self.earlier = None, True
            finally:
                os.close(handle)

    def _say(self, said: Said) -> None:
        """Add a line. What the note said before stays, whatever happens to this line."""
        assert self._handle is not None
        if said == self.says:
            # Said again is confirmed: the thirty days count from now. When
            # the time cannot be set, the line is written again: that says
            # the same, counts from now as well, and fails aloud if it fails.
            try:
                os.utime(self._handle)
                return
            except OSError:
                pass
        line = said.line()
        size = os.fstat(self._handle).st_size
        if size and os.pread(self._handle, 1, size - 1) != b"\n":
            # A line that was cut short is ended, so that it stays a line of its own.
            line = b"\n" + line
        if size + len(line) > LIMIT:
            # Written, it would make the note one that nobody reads any more.
            raise OSError(errno.EFBIG, "the note is full")
        if os.write(self._handle, line) != len(line):
            raise OSError(errno.EIO, "the note was cut short")
        os.fsync(self._handle)
        if not size and self._path is not None:
            # The first line of a new note: its name is kept as well as its content.
            kept = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            try:
                os.fsync(kept)
            finally:
                os.close(kept)
        self.says, self.earlier = said, said.state != "run"

    def _there(self, installation: Path, router: str | None) -> bool:
        """Whether a place is the one the note names, as far as the note names one."""
        said = self.says
        return said is None or (
            said.installation == installation
            and (said.router is None or router is None or said.router == router)
        )

    def write(self, installation: Path, router: str | None, of: str) -> None:
        """Say that the request with fingerprint ``of`` is on its way, and where to.

        Raises ``OSError`` when the line cannot be written, when the note is
        of another request (``Other``) and when it says that the request went
        elsewhere: then nothing is to be sent. A note that names a run goes
        on naming it.
        """
        if self._handle is None:
            raise OSError(errno.EBADF, "the note is not held")
        said = self.says
        if said is not None and said.of != of:
            raise Other(errno.EEXIST, "the note is of another request")
        if not self._there(installation, router):
            raise OSError(errno.EEXIST, "the note says that this request went elsewhere")
        if said is not None and said.state == "run":
            self._say(said)
        else:
            self._say(Said("asked", installation, of, router or (said.router if said else None)))

    def settle(self, installation: Path, run: str, router: str | None, of: str) -> bool:
        """The router answered with this run. The note says so from now on, and is let go.

        ``False``: the note says something this receipt contradicts, another
        request, another place or another run, and it was left saying that.
        Raises ``OSError`` when the line cannot be written or confirmed.
        """
        if self._handle is None:
            return False
        try:
            said = self.says
            if not _RUN.fullmatch(run) or not self._there(installation, router):
                return False
            if said is not None and (said.of != of or (said.state == "run" and said.run != run)):
                return False
            self._say(Said("run", installation, of, router or (said.router if said else None), run))
            return True
        finally:
            self.close()

    def drop(self) -> None:
        """Nothing is to be remembered: the request was never sent, or its first asking refused.

        Only for a note that held nothing when this run took it. What an
        earlier run wrote stays.
        """
        if self._handle is None or self._path is None:
            return
        if self.fresh:
            with contextlib.suppress(OSError):
                os.unlink(self._path)
        self.close()

    def close(self) -> None:
        """Let go of the note and leave it as it is."""
        if self._handle is not None:
            os.close(self._handle)
            self._handle = None


def _forget_old(kept: Path) -> None:
    """Remove the notes nobody wrote to for ``KEPT_S``, and nothing else that lies there.

    A note is removed by whoever holds it. One that a run holds right now is
    that run's, however old it is.
    """
    horizon = time.time() - KEPT_S
    with contextlib.suppress(OSError), os.scandir(kept) as entries:
        for entry in entries:
            if not _NAME.fullmatch(entry.name):
                continue
            with contextlib.suppress(OSError):
                found = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(found.st_mode) or found.st_mtime >= horizon:
                    continue
                handle = os.open(entry.path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    now = os.fstat(handle)
                    if (
                        stat.S_ISREG(now.st_mode)
                        and now.st_mtime < horizon
                        and now.st_ino == os.lstat(entry.path).st_ino
                    ):
                        os.unlink(entry.path)
                finally:
                    os.close(handle)
