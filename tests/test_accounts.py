"""A directory its owner's own group may write to (ADR 0024, amended by TCD-96).

The machine's account files are never read here: every test points the
reader at files of its own (``Lookups``), so what is tested holds on any
machine and as any user. Root's directories keep root's rule, so where the
tests run as root the directories walked are given to a stand-in user first.
"""

from __future__ import annotations

import errno
import os
import stat
import struct
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agent_router.config import accounts, repository
from agent_router.config.accounts import Accounts, Group, User
from agent_router.config.documents import ConfigError
from agent_router.config.repository import open_outside_repositories, read_operator_definition

#: Sources a machine with local accounts names: the files and systemd's.
LISTED = "passwd: files systemd\ngroup: files [SUCCESS=merge] systemd\n"
#: The user a directory is given to where the tests run as root.
STAND_IN = 4242


class Lookups:
    """Stand-ins for the machine's account files and its view of them: what they list, and
    how often they were read. The files are written from the lists before they are read.
    The router runs in the machine's own namespace and in no container, and a directory is
    on ``ext4`` unless a test says otherwise."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        directory: Path,
        users: Sequence[tuple[str, int, int]] = (),
        groups: Sequence[tuple[str, int, Sequence[str]] | tuple[str, int, Sequence[str], str]] = (),
        nsswitch: str = LISTED,
    ) -> None:
        self.users = list(users)
        self.groups = list(groups)
        self.reads = 0
        self.file = directory / "nsswitch.conf"
        self.file.write_text(nsswitch)
        self.passwd = directory / "passwd"
        self.group = directory / "group"
        self.userdb = directory / "userdb"
        self.records = directory / "records"
        self.uid_map = directory / "uid_map"
        self.gid_map = directory / "gid_map"
        self.container = directory / "container"
        for mapped in (self.uid_map, self.gid_map):
            mapped.write_text("         0          0 4294967295\n")
        self.read_accounts = accounts._accounts
        monkeypatch.setattr(accounts, "NSSWITCH", str(self.file))
        monkeypatch.setattr(accounts, "PASSWD", str(self.passwd))
        monkeypatch.setattr(accounts, "GROUP", str(self.group))
        monkeypatch.setattr(accounts, "USERDB", str(self.userdb))
        monkeypatch.setattr(accounts, "USERDB_RECORDS", (str(self.records),))
        monkeypatch.setattr(accounts, "UID_MAP", str(self.uid_map))
        monkeypatch.setattr(accounts, "GID_MAP", str(self.gid_map))
        monkeypatch.setattr(accounts, "CONTAINER_MARKERS", (str(self.container),))
        monkeypatch.setattr(accounts, "_accounts", self._accounts)
        monkeypatch.setattr(repository, "_mount", lambda handle: ("ext4", frozenset({"rw"})))

    def write(self, users: Sequence[tuple[str, int, int]], groups: Sequence[Any]) -> None:
        lines = [f"{name}:x:{uid}:{gid}::/home/{name}:/bin/sh\n" for name, uid, gid in users]
        self.passwd.write_text("".join(lines))
        lines = []
        for entry in groups:
            name, gid, members = entry[:3]
            password = entry[3] if len(entry) > 3 else "x"
            lines.append(f"{name}:{password}:{gid}:{','.join(members)}\n")
        self.group.write_text("".join(lines))

    def _accounts(self) -> tuple[list[User], list[Group]]:
        self.reads += 1
        self.write(self.users, self.groups)
        return self.read_accounts()


def _status(mode: int, uid: int, gid: int = 100) -> os.stat_result:
    return os.stat_result((stat.S_IFDIR | mode, 1, 1, 2, uid, gid, 0, 0, 0, 0))


def _others_in(gid: int = 100, owner: int = 1000) -> str | None:
    """Why the group is not the owner's alone, read anew: a check of its own."""
    return Accounts(owner).others_in(gid)


# --- whose a group is ------------------------------------------------------------------------


