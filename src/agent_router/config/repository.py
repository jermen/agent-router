"""What a repository says about itself, read from a commit and never from a worktree.

A project's configuration and policy are judged as they were committed at the
revision a run is pinned to. A worker's worktree, the index and uncommitted
edits do not exist for this module: it asks git for objects.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..contracts import ProjectConfig, ProjectPolicy
from .accounts import Accounts, shown
from .documents import (
    MAX_BYTES,
    ConfigError,
    Problem,
    close,
    content_digest,
    decode,
    open_directory,
    ownership_problem,
    parse,
    read_at,
)

PROJECT_FILE = ".agent-router/project.yaml"
POLICY_FILE = ".agent-router/policy.yaml"

_REVISION = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_REGULAR_FILE_MODES = {"100644", "100755"}


#: Reading configuration contacts nobody. A partial clone would fetch a missing
#: object from its remote, so two things say no. An allowlist of transports that
#: is set and names none lets no protocol through, whatever a repository's or a
#: user's configuration allows (``protocol.<name>.allow`` does not override it).
#: That one does not depend on how new git is. And lazy fetching is switched off
#: where git knows the switch, which the git of the CI image (2.39.5) does.
#: Either is enough for a missing object to be an error.
_NO_TRANSPORT = {"GIT_ALLOW_PROTOCOL": "", "GIT_NO_LAZY_FETCH": "1"}


class GitError(Exception):
    """git did not answer. The message never contains repository content."""


def _git(root: str, *arguments: str) -> bytes:
    """Run a read-only git command in a repository, inheriting nothing that could redirect it."""
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/nonexistent"),
        "LC_ALL": "C",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_TERMINAL_PROMPT": "0",
        **_NO_TRANSPORT,
    }
    # A replacement ref would let a commit be read as a tree it does not have.
    command = [
        "git",
        "--no-optional-locks",
        "--no-replace-objects",
        "-c",
        "core.fsmonitor=false",
        "-C",
        root,
        *arguments,
    ]
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, arguments validated by the callers
            command, env=environment, capture_output=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitError(f"git {arguments[0]} did not run: {type(error).__name__}") from None
    if done.returncode != 0:
        raise GitError(f"git {arguments[0]} failed with status {done.returncode}")
    return done.stdout


def toplevel(cwd: str) -> str | None:
    """The repository that really contains a directory, with every link resolved.

    ``None`` when the directory does not exist or is in no repository. A linked
    worktree and a repository nested in another one have their own top level;
    neither is the repository around it.
    """
    try:
        # A relative path is read against the process's own directory, and that
        # can be gone: no directory, no repository.
        real = os.path.realpath(cwd)
    except OSError:
        return None
    if not os.path.isdir(real):
        return None
    try:
        answer = _git(real, "rev-parse", "--show-toplevel")
    except GitError:
        return None
    path = answer.decode("utf-8", "replace").rstrip("\n")
    if not path:
        return None
    try:
        top = os.path.realpath(path)
    except OSError:
        return None
    # A repository can be configured to call any directory its work tree. The top
    # level counts only when the directory that was asked about is inside it.
    if real != top and not real.startswith(top.rstrip(os.sep) + os.sep):
        return None
    return top


def workspace_root(cwd: str) -> str | None:
    """Where a run of a directory works: the top level of the checkout around it, or a
    directory in no checkout itself, links resolved. ``None`` when it is not there.

    Whether such a directory is in no repository is the pin's question
    (``Configuration.authorize``), not this one's.
    """
    top = toplevel(cwd)
    if top is not None:
        return top
    try:
        real = os.path.realpath(cwd, strict=True)
    except (OSError, ValueError):
        return None
    return real if os.path.isdir(real) else None


def head(root: str) -> str:
    """The commit a workspace is at: the revision a run submitted now is pinned to."""
    answer = _git(root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").decode().strip()
    if not _REVISION.fullmatch(answer):
        raise GitError("git rev-parse did not name a commit")
    return answer


def blob(root: str, revision: str, path: str) -> bytes | None:
    """A regular file as committed at a revision, or ``None`` when the commit has none there.

    A symbolic link is not a file here: a repository cannot point its policy at
    something outside of what was committed.
    """
    if not _REVISION.fullmatch(revision):
        raise GitError("not a full revision")
    listing = _git(root, "ls-tree", "-z", "--full-tree", revision, "--", path)
    if not listing:
        return None
    meta, _, name = listing.rstrip(b"\0").partition(b"\t")
    mode, kind, object_id = meta.decode().split()
    if name.decode("utf-8", "replace") != path or kind != "blob":
        return None
    if mode not in _REGULAR_FILE_MODES:
        raise GitError("the path is not a regular file in that commit")
    size = int(_git(root, "cat-file", "-s", object_id).decode().strip())
    if size > MAX_BYTES:
        raise GitError("the file is larger than a configuration document")
    return _git(root, "cat-file", "blob", object_id)


def committed(root: str, revision: str, path: str) -> bool:
    """Whether a commit has anything at a path: a file, a link, a directory or a submodule.

    ``blob`` answers ``None`` for what is no file there; this tells that apart
    from nothing at all.
    """
    if not _REVISION.fullmatch(revision):
        raise GitError("not a full revision")
    listing = _git(root, "ls-tree", "-z", "--full-tree", revision, "--", path)
    _, _, name = listing.rstrip(b"\0").partition(b"\t")
    return name == path.encode()


@dataclass(frozen=True)
class ProjectDefinition:
    """A repository's configuration and policy at one revision."""

    revision: str
    config: ProjectConfig
    policy: ProjectPolicy
    config_digest: str
    policy_digest: str
    #: The bytes both documents were read from, the project's first, where the router
    #: keeps what it read (the operator's documents, ADR 0019).
    sources: tuple[bytes, bytes] | None = field(default=None, compare=False, repr=False)


