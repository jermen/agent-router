"""An accepted patch, written into the caller's working tree as the session would (ADR 0023).

The run worked from its pinned commit in a repository of its own. Once the
gate has accepted its patch, the changed files are written into the checkout
the run was accepted for, as plain files: the checkout's index, ``HEAD``, refs
and branches are not touched, nothing is committed, and no program the
person's repository configures runs. What the person sees is uncommitted
changes, as if their session had made them.

Each path the patch changes is compared with the file as it is in the tree
now, read without following a link on the way (``_open``):

* the tree has what the patch leaves: nothing to write;
* the tree has what the run started from: the patch's version is written;
* the tree changed it too: the three versions are merged as text
  (``git merge-file``, run by the router on copies). Links, a file added on
  both sides, a file one side removed and the other changed, binary files and
  text that clashes do not merge.

It is all or nothing. One path that does not merge, or that a checkout would
convert (a filter, an encoding), leaves the whole tree as it was
(``conflicted``). Each file is written beside its place under a stage name
and swapped in with ``renameat2``: ``RENAME_EXCHANGE`` for a file that is
there, so the tree's former file is kept under the stage name, whole and with
its own permission bits, and ``RENAME_NOREPLACE`` for a new one, which is
never put over a file that appeared meanwhile. What was displaced is then
compared with what the tree had when it was compared; a file that changed in
between, or a write that fails, puts back what was written, by swapping the
former files back in (``failed``). Only when every path is as the patch
leaves it, the ones that needed no write included, are the former files
dropped. Everything is reached through the directory opened from the
checkout's root, so a link put on the way meanwhile is not followed.

Before the first write the router keeps what it is about to do with the run
(``journal``), the stage names included: a restart that finds it says, per
path, what is in the tree and what is left beside it (``look``), and writes
nothing again.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import secrets
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from ..config.repository import GitDirectory, open_git_directory
from ..contracts.base import is_repository_path
from ..contracts.evidence import RevisionSubject
from ..contracts.result import Delivery

#: Git's modes of what a delivery writes.
LINK = "120000"
FILE = "100644"
EXECUTABLE = "100755"
#: The largest file of the tree that is read to be compared or merged.
MAX_TREE_FILE = 64 * 1024 * 1024
_NOT_THERE = (errno.ENOENT, errno.ENOTDIR)


class Unplaced(Exception):
    """A path of the tree that is not where a file can be: a link, a file or something else
    where a directory is needed, or a directory where a file is."""


class MergeFailed(Exception):
    """The merge itself did not run or failed: not a clash of the texts."""


@dataclass(frozen=True)
class Side:
    """One version of a path: git's mode and the bytes (a link's target for a link)."""

    mode: str
    data: bytes
    #: The permission bits of the tree's own file, where this is the tree's.
    permissions: int | None = None

    def same(self, other: Side | None) -> bool:
        return other is not None and (self.mode, self.data) == (other.mode, other.data)


def side_digest(side: Side | None) -> str | None:
    """What a journal keeps of a version: its digest, ``None`` for no file."""
    if side is None:
        return None
    return "sha256:" + hashlib.sha256(side.mode.encode() + b"\0" + side.data).hexdigest()


#: Merges three versions of a file's text: the base, the tree's and the patch's. Returns the
#: merged bytes, or ``None`` when they clash or are not text; raises ``MergeFailed``.
Merge = Callable[[bytes, bytes, bytes], bytes | None]


@dataclass(frozen=True)
class _Step:
    path: str
    #: What the tree has now.
    before: Side | None
    #: What it will have.
    after: Side | None
    merged: bool


def _same(one: Side | None, other: Side | None) -> bool:
    return one.same(other) if one is not None else other is None


def _exact(one: Side | None, other: Side | None) -> bool:
    """The same file down to its permission bits, where both sides know them."""
    if one is None or other is None:
        return one is other
    if not one.same(other):
        return False
    return None in (one.permissions, other.permissions) or one.permissions == other.permissions


def _is(directory: int, name: str, side: Side | None) -> bool:
    """``name`` holds exactly ``side``; anything that cannot be read as a file or link (a
    directory put there, one gone) is not."""
    try:
        return _exact(_read(directory, name), side)
    except (Unplaced, OSError):
        return False


def _mode(base: str, tree: str, head: str) -> str:
    """The mode of a merged file: the one a side changed it to. A regular file has two
    modes, so the sides cannot change it apart."""
    return head if tree == base else tree


def plan(
    path: str, base: Side | None, head: Side | None, tree: Side | None, merge: Merge
) -> _Step | str:
    """What the delivery does at one path, or why it cannot (a conflict, in words)."""
    if _same(tree, head):
        return _Step(path, tree, head, merged=False)
    if _same(tree, base):
        return _Step(path, tree, head, merged=False)
    if tree is None:
        return "the working tree removed it and the patch changes it"
    if base is None:
        return "the working tree has another file there, and the patch adds one"
    if head is None:
        return "the working tree changed it and the patch removes it"
    if LINK in (base.mode, tree.mode, head.mode):
        return "a link the working tree and the patch both changed"
    merged = merge(base.data, tree.data, head.data)
    if merged is None:
        return "the working tree's changes and the patch's do not merge"
    return _Step(path, tree, Side(_mode(base.mode, tree.mode, head.mode), merged), merged=True)


# --- the tree, reached from its root without following links -----------------------------------


@contextmanager
def _root(recorded: GitDirectory) -> Iterator[int]:
    handle = open_git_directory(recorded)
    if handle is None:
        raise Unplaced("the working tree is not the directory the run was accepted for")
    try:
        yield handle
    finally:
        os.close(handle)


_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open(root: int, path: str, *, make: bool = False) -> tuple[int, str, list[str]] | None:
    """The directory a path is in, opened component by component, no link followed.

    ``None`` when a directory on the way is not there (and ``make`` is false).
    ``make`` makes the missing ones and returns them, outermost first, for a
    rollback to remove; when it fails on the way, the ones it made are removed
    again. A link, a file or anything else on the way raises ``Unplaced``. The
    caller closes the descriptor.
    """
    parts = path.split("/")
    made: list[str] = []
    handle = os.dup(root)
    try:
        for at, part in enumerate(parts[:-1]):
            try:
                inner = os.open(part, _DIRECTORY, dir_fd=handle)
            except OSError as error:
                if error.errno == errno.ENOENT and make:
                    os.mkdir(part, 0o777, dir_fd=handle)
                    made.append("/".join(parts[: at + 1]))
                    inner = os.open(part, _DIRECTORY, dir_fd=handle)
                elif error.errno == errno.ENOENT:
                    os.close(handle)
                    return None
                elif error.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise Unplaced(
                        f"{'/'.join(parts[: at + 1])} is not a directory in the working tree"
                    ) from None
                else:
                    raise
            os.close(handle)
            handle = inner
    except BaseException:
        os.close(handle)
        _unmake(root, made)
        raise
    return handle, parts[-1], made


def _unmake(root: int, made: Sequence[str]) -> None:
    """Remove directories a delivery made, innermost first, and only empty ones."""
    for created in reversed(made):
        try:
            opened = _open(root, created)
            if opened is None:
                continue
            holder, last, _ = opened
            try:
                os.rmdir(last, dir_fd=holder)
            finally:
                os.close(holder)
        except (Unplaced, OSError):
            return


def _read(directory: int, name: str) -> Side | None:
    """What the tree has under a name of an opened directory; nothing is followed."""
    try:
        found = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except OSError as error:
        if error.errno in _NOT_THERE:
            return None
        raise
    if stat.S_ISLNK(found.st_mode):
        return Side(LINK, os.readlink(os.fsencode(name), dir_fd=directory))
    if not stat.S_ISREG(found.st_mode):
        raise Unplaced(f"{name} is not a file in the working tree")
    if found.st_size > MAX_TREE_FILE:
        raise Unplaced(f"{name} is larger than the router compares ({found.st_size} bytes)")
    handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
    with os.fdopen(handle, "rb") as read:
        data = read.read(MAX_TREE_FILE + 1)
        now = os.fstat(read.fileno())
    if len(data) > MAX_TREE_FILE:
        raise Unplaced(f"{name} is larger than the router compares")
    mode = EXECUTABLE if now.st_mode & stat.S_IXUSR else FILE
    return Side(mode, data, stat.S_IMODE(now.st_mode))


def read(root: int, path: str) -> Side | None:
    """What the tree has at a path, ``None`` when nothing. Raises ``Unplaced``, ``OSError``."""
    opened = _open(root, path)
    if opened is None:
        return None
    directory, name, _ = opened
    try:
        return _read(directory, name)
    finally:
        os.close(directory)


# --- writing: staged beside the path, swapped in ------------------------------------------------

_RENAME_NOREPLACE = 1
_RENAME_EXCHANGE = 2


def _renameat2() -> Any:
    call = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if call is not None:
        call.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        call.restype = ctypes.c_int
    return call


_RENAMEAT2 = _renameat2()


def _rename(directory: int, old: str, new: str, flags: int) -> None:
    """``renameat2`` within one opened directory. ``RENAME_NOREPLACE`` fails when ``new`` is
    there (``FileExistsError``); ``RENAME_EXCHANGE`` swaps the two in one step and fails when
    either is missing (``FileNotFoundError``)."""
    if _RENAMEAT2 is None:
        raise OSError(errno.ENOSYS, "renameat2 is not available")
    if _RENAMEAT2(directory, os.fsencode(old), directory, os.fsencode(new), flags) != 0:
        number = ctypes.get_errno()
        raise OSError(number, os.strerror(number), old, None, new)


def _permissions(before: Side | None, after: Side) -> int | None:
    """The permission bits a written file gets: exactly the tree's own, with the executable
    bit changed only when the patch changes it. ``None`` for a file that was not there, or
    was a link: the person's umask decides, as for any new file."""
    if before is None or before.permissions is None or before.mode == LINK:
        return None
    kept = before.permissions
    if after.mode == before.mode:
        return kept
    if after.mode == EXECUTABLE:
        return kept | ((kept & 0o444) >> 2) | stat.S_IXUSR
    return kept & ~0o111