def test_a_group_is_its_owner_s_alone_only_when_no_other_account_is_in_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    me, mine = 1000, 100
    lookups = Lookups(monkeypatch, tmp_path, [("me", me, mine)], [("me", mine, [])])
    # The person's own group: theirs by their primary group, or by being listed in it.
    assert _others_in() is None
    lookups.users = [("me", me, 1), ("me-too", me, 1)]
    lookups.groups = [("me", mine, ["me-too"])]
    assert _others_in() is None
    # Another user whose primary group it is.
    lookups.users = [("me", me, mine), ("other", 1001, mine)]
    lookups.groups = [("me", mine, [])]
    assert _others_in() == "another account is in the group"
    # Another user it lists.
    lookups.users = [("me", me, mine), ("other", 1001, 1001)]
    lookups.groups = [("me", mine, ["other"])]
    assert _others_in() == "another account is in the group"
    # A second entry of the same ID listing another user.
    lookups.groups = [("me", mine, []), ("alias", mine, ["other"])]
    assert _others_in() == "another account is in the group"
    # The groups of the users nss-systemd makes up, nobody's (65534) and root's (0), are
    # nobody's alone, whoever the router's user is and whatever the files list; they are not
    # looked up.
    reserved = "the group is root's or nobody's, which the system gives to whom it will"
    reads = lookups.reads
    for owner, made_up in ((me, 65534), (me, 0), (65534, 65534)):
        for listed in ([("me", owner, made_up)], []):
            lookups.users = listed
            lookups.groups = [("nogroup", made_up, [])]
            assert _others_in(made_up, owner) == reserved, (owner, made_up, listed)
    assert lookups.reads == reads
    lookups.users = [("me", me, mine), ("other", 1001, 1001)]
    # A name it lists that no account has.
    lookups.groups = [("me", mine, ["gone"])]
    assert _others_in() == "the group lists a name that is no account this machine lists"
    # Nobody is in it, the router's user neither: only what root gives it to holds it.
    lookups.users = [("me", me, 1)]
    lookups.groups = [("service", mine, [])]
    assert _others_in() == "the router's user is not in the group"
    # A group the machine does not list, or one a password lets anybody into.
    lookups.users = [("me", me, mine)]
    lookups.groups = []
    assert _others_in() == "the group is not one this machine lists"
    lookups.groups = [("me", mine, [], "$6$salt$hash")]
    assert _others_in() == "the group lets in whoever knows its password"
    for locked in ("x", "!", "*", "!*", ""):
        lookups.groups = [("me", mine, [], locked)]
        assert _others_in() is None, locked


def test_account_files_read_wrong_are_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups = Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])])
    assert _others_in() is None
    # A file that fails after its first part, the owner's entry or the group's, is no
    # shorter answer.
    real_open, real_read = os.open, os.read
    for failing in (lookups.passwd, lookups.group):
        reads: dict[int, int] = {}

        def opened(
            path: Any, *given: Any, _failing: Path = failing, _reads: dict[int, int] = reads
        ) -> int:
            handle = real_open(path, *given)
            if str(path) == str(_failing):
                _reads[handle] = 0
            return handle

        def read(handle: int, size: int, _reads: dict[int, int] = reads) -> bytes:
            if handle in _reads:
                _reads[handle] += 1
                if _reads[handle] > 1:
                    raise OSError(errno.EIO, "input/output error")
            return real_read(handle, size)

        monkeypatch.setattr(accounts.os, "open", opened)
        monkeypatch.setattr(accounts.os, "read", read)
        assert _others_in() == f"{failing} cannot be read"
        assert reads and all(count == 2 for count in reads.values())
        monkeypatch.setattr(accounts.os, "open", real_open)
        monkeypatch.setattr(accounts.os, "read", real_read)
    # A file larger than is read.
    monkeypatch.setattr(accounts, "_FILE_LIMIT", 10)
    assert _others_in() == f"{lookups.passwd} is larger than is read"
    monkeypatch.undo()
    # Lines the library could read otherwise refuse the whole file.
    lookups = Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])])
    monkeypatch.setattr(accounts, "_accounts", lookups.read_accounts)
    lookups.group.write_text("me:x:100:\n")
    for wrong in (
        "+::::::\n",
        "me:x:1000:100::/\n",
        "me:x:-1:100::/:/bin/sh\n",
        " me:x:1000:100::/:/bin/sh\n",
        "me:x:1000:4294967296::/:/bin/sh\n",
    ):
        lookups.passwd.write_text(f"me:x:1000:100::/:/bin/sh\n{wrong}")
        why = f"{lookups.passwd} holds a line that is not surely read as an entry"
        assert _others_in() == why, wrong
    lookups.passwd.write_text("me:x:1000:100::/:/bin/sh\n")
    for wrong in ("x:x:100\n", "x:x:100:a, b\n", "x:x:100:a,,b\n", "x:x:1e3:\n"):
        lookups.group.write_text(f"me:x:100:\n{wrong}")
        why = f"{lookups.group} holds a line that is not surely read as an entry"
        assert _others_in() == why, wrong
    for wrong in (b"me:x:100:\nx:x:101:\xff\n", b"# \xff a comment\nme:x:100:\n"):
        lookups.group.write_bytes(wrong)
        assert _others_in() == f"{lookups.group} cannot be read", wrong
    # A line ends at a newline byte only; a control byte the library reads otherwise (a NUL
    # ends a name, a tab or a carriage return is a blank) refuses the file, and only a space
    # comes before a comment.
    for wrong in (
        "me:x:100:\u2028other:x:101:\n",
        "me:x:100:\x85other:x:101:\n",
        "me\x00:x:100:\n",
        "me:x:100:\tother\n",
        "me:x:100:\r\n",
        "\x0b# a comment\nme:x:100:\n",
        "\u00a0# a comment\nme:x:100:\n",
    ):
        lookups.group.write_text(wrong)
        why = f"{lookups.group} holds a line that is not surely read as an entry"
        assert _others_in() == why, repr(wrong)
    lookups.group.write_text("me:x:100:\n")
    lookups.passwd.write_text("me:x:1000:100:Ann\u2028Ärger:/:/bin/sh\n")
    assert _others_in() is None
    # Comments and blank lines are skipped, as the library skips them.
    lookups.group.write_text("# a comment\n\n  # another\nme:x:100:\n")
    assert _others_in() is None
    # A file that lists nobody: the owner is in no group.
    lookups.passwd.write_text("")
    assert _others_in() == "the router's user is not in the group"


