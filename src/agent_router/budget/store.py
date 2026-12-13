"""Accounts and the usage log, kept together.

A step of an account and the event that records it are written in one
transaction. There is no reservation without its line in the log and no line
about a reservation that did not happen; two dispatches that ask at the same
moment are answered one after the other, each on what the other left.

The same transaction adds the event to the metric series
(``agent_router.telemetry.metrics``). The series are totals: they stay when old
runs are forgotten, so a counter never goes down.

The store is the router's own. Its file is in the state directory, which the
router's user owns alone, and nobody else can read or write it: the log names
people, tickets and amounts. A reader is always given a scope, and so is
whoever removes old records.
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import stat
import threading
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from ..config.documents import close, open_directory, ownership_problem
from ..contracts.base import utc
from ..contracts.telemetry import UsageEvent
from ..telemetry.metrics import Labels, after, samples
from .account import Account, BudgetRefused, NoAccount
from .sqlite_file import Examined, Unidentified, examine


class UsageStoreError(Exception):
    """The store cannot be used. Spending that cannot be recorded does not happen."""


@dataclass(frozen=True)
class Scope:
    """Whose records a reader may see: one tenant, and in it the given projects or all."""

    tenant: str
    projects: frozenset[str] | None = None

    def covers(self, tenant: str, project: str) -> bool:
        return tenant == self.tenant and (self.projects is None or project in self.projects)


@dataclass(frozen=True)
class Outcome:
    """What a step leaves: the account, the events to record, and a refusal to raise after."""

    account: Account
    events: tuple[UsageEvent, ...] = ()
    refused: BudgetRefused | None = None


Step = Callable[[Account], Outcome]
#: A new account and its first events, made once the store is the writer's (``create``).
Opening = Callable[[], tuple[Account, Sequence[UsageEvent]]]
#: Events of no account's step, made once the store is the writer's (``append``).
Made = Sequence[UsageEvent] | Callable[[], Sequence[UsageEvent]]


class UsageStore(Protocol):
    def create(self, run_id: str, opening: Opening) -> Account:
        """Keep a new account with its first events, or return the one the run already has.

        A run has one account for as long as its records are kept. Opening it
        again, after a restart for instance, resets nothing. ``opening`` makes
        them inside the transaction that keeps them, as a step is made
        (``change``): what it reads of the clock is read once the store is this
        writer's.
        """
        ...

    def change(self, run_id: str, step: Step) -> Outcome:
        """Apply a step to an account and record its events, as one transaction."""
        ...

    def append(self, events: Made) -> None:
        """Record events of no account's step; made inside the transaction when a callable."""
        ...

    def account(self, run_id: str) -> Account | None: ...

    def events(
        self,
        scope: Scope,
        *,
        run_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        occurred: bool = False,
    ) -> list[UsageEvent]:
        """The log as a reader may see it, oldest first, in a window by when each event was
        written; ``occurred``: by when what it records happened (``_occurred``)."""
        ...

    def histories(
        self,
        scope: Scope,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        as_of: datetime | None = None,
    ) -> list[UsageEvent]:
        """Whole runs: every event of the runs that were accepted in a period.

        A report is about runs, and a run's outcome and money are the sum of
        its whole history. A slice of events by time would show a run that
        ended in the period without what it cost before, and a charge that
        arrived in the period without the hold it replaces. So runs are chosen
        by when they were accepted (``since`` inclusive, ``until`` exclusive),
        and each comes with everything recorded about it up to ``as_of``, or up
        to now. A run's records have one order, the one they were written in,
        and the cut follows it: what is returned of a run is its history up to
        the first record at or after ``as_of``, so whatever an included record
        builds on is included too. Events of no run (a client's overhead) are
        chosen by their own time.

        A snapshot ``as_of`` a moment that has passed is the same whenever it is
        read: it waits for the writes under way, and a record is dated no earlier
        than its transaction began (``Budgets`` with a clock that does not go
        back). It is not read inside a write of the same store, which it would
        wait for (``UsageStoreError``).
        """
        ...

    def series(self, scope: Scope) -> list[tuple[str, Labels, Decimal]]:
        """The metric series as a reader may see them."""
        ...

    def ended(self, scope: Scope, before: datetime) -> list[str]:
        """The runs in a scope whose end was recorded before a moment, oldest first.

        In a file, a write: it brings the index of run ends up to the log. Made inside a write
        of this thread through the same object it joins it; through another object it is
        refused. A read this thread keeps open on the file, a snapshot or a cursor not read to
        its end, delays it in a database without a write-ahead log: finish it first.
        """
        ...

    def prune(self, scope: Scope, before: datetime) -> Pruned:
        """Forget the runs in a scope that ended before a moment, each with all of its records.

        A run that has not ended is kept whatever its age: its account is what
        bounds its spending. So is a run with money still open: a held amount
        nobody reported a charge for, or an estimate. Its account is where a
        later charge is put, and forgetting it would settle the bill by
        accident. Such a run goes when its amounts are closed (``reconcile``,
        or the operator's ``write_off``). The metric series are totals and
        stay. Nothing outside the scope is touched.
        """
        ...


