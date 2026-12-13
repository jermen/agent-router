"""The ledger of runs, kept in the router's SQLite file.

The rules are the reference ledger's (``contracts.lifecycle.ReferenceLedger``),
not a second copy of them: every operation loads the runs it is about from the
file, inside one ``BEGIN IMMEDIATE`` transaction, lets the reference ledger do
the operation on them, and writes back what changed. A refusal raises before
anything is written, and the transaction is rolled back, so it writes nothing.
The scenarios of the contracts (``fixtures/v1/scenarios``) run against this
store as well, the ones that close and reopen it included.

The file is the usage store's (``budget.store``, format 4). A dispatch is
recorded in the ledger in the transaction that gives it its place in the
budget, and its end in the one that settles it (``Recorded``): after a crash
there is never a hold without its dispatch, or a dispatch without its hold.

Beside each run the store keeps what the supervisor needs and the contracts do
not carry: notes (the pin a run was accepted under, its workspace), the
process of each dispatch that was started (so a supervisor that took over can
end what its predecessor left), the artifacts by digest, and the documents of
the configuration versions runs were pinned to.

Only the last opening may write. ``open`` takes the store over: the ledger an
earlier opening returned is refused from then on, as the reference store cuts
off the ledger of a process that is gone. Between processes the supervisor's
lock decides who opens (ADR 0001); within one, this does.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from ..budget.account import Account
from ..budget.service import Budgets, Reservation
from ..budget.store import SqliteUsageStore
from ..contracts.api import (
    TERMINAL_STATES,
    CancelResponse,
    ErrorCode,
    ProgressEvent,
    RunState,
    RunStatus,
    SubmitResponse,
)
from ..contracts.identity import ConfigVersions, RunIdentity
from ..contracts.lifecycle import (
    ActionState,
    Authority,
    Caller,
    LedgerError,
    LedgerRefused,
    LedgerTakenOver,
    Probe,
    ProbeResult,
    ReferenceLedger,
    Resolver,
    _Run,
    _State,
)
from ..contracts.result import ActionKey, GateDecision, RejectedAnswer, TaskResult
from ..contracts.review import ReviewResult
from ..contracts.run import AgentRun, NormalizedError
from ..contracts.task import TaskRequest

#: The versions new runs are recorded with: fixed, or asked at each submission.
Versions = ConfigVersions | Callable[[], ConfigVersions]


def _encode(run: _Run) -> str:
    """One run as the text of its row. Every field the reference ledger keeps, in order."""
    return json.dumps(
        {
            "identity": run.identity.model_dump(mode="json"),
            "request": run.request.model_dump(mode="json"),
            "state": run.state.value,
            "updated_at": run.updated_at.isoformat(),
            "cancel_requested": run.cancel_requested,
            "result": None if run.result is None else run.result.model_dump(mode="json"),
            "result_expires_at": (
                None if run.result_expires_at is None else run.result_expires_at.isoformat()
            ),
            "progress": [event.model_dump(mode="json") for event in run.progress],
            "actions": [[key, revision, state] for (key, revision), state in run.actions.items()],
            "agent_runs": [
                agent_run.model_dump(mode="json") for agent_run in run.agent_runs.values()
            ],
            "gate": None if run.gate is None else run.gate.model_dump(mode="json"),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )


def _decode(body: str) -> _Run:
    data: dict[str, Any] = json.loads(body)
    expires = data["result_expires_at"]
    return _Run(
        identity=RunIdentity.parse(data["identity"]),
        request=TaskRequest.parse(data["request"]),
        state=RunState(data["state"]),
        updated_at=datetime.fromisoformat(data["updated_at"]),
        cancel_requested=data["cancel_requested"],
        # Checked whole when it was kept: read by the rules it was decided under.
        result=None if data["result"] is None else TaskResult.recorded(data["result"]),
        result_expires_at=None if expires is None else datetime.fromisoformat(expires),
        progress=[ProgressEvent.parse(event) for event in data["progress"]],
        actions={(key, revision): state for key, revision, state in data["actions"]},
        agent_runs={
            agent_run["agent_run_id"]: AgentRun.parse(agent_run) for agent_run in data["agent_runs"]
        },
        gate=None if data["gate"] is None else GateDecision.parse(data["gate"]),
    )


@dataclass(frozen=True)
class Child:
    """The process of a dispatch that was started: what a supervisor that took over ends."""

    run_id: str
    agent_run_id: str
    pid: int
    #: When the process started, as the system counts (``/proc/<pid>/stat``, field 22):
    #: a number that was reused for another process does not have it.
    started: str


@dataclass(frozen=True)
class Artifact:
    """Something a run produced, by digest, bound to the run and the revisions it is about."""

    run_id: str
    name: str
    kind: str
    digest: str
    size: int
    base_revision: str | None = None
    head_revision: str | None = None


class SqliteStore:
    """``LedgerStore`` over the router's SQLite file."""

    def __init__(
        self,
        file: SqliteUsageStore,
        authority: Authority,
        versions: Versions,
        resolve: Resolver,
        retention: timedelta = timedelta(days=7),
    ) -> None:
        self._file = file
        self._world = (authority, versions, resolve, retention)

    @property
    def file(self) -> SqliteUsageStore:
        return self._file

    def open(self) -> SqliteLedger:
        """Take the store over. A ledger an earlier ``open`` returned may not write any more."""
        with self._file.transaction() as db:
            db.execute("UPDATE holder SET generation = generation + 1 WHERE one = 1")
            (generation,) = db.execute("SELECT generation FROM holder WHERE one = 1").fetchone()
        return SqliteLedger(self._file, *self._world, generation=generation)