@pytest.mark.parametrize(
    ("nsswitch", "why"),
    [
        (LISTED, None),
        ("passwd:files\ngroup:\tfiles\n", None),
        ("passwd: files\ngroup: files\ninitgroups: files [!UNAVAIL=return] systemd\n", None),
        ("# passwd: sss\npasswd: files # sss\ngroup: files\nhosts: dns\nnetgroup: nis\n", None),
        ("  passwd: files [NOTFOUND=return  SUCCESS=continue] systemd\ngroup: files\n", None),
        ("passwd: files sss\ngroup: files sss\n", "the passwd database is served by 'sss' too"),
        ("passwd: compat\ngroup: compat\n", "the passwd database is served by 'compat' too"),
        ("passwd: files\ngroup: files ldap\n", "the group database is served by 'ldap' too"),
        ("passwd: files\ngroup: files\ninitgroups: sss\n", "the initgroups database is served"),
        ("passwd: systemd\ngroup: files\n", "the passwd database is not read from the files"),
        ("passwd: files\ngroup:\n", "the group database is not read from the files"),
        ("passwd: files\n", "does not say where the group database comes from"),
        ("passwd: files\npasswd: files\ngroup: files\n", "declares the passwd database otherwise"),
        ("group:\ngroup: files\npasswd: files\n", "declares the group database otherwise"),
        ("PASSWD: files\ngroup: files\n", "declares the passwd database otherwise"),
        ("passwd: files\nGroup: files\ngroup: files\n", "declares the group database otherwise"),
        ("passwd: files\ngroup: files\ninitgroups sss\n", "declares the initgroups database"),
        ("passwd : files\ngroup: files\n", "declares the passwd database otherwise"),
        ("passwd: files [NOTFOUND=retrun]\ngroup: files\n", "declares the passwd database"),
        ("passwd: files [NOTFOUND=return\ngroup: files\n", "declares the passwd database"),
        ("passwd: files []\ngroup: files\n", "declares the passwd database otherwise"),
        ("passwd: files Sss\ngroup: files\n", "declares the passwd database otherwise"),
        ("passwd: fi|es\ngroup: files\n", "declares the passwd database otherwise"),
        ("passwd: files\ngroup: files\n" + "#" * 70_000 + "\npasswd: sss\n", "is larger than"),
        ("passwd: files\r\ngroup: files\x0b\x0c\r\n", None),
        ("passwd: files\u2028group: files\n", "declares the passwd database otherwise"),
        ("passwd: files\x0bgroup: files\n", "declares the passwd database otherwise"),
        ("passwd: files\ngroup: files\x00 sss\n", "nsswitch.conf cannot be read"),
        ("passwd: files\ngroup: files\n\u00a0passwd: sss\n", None),
        ("passwd: files\ngroup: files\n\tpasswd: sss\n", "declares the passwd database"),
    ],
)
def test_a_group_is_nobody_s_alone_where_the_sources_are_not_surely_the_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nsswitch: str, why: str | None
) -> None:
    Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])], nsswitch)
    found = _others_in()
    assert found is None if why is None else why in str(found), found


