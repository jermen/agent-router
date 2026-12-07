"""A directory in no repository, pinned as a commit of the router's own (ADR 0024).

A run is pinned to one content. A checkout has its commits; a directory in no
repository has none, so the router makes one when the request is accepted:
the directory's files, read once, committed in a repository of the router's
state (``<state_dir>/directories``). The run starts from that commit as a run
in a checkout starts from ``HEAD``, and that repository is where its commits
go (``RunConfiguration.repository``). Nothing of the person's directory is
written, and nothing in it is run.

The router reads the files itself and gives git only what it read
(``git fast-import``): every byte is counted as it is read, so what is kept is
within the bounds whatever changes in the directory meanwhile. Git only lists
the names it would add (``git ls-files``), so what ``.gitignore`` files leave
out stays out; it runs under the router's settings, with no configuration,
hook or filter of the person's. Its list is read as it comes and counted,
names and directories, and stopped past the bound. A directory it cannot
read refuses the snapshot: what is left out is left out by the person's
ignore rules, never by an error. A nested repository is left out: a
directory that is the top of a work tree or a git directory itself, by
whatever name (``repository.is_repository``), is a workspace of its own,
and the store of snapshots is one too, wherever it lies.

A file the router reads a credential from is never read into a snapshot, also
by another name (a hard link): ``pin`` refuses the directory.

The commit is a function of the content alone (fixed author, dates and
message), so the same directory read twice is the same commit. It is kept by a
ref of its own name only once a run is accepted on it (``keep``).
"""

from __future__ import annotations

import contextlib
import errno
import os
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Iterator, Sequence
from typing import IO

from .documents import close, ownership_problem
from .repository import (
    GitDirectory,
    git_directory,
    is_repository,
    open_git_directory,
    open_outside_repositories,
)

#: The repository of directory snapshots, in the state directory.
STORE = "directories"
#: At most this many names (files, links, directories) are read of a directory.
MAX_FILES = 5_000
#: At most this many bytes of files are read of a directory.
MAX_BYTES = 50 * 1024 * 1024
#: Every snapshot commit a run was accepted on is kept by a ref of its own name.
_REFS = "refs/directories/"
_MESSAGE = b"A directory in no repository, as the router read it\n"
_REVISION_LENGTHS = (40, 64)
_SECONDS = 120
#: Bytes of git's list per name it may list: more is refused, whatever it says.
_BYTES_PER_NAME = 4096
#: A directory opened only to be judged, never read.
_LOOK = getattr(os, "O_PATH", os.O_RDONLY) | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC

#: The router's git, as a run's workspaces run it: nothing of the person's is read.
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.untrackedCache=false",
    "core.autocrlf=false",
    "core.symlinks=true",
    "core.excludesFile=/dev/null",
    "core.attributesFile=/dev/null",
    "commit.gpgSign=false",
    "gc.auto=0",
    "maintenance.auto=false",
)
_SIGNATURE = b"agent-router <agent-router@localhost> 0 +0000"


class DirectoryError(Exception):
    """Why a directory is not pinned. The message names no content of it."""


def store_of(state_dir: str) -> str:
    """Where a state directory keeps its directory snapshots."""
    return os.path.join(state_dir, STORE)


def _environment(git_dir: str) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_DIR": git_dir,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
    }


def _command(arguments: Sequence[str]) -> list[str]:
    command = ["git", "--no-replace-objects"]
    for setting in _SETTINGS:
        command += ["-c", setting]
    return [*command, *arguments]


def _git(
    arguments: Sequence[str],
    *,
    git_dir: str,
    work_tree: str | None = None,
    index: str | None = None,
    pass_fds: tuple[int, ...] = (),
) -> bytes:
    """Run git on the store. Raises ``DirectoryError`` that names the command, not content."""
    environment = _environment(git_dir)
    if work_tree is not None:
        environment["GIT_WORK_TREE"] = work_tree
    if index is not None:
        environment["GIT_INDEX_FILE"] = index
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, an argument vector
            _command(arguments),
            env=environment,
            capture_output=True,
            timeout=_SECONDS,
            check=False,
            cwd=work_tree if work_tree is not None else "/",
            pass_fds=pass_fds,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DirectoryError(f"git {arguments[0]} did not run ({type(error).__name__})") from None
    if done.returncode != 0:
        raise DirectoryError(f"git {arguments[0]} failed with status {done.returncode}")
    return done.stdout


