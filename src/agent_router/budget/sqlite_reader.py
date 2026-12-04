"""The program that reads what an SQLite file says it is. Run by ``sqlite_file``, never imported.

It is a program and not a function because of what closing a file does. An
SQLite connection holds its locks on the database file as POSIX advisory
locks, and those belong to the process: when the process closes any
descriptor of that file, the system drops every lock the process has on it,
those of a transaction in another thread included. A process with SQLite
connections therefore never opens the database itself, not to create it and
not to read it. This program does. Its descriptors are its own process's, and
closing them takes nothing from anybody.

It is given a descriptor of the directory, the file's name and ``create`` or
``look``, and writes one line per first page it found, or why the file cannot
be told to be a database. With ``create`` it also says when the file is one
this user cannot write. ``sqlite_file`` says what the answer means. Only the
standard library's smallest part is imported: this runs once for every opening
of the store.
"""

from __future__ import annotations

import os
import stat
import struct
import sys

_MAGIC = b"SQLite format 3\x00"
#: The magic numbers a write-ahead log begins with (checksums little- or big-endian).
_WAL_MAGIC = (0x377F0682, 0x377F0683)
_WAL_HEADER, _WAL_FRAME = 32, 24
_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")
_JOURNAL_HEADER = 28
#: What is read of a first page: the database header and the header of the table of objects.
_HEAD = 108
#: A table leaf, the kind of page an empty table of objects is.
_LEAF = 0x0D
_SAFELY = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_READING = os.O_RDONLY | _SAFELY
#: How the store's own opening takes the database: it is about to be written.
_WRITING = os.O_RDWR | _SAFELY

State = tuple[int, int, bool]


class Unidentified(Exception):
    """The file cannot be told to be a database with a first page. It was only read."""


def _state(head: bytes) -> State:
    """What a first page says: the application, the format, and whether anything is defined."""
    if len(head) < _HEAD or head[:16] != _MAGIC:
        raise Unidentified("it is not an SQLite database")
    version, application = struct.unpack(">i4xi", head[60:72])
    (cells,) = struct.unpack(">H", head[103:105])
    return application, version, not (head[100] == _LEAF and cells == 0)


def _power(number: int, least: int) -> bool:
    return least <= number <= 65536 and number & (number - 1) == 0


def _beside(directory: int, name: str) -> int | None:
    """A regular file of the directory, opened for reading. ``None``: none, or an empty one."""
    try:
        handle = os.open(name, _READING, dir_fd=directory)
    except FileNotFoundError:
        return None
    status = os.fstat(handle)
    if not stat.S_ISREG(status.st_mode):
        os.close(handle)
        raise Unidentified(f"{name} is not a regular file")
    if status.st_size == 0:
        os.close(handle)
        return None
    return handle


def _logged(log: int) -> list[bytes]:
    """Every version of the first page in a write-ahead log, in the order it was written."""
    found: list[bytes] = []
    end = os.fstat(log).st_size
    header = os.pread(log, _WAL_HEADER, 0)
    if len(header) < _WAL_HEADER:
        return found
    magic, _, size = struct.unpack(">3I", header[:12])
    if magic not in _WAL_MAGIC or not _power(size, 512):
        # SQLite takes no frame from a log it does not recognize.
        return found
    offset = _WAL_HEADER
    # A frame that is not whole is not a frame: its writer is still at it, or died.
    while offset + _WAL_FRAME + size <= end:
        if int.from_bytes(os.pread(log, 4, offset), "big") == 1:
            found.append(os.pread(log, _HEAD, offset + _WAL_FRAME))
        offset += _WAL_FRAME + size
    return found