def test_an_unreadable_list_of_sources_is_no_answer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups = Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])])
    lookups.file.write_bytes(b"passwd: files\ngroup: files \xff\n")
    why = f"{lookups.file} declares the group database otherwise than it is surely read"
    assert _others_in() == why
    lookups.file.unlink()
    assert _others_in() == f"{lookups.file} cannot be read"


def test_systemd_serves_no_records_but_its_dynamic_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups = Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])])
    assert _others_in() is None
    lookups.userdb.mkdir()
    for service in sorted(accounts.USERDB_SERVICES):
        (lookups.userdb / service).touch()
    assert _others_in() is None
    # A service whose records can make anybody a member, named where its name can be shown.
    (lookups.userdb / "io.systemd.Home").touch()
    assert _others_in() == (
        "systemd's user records are served by 'io.systemd.Home' too, whose records can name members"
    )
    (lookups.userdb / "io.systemd.Home").unlink()
    (lookups.userdb / "io.systemd\nHome").touch()
    assert "served by a service too" in str(_others_in())
    (lookups.userdb / "io.systemd\nHome").unlink()
    # Records kept as files, or a place for them that cannot be listed.
    lookups.records.mkdir()
    (lookups.records / "other.membership").touch()
    assert _others_in() == f"systemd keeps user records in {lookups.records}"
    (lookups.records / "other.membership").unlink()
    assert _others_in() is None
    lookups.records.rmdir()
    lookups.records.touch()
    assert _others_in() == f"systemd's user records in {lookups.records} cannot be listed"
    lookups.records.unlink()
    lookups.userdb.rename(tmp_path / "away")
    lookups.userdb.touch()
    assert _others_in() == "the services of systemd's user records cannot be listed"
    # Where the files alone serve the databases, systemd's records are not asked about.
    lookups.file.write_text("passwd: files\ngroup: files\n")
    assert _others_in() is None


def test_the_accounts_are_read_once_for_one_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups = Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])])
    check = Accounts(1000)
    assert check.others_in(100) is None
    lookups.users.append(("other", 1001, 100))
    assert check.others_in(100) is None and lookups.reads == 1
    assert Accounts(1000).others_in(100) == "another account is in the group" and lookups.reads == 2


# --- a directory on the way ------------------------------------------------------------------


class Unasked(Accounts):
    def others_in(self, gid: int) -> str | None:
        raise AssertionError("the accounts were asked about a group that decides nothing")