def files(root: str, revision: str) -> frozenset[str]:
    """The paths of every file a commit has, relative to the repository root."""
    if not _REVISION.fullmatch(revision):
        raise GitError("not a full revision")
    listing = _git(root, "ls-tree", "-r", "-z", "--name-only", "--full-tree", revision)
    return frozenset(name.decode("utf-8", "replace") for name in listing.split(b"\0") if name)


def read_definition(root: str | Path, revision: str) -> ProjectDefinition:
    """Both project documents as committed at ``revision``.

    Raises ``ConfigError`` when one is missing, is not a regular file, or does
    not validate. There is no default policy: a repository that says nothing has
    not opted in.
    """
    problems: list[Problem] = []
    documents = {}
    for name, contract in ((PROJECT_FILE, ProjectConfig), (POLICY_FILE, ProjectPolicy)):
        try:
            data = blob(str(root), revision, name)
        except GitError as error:
            problems.append(Problem(name, "(file)", str(error)))
            continue
        if data is None:
            problems.append(Problem(name, "(file)", "not committed at the pinned revision"))
            continue
        try:
            documents[name] = parse(contract, decode(data, name), name, foreign=True)
        except ConfigError as error:
            problems.extend(error.problems)
    if problems:
        raise ConfigError(problems)
    return _definition(revision, documents)


#: Where the operator keeps the documents of a project bound by a directory.
DEFINITION_DIRECTORY = ".agent-router"
#: How often the operator's two documents are read again when they changed while being read.
_READS = 3
#: A directory opened only to be walked through and judged, never listed.
_WALK = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
#: What makes a directory a git directory of its own (a bare repository, a ``.git``): a
#: ``HEAD`` that is a file or a link, and ``objects`` and ``refs`` that are directories or
#: links (git follows a link to its object or ref storage; where it leads is not asked).
_GIT_DIRECTORY = (
    ("HEAD", (stat.S_ISREG, stat.S_ISLNK)),
    ("objects", (stat.S_ISDIR, stat.S_ISLNK)),
    ("refs", (stat.S_ISDIR, stat.S_ISLNK)),
)
#: A linked worktree's git directory (``<repository>/worktrees/<name>``): a ``HEAD`` and a
#: ``commondir`` naming where its objects and refs are.
_LINKED_GIT_DIRECTORY = (
    ("HEAD", (stat.S_ISREG, stat.S_ISLNK)),
    ("commondir", (stat.S_ISREG, stat.S_ISLNK)),
)


class _NotOperators(Exception):
    """The operator's directory is not shown to be theirs alone and outside every repository."""