@contextlib.contextmanager
def _opened(store: GitDirectory) -> Iterator[tuple[str, int]]:
    """The store as git is given it: the very directory it was found as, by its descriptor.

    A directory put under its name since is another one, also a copy of it, and
    is refused: what is written goes to the store the run is recorded with.
    """
    handle = open_git_directory(store)
    if handle is None:
        raise DirectoryError("the store of directory snapshots is not the one it was found as")
    try:
        yield f"/proc/self/fd/{handle}", handle
    finally:
        close(handle)


def _revision(answer: bytes) -> str:
    value = answer.decode("ascii", "replace").strip()
    if len(value) not in _REVISION_LENGTHS or any(c not in "0123456789abcdef" for c in value):
        raise DirectoryError("git did not name an object")
    return value


def _own(path: str) -> None:
    """Refuse a store that is not a directory of the router's user alone."""
    try:
        status = os.stat(path, follow_symlinks=False)
    except OSError:
        raise DirectoryError("the store of directory snapshots cannot be opened") from None
    reason = ownership_problem(status) if stat.S_ISDIR(status.st_mode) else "not a directory"
    if reason is not None:
        raise DirectoryError(f"the store of directory snapshots: {reason}")


def _made(state_dir: str, store: str) -> None:
    """Make the store whole beside its place and rename it there.

    Of callers that make it at once, one store is put in place; the others find
    it there and use it.
    """
    made = tempfile.mkdtemp(prefix=".directories-", dir=state_dir)
    try:
        _git(("init", "-q", "--bare", made), git_dir=made)
        os.rename(made, store)
    except OSError as error:
        if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
            raise
    finally:
        if os.path.lexists(made):
            shutil.rmtree(made, ignore_errors=True)


def open_store(state_dir: str, *, make: bool) -> GitDirectory:
    """The state directory's store, made when ``make`` and missing. Raises ``DirectoryError``.

    As the version log does, the router makes its state directory and nothing
    above it.
    """
    store = store_of(state_dir)
    try:
        if make:
            with contextlib.suppress(FileExistsError):
                os.mkdir(state_dir, 0o700)
            if not os.path.lexists(store):
                _made(state_dir, store)
    except OSError:
        raise DirectoryError("the store of directory snapshots cannot be made") from None
    _own(store)
    found = git_directory(os.path.realpath(store))
    if found is None:
        raise DirectoryError("the store of directory snapshots cannot be opened")
    return found


def _too_many() -> DirectoryError:
    return DirectoryError(
        f"the directory has more than {MAX_FILES} files and directories; a larger one is "
        "routed as a repository"
    )


def _too_large() -> DirectoryError:
    return DirectoryError(
        f"the directory has more than {MAX_BYTES // (1024 * 1024)} MiB of files; a larger one "
        "is routed as a repository"
    )


def _repository(parent: int, name: str | bytes) -> bool:
    """Whether a directory below ``parent`` is a nested repository: left out of the snapshot.
    ``False`` for what cannot be told here; ``_read`` asks again of what it reads."""
    try:
        handle = os.open(name, _LOOK, dir_fd=parent)
    except OSError:
        return False
    try:
        return is_repository(handle)
    except ValueError:
        return False
    finally:
        close(handle)