def _stage(directory: int, name: str, before: Side | None, after: Side) -> Side:
    """Write ``after`` under the stage name ``name``; it is returned as written, its
    permission bits included."""
    if after.mode == LINK:
        os.symlink(after.data, name, dir_fd=directory)
        return Side(LINK, after.data)
    wanted = _permissions(before, after)
    # A new file gets what the umask leaves; one that replaces a file of the tree is made
    # readable by its owner only until it has the tree's bits, never more readable than them.
    created = 0o777 if after.mode == EXECUTABLE else 0o666
    handle = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        created if wanted is None else 0o600,
        dir_fd=directory,
    )
    try:
        with os.fdopen(handle, "wb") as written:
            written.write(after.data)
            written.flush()
            if wanted is not None:
                # The tree's own bits, not what the umask leaves of them.
                os.fchmod(written.fileno(), wanted)
            os.fsync(written.fileno())
            bits = stat.S_IMODE(os.fstat(written.fileno()).st_mode)
    except BaseException:
        os.unlink(name, dir_fd=directory)
        raise
    return Side(after.mode, after.data, bits)


def _stage_name(path: str, token: str, at: int) -> str:
    """The name a path's new version is written under, beside it, as the journal keeps it."""
    folder, _, name = path.rpartition("/")
    short = name.encode()[:100].decode(errors="ignore")
    staged = f".{short}.autoroute-{token}-{at}"
    return f"{folder}/{staged}" if folder else staged


