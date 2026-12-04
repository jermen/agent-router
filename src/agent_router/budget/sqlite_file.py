"""What an SQLite file says it is, read from its bytes and never through SQLite.

Opening a database is not a way to look at it. SQLite brings a file up to date
when it opens it: a write-ahead log is replayed into the database and removed,
its index is rebuilt, a rollback journal that a crash left is played back and
deleted. That is right for a file that is ours, and it is a change to a file
that is not. A file that is about to be refused has to be refused before
SQLite sees it, so that it stays byte for byte as it was found, with the files
beside it.

What a database is, it says on its first page: the application it belongs to,
its format number, and whether it holds anything. The first page is not only
in the database file. A write-ahead log (``-wal``) holds newer versions of it,
and a rollback journal (``-journal``) holds the one a crashed transaction would
be rolled back to. ``examine`` returns all of them: every first page that
opening the file could make the current one. Nothing is decided here about
which of them SQLite would choose. That would mean repeating its recovery, with
its checksums and its locks, and a mistake in the repetition would let through
exactly the file this is here to protect. A caller takes the file only if
every one of these states is acceptable.

The scan is therefore generous on purpose. It takes every frame of a log and
every record of a journal that is numbered as page 1, valid or stale. A state
too many only refuses a file that could have been opened.

The bytes are read by another process (``sqlite_reader``, which says why): a
process that closes a descriptor of a database loses the locks its own SQLite
connections hold on it. Nothing in this module opens the database, its log or
its journal.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

#: The program that reads. It lies beside this module and is run by its path.
_READER = Path(__file__).with_name("sqlite_reader.py")
#: How long the reader may take. It reads a few hundred bytes of three files.
_PATIENCE = 60.0


class Unidentified(Exception):
    """The file cannot be told to be a database with a first page. It was only read."""


@dataclass(frozen=True)
class State:
    """What a first page says the database is."""

    #: SQLite's ``application_id``: 0 when the file names no application.
    application: int
    #: SQLite's ``user_version``: 0 when the file states no format.
    version: int
    #: Whether anything is defined in it: a table, an index, a view, a trigger.
    objects: bool


@dataclass(frozen=True)
class Examined:
    """What was found in a database's place."""

    #: Every state opening the database could make its current one, the
    #: likeliest first. Empty: there is nothing there, no file or an empty one,
    #: with nothing beside it but at most the journal of a database that had
    #: no page.
    states: tuple[State, ...]
    #: Whether this user can write the file. Asked only with ``create``.
    writable: bool = True


def examine(directory: int, name: str, *, create: bool = False) -> Examined:
    """What the database ``name`` of a directory says it is, in every state it could be opened in.

    ``create`` is how the store looks at its own database before it opens it:
    where there was no file an empty one only its owner can read is then in
    the name's place, and the answer says whether the file can be written.
    The file is read first and only read, so one that cannot be written is
    still told for what it is. Without ``create`` nothing is made.

    Raises ``Unidentified`` when the file is not a database, when one of the
    first pages beside it is not a database's, and when a log or a journal
    lies there with no database to go with it: SQLite would delete those, and
    they may be all that is left of somebody's database. Raises ``OSError``
    when the files could not be read. Safe to call while this process has the
    database open: the reading is another process's.
    """
    # Isolated and without site: the reader uses the standard library only,
    # and nothing of this process's environment decides what it imports.
    program = [sys.executable, "-I", "-S", str(_READER), str(directory), name]
    try:
        done = subprocess.run(
            [*program, "create" if create else "look"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            pass_fds=(directory,),
            timeout=_PATIENCE,
            check=True,
        )
        lines = done.stdout.decode().splitlines()
        if len(lines) == 1 and lines[0].startswith("unidentified "):
            raise Unidentified(lines[0].removeprefix("unidentified "))
        if not lines or lines.pop() != "end":
            raise ValueError("the answer is not whole")
        writable = True
        if create and lines and lines[-1] == "unwritable":
            lines.pop()
            writable = False
        found = []
        for line in lines:
            said, application, version, objects = line.split(" ")
            if said != "state" or objects not in ("0", "1"):
                raise ValueError("the answer is not a state")
            found.append(State(int(application), int(version), objects == "1"))
    except (subprocess.SubprocessError, ValueError) as error:
        raise OSError("the database could not be examined") from error
    return Examined(tuple(found), writable)


def states(path: Path) -> list[State]:
    """The states of ``examine`` for a path. Nothing is made there."""
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        return list(examine(directory, path.name).states)
    finally:
        os.close(directory)