@dataclass(frozen=True)
class Pruned:
    """What a pruning removed, and the ended runs it kept because money is still open."""

    events: int
    runs: int
    kept_open: tuple[str, ...] = ()


def _stamp(moment: datetime) -> str:
    """A moment as text that sorts as time does."""
    return utc(moment).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _end_key(moment: datetime) -> str:
    """A moment as text that sorts as time does in every year, for the index of run ends,
    which only this release writes: its year in four digits also before 1000, which
    ``strftime`` does not pad everywhere. The log keeps ``_stamp``, as the releases before
    wrote it."""
    moment = utc(moment)
    return f"{moment.year:04d}" + moment.strftime("-%m-%dT%H:%M:%S.%fZ")


def _instant(moment: datetime | None) -> datetime | None:
    """A moment a reader asked by, as an instant: every record is kept in UTC.

    Compared as it came, a moment in a zone of its own would be compared by
    its wall clock with another of the same zone.
    """
    return None if moment is None else utc(moment)


def _run_ended(event: UsageEvent) -> datetime:
    """When the run of a ``run_finished`` event ended: as its result says, or, for a record
    without it, when the log recorded its end; never after that (ADR 0029). Pruning and
    close-out go by it."""
    finished = getattr(event.event, "finished_at", None)
    return event.at if finished is None else min(utc(finished), event.at)


def _occurred(event: UsageEvent) -> datetime:
    """When what an event records happened, as its body says: an answer turned down when it
    was (``decided_at``), a run's end when the run ended (``_run_ended``); any other, and one
    that does not say, when it was written. Never after it was written (ADR 0029)."""
    if event.event.kind == "run_finished":
        return _run_ended(event)
    decided = getattr(event.event, "decided_at", None)
    return event.at if decided is None else min(utc(decided), event.at)


def _cohort(
    events: Sequence[UsageEvent],
    since: datetime | None,
    until: datetime | None,
    as_of: datetime | None,
) -> list[UsageEvent]:
    """Events of the runs accepted in a period, each run whole up to ``as_of``."""
    since, until, as_of = _instant(since), _instant(until), _instant(as_of)

    def within(moment: datetime) -> bool:
        return (since is None or moment >= since) and (until is None or moment < until)

    chosen = {
        event.run_id for event in events if event.event.kind == "run_accepted" and within(event.at)
    }
    # A run's history is cut once, at its first record that is not before the
    # moment asked for. Nothing after that point is taken, whatever its date:
    # a snapshot holds a record only together with everything written before it.
    cut: set[str] = set()
    history: list[UsageEvent] = []
    for event in events:
        if event.run_id is None:
            if within(event.at) and (as_of is None or event.at < as_of):
                history.append(event)
            continue
        if event.run_id not in chosen or event.run_id in cut:
            continue
        if as_of is not None and event.at >= as_of:
            cut.add(event.run_id)
            continue
        history.append(event)
    return history


#: A series as it is kept: its value and, for a gauge whose parts are current
#: only together, what it is a measurement of (``metrics.Sample.of``).
_Series = tuple[Decimal, str | None]


def _opened(run_id: str, opening: Opening) -> tuple[Account, Sequence[UsageEvent]]:
    """The account ``opening`` makes, which is the run's."""
    account, events = opening()
    if account.run_id != run_id or any(event.run_id != run_id for event in events):
        raise UsageStoreError("an account is opened with the events of its own run")
    return account, events


