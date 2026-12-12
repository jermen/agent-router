"""The supervisor: the one process of an installation that keeps and carries out its runs.

A front end (the MCP server, the command line, the activation hook) asks the
supervisor over its socket and starts one when none answers
(``wire.SocketTasks``, ``start``). Whatever starts it, there is one per
installation at a time: the first to take the lock on the state directory is
the supervisor, and a second one that finds it taken ends at once. The lock
is the only thing that says whether a socket that is there is still served,
so its holder, and nobody else, removes a socket an earlier supervisor left.

What a supervisor does when it starts, in order: it takes the lock, opens the
store (which cuts off any earlier opening, ``SqliteStore.open``), ends what
an earlier process left under way, run by run (``Executor.salvage``: a run
whose hand-over was recorded ends with it, any other that was running is
failed as interrupted, and a dispatch whose end was not recorded ends by its
hold: nothing is dispatched again silently; one a failing store does not let
end is owed, and settled while it serves), listens, and then takes the queue.
The processes an earlier supervisor started are not looked for: each
dispatch's client runs under a process supervisor of its own
(``runtime.supervisor``) that ends everything it started when the router's
end of its control pipe closes.

It serves the one principal the installation binds to a local process, and
only connections of its own user (``wire.Listener``). A submission is pinned
here, at once (``Configuration.pin``): the run is recorded with the versions
and the workspace it was accepted under, and later steps are judged by those.

It ends when nothing has been asked and nothing has run for ``idle`` seconds,
or on ``SIGTERM``/``SIGINT``. Runs that are still running then are failed as
interrupted by the next supervisor, as after a crash.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

from ..budget.store import USAGE_FILE, SqliteUsageStore
from ..config import ConfigError, ConfigStore, Configuration
from ..config.repository import git_directory, workspace_root
from ..config.resolve import Refused as NotPinned
from ..config.snapshot import Snapshot
from ..contracts import Principal
from ..contracts.api import CancelResponse, ErrorCode, RunStatus, SubmitResponse
from ..contracts.identity import ConfigVersions
from ..contracts.lifecycle import Caller, LedgerError
from ..contracts.result import TaskResult
from ..contracts.task import TaskRequest
from ..interface import refusal, wire
from ..runtime.base import Adapter
from ..runtime.claude_code import ClaudeCode
from ..runtime.codex import Codex
from ..runtime.sandbox import Sandbox
from ..tools.desk import Tools
from .executor import Executor
from .store import REPOSITORY_NOTE, WORKTREE_NOTE, Recorded, SqliteLedger, SqliteStore
from .workspaces import sweep

log = logging.getLogger(__name__)

LOCK_FILE = "supervisor.lock"
LOG_FILE = "supervisor.log"
#: How long a supervisor stays with nothing to do.
IDLE_S = 900.0
#: How many runs are carried out at once.
RUNS = 2
#: How long a front end waits for a supervisor it started to listen.
STARTING_S = 15.0
#: How often a supervisor tries again to end the runs it could not end (``Executor.settle``).
SETTLE_S = 10.0


def adapters(sandbox: Sandbox | None = None) -> Mapping[str, Callable[[], Adapter]]:
    """The clients a supervisor starts: Claude Code in the router's boundary, Codex in its own."""
    boundary = Sandbox() if sandbox is None else sandbox
    return {"claude-code": lambda: ClaudeCode(sandbox=boundary), "codex": Codex}


