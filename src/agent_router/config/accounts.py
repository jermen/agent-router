"""Whether a group is one account's alone, as this machine's account files list it.

A directory its group may write to is written to by every account in the
group. The files ``/etc/passwd`` and ``/etc/group`` say who is in it: the
users whose primary group it is and the names it lists. They say it only where
nothing else serves accounts to the machine, and only for the accounts of the
machine the router sees: ``/etc/nsswitch.conf`` must have the C library read
both from the files and from nothing but systemd's ``nss-systemd``; systemd
must serve no records of its own beyond the dynamic users of services, each in
a group of its own, and the two it makes up itself (``root``, ``nobody``, whose
groups are nobody's alone); and the router must run in the machine's own user
namespace and in no container, whose account files need not be those of the
accounts that can write to a directory shared into it. Whether the files answer
for every account that can write to a directory at all is the operator's word
(``LocalBindings.private_groups``): nothing here is asked without it. A
directory service (``sss``, ``ldap``, ``nis``, ``winbind``, ``compat``)
answers for the account it is asked about and need not list the others, and
so may a service of systemd's records (``systemd-homed``,
``systemd-machined``, drop-in records), so where one serves the machine
nothing is shown to be anybody's alone.

The files are read as the C library reads them, by lines ended by a newline
byte, and judged whole: a file that cannot be read to its end, or that holds a
line the library could read otherwise than this does, is no answer, never a
shorter one. Everything is read twice, each file through a descriptor shown to
be the file its name names, and taken only when both readings are the same.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

#: Where the C library is told which sources serve which database.
NSSWITCH = "/etc/nsswitch.conf"
#: The files the ``files`` source reads.
PASSWD = "/etc/passwd"
GROUP = "/etc/group"
#: Where the services that serve systemd's user records put their sockets.
USERDB = "/run/systemd/userdb"
#: Where systemd's user records are kept as files (drop-in records).
USERDB_RECORDS = (
    "/etc/userdb",
    "/run/userdb",
    "/run/host/userdb",
    "/usr/local/lib/userdb",
    "/usr/lib/userdb",
)
#: How the router's user namespace maps IDs: the machine's own maps every ID to itself.
UID_MAP = "/proc/self/uid_map"
GID_MAP = "/proc/self/gid_map"
#: Files that say the router runs in a container (systemd's, podman's, Docker's).
CONTAINER_MARKERS = ("/run/systemd/container", "/run/.containerenv", "/.dockerenv")
#: The sources that may serve the databases: the files, and systemd's.
SOURCES = frozenset({"files", "systemd"})
#: Services of systemd's user records that name nobody a member of a person's group: the
#: service manager's dynamic users, each in a group of its own (it gives them others only by
#: a unit's configuration, which is root's), and the user database service's multiplexer
#: and its bridge back to these same files.
USERDB_SERVICES = frozenset(
    {"io.systemd.DynamicUser", "io.systemd.Multiplexer", "io.systemd.NameServiceSwitch"}
)
#: The groups of the users ``nss-systemd`` makes up where the files do not list them,
#: ``root`` and ``nobody``: nobody's alone, whatever the files say.
MADE_UP_GROUPS = frozenset({0, 65534})
#: The databases that say who is in a group: the users with their primary groups, the groups
#: with their members, and the groups a login is given (when the file names a source of
#: its own for that; otherwise they are the group database's).
_DATABASES = (b"passwd", b"group", b"initgroups")
#: What a group's password field holds when it lets nobody in by a password: none, locked,
#: or kept in the shadow file, which only root reads.
_NO_PASSWORD = frozenset({"", "x", "!", "*", "!*"})
#: The most of ``nsswitch.conf`` and of a map that is read, and of each account file.
_SOURCES_LIMIT = 1 << 16
_FILE_LIMIT = 16 << 20
#: How often the files are read again when they change while they are read.
_ATTEMPTS = 3
#: The blanks of the C library's ``isspace`` but the newline, which ends a line.
_BLANK = rb"[ \t\v\f\r]"
#: A declaration of one of the databases, as the library reads it without doubt.
_DECLARATION = re.compile(rb"(passwd|group|initgroups):(.*)")
#: A source, or an action in brackets between two: ``[!UNAVAIL=return]``.
_TOKEN = re.compile(_BLANK + rb"*(\[[^\[\]]*\]|[^ \t\v\f\r\[\]]+)")
_SOURCE = re.compile(rb"[a-z0-9_]+")
_CRITERION = re.compile(rb"!?(success|notfound|unavail|tryagain)=(return|continue|merge)", re.I)
#: Bytes no account file holds as the library reads it: controls, the tab among them.
_CONTROL = re.compile(rb"[\x00-\x09\x0b-\x1f\x7f]")
#: A name that may be shown in a refusal: a source, a service, a file system.
_SHOWN = re.compile(r"[A-Za-z0-9._-]{1,64}")
#: An ID in an account file: decimal digits.
_ID = re.compile(r"[0-9]{1,10}")


class _Unknown(Exception):
    """Who is in a group is not shown; the message says why."""


class _Changed(_Unknown):
    """What was read is not what its name names now: it is read again."""


def shown(name: str, otherwise: str) -> str:
    """A name fit to put in a refusal, quoted, or ``otherwise``."""
    return f"'{name}'" if _SHOWN.fullmatch(name) else otherwise


def _identity(found: os.stat_result) -> tuple[int, ...]:
    """What tells a file apart and changes when it is written: its device, its inode, its size
    and the times of its last change."""
    return (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns, found.st_ctime_ns)


def _named(path: str, unreadable: str) -> tuple[int, ...] | None:
    """The identity of what a name names now, ``None`` when it names nothing."""
    try:
        return _identity(os.stat(path))
    except FileNotFoundError:
        return None
    except OSError:
        raise _Unknown(unreadable) from None


def _read(path: str, limit: int) -> tuple[tuple[int, ...], bytes]:
    """A whole file, read to its end through one descriptor, and the identity of what was
    read. Raises ``_Unknown``."""
    chunks: list[bytes] = []
    size = 0
    try:
        handle = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOCTTY)
        try:
            while chunk := os.read(handle, 1 << 16):
                chunks.append(chunk)
                size += len(chunk)
                if size > limit:
                    raise _Unknown(f"{path} is larger than is read")
            read = _identity(os.fstat(handle))
        finally:
            os.close(handle)
    except OSError:
        raise _Unknown(f"{path} cannot be read") from None
    return read, b"".join(chunks)


def _pinned(path: str, limit: int) -> bytes:
    """A whole file that, once read, its name still names. Raises ``_Unknown``, and
    ``_Changed`` when the name names another file than was read, or one written since."""
    read, data = _read(path, limit)
    if _named(path, f"{path} cannot be read") != read:
        raise _Changed(f"{path} changed while it was read")
    return data


def _listing(path: str, unlisted: str) -> tuple[str, ...] | None:
    """The names a directory holds, read through one descriptor of the directory its name
    still names once they are read; ``None`` where there is none. Raises ``_Unknown``
    (``unlisted``), and ``_Changed``."""
    try:
        handle = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    except OSError:
        raise _Unknown(unlisted) from None
    try:
        names = tuple(sorted(os.listdir(handle)))
        read = _identity(os.fstat(handle))
    except OSError:
        raise _Unknown(unlisted) from None
    finally:
        os.close(handle)
    if _named(path, unlisted) != read:
        raise _Changed(f"{path} changed while it was read")
    return names


def _sources(text: bytes) -> list[str] | None:
    """The sources a declaration names, in order, or ``None`` where any of it is in doubt."""
    sources: list[str] = []
    position = 0
    while text[position:].strip():
        found = _TOKEN.match(text, position)
        if found is None:
            return None
        position = found.end()
        token = found.group(1)
        if token.startswith(b"["):
            criteria = token[1:-1].split()
            if not criteria or not all(_CRITERION.fullmatch(c) for c in criteria):
                return None
        elif _SOURCE.fullmatch(token):
            sources.append(token.decode("ascii"))
        else:
            return None
    return sources


def _declared(data: bytes) -> dict[str, list[str]]:
    """The sources of each database ``nsswitch.conf`` declares. Raises ``_Unknown``.

    Lines are what the library reads: bytes up to a newline, cut at a ``#``,
    blanks being the C library's. Only what it cannot read otherwise is taken:
    each of the three databases declared at most once, by its name in small
    letters and a colon right after it, with sources and well-formed actions
    only. ``passwd`` and ``group`` must be declared, each declared database
    with the files among its sources and no source but the files and
    systemd's. A file that holds a NUL byte is not read.
    """
    if b"\0" in data:
        raise _Unknown(f"{NSSWITCH} cannot be read")
    declared: dict[str, list[str]] = {}
    for raw in data.split(b"\n"):
        line = raw.split(b"#", 1)[0].strip()
        name = re.split(_BLANK + rb"|:", line, maxsplit=1)[0]
        if name.lower() not in _DATABASES:
            continue
        shown_name = name.lower().decode("ascii")
        found = _DECLARATION.fullmatch(line)
        sources = None if found is None or shown_name in declared else _sources(found.group(2))
        if sources is None:
            raise _Unknown(
                f"{NSSWITCH} declares the {shown_name} database otherwise than it is surely read"
            )
        declared[shown_name] = sources
    for database in ("passwd", "group", "initgroups"):
        if database not in declared:
            if database == "initgroups":
                continue
            raise _Unknown(f"{NSSWITCH} does not say where the {database} database comes from")
        sources = declared[database]
        for source in sources:
            if source not in SOURCES:
                raise _Unknown(
                    f"the {database} database is served by {shown(source, 'a source')} too, "
                    "which need not list every account"
                )
        if "files" not in sources:
            raise _Unknown(f"the {database} database is not read from the files")
    return declared


def _inventory() -> tuple[tuple[str, ...] | None, ...]:
    """What systemd's user records could come from: the services in ``/run/systemd/userdb``
    and the drop-in records of each place, in order. Raises ``_Unknown``, ``_Changed``."""
    services = _listing(USERDB, "the services of systemd's user records cannot be listed")
    kept = (
        _listing(directory, f"systemd's user records in {directory} cannot be listed")
        for directory in USERDB_RECORDS
    )
    return (services, *kept)


def _userdb(inventory: tuple[tuple[str, ...] | None, ...]) -> None:
    """Raises ``_Unknown`` unless systemd serves no user records but its dynamic users'."""
    services = sorted(set(inventory[0] or ()) - USERDB_SERVICES)
    if services:
        raise _Unknown(
            f"systemd's user records are served by {shown(services[0], 'a service')} too, "
            "whose records can name members"
        )
    for directory, kept in zip(USERDB_RECORDS, inventory[1:], strict=True):
        if kept:
            raise _Unknown(f"systemd keeps user records in {directory}")


