"""Where each dispatch of a run works, and how the writers' work becomes one patch.

While a run is carried out, git is run on a repository of the run's own, in
the run's directory of the router's state (``git``): a bare repository of the
same object format, which reads the person's objects through git's alternates
and has a configuration only the router wrote. Nothing of the person's
repository configuration (filters, hooks, fsmonitor, includes) is read by a
command that touches a file of the work, and nothing is written to the
person's repository until the hand-over (``publish``).

A writer gets a plain directory with the files of the revision its work starts
from, written by the router from git's objects: the committed bytes, without
any filter, attribute or line-ending conversion of the person's. A reader (an
investigator, a reviewer) gets the same of one revision, read-only, made once
per revision (``snapshot``). Neither has a ``.git``: what a model sees is the
files, and the router does not ask git about a directory a model wrote.

When a writer has ended, the router takes its work, not its word
(``collect``): every file of its directory is read without following links
and compared with the start; the files the repository's own ``.gitignore``
files ignore are reported and not kept. A path outside the node's write scope,
a path into ``.git``, a nested repository, a link whose resolution in the
resulting tree leaves the repository or enters ``.git``, a file that is not a
regular file or a link, or more than a patch may hold fail the dispatch, and
nothing of it is kept. What passes becomes a commit on the start revision, made
by the router from the objects it wrote itself, under
``refs/autoroute/<run>/<dispatch>`` of the run's repository.

The writers' commits are put together on the run branch ``autoroute/<run>`` of
the run's repository (``integrate``): a fast-forward, or the writer's paths put
on the newer head through an index of the router's when the two changed
different paths. A clash is not resolved here: the dispatch fails, to be done
again from the newer head. The person sees the run branch only when it is
published at the hand-over, once, with the objects it needs; no branch the
person can check out is moved while the run goes on.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import secrets
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..config.repository import GitDirectory, git_path, open_git_directory
from ..contracts.base import glob_matches
from ..contracts.result import run_branch
from .delivery import MergeFailed, Side

#: What a writer's work may hold, at most.
MAX_PATHS = 2000
MAX_PATCH_BYTES = 8 * 1024 * 1024
#: How many links a link's resolution may pass through.
MAX_HOPS = 40
#: Git's modes.
_LINK = "120000"
_GITLINK = "160000"
_FILE = "100644"
_EXECUTABLE = "100755"

#: Settings for every command. The run's repository has nothing else; the person's
#: repository is only asked about objects and refs, and these keep even that quiet.
_SETTINGS = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.untrackedCache=false",
    "core.autocrlf=false",
    "core.symlinks=true",
    "core.quotePath=false",
    "core.excludesFile=/dev/null",
    "core.attributesFile=/dev/null",
    "commit.gpgSign=false",
    "tag.gpgSign=false",
    "gc.auto=0",
    "maintenance.auto=false",
    "user.name=agent-router",
    "user.email=agent-router@localhost",
)


class WorkspaceError(Exception):
    """git or the file system did not do what a workspace needs. Says nothing of content."""


@dataclass(frozen=True)
class Refused:
    """A writer's work that is not kept, and why."""

    reason: str


@dataclass(frozen=True)
class Change:
    """A writer's work, checked and committed on the revision it started from."""

    agent_run_id: str
    start: str
    commit: str
    #: The repository paths it changes, sorted.
    paths: tuple[str, ...]
    #: Files the writer left that the repository ignores: not part of the work.
    ignored: tuple[str, ...] = ()

    @property
    def empty(self) -> bool:
        return self.commit == self.start


@dataclass(frozen=True)
class Conflict:
    """Work that changed what the run branch changed since the work started."""

    agent_run_id: str
    paths: tuple[str, ...]


@dataclass(frozen=True)
class Lease:
    """A writer's directory and the revision it was made from."""

    agent_run_id: str
    path: Path
    start: str


@dataclass(frozen=True)
class _Entry:
    mode: str
    oid: str


def _environment() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": "/nonexistent",
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "agent-router",
        "GIT_AUTHOR_EMAIL": "agent-router@localhost",
        "GIT_COMMITTER_NAME": "agent-router",
        "GIT_COMMITTER_EMAIL": "agent-router@localhost",
    }


#: The attributes that change a file's bytes on checkout (``crlf`` is ``text``'s old name).
_CONVERTING = ("filter", "working-tree-encoding", "ident", "text", "eol", "crlf")


#: ``text`` and its old name ``crlf`` as git reads them (``git_path_check_crlf``).
_CRLF_ACTIONS = {"set": "text", "unset": "binary", "input": "text-input", "auto": "auto"}


