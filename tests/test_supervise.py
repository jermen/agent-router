"""The supervisor as a front end meets it: over its socket, started on demand, one at a time."""

from __future__ import annotations

import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_executor import Machine, machine

from agent_router.contracts.api import TERMINAL_STATES, RunState
from agent_router.interface import Unsent, wire
from agent_router.ledger import supervise
from agent_router.ledger.supervise import Supervisor
from agent_router.routing.schedule import attempt_id
from agent_router.runtime.claude_code import ClaudeCode


def _until(check: object, seconds: float = 60.0) -> None:
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if check():  # type: ignore[operator]
            return
        time.sleep(0.1)
    raise AssertionError("not in time")


@pytest.fixture
def running(tmp_path: Path) -> Iterator[tuple[Machine, Supervisor]]:
    here = machine(tmp_path)
    serving = Supervisor(here.directory, idle=300, made=lambda: {"claude-code": ClaudeCode})
    thread = threading.Thread(target=serving.run, daemon=True)
    thread.start()
    _until(lambda: wire.socket_of(here.directory).is_socket(), 15)
    yield here, serving
    serving.stop()
    thread.join(timeout=30)


def test_a_run_submitted_over_the_socket_is_carried_out_and_its_result_read_again(
    running: tuple[Machine, Supervisor],
) -> None:
    here, _ = running
    tasks = wire.supervisor(here.directory, start=False)
    submitted = tasks.submit(here.request("Fix the typo in docs/README.md."))
    _until(lambda: tasks.status(submitted.run_id).state in TERMINAL_STATES)
    result = tasks.result(submitted.run_id)
    assert result.status == "completed", (result.blockers, result.error)
    # Another session, another connection: the same run and the same result.
    again = wire.supervisor(here.directory, start=False)
    assert again.result(submitted.run_id) == result
    assert again.submit(here.request("Fix the typo in docs/README.md.")).run_id == submitted.run_id


def test_a_second_supervisor_of_the_installation_ends_at_once(
    running: tuple[Machine, Supervisor],
) -> None:
    here, _ = running
    started = time.monotonic()
    assert Supervisor(here.directory, idle=300).run() == 0
    assert time.monotonic() - started < 10
    assert wire.socket_of(here.directory).is_socket()


def test_a_front_end_starts_a_supervisor_where_none_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = machine(tmp_path)
    with pytest.raises(Unsent):
        wire.supervisor(here.directory, start=False).status("run_" + "0" * 32)
    # The supervisor is a process of its own, started as a front end starts it.
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(sys.path))
    tasks = wire.supervisor(here.directory, start=True)
    submitted = tasks.submit(here.request("Fix the typo in docs/README.md."))
    try:
        _until(lambda: tasks.status(submitted.run_id).state in TERMINAL_STATES, 120)
        # The started supervisor runs Claude Code inside bubblewrap, which the stand-in for
        # it does not run in (its rules are beside it). That the run was taken and every
        # dispatch it started has an end is what is shown here.
        result = tasks.result(submitted.run_id)
        assert result.status in ("completed", "blocked", "failed")
        assert result.agent_runs
        assert all(one.state in ("succeeded", "failed") for one in result.agent_runs)
    finally:
        held = (here.state / supervise.LOCK_FILE).read_text().strip()
        os.kill(int(held), signal.SIGTERM)
        _until(lambda: not wire.socket_of(here.directory).exists(), 30)


def test_an_idle_supervisor_ends_and_takes_its_socket_away(tmp_path: Path) -> None:
    here = machine(tmp_path)
    serving = Supervisor(here.directory, idle=0.5, made=lambda: {"claude-code": ClaudeCode})
    started = time.monotonic()
    assert serving.run() == 0
    assert time.monotonic() - started < 15
    assert not wire.socket_of(here.directory).exists()


def test_a_supervisor_settles_what_it_owes_while_it_serves_and_dates_steps_by_its_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """While it serves, a supervisor ends the runs it could not end and queues again those it
    could not start (``Executor.settle``), not only at its next start; and its budgets date a
    step by its clock inside the step's transaction (``Recorded``)."""
    from agent_router.ledger.executor import Executor

    queues: list[object] = []
    clocks: list[object] = []
    recorded = supervise.Recorded

    class Watched(recorded):  # type: ignore[misc, valid-type]
        def __init__(self, *arguments: object, clock: object = None) -> None:
            clocks.append(clock)
            super().__init__(*arguments, clock=clock)

    monkeypatch.setattr(supervise, "SETTLE_S", 0.0)
    monkeypatch.setattr(Executor, "settle", lambda self, queue: queues.append(queue))
    monkeypatch.setattr(supervise, "Recorded", Watched)
    here = machine(tmp_path)
    serving = Supervisor(here.directory, idle=0.5, made=lambda: {"claude-code": ClaudeCode})
    assert serving.run() == 0
    assert queues and all(queue == serving._requeued for queue in queues)
    assert clocks == [serving._clock]