@dataclass
class _Placed:
    """One path's write as far as it went."""

    step: _Step
    #: The stage name, in the path's directory.
    stage: str
    made: list[str]
    #: What the delivery put at the path, its permission bits included.
    written: Side | None = None
    #: The stage name holds something of the delivery's: the new version before it is swapped
    #: in, the tree's former file after.
    staged: bool = False
    #: The path holds what the delivery wrote (or, for a removal, nothing).
    published: bool = False


def _place(root: int, step: _Step, stage: str, done: list[_Placed]) -> None:
    """Write one step and check that what it displaced is what the tree had."""
    opened = _open(root, step.path, make=step.after is not None)
    if opened is None:
        # A directory on the way of a file to remove is gone: so is the file.
        raise _Changed(step.path)
    directory, name, made = opened
    placed = _Placed(step, stage.rpartition("/")[2], made)
    done.append(placed)
    try:
        if step.after is not None:
            placed.written = _stage(directory, placed.stage, step.before, step.after)
            placed.staged = True
        try:
            if step.before is None:
                # Never over a file that appeared meanwhile.
                _rename(directory, placed.stage, name, _RENAME_NOREPLACE)
                placed.staged = False
            elif step.after is None:
                _rename(directory, name, placed.stage, _RENAME_NOREPLACE)
                placed.staged = True
            else:
                _rename(directory, placed.stage, name, _RENAME_EXCHANGE)
        except (FileExistsError, FileNotFoundError):
            raise _Changed(step.path) from None
        placed.published = True
        # The file displaced, exactly as it was: anything else changed after the comparison,
        # and the rollback puts it back.
        if step.before is not None and not _is(directory, placed.stage, step.before):
            raise _Changed(step.path)
    finally:
        os.close(directory)