def _this_machine() -> None:
    """Raises ``_Unknown`` unless the account files are the machine's, as the router runs."""
    for path in (UID_MAP, GID_MAP):
        if _read(path, _SOURCES_LIMIT)[1].split() != [b"0", b"0", b"4294967295"]:
            raise _Unknown(
                "the router runs in a user namespace of its own, whose account files need not "
                "be the machine's"
            )
    for marker in CONTAINER_MARKERS:
        try:
            os.lstat(marker)
        except FileNotFoundError:
            continue
        except OSError:
            raise _Unknown("whether the router runs in a container cannot be told") from None
        raise _Unknown(
            "the router runs in a container, whose account files need not be those of the "
            "accounts that can write to what it is given"
        )


@dataclass(frozen=True)
class User:
    name: str
    uid: int
    gid: int


@dataclass(frozen=True)
class Group:
    name: str
    password: str
    gid: int
    members: tuple[str, ...]


def _rows(data: bytes, path: str, fields: int) -> list[list[str]]:
    """Every entry of an account file, split into its fields. Raises ``_Unknown``.

    A line ends at a newline byte. A file that holds any other control byte
    (a NUL, a tab, a carriage return) or is not UTF-8, its comments included,
    is refused whole, so the only blank left is the space. Blank lines and
    lines that begin with ``#`` after spaces are skipped, as the library skips
    them; any other line must have the file's fields and a name.
    """
    wrong = _Unknown(f"{path} holds a line that is not surely read as an entry")
    if _CONTROL.search(data):
        raise wrong
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        raise _Unknown(f"{path} cannot be read") from None
    rows = []
    for raw in data.split(b"\n"):
        if not raw.strip(b" ") or raw.lstrip(b" ").startswith(b"#"):
            continue
        row = raw.decode("utf-8").split(":")
        if len(row) != fields or not row[0] or row[0] != row[0].strip():
            raise wrong
        rows.append(row)
    return rows