def git_path(answer: bytes) -> str | None:
    """A path git printed on a line of its own, exactly, links resolved; ``None`` if it is none.

    Only the newline git ends the line with is taken off: a name may end in a
    space. Every component must be there and searchable (strict resolution).
    The resolver and the writer of a run read git's answer through this one
    function, so they cannot name two directories for one answer.
    """
    path = answer.decode("utf-8", "surrogateescape").removesuffix("\n")
    if not path or "\n" in path or not os.path.isabs(path):
        return None
    try:
        return os.path.realpath(path, strict=True)
    except (OSError, ValueError):
        return None


@dataclass(frozen=True)
class GitDirectory:
    """The directory git keeps a checkout's commits in: its real path, and which directory
    it was (device and inode) when it was found there. Another directory put under the same
    name is another one."""

    path: str
    device: int
    inode: int

    def to_json(self) -> str:
        return json.dumps({"path": self.path, "device": self.device, "inode": self.inode})

    @classmethod
    def from_json(cls, text: str | None) -> GitDirectory | None:
        """The directory a note recorded; ``None`` for no note, or one that says no such thing."""
        try:
            found = json.loads(text) if text is not None else None
            if not isinstance(found, dict) or set(found) != {"path", "device", "inode"}:
                return None
            path, device, inode = found["path"], found["device"], found["inode"]
        except ValueError:
            return None
        if not isinstance(path, str) or not os.path.isabs(path):
            return None
        if not all(isinstance(one, int) and not isinstance(one, bool) for one in (device, inode)):
            return None
        return cls(path, device, inode)


def git_directory(path: str) -> GitDirectory | None:
    """Which directory is at a real path now, or ``None`` when none is."""
    try:
        status = os.stat(path, follow_symlinks=False)
    except OSError:
        return None
    if not stat.S_ISDIR(status.st_mode):
        return None
    return GitDirectory(path, status.st_dev, status.st_ino)