def _unplace(root: int, placed: _Placed, left: list[str], kept: list[str]) -> None:
    """Put one path back as the tree had it. A file changed since it was written is left as
    it is (``left``); the tree's former file, where it cannot go back, stays under its stage
    name (``kept``)."""
    step = placed.step
    folder = step.path.rpartition("/")[0]
    staged = f"{folder}/{placed.stage}" if folder else placed.stage
    try:
        opened = _open(root, step.path)
        if opened is None:
            if placed.published:
                left.append(step.path)
            return
        directory, name, _ = opened
        try:
            if not placed.published:
                if placed.staged:
                    os.unlink(placed.stage, dir_fd=directory)
                return
            if step.before is None:
                # Made by the delivery: taken away again, unless changed since (a file
                # written over it, a directory put in its place), which goes back to its name.
                try:
                    _rename(directory, name, placed.stage, _RENAME_NOREPLACE)
                except FileNotFoundError:
                    return  # gone already, as the tree had it
                if _is(directory, placed.stage, placed.written):
                    os.unlink(placed.stage, dir_fd=directory)
                    return
                left.append(step.path)
                try:
                    _rename(directory, placed.stage, name, _RENAME_NOREPLACE)
                except FileExistsError:
                    kept.append(staged)
                return
            if step.after is None:
                # Removed by the delivery: the tree's file comes back, unless one is there.
                try:
                    _rename(directory, placed.stage, name, _RENAME_NOREPLACE)
                except FileExistsError:
                    left.append(step.path)
                    kept.append(staged)
                return
            # Replaced: the tree's former file is swapped back in, the delivery's taken away.
            try:
                _rename(directory, placed.stage, name, _RENAME_EXCHANGE)
            except FileNotFoundError:
                left.append(step.path)
                kept.append(staged)
                return
            if _is(directory, placed.stage, placed.written):
                os.unlink(placed.stage, dir_fd=directory)
                return
            # Changed since it was written (a directory put there too): that stays at the
            # path, and the tree's former file beside it.
            _rename(directory, placed.stage, name, _RENAME_EXCHANGE)
            left.append(step.path)
            kept.append(staged)
        finally:
            os.close(directory)
    except (Unplaced, OSError):
        left.append(step.path)
        try:
            if read(root, staged) is not None:
                kept.append(staged)
        except (Unplaced, OSError):
            kept.append(staged)
    finally:
        _unmake(root, placed.made)