def _id(value: str, path: str) -> int:
    if not _ID.fullmatch(value) or int(value) >= 1 << 32:
        raise _Unknown(f"{path} holds a line that is not surely read as an entry")
    return int(value)


def _users(data: bytes) -> list[User]:
    rows = _rows(data, PASSWD, 7)
    return [User(row[0], _id(row[2], PASSWD), _id(row[3], PASSWD)) for row in rows]


def _groups(data: bytes) -> list[Group]:
    groups = []
    for row in _rows(data, GROUP, 4):
        members = tuple(row[3].split(",")) if row[3] else ()
        if any(not name or name != name.strip() for name in members):
            raise _Unknown(f"{GROUP} holds a line that is not surely read as an entry")
        groups.append(Group(row[0], row[1], _id(row[2], GROUP), members))
    return groups


@dataclass(frozen=True)
class _Reading:
    """One reading of all that says who is in a group, as it was read."""

    sources: bytes
    #: systemd's services and drop-in places, read only where ``sources`` names systemd.
    inventory: tuple[tuple[str, ...] | None, ...] | None
    passwd: bytes
    group: bytes


def _reading() -> _Reading:
    """Read everything once, ``nsswitch.conf`` first: it says whether systemd's places are
    read at all. Raises ``_Unknown``, ``_Changed``."""
    sources = _pinned(NSSWITCH, _SOURCES_LIMIT)
    declared = _declared(sources)
    systemd = any("systemd" in named for named in declared.values())
    inventory = _inventory() if systemd else None
    return _Reading(sources, inventory, _pinned(PASSWD, _FILE_LIMIT), _pinned(GROUP, _FILE_LIMIT))


