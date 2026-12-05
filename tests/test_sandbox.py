"""The filesystem boundary of a child client (ADR 0006): what it can and cannot see.

The boundary tests start a real bubblewrap and are skipped where it cannot
make a sandbox: without bubblewrap, or in a container that may not make
namespaces or mount ``/proc`` (Docker needs ``--security-opt`` ``seccomp``,
``apparmor`` and ``systempaths=unconfined``). The wiring into the Claude Code
adapter is tested everywhere.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import clients
import pytest

from agent_router.runtime import claude_code
from agent_router.runtime.sandbox import Sandbox, SandboxError
from agent_router.tools.projection import Projected

SANDBOX = Sandbox()


def _usable(tmp: Path) -> str | None:
    return SANDBOX.ready(tmp / "probe")


@pytest.fixture
def machine(tmp_path: Path) -> dict[str, Path]:
    """A state directory with two runs, an installation, a person's home and a login."""
    state = tmp_path / "state"
    places = {
        "workdir": state / "runs" / "run_a" / "work" / "arun_1",
        "private": state / "runs" / "run_a" / "private" / "arun_1",
        "other_run": state / "runs" / "run_b" / "work" / "arun_9",
        "artifacts": state / "artifacts" / "ab",
        "installation": tmp_path / "config",
        "person": tmp_path / "home" / ".claude",
        "login": tmp_path / "logins" / "claude-sub",
    }
    for path in places.values():
        path.mkdir(parents=True, mode=0o700)
    (places["workdir"] / "a.md").write_text("work\n")
    (places["other_run"] / "secret.md").write_text("another run's work\n")
    (places["artifacts"] / "cdef").write_text("another run's artifact\n")
    (places["installation"] / "bindings.yaml").write_text("state_dir: x\n")
    (places["person"] / "settings.json").write_text("{}\n")
    (places["login"] / ".credentials.json").write_text("{}\n")
    (state / "usage.sqlite3").write_text("the router's store\n")
    return places


def _inside(
    machine: dict[str, Path], script: str, *, writable: bool
) -> subprocess.CompletedProcess[str]:
    command = SANDBOX.wrap(
        ["/bin/sh", "-c", script],
        workdir=machine["workdir"],
        writable=writable,
        private=machine["private"],
        home=machine["login"],
    )
    return subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)


def test_a_child_sees_its_own_places_and_nothing_else_of_the_machine(
    machine: dict[str, Path], tmp_path: Path
) -> None:
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(why)
    state = machine["workdir"].parents[3]
    unseen = [
        machine["other_run"] / "secret.md",
        machine["artifacts"] / "cdef",
        machine["installation"] / "bindings.yaml",
        machine["person"] / "settings.json",
        state / "usage.sqlite3",
    ]
    script = "; ".join(
        [
            f"cat {machine['workdir'] / 'a.md'}",
            f"echo private > {machine['private'] / 'note'} && echo wrote-private",
            f"test -r {machine['login'] / '.credentials.json'} && echo login-there",
            *(f"test -e {path} && echo SEEN {path.name}" for path in unseen),
            f"ls {state} | tr '\\n' ' '",
            "echo",
            "echo hidden > /tmp/x && echo own-tmp",
        ]
    )
    done = _inside(machine, script, writable=False)
    assert done.returncode == 0, done.stderr
    assert "work" in done.stdout and "wrote-private" in done.stdout
    assert "login-there" in done.stdout and "own-tmp" in done.stdout
    assert "SEEN" not in done.stdout
    # Of the state directory only the way to the run's own places is there.
    assert done.stdout.splitlines()[-2].split() == ["runs"]
    assert not Path("/tmp/x").exists() or Path("/tmp/x").read_text() != "hidden\n"


def test_a_reader_cannot_change_its_snapshot_and_a_writer_can_change_its_worktree(
    machine: dict[str, Path], tmp_path: Path
) -> None:
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(why)
    path = machine["workdir"] / "a.md"
    read = _inside(machine, f"echo changed > {path} && echo CHANGED", writable=False)
    assert "CHANGED" not in read.stdout and path.read_text() == "work\n"
    written = _inside(machine, f"echo changed > {path} && echo CHANGED", writable=True)
    assert "CHANGED" in written.stdout and path.read_text() == "changed\n"


def test_a_child_cannot_end_or_see_processes_outside(
    machine: dict[str, Path], tmp_path: Path
) -> None:
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(why)
    script = f"kill -0 {os.getpid()} && echo REACHED; ls /proc | grep -c '^[0-9]'"
    done = _inside(machine, script, writable=False)
    assert "REACHED" not in done.stdout
    assert int(done.stdout.split()[-1]) <= 4


def test_a_place_that_is_not_there_starts_nothing(machine: dict[str, Path]) -> None:
    with pytest.raises(SandboxError):
        SANDBOX.wrap(
            ["/bin/sh"],
            workdir=machine["workdir"] / "missing",
            writable=True,
            private=machine["private"],
            home=None,
        )


def test_a_missing_bubblewrap_is_said(tmp_path: Path) -> None:
    why = Sandbox(program=tmp_path / "no-bwrap").ready(tmp_path / "probe")
    assert why is not None and "not installed" in why