def test_the_accounts_are_read_whole_or_read_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everything is read twice and taken only when both readings are the same: two halves of
    two whole lists are no list."""
    # Both before and after, the other account is in the group: first listed in it, then by
    # its primary group. Read half each, it would be in neither.
    before = (
        "me:x:1000:100::/home/me:/bin/sh\nyou:x:1001:101::/home/you:/bin/sh\n",
        "me:x:100:you\n",
    )
    after = (
        "me:x:1000:100::/home/me:/bin/sh\nyou:x:1001:100::/home/you:/bin/sh\n",
        "me:x:100:\n",
    )
    lookups = Lookups(monkeypatch, tmp_path)
    monkeypatch.setattr(accounts, "_accounts", lookups.read_accounts)
    read_pinned = accounts._pinned
    changes: list[int] = []

    def replace(text: tuple[str, str]) -> None:
        for path, content in zip((lookups.passwd, lookups.group), text, strict=True):
            new = path.with_name(path.name + ".new")
            new.write_text(content)
            os.replace(new, path)

    def pinned_with_a_change(every: bool) -> Any:
        def pinned(path: str, limit: int) -> bytes:
            data = read_pinned(path, limit)
            if path == str(lookups.passwd) and (every or not changes):
                changes.append(1)
                replace(after if len(changes) % 2 else before)
            return data

        return pinned

    # A change between the two files of one reading: the reading is half of each.
    replace(before)
    monkeypatch.setattr(accounts, "_pinned", pinned_with_a_change(every=False))
    assert _others_in() == "another account is in the group"
    assert changes == [1]
    # Changed on every reading, they are no answer.
    changes.clear()
    replace(before)
    monkeypatch.setattr(accounts, "_pinned", pinned_with_a_change(every=True))
    assert _others_in() == "the account files changed while they were read; ask again"
    assert len(changes) == 2 * accounts._ATTEMPTS
    # The bytes are compared, not what the files' names say of them: a file written in place
    # between the readings, its device, inode, size and times all the same, is read again.
    monkeypatch.setattr(accounts, "_pinned", read_pinned)
    monkeypatch.setattr(accounts, "_identity", lambda found: (0,))
    lookups.passwd.write_text(before[0])
    lookups.group.write_text("me:x:100:\n")
    read_groups = accounts._groups
    written: list[int] = []

    def groups_written_in_place(data: bytes) -> list[Group]:
        if not written:
            written.append(1)
            lookups.group.write_text("me:x:100:you\n")
        return read_groups(data)

    monkeypatch.setattr(accounts, "_groups", groups_written_in_place)
    assert _others_in() == "another account is in the group"
    assert written == [1]
    monkeypatch.undo()


def test_what_is_read_is_what_the_names_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file or a directory read through one descriptor is taken only when its name still
    names it once it is read: what was opened is what was sampled."""
    lookups = Lookups(
        monkeypatch, tmp_path, [("me", 1000, 100), ("you", 1001, 100)], [("me", 100, [])]
    )
    assert _others_in() == "another account is in the group"
    # Another file opened for the passwd file, one that does not list the other account.
    other = tmp_path / "other-passwd"
    other.write_text("me:x:1000:100::/home/me:/bin/sh\n")
    real_open = os.open

    def opened(path: Any, *given: Any, **named: Any) -> int:
        if str(path) in redirected:
            path = redirected[str(path)]
        return real_open(path, *given, **named)

    redirected = {str(lookups.passwd): str(other)}
    monkeypatch.setattr(accounts.os, "open", opened)
    assert _others_in() == "the account files changed while they were read; ask again"
    # Another directory opened for a place of drop-in records, one that holds none.
    empty = tmp_path / "empty"
    empty.mkdir()
    lookups.records.mkdir()
    (lookups.records / "you.user").write_text("{}")
    lookups.users = [("me", 1000, 100)]
    redirected = {str(lookups.records): str(empty)}
    assert _others_in() == "the account files changed while they were read; ask again"
    redirected = {}
    assert _others_in() == f"systemd keeps user records in {lookups.records}"


def test_systemd_s_places_are_read_only_where_systemd_is_a_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookups = Lookups(
        monkeypatch,
        tmp_path,
        [("me", 1000, 100)],
        [("me", 100, [])],
        "passwd: files\ngroup: files\n",
    )
    # Places that cannot be listed (a name below a file), never looked at.
    unlistable = f"{lookups.passwd}/userdb"
    monkeypatch.setattr(accounts, "USERDB", unlistable)
    monkeypatch.setattr(accounts, "USERDB_RECORDS", (unlistable,))
    assert _others_in() is None
    lookups.file.write_text(LISTED)
    assert _others_in() == "the services of systemd's user records cannot be listed"
    monkeypatch.setattr(accounts, "USERDB", str(lookups.userdb))
    assert _others_in() == f"systemd's user records in {unlistable} cannot be listed"