def _conversions(
    said: bytes, *, autocrlf: str, eol: str, unspecified: bool = True
) -> dict[str, list[str]]:
    """What ``git check-attr -z`` output says each path is converted by on checkout, with
    the person's ``core.autocrlf`` (``true``, ``false`` or ``input``) and ``core.eol``.
    ``unspecified``: whether a path none of ``text``, ``crlf`` and ``eol`` is given for
    is decided by ``core.autocrlf`` here, or left to another reading.

    Line endings follow git's own decision (``convert_attrs``, then ``output_eol``): a
    path is converted when its checkout writes CRLF. A file git would take for binary by
    its content under ``auto`` counts too: it is returned with the patch, never written
    wrong.
    """
    fields = said.decode(errors="surrogateescape").split("\0")
    values: dict[str, dict[str, str]] = {}
    for at in range(0, len(fields) - 2, 3):
        path, attribute, value = fields[at : at + 3]
        values.setdefault(path, {})[attribute] = value
    # ``text_eol_is_crlf``: what a file marked text gets with no ``eol`` of its own.
    text_crlf = autocrlf == "true" or (autocrlf != "input" and eol == "crlf")
    found: dict[str, list[str]] = {}
    for path, given in values.items():
        why = [
            name if given[name] == "set" else f"{name}={given[name]}"
            for name in ("filter", "working-tree-encoding", "ident")
            if given.get(name, "unspecified") not in ("unspecified", "unset")
        ]
        action = _CRLF_ACTIONS.get(given.get("text", "")) or _CRLF_ACTIONS.get(
            given.get("crlf", "")
        )
        said_eol = given.get("eol")
        if action != "binary":
            if action == "auto" and said_eol in ("lf", "crlf"):
                action = f"auto-{'input' if said_eol == 'lf' else 'crlf'}"
            elif said_eol == "lf":
                action = "text-input"
            elif said_eol == "crlf":
                action = "text-crlf"
        if action == "text":
            action = "text-crlf" if text_crlf else "text-input"
        if action is None:
            if not unspecified:
                action = "binary"
            else:
                action = {"true": "auto-crlf", "input": "auto-input"}.get(autocrlf, "binary")
        if action in ("text-crlf", "auto-crlf") or (action == "auto" and text_crlf):
            if said_eol == "crlf":
                why.append("eol=crlf")
            elif autocrlf == "true":
                why.append("core.autocrlf=true")
            else:
                why.append("core.eol=crlf")
        if why:
            found[path] = why
    return found