def test_a_run_owed_its_start_is_queued_again_once_its_worker_let_it_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run whose start the executor owes is the supervisor's to start again only once the
    worker that could not start it has let it go: settled while that worker still holds it,
    it stays owed, and the next settlement queues it (``Executor.settle``)."""
    from agent_router.budget.store import UsageStoreError
    from agent_router.ledger.store import SqliteLedger

    start = SqliteLedger.start

    def unanswered(self: SqliteLedger, run_id: str, now: object) -> object:
        raise UsageStoreError("disk I/O error")

    here = machine(tmp_path)
    serving = Supervisor(here.directory, idle=0.5, made=lambda: {"claude-code": ClaudeCode})
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    monkeypatch.setattr(SqliteLedger, "start", unanswered)
    serving._running[submitted.run_id] = threading.Event()  # its worker, still holding it
    here.run(submitted.run_id)
    monkeypatch.setattr(SqliteLedger, "start", start)
    assert here.executor.owes() == {submitted.run_id}
    here.executor.settle(serving._requeued)
    assert here.executor.owes() == {submitted.run_id} and serving._queue == []
    del serving._running[submitted.run_id]  # the worker let it go
    here.executor.settle(serving._requeued)
    assert here.executor.owes() == frozenset() and serving._queue == [submitted.run_id]


def test_a_run_its_start_could_not_end_ends_by_its_hand_over_while_it_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A supervisor's start ends each run left under way by itself (``Executor.salvage``),
    never all at once: one whose hand-over the store does not let it read is not recovered
    as interrupted, and ends by its hand-over while the supervisor serves (ADR 0029)."""
    from test_executor import _Stopped

    from agent_router.budget.store import UsageStoreError
    from agent_router.ledger import executor as executing
    from agent_router.ledger.executor import HANDOVER
    from agent_router.ledger.store import SqliteLedger

    finish, read_note = SqliteLedger.finish, SqliteLedger.read_note
    stopping = [True]
    failed: list[str] = []

    def stopped(self: SqliteLedger, *arguments: object, **options: object) -> object:
        if stopping[0]:
            raise _Stopped
        return finish(self, *arguments, **options)  # type: ignore[arg-type]

    def unread(self: SqliteLedger, run_id: str, name: str) -> str | None:
        if not stopping[0] and name == HANDOVER and len(failed) < executing.TRIES:
            failed.append(name)
            raise UsageStoreError("database is locked")
        return read_note(self, run_id, name)

    monkeypatch.setattr(SqliteLedger, "finish", stopped)
    monkeypatch.setattr(SqliteLedger, "read_note", unread)
    here = machine(tmp_path)
    submitted = here.served.submit(here.request("Fix the typo in docs/README.md."))
    with pytest.raises(_Stopped):
        here.run(submitted.run_id)
    stopping[0] = False
    serving = Supervisor(here.directory, idle=300, made=lambda: {"claude-code": ClaudeCode})
    thread = threading.Thread(target=serving.run, daemon=True)
    thread.start()
    try:
        _until(lambda: wire.socket_of(here.directory).is_socket(), 15)
        assert len(failed) == executing.TRIES
        _until(lambda: here.ledger.run(submitted.run_id).state in TERMINAL_STATES)
    finally:
        serving.stop()
        thread.join(timeout=30)
    # Read as kept: the supervisor's opening took the store over from this machine's.
    result = here.ledger.run(submitted.run_id).result
    assert result is not None and result.status == "blocked" and result.delivery is not None
    assert result.delivery.state == "applied"


def test_a_run_under_way_is_cancelled_through_the_socket(
    running: tuple[Machine, Supervisor],
) -> None:
    here, _ = running
    tasks = wire.supervisor(here.directory, start=False)
    submitted = tasks.submit(here.request("Fix the typo in docs/README.md.", key="key-cancel"))
    tasks.cancel(submitted.run_id, "changed my mind")
    _until(lambda: tasks.status(submitted.run_id).state in TERMINAL_STATES)
    assert tasks.status(submitted.run_id).state in (RunState.CANCELLED, RunState.COMPLETED)