class MemoryUsageStore:
    """A store for one process: tests and synthetic runs.

    It keeps the promise the file keeps: a step, its events and their samples
    are there together or not at all. Everything is worked out first and
    published last.
    """

    def __init__(self) -> None:
        self._accounts: dict[str, Account] = {}
        self._events: list[UsageEvent] = []
        self._series: dict[tuple[str, Labels], _Series] = {}
        self._lock = threading.Lock()

    def _staged(self, events: Sequence[UsageEvent]) -> dict[tuple[str, Labels], _Series | None]:
        """What the series become with these events. Changes nothing."""
        staged: dict[tuple[str, Labels], _Series | None] = {}
        for event in events:
            for sample in samples(event):
                key = (sample.name, sample.labels)
                known = staged[key] if key in staged else self._series.get(key)
                staged[key] = after(known, sample)
        return staged

    def _publish(
        self, events: Sequence[UsageEvent], staged: dict[tuple[str, Labels], _Series | None]
    ) -> None:
        self._events.extend(events)
        for key, value in staged.items():
            if value is None:
                self._series.pop(key, None)
            else:
                self._series[key] = value

    def create(self, run_id: str, opening: Opening) -> Account:
        with self._lock:
            known = self._accounts.get(run_id)
            if known is not None:
                return known
            account, events = _opened(run_id, opening)
            staged = self._staged(events)
            self._accounts[account.run_id] = account
            self._publish(events, staged)
            return account

    def change(self, run_id: str, step: Step) -> Outcome:
        with self._lock:
            account = self._accounts.get(run_id)
            if account is None:
                raise NoAccount("the run has no account")
            outcome = step(account)
            staged = self._staged(outcome.events)
            self._accounts[run_id] = outcome.account
            self._publish(outcome.events, staged)
            return outcome

    def append(self, events: Made) -> None:
        with self._lock:
            made = events() if callable(events) else events
            self._publish(made, self._staged(made))

    def series(self, scope: Scope) -> list[tuple[str, Labels, Decimal]]:
        with self._lock:
            return [
                (name, labels, value)
                for (name, labels), (value, _) in self._series.items()
                if scope.covers(dict(labels)["tenant"], dict(labels)["project"])
            ]

    def ended(self, scope: Scope, before: datetime) -> list[str]:
        before = utc(before)
        with self._lock:
            return list(
                dict.fromkeys(
                    event.run_id
                    for event in self._events
                    if event.run_id is not None
                    and event.event.kind == "run_finished"
                    and _run_ended(event) < before
                    and scope.covers(event.tenant, event.project)
                )
            )

    def account(self, run_id: str) -> Account | None:
        with self._lock:
            return self._accounts.get(run_id)

    def events(
        self,
        scope: Scope,
        *,
        run_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        occurred: bool = False,
    ) -> list[UsageEvent]:
        since, until = _instant(since), _instant(until)
        when = _occurred if occurred else (lambda event: event.at)
        with self._lock:
            return [
                event
                for event in self._events
                if scope.covers(event.tenant, event.project)
                and (run_id is None or event.run_id == run_id)
                and (since is None or when(event) >= since)
                and (until is None or when(event) < until)
            ]

    def histories(
        self,
        scope: Scope,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        as_of: datetime | None = None,
    ) -> list[UsageEvent]:
        with self._lock:
            visible = [e for e in self._events if scope.covers(e.tenant, e.project)]
        return _cohort(visible, since, until, as_of)

    def prune(self, scope: Scope, before: datetime) -> Pruned:
        before = utc(before)
        with self._lock:
            ended = {
                event.run_id
                for event in self._events
                if event.run_id is not None
                and event.event.kind == "run_finished"
                and _run_ended(event) < before
                and scope.covers(event.tenant, event.project)
            }
            kept_open = {
                run_id
                for run_id in ended
                if (account := self._accounts.get(run_id)) is not None and account.outstanding
            }
            gone = ended - kept_open
            kept = [
                event
                for event in self._events
                if not (
                    event.run_id in gone
                    or (
                        event.run_id is None
                        and event.at < before
                        and scope.covers(event.tenant, event.project)
                    )
                )
            ]
            removed = len(self._events) - len(kept)
            self._events = kept
            for run_id in gone:
                self._accounts.pop(run_id, None)
            return Pruned(removed, len(gone), tuple(sorted(kept_open)))


#: The usage store of an installation, inside the state directory its bindings name.
USAGE_FILE = "usage.sqlite3"