log = logging.getLogger(__name__)

#: The reviews a run recorded, one note each (``review/<agent_run_id>``).
REVIEW_NOTE = "review/"
#: The answers of a run's dispatches the router did not take, one note each
#: (``rejected/<agent_run_id>``, ADR 0029): what the run's result says of them, written before
#: the usage log's event, which is made again from it until the log has it.
REJECTED_NOTE = "rejected/"
#: Where the run's commits go, as it was accepted (``config.repository.GitDirectory``): kept
#: with the run when it is made, in the same transaction, and never changed.
REPOSITORY_NOTE = "repository"
#: The root of the checkout the run was accepted for, and which directory it was
#: (``config.repository.GitDirectory``): the only working tree its patch is written into
#: (ADR 0023). Kept with the run when it is made, like ``REPOSITORY_NOTE``.
WORKTREE_NOTE = "worktree"


def _reviews(db: sqlite3.Connection, run_id: str) -> tuple[ReviewResult, ...]:
    """The reviews kept beside a run. A note that is not one is no review."""
    found = []
    for (body,) in db.execute(
        "SELECT body FROM run_notes WHERE run_id = ? AND substr(name, 1, ?) = ?",
        (run_id, len(REVIEW_NOTE), REVIEW_NOTE),
    ).fetchall():
        try:
            found.append(ReviewResult.parse(str(body)))
        except ValueError:
            log.warning("run %s: a review note is not a review", run_id)
    return tuple(found)


def _rejected(db: sqlite3.Connection, run_id: str) -> tuple[RejectedAnswer, ...]:
    """The answers of a run the router did not take, kept beside it. A note that is not one is
    none."""
    found = []
    for (body,) in db.execute(
        "SELECT body FROM run_notes WHERE run_id = ? AND substr(name, 1, ?) = ? ORDER BY name",
        (run_id, len(REJECTED_NOTE), REJECTED_NOTE),
    ).fetchall():
        try:
            found.append(RejectedAnswer.parse(str(body)))
        except ValueError:
            log.warning("run %s: a rejection note is not one", run_id)
    return tuple(found)