def test_the_account_files_answer_only_for_the_machine_the_router_runs_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In a user namespace or a container of its own, the files the router sees need not list
    the accounts that can write to a directory shared into it."""
    lookups = Lookups(monkeypatch, tmp_path, [("me", 1000, 100)], [("me", 100, [])])
    assert _others_in() is None
    why = "the router runs in a user namespace of its own, whose account files need not be"
    for mapped in (lookups.uid_map, lookups.gid_map):
        for wrong in ("0 1000 1\n", "0 0 4294967295\n1 2 3\n", "0 100000 65536\n", ""):
            mapped.write_text(wrong)
            assert str(_others_in()).startswith(why), (mapped, wrong)
        mapped.unlink()
        assert _others_in() == f"{mapped} cannot be read"
        mapped.write_text("0 0 4294967295\n")
    assert _others_in() is None
    lookups.container.write_text("")
    assert str(_others_in()).startswith("the router runs in a container, whose account files")
    lookups.container.unlink()
    monkeypatch.setattr(accounts, "CONTAINER_MARKERS", (f"{lookups.passwd}/marker",))
    assert _others_in() == "whether the router runs in a container cannot be told"


def test_only_another_account_s_write_refuses_a_directory_on_the_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    me = 1000
    lists: list[int] = []

    def listed(handle: int) -> str | None:
        lists.append(handle)
        return None

    monkeypatch.setattr(repository, "_mode_decides", listed)

    def written(mode: int, uid: int, accounts: Accounts | None) -> str | None:
        return repository._written_by_others(7, _status(mode, uid), accounts)

    unasked = Unasked(me)
    assert written(0o755, me, unasked) is None
    assert written(0o755, 0, unasked) is None
    # Sticky: nobody else can replace a name that is not theirs.
    assert written(0o1777, 0, unasked) is None
    assert written(0o757, me, unasked) == "a directory on the way is writable by others"
    # Root's directories keep root's rule, whoever is in their group.
    assert written(0o775, 0, unasked) == "a directory of root's on the way is writable by its group"
    # Without the operator's word that the account files answer for who writes, any group's
    # write refuses, and nothing is asked.
    assert written(0o775, me, None) == "a directory on the way is writable by its group"
    assert lists == []
    lookups = Lookups(monkeypatch, tmp_path, [("me", me, 100)], [("me", 100, [])])
    assert written(0o775, me, Accounts(me)) is None
    # A group of the owner's alone, and nothing but the mode decides who writes.
    assert lists == [7]
    lookups.users.append(("other", 1001, 100))
    assert written(0o775, me, Accounts(me)) == (
        "a directory on the way is writable by its group, and another account is in the group"
    )
    lookups.users.pop()
    monkeypatch.setattr(repository, "_mode_decides", lambda handle: "it has one")
    assert written(0o775, me, Accounts(me)) == (
        "a directory on the way is writable by its group, and it has one"
    )


def _posix_list(*named_users: int) -> bytes:
    """A POSIX access control list as the kernel keeps it: rwx for the owner, each user
    named and the mask, r-x for the group and others."""
    undefined = 0xFFFFFFFF
    entries = [(0x01, 7, undefined), *((0x02, 7, uid) for uid in named_users)]
    entries += [(0x04, 5, undefined), (0x10, 7, undefined), (0x20, 5, undefined)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)


def _set_access_list(path: Path, *named_users: int) -> bool:
    """Whether the list could be set: ``False`` where the file system keeps none."""
    try:
        os.setxattr(path, "system.posix_acl_access", _posix_list(*named_users))
    except OSError as error:
        if error.errno == errno.EOPNOTSUPP:
            return False
        raise
    return True


def test_a_directory_whose_access_control_list_names_another_account_is_not_the_owner_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a list, the mode's group bits are its mask: every account it names writes by
    them, whoever is in the group."""
    monkeypatch.setattr(repository, "_mount", lambda handle: ("ext4", frozenset({"rw"})))
    shared = tmp_path / "shared"
    shared.mkdir()
    if not _set_access_list(shared, 4343):
        pytest.skip("this file system keeps no access control list")
    assert stat.S_IMODE(shared.stat().st_mode) == 0o775
    handle = os.open(shared, os.O_RDONLY | os.O_DIRECTORY)
    try:
        why = "the directory has an access control list, which can let others write to it"
        assert repository._mode_decides(handle) == why
        os.removexattr(shared, "system.posix_acl_access")
        assert repository._mode_decides(handle) is None
    finally:
        os.close(handle)