def _journaled(journal: int, page_size: int) -> list[bytes]:
    """Every version of the first page in a rollback journal: what a rollback would restore."""
    found: list[bytes] = []
    end = os.fstat(journal).st_size
    offset = 0
    # A journal is a sequence of segments. Each begins on a sector boundary
    # with a header that says how many page records follow it.
    while offset + _JOURNAL_HEADER <= end:
        header = os.pread(journal, _JOURNAL_HEADER, offset)
        if header[:8] != _JOURNAL_MAGIC:
            return found
        count, _nonce, _pages, sector, stated = struct.unpack(">5I", header[8:])
        size = stated if _power(stated, 512) else page_size
        if not _power(sector, 32):
            return found
        record = 4 + size + 4
        offset += sector
        # No count, or the count of a segment that was never flushed: to the end.
        left = (end - offset) // record if count in (0, 0xFFFFFFFF) else count
        for _ in range(left):
            if offset + record > end:
                return found
            if int.from_bytes(os.pread(journal, 4, offset), "big") == 1:
                found.append(os.pread(journal, _HEAD, offset + 4))
            offset += record
        offset = -(-offset // sector) * sector
    return found


def _holds_nothing(journal: int) -> bool:
    """Whether a rollback journal is that of a database that had no page.

    SQLite writes the header of a journal before the first change, and in it
    how many pages the database had. A database that had none has no page to
    save, so its journal is that header and nothing after it. This is what the
    first start of a store looks like from outside until it commits, and what
    it leaves behind when it is killed. Nothing of anybody's is in it.
    """
    header = os.pread(journal, _JOURNAL_HEADER, 0)
    # The magic is written with the first flush. Until then it is zeros.
    if len(header) < _JOURNAL_HEADER or header[:8] not in (_JOURNAL_MAGIC, bytes(8)):
        return False
    _count, _nonce, pages, sector, _size = struct.unpack(">5I", header[8:])
    return pages == 0 and _power(sector, 32) and os.fstat(journal).st_size <= sector


def _left_alone(directory: int, name: str, wording: str) -> None:
    """Refuse where a log or a journal lies with no database to go with it.

    SQLite deletes either when it finds it beside an empty file, and it may
    be all that is left of somebody's database.
    """
    for suffix in ("-wal", "-journal"):
        beside = _beside(directory, name + suffix)
        if beside is None:
            continue
        try:
            if suffix == "-wal" or not _holds_nothing(beside):
                raise Unidentified(wording.format(name + suffix))
        finally:
            os.close(beside)


def _head(database: int) -> bytes:
    """The beginning of the database file. Empty when there is nothing in it.

    Another process may be writing the file at this moment, and a reading is
    not atomic with a write to the same page. Two readings that agree are
    taken; a torn one does not come twice.
    """
    previous: bytes | None = None
    for _ in range(8):
        head = os.pread(database, _HEAD, 0)
        if head == previous:
            return head
        previous = head
    raise Unidentified("its first page changes while it is read")


def writable(directory: int, name: str) -> bool:
    """Whether the system lets this user open the file for writing. Nothing is written."""
    try:
        os.close(os.open(name, _WRITING, dir_fd=directory))
    except OSError:
        return False
    return True


def read(directory: int, name: str, create: bool) -> list[State]:
    """Every state opening the database could make its current one. The first is the likeliest.

    Empty: there is nothing there. With ``create`` an empty file that only its
    owner can read is then left in the name's place, as SQLite would make one
    readable by whoever the umask allows. What is there is only read, in
    either case: a file that cannot be written can still be told, and what it
    is decides what its owner is advised to do with it.
    """
    try:
        database = os.open(name, _READING, dir_fd=directory)
    except FileNotFoundError:
        _left_alone(directory, name, "there is no such file and {} lies where it would be")
        if not create:
            return []
        database = os.open(name, _WRITING | os.O_CREAT, 0o600, dir_fd=directory)
    try:
        if not stat.S_ISREG(os.fstat(database).st_mode):
            raise Unidentified("it is not a regular file")
        head = _head(database)
        if not head:
            _left_alone(directory, name, "it is empty and {} lies beside it")
            return []
        main = _state(head)
        stated = int.from_bytes(head[16:18], "big")
        logged: list[State] = []
        rolled: list[State] = []
        log = _beside(directory, f"{name}-wal")
        if log is not None:
            try:
                logged = [_state(page) for page in _logged(log)]
            finally:
                os.close(log)
        journal = _beside(directory, f"{name}-journal")
        if journal is not None:
            try:
                pages = _journaled(journal, 65536 if stated == 1 else stated)
                rolled = [_state(page) for page in pages]
            finally:
                os.close(journal)
        # The newest version in the log is what a reader of the database sees now.
        return [*logged[-1:], main, *logged[:-1], *rolled]
    finally:
        os.close(database)


def main(arguments: list[str]) -> int:
    directory, name, mode = arguments
    create = {"create": True, "look": False}[mode]
    try:
        found = read(int(directory), name, create)
    except Unidentified as unknown:
        sys.stdout.write(f"unidentified {unknown}\n")
        return 0
    lines = [f"state {a} {v} {int(o)}\n" for a, v, o in found]
    # The store is about to write the file. Said after what the file is, so
    # that a store of another release is still named as one.
    if create and not writable(int(directory), name):
        lines.append("unwritable\n")
    sys.stdout.write("".join(lines) + "end\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