def open_git_directory(recorded: GitDirectory) -> int | None:
    """The recorded directory, opened: a descriptor of exactly that directory, or ``None``.

    Whatever is under its name is opened and compared by device and inode, so a
    directory put in its place is not taken for it. The caller closes the
    descriptor, and writes through it, not through the name (``workspaces.git``).
    """
    try:
        handle = os.open(recorded.path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    status = os.fstat(handle)
    if (status.st_dev, status.st_ino) != (recorded.device, recorded.inode):
        close(handle)
        return None
    return handle


def common_directory(root: str) -> str | None:
    """Where a checkout's repository keeps its objects and refs, links resolved, or ``None``.

    The run's commits are handed over there (``Workspaces.publish``): for a
    linked worktree or a submodule it is not below the checkout.
    """
    try:
        answer = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    except GitError:
        return None
    return git_path(answer)


def is_repository(handle: int) -> bool:
    """Whether a directory is the top of a work tree or a git directory itself.

    Git finds a repository by a ``.git`` in the directory it is asked about or
    one above it, or takes a directory for a git directory by what it holds. It
    is conservative: a ``.git`` of any kind counts, and so do a ``HEAD`` file
    beside ``objects`` and ``refs`` that are directories or links, or beside a
    ``commondir`` (a linked worktree's), whether git would take them or not.
    Raises ``ValueError`` for a question this cannot answer (anything but "not
    there").
    """
    for names in (((".git", ()),), _GIT_DIRECTORY, _LINKED_GIT_DIRECTORY):
        found = 0
        for name, kinds in names:
            try:
                status = os.stat(name, dir_fd=handle, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                raise ValueError("whether it lies in a repository cannot be told") from None
            if not kinds or any(kind(status.st_mode) for kind in kinds):
                found += 1
        if found == len(names):
            return True
    return False


def _no_repository(handle: int) -> None:
    """Refuse a directory that is the top of a work tree or a git directory itself
    (``is_repository``).

    Asked of every directory from the root down, so a walk that finds none
    anywhere has shown that git finds none. A work tree attached from elsewhere
    (``GIT_DIR``, ``core.worktree``) is not found, as git's own discovery does
    not find it. A question this cannot answer is no answer, and refuses too.
    """
    try:
        found = is_repository(handle)
    except ValueError as why:
        raise _NotOperators(str(why)) from None
    if found:
        raise _NotOperators("it lies in a repository")


#: File systems whose permissions the kernel decides from the mode and, where there is one, a
#: POSIX access control list, and nothing else: no server, no program of their own, and no
#: other file system below them that another view could write through (not ``overlay``).
LOCAL_FILE_SYSTEMS = frozenset({"ext2", "ext3", "ext4", "xfs", "btrfs", "tmpfs"})
#: Where the kernel says which mount a descriptor is on, and what each mount is.
FDINFO = "/proc/self/fdinfo/{}"
MOUNTINFO = "/proc/self/mountinfo"
#: The most of ``mountinfo`` that is read: a line beyond it is not this mount's.
_MOUNTS_LIMIT = 16 << 20
#: The extended attribute that holds a POSIX access control list, whose mask the mode's group
#: bits then show.
_ACCESS_LIST = "system.posix_acl_access"


def _mount(handle: int) -> tuple[str, frozenset[str]] | None:
    """The type of the file system a descriptor's directory is on, and the options of its
    mount, as the kernel says them, or ``None`` if they cannot be told.

    The mount is the descriptor's (``mnt_id``), found in ``mountinfo`` by its
    documented fields: its ID first, its options sixth, then optional fields up
    to a lone ``-``, and the type, the source and the super options after it,
    no more. Lines end at a newline byte; a path in a line has its blanks
    escaped. Only whole lines within the bound are read: a line cut by it is
    not taken for the mount's.
    """
    try:
        with open(FDINFO.format(handle), "rb") as file:
            info = file.read(1 << 16)
        with open(MOUNTINFO, "rb") as file:
            table = file.read(_MOUNTS_LIMIT)
    except OSError:
        return None
    mounts = [line[8:].strip() for line in info.split(b"\n") if line.startswith(b"mnt_id:\t")]
    if len(mounts) != 1 or not mounts[0].isdigit():
        return None
    for line in table.split(b"\n")[:-1]:
        fields = line.split(b" ")
        if fields[0] != mounts[0]:
            continue
        try:
            separator = fields.index(b"-", 6)
            if len(fields) != separator + 4:
                return None
            kind = fields[separator + 1].decode("ascii")
            options = fields[5].decode("ascii")
        except (ValueError, IndexError, UnicodeDecodeError):
            return None
        return (kind, frozenset(options.split(","))) if kind else None
    return None


def _mode_decides(handle: int) -> str | None:
    """Why something but a directory's mode may decide who writes to it, if it may.

    It may on a file system whose permissions are not the kernel's from the
    mode alone (a network's, a program's, an overlay of others), or that cannot
    be told; through a mount that maps IDs, where the owner and group shown
    are not those another view of the same directory shows; and where the
    directory has an access control list, or whether it has one cannot be
    told. A local file system that keeps no list answers that it has none.
    """
    mount = _mount(handle)
    if mount is None:
        return "the directory's file system cannot be told"
    kind, options = mount
    if kind not in LOCAL_FILE_SYSTEMS:
        return (
            f"the directory is on a file system ({shown(kind, 'another kind')}) whose permissions "
            "are not only its mode's"
        )
    if "idmapped" in options:
        return "the directory is seen through a mount that maps its owners to others"
    try:
        os.getxattr(f"/proc/self/fd/{handle}", _ACCESS_LIST)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.EOPNOTSUPP):
            return None
        return "whether the directory has an access control list cannot be told"
    return "the directory has an access control list, which can let others write to it"


def _written_by_others(
    handle: int, status: os.stat_result, accounts: Accounts | None
) -> str | None:
    """Why another account than the owner may write to a directory on the way, if one may.

    Nobody else may where nobody else can replace a name that is not theirs
    (it is sticky, as ``/tmp`` is), or where only the owner writes. A group's
    write is the owner's own only where the operator said this machine's
    account files answer for who can write here (``accounts`` is given,
    ``LocalBindings.private_groups``), the owner is the router's user, the
    group is the router's user's alone (``Accounts.others_in``), and nothing
    but the mode decides who writes (``_mode_decides``): with an access
    control list, the group's bits are its mask, which every account it names
    writes by. A directory of root's keeps the rule that nobody but root
    writes to it.
    """
    if status.st_mode & stat.S_ISVTX:
        return None
    if status.st_mode & stat.S_IWOTH:
        return "a directory on the way is writable by others"
    if not status.st_mode & stat.S_IWGRP:
        return None
    if status.st_uid == 0:
        return "a directory of root's on the way is writable by its group"
    if accounts is None:
        return "a directory on the way is writable by its group"
    why = accounts.others_in(status.st_gid)
    if why is None:
        why = _mode_decides(handle)
    if why is None:
        return None
    return f"a directory on the way is writable by its group, and {why}"


def _walked(path: str, *, private_groups: bool) -> int:
    """The directory a canonical path names, opened from the root one name at a time.

    No name is followed as a link. Every directory on the way belongs to the
    router's user or root and is writable by no other account
    (``_written_by_others``), and none of them is in a repository. With
    ``private_groups`` (the operator's word, ``LocalBindings.private_groups``)
    a group of the router's user's alone is that user; the accounts are then
    read for one walk, at most once (``Accounts``). The caller closes the
    descriptor.
    """
    if not os.path.isabs(path) or os.path.normpath(path) != path or path == "/":
        raise _NotOperators("not a canonical absolute path below the root")
    owner = os.geteuid()
    accounts = Accounts(owner) if private_groups else None
    handle = os.open("/", _WALK)
    try:
        for name in ["", *path.strip("/").split("/")]:
            if name:
                try:
                    inner = os.open(name, _WALK, dir_fd=handle)
                except OSError as error:
                    if error.errno == errno.ELOOP or _is_link(handle, name):
                        raise _NotOperators(f"'{name}' on the way there is a link") from None
                    raise _NotOperators("missing or unreadable") from None
                close(handle)
                handle = inner
            status = os.fstat(handle)
            if status.st_uid not in (0, owner):
                raise _NotOperators("a directory on the way is another user's")
            why = _written_by_others(handle, status, accounts)
            if why is not None:
                raise _NotOperators(why)
            _no_repository(handle)
        return handle
    except BaseException:
        close(handle)
        raise


def open_outside_repositories(path: str, *, private_groups: bool = False) -> int:
    """A directory shown to be in no repository, opened: a descriptor the caller closes.

    The walk of the operator's documents (``_walked``): from the root one name at
    a time, never through a link, every directory on the way the router's user's
    or root's and writable by no other account, and none of them the top of a
    work tree or a git directory. That git did not answer is not shown by
    this; it is shown here. ``private_groups`` is the operator's word that a group
    of the router's user's own is that user (``_walked``). Raises ``ValueError``
    with the first reason it is not.
    """
    try:
        return _walked(path, private_groups=private_groups)
    except _NotOperators as why:
        raise ValueError(str(why)) from None
    except OSError:
        raise ValueError("missing or unreadable") from None


def _is_link(directory: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode)
    except OSError:
        return False


#: A file opened only to be judged, never read.
_JUDGED = getattr(os, "O_PATH", os.O_RDONLY) | os.O_NOFOLLOW | os.O_CLOEXEC


def _program_written_by_others(
    handle: int, status: os.stat_result, accounts: Accounts | None
) -> str | None:
    """Why another account than the owner may write to a program, if one may: the rule of a
    directory on the way (``_written_by_others``), where being sticky protects nothing."""
    if status.st_mode & stat.S_IWOTH:
        return "it is writable by others"
    if not status.st_mode & stat.S_IWGRP:
        return None
    if status.st_uid == 0:
        return "it is root's and writable by its group"
    if accounts is None:
        return "it is writable by its group"
    why = accounts.others_in(status.st_gid)
    if why is None:
        why = _mode_decides(handle)
    if why is None:
        return None
    return f"it is writable by its group, and {why}"


def walk_program(path: str, *, private_groups: bool = False) -> str | None:
    """Why a program the operator names by its whole path is not theirs alone, or ``None``.

    The walk of the operator's places (``_walked``), from the root one name at
    a time and never through a link, without asking whether a directory is in
    a repository: every directory on the way belongs to the router's user or
    root and no other account may write to it (``_written_by_others``), and
    the program is a regular file that belongs to them and no other account
    may write to. ``private_groups`` is the operator's word that a group of
    the router's user's alone is that user. What it says names no part of the
    path.
    """
    if not os.path.isabs(path) or os.path.normpath(path) != path or path == "/":
        return "it is not named by a canonical whole path"
    owner = os.geteuid()
    accounts = Accounts(owner) if private_groups else None
    *directories, last = path.strip("/").split("/")
    try:
        handle = os.open("/", _WALK)
    except OSError:
        return "the root directory cannot be opened"
    try:
        for name in ["", *directories]:
            if name:
                try:
                    inner = os.open(name, _WALK, dir_fd=handle)
                except OSError as error:
                    if error.errno == errno.ELOOP or _is_link(handle, name):
                        return "a name on the way to it is a link"
                    if error.errno == errno.ENOENT:
                        return "it is not there"
                    if error.errno == errno.ENOTDIR:
                        return "a name on the way to it is not a directory"
                    return "a directory on the way to it cannot be passed"
                close(handle)
                handle = inner
            status = os.fstat(handle)
            if status.st_uid not in (0, owner):
                return "a directory on the way is another user's"
            why = _written_by_others(handle, status, accounts)
            if why is not None:
                return why
        try:
            program = os.open(last, _JUDGED, dir_fd=handle)
        except OSError as error:
            if error.errno == errno.ELOOP or _is_link(handle, last):
                return "it is a link"
            if error.errno == errno.ENOENT:
                return "it is not there"
            return "it cannot be reached"
        try:
            status = os.fstat(program)
            if stat.S_ISLNK(status.st_mode):
                # Opened as a path, a link is the link itself.
                return "it is a link"
            if not stat.S_ISREG(status.st_mode):
                return "it is not a regular file"
            if status.st_uid not in (0, owner):
                return "it is another user's"
            if status.st_nlink != 1:
                # Another name of it is in a place nobody checks by path: a workspace could
                # hold it there. One name, the one walked, is the only one it has.
                return "it has another name (a hard link)"
            return _program_written_by_others(program, status, accounts)
        finally:
            close(program)
    except OSError:
        return "it cannot be reached"
    finally:
        close(handle)


def read_operator_definition(
    under: str, revision: str, *, private_groups: bool = False
) -> ProjectDefinition:
    """Both project documents as the operator keeps them in ``<under>/.agent-router/``.

    For a project bound by a directory (``WorkspaceBinding.under``, named by
    its real path): the run starts from ``revision`` of a repository below it,
    and the documents are the operator's, not the repository's. The directory
    is opened from the root one name at a time, never through a link, and it
    is shown that no directory on the way is in a repository or another
    account's to change (``_walked``, with ``private_groups`` as the operator
    said); ``.agent-router`` is opened inside it,
    and judged the same way; each file is opened inside that, without
    following a link, and must be a regular file of the same owners.

    A release of the documents is both files with one ``version``: the
    operator writes both, under a version neither had, each replaced whole, and
    a version names one content (the version log holds it to that). Both are read twice, in the
    same order, and taken only when each read the same both times and both
    name the same version. A pair of two versions is half a release or none,
    and is read again; one that does not settle is refused, to be asked again.
    Raises ``ConfigError``.
    """
    names = (PROJECT_FILE, POLICY_FILE)

    def refused(message: str) -> ConfigError:
        return ConfigError([Problem(name, "(directory)", message) for name in names])

    try:
        top = _walked(under, private_groups=private_groups)
    except _NotOperators as why:
        raise refused(str(why)) from None
    except OSError:
        raise refused("missing or unreadable") from None
    try:
        reason = _not_operators(top)
        if reason is not None:
            raise refused(reason)
        try:
            inner = os.open(DEFINITION_DIRECTORY, _WALK, dir_fd=top)
        except OSError:
            raise refused(f"no directory {DEFINITION_DIRECTORY} of its own there") from None
        try:
            reason = _not_operators(inner)
            if reason is not None:
                raise refused(reason)
            try:
                _no_repository(inner)
            except _NotOperators as why:
                raise refused(str(why)) from None
            unsettled = "the documents changed while they were read; ask again"
            for _ in range(_READS):
                first = _read_pair(inner)
                if first != _read_pair(inner):
                    continue
                definition = operator_definition(revision, first)
                if definition.config.version == definition.policy.version:
                    return definition
                unsettled = (
                    f"{PROJECT_FILE} has version '{definition.config.version}' and "
                    f"{POLICY_FILE} '{definition.policy.version}': a release names one "
                    "version in both"
                )
            raise refused(unsettled)
        finally:
            close(inner)
    finally:
        close(top)


def _read_pair(directory: int) -> tuple[bytes, bytes]:
    """The bytes of both documents, the project's first. Every problem of either is named."""
    problems: list[Problem] = []
    read: list[bytes] = []
    for name in (PROJECT_FILE, POLICY_FILE):
        try:
            read.append(read_at(directory, name.removeprefix(DEFINITION_DIRECTORY + "/"), name))
        except ConfigError as error:
            problems.extend(error.problems)
    if problems:
        raise ConfigError(problems)
    return read[0], read[1]


def operator_definition(revision: str, sources: tuple[bytes, bytes]) -> ProjectDefinition:
    """The operator's documents made of the bytes they were read from. Raises ``ConfigError``."""
    problems: list[Problem] = []
    documents: dict[str, object] = {}
    for name, contract, data in (
        (PROJECT_FILE, ProjectConfig, sources[0]),
        (POLICY_FILE, ProjectPolicy, sources[1]),
    ):
        try:
            documents[name] = parse(contract, decode(data, name), name)
        except ConfigError as error:
            problems.extend(error.problems)
    if problems:
        raise ConfigError(problems)
    return replace(_definition(revision, documents), sources=sources)


def _not_operators(handle: int) -> str | None:
    try:
        return ownership_problem(os.fstat(handle))
    except OSError:
        return "missing or unreadable"


# --- the documents a run was accepted under ---------------------------------------------------

#: Where the operator's documents of every accepted run are kept, in the state directory.
KEPT_DIRECTORY = "project-documents"
#: The first line of a kept pair. The second gives both sizes; the bytes follow, the project's
#: first, exactly as they were read.
_KEPT_HEADER = b"agent-router kept project documents 1\n"
#: A kept pair is at most both documents at their largest, and its two header lines.
_KEPT_LIMIT = 2 * MAX_BYTES + len(_KEPT_HEADER) + 64


def _kept_name(config_digest: str, policy_digest: str) -> str:
    pair = f"{config_digest}\n{policy_digest}".encode()
    return hashlib.sha256(pair).hexdigest() + ".pair"


def _state(state_dir: str, *, make: bool) -> int:
    """The directory of kept documents, opened and judged. Raises ``ConfigError``."""

    def refused(reason: str = "missing or unreadable") -> ConfigError:
        return ConfigError([Problem(KEPT_DIRECTORY, "(directory)", reason)])

    try:
        if make:
            # As the version log does: the router makes its state directory, nothing above it.
            with contextlib.suppress(FileExistsError, FileNotFoundError):
                os.mkdir(state_dir, 0o700)
        state = open_directory(state_dir)
    except OSError:
        raise refused() from None
    try:
        reason = _not_operators(state)
        if reason is not None:
            raise refused(reason)
        try:
            if make:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(KEPT_DIRECTORY, 0o700, dir_fd=state)
            kept = os.open(KEPT_DIRECTORY, _WALK & ~getattr(os, "O_PATH", 0), dir_fd=state)
        except OSError:
            raise refused("could not be made or opened") from None
        reason = _not_operators(kept)
        if reason is not None:
            close(kept)
            raise refused(reason)
        return kept
    finally:
        close(state)


def _framed(sources: tuple[bytes, bytes]) -> bytes:
    sizes = f"{len(sources[0])} {len(sources[1])}\n".encode()
    return _KEPT_HEADER + sizes + sources[0] + sources[1]


def _unframed(data: bytes) -> tuple[bytes, bytes] | None:
    if len(data) > _KEPT_LIMIT or not data.startswith(_KEPT_HEADER):
        return None
    sizes, _, rest = data[len(_KEPT_HEADER) :].partition(b"\n")
    try:
        first, second = (int(size) for size in sizes.split(b" "))
    except ValueError:
        return None
    if first < 0 or second < 0 or first + second != len(rest):
        return None
    return rest[:first], rest[first:]


def _kept(
    kept: int, name: str, config_digest: str, policy_digest: str, revision: str
) -> ProjectDefinition:
    """The pair kept under a name, held to both digests. Raises ``ConfigError``."""
    unlike = ConfigError([Problem(KEPT_DIRECTORY, "(file)", "not what was kept")])
    sources = _unframed(read_at(kept, name, KEPT_DIRECTORY, _KEPT_LIMIT))
    if sources is None:
        raise unlike
    try:
        definition = operator_definition(revision, sources)
    except ConfigError:
        raise unlike from None
    if (definition.config_digest, definition.policy_digest) != (config_digest, policy_digest):
        raise unlike
    return definition


def _write_all(handle: int, data: bytes) -> None:
    """Every byte, or ``OSError``: a write that takes part of them is asked for the rest."""
    view = memoryview(data)
    while view:
        written = os.write(handle, view)
        if written <= 0:
            raise OSError(errno.EIO, "a write took no bytes")
        view = view[written:]


def keep_operator_definition(state_dir: str, definition: ProjectDefinition) -> None:
    """Keep an accepted pair of the operator's documents, by its digests, durably.

    Before a run is accepted under them: the run is restored from what was kept
    (``kept_operator_definition``), never from the files as they are later. The
    bytes are kept as they were read, so every pair that was read can be read
    back. A pair already kept, and still what its digests say, is not written
    again, but flushed with its name before it is taken: it may be left by a
    write whose flush failed. One that is not is replaced whole, or left as it
    was when the new copy cannot be written. Raises ``ConfigError``.
    """
    if definition.sources is None:
        raise ValueError("only documents with the bytes they were read from can be kept")
    name = _kept_name(definition.config_digest, definition.policy_digest)
    refused = ConfigError([Problem(KEPT_DIRECTORY, "(file)", "could not be written")])
    kept = _state(state_dir, make=True)
    try:
        reused = False
        with contextlib.suppress(ConfigError):
            _kept(kept, name, definition.config_digest, definition.policy_digest, "")
            reused = True
        if reused:
            # Seen is not kept: a copy left by a write whose flush failed is only taken once
            # it and its name are flushed now.
            try:
                handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=kept)
                try:
                    os.fsync(handle)
                finally:
                    close(handle)
                os.fsync(kept)
            except OSError:
                raise refused from None
            return
        partial, handle = _temporary(kept, name)
        try:
            try:
                _write_all(handle, _framed(definition.sources))
                os.fsync(handle)
            finally:
                close(handle)
            os.replace(partial, name, src_dir_fd=kept, dst_dir_fd=kept)
            os.fsync(kept)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(partial, dir_fd=kept)
            raise refused from None
    finally:
        close(kept)