#: The format of the file: its tables, the form of what is kept in them, and
#: what the digests kept in them are digests of. An account holds the digest of
#: the identity it was admitted for, of each dispatch record it was settled
#: with and of the result it ended with, and a later step is the same step
#: only by that digest. A release that serializes one of those records
#: differently can open an older file and replay nothing in it, so it raises
#: this number as surely as one that changes a table. It is not the version of
#: the contracts: an account and a series are the router's own records and no
#: contract. A file of another format is refused when it is opened, before
#: anything is read from it or written to it.
#:
#: 3: a timestamp is digested as its instant in UTC (in 2, as it was spelled),
#: and the file states whose it is (``APPLICATION``).
#: 4: the file also holds the ledger of runs (``agent_router.ledger``), so that a
#: dispatch's place in the budget and its record in the ledger are one transaction.
#: 5: when each run ended is kept apart, indexed (``run_ends``), so that a cutoff by age
#: reads no more than it selects. A file of format 4 is brought to 5 as it is opened
#: (``_ENDS``): nothing in it changes but the tables, indexes and trigger it is given.
FORMAT = 5

#: The format this release converts in place as it opens it (``_ENDS``).
_CONVERTIBLE = 4

#: What a usage store says it is, in SQLite's ``application_id``: "ARTU". A new
#: file is given it with its format. A file that names another application is
#: not the router's to initialize, however empty it is.
APPLICATION = 0x41525455

#: The first format that states the application. Files of the formats before
#: it are known by their format alone.
_IDENTIFIED = 3

_SCHEMA = (
    "CREATE TABLE accounts ("
    " run_id TEXT PRIMARY KEY, tenant TEXT NOT NULL, project TEXT NOT NULL, state TEXT NOT NULL)",
    "CREATE TABLE events ("
    " seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, tenant TEXT NOT NULL,"
    " project TEXT NOT NULL, run_id TEXT, kind TEXT NOT NULL, body TEXT NOT NULL)",
    "CREATE INDEX events_by_tenant ON events (tenant, at)",
    "CREATE INDEX events_by_run ON events (run_id)",
    "CREATE TABLE series ("
    " name TEXT NOT NULL, labels TEXT NOT NULL, tenant TEXT NOT NULL, project TEXT NOT NULL,"
    " value TEXT NOT NULL, measures TEXT, PRIMARY KEY (name, labels))",
    # The ledger of runs (``agent_router.ledger.store``): one row per run with
    # everything a later supervisor needs, and what the router keeps beside it.
    "CREATE TABLE runs ("
    " run_id TEXT PRIMARY KEY, seq INTEGER NOT NULL UNIQUE, tenant TEXT NOT NULL,"
    " principal TEXT NOT NULL, idempotency_key TEXT NOT NULL, state TEXT NOT NULL,"
    " body TEXT NOT NULL, UNIQUE (tenant, principal, idempotency_key))",
    "CREATE INDEX runs_by_state ON runs (state, seq)",
    "CREATE TABLE run_notes ("
    " run_id TEXT NOT NULL REFERENCES runs (run_id), name TEXT NOT NULL, body TEXT NOT NULL,"
    " PRIMARY KEY (run_id, name))",
    "CREATE TABLE children ("
    " run_id TEXT NOT NULL REFERENCES runs (run_id), agent_run_id TEXT NOT NULL,"
    " pid INTEGER NOT NULL, started TEXT NOT NULL, PRIMARY KEY (run_id, agent_run_id))",
    "CREATE TABLE artifacts ("
    " run_id TEXT NOT NULL REFERENCES runs (run_id), name TEXT NOT NULL, kind TEXT NOT NULL,"
    " digest TEXT NOT NULL, size INTEGER NOT NULL, base_revision TEXT, head_revision TEXT,"
    " PRIMARY KEY (run_id, name))",
    "CREATE TABLE documents ("
    " document TEXT NOT NULL, version TEXT NOT NULL, digest TEXT NOT NULL, body BLOB NOT NULL,"
    " PRIMARY KEY (document, version))",
    # Which opening of the ledger may write: the last one (``LedgerStore.open``).
    "CREATE TABLE holder (one INTEGER PRIMARY KEY CHECK (one = 1), generation INTEGER NOT NULL)",
    "INSERT INTO holder (one, generation) VALUES (1, 0)",
)

#: When each run ended (``_run_ended``), one row for each ``run_finished`` event of the log,
#: under its ``seq``, and up to which event the log was read for them
#: (``SqliteUsageStore._index_ends``). An event deleted takes its row with it, whichever
#: process or release deletes it. Format 5; what a file of format 4 is given as it is
#: opened, with nothing read yet.
_ENDS = (
    "CREATE TABLE run_ends ("
    " seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, tenant TEXT NOT NULL,"
    " project TEXT NOT NULL, ended_at TEXT NOT NULL)",
    "CREATE INDEX run_ends_by_tenant ON run_ends (tenant, ended_at)",
    "CREATE INDEX run_ends_by_project ON run_ends (tenant, project, ended_at)",
    "CREATE TABLE run_ends_read (one INTEGER PRIMARY KEY CHECK (one = 1), seq INTEGER NOT NULL)",
    "INSERT INTO run_ends_read (one, seq) VALUES (1, 0)",
    "CREATE TRIGGER run_ends_forgotten AFTER DELETE ON events WHEN old.kind = 'run_finished'"
    " BEGIN DELETE FROM run_ends WHERE seq = old.seq; END",
)