def _answers(directory: Path, run_id: str) -> bool:
    try:
        wire.supervisor(directory, start=False).status(run_id)
    except Unsent:
        return False
    return True


def _processes(word: str) -> list[int]:
    """The processes whose command line holds a word."""
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            line = (entry / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
        except OSError:
            continue
        if word in line:
            found.append(int(entry.name))
    return found


def test_a_supervisor_killed_mid_dispatch_leaves_no_process_and_its_run_is_not_done_twice(
    tmp_path: Path,
) -> None:
    word = f"left-{secrets.token_hex(6)}"
    here = machine(
        tmp_path,
        writer={"stays": 300, "leaves": [["sh", "-c", f"sleep 300 # {word}"]]},
    )
    script = (
        "import sys; from pathlib import Path; "
        "from agent_router.ledger.supervise import Supervisor; "
        "from agent_router.runtime.claude_code import ClaudeCode; "
        "sys.exit(Supervisor(Path(sys.argv[1]), made=lambda: {'claude-code': ClaudeCode}).run())"
    )
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    first = subprocess.Popen(  # noqa: S603 - this interpreter, an argument vector
        [sys.executable, "-c", script, os.fspath(here.directory)], env=environment
    )
    try:
        _until(lambda: wire.socket_of(here.directory).is_socket(), 15)
        tasks = wire.supervisor(here.directory, start=False)
        submitted = tasks.submit(here.request("Fix the typo in docs/README.md."))
        # The writer is at work and has left a process of its own in another session.
        _until(lambda: bool(_processes(word)), 60)
        os.kill(first.pid, signal.SIGKILL)
        first.wait(timeout=10)
        _until(lambda: not _processes(word) and not _processes(os.fspath(here.program)), 30)
    finally:
        if first.poll() is None:
            first.kill()
    # What the killed one left: a socket nobody serves.
    assert wire.socket_of(here.directory).is_socket()
    with pytest.raises(Unsent):
        wire.supervisor(here.directory, start=False).status(submitted.run_id)
    # The next supervisor finds the run under way, fails it, and dispatches nothing again.
    serving = Supervisor(here.directory, idle=300, made=lambda: {"claude-code": ClaudeCode})
    thread = threading.Thread(target=serving.run, daemon=True)
    thread.start()
    try:
        _until(lambda: _answers(here.directory, submitted.run_id), 15)
        tasks = wire.supervisor(here.directory, start=False)
        status = tasks.status(submitted.run_id)
        assert status.state is RunState.FAILED
        result = tasks.result(submitted.run_id)
        assert result.error is not None and result.error.code == "interrupted", result.error
        seen = Path(f"{here.program}.seen").read_text(encoding="utf-8").splitlines()
        assert sum("acceptEdits" in line for line in seen) == 1
        # The interrupted writer's directory is gone; the run's repository stays.
        directory = here.state / "runs" / submitted.run_id
        assert sorted(path.name for path in directory.iterdir()) == ["git"]
        # Its budget ended as the ledger says: the uncertain writer still holds what it held.
        account = here.budgets.account(submitted.run_id)
        assert account.ended is not None and not account.running
        [held] = [
            hold
            for hold in account.holds
            if hold.agent_run_id == attempt_id(submitted.run_id, "implement", 1)
        ]
        assert held.launched and held.state != "open"
    finally:
        serving.stop()
        thread.join(timeout=30)


def test_a_front_end_waits_for_a_supervisor_that_greets_not_for_a_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = machine(tmp_path)
    path = wire.make_room(here.directory)
    # An ended supervisor's socket: there, and nobody listens.
    left = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    with monkeypatch.context() as here_only:
        # A socket's address is short: bound by its name, from its directory.
        here_only.chdir(path.parent)
        left.bind(path.name)
    left.close()
    assert path.is_socket()
    assert not wire.greets(path, time.monotonic() + 2)
    monkeypatch.setattr(supervise, "start", lambda _: None)
    began = time.monotonic()
    assert not supervise.started(here.directory, wait=1.5)
    assert time.monotonic() - began >= 1.4
    # A supervisor that comes up late is waited for, and greets.
    serving = Supervisor(here.directory, idle=300, made=lambda: {"claude-code": ClaudeCode})
    later = threading.Timer(1.0, lambda: threading.Thread(target=serving.run, daemon=True).start())
    later.start()
    try:
        assert supervise.started(here.directory, wait=15)
        assert wire.greets(path, time.monotonic() + 2)
    finally:
        later.cancel()
        serving.stop()
