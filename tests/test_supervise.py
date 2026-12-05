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