def _temporary(directory: int, name: str, attempts: int = 8) -> tuple[str, int]:
    """A new file of this call's own beside ``name``: its name and an open descriptor.

    A name that is taken is somebody else's file and is left alone; another is
    tried. Raises ``ConfigError`` when none can be made.
    """
    for _ in range(attempts):
        partial = f".{name}.{_nonce()}"
        try:
            handle = os.open(
                partial,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o600,
                dir_fd=directory,
            )
        except FileExistsError:
            continue
        except OSError:
            break
        return partial, handle
    raise ConfigError([Problem(KEPT_DIRECTORY, "(file)", "could not be written")])


def _nonce() -> str:
    return secrets.token_hex(4)


def kept_operator_definition(
    state_dir: str, config_digest: str, policy_digest: str, revision: str
) -> ProjectDefinition:
    """The pair of the operator's documents kept under these digests. Raises ``ConfigError``.

    What is read must still be what its digests say: a kept file that was
    changed is refused, never taken for the documents a run was accepted under.
    """
    kept = _state(state_dir, make=False)
    try:
        return _kept(
            kept, _kept_name(config_digest, policy_digest), config_digest, policy_digest, revision
        )
    finally:
        close(kept)


def _definition(revision: str, documents: Mapping[str, object]) -> ProjectDefinition:
    config, policy = documents[PROJECT_FILE], documents[POLICY_FILE]
    assert isinstance(config, ProjectConfig)
    assert isinstance(policy, ProjectPolicy)
    return ProjectDefinition(
        revision=revision,
        config=config,
        policy=policy,
        config_digest=content_digest(config),
        policy_digest=content_digest(policy),
    )