class Served:
    """The four operations for the one principal of this supervisor (``interface.Tasks``)."""

    def __init__(
        self,
        ledger: SqliteLedger,
        configuration: Configuration,
        principal: Principal,
        clock: Callable[[], datetime],
        *,
        accepted: Callable[[str], None],
        cancelled: Callable[[str], None],
        seen: Callable[[], None],
        reload: Callable[[], object] = lambda: None,
        principal_now: Callable[[], Principal | None] | None = None,
        retire: Callable[[], None] = lambda: None,
    ) -> None:
        """``principal_now`` names the local person as the documents say now (``local``).

        A person other than the one it started for is not served by this
        supervisor: the request is refused, and ``retire`` ends it, for the
        next to start with the new binding.
        """
        self._ledger = ledger
        self._configuration = configuration
        self._caller = Caller(principal)
        self._clock = clock
        self._accepted = accepted
        self._cancelled = cancelled
        self._seen = seen
        self._reload = reload
        self._principal_now = principal_now
        self._retire = retire

    def _current(self) -> None:
        """The documents as they are now, and the person they bind still the one served."""
        self._reload()
        if self._principal_now is None:
            return
        if self._principal_now() != self._caller.principal:
            self._retire()
            raise refusal(
                ErrorCode.ROUTER_UNAVAILABLE,
                "the installation now binds another local person: this supervisor ends; "
                "ask again to start one for them",
            )

    def _ask[T](self, operation: Callable[[], T], run_id: str | None = None) -> T:
        self._seen()
        self._current()
        try:
            return operation()
        except LedgerError as error:
            raise refusal(error.code, str(error), run_id=run_id) from None

    def submit(self, request: TaskRequest) -> SubmitResponse:
        self._seen()
        self._current()
        # A request whose key names a run is authorized as it is now and answered with that
        # run: what its directory holds now is not read, and its bounds do not apply.
        answered = self._ledger.names(self._caller, request.idempotency_key)
        try:
            run = self._configuration.pin(self._caller.principal, request, capture=not answered)
        except NotPinned as refused:
            raise refusal(refused.code, str(refused)) from None
        notes = {} if run.repository is None else {REPOSITORY_NOTE: run.repository.to_json()}
        # The checkout's root as it is now: its patch is written there and nowhere else.
        worktree = git_directory(run.workspace.root)
        if worktree is not None:
            notes[WORKTREE_NOTE] = worktree.to_json()

        def keep() -> None:
            # A directory's snapshot is kept for a run this request makes, and for no other.
            try:
                self._configuration.keep(run)
            except NotPinned as refused:
                raise LedgerError(refused.code, str(refused)) from None

        # Decided by the documents the pin read: they are not read again before the ledger
        # records it, so the grant that authorized the request is the one it is recorded by.
        try:
            answer = self._ledger.submit(
                self._caller,
                request,
                self._clock(),
                versions=run.versions,
                authority=run.authority(),
                notes=notes,
                accepted=keep,
            )
        except LedgerError as error:
            raise refusal(error.code, str(error)) from None
        if answer.created:
            self._accepted(answer.run_id)
        return answer

    def status(self, run_id: str) -> RunStatus:
        return self._ask(lambda: self._ledger.status(self._caller, run_id, self._clock()), run_id)

    def result(self, run_id: str) -> TaskResult:
        return self._ask(lambda: self._ledger.result(self._caller, run_id, self._clock()), run_id)

    def cancel(self, run_id: str, reason: str | None = None) -> CancelResponse:
        answer = self._ask(lambda: self._ledger.cancel(self._caller, run_id, self._clock()), run_id)
        if answer.effective:
            # A cancellation that did not take effect (the accepted patch is being written
            # into the working tree) stops nothing: the run ends with its delivery.
            self._cancelled(run_id)
        return answer