def _measured(handle: int) -> list[bytes]:
    """Refuse a directory with more than a run is given, before git lists any of it. The
    nested repositories found, by their paths below it: git is told to leave them out.

    Every name below it counts but a nested repository's (``_repository``), and
    links are not followed. The bounds hold for what is listed and read later
    as well (``_listed``, ``_imported``): this only refuses early what is too
    large already.
    """
    names, size = 0, 0
    nested: list[bytes] = []
    for top, directories, files, inner in os.fwalk(b".", dir_fd=handle, follow_symlinks=False):
        kept = []
        for name in directories:
            if _repository(inner, name):
                nested.append(os.path.join(top, name).removeprefix(b"./"))
            else:
                kept.append(name)
        directories[:] = kept
        names += len(directories) + len(files)
        if names > MAX_FILES:
            raise _too_many()
        for name in files:
            try:
                status = os.stat(name, dir_fd=inner, follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError:
                raise DirectoryError("a file of the directory cannot be read") from None
            if stat.S_ISREG(status.st_mode):
                size += status.st_size
        if size > MAX_BYTES:
            raise _too_large()
    return nested


def _excluded(nested: Sequence[bytes]) -> bytes:
    """Patterns that leave each nested repository out of git's list, as an exclude file
    takes them: anchored, a directory, its special characters quoted. A name a line cannot
    hold is left to ``_counted``, which leaves it out as it comes."""
    lines = []
    for path in nested:
        if b"\n" in path or b"\r" in path:
            continue
        quoted = b"".join(b"\\" + bytes([c]) if c in b"\\*?[" else bytes([c]) for c in path)
        lines.append(b"/" + quoted + b"/\n")
    return b"".join(lines)


def _counted(root: int, stream: IO[bytes]) -> list[bytes]:
    """The names of git's list as it comes, nested repositories left out, every name and
    every directory above one counted. Raises ``DirectoryError`` past the bound: what is
    not read yet is never kept."""
    names: list[bytes] = []
    directories: dict[bytes, bool] = {}  # by name: whether it is a nested repository
    pending, size, plain = b"", 0, 0
    while chunk := os.read(stream.fileno(), 1 << 16):
        size += len(chunk)
        if size > MAX_FILES * _BYTES_PER_NAME:
            raise _too_many()
        *complete, pending = (pending + chunk).split(b"\0")
        for name in complete:
            # Git lists a nested checkout it knows as its directory, with a slash: that
            # directory is one, and the name is left out with what lies below one.
            if not name:
                continue
            parts = name.split(b"/")
            nested = False
            for depth in range(1, len(parts)):
                above = b"/".join(parts[:depth])
                if above not in directories:
                    directories[above] = _repository(root, above)
                    plain += not directories[above]
                if directories[above]:
                    nested = True
                    break
            if nested:
                continue
            names.append(name)
            if len(names) + plain > MAX_FILES:
                raise _too_many()
    return names


def _listed(
    handle: int, git_dir: str, index: str, fds: tuple[int, ...], nested: Sequence[bytes] = ()
) -> list[bytes]:
    """The names git would add of the directory, ignored ones and nested repositories left
    out. Git lists them; it reads no file's content, and does not go into the nested
    repositories ``_measured`` found (an exclude file of the command line, which the
    person's ignore rules cannot take back). A directory git could not read is a refusal:
    it would be left out of the snapshot for no reason the person gave."""
    environment = _environment(git_dir)
    environment["GIT_WORK_TREE"] = f"/proc/self/fd/{handle}"
    environment["GIT_INDEX_FILE"] = index
    excludes = f"{index}.exclude"
    with open(excludes, "wb") as written:
        written.write(_excluded(nested))
    with tempfile.TemporaryFile() as said:
        try:
            process = subprocess.Popen(  # noqa: S603 - fixed program, an argument vector
                _command(
                    (
                        "ls-files",
                        "-z",
                        "--others",
                        "--exclude-standard",
                        f"--exclude-from={excludes}",
                    )
                ),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=said,
                cwd=f"/proc/self/fd/{handle}",
                pass_fds=fds,
            )
        except OSError as error:
            raise DirectoryError(f"git ls-files did not run ({type(error).__name__})") from None
        timer = threading.Timer(_SECONDS, process.kill)
        timer.start()
        stopped = True
        try:
            assert process.stdout is not None  # noqa: S101 - asked for above
            names = _counted(handle, process.stdout)
            stopped = False
        finally:
            timer.cancel()
            if stopped:
                process.kill()
            if process.stdout is not None:
                process.stdout.close()
            process.wait()
        if process.returncode != 0:
            raise DirectoryError(f"git ls-files failed with status {process.returncode}")
        said.seek(0)
        if said.read(1):
            raise DirectoryError(
                "git did not list the directory as it is: a directory below it cannot be read, "
                "or an ignore file cannot be followed, and the snapshot would leave out what "
                "the person did not"
            )
    return sorted(names)


_File = tuple[bytes, bytes]  # (mode, content)


_Identities = frozenset[tuple[int, int]]


def _read(root: int, name: bytes, guarded: _Identities, left: int) -> _File | None:
    """One listed name as it is now: its mode and content, read through no link and no
    nested repository, one made since git listed it too (a store of snapshots is one).
    ``None`` for what is no file or link (any more). Raises ``DirectoryError`` for one
    that cannot be read, for a file of ``guarded`` (by device and inode, whatever its
    name), or for more than ``left`` bytes."""
    parts = name.split(b"/")
    if not all(parts):
        raise DirectoryError("git listed a name of the directory that is no file's")
    opened: list[int] = []
    try:
        place = root
        for part in parts[:-1]:
            place = os.open(
                part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=place
            )
            opened.append(place)
            try:
                if is_repository(place):
                    return None
            except ValueError:
                raise DirectoryError("a directory below it cannot be read") from None
        last = parts[-1]
        status = os.stat(last, dir_fd=place, follow_symlinks=False)
        if stat.S_ISLNK(status.st_mode):
            return b"120000", os.readlink(last, dir_fd=place)
        if not stat.S_ISREG(status.st_mode):
            return None
        handle = os.open(
            last,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC,
            dir_fd=place,
        )
        opened.append(handle)
        now = os.fstat(handle)
        if not stat.S_ISREG(now.st_mode) or (now.st_dev, now.st_ino) != (
            status.st_dev,
            status.st_ino,
        ):
            return None
        if (now.st_dev, now.st_ino) in guarded:
            raise DirectoryError(
                "the directory holds a file the router reads a credential from, by another name"
            )
        chunks, size = [], 0
        while chunk := os.read(handle, 1 << 20):
            size += len(chunk)
            if size > left:
                raise _too_large()
            chunks.append(chunk)
        mode = b"100755" if now.st_mode & stat.S_IXUSR else b"100644"
        return mode, b"".join(chunks)
    except (FileNotFoundError, NotADirectoryError):
        return None  # gone, or no longer a directory, since it was listed
    except OSError as error:
        if error.errno == errno.ELOOP:
            return None  # a link now, where a directory or file was listed
        raise DirectoryError("a file of the directory cannot be read") from None
    finally:
        for descriptor in reversed(opened):
            close(descriptor)


def _quoted(name: bytes) -> bytes:
    """A path as fast-import takes it in every case: C-style quoted."""
    escaped = name.replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n")
    return b'"' + escaped + b'"'


def _imported(
    root: int,
    names: list[bytes],
    git_dir: str,
    fds: tuple[int, ...],
    guarded: _Identities,
) -> str:
    """Read every listed name within the bounds and commit what was read. The commit's ID."""
    stream = [b"feature done\n"]
    branch = f"{_REFS}import-{os.getpid()}-{os.urandom(8).hex()}"
    stream.append(f"commit {branch}\n".encode())
    stream.append(b"author " + _SIGNATURE + b"\n")
    stream.append(b"committer " + _SIGNATURE + b"\n")
    stream.append(b"data %d\n" % len(_MESSAGE) + _MESSAGE)
    used = 0
    for name in names:
        read = _read(root, name, guarded, MAX_BYTES - used)
        if read is None:
            continue
        mode, content = read
        used += len(content) if mode != b"120000" else 0
        stream.append(b"M " + mode + b" inline " + _quoted(name) + b"\n")
        stream.append(b"data %d\n" % len(content) + content + b"\n")
    stream.append(b"done\n")
    _git_input(("fast-import", "--quiet", "--date-format=raw"), git_dir, fds, b"".join(stream))
    try:
        return _revision(_git(("rev-parse", "--verify", branch), git_dir=git_dir, pass_fds=fds))
    finally:
        _git(("update-ref", "-d", branch), git_dir=git_dir, pass_fds=fds)


def _git_input(arguments: Sequence[str], git_dir: str, fds: tuple[int, ...], given: bytes) -> None:
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, an argument vector
            _command(arguments),
            env=_environment(git_dir),
            input=given,
            capture_output=True,
            timeout=_SECONDS,
            check=False,
            cwd="/",
            pass_fds=fds,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise DirectoryError(f"git {arguments[0]} did not run ({type(error).__name__})") from None
    if done.returncode != 0:
        raise DirectoryError(f"git {arguments[0]} failed with status {done.returncode}")


def pin(
    path: str,
    store: GitDirectory,
    guarded: _Identities = frozenset(),
    *,
    private_groups: bool = False,
) -> str:
    """Commit what the router reads of a directory to the store. The commit's ID.

    ``path`` is a real, canonical path that ``open_outside_repositories`` takes: in
    no repository, reached through no link. Every name is read below the
    directory as it was opened, never through a link, and no nested repository
    is read, the store neither, wherever it lies. ``guarded`` are the files
    (device and inode) no snapshot holds. The store is the directory it was
    found as (``_opened``). The commit is not kept until ``keep``.
    ``private_groups`` is the operator's word that a group of the router's
    user's own is that user on the way (``LocalBindings.private_groups``).
    Raises ``DirectoryError``.
    """
    with _opened(store) as (git_dir, kept):
        try:
            handle = open_outside_repositories(path, private_groups=private_groups)
        except ValueError as why:
            raise DirectoryError(f"the directory is not one a run starts from: {why}") from None
        index = f"index.{os.getpid()}.{os.urandom(8).hex()}"
        fds = (kept, handle)
        try:
            if not os.path.isdir(f"/proc/self/fd/{handle}"):
                raise DirectoryError("the directory cannot be read without /proc")
            nested = _measured(handle)
            names = _listed(handle, git_dir, f"{git_dir}/{index}", fds, nested)
            return _imported(handle, names, git_dir, fds, guarded)
        finally:
            close(handle)
            for name in (index, f"{index}.exclude"):
                with contextlib.suppress(OSError):
                    os.unlink(name, dir_fd=kept)


def keep(store: GitDirectory, revision: str) -> None:
    """Keep a snapshot commit by a ref of its own name: a run was accepted on it.

    In the very store the run was pinned in and is recorded with (``_opened``):
    one put under its name since, a copy too, is refused, and the run is not
    made. Git refuses a ref to a commit the store does not hold.
    """
    with _opened(store) as (git_dir, kept):
        _git(("update-ref", f"{_REFS}{revision}", revision), git_dir=git_dir, pass_fds=(kept,))


def holds(store: GitDirectory, revision: str) -> bool:
    """Whether the store, the directory it was found as, keeps a snapshot commit by its
    own ref."""
    try:
        with _opened(store) as (git_dir, kept):
            found = _git(
                ("rev-parse", "--verify", "--quiet", f"{_REFS}{revision}^{{commit}}"),
                git_dir=git_dir,
                pass_fds=(kept,),
            )
    except DirectoryError:
        return False
    try:
        return _revision(found) == revision
    except DirectoryError:
        return False


@contextlib.contextmanager
def scratch_store() -> Iterator[GitDirectory]:
    """A store of its own, removed afterwards: for showing what a run would be pinned to
    without writing the state directory. ``pin`` reads no store, this one nor another's,
    wherever it lies: a store is a nested repository (``_repository``)."""
    try:
        made = tempfile.mkdtemp(prefix="agent-router-directory-")
    except OSError:
        raise DirectoryError("no place for a store of directory snapshots") from None
    try:
        _git(("init", "-q", "--bare", made), git_dir=made)
        found = git_directory(os.path.realpath(made))
        if found is None:
            raise DirectoryError("the store of directory snapshots cannot be opened")
        yield found
    finally:
        shutil.rmtree(made, ignore_errors=True)