def test_only_a_local_file_system_without_an_access_control_list_leaves_the_mode_to_decide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same answers about lists, on mounts that decide permissions otherwise."""
    handle = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    attributes: dict[str, bytes | OSError] = {}

    def getxattr(path: str, attribute: str, **named: object) -> bytes:
        answer = attributes.get(attribute, OSError(errno.ENODATA, "no such attribute"))
        if isinstance(answer, OSError):
            raise answer
        return answer

    def mounted(kind: str | None, *options: str) -> None:
        mount = None if kind is None else (kind, frozenset({"rw", *options}))
        monkeypatch.setattr(repository, "_mount", lambda handle: mount)

    monkeypatch.setattr(repository.os, "getxattr", getxattr)
    try:
        for kind in sorted(repository.LOCAL_FILE_SYSTEMS):
            mounted(kind)
            assert repository._mode_decides(handle) is None, kind
        # A file system that keeps no lists says so, and that is no list.
        attributes["system.posix_acl_access"] = OSError(errno.EOPNOTSUPP, "not supported")
        assert repository._mode_decides(handle) is None
        for kind in ("overlay", "fuse.sshfs", "nfs4", "cifs", "zfs"):
            mounted(kind)
            assert repository._mode_decides(handle) == (
                f"the directory is on a file system ('{kind}') whose permissions are not only "
                "its mode's"
            )
        mounted("fuse.a\nb")
        assert "on a file system (another kind)" in str(repository._mode_decides(handle))
        mounted(None)
        assert repository._mode_decides(handle) == "the directory's file system cannot be told"
        # The same ext4 seen through a mount that maps its owners: another view shows others.
        mounted("ext4", "idmapped")
        assert repository._mode_decides(handle) == (
            "the directory is seen through a mount that maps its owners to others"
        )
        mounted("ext4")
        attributes["system.posix_acl_access"] = b"\2\0\0\0"
        why = "the directory has an access control list, which can let others write to it"
        assert repository._mode_decides(handle) == why
        attributes["system.posix_acl_access"] = OSError(errno.EACCES, "denied")
        why = "whether the directory has an access control list cannot be told"
        assert repository._mode_decides(handle) == why
    finally:
        os.close(handle)


def test_the_mount_of_a_directory_is_the_kernel_s_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    handle = os.open(tmp_path, os.O_PATH | os.O_DIRECTORY)
    try:
        found = repository._mount(handle)
        # The file systems mounted from the directory's device, read apart from the descriptor.
        device = os.stat(tmp_path).st_dev
        number = f"{os.major(device)}:{os.minor(device)}"
        kinds = {
            line.split(" - ", 1)[1].split(" ")[0]
            for line in Path("/proc/self/mountinfo").read_text().splitlines()
            if line.split(" ")[2] == number
        }
        assert found is not None and found[0] in kinds, (found, kinds)
        mounts = tmp_path / "mountinfo"
        info = tmp_path / "fdinfo"
        monkeypatch.setattr(repository, "MOUNTINFO", str(mounts))
        monkeypatch.setattr(repository, "FDINFO", str(info))
        info.write_bytes(b"pos:\t0\nflags:\t010000000\nmnt_id:\t31\nino:\t2\n")
        table = (
            b"22 1 0:21 / /proc rw,nosuid shared:12 - proc proc rw\n"
            b"31 22 0:50 / /home/a\\040-\\040b rw,idmapped shared:1 master:2 - ext4 /dev/x rw\n"
        )
        mounts.write_bytes(table)
        assert repository._mount(handle) == ("ext4", frozenset({"rw", "idmapped"}))
        # Lines end at a newline byte, whatever else a path in one holds: another mount's line
        # with what looks like this one's after a line separator is not this one's.
        mounts.write_bytes(
            b"40 22 0:51 / /a\xe2\x80\xa831 22 0:50 / /b rw - xfs /dev/y rw\n"
            b"31 22 0:50 / /home rw shared:1 - ext4 /dev/x rw\n"
        )
        assert repository._mount(handle) == ("ext4", frozenset({"rw"}))
        # A line without the separator, or without a type after it, says no type.
        for wrong in (
            b"31 22 0:50 / /home rw shared:1\n",
            b"31 22 0:50 / /home rw -\n",
            b"31 22 0:50 / /home rw - tmpfs\n",
            b"31 22 0:50 / /home rw - tmpfs none rw extra\n",
            b"31 22 0:50 / /home rw - tmpfs none rw",
            b"31 2\n",
        ):
            mounts.write_bytes(wrong)
            assert repository._mount(handle) is None, wrong
        # Only whole lines within the bound: this mount's line cut by it is not taken, and one
        # before it still is.
        long = b"40 22 0:51 / /" + b"x" * 200 + b" rw - xfs /dev/y rw\n"
        mine = b"31 22 0:50 / /home rw - ext4 /dev/x rw\n"
        monkeypatch.setattr(repository, "_MOUNTS_LIMIT", len(long) + len(mine) - 2)
        mounts.write_bytes(long + mine)
        assert repository._mount(handle) is None
        mounts.write_bytes(mine + long)
        assert repository._mount(handle) == ("ext4", frozenset({"rw"}))
        mounts.write_bytes(table)
        for wrong in (b"pos:\t0\nmnt_id:\t99\n", b"pos:\t0\n", b"mnt_id:\t31\nmnt_id:\t22\n"):
            info.write_bytes(wrong)
            assert repository._mount(handle) is None, wrong
        info.unlink()
        assert repository._mount(handle) is None
    finally:
        os.close(handle)


def _router_user(monkeypatch: pytest.MonkeyPatch, *directories: Path) -> int:
    """Who the router's user is for a walk through ``directories``: the test's, or, as root,
    a stand-in they are given to with a group of the stand-in's, as root's own keep root's
    rule and root's group is never another's alone."""
    me = os.geteuid()
    if me != 0:
        return me
    for directory in directories:
        os.chown(directory, STAND_IN, STAND_IN)
    monkeypatch.setattr(repository.os, "geteuid", lambda: STAND_IN)
    return STAND_IN


def test_a_way_only_the_person_s_own_group_may_write_to_is_walked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    documents = tmp_path / "Documents"
    tree = [documents, documents / "Dev", documents / "Dev" / "notes"]
    tree[-1].mkdir(parents=True)
    for directory in tree:
        directory.chmod(0o775)
    me = _router_user(monkeypatch, *tree)
    mine = tree[-1].stat().st_gid
    lookups = Lookups(monkeypatch, tmp_path, [("me", me, mine)], [("me", mine, [])])
    # Only on the operator's word, for a workspace and for an operator's directory alike.
    with pytest.raises(ValueError, match="^a directory on the way is writable by its group$"):
        open_outside_repositories(str(tree[-1]))
    under = tree[-1] / "operator"
    under.mkdir(mode=0o755)
    with pytest.raises(ConfigError, match="a directory on the way is writable by its group"):
        read_operator_definition(str(under), "a" * 40)
    with pytest.raises(ConfigError, match="no directory .agent-router of its own there"):
        read_operator_definition(str(under), "a" * 40, private_groups=True)
    assert lookups.reads == 1
    lookups.reads = 0
    os.close(open_outside_repositories(str(tree[-1]), private_groups=True))
    # Three directories its group may write to, one reading of the accounts.
    assert lookups.reads == 1
    # Nothing is kept between checks: the next one sees who is in the group now.
    lookups.users.append(("other", me + 1, mine))
    with pytest.raises(ValueError, match="writable by its group, and another account is in the"):
        open_outside_repositories(str(tree[-1]), private_groups=True)
    assert lookups.reads == 2
    lookups.users.pop()
    # An access control list naming another account on a directory on the way.
    if _set_access_list(tree[1], me + 1):
        with pytest.raises(ValueError, match="writable by its group, and the directory has an acc"):
            open_outside_repositories(str(tree[-1]), private_groups=True)
        os.removexattr(tree[1], "system.posix_acl_access")
    os.close(open_outside_repositories(str(tree[-1]), private_groups=True))
    reads = lookups.reads
    # A way nobody's group may write to reads nothing.
    for directory in tree:
        directory.chmod(0o755)
    os.close(open_outside_repositories(str(tree[-1]), private_groups=True))
    assert lookups.reads == reads


def test_the_way_to_an_operator_s_directory_is_walked_on_the_operator_s_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator's ``private_groups`` holds for the way to a directory a project is bound
    by as for a workspace; a project's documents cannot give it."""
    from test_config import BINDINGS_FILE, _every_repository, _refused

    base = tmp_path / "base"
    base.mkdir()
    installation, tree = _every_repository(base)
    base.chmod(0o775)
    me = _router_user(monkeypatch, base)
    mine = base.stat().st_gid
    lookups = Lookups(monkeypatch, tmp_path, [("me", me, mine)], [("me", mine, [])])
    request = installation.request(workspace={"cwd": str(installation.repository)})
    refused = _refused(installation)
    problems = " ".join(str(problem) for problem in refused.problems)
    assert "(directory): a directory on the way is writable by its group" in problems
    assert lookups.reads == 0
    installation.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(private_groups=True))
    run = installation.configuration().pin(installation.principal, request)
    assert run.operators and lookups.reads > 0