class SqliteLedger:
    """``Ledger`` over the router's SQLite file: the reference rules on rows of the file."""

    def __init__(
        self,
        file: SqliteUsageStore,
        authority: Authority,
        versions: Versions,
        resolve: Resolver,
        retention: timedelta,
        *,
        generation: int,
    ) -> None:
        self._file = file
        self._authority = authority
        self._versions = versions
        self._resolve = resolve
        self._retention = retention
        self._generation = generation

    # --- the transaction and the rows -------------------------------------------------------

    @contextmanager
    def _writing(self) -> Iterator[sqlite3.Connection]:
        with self._file.transaction() as db:
            row = db.execute("SELECT generation FROM holder WHERE one = 1").fetchone()
            if row is None or row[0] != self._generation:
                raise LedgerTakenOver(
                    ErrorCode.INTERNAL, "another opening of the store has taken it over"
                )
            yield db

    def holds(self) -> bool:
        """Whether this opening of the store still holds it: no later ``open`` took it over. A
        run this one reads may be another's (``LedgerTakenOver``)."""
        with self._file.reading() as db:
            row = db.execute("SELECT generation FROM holder WHERE one = 1").fetchone()
        return row is not None and row[0] == self._generation

    @contextmanager
    def held(self) -> Iterator[None]:
        """While this opening holds the store: a later ``open`` waits until it ends to take it
        over. It is the store's write transaction, for something short done outside it that is
        this opening's only while it holds the store. Raises ``LedgerTakenOver`` if another
        opening already took it over. What is done inside must not open the same store again
        on this thread: that ``open`` joins the transaction, and takes the store over in it."""
        with self._writing():
            yield

    @staticmethod
    def _load(db: sqlite3.Connection, query: str, values: tuple[object, ...]) -> dict[str, str]:
        return {run_id: body for run_id, body in db.execute(query, values)}

    def _versions_now(self) -> ConfigVersions:
        versions = self._versions
        return versions if isinstance(versions, ConfigVersions) else versions()

    def _apply[T](
        self,
        db: sqlite3.Connection,
        loaded: Mapping[str, str],
        operation: Callable[[ReferenceLedger], T],
        *,
        keys: Mapping[tuple[str, str, str], str] | None = None,
        versions: ConfigVersions | None = None,
        authority: Authority | None = None,
    ) -> T:
        """Do one operation of the reference ledger on the given rows and write back the changes."""
        state = _State(
            runs={run_id: _decode(body) for run_id, body in loaded.items()},
            keys=dict(keys or {}),
        )
        reference = ReferenceLedger(
            self._authority if authority is None else authority,
            versions if versions is not None else self._versions_now(),
            self._resolve,
            retention=self._retention,
            state=state,
            reviews=lambda run_id: _reviews(db, run_id),
            rejected=lambda run_id: _rejected(db, run_id),
        )
        answer = operation(reference)
        for run_id, run in state.runs.items():
            body = _encode(run)
            if run_id not in loaded:
                principal = run.identity.principal
                (seq,) = db.execute("SELECT coalesce(max(seq), 0) + 1 FROM runs").fetchone()
                db.execute(
                    "INSERT INTO runs"
                    " (run_id, seq, tenant, principal, idempotency_key, state, body)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        seq,
                        principal.tenant,
                        principal.id,
                        run.identity.idempotency_key,
                        run.state.value,
                        body,
                    ),
                )
            elif body != loaded[run_id]:
                db.execute(
                    "UPDATE runs SET state = ?, body = ? WHERE run_id = ?",
                    (run.state.value, body, run_id),
                )
        return answer

    def _one[T](self, run_id: str, operation: Callable[[ReferenceLedger], T]) -> T:
        """An operation on one run, which must be in the store."""
        with self._writing() as db:
            loaded = self._load(db, "SELECT run_id, body FROM runs WHERE run_id = ?", (run_id,))
            if not loaded:
                raise LedgerError(ErrorCode.NOT_FOUND, "no such run")
            return self._apply(db, loaded, operation)

    def _asked[T](
        self, caller: Caller, run_id: str, operation: Callable[[ReferenceLedger], T]
    ) -> T:
        """An operation of the task interface: a missing run is the caller's ``not_found``."""
        with self._writing() as db:
            loaded = self._load(db, "SELECT run_id, body FROM runs WHERE run_id = ?", (run_id,))
            return self._apply(db, loaded, operation)

    # --- the task interface ----------------------------------------------------------------------

    def submit(
        self,
        caller: Caller,
        request: TaskRequest,
        now: datetime,
        *,
        versions: ConfigVersions | None = None,
        authority: Authority | None = None,
        notes: Mapping[str, str] | None = None,
        accepted: Callable[[], None] | None = None,
    ) -> SubmitResponse:
        """Accept a request, or answer with the run its key already has.

        ``versions`` and ``authority`` are those of the configuration the
        request was authorized under (``RunConfiguration.versions`` and
        ``authority``), when the caller pinned it itself: a supervisor serves
        every project of its principal. Otherwise the store's. ``notes`` are
        kept with a run this call makes, in the same transaction; a run the key
        already has keeps the notes it was made with, and is the answer only
        while those of them given here say the same. ``accepted`` is called
        for a run this call makes, in the same transaction, before it is
        committed: what it raises, the run is not made.
        """
        if any(name.startswith(REJECTED_NOTE) for name in notes or {}):
            # Only ``turned_down`` writes such a note, with what the run's watchers are told.
            raise LedgerError(ErrorCode.INTERNAL, "an answer turned down is kept with its word")
        principal = caller.principal
        key = (principal.tenant, principal.id, request.idempotency_key)
        with self._writing() as db:
            loaded = self._load(
                db,
                "SELECT run_id, body FROM runs"
                " WHERE tenant = ? AND principal = ? AND idempotency_key = ?",
                key,
            )
            keys = dict.fromkeys([key], next(iter(loaded))) if loaded else {}
            answer = self._apply(
                db,
                loaded,
                lambda ledger: ledger.submit(caller, request, now),
                keys=keys,
                versions=versions,
                authority=authority,
            )
            if answer.created:
                if accepted is not None:
                    accepted()
                db.executemany(
                    "INSERT INTO run_notes (run_id, name, body) VALUES (?, ?, ?)",
                    [(answer.run_id, name, body) for name, body in (notes or {}).items()],
                )
            elif notes:
                # The run is the answer only where the request leads where it led: a note it
                # was made with (where its commits go) that says otherwise today is another run.
                kept = dict(
                    db.execute(
                        "SELECT name, body FROM run_notes WHERE run_id = ?", (answer.run_id,)
                    ).fetchall()
                )
                if any(kept.get(name, body) != body for name, body in notes.items()):
                    raise LedgerError(
                        ErrorCode.PROJECT_NOT_AUTHORIZED,
                        "the run this idempotency key names was accepted for another "
                        "repository than the request leads to now",
                    )
            return answer

    def names(self, caller: Caller, idempotency_key: str) -> bool:
        """Whether the caller's key already names a run: a request with it is answered with
        that run (``submit``), whose pin stays its own."""
        principal = caller.principal
        with self._file.reading() as db:
            found = db.execute(
                "SELECT 1 FROM runs WHERE tenant = ? AND principal = ? AND idempotency_key = ?",
                (principal.tenant, principal.id, idempotency_key),
            ).fetchone()
        return found is not None

    def status(self, caller: Caller, run_id: str, now: datetime) -> RunStatus:
        return self._asked(caller, run_id, lambda ledger: ledger.status(caller, run_id, now))

    def result(self, caller: Caller, run_id: str, now: datetime) -> TaskResult:
        return self._asked(caller, run_id, lambda ledger: ledger.result(caller, run_id, now))

    def cancel(self, caller: Caller, run_id: str, now: datetime) -> CancelResponse:
        return self._asked(caller, run_id, lambda ledger: ledger.cancel(caller, run_id, now))

    # --- router-internal transitions ---------------------------------------------------------

    def queued(self) -> tuple[str, ...]:
        with self._writing() as db:
            found = db.execute(
                "SELECT run_id FROM runs WHERE state = ? ORDER BY seq", (RunState.ACCEPTED.value,)
            )
            return tuple(run_id for (run_id,) in found)

    def under_way(self) -> tuple[str, ...]:
        """Every run started and not ended, in the order they were submitted."""
        states = (RunState.ACCEPTED.value, *sorted(state.value for state in TERMINAL_STATES))
        marks = ", ".join("?" for _ in states)
        with self._file.reading() as db:
            found = db.execute(
                f"SELECT run_id FROM runs WHERE state NOT IN ({marks}) ORDER BY seq",  # noqa: S608
                tuple(states),
            )
            return tuple(run_id for (run_id,) in found)

    def recover_run(
        self, run_id: str, now: datetime, probe: Probe, *, error: NormalizedError | None = None
    ) -> None:
        """Recover one run as a restart would: its open dispatches uncertain, the run ended.
        ``error``: why, when it fails, if it was not that it was interrupted."""
        self._one(run_id, lambda ledger: ledger.recover_run(run_id, now, probe, error=error))

    def ended(self) -> tuple[str, ...]:
        """Every run that has ended, in the order they were submitted."""
        states = sorted(state.value for state in TERMINAL_STATES)
        marks = ", ".join("?" for _ in states)
        with self._file.reading() as db:
            found = db.execute(
                f"SELECT run_id FROM runs WHERE state IN ({marks}) ORDER BY seq",  # noqa: S608
                tuple(states),
            )
            return tuple(run_id for (run_id,) in found)

    def request(self, run_id: str) -> TaskRequest:
        return self.run(run_id).request

    def identity(self, run_id: str) -> RunIdentity:
        return self.run(run_id).identity

    def run(self, run_id: str) -> _Run:
        """Everything the ledger holds of one run, as it is now."""
        with self._file.reading() as db:
            row = db.execute("SELECT body FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise LedgerError(ErrorCode.NOT_FOUND, "no such run")
        return _decode(row[0])

    def start(self, run_id: str, now: datetime) -> RunState:
        return self._one(run_id, lambda ledger: ledger.start(run_id, now))

    def authorize_dispatch(self, run_id: str, agent_run: AgentRun) -> None:
        self._one(run_id, lambda ledger: ledger.authorize_dispatch(run_id, agent_run))

    def record_agent_run(self, run_id: str, agent_run: AgentRun) -> None:
        self._one(run_id, lambda ledger: ledger.record_agent_run(run_id, agent_run))

    def record_gate(self, run_id: str, decision: GateDecision) -> None:
        self._one(run_id, lambda ledger: ledger.record_gate(run_id, decision))

    def finish(
        self, run_id: str, result: TaskResult, now: datetime, *, recorded: bool = False
    ) -> RunState:
        return self._one(
            run_id, lambda ledger: ledger.finish(run_id, result, now, recorded=recorded)
        )

    def begin_action(self, run_id: str, key: ActionKey, revision: str | None = None) -> ActionState:
        return self._one(run_id, lambda ledger: ledger.begin_action(run_id, key, revision))

    def resolve_action(
        self, run_id: str, key: ActionKey, outcome: ProbeResult, revision: str | None = None
    ) -> ActionState:
        return self._one(
            run_id, lambda ledger: ledger.resolve_action(run_id, key, outcome, revision)
        )

    def progress(self, run_id: str, now: datetime, phase: str, message: str) -> None:
        """Tell the run's watchers what it is doing. Nothing is decided by it."""

        def told(ledger: ReferenceLedger) -> None:
            run = ledger._state.runs[run_id]
            if run.state in TERMINAL_STATES:
                return
            ledger._progress(run, now, phase, message)

        self._one(run_id, told)

    def recover(self, now: datetime, probe: Probe) -> None:
        """Reconcile after a restart: the reference rules on every run that was under way."""
        settled = (RunState.ACCEPTED.value, *sorted(state.value for state in TERMINAL_STATES))
        marks = ", ".join("?" for _ in settled)
        with self._writing() as db:
            loaded = self._load(
                db, f"SELECT run_id, body FROM runs WHERE state NOT IN ({marks})", settled
            )
            self._apply(db, loaded, lambda ledger: ledger.recover(now, probe))

    # --- what the supervisor keeps beside a run --------------------------------------------------

    def note(self, run_id: str, name: str, body: str) -> None:
        """Keep a note with a run (its pin, its workspace). A note is written once. An answer
        turned down is kept with what the run's watchers are told of it (``turned_down``)."""
        with self._writing() as db:
            self._note(db, run_id, name, body)

    @staticmethod
    def _note(
        db: sqlite3.Connection, run_id: str, name: str, body: str, *, answer: bool = False
    ) -> bool:
        """Whether the note is written now: ``False`` when it was, with the same body.

        ``answer``: the note of an answer turned down (``REJECTED_NOTE``), which only
        ``turned_down`` writes; no other writer of notes may take such a name."""
        if name.startswith(REJECTED_NOTE) is not answer:
            raise LedgerError(ErrorCode.INTERNAL, "an answer turned down is kept with its word")
        found = db.execute(
            "SELECT body FROM run_notes WHERE run_id = ? AND name = ?", (run_id, name)
        ).fetchone()
        if found is not None:
            if found[0] != body:
                raise LedgerError(ErrorCode.INTERNAL, f"the run's note '{name}' was written")
            return False
        db.execute(
            "INSERT INTO run_notes (run_id, name, body) VALUES (?, ?, ?)", (run_id, name, body)
        )
        return True

    def turned_down(
        self, run_id: str, name: str, body: str, now: datetime, phase: str, message: str
    ) -> None:
        """Keep the note of an answer the router did not take (``REJECTED_NOTE``) with what the
        run's watchers are told of it, in one transaction (ADR 0029): neither is there without
        the other. Written again, it changes nothing. A run that has ended has its result, and
        an answer it did not turn down by then it does not turn down after (``LedgerRefused``)."""
        if not name.startswith(REJECTED_NOTE):
            raise LedgerError(ErrorCode.INTERNAL, f"'{name}' is not the note of an answer")

        def told(ledger: ReferenceLedger) -> None:
            ledger._progress(ledger._state.runs[run_id], now, phase, message)

        with self._writing() as db:
            found = db.execute("SELECT state FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if found is None:
                raise LedgerError(ErrorCode.NOT_FOUND, "no such run")
            kept = db.execute(
                "SELECT body FROM run_notes WHERE run_id = ? AND name = ?", (run_id, name)
            ).fetchone()
            if kept is None and RunState(found[0]) in TERMINAL_STATES:
                raise LedgerRefused(
                    ErrorCode.INTERNAL, "the run has ended: no answer is turned down"
                )
            if kept is not None and kept[0] != body:
                # Written once: another word for the same answer is no write to make again.
                raise LedgerRefused(
                    ErrorCode.INTERNAL, f"the run's note '{name}' was written with another word"
                )
            if self._note(db, run_id, name, body, answer=True):
                loaded = self._load(db, "SELECT run_id, body FROM runs WHERE run_id = ?", (run_id,))
                self._apply(db, loaded, told)

    def keep_evidence(
        self, run_id: str, artifacts: Sequence[Artifact], name: str, body: str
    ) -> None:
        """Bind a piece of evidence's artifacts and keep its note, all or nothing.

        A name is bound once: bound without the note, a try that ran again
        would find its name taken by output it never recorded.
        """
        with self._writing() as db:
            for artifact in artifacts:
                self._bind(db, artifact)
            self._note(db, run_id, name, body)

    def read_note(self, run_id: str, name: str) -> str | None:
        with self._file.reading() as db:
            found = db.execute(
                "SELECT body FROM run_notes WHERE run_id = ? AND name = ?", (run_id, name)
            ).fetchone()
        return None if found is None else str(found[0])

    def notes(self, run_id: str, prefix: str) -> dict[str, str]:
        """Every note of a run whose name starts with ``prefix``, by name, in name order."""
        with self._file.reading() as db:
            found = db.execute(
                "SELECT name, body FROM run_notes WHERE run_id = ? AND substr(name, 1, ?) = ? "
                "ORDER BY name",
                (run_id, len(prefix), prefix),
            ).fetchall()
        return {str(name): str(body) for name, body in found}

    def started(self, child: Child) -> None:
        """Keep the process of a dispatch before anything else is waited for."""
        with self._writing() as db:
            db.execute(
                "INSERT OR REPLACE INTO children (run_id, agent_run_id, pid, started)"
                " VALUES (?, ?, ?, ?)",
                (child.run_id, child.agent_run_id, child.pid, child.started),
            )

    def gone(self, run_id: str, agent_run_id: str) -> None:
        """The process of a dispatch has ended and everything it started with it."""
        with self._writing() as db:
            db.execute(
                "DELETE FROM children WHERE run_id = ? AND agent_run_id = ?",
                (run_id, agent_run_id),
            )

    def children(self) -> list[Child]:
        """Every process the store says may still be running, oldest first."""
        with self._file.reading() as db:
            return [
                Child(*row)
                for row in db.execute(
                    "SELECT run_id, agent_run_id, pid, started FROM children ORDER BY rowid"
                )
            ]

    def keep_artifact(self, artifact: Artifact) -> None:
        """Bind an artifact to its run and revisions. A name is bound once, to one digest."""
        with self._writing() as db:
            self._bind(db, artifact)

    @staticmethod
    def _bind(db: sqlite3.Connection, artifact: Artifact) -> None:
        found = db.execute(
            "SELECT digest FROM artifacts WHERE run_id = ? AND name = ?",
            (artifact.run_id, artifact.name),
        ).fetchone()
        if found is not None:
            if found[0] != artifact.digest:
                raise LedgerError(
                    ErrorCode.INTERNAL, f"the run's artifact '{artifact.name}' is another"
                )
            return
        db.execute(
            "INSERT INTO artifacts"
            " (run_id, name, kind, digest, size, base_revision, head_revision)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                artifact.run_id,
                artifact.name,
                artifact.kind,
                artifact.digest,
                artifact.size,
                artifact.base_revision,
                artifact.head_revision,
            ),
        )

    def artifacts(self, run_id: str) -> list[Artifact]:
        with self._file.reading() as db:
            return [
                Artifact(*row)
                for row in db.execute(
                    "SELECT run_id, name, kind, digest, size, base_revision, head_revision"
                    " FROM artifacts WHERE run_id = ? ORDER BY rowid",
                    (run_id,),
                )
            ]

    def keep_document(self, document: str, version: str, digest: str, body: bytes) -> None:
        """Keep the content of a configuration version runs are pinned to, across restarts."""
        with self._writing() as db:
            found = db.execute(
                "SELECT digest FROM documents WHERE document = ? AND version = ?",
                (document, version),
            ).fetchone()
            if found is not None:
                if found[0] != digest:
                    raise LedgerError(
                        ErrorCode.INTERNAL,
                        f"version '{version}' of {document} was kept with other content",
                    )
                return
            db.execute(
                "INSERT INTO documents (document, version, digest, body) VALUES (?, ?, ?, ?)",
                (document, version, digest, body),
            )

    def document(self, document: str, version: str) -> tuple[str, bytes] | None:
        with self._file.reading() as db:
            found = db.execute(
                "SELECT digest, body FROM documents WHERE document = ? AND version = ?",
                (document, version),
            ).fetchone()
        return None if found is None else (str(found[0]), bytes(found[1]))


class Recorded(Budgets):
    """The budget of runs the ledger records: a dispatch's place and its record are one step.

    ``reserve`` authorizes the dispatch in the ledger in the transaction that
    gives it its new place, and ``settle`` records its end in the one that
    settles it. What the ledger refuses undoes the step of the budget.
    """

    def __init__(
        self,
        file: SqliteUsageStore,
        ledger: SqliteLedger,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(file, clock)
        self._ledger = ledger

    def reserve(self, run_id: str, agent_run: AgentRun, *args: Any, **kwargs: Any) -> Reservation:
        return super().reserve(
            run_id,
            agent_run,
            *args,
            joined=lambda: self._ledger.authorize_dispatch(run_id, agent_run),
            **kwargs,
        )

    def settle(self, run_id: str, agent_run: AgentRun, now: datetime, **kwargs: Any) -> Account:
        return super().settle(
            run_id,
            agent_run,
            now,
            joined=lambda: self._ledger.record_agent_run(run_id, agent_run),
            **kwargs,
        )

    def settle_recorded(self, run_id: str, agent_run: AgentRun, now: datetime) -> Account:
        """Settle a dispatch with the end the ledger recorded for it already (its recovery)."""
        recorded = self._ledger.run(run_id).agent_runs.get(agent_run.agent_run_id)
        if recorded is None or recorded.state in ("queued", "running"):
            return self.settle(run_id, agent_run, now)
        return super().settle(run_id, recorded, now)