def _drop(root: int, done: Sequence[_Placed]) -> list[str]:
    """Once the whole patch is in: the tree's former files are removed. Returns the stage
    names that could not be, and those of former files that changed since they were swapped
    out (written through a descriptor opened before the swap): those are kept."""
    kept: list[str] = []
    for placed in done:
        if not placed.staged:
            continue
        folder = placed.step.path.rpartition("/")[0]
        staged = f"{folder}/{placed.stage}" if folder else placed.stage
        try:
            opened = _open(root, placed.step.path)
            if opened is None:
                kept.append(staged)
                continue
            directory, _, _ = opened
            try:
                if _is(directory, placed.stage, placed.step.before):
                    os.unlink(placed.stage, dir_fd=directory)
                else:
                    kept.append(staged)
            finally:
                os.close(directory)
        except (Unplaced, OSError):
            kept.append(staged)
    return kept


# --- the delivery ------------------------------------------------------------------------------


class _Changed(Exception):
    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


class _Failed(Exception):
    def __init__(self, explanation: str, paths: Sequence[str], left: Sequence[str]) -> None:
        super().__init__(explanation)
        self.explanation = explanation
        self.paths = tuple(paths)
        self.left = tuple(left)


def deliver(
    *,
    subject: RevisionSubject,
    directory: GitDirectory | None,
    root: str,
    versions: Mapping[str, tuple[Side | None, Side | None]],
    merge: Merge,
    journal: Callable[[dict[str, object]], None],
    converted: Mapping[str, str] | None = None,
) -> Delivery:
    """Write a patch into the working tree at ``root``, all or nothing.

    ``directory`` is the tree's root as the run was accepted for it (its device
    and inode); ``versions`` is, for every path the patch changes, what the
    run started from and what the patch leaves; ``converted`` names the paths a
    checkout converts, and how. ``journal`` keeps what is about to be written
    before anything is; when it raises, nothing is written.
    """

    def said(state: str, explanation: str, **paths: Sequence[str]) -> Delivery:
        return Delivery(
            subject=subject,
            directory=root,
            state=state,  # type: ignore[arg-type]
            explanation=explanation[:500],
            **{key: tuple(sorted(set(value))) for key, value in paths.items()},
        )

    # Every path is one the result can name, and that is not git's own, before anything else.
    unwritable = sorted(path for path in versions if not is_repository_path(path))
    if unwritable:
        return said(
            "failed",
            f"nothing was written: the patch names {len(unwritable)} path(s) that are not a "
            f"file of the repository ({unwritable[0][:100]!r})",
        )
    if directory is None or directory.path != root:
        return said("failed", "the working tree was not recorded when the run was accepted")
    converts = converted or {}
    steps: list[_Step] = []
    conflicts: dict[str, str] = {}
    try:
        with _root(directory) as handle:
            for path in sorted(versions):
                base, head = versions[path]
                if head is not None and path in converts:
                    conflicts[path] = (
                        f"a checkout converts it ({converts[path]}), which the router does not"
                    )
                    continue
                try:
                    tree = read(handle, path)
                except Unplaced as unplaced:
                    conflicts[path] = str(unplaced)
                    continue
                try:
                    step = plan(path, base, head, tree, merge)
                except MergeFailed as failed:
                    return said("failed", f"nothing was written: {path}: {failed}")
                if isinstance(step, str):
                    conflicts[path] = step
                else:
                    steps.append(step)
            if conflicts:
                first, why = next(iter(conflicts.items()))
                return said(
                    "conflicted",
                    f"nothing was written: {len(conflicts)} path(s) of the working tree changed "
                    f"since the run's base in a way the patch does not merge with ({first}: {why})",
                    conflicts=list(conflicts),
                )
            writes = [step for step in steps if not _same(step.before, step.after)]
            unchanged = [step for step in steps if _same(step.before, step.after)]
            token = secrets.token_hex(4)
            stages = {
                step.path: _stage_name(step.path, token, at) for at, step in enumerate(writes)
            }
            merged = [step.path for step in steps if step.merged]
            explanation = f"{len(steps)} path(s) as the patch leaves them, uncommitted"
            if merged:
                explanation += f"; {len(merged)} merged with the working tree's own changes"
            # What it says when it is done, made before anything is written.
            applied = said(
                "applied", explanation, paths=[step.path for step in steps], merged=merged
            )
            try:
                journal(
                    {
                        "subject": subject.model_dump(mode="json"),
                        "directory": root,
                        "paths": {
                            step.path: {
                                "before": side_digest(step.before),
                                "after": side_digest(step.after),
                                "stage": stages.get(step.path),
                                "merged": step.merged,
                            }
                            for step in steps
                        },
                    }
                )
            except Exception as unkept:  # noqa: BLE001 - nothing is written without its record
                return said(
                    "failed",
                    f"nothing was written: what would be could not be recorded first ({unkept})",
                )
            kept = _write(handle, writes, unchanged, stages)
    except Unplaced as unplaced:
        return said("failed", f"nothing was written: {unplaced}")
    except _Failed as failed:
        return said("failed", failed.explanation, paths=failed.paths, left=failed.left)
    except OSError as error:
        return said("failed", f"nothing was written: the working tree could not be read ({error})")
    if kept:
        return said(
            "applied",
            f"{explanation}; the tree's former version of {len(kept)} file(s) is left beside "
            "it (left)",
            paths=applied.paths,
            merged=merged,
            left=kept,
        )
    return applied