def git(
    arguments: Sequence[str],
    *,
    git_dir: Path,
    work_tree: Path | None = None,
    index: Path | None = None,
    stdin: bytes | None = None,
    timeout: float = 120.0,
    pass_fds: tuple[int, ...] = (),
) -> bytes:
    """Run git on one repository with nothing inherited that could redirect it.

    ``pass_fds``: descriptors git is given, as ``/proc/self/fd/<n>`` in ``git_dir``.
    """
    environment = _environment()
    environment["GIT_DIR"] = os.fspath(git_dir)
    if work_tree is not None:
        environment["GIT_WORK_TREE"] = os.fspath(work_tree)
    if index is not None:
        environment["GIT_INDEX_FILE"] = os.fspath(index)
    command = ["git", "--no-replace-objects"]
    for setting in _SETTINGS:
        command += ["-c", setting]
    command += list(arguments)
    try:
        done = subprocess.run(  # noqa: S603 - fixed program, an argument vector
            command,
            env=environment,
            input=stdin,
            capture_output=True,
            timeout=timeout,
            check=False,
            cwd=os.fspath(work_tree) if work_tree is not None else "/",
            pass_fds=pass_fds,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git {arguments[0]} did not run ({type(error).__name__})") from None
    if done.returncode != 0:
        raise WorkspaceError(f"git {arguments[0]} failed with status {done.returncode}")
    return done.stdout


def common_dir(root: Path) -> Path:
    """The git directory of a repository's main worktree, as git resolves it, links resolved."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed program
            [
                "git",
                "-C",
                os.fspath(root),
                "-c",
                "core.fsmonitor=false",
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            ],
            env=_environment(),
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise WorkspaceError(f"git rev-parse did not run ({type(error).__name__})") from None
    if done.returncode != 0:
        raise WorkspaceError("the workspace is not a git repository")
    # Read as the resolver reads it (``git_path``): both name one directory for one answer.
    found = git_path(done.stdout)
    if found is None:
        raise WorkspaceError("where the workspace's repository keeps its commits cannot be told")
    return Path(found)


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


def _bytes(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _bad_path(path: str) -> str | None:
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts or "." in path.split("/"):
        return "a path that leaves the repository"
    if any(part.lower() == ".git" for part in parts):
        return "a path into git's own files"
    return None


def _escapes(tree: dict[str, _Entry], targets: dict[str, str], link: str) -> bool:
    """Whether a link of a tree, resolved in that tree, leaves it or enters ``.git``.

    The resolution follows every link it meets on the way, as the kernel would
    in a checkout of the tree; a component the tree does not have is taken as
    a directory that may be made later, so what follows it stays a path of the
    tree. Too many links, an absolute target or an empty one is an escape.
    """
    parts = list(PurePosixPath(link).parts[:-1])
    pending = targets[link].split("/")
    if not targets[link] or targets[link].startswith("/"):
        return True
    hops = 0
    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return True
            parts.pop()
            continue
        if part.lower() == ".git":
            return True
        here = "/".join([*parts, part])
        entry = tree.get(here)
        if entry is not None and entry.mode == _LINK:
            hops += 1
            target = targets[here]
            if hops > MAX_HOPS or not target or target.startswith("/"):
                return True
            pending = target.split("/") + pending
            continue
        parts.append(part)
    return False


def _ref(git: Callable[..., bytes], ref: str) -> bytes | None:
    """The object a ref names, ``None`` when there is no such ref; a failed lookup raises."""
    found = git("for-each-ref", "--format=%(objectname)", ref).strip()
    return found or None


def _blob_id(data: bytes, length: int) -> str:
    digest = hashlib.sha1 if length == 40 else hashlib.sha256  # noqa: S324 - git's object names
    return digest(b"blob %d\0" % len(data) + data).hexdigest()


class Workspaces:
    """The workspaces of one run: its repository, the writers' directories, snapshots."""

    def __init__(
        self, root: Path, directory: Path, run_id: str, base: str, person: Path | None = None
    ) -> None:
        """``root`` is the person's repository, ``directory`` the run's own in the state.

        ``person`` is where the pinned commit is kept when that is not the
        checkout's repository: for a directory in no repository, the router's
        store of its snapshots (ADR 0024).
        """
        self.root = root
        self.directory = directory
        self.run_id = run_id
        self.person = common_dir(root) if person is None else person
        self.git_dir = directory / "git"
        self.branch = run_branch(run_id)
        self.base = self._revision(base)
        self._publishing = threading.Lock()

    # --- names ---------------------------------------------------------------------------------

    def _revision(self, text: bytes | str) -> str:
        value = _text(text).strip() if isinstance(text, bytes) else text.strip()
        if len(value) not in (40, 64) or any(c not in "0123456789abcdef" for c in value):
            raise WorkspaceError("git did not name a revision")
        if hasattr(self, "base") and len(value) != len(self.base):
            raise WorkspaceError("a revision of another object format")
        return value

    @property
    def _zero(self) -> str:
        return "0" * len(self.base)

    def ref(self, agent_run_id: str) -> str:
        return f"refs/autoroute/{self.run_id}/{agent_run_id}"

    # --- the person's repository: objects and refs only ----------------------------------------

    def _person(self, *arguments: str, **options: object) -> bytes:
        return git(arguments, git_dir=self.person, **options)  # type: ignore[arg-type]

    def published(self, head: str) -> bool:
        """Whether the person's repository has the run branch at ``head``.

        ``WorkspaceError`` when that cannot be found out.
        """
        there = _ref(self._person, f"refs/heads/{self.branch}")
        return there is not None and self._revision(there) == self._revision(head)

    def has(self, revision: str) -> bool:
        """Whether the person's repository has a commit."""
        try:
            self._person("cat-file", "-e", f"{self._revision(revision)}^{{commit}}")
        except WorkspaceError:
            return False
        return True

    def contains_base(self) -> bool:
        """Whether the person's ``HEAD`` still has the pinned base in its history."""
        try:
            head = self._revision(self._person("rev-parse", "--verify", "HEAD^{commit}"))
            self._person("merge-base", "--is-ancestor", self.base, head)
        except WorkspaceError:
            return False
        return True

    # --- the run's repository -----------------------------------------------------------------

    def _git(self, *arguments: str, **options: object) -> bytes:
        return git(arguments, git_dir=self.git_dir, **options)  # type: ignore[arg-type]

    def open(self) -> None:
        """Make the run's repository, once: of the person's object format, reading their objects."""
        if (self.git_dir / "HEAD").exists():
            return
        found = _text(self._person("rev-parse", "--show-object-format")).strip()
        if found not in ("sha1", "sha256"):
            raise WorkspaceError("the repository has an object format the router does not know")
        partial = self.directory / f".git.{secrets.token_hex(4)}"
        try:
            done = subprocess.run(  # noqa: S603 - fixed program
                [
                    "git",
                    "init",
                    "--quiet",
                    "--bare",
                    "--template=",
                    f"--object-format={found}",
                    os.fspath(partial),
                ],
                env=_environment(),
                capture_output=True,
                timeout=60,
                check=False,
                cwd="/",
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise WorkspaceError(f"git init did not run ({type(error).__name__})") from None
        if done.returncode != 0:
            raise WorkspaceError(f"git init failed with status {done.returncode}")
        (partial / "objects" / "info").mkdir(parents=True, exist_ok=True)
        (partial / "objects" / "info" / "alternates").write_text(
            os.fspath(self.person / "objects") + "\n", encoding="utf-8"
        )
        try:
            os.rename(partial, self.git_dir)
        except OSError:
            _remove(partial)
            if not (self.git_dir / "HEAD").exists():
                raise WorkspaceError("the run's repository could not be made") from None

    def head(self) -> str:
        """The run branch's head: the pinned base until a writer's work was put on it.

        A branch that is not there is the base; a lookup that fails raises
        ``WorkspaceError``: work on the branch is never taken for none.
        """
        found = _ref(self._git, f"refs/heads/{self.branch}")
        return self.base if found is None else self._revision(found)

    def _tree(self, revision: str) -> dict[str, _Entry]:
        """Every entry of a revision's tree, files, links and nested repositories, by path."""
        raw = self._git("ls-tree", "-r", "-z", "--full-tree", self._revision(revision), timeout=300)
        tree: dict[str, _Entry] = {}
        for item in raw.split(b"\0"):
            if not item:
                continue
            meta, _, path = item.partition(b"\t")
            mode, _kind, oid = _text(meta).split()
            name = _text(path)
            bad = _bad_path(name)
            if bad is not None:
                raise WorkspaceError(f"the revision holds {bad}")
            tree[name] = _Entry(mode, oid)
        return tree

    def _objects(self, oids: Iterable[str]) -> Iterator[tuple[str, bytes]]:
        """The content of blobs, as git keeps them, in the order asked."""
        wanted = list(oids)
        if not wanted:
            return
        process = subprocess.Popen(  # noqa: S603 - fixed program
            ["git", "--no-replace-objects", "cat-file", "--batch"],
            env={**_environment(), "GIT_DIR": os.fspath(self.git_dir)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
        )
        assert process.stdin is not None and process.stdout is not None

        def feed() -> None:
            assert process.stdin is not None
            with contextlib.suppress(BrokenPipeError):
                process.stdin.write(b"".join(_bytes(oid) + b"\n" for oid in wanted))
            with contextlib.suppress(BrokenPipeError):
                process.stdin.close()

        feeder = threading.Thread(target=feed, daemon=True)
        feeder.start()
        try:
            for oid in wanted:
                header = process.stdout.readline().split()
                if len(header) != 3 or _text(header[0]) != oid or header[1] != b"blob":
                    raise WorkspaceError("git did not give an object it has")
                size = int(header[2])
                data = process.stdout.read(size)
                process.stdout.read(1)
                if len(data) != size:
                    raise WorkspaceError("git gave less of an object than it said")
                yield oid, data
        finally:
            process.stdout.close()
            process.kill()
            process.wait()
            feeder.join(timeout=5)

    def _write(self, revision: str, destination: Path, *, writable: bool) -> dict[str, _Entry]:
        """The files of a revision in a directory that did not exist: links as links, no filter."""
        tree = self._tree(revision)
        destination.mkdir(mode=0o700)
        blobs = {path: entry for path, entry in tree.items() if entry.mode != _GITLINK}
        for path, entry in tree.items():
            if entry.mode == _GITLINK:
                # A nested repository is not the run's to show: an empty directory.
                (destination / path).mkdir(parents=True, exist_ok=True)
        by_oid: dict[str, list[str]] = {}
        for path, entry in blobs.items():
            by_oid.setdefault(entry.oid, []).append(path)
        for oid, data in self._objects(by_oid):
            for path in by_oid[oid]:
                entry = blobs[path]
                target = destination / path
                parent = target.parent
                parent.mkdir(parents=True, exist_ok=True)
                if parent.is_symlink() or not parent.is_dir():
                    raise WorkspaceError("the revision's tree does not fit in a directory")
                if entry.mode == _LINK:
                    os.symlink(_text(data), target)
                    continue
                if entry.mode not in (_FILE, _EXECUTABLE):
                    raise WorkspaceError("the revision holds an entry the router does not know")
                mode = 0o755 if entry.mode == _EXECUTABLE else 0o644
                handle = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
                with os.fdopen(handle, "wb") as written:
                    written.write(data)
        if not writable:
            _read_only(destination)
        return tree

    # --- a writer's directory ------------------------------------------------------------------

    def worktree(self, agent_run_id: str, start: str) -> Lease:
        """A new directory for one dispatch, with the files of ``start``."""
        start = self._revision(start)
        path = self.directory / "work" / agent_run_id
        if path.exists() or path.is_symlink():
            raise WorkspaceError("the dispatch has had a directory before")
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self._write(start, path, writable=True)
        except BaseException:
            _remove(path)
            raise
        return Lease(agent_run_id, path, start)

    def _listed(self, lease: Lease, *options: str) -> list[str]:
        """Paths of a writer's directory as git lists them, against an index of the start."""
        index = self.directory / f".index.{secrets.token_hex(4)}"
        try:
            self._git("read-tree", lease.start, index=index)
            raw = self._git(
                "ls-files", "-z", "--others", "--exclude-standard", *options,
                work_tree=lease.path, index=index, timeout=300,
            )  # fmt: skip
        finally:
            index.unlink(missing_ok=True)
        return [_text(item) for item in raw.split(b"\0") if item]

    def collect(self, lease: Lease, scope: Sequence[str]) -> Change | Refused:
        """The work a writer left in its directory: checked, committed and kept, or refused."""
        try:
            start = self._tree(lease.start)
            untracked = self._listed(lease)
            ignored = tuple(self._listed(lease, "--ignored", "--directory"))
        except WorkspaceError as error:
            return Refused(f"its directory could not be read ({error})")
        length = len(lease.start)
        found: dict[str, _Found | None] = {}
        try:
            for path, entry in start.items():
                if entry.mode == _GITLINK:
                    # Written as an empty directory: anything else there is a change to a
                    # nested repository, which a run does not make.
                    if not _empty_directory(lease.path, path):
                        return Refused(f"a change to a nested repository: {path[:200]}")
                    continue
                found[path] = _look(lease.path, path, length)
            for path in untracked:
                if path.endswith("/"):
                    return Refused(f"a repository inside the repository: {path[:200]}")
                bad = _bad_path(path)
                if bad is not None:
                    return Refused(f"{bad}: {path[:200]}")
                if path not in found:
                    found[path] = _look(lease.path, path, length)
        except OSError as error:
            return Refused(f"its directory could not be read ({error.strerror})")
        changed: dict[str, _Found | None] = {}
        for path, now in found.items():
            before = start.get(path)
            if now is None or now.mode == _DIRECTORY:
                # Gone, or a directory now: what is in it is listed on its own.
                if before is not None:
                    changed[path] = None
                continue
            if now.mode == _OTHER:
                return Refused(f"a path that is not a file: {path[:200]}")
            if before is None or before.mode != now.mode or before.oid != now.oid:
                changed[path] = now
        if len(changed) > MAX_PATHS:
            return Refused(f"it changed more than {MAX_PATHS} paths")
        size = 0
        for path, now in sorted(changed.items()):
            bad = _bad_path(path)
            if bad is not None:
                return Refused(f"{bad}: {path[:200]}")
            if not any(glob_matches(pattern, path) for pattern in scope):
                return Refused(f"a change outside its write scope: {path[:200]}")
            if now is not None:
                size += now.size
                if size > MAX_PATCH_BYTES:
                    return Refused(f"more than {MAX_PATCH_BYTES} bytes of changed files")
        paths = tuple(sorted(changed))
        if not changed:
            return Change(lease.agent_run_id, lease.start, lease.start, (), ignored)
        # Only now are bytes held: of the changed paths, within the size the change may have.
        changes: dict[str, tuple[str, bytes] | None] = {}
        try:
            for path, now in sorted(changed.items()):
                changes[path] = None if now is None else (now.mode, _content(lease.path, path, now))
        except (OSError, WorkspaceError) as error:
            return Refused(f"its directory could not be read ({error})")
        try:
            tree = self._commit_tree(start, changes, lease.start)
        except _Escape as escape:
            return Refused(f"a link that leads out of the repository: {escape.path[:200]}")
        except WorkspaceError as error:
            return Refused(f"its work could not be kept ({error})")
        commit = self._revision(
            self._git(
                "commit-tree",
                tree,
                "-p",
                lease.start,
                "-m",
                f"agent-router: work of {lease.agent_run_id} in {self.run_id}",
            )
        )
        self._git("update-ref", self.ref(lease.agent_run_id), commit, self._zero)
        return Change(lease.agent_run_id, lease.start, commit, paths, ignored)

    def _commit_tree(
        self,
        start: dict[str, _Entry],
        changes: dict[str, tuple[str, bytes] | None],
        revision: str,
    ) -> str:
        """The tree of the start with the changes: objects written, links checked in it."""
        written: dict[str, _Entry] = {}
        for path, now in sorted(changes.items()):
            if now is None:
                continue
            mode, data = now
            oid = self._revision(
                self._git("hash-object", "-w", "--no-filters", "--stdin", stdin=data)
            )
            written[path] = _Entry(mode, oid)
        result = {path: entry for path, entry in start.items() if path not in changes}
        result.update(written)
        # A path and a path below it cannot both be: the file or the directory wins as written.
        for path in list(result):
            parent = PurePosixPath(path).parent
            while str(parent) != ".":
                if str(parent) in result:
                    raise WorkspaceError("a file and a directory of the same name")
                parent = parent.parent
        self._check_links(start, result, written)
        index = self.directory / f".index.{secrets.token_hex(4)}"
        try:
            self._git("read-tree", revision, index=index)
            lines = [f"0 {self._zero}\t{path}" for path in sorted(changes) if changes[path] is None]
            lines += [
                f"{entry.mode} {entry.oid}\t{path}" for path, entry in sorted(written.items())
            ]
            self._git(
                "update-index", "--add", "--remove", "--replace", "-z", "--index-info",
                index=index, stdin=b"".join(_bytes(line) + b"\0" for line in lines),
            )  # fmt: skip
            return self._revision(self._git("write-tree", index=index))
        finally:
            index.unlink(missing_ok=True)

    def _check_links(
        self, start: dict[str, _Entry], result: dict[str, _Entry], written: dict[str, _Entry]
    ) -> None:
        """Every link of the result that leaves the tree, unless the start had it so already."""
        links = {path for path, entry in result.items() if entry.mode == _LINK}
        if not links:
            return
        before = {path for path, entry in start.items() if entry.mode == _LINK}
        oids = {result[path].oid for path in links} | {start[path].oid for path in before}
        content = dict(self._objects(sorted(oids)))
        targets = {path: _text(content[result[path].oid]) for path in links}
        old = {path: _text(content[start[path].oid]) for path in before}
        for path in sorted(links):
            if not _escapes(result, targets, path):
                continue
            unchanged = path not in written and path in before
            if unchanged and _escapes(start, old, path):
                # The person's own link, as it was: not the run's to judge.
                continue
            raise _Escape(path)

    def release(self, lease: Lease) -> None:
        """Remove a writer's directory. Its work, if it was kept, stays under its ref."""
        _remove(lease.path)

    # --- putting the work together -----------------------------------------------------------

    def integrate(self, change: Change, message: str) -> str | Conflict:
        """Put a writer's checked work on the run branch. Returns the new head, or the conflict."""
        tip = self.head()
        if change.empty:
            return tip
        if change.start == tip:
            new = change.commit
        else:
            ours = self.changed(change.start, tip)
            clashes = tuple(
                path
                for path in change.paths
                if any(
                    path == other or path.startswith(other + "/") or other.startswith(path + "/")
                    for other in ours
                )
            )
            if clashes:
                return Conflict(change.agent_run_id, clashes)
            theirs = self._tree(change.commit)
            index = self.directory / f".index.{secrets.token_hex(4)}"
            try:
                self._git("read-tree", tip, index=index)
                lines = [
                    f"0 {self._zero}\t{path}" if path not in theirs
                    else f"{theirs[path].mode} {theirs[path].oid}\t{path}"
                    for path in change.paths
                ]  # fmt: skip
                self._git(
                    "update-index", "--add", "--remove", "--replace", "-z", "--index-info",
                    index=index, stdin=b"".join(_bytes(line) + b"\0" for line in lines),
                )  # fmt: skip
                tree = self._revision(self._git("write-tree", index=index))
            finally:
                index.unlink(missing_ok=True)
            # Each writer's links were checked in its own tree; the tree put together is
            # another, and its links are checked in it before the branch moves.
            written = {path: theirs[path] for path in change.paths if path in theirs}
            try:
                self._check_links(self._tree(tip), self._tree(tree), written)
            except _Escape as escape:
                return Conflict(change.agent_run_id, (escape.path,))
            new = self._revision(self._git("commit-tree", tree, "-p", tip, "-m", message))
        old = tip if self._exists(f"refs/heads/{self.branch}") else self._zero
        self._git("update-ref", f"refs/heads/{self.branch}", new, old)
        return new

    def _exists(self, ref: str) -> bool:
        try:
            self._git("rev-parse", "--verify", "--quiet", ref)
        except WorkspaceError:
            return False
        return True

    def same_tree(self, one: str, other: str) -> bool:
        """Whether two revisions hold the same files: a change and its undoing are none."""
        trees = [
            self._revision(self._git("rev-parse", f"{self._revision(revision)}^{{tree}}"))
            for revision in (one, other)
        ]
        return trees[0] == trees[1]

    def diff(self, base: str, head: str) -> bytes:
        """The patch from one revision to another, as git writes it, with binary content."""
        return self._git(
            "diff",
            "--binary",
            "--full-index",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "--no-color",
            self._revision(base),
            self._revision(head),
        )

    def changed(self, base: str, head: str) -> tuple[str, ...]:
        raw = self._git(
            "diff-tree", "-r", "-z", "--no-renames", "--name-only",
            self._revision(base), self._revision(head),
        )  # fmt: skip
        return tuple(_text(item) for item in raw.split(b"\0") if item)

    # --- what the delivery is given ------------------------------------------------------------

    def versions(
        self, base: str, head: str, paths: Sequence[str]
    ) -> dict[str, tuple[Side | None, Side | None]]:
        """For each path, its version at ``base`` and at ``head`` (``None``: no file there).

        A nested repository is not a file to deliver: ``WorkspaceError``.
        """
        trees = (self._tree(base), self._tree(head))
        wanted = {tree[path].oid for path in paths for tree in trees if path in tree}
        content = dict(self._objects(sorted(wanted)))
        found: dict[str, tuple[Side | None, Side | None]] = {}
        for path in paths:
            pair = []
            for tree in trees:
                entry = tree.get(path)
                if entry is not None and entry.mode not in (_FILE, _EXECUTABLE, _LINK):
                    raise WorkspaceError(f"{path[:200]} is not a file of the revision")
                pair.append(None if entry is None else Side(entry.mode, content[entry.oid]))
            found[path] = (pair[0], pair[1])
        return found

    def merge(self, base: bytes, ours: bytes, theirs: bytes) -> bytes | None:
        """Three versions of a file's text merged, or ``None`` when they clash or are not text.

        ``git merge-file`` on copies in the run's directory, with no attribute, driver or
        configuration of the person's, and no repository around it: git does not look above
        the copies' directory (``GIT_CEILING_DIRECTORIES``), so a repository the state
        directory is in lends it no setting. A git that does not run, or fails, raises
        ``MergeFailed``: that is not a clash.
        """
        if any(b"\0" in data[:8000] for data in (base, ours, theirs)):
            # Binary by git's own test: it does not merge such content, and says so as an error.
            return None
        place = self.directory / f".merge.{secrets.token_hex(4)}"
        place.mkdir(mode=0o700)
        try:
            names = []
            for name, data in (("ours", ours), ("base", base), ("theirs", theirs)):
                (place / name).write_bytes(data)
                names.append(os.fspath(place / name))
            command = ["git", "--no-replace-objects"]
            for setting in _SETTINGS:
                command += ["-c", setting]
            try:
                done = subprocess.run(  # noqa: S603 - fixed program, an argument vector
                    [*command, "-c", "merge.conflictStyle=merge", "merge-file", "-p", *names],
                    env={**_environment(), "GIT_CEILING_DIRECTORIES": os.fspath(place.parent)},
                    capture_output=True,
                    timeout=120,
                    check=False,
                    cwd=os.fspath(place),
                )
            except (OSError, subprocess.TimeoutExpired) as failed:
                raise MergeFailed(f"git merge-file did not run ({failed})") from None
        finally:
            shutil.rmtree(place, ignore_errors=True)
        if done.returncode == 0:
            return done.stdout
        # The number of conflicts, at most 127; anything else is git's own failure.
        if 0 < done.returncode < 128:
            return None
        said = done.stderr.decode(errors="replace").strip()[:200]
        raise MergeFailed(f"git merge-file failed with status {done.returncode}: {said}")

    def converted(self, head: str, paths: Sequence[str]) -> dict[str, str]:
        """The paths a checkout of the person's converts, and how: a ``filter`` (Git LFS
        among them), a ``working-tree-encoding``, ``ident``, or line endings made CRLF.

        The router writes the committed bytes, unconverted, so such a file is returned with
        the patch instead (ADR 0023). The attributes are read twice, and a path either
        reading converts is converted: as ``head``'s own ``.gitattributes`` files give them
        (in the run's repository, with a temporary index), and as the checkout gives them
        now (its ``.gitattributes`` files as they are in the working tree, its
        ``info/attributes`` and the person's global and system attributes, read through the
        checkout's own git directory: a linked worktree's settings are its own). Line
        endings follow the person's ``core.autocrlf`` and ``core.eol`` as git reads them.
        Git only reads these; no filter or other program runs. ``WorkspaceError`` when the
        checkout's own cannot be read whole: the patch is then not written.
        """
        if not paths:
            return {}
        asked = b"".join(os.fsencode(path) + b"\0" for path in paths)
        index = self.directory / f".attributes.{secrets.token_hex(4)}"
        try:
            git(["read-tree", head], git_dir=self.git_dir, index=index)
            committed = git(
                ["check-attr", "--cached", "--stdin", "-z", *_CONVERTING],
                git_dir=self.git_dir,
                index=index,
                stdin=asked,
            )
        finally:
            index.unlink(missing_ok=True)
        own = self._own_git_dir()
        checkout = self._effective(own, ["check-attr", "--stdin", "-z", *_CONVERTING], asked)
        # Git reads its booleans itself (``true``, a bare key, ``2``...); ``input`` stays.
        said = self._effective(
            own, ["config", "--type=bool-or-str", "--get", "core.autocrlf"], None, 1
        )
        autocrlf = said.decode(errors="replace").strip().lower() or "false"
        if autocrlf not in ("false", "input"):
            autocrlf = "true"  # anything else git takes for true, or refuses to check out
        eol = self._effective(own, ["config", "--get", "core.eol"], None, 1)
        line_ends = eol.decode(errors="replace").strip().lower()
        found: dict[str, list[str]] = {}
        # The patch's attributes count where they decide something; where they say nothing
        # the checkout's reading decides, with the person's settings.
        for said, unspecified in ((committed, False), (checkout, True)):
            decided = _conversions(said, autocrlf=autocrlf, eol=line_ends, unspecified=unspecified)
            for path, why in decided.items():
                found.setdefault(path, [])
                found[path] += [one for one in why if one not in found[path]]
        return {path: ", ".join(why) for path, why in found.items()}

    def _own_git_dir(self) -> Path:
        """The checkout's own git directory: a linked worktree's, with its own configuration
        (``config.worktree``) and index, not the main worktree's. It must belong to the
        repository the run was accepted for (``person``)."""
        try:
            done = subprocess.run(  # noqa: S603 - fixed program
                [
                    "git",
                    "-C",
                    os.fspath(self.root),
                    "-c",
                    "core.fsmonitor=false",
                    "rev-parse",
                    "--path-format=absolute",
                    "--git-dir",
                    "--git-common-dir",
                ],
                env=_environment(),
                capture_output=True,
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise WorkspaceError(f"git rev-parse did not run ({type(error).__name__})") from None
        lines = done.stdout.splitlines()
        if done.returncode != 0 or len(lines) != 2:
            raise WorkspaceError("the checkout's git directory cannot be told")
        own, common = (git_path(line) for line in lines)
        if own is None or common is None or Path(common).resolve() != self.person.resolve():
            raise WorkspaceError("the checkout is no longer one of the run's repository")
        return Path(own)

    def _effective(
        self, own: Path, arguments: Sequence[str], stdin: bytes | None, *ok: int
    ) -> bytes:
        """Git in the person's checkout (its git directory ``own``) as the person's git sees
        it: their system and global configuration and attributes included. For reading
        attributes and settings only: hooks and the file system monitor stay off. Anything
        git says on its error stream (an attributes file it could not read, for one) is a
        reading that may be incomplete: ``WorkspaceError``."""
        environment = {
            key: value
            for key, value in _environment().items()
            if key not in ("GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_ATTR_NOSYSTEM")
        }
        environment["HOME"] = os.environ.get("HOME", "/nonexistent")
        if "XDG_CONFIG_HOME" in os.environ:
            environment["XDG_CONFIG_HOME"] = os.environ["XDG_CONFIG_HOME"]
        environment["GIT_DIR"] = os.fspath(own)
        environment["GIT_WORK_TREE"] = os.fspath(self.root)
        command = ["git", "--no-replace-objects", "-c", "core.hooksPath=/dev/null"]
        command += ["-c", "core.fsmonitor=false", *arguments]
        try:
            done = subprocess.run(  # noqa: S603 - fixed program, an argument vector
                command,
                env=environment,
                input=stdin,
                capture_output=True,
                timeout=120,
                check=False,
                cwd=os.fspath(self.root),
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise WorkspaceError(
                f"git {arguments[0]} did not run ({type(error).__name__})"
            ) from None
        if done.returncode != 0 and done.returncode not in ok:
            raise WorkspaceError(f"git {arguments[0]} failed with status {done.returncode}")
        if done.stderr.strip():
            told = done.stderr.decode(errors="replace").strip().splitlines()[0][:200]
            raise WorkspaceError(f"git {arguments[0]} could not read everything: {told}")
        return done.stdout if done.returncode == 0 else b""

    # --- the hand-over ---------------------------------------------------------------------------

    def publish(self, head: str, into: GitDirectory) -> str:
        """Give the run's repository the run branch at ``head``, and the objects it needs.

        ``into`` is the repository the run was accepted for: the directory is
        opened, must be that very one (``open_git_directory``), and stays open
        until the branch is there. Every git that reads or writes it is given
        that directory (``/proc/self/fd/<n>``), never its name, so a directory
        put under the name meanwhile is not written to.

        The objects go as git sends them (``pack-objects``, ``unpack-objects``,
        which writes only objects the repository does not have), packed ones
        too; the branch is named only once the repository holds everything it
        reaches, and is created, never moved, never through a symbolic ref.
        The same head again changes nothing. Returns the branch's ref.
        """
        head = self._revision(head)
        ref = f"refs/heads/{self.branch}"
        with self._publishing:
            handle = open_git_directory(into)
            if handle is None:
                raise WorkspaceError(
                    "the directory under the repository's name is not the one the run was "
                    "accepted for"
                )
            try:
                held = Path(f"/proc/self/fd/{handle}")
                if not held.is_dir():
                    raise WorkspaceError("an open directory cannot be named to git here")

                def person(*arguments: str, **options: object) -> bytes:
                    return git(arguments, git_dir=held, pass_fds=(handle,), **options)  # type: ignore[arg-type]

                pack = self._git(
                    "pack-objects", "--revs", "--stdout", "-q",
                    stdin=f"{head}\n^{self.base}\n".encode(), timeout=600,
                )  # fmt: skip
                person("unpack-objects", "-q", stdin=pack, timeout=600)
                # Raises when an object the branch reaches is missing there.
                person("rev-list", "--objects", "--quiet", head, "--not", self.base, timeout=600)
                try:
                    person("symbolic-ref", "-q", ref)
                except WorkspaceError:
                    pass
                else:
                    raise WorkspaceError(
                        "the run branch's name is a symbolic ref in the repository"
                    )
                found = _ref(person, ref)
                there = None if found is None else self._revision(found)
                if there == head:
                    return ref
                if there is not None:
                    raise WorkspaceError(
                        "the person's repository has another run branch of that name"
                    )
                person("update-ref", "--no-deref", ref, head, self._zero)
            finally:
                os.close(handle)
        return ref

    # --- a reader's snapshot -----------------------------------------------------------------

    def snapshot(self, revision: str) -> Path:
        """The files of a revision, read-only, in the run's directory. Made once per revision."""
        revision = self._revision(revision)
        path = self.directory / "snapshots" / revision
        if path.is_dir():
            return path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        partial = path.with_name(f".{revision}.{secrets.token_hex(4)}")
        try:
            self._write(revision, partial, writable=False)
            os.rename(partial, path)
        except OSError:
            # Another reader of the same revision was first: its snapshot is the same.
            _remove(partial)
            if not path.is_dir():
                raise WorkspaceError("the snapshot could not be made") from None
        except BaseException:
            _remove(partial)
            raise
        return path

    def close(self) -> None:
        """Remove every writer's directory and snapshot of the run. Its repository stays."""
        sweep(self.directory)


class _Escape(Exception):
    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


def sweep(directory: Path, *, everything: bool = False) -> None:
    """Remove the writers' directories, snapshots and leftovers of a run that is not running.

    ``everything``: also its clients' private and question directories, of a
    run that has ended.
    """
    _remove(directory / "work")
    _remove(directory / "snapshots")
    if everything:
        _remove(directory / "private")
        _remove(directory / "questions")
    if directory.is_dir():
        for leftover in directory.glob(".index.*"):
            leftover.unlink(missing_ok=True)
        for leftover in directory.glob(".git.*"):
            _remove(leftover)
        for leftover in directory.glob(".merge.*"):
            _remove(leftover)
        for leftover in directory.glob(".attributes.*"):
            leftover.unlink(missing_ok=True)


_DIRECTORY = "directory"
_OTHER = "other"
#: How much of a file is read at once to name it.
_CHUNK = 1 << 20
_NOT_THERE = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


@dataclass(frozen=True)
class _Found:
    """What a writer left at a path, named as git would name it, its bytes not held."""

    mode: str
    oid: str = ""
    size: int = 0


def _parent(root: Path, path: str) -> tuple[int, str] | None:
    """The directory a path is in, opened component by component, no link followed.

    ``None`` when a component is not there or is no directory any more (a link
    or a file where a directory was): the path is gone. The caller closes the
    descriptor.
    """
    parts = path.split("/")
    handle = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            try:
                inner = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=handle
                )
            except OSError as error:
                if error.errno in _NOT_THERE:
                    os.close(handle)
                    return None
                raise
            os.close(handle)
            handle = inner
    except BaseException:
        os.close(handle)
        raise
    return handle, parts[-1]


def _look(root: Path, path: str, length: int) -> _Found | None:
    """What is at a path of a writer's directory, ``None`` when nothing. Nothing is followed."""
    opened = _parent(root, path)
    if opened is None:
        return None
    directory, name = opened
    try:
        try:
            found = os.stat(name, dir_fd=directory, follow_symlinks=False)
        except OSError as error:
            if error.errno in _NOT_THERE:
                return None
            raise
        if stat.S_ISLNK(found.st_mode):
            target = os.readlink(os.fsencode(name), dir_fd=directory)
            return _Found(_LINK, _blob_id(target, length), len(target))
        if stat.S_ISDIR(found.st_mode):
            return _Found(_DIRECTORY)
        if not stat.S_ISREG(found.st_mode):
            return _Found(_OTHER)
        handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        with os.fdopen(handle, "rb") as read:
            size = os.fstat(read.fileno()).st_size
            named = (hashlib.sha1 if length == 40 else hashlib.sha256)()  # noqa: S324 - git's names
            named.update(b"blob %d\0" % size)
            taken = 0
            while chunk := read.read(_CHUNK):
                named.update(chunk)
                taken += len(chunk)
        if taken != size:
            raise OSError(errno.EIO, "a file changed while it was read")
        mode = _EXECUTABLE if found.st_mode & stat.S_IXUSR else _FILE
        return _Found(mode, named.hexdigest(), size)
    finally:
        os.close(directory)


def _content(root: Path, path: str, found: _Found) -> bytes:
    """The bytes of a changed path, read as it was named, or ``WorkspaceError``."""
    opened = _parent(root, path)
    if opened is None:
        raise WorkspaceError(f"{path[:200]} went while it was read")
    directory, name = opened
    try:
        if found.mode == _LINK:
            data = os.readlink(os.fsencode(name), dir_fd=directory)
        else:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            with os.fdopen(handle, "rb") as read:
                data = read.read(found.size + 1)
    finally:
        os.close(directory)
    if len(data) != found.size or _blob_id(data, len(found.oid)) != found.oid:
        raise WorkspaceError(f"{path[:200]} changed while it was read")
    return data


def _empty_directory(root: Path, path: str) -> bool:
    """Whether a path of a writer's directory is an empty directory, nothing followed."""
    opened = _parent(root, path)
    if opened is None:
        return False
    directory, name = opened
    try:
        try:
            inner = os.open(
                name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory
            )
        except OSError as error:
            if error.errno in _NOT_THERE:
                return False
            raise
        try:
            return not os.listdir(inner)
        finally:
            os.close(inner)
    finally:
        os.close(directory)


def _read_only(directory: Path) -> None:
    for top, directories, files in os.walk(directory, topdown=False):
        for name in files:
            path = os.path.join(top, name)
            if not os.path.islink(path):
                os.chmod(path, stat.S_IMODE(os.lstat(path).st_mode) & ~0o222)
        for name in directories:
            path = os.path.join(top, name)
            if not os.path.islink(path):
                os.chmod(path, 0o555)
    os.chmod(directory, 0o555)


def _remove(path: Path) -> None:
    """Remove a directory the router made, read-only parts included."""
    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    for top, directories, _files in os.walk(path):
        for name in directories:
            child = os.path.join(top, name)
            if not os.path.islink(child):
                os.chmod(child, 0o700)
    os.chmod(path, 0o700)
    shutil.rmtree(path)