class Recording(Sandbox):
    """A boundary that records what it was asked to keep, and starts the client as it is."""

    def __init__(self, refusal: str | None = None) -> None:
        object.__setattr__(self, "asked", [])
        object.__setattr__(self, "refusal", refusal)

    def wrap(self, command: Sequence[str], **places: Any) -> list[str]:  # type: ignore[override]
        self.asked.append({"command": list(command), **places})  # type: ignore[attr-defined]
        if self.refusal is not None:  # type: ignore[attr-defined]
            raise SandboxError(self.refusal)  # type: ignore[attr-defined]
        return list(command)

    def ready(self, scratch: Path) -> str | None:
        return self.refusal  # type: ignore[attr-defined, no-any-return]


def test_the_claude_code_adapter_starts_its_client_inside_the_boundary(tmp_path: Path) -> None:
    writes = {
        "out": [
            clients.claude_init(tools=claude_code.WRITES, mode="acceptEdits"),
            clients.claude_assistant(),
            clients.claude_result(),
        ]
    }
    program = clients.claude(tmp_path / "bin", writes)
    home = tmp_path / "login"
    home.mkdir(mode=0o700)
    seat = clients.seat(program, "claude-sonnet", home=home)
    task = clients.task(tmp_path, seat, writable=True)
    boundary = Recording()
    outcome = claude_code.ClaudeCode(sandbox=boundary).execute(seat, task)
    assert outcome.run.state == "succeeded", outcome.run.error
    # The sign-in question and the run, both in the box; the question in the private directory.
    status, asked = boundary.asked  # type: ignore[attr-defined]
    assert status["command"][1:] == ["auth", "status", "--json"]
    assert status["workdir"] == status["private"] and status["home"] == home
    assert asked["command"][0] == str(program) and "--print" in asked["command"]
    assert (asked["workdir"], asked["writable"], asked["home"]) == (task.workdir, True, home)
    assert asked["private"].parent == task.scratch.parent or asked["private"] == task.scratch
    assert asked["also"] == ()
    wrapped = [seen["command"] for seen in boundary.asked]  # type: ignore[attr-defined]
    assert len(clients.seen(program)) == len(wrapped)


def test_every_question_to_the_client_is_asked_inside_the_boundary(tmp_path: Path) -> None:
    program = clients.claude(tmp_path / "bin")
    home = tmp_path / "login"
    home.mkdir(mode=0o700)
    seat = clients.seat(program, "claude-sonnet", home=home)
    boundary = Recording()
    claude_code.ClaudeCode(sandbox=boundary).ready(seat, tmp_path / "r")
    asked = [seen["command"][1:] for seen in boundary.asked]  # type: ignore[attr-defined]
    assert asked == [["--version"], ["--help"], ["auth", "status", "--json"]]
    assert all(seen["home"] == home for seen in boundary.asked)  # type: ignore[attr-defined]
    assert len(clients.seen(program)) == 3


def test_a_subscription_run_is_given_no_server_it_would_start_beside_its_login(
    tmp_path: Path,
) -> None:
    program = clients.claude(tmp_path / "bin")
    home = tmp_path / "login"
    home.mkdir(mode=0o700)
    seat = clients.seat(program, "claude-sonnet", home=home)
    servers = {"mcpServers": {"notes": {"command": "/usr/bin/true", "args": []}}}
    given = Projected.of("claude-code", servers, {}, profile="reviewer")
    task = clients.task(tmp_path, seat, tools=given)
    outcome = claude_code.ClaudeCode(sandbox=Recording()).execute(seat, task)
    assert outcome.run.state == "failed"
    assert outcome.run.error is not None and outcome.run.error.code == "policy_denied"
    assert "beside the login" in outcome.run.error.message
    assert clients.seen(program) == []


def test_a_boxed_run_is_shown_the_certificates_its_settings_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    program = clients.claude(tmp_path / "bin")
    seat = clients.seat(program, "claude-sonnet")
    task = clients.task(tmp_path, seat)
    bundle = tmp_path / "ca.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n")
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path / "missing"))
    monkeypatch.setenv("NODE_EXTRA_CA_CERTS", "/etc/ssl/certs/ca-certificates.crt")
    assert claude_code.shown(task, {}) == (bundle,)


def test_a_run_the_boundary_cannot_keep_apart_is_not_started(tmp_path: Path) -> None:
    program = clients.claude(tmp_path / "bin")
    seat = clients.seat(program, "claude-sonnet")
    task = clients.task(tmp_path, seat)
    outcome = claude_code.ClaudeCode(sandbox=Recording("no namespaces")).execute(seat, task)
    assert outcome.run.state == "failed"
    assert outcome.run.error is not None and outcome.run.error.code == "runtime_missing"
    assert "no namespaces" in outcome.run.error.message
    assert not [seen for seen in clients.seen(program) if "--print" in seen["arguments"]]
    ready = claude_code.ClaudeCode(sandbox=Recording("no namespaces")).ready(seat, tmp_path / "r")
    assert any("cannot be kept apart" in problem for problem in ready.problems)
    # Not even its version was asked outside the box.
    assert clients.seen(program) == []