def _write(
    root: int, writes: Sequence[_Step], unchanged: Sequence[_Step], stages: Mapping[str, str]
) -> list[str]:
    """Write each step; then check that the paths that needed no write are still as the patch
    leaves them. On any failure put back what was written. Returns the stage names left."""
    done: list[_Placed] = []
    try:
        for step in writes:
            _place(root, step, stages[step.path], done)
        for step in unchanged:
            if not _same(read(root, step.path), step.before):
                raise _Changed(step.path)
    except (_Changed, Unplaced, OSError) as error:
        left: list[str] = []
        kept: list[str] = []
        for placed in reversed(done):
            _unplace(root, placed, left, kept)
        if isinstance(error, _Changed):
            why = f"{error.path} changed in the working tree while the patch was written"
        else:
            why = f"a write failed ({error})"
        back = "everything written was put back"
        if left:
            back = f"{len(left)} path(s) changed since and were left as they are: " + ", ".join(
                left[:5]
            )
        if kept:
            back += "; the tree's former version is left beside it: " + ", ".join(kept[:5])
        raise _Failed(f"the patch is not in the working tree: {why}; {back}", left, kept) from None
    return _drop(root, done)


def look(
    directory: GitDirectory | None, root: str, kept: Mapping[str, Mapping[str, Any]]
) -> tuple[dict[str, str], list[str], list[str]]:
    """What a journal's paths hold now: ``written``, ``not written``, ``changed since`` or
    ``unknown``; the stage names beside them that hold one of the router's versions of
    the path (the new one, or the tree's former file), and those that hold anything else
    or cannot be read (``unverified``): a name is journaled before the file is made, so a
    file found there is not taken for the router's by its name alone.

    For a restart that found a delivery under way. A path and its stage are looked at
    apart: one that cannot be read leaves what the other shows. Nothing is written.
    """
    found: dict[str, str] = {}
    left: list[str] = []
    unverified: list[str] = []
    stages = sorted(entry["stage"] for entry in kept.values() if entry.get("stage"))
    if directory is None or directory.path != root:
        return dict.fromkeys(kept, "unknown"), left, stages
    try:
        with _root(directory) as handle:
            for path, entry in sorted(kept.items()):
                try:
                    now = side_digest(read(handle, path))
                except (Unplaced, OSError):
                    found[path] = "unknown"
                else:
                    if now == entry.get("after"):
                        found[path] = "written"
                    elif now == entry.get("before"):
                        found[path] = "not written"
                    else:
                        found[path] = "changed since"
                stage = entry.get("stage")
                if not stage:
                    continue
                try:
                    held = read(handle, stage)
                except (Unplaced, OSError):
                    unverified.append(stage)
                    continue
                if held is None:
                    continue
                versions = {entry.get("before"), entry.get("after")} - {None}
                (left if side_digest(held) in versions else unverified).append(stage)
    except (Unplaced, OSError):
        return dict.fromkeys(kept, "unknown"), [], stages
    return found, left, unverified
