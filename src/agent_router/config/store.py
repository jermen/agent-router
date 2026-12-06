"""Reloading configuration without a restart, and what a version stands for.

A run records the versions of the documents that shaped it. That record means
something only while a version names one content, so the router keeps a log of
every version it has used with the digest of what it contained, and refuses the
same version with other content: the operator raises the version, which is the
point of having one.

A reload is all or nothing. A candidate that does not load leaves the running
configuration in place and says why. A candidate that loads replaces it for new
runs; a run that was pinned to earlier versions keeps reading those.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import stat
import threading
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ..contracts.identity import ConfigVersions
from ..contracts.project import TrustedPolicy
from ..contracts.registry import ModelRegistry
from .documents import (
    ConfigError,
    Problem,
    close,
    open_directory,
    ownership_problem,
    read_at,
)
from .snapshot import BINDINGS_FILE, REGISTRY_FILE, TRUSTED_POLICY_FILE, Snapshot, load

#: One version of one document and the digest of its content: (document, version, digest).
Entry = tuple[str, str, str]


def _differing(known: Mapping[str, Mapping[str, str]], entries: Sequence[Entry]) -> list[Problem]:
    """The entries whose version stood for other content.

    The problem names the document and the field and does not repeat the
    version: for a repository's document that is a value somebody else wrote
    (ADR 0009, "A refusal names ..."), and one rule for every document is one
    that cannot be got wrong for some.
    """
    return [
        Problem(
            document,
            "version",
            "this version was already used for other content; raise the version",
        )
        for document, version, digest in entries
        if known.get(document, {}).get(version, digest) != digest
    ]


class VersionLog(Protocol):
    """Which content each version of each document stood for, for as long as runs are kept."""

    def admit(self, entries: Sequence[Entry], *, record: bool) -> list[Problem]:
        """Compare versions with what they stood for, and record them, as one step.

        Returns the versions that were used before for other content. With
        ``record``, and only when there is no such version, all entries are
        recorded together: no other writer can come between the comparison and
        the record. An empty answer to a recording call means the record is
        kept. Raises ``ConfigError`` when the log cannot be read, locked,
        written or confirmed; the message says which, because a record that was
        written and not confirmed has taken its versions.
        """
        ...

    def digest_of(self, document: str, version: str) -> str | None:
        """The digest a version of a document was recorded for, or ``None`` when it was not.

        For a run restored: what it was accepted under was recorded before it was
        accepted, so a version the log does not hold is no evidence of it.
        Raises ``ConfigError`` when the log cannot be read.
        """
        ...


class MemoryVersionLog:
    """A log for one process: tests, and commands that only check a configuration."""

    def __init__(self) -> None:
        self._seen: dict[str, dict[str, str]] = {}
        self._lock = threading.Lock()

    def admit(self, entries: Sequence[Entry], *, record: bool) -> list[Problem]:
        with self._lock:
            problems = _differing(self._seen, entries)
            if record and not problems:
                for document, version, digest in entries:
                    self._seen.setdefault(document, {})[version] = digest
            return problems

    def digest_of(self, document: str, version: str) -> str | None:
        with self._lock:
            return self._seen.get(document, {}).get(version)


#: The version log of an installation, inside the state directory its bindings name.
VERSION_LOG_FILE = "config-versions.json"
_LOCK_FILE = "config-versions.lock"


class FileVersionLog:
    """The log as one small JSON file in the router's state directory.

    A record is one transaction: an exclusive lock, a comparison of every entry,
    the whole log written beside the old one, flushed to disk and renamed into
    place, and the directory flushed. Before that the directory's own entry
    was flushed, in the directory above it: a log is no more durable than the
    directory it is in. It ends in one of three ways, and the caller is told
    which:

    * recorded and confirmed on disk: the admission stands;
    * not recorded: the log is as it was and nothing of the candidate is in it;
    * recorded and not confirmed. The rename happened and the directory could
      not be flushed, so the record is visible and may not survive a power
      loss. The admission is refused, and the versions are taken all the same:
      the same content is admitted again later, other content needs a new
      version. Every recording admission flushes the directory before it
      answers, also when it found its entries already there, so the next one
      settles what this one left open or is refused as well.

    Two writers never lose each other's record. The ledger of TCD-69 may take
    the log over; the rule stays.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    def _refuse(self, where: str, message: str) -> ConfigError:
        return ConfigError([Problem(self._path.name, where, message)])

    @contextlib.contextmanager
    def _directory(self, *, record: bool) -> Iterator[int | None]:
        """The state directory, opened and checked.

        ``None`` when there is none and the log is only read: no directory, no
        log yet. A record makes the directory and must then have it.

        The router makes the state directory itself and nothing above it, and
        before every record it flushes the directory above, whoever made the
        state directory and whenever. A directory that an earlier attempt made
        and could not confirm is confirmed by the next one, or that one is
        refused as well. What lies above is the operator's, as it was found.
        """
        parent = self._path.parent
        unreadable = self._refuse("(directory)", "the state directory is unreadable")
        if record:
            try:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(parent, 0o700)
            except FileNotFoundError:
                raise self._refuse(
                    "(directory)",
                    "the directory above the state directory does not exist; the router "
                    "makes the state directory and nothing above it",
                ) from None
            except OSError:
                raise self._refuse(
                    "(directory)", "the state directory could not be created"
                ) from None
        try:
            handle = open_directory(parent)
        except FileNotFoundError:
            if record:
                raise unreadable from None
            yield None
            return
        except OSError:
            raise unreadable from None
        try:
            try:
                status = os.fstat(handle)
            except OSError:
                raise unreadable from None
            reason = ownership_problem(status)
            if reason is not None:
                raise self._refuse("(directory)", f"the state directory is {reason}")
            if record:
                try:
                    # The directory above the one that was opened, wherever a
                    # link in the configured path led.
                    above = os.open(
                        "..", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=handle
                    )
                    try:
                        os.fsync(above)
                    finally:
                        close(above)
                except OSError:
                    raise self._refuse(
                        "(directory)",
                        "the state directory is not confirmed on disk; nothing is recorded",
                    ) from None
            yield handle
        finally:
            close(handle)

    def _read(self, directory: int) -> dict[str, dict[str, str]]:
        """The log, or nothing when there is none yet.

        A log that cannot be read is not an empty log: with it gone every version
        could be given a new meaning, so the router does not start on one. Only
        a file that is not there is no log.
        """
        name = self._path.name
        try:
            data = json.loads(read_at(directory, name, name, 1 << 26, optional=True))
        except FileNotFoundError:
            return {}
        except ValueError:
            raise self._refuse("(file)", "the version log is unreadable") from None
        if not isinstance(data, dict) or not all(
            isinstance(versions, dict)
            and all(isinstance(digest, str) for digest in versions.values())
            for versions in data.values()
        ):
            raise self._refuse("(file)", "the version log is unreadable")
        return data

    def _write(self, directory: int, data: dict[str, dict[str, str]]) -> None:
        """Put the new log in the old one's place. On failure the old one is still there."""
        refused = self._refuse("(file)", "the version log could not be written")
        try:
            # The system's randomness is a device like any other and can fail.
            temporary = f".{self._path.name}.{secrets.token_hex(8)}"
        except OSError:
            raise refused from None
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            with os.fdopen(os.open(temporary, flags, 0o600, dir_fd=directory), "w") as out:
                json.dump(data, out, indent=1, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
            os.rename(temporary, self._path.name, src_dir_fd=directory, dst_dir_fd=directory)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(temporary, dir_fd=directory)
            raise refused from None

    @contextlib.contextmanager
    def _locked(self, directory: int) -> Iterator[None]:
        """One writer at a time, on a lock file that is the router's own."""
        refused = self._refuse("(lock)", "the version log could not be locked")
        try:
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            lock = os.open(_LOCK_FILE, flags, 0o600, dir_fd=directory)
        except OSError:
            raise refused from None
        try:
            try:
                status = os.fstat(lock)
                reason = (
                    ownership_problem(status)
                    if stat.S_ISREG(status.st_mode)
                    else "not a regular file"
                )
                if reason is not None:
                    raise self._refuse("(lock)", f"the lock of the version log is {reason}")
                fcntl.flock(lock, fcntl.LOCK_EX)
            except OSError:
                raise refused from None
            yield
        finally:
            close(lock)

    def admit(self, entries: Sequence[Entry], *, record: bool) -> list[Problem]:
        with self._directory(record=record) as directory:
            if directory is None:
                return []
            if not record:
                # A reader needs no lock: the log is replaced whole, never edited.
                # What it answers is advice; an admission compares again, locked.
                return _differing(self._read(directory), entries)
            with self._locked(directory):
                known = self._read(directory)
                problems = _differing(known, entries)
                if problems:
                    return problems
                recorded = all(
                    known.get(document, {}).get(version) == digest
                    for document, version, digest in entries
                )
                if not recorded:
                    for document, version, digest in entries:
                        known.setdefault(document, {})[version] = digest
                    self._write(directory, known)
                # The record is visible from here on, written now or by a call
                # before this one. It counts once the directory is on disk.
                try:
                    os.fsync(directory)
                except OSError:
                    raise self._refuse(
                        "(file)",
                        "the version log was written and is not confirmed on disk; nothing "
                        "is applied, and the versions in it are taken",
                    ) from None
                return []

    def digest_of(self, document: str, version: str) -> str | None:
        with self._directory(record=False) as directory:
            if directory is None:
                return None
            return self._read(directory).get(document, {}).get(version)


class PreviewVersionLog:
    """Reads a log and writes nothing to it: for checking a candidate configuration.

    A check must be able to say "this version was used for other content"
    without making the candidate's content the meaning of its version.
    """

    def __init__(self, base: VersionLog) -> None:
        self._base = base
        self._own = MemoryVersionLog()

    def admit(self, entries: Sequence[Entry], *, record: bool) -> list[Problem]:
        problems = self._base.admit(entries, record=False)
        return problems or self._own.admit(entries, record=record)

    def digest_of(self, document: str, version: str) -> str | None:
        return self._base.digest_of(document, version) or self._own.digest_of(document, version)


def _versioned(snapshot: Snapshot) -> tuple[Entry, ...]:
    return (
        (REGISTRY_FILE, snapshot.registry.version, snapshot.digests[REGISTRY_FILE]),
        (TRUSTED_POLICY_FILE, snapshot.trusted.version, snapshot.digests[TRUSTED_POLICY_FILE]),
    )


@dataclass(frozen=True)
class Reload:
    """What a reload did. ``problems`` is why it did nothing."""

    changed: tuple[str, ...] = ()
    problems: tuple[Problem, ...] = ()

    @property
    def applied(self) -> bool:
        return not self.problems


class ConfigStore:
    """The configuration a router runs on, and the earlier ones its runs are pinned to."""

    def __init__(
        self, directory: Path, log: VersionLog | None = None, *, preview: bool = False
    ) -> None:
        """Load the directory. Raises ``ConfigError``: a router does not start on a bad one.

        Without a log of its own the store keeps one in the state directory the
        bindings name. With ``preview`` that log is read and never written.
        """
        self._directory = directory
        first = load(directory)
        if log is None:
            log = FileVersionLog(Path(first.bindings.state_dir) / VERSION_LOG_FILE)
        self._log: VersionLog = PreviewVersionLog(log) if preview else log
        self._current = self._accept(first)
        self._history = {self._key(self._current): self._current}

    @staticmethod
    def _key(snapshot: Snapshot) -> tuple[str, str]:
        return snapshot.registry.version, snapshot.trusted.version

    def _accept(self, snapshot: Snapshot) -> Snapshot:
        """Give a snapshot's versions their meaning, both or neither. Raises ``ConfigError``."""
        problems = self._log.admit(_versioned(snapshot), record=True)
        if problems:
            raise ConfigError(problems)
        return snapshot

    @property
    def current(self) -> Snapshot:
        """What new runs are pinned to."""
        return self._current

    @property
    def directory(self) -> Path:
        """The configuration directory the operator's documents are read from."""
        return self._directory

    @property
    def log(self) -> VersionLog:
        return self._log

    def reload(self) -> Reload:
        """Read the directory again. An invalid candidate changes nothing.

        The state directory holds what this process has promised: the version
        log now, the ledger later. It does not move under a running router.
        """
        before = self._current
        try:
            candidate = load(self._directory)
            if candidate.bindings.state_dir != before.bindings.state_dir:
                raise ConfigError(
                    [
                        Problem(
                            BINDINGS_FILE,
                            "state_dir",
                            "the state directory cannot change while the router runs; "
                            "move it and start the router again",
                        )
                    ]
                )
            self._accept(candidate)
        except ConfigError as error:
            return Reload(problems=error.problems)
        changed = tuple(
            name
            for name, old, new in (
                (REGISTRY_FILE, before.registry, candidate.registry),
                (TRUSTED_POLICY_FILE, before.trusted, candidate.trusted),
                (BINDINGS_FILE, before.bindings, candidate.bindings),
            )
            if old != new
        )
        self._current = candidate
        self._history[self._key(candidate)] = candidate
        return Reload(changed=changed)

    def trusted(self, version: str) -> TrustedPolicy | None:
        """The trusted policy of a version this process has loaded, or ``None``."""
        return next(
            (kept.trusted for kept in self._history.values() if kept.trusted.version == version),
            None,
        )

    def registry(self, version: str) -> ModelRegistry | None:
        """The registry of a version this process has loaded, or ``None``."""
        return next(
            (kept.registry for kept in self._history.values() if kept.registry.version == version),
            None,
        )

    def pinned(self, versions: ConfigVersions, today: Snapshot | None = None) -> Snapshot | None:
        """The registry and trusted policy a run was pinned to, with today's bindings.

        ``today`` is the reading whose bindings to use, for a caller that has
        already taken one and must not mix two.

        ``None`` when this process never loaded those versions, after a restart
        for instance. The run then meets the gate with the configuration at
        hand, and the gate refuses a decision on other versions than the pinned
        ones (``gate.pin_blockers``). Bindings are not pinned: they describe the
        machine as it is now.
        """
        kept = self._history.get((versions.registry, versions.trusted_policy))
        if kept is None:
            return None
        return Snapshot(
            registry=kept.registry,
            trusted=kept.trusted,
            bindings=(today or self._current).bindings,
            digests=kept.digests,
        )