#: The files each thread is writing, whichever store object it writes them through: a snapshot of
#: one is not read inside its write (``histories``).
_WRITTEN = threading.local()


def _written() -> set[str]:
    found: set[str] | None = getattr(_WRITTEN, "files", None)
    if found is None:
        found = _WRITTEN.files = set()
    return found


class SqliteUsageStore:
    """The store as one SQLite file in the router's state directory.

    Every write is one ``BEGIN IMMEDIATE`` transaction, so writers in one
    process or in several take turns, and a crash leaves the state before the
    step or after it. The ledger of TCD-69 may take the two tables into its own
    database; the steps and their atomicity stay.

    The file says what it is and which format it is in (``APPLICATION`` and
    ``FORMAT``, kept as SQLite's ``application_id`` and ``user_version``). A
    file with nothing in it that names no application is given this release's.
    A usage store of another format, a file that holds anything without saying
    which format it is, and a file that says it is another application's are
    refused and left as they are. Nothing else is converted here and nothing is
    guessed: the file holds money that is still open, and a release that
    cannot read it must not write to it either. A file of format 4 is brought
    to 5 in the transaction that opens it, which only adds the index of run
    ends (``_ENDS``); its records stay as they are.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        #: The transaction this thread is in, if any (``transaction``).
        self._active = threading.local()
        # Before SQLite sees the file. It brings a database up to date as it
        # opens it (a write-ahead log is replayed and removed, a journal a
        # crash left is rolled back), which is a change to a file that is then
        # refused. So the file is read as bytes first, with every first page
        # its log and its journal hold, and SQLite opens it only when each of
        # those states is this release's or nothing at all.
        found = self._own()
        for state in found.states:
            self._judge(state.application, state.version, state.objects)
        if not found.writable:
            # Said after what the file is: a store of another release, or a
            # file that is somebody else's, is refused as that, with what to
            # do about it, also when it came back from a backup read-only.
            # And said now, not at the first amount the store has to hold.
            raise UsageStoreError("the usage store cannot be opened for writing")
        with self._writing() as db:
            # And again as SQLite reads it, in the transaction that would
            # initialize it: another process of the router may have done so
            # in between.
            (application,) = db.execute("PRAGMA application_id").fetchone()
            (version,) = db.execute("PRAGMA user_version").fetchone()
            (objects,) = db.execute("SELECT count(*) FROM sqlite_master").fetchone()
            if self._judge(application, version, objects > 0):
                for statement in (*_SCHEMA, *_ENDS):
                    db.execute(statement)
                db.execute(f"PRAGMA application_id = {APPLICATION}")
                db.execute(f"PRAGMA user_version = {FORMAT}")
            elif version == _CONVERTIBLE:
                # Format 4 to 5, as the file is opened and in one transaction with the check:
                # the index of run ends, read from the log at its first use (``_index_ends``).
                for statement in _ENDS:
                    db.execute(statement)
                db.execute(f"PRAGMA user_version = {FORMAT}")

    @staticmethod
    def _foreign(why: str) -> UsageStoreError:
        return UsageStoreError(
            f"the file is not a usage store: {why}. It was not changed; move it away or "
            "name another state directory"
        )

    @classmethod
    def _judge(cls, application: int, version: int, objects: bool) -> bool:
        """Whether a database that says this of itself is new. False: it is this release's.

        A file with anything at all in it is somebody's: a table, an index, a
        view. Only one with no object of any name, no format and no
        application is new. Everything that is neither new nor this release's
        raises ``UsageStoreError``, with what its owner can do about it.
        """
        if (application, version, objects) == (0, 0, False):
            return True
        if (application, objects) == (APPLICATION, True) and version in (FORMAT, _CONVERTIBLE):
            return False
        if (application, version) != (APPLICATION, FORMAT) and (
            application == APPLICATION or (application == 0 and version < _IDENTIFIED)
        ):
            # A usage store of another release, or a file that says nothing
            # about itself: the formats before 3 did not name the application.
            raise UsageStoreError(
                f"the usage store is of format {version} and this release reads format "
                f"{FORMAT}: open it with the release that wrote it and settle or write "
                "off what is open there, then move the file away to start a new one"
            )
        raise cls._foreign(
            f"it states SQLite application id {application} and format {version}"
            + ("" if objects else " and holds nothing")
        )

    def _own(self) -> Examined:
        """The state directory and the file are the router's alone, or the store is refused.

        Returns what the file says it is (``sqlite_file.examine``), read
        before SQLite opens it.

        The state directory is there: the router made it, or found it, when it
        accepted its configuration (ADR 0009), and nothing is made here but the
        file. SQLite would create that readable by whoever the umask allows, so
        it is created first, and its entry is flushed. A file that is already
        there, restored from a backup for instance, is refused when anybody
        but its owner can read it: the log names people, tickets and amounts,
        and the scope a reader is given means nothing to ``cat``. The
        directory is what makes the check hold afterwards: nobody else can put
        another file in the name's place.

        This process opens no descriptor of the file, here or anywhere. Its
        SQLite connections hold their locks on the file as locks of the
        process, and the system drops all of them when the process closes any
        descriptor of it: a second store opened beside a transaction in
        progress would take the writer's lock away. The file is looked at by
        name, and made and read by another process.
        """
        try:
            directory = open_directory(self._path.parent)
        except OSError:
            raise UsageStoreError("the state directory is missing or unreadable") from None
        try:
            try:
                reason = ownership_problem(os.fstat(directory))
                if reason is not None:
                    raise UsageStoreError(f"the state directory is {reason}")
                # What is there is the router's before anything reads it, and
                # what is there afterwards is what was read or made.
                self._mine(directory, there=False)
                found = examine(directory, self._path.name, create=True)
                self._mine(directory, there=True)
                os.fsync(directory)
            except Unidentified as unknown:
                raise self._foreign(str(unknown)) from None
            except OSError:
                raise UsageStoreError("the usage store cannot be opened") from None
            return found
        finally:
            close(directory)

    def _mine(self, directory: int, *, there: bool) -> None:
        """Refuse a file in the store's place that is not a file of the router's own.

        Raises ``OSError`` for what cannot be looked at, for a link, and for
        a file that has to be ``there`` and is not.
        """
        try:
            status = os.stat(self._path.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if there:
                raise
            return
        if stat.S_ISLNK(status.st_mode):
            raise OSError("the usage store is a link")
        if not stat.S_ISREG(status.st_mode):
            raise UsageStoreError("the usage store is not a regular file")
        reason = ownership_problem(status)
        if reason is not None:
            raise UsageStoreError(f"the usage store is {reason}")
        if stat.S_IMODE(status.st_mode) & 0o077:
            raise UsageStoreError("the usage store is readable by others than its owner")

    @contextlib.contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        try:
            db = sqlite3.connect(self._path, timeout=30, isolation_level=None)
        except sqlite3.Error:
            raise UsageStoreError("the usage store cannot be opened") from None
        try:
            # A commit is on disk when it returns: what was held is held after a power loss.
            db.execute("PRAGMA synchronous = FULL")
            yield db
        except sqlite3.Error:
            raise UsageStoreError("the usage store cannot be read or written") from None
        finally:
            db.close()

    @contextlib.contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        with self._open() as db:
            db.execute("BEGIN IMMEDIATE")
            self._active.db = db
            file = os.path.realpath(self._path)
            _written().add(file)
            try:
                yield db
            except BaseException:
                db.execute("ROLLBACK")
                raise
            finally:
                self._active.db = None
                _written().discard(file)
            db.execute("COMMIT")

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """One write transaction of the file, or the one this thread is already in.

        For the ledger, which keeps its tables in this file: what it records
        inside a step of an account (``Budgets.reserve`` and ``settle`` with
        ``joined``) commits or rolls back with the step.
        """
        db: sqlite3.Connection | None = getattr(self._active, "db", None)
        if db is not None:
            yield db
            return
        with self._writing() as db:
            yield db

    @contextlib.contextmanager
    def reading(self) -> Iterator[sqlite3.Connection]:
        """A connection for reading, or the transaction this thread is in."""
        db: sqlite3.Connection | None = getattr(self._active, "db", None)
        if db is not None:
            yield db
            return
        with self._open() as db:
            yield db

    @staticmethod
    def _record(db: sqlite3.Connection, events: Sequence[UsageEvent]) -> None:
        db.executemany(
            "INSERT INTO events (at, tenant, project, run_id, kind, body) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    _stamp(event.at),
                    event.tenant,
                    event.project,
                    event.run_id,
                    event.event.kind,
                    event.canonical_json(),
                )
                for event in events
            ],
        )
        for event in events:
            for sample in samples(event):
                key = (sample.name, json.dumps(sample.labels, separators=(",", ":")))
                row = db.execute(
                    "SELECT value, measures FROM series WHERE name = ? AND labels = ?", key
                ).fetchone()
                series = after(None if row is None else (Decimal(row[0]), row[1]), sample)
                if series is None:
                    db.execute("DELETE FROM series WHERE name = ? AND labels = ?", key)
                    continue
                db.execute(
                    "INSERT INTO series (name, labels, tenant, project, value, measures) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT (name, labels) DO UPDATE "
                    "SET value = excluded.value, measures = excluded.measures",
                    (*key, event.tenant, event.project, str(series[0]), series[1]),
                )

    @staticmethod
    def _account(db: sqlite3.Connection, run_id: str) -> Account | None:
        row = db.execute("SELECT state FROM accounts WHERE run_id = ?", (run_id,)).fetchone()
        return None if row is None else Account.parse(row[0])

    def create(self, run_id: str, opening: Opening) -> Account:
        with self._writing() as db:
            known = self._account(db, run_id)
            if known is not None:
                return known
            account, events = _opened(run_id, opening)
            db.execute(
                "INSERT INTO accounts (run_id, tenant, project, state) VALUES (?, ?, ?, ?)",
                (account.run_id, account.tenant, account.project, account.canonical_json()),
            )
            self._record(db, events)
            return account

    def change(self, run_id: str, step: Step) -> Outcome:
        with self._writing() as db:
            account = self._account(db, run_id)
            if account is None:
                raise NoAccount("the run has no account")
            outcome = step(account)
            db.execute(
                "UPDATE accounts SET state = ? WHERE run_id = ?",
                (outcome.account.canonical_json(), run_id),
            )
            self._record(db, outcome.events)
            return outcome

    def append(self, events: Made) -> None:
        with self._writing() as db:
            self._record(db, events() if callable(events) else events)

    def account(self, run_id: str) -> Account | None:
        with self._open() as db:
            return self._account(db, run_id)

    @staticmethod
    def _scoped(scope: Scope) -> tuple[list[str], list[str]]:
        """The clauses and values that keep a query inside a scope."""
        clauses, values = ["tenant = ?"], [scope.tenant]
        if scope.projects is not None:
            marks = ", ".join("?" for _ in scope.projects)
            clauses.append(f"project IN ({marks})")
            values.extend(sorted(scope.projects))
        return clauses, values

    def events(
        self,
        scope: Scope,
        *,
        run_id: str | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        occurred: bool = False,
    ) -> list[UsageEvent]:
        clauses, values = self._scoped(scope)
        # By when what it records happened, an event is in the window only if it was written
        # at its start or after (``_occurred``): the end of the window is decided by its body,
        # and so is its start when the time key of the log would not sort it (a year before
        # 1000, which ``_stamp`` writes in fewer digits).
        early = occurred and since is not None and utc(since).year < 1000
        for clause, value in (
            ("run_id = ?", run_id),
            ("at >= ?", None if since is None or early else _stamp(since)),
            ("at < ?", None if until is None or occurred else _stamp(until)),
        ):
            if value is not None:
                clauses.append(clause)
                values.append(value)
        query = f"SELECT body FROM events WHERE {' AND '.join(clauses)} ORDER BY seq"  # noqa: S608
        with self._open() as db:
            found = [UsageEvent.parse(body) for (body,) in db.execute(query, values)]
        if not occurred:
            return found
        since, until = _instant(since), _instant(until)
        return [
            event
            for event in found
            if (since is None or _occurred(event) >= since)
            and (until is None or _occurred(event) < until)
        ]

    def histories(
        self,
        scope: Scope,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
        as_of: datetime | None = None,
    ) -> list[UsageEvent]:
        clauses, values = self._scoped(scope)
        query = f"SELECT body FROM events WHERE {' AND '.join(clauses)} ORDER BY seq"  # noqa: S608
        if as_of is not None:
            if os.path.realpath(self._path) in _written():
                # It would wait for the write this thread is in, through this object or another
                # of the same file, which waits for it.
                raise UsageStoreError("a snapshot is not read inside a write of the same store")
            # A snapshot waits for the writes under way: each that began before it is read
            # whole, and each that begins after is dated after it (``Budgets._dated``).
            with self._writing():
                pass
        with self._open() as db:
            visible = [UsageEvent.parse(body) for (body,) in db.execute(query, values)]
        return _cohort(visible, since, until, as_of)

    def series(self, scope: Scope) -> list[tuple[str, Labels, Decimal]]:
        clauses, values = self._scoped(scope)
        query = f"SELECT name, labels, value FROM series WHERE {' AND '.join(clauses)}"  # noqa: S608
        with self._open() as db:
            return [
                (name, tuple((key, item) for key, item in json.loads(labels)), Decimal(value))
                for name, labels, value in db.execute(query, values)
            ]

    @staticmethod
    def _index_ends(db: sqlite3.Connection) -> None:
        """Bring the index of run ends up to the log: each ``run_finished`` event written
        since it was last read, by whichever process or release, gives a row of its run's
        end (``_run_ended``) under its place in the log. Only those events are read."""
        (read,) = db.execute("SELECT seq FROM run_ends_read WHERE one = 1").fetchone()
        rows = db.execute(
            "SELECT seq, body FROM events WHERE seq > ? AND kind = 'run_finished' "
            "AND run_id IS NOT NULL ORDER BY seq",
            (read,),
        ).fetchall()
        for seq, body in rows:
            event = UsageEvent.parse(body)
            db.execute(
                "INSERT INTO run_ends (seq, run_id, tenant, project, ended_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (seq, event.run_id, event.tenant, event.project, _end_key(_run_ended(event))),
            )
        (last,) = db.execute("SELECT coalesce(max(seq), 0) FROM events").fetchone()
        db.execute("UPDATE run_ends_read SET seq = max(seq, ?) WHERE one = 1", (last,))

    @staticmethod
    def _ends_before(scope: Scope) -> tuple[str, list[str]]:
        """The query of the runs in a scope that ended before a moment, its last value.

        By when each run ended (``_run_ended``), which its event says: the time of a record is
        when the log was written, and a run's end may be written days after it. A run comes
        where its first end before the moment is in the log, as the log itself was read.
        """
        clauses, values = SqliteUsageStore._scoped(scope)
        # Each scope seeks its own ends by time, whatever the planner's statistics say.
        index = "run_ends_by_tenant" if scope.projects is None else "run_ends_by_project"
        query = (
            f"SELECT run_id FROM run_ends INDEXED BY {index} "  # noqa: S608
            f"WHERE {' AND '.join(clauses)} "
            "AND ended_at < ? GROUP BY run_id ORDER BY min(seq)"
        )
        return query, values

    @staticmethod
    def _ended(db: sqlite3.Connection, scope: Scope, before: datetime) -> list[str]:
        query, values = SqliteUsageStore._ends_before(scope)
        return [run_id for (run_id,) in db.execute(query, (*values, _end_key(before)))]

    def ended(self, scope: Scope, before: datetime) -> list[str]:
        # A write: the index is brought up to the log first (``_index_ends``), in the
        # transaction this thread is in through this object, if it is in one. Through another
        # object of the same file, it would wait for that write, which waits for it.
        if getattr(self._active, "db", None) is None and (
            os.path.realpath(self._path) in _written()
        ):
            raise UsageStoreError("a cutoff is not made inside a write of the same store")
        with self.transaction() as db:
            self._index_ends(db)
            return self._ended(db, scope, before)

    def prune(self, scope: Scope, before: datetime) -> Pruned:
        moment = _stamp(before)
        clauses, values = self._scoped(scope)
        inside = " AND ".join(clauses)
        with self._writing() as db:
            self._index_ends(db)
            ended = self._ended(db, scope, before)
            kept_open = sorted(
                run_id
                for run_id in ended
                if (account := self._account(db, run_id)) is not None and account.outstanding
            )
            gone = [run_id for run_id in ended if run_id not in set(kept_open)]
            removed = 0
            for run_id in gone:
                db.execute("DELETE FROM accounts WHERE run_id = ?", (run_id,))
                removed += db.execute("DELETE FROM events WHERE run_id = ?", (run_id,)).rowcount
            removed += db.execute(
                f"DELETE FROM events WHERE {inside} AND run_id IS NULL AND at < ?",  # noqa: S608
                (*values, moment),
            ).rowcount
            return Pruned(removed, len(gone), tuple(kept_open))
