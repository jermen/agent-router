"""The record of every tool call the router made or refused.

One line per step of a call, appended. A line holds who asked, which tool,
what was decided and how large the answer was, and digests of the arguments
and of the result. It holds nothing that was said in either
(``ToolCallRecord``), so the log can be read, shipped and kept without
becoming a copy of the tickets and hosts the calls were about.

A call that left the router has a ``dispatched`` line before it left and a
line of what came of it. A ``dispatched`` line alone is a call whose end
nobody wrote down (``unfinished``): it may have been made.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import stat
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from pydantic import ValidationError

from ..contracts.tools import ToolCallRecord


class Audit(Protocol):
    """Where the records go. ``record`` raises ``OSError`` when one cannot be kept.

    ``record`` may wait (a file's lock), so a broker calls it from a thread,
    in a copy of the context of whoever made the call. Which thread is the
    broker's to choose: one of the event loop's workers, or one of its own
    when the caller has given up, which is no worker of the loop's. So a log
    does not call back into the event loop.
    """

    def record(self, record: ToolCallRecord) -> None: ...


class MemoryAudit:
    """The records of one process, for the tests and for a check that keeps nothing."""

    def __init__(self) -> None:
        self.records: list[ToolCallRecord] = []

    def record(self, record: ToolCallRecord) -> None:
        self.records.append(record)


#: What a directory is opened for when it is only looked up from. To search a directory
#: is less than to read it: a file can be opened and made in one that cannot be listed,
#: and a log asks for no more than the system does.
_LOOKUP = getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))


class FileAudit:
    """An append-only file of the user alone, one JSON document per line.

    The file is opened once, when the log is made: a log that cannot be
    written is known before the first call, not after it.

    **Any number of writers.** Several processes, and several logs of one
    process, may append to one file. Each record is written under a lock on
    the file that all of them take (``flock``), and under it the writer first
    looks at how the file ends. A line that was cut short (a full disk, a
    process that died in the middle), by this writer or by any other, stays
    in the file as what it is and is ended before the record is written: the
    record is a line of its own and can be read, whoever wrote before it.
    A file whose lock cannot be taken is a record that cannot be kept
    (``OSError``), which is a call that is not made.

    **The lock is waited for a bounded time** (``wait_s``), and then the
    record is one that cannot be kept: a writer that hangs with the lock in
    its hand stops the calls of the others, each after that time, and not
    for good. ``record`` blocks while it waits. Whoever calls it from an
    event loop calls it from a thread (``Broker`` does).

    **A path is looked up as the system looks it up.** A whole path is used
    as it is written. One that is not is looked up from the directory the
    process is in when the log is made, which the log keeps open for that:
    after a fork, and wherever the process has gone to since, it is the same
    file, and the directory needs no name any more, so a log can be made in
    one that was removed. The directory is opened to be looked up from and
    not to be read: what the system needs of it to open the file (to search
    it, and to write it when the file is new) is all a log needs. No part of
    a path is rewritten: ``link/../file``
    goes through the link. The last part is not followed when it is a link.

    **A lock belongs to an open file, not to a process.** A process that was
    forked with a log open shares its parent's open file and so its lock:
    both would write under it at once, and a child that lives on would keep
    a dead parent's lock held. So a child closes what it inherited as soon
    as it exists (``os.register_at_fork``), and a log opens the file anew
    the first time it is used in another process than the one that made it.
    """

    #: How long a record waits for the file's lock before it is given up.
    WAIT_S = 5.0

    def __init__(self, path: Path, *, wait_s: float = WAIT_S) -> None:
        self._name = os.fspath(path)
        #: The directory a path that is not whole is looked up from. None: it is whole.
        self._from: int | None = None
        #: For whoever reads a message. The file is opened by ``_name``.
        self.path = Path(path)
        if not os.path.isabs(self._name):
            self._from = os.open(".", _LOOKUP | os.O_DIRECTORY | os.O_CLOEXEC)
            # A directory that was removed has no name to say. The file is found all the same.
            with contextlib.suppress(OSError):
                self.path = Path(os.path.join(os.getcwd(), self._name))
        self._wait = wait_s
        try:
            self._handle = self._open()
        except BaseException:
            self._left()
            raise
        self._owner = os.getpid()
        self._closed = False
        # The threads of this process. The file's lock is for everybody else.
        self._lock = threading.Lock()
        _LOGS.add(self)

    def _orphaned(self) -> None:
        """In a child, right after a fork: nothing of the parent's open file is kept."""
        # No other thread is in this process yet. A thread of the parent's may have held
        # the lock of the threads at the fork, and it is not here to let go of it.
        self._lock = threading.Lock()
        if self._handle >= 0:
            with contextlib.suppress(OSError):
                os.close(self._handle)
            self._handle = -1

    def _left(self) -> None:
        """Let go of the directory the path is looked up from."""
        if self._from is not None:
            with contextlib.suppress(OSError):
                os.close(self._from)
            self._from = None

    def _open(self) -> int:
        # Read as well: how the file ends is asked of the file that is appended to.
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        handle = os.open(self._name, flags, 0o600, dir_fd=self._from)
        found = os.fstat(handle)
        if (
            not stat.S_ISREG(found.st_mode)
            or found.st_uid != os.geteuid()
            or stat.S_IMODE(found.st_mode) & 0o077
        ):
            os.close(handle)
            raise PermissionError(f"{self.path} is not a file of this user alone")
        return handle

    def _held(self) -> OSError:
        return OSError(f"{self.path}: another writer held the log for {self._wait:g} s")

    def _taken(self, until: float) -> None:
        """Take the file's lock, or raise ``OSError`` when it is not free by ``until``."""
        while True:
            try:
                fcntl.flock(self._handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except BlockingIOError:
                if time.monotonic() >= until:
                    raise self._held() from None
                time.sleep(0.005)

    def record(self, record: ToolCallRecord) -> None:
        line = record.canonical_json().encode() + b"\n"
        # One wait for both locks: the threads behind a writer that waits do not each
        # wait the whole time again once it has given up.
        until = time.monotonic() + self._wait
        threads = self._lock
        if not threads.acquire(timeout=self._wait):
            raise self._held()
        try:
            self._write(line, until)
        finally:
            threads.release()

    def _write(self, line: bytes, until: float) -> None:
        if self._closed:
            raise OSError(f"{self.path}: the log is closed")
        if os.getpid() != self._owner:
            # Made in another process: its open file, and its lock, were the parent's.
            inherited, self._handle = self._handle, self._open()
            self._owner = os.getpid()
            if inherited >= 0:
                # A fork that did not come by the interpreter left it open.
                with contextlib.suppress(OSError):
                    os.close(inherited)
        self._taken(until)
        try:
            size = os.fstat(self._handle).st_size
            cut = size and os.pread(self._handle, 1, size - 1) != b"\n"
            # End what somebody cut short, so that this record is a line of its own.
            if cut and os.write(self._handle, b"\n") != 1:
                raise OSError(f"{self.path}: a line that was cut short could not be ended")
            if os.write(self._handle, line) != len(line):
                # What arrived of it is ended by whoever writes next.
                raise OSError(f"{self.path}: a record was cut short")
        finally:
            fcntl.flock(self._handle, fcntl.LOCK_UN)

    def close(self) -> None:
        with self._lock:
            # Closed for good: its number may be another file's a moment later.
            self._closed = True
            if self._handle >= 0:
                with contextlib.suppress(OSError):
                    os.close(self._handle)
                self._handle = -1
            self._left()


#: The logs of this process that are open, for the child of a fork to let go of.
_LOGS: weakref.WeakSet[FileAudit] = weakref.WeakSet()


def _in_a_child() -> None:
    for log in list(_LOGS):
        log._orphaned()


os.register_at_fork(after_in_child=_in_a_child)


@dataclass(frozen=True)
class Log:
    """What a log file holds."""

    records: tuple[ToolCallRecord, ...]
    #: Lines that are not a whole JSON document: cut short, or not written by the router.
    damaged: int = 0
    #: Whole documents that are not a record as this version writes it: another
    #: version's, or somebody else's. Nothing is lost of them, and nothing is
    #: guessed about them: they are counted and left where they are.
    unread: int = 0


def read(path: Path) -> Log:
    """The records of a log, in the order they were written, and how many lines are none.

    Nothing wrote such a log before this format (ADR 0012), so a file has no
    older records to be read another way. A later format changes the
    contract's version, and its lines are ``unread`` here and not ``damaged``.
    """
    records: list[ToolCallRecord] = []
    damaged = unread = 0
    with path.open("rb") as lines:
        for line in lines:
            if not line.strip():
                continue
            try:
                records.append(ToolCallRecord.parse(line))
            except (ValidationError, ValueError):
                try:
                    whole = isinstance(json.loads(line), dict)
                except (ValueError, RecursionError):
                    whole = False
                if whole:
                    unread += 1
                else:
                    damaged += 1
    return Log(tuple(records), damaged, unread)


def unfinished(records: tuple[ToolCallRecord, ...] | list[ToolCallRecord]) -> list[ToolCallRecord]:
    """Calls that left the router and have no record of how they ended.

    Each may have been made. Nothing here says that it was not.
    """
    ended = {record.call_id for record in records if record.outcome != "dispatched"}
    return [
        record
        for record in records
        if record.outcome == "dispatched" and record.call_id not in ended
    ]