def _accounts() -> tuple[list[User], list[Group]]:
    """The users and groups of the machine, taken from a reading only when a second reading,
    right after it, read the same. Raises ``_Unknown`` where they are not all listed in the
    files, or did not hold still to be read."""
    _this_machine()
    for _ in range(_ATTEMPTS):
        try:
            first = _reading()
            if first.inventory is not None:
                _userdb(first.inventory)
            users, groups = _users(first.passwd), _groups(first.group)
            second = _reading()
        except _Changed:
            continue
        if second == first:
            return users, groups
    raise _Unknown("the account files changed while they were read; ask again")


class Accounts:
    """This machine's accounts, read when first asked about and not again: one check's.

    A check that meets no directory its group may write to reads nothing. The
    next check reads them again, so a change in who is in a group is seen by
    the next check, and not by one already made.
    """

    def __init__(self, owner: int) -> None:
        self._owner = owner
        self._read: tuple[list[User], list[Group]] | str | None = None

    def _listed(self) -> tuple[list[User], list[Group]] | str:
        if self._read is None:
            try:
                self._read = _accounts()
            except _Unknown as why:
                self._read = str(why)
        return self._read

    def others_in(self, gid: int) -> str | None:
        """Why the group ``gid`` is not shown to be the owner's alone, or ``None`` when it is.

        It is when the owner is in it and no other account is: no other user
        has it as their primary group, and no entry of the group (two may
        share an ID) lists a name of another user, or a name of no user. The
        groups of the users ``nss-systemd`` makes up, root's and nobody's, are
        nobody's alone, and are not looked up. Users are told apart by their ID,
        so a second name of the owner's is the owner. A group that lets in
        whoever knows its password is not anybody's alone; a password in the
        shadow file, which only root reads, is not seen. A group not listed, or
        an owner not in it, is no group of the owner's.
        """
        if gid in MADE_UP_GROUPS:
            return "the group is root's or nobody's, which the system gives to whom it will"
        read = self._listed()
        if isinstance(read, str):
            return read
        users, groups = read
        entries = [group for group in groups if group.gid == gid]
        if not entries:
            return "the group is not one this machine lists"
        if any(entry.password not in _NO_PASSWORD for entry in entries):
            return "the group lets in whoever knows its password"
        named: dict[str, set[int]] = {}
        for user in users:
            named.setdefault(user.name, set()).add(user.uid)
        members = {user.uid for user in users if user.gid == gid}
        for entry in entries:
            for name in entry.members:
                if name not in named:
                    return "the group lists a name that is no account this machine lists"
                members |= named[name]
        if members - {self._owner}:
            return "another account is in the group"
        if self._owner not in members:
            return "the router's user is not in the group"
        return None