class Supervisor:
    """One installation's supervisor, from its start to its end."""

    def __init__(
        self,
        config_dir: Path,
        *,
        idle: float = IDLE_S,
        runs: int = RUNS,
        made: Callable[[], Mapping[str, Callable[[], Adapter]]] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._dir = config_dir
        self._idle = idle
        self._runs = runs
        self._made = made
        self._clock = clock
        self._lock = threading.Condition()
        self._queue: list[str] = []
        self._running: dict[str, threading.Event] = {}
        self._last = time.monotonic()
        self._stop = threading.Event()

    def stop(self) -> None:
        """End serving: what runs is asked to stop, and the supervisor ends."""
        self._stop.set()
        with self._lock:
            self._lock.notify_all()

    # --- what the listener's threads tell -----------------------------------------------------

    def _seen(self) -> None:
        with self._lock:
            self._last = time.monotonic()

    def _accepted(self, run_id: str) -> None:
        with self._lock:
            if run_id not in self._queue and run_id not in self._running:
                self._queue.append(run_id)
            self._lock.notify_all()

    def _requeued(self, run_id: str) -> bool:
        """Queue again a run whose start the executor owes (``Executor.settle``): whether it is
        this supervisor's to start now. Not while a worker still holds it: the executor keeps
        owing it until the worker has let it go."""
        with self._lock:
            if run_id in self._running:
                return False
            if run_id not in self._queue:
                self._queue.append(run_id)
            self._lock.notify_all()
            return True

    def _cancelled(self, run_id: str) -> None:
        # A queued run the ledger cancelled is cancelled already: its start ends there.
        with self._lock:
            event = self._running.get(run_id)
            if event is not None:
                event.set()
            self._lock.notify_all()

    # --- the process -----------------------------------------------------------------------------

    def run(self) -> int:
        """Serve until idle or told to stop. 0 also when another supervisor has the installation."""
        try:
            store = ConfigStore(self._dir)
        except ConfigError as error:
            for problem in error.problems:
                log.error("configuration refused: %s", problem)
            return 1
        snapshot = store.current
        state = Path(snapshot.bindings.state_dir)
        wire.own_directory(state)
        principal = local(snapshot)
        if principal is None:
            log.error("the installation does not bind one principal to a local process")
            return 1
        with open(state / LOCK_FILE, "a+") as held:
            try:
                fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.info("another supervisor has %s", self._dir)
                return 0
            # Who holds it, for a person who wants to end it.
            held.seek(0)
            held.truncate()
            held.write(f"{os.getpid()}\n")
            held.flush()
            return self._serve(store, state, principal)

    def _serve(self, store: ConfigStore, state: Path, principal: Principal) -> int:
        file = SqliteUsageStore(state / USAGE_FILE)
        current = store.current
        # Every submission names the versions it was pinned to; these are for no run.
        unpinned = ConfigVersions(
            router="0",
            registry=current.registry.version,
            trusted_policy=current.trusted.version,
            project_config="0",
            project_policy="0",
        )
        ledger = SqliteStore(file, {}, unpinned, workspace_root).open()
        configuration = Configuration(store)
        # Every child is kept from the router's own files where the system it is shown holds
        # one: a credential under /etc (ADR 0024).
        sandbox = Sandbox(hidden=configuration.hidden)
        reloading = threading.Lock()

        def reload() -> None:
            # The operator's documents as they are now: what a run is refreshed against.
            with reloading:
                found = store.reload()
            for problem in found.problems:
                log.warning("configuration change refused: %s", problem)

        executor = Executor(
            ledger=ledger,
            budgets=Recorded(file, ledger, clock=self._clock),
            configuration=configuration,
            state_dir=state,
            adapters=adapters(sandbox) if self._made is None else self._made(),
            clock=self._clock,
            reload=reload,
            sandbox=sandbox,
            # The person's own sources, through each run's broker (ADR 0026): what is bound
            # as it is now, and one log of every call beside the runs.
            tools=Tools.of_state(state, lambda: configuration.snapshot.bindings, self._clock),
        )
        # What an earlier supervisor left under way: a run whose hand-over was recorded ends with
        # it, every other is recovered (interrupted, nothing dispatched again), run by run; one a
        # failing store does not let end is owed, and settled while this one serves. What ended
        # before this supervisor: its budget ends as the ledger says, and what the runs left in
        # their directories goes (their clients ended with the process before).
        executor.salvage()
        executor.reconcile()
        tidy(state / "runs", set(ledger.ended()))
        served = Served(
            ledger,
            configuration,
            principal,
            self._clock,
            accepted=self._accepted,
            cancelled=self._cancelled,
            seen=self._seen,
            reload=reload,
            principal_now=lambda: local(store.current),
            retire=self.stop,
        )
        path = wire.make_room(self._dir)
        # Whoever holds the lock is the one supervisor: a socket that is there is a stale one.
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        if threading.current_thread() is threading.main_thread():
            for name in (signal.SIGTERM, signal.SIGINT):
                signal.signal(name, lambda *_: self.stop())
        for run_id in ledger.queued():
            self._accepted(run_id)
        workers: list[threading.Thread] = []
        settled = time.monotonic()
        with wire.Listener(path, served, router=wire.identity(state)):
            log.info("supervisor of %s listening at %s", self._dir, path)
            while not self._stop.is_set():
                if time.monotonic() - settled >= SETTLE_S:
                    # A run the store did not let end is ended while this supervisor serves,
                    # not at its next start.
                    executor.settle(self._requeued)
                    settled = time.monotonic()
                with self._lock:
                    while self._queue and len(self._running) < self._runs:
                        run_id = self._queue.pop(0)
                        event = threading.Event()
                        self._running[run_id] = event
                        thread = threading.Thread(
                            target=self._carry, args=(executor, run_id, event), daemon=True
                        )
                        workers.append(thread)
                        thread.start()
                    idle = not self._running and not self._queue
                    if idle and time.monotonic() - self._last > self._idle:
                        log.info("idle for %.0f s, ending", self._idle)
                        break
                    self._lock.wait(timeout=1.0)
        if self._stop.is_set():
            for event in list(self._running.values()):
                event.set()
        for thread in workers:
            thread.join(timeout=30)
        return 0

    def _carry(self, executor: Executor, run_id: str, cancel: threading.Event) -> None:
        try:
            executor.execute(run_id, cancel)
        finally:
            with self._lock:
                self._running.pop(run_id, None)
                self._last = time.monotonic()
                self._lock.notify_all()


def local(snapshot: Snapshot) -> Principal | None:
    """The one person the installation binds to a local process, or ``None``."""
    people = [i for i in snapshot.bindings.identities if i.credential is None]
    if len(people) != 1:
        return None
    return Principal(id=people[0].principal, tenant=people[0].tenant, auth="local_process")


def tidy(runs: Path, ended: set[str]) -> None:
    """Remove what ended runs left in their directories: workspaces, snapshots, client files.

    Their repositories stay: the ledger names their commits.
    """
    if not runs.is_dir():
        return
    for directory in runs.iterdir():
        if directory.name in ended and directory.is_dir() and not directory.is_symlink():
            try:
                sweep(directory, everything=True)
            except OSError as error:
                log.warning("run %s left files that stay: %s", directory.name, error)


def start(config_dir: Path) -> None:
    """Start a supervisor for an installation, in a session of its own, and do not wait for it.

    What it writes goes to a log in its socket's directory. Started with this
    process's environment: it runs git and the clients for the user.
    """
    room = wire.make_room(config_dir).parent
    with open(room / LOG_FILE, "ab") as written:
        os.chmod(room / LOG_FILE, 0o600)
        subprocess.Popen(  # noqa: S603 - this program, an argument vector
            [sys.executable, "-m", "agent_router.cli", "supervise", "--dir", os.fspath(config_dir)],
            stdin=subprocess.DEVNULL,
            stdout=written,
            stderr=written,
            start_new_session=True,
            close_fds=True,
            cwd="/",
        )


def started(config_dir: Path, *, wait: float = STARTING_S) -> bool:
    """Start a supervisor and wait until one greets on the socket. Whether one did.

    A socket that is there is not enough: an ended supervisor leaves one.
    """
    path = wire.socket_of(config_dir)
    try:
        start(config_dir)
    except OSError as error:
        log.warning("no supervisor could be started: %s", os.strerror(error.errno or errno.EIO))
        return False
    until = time.monotonic() + wait
    while time.monotonic() < until:
        if path.is_socket() and wire.greets(path, min(until, time.monotonic() + 2.0)):
            return True
        time.sleep(0.1)
    return False
