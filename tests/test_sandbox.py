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
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import clients
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp_servers import gateway, http
from test_tools import IN_FORCE, POLICY

from agent_router.contracts.project import EndpointBinding
from agent_router.runtime import claude_code
from agent_router.runtime import sandbox as boxes
from agent_router.runtime.sandbox import Place, Sandbox, SandboxError
from agent_router.tools import audit, desk
from agent_router.tools.admission import Terms
from agent_router.tools.broker import Caller
from agent_router.tools.projection import Projected, desk_place, relay_entry, relayed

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


def test_the_router_s_files_among_the_system_s_are_hidden(tmp_path: Path) -> None:
    """A file of the router's own in the system every child is shown is an empty file there,
    a directory an empty one; what lies elsewhere is not the system's, and not masked."""
    passwd, share = Path("/etc/passwd"), Path("/usr/share")
    sandbox = Sandbox(hidden=lambda: [passwd, share, tmp_path])
    after = ["--ro-bind", "/dev/null", str(passwd), "--tmpfs", str(share)]
    assert sandbox.masks() == ([], after)
    given = sandbox.arguments([], tmp_path)
    assert given.index("/dev/null") > given.index("/etc")
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(why)
    (tmp_path / "work").mkdir()
    (tmp_path / "private").mkdir()
    command = sandbox.wrap(
        ["/bin/sh", "-c", f"cat {passwd}; echo ran"],
        workdir=tmp_path / "work",
        writable=False,
        private=tmp_path / "private",
        home=None,
        network=False,
    )
    # /dev/null in the file's place, which the box does not let the child open: nothing of
    # the file is read, and the child goes on.
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    assert done.stdout == "ran\n", done.stderr


def test_the_router_s_files_in_a_place_given_are_hidden_after_it_is_bound(tmp_path: Path) -> None:
    """A place a child is given is bound before the masks, so no bind uncovers a file of the
    router's in it; the child's own home, its login's, is its own; a place given whole is."""
    work, private, home = tmp_path / "work", tmp_path / "private", tmp_path / "home"
    for place in (work, private, home):
        place.mkdir()
    (work / "token").write_text("inert\n")
    (work / "keys").mkdir()
    (home / "login.json").write_text("inert\n")
    hidden = [work / "token", work / "keys", home / "login.json", private]
    sandbox = Sandbox(hidden=lambda: hidden)
    places = [Place(work), Place(private, writable=True), Place(home, writable=True)]
    given = sandbox.arguments(places, work, own=home)
    masked = ["--ro-bind", "/dev/null", str(work / "token"), "--tmpfs", str(work / "keys")]
    at = given.index("--chdir")
    assert given[at - len(masked) : at] == masked
    assert given.index(str(private)) < at - len(masked)
    assert str(home / "login.json") not in given
    os.link(work / "token", tmp_path / "token-again")
    with pytest.raises(SandboxError):
        sandbox.arguments([Place(work)], work)
    (tmp_path / "token-again").unlink()
    (work / "keys" / "inner").mkdir()
    with pytest.raises(SandboxError):
        Sandbox(hidden=lambda: [work / "keys"]).arguments(
            [Place(work), Place(work / "keys" / "inner")], work
        )
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(why)
    command = sandbox.wrap(
        ["/bin/sh", "-c", f"cat {work / 'token'}; echo ran"],
        workdir=work,
        writable=False,
        private=private,
        home=home,
        network=False,
    )
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    assert done.stdout == "ran\n", done.stderr


def test_a_place_given_in_a_hidden_directory_of_the_system_is_bound_over_its_mask(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory of the router's in the system that a place given lies in is hidden first,
    and the place bound over it: the place is shown, the rest of the directory is not."""
    system = tmp_path / "etc"
    (system / "router").mkdir(parents=True)
    (system / "router" / "ca.pem").write_text("inert\n")
    monkeypatch.setattr(boxes, "exposed", lambda: (system,))
    place = system / "router" / "ca.pem"
    given = Sandbox(hidden=lambda: [system / "router"]).arguments([Place(place)], tmp_path)
    masked = [
        at
        for at in range(len(given) - 1)
        if given[at : at + 2] == ["--tmpfs", str(system / "router")]
    ]
    bound = given.index(str(place))
    assert len(masked) == 1 and masked[0] < bound


def test_a_place_that_is_not_there_starts_nothing(machine: dict[str, Path]) -> None:
    with pytest.raises(SandboxError):
        SANDBOX.wrap(
            ["/bin/sh"],
            workdir=machine["workdir"] / "missing",
            writable=True,
            private=machine["private"],
            home=None,
        )


def test_the_relay_reaches_the_run_s_broker_from_inside_the_box(
    machine: dict[str, Path], tmp_path: Path
) -> None:
    why = _usable(tmp_path)
    if why is not None:
        pytest.skip(why)
    person = gateway(
        {"jira": {"getJiraIssue": lambda said: {"key": said.get("issueIdOrKey"), "said": said}}},
        deferred=True,
    )
    place = machine["private"].with_name(machine["private"].name + ".tools")
    caller = Caller("run_" + "1" * 32, "reviewer", "arun_" + "2" * 32)

    async def asked(command: list[str]) -> tuple[list[str], str]:
        parameters = StdioServerParameters(command=command[0], args=command[1:], env={})
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write) as session,
        ):
            await session.initialize()
            listed = [tool.name for tool in (await session.list_tools()).tools]
            read_back = await session.call_tool("jira__getJiraIssue", {"issueIdOrKey": "OPS-7"})
            return listed, "".join(getattr(part, "text", "") for part in read_back.content)

    with http(person, None) as url:
        bound = EndpointBinding.parse(
            {
                "name": "own-gateway",
                "profiles": ["reviewer"],
                "transport": "streamable_http",
                "url": url,
                "through_router": True,
            }
        )
        held = desk.Tools(lambda: [bound], lambda: audit.MemoryAudit(), lambda: datetime.now(UTC))
        with held.desk(caller, lambda: Terms(POLICY, IN_FORCE), place) as made:
            given = made.projection("claude-code", "reviewer")
            dispatch = SimpleNamespace(tools=given, scratch=machine["private"])
            # What the adapter boxes a client with, the relay's places among it, read-only:
            # its directory as the dispatch's own, though it lies among the router's places.
            command = SANDBOX.wrap(
                list(given.expected[desk.SERVER].target),
                workdir=machine["workdir"],
                writable=False,
                private=machine["private"],
                home=machine["login"],
                also=claude_code.shown(dispatch, {}),  # type: ignore[arg-type]
                relay=claude_code.relay(dispatch),  # type: ignore[arg-type]
            )
            listed, said = anyio.run(asked, command)
    assert listed == ["jira__getJiraIssue"]
    assert "OPS-7" in said
    assert [call for call in person.calls if call[0] != "search_tools"] == [
        ("jira__getJiraIssue", {"issueIdOrKey": "OPS-7"})
    ]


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


def test_a_subscription_run_is_given_the_relay_to_the_run_s_broker_and_shown_what_it_needs(
    tmp_path: Path,
) -> None:
    reads = {
        "out": [
            clients.claude_init(tools=clients.SEARCHING, servers=(("tools", "connected"),)),
            clients.claude_assistant(),
            clients.claude_result(),
        ]
    }
    program = clients.claude(tmp_path / "bin", reads)
    home = tmp_path / "login"
    home.mkdir(mode=0o700)
    seat = clients.seat(program, "claude-sonnet", home=home)
    held = desk.Tools(lambda: (), lambda: audit.MemoryAudit(), lambda: datetime.now(UTC))
    # The relay's Python and its installation where the box's system does not hold it.
    system = [one.resolve() for one in boxes.exposed()]
    beyond = (
        []
        if any(desk.installation().is_relative_to(one) for one in system)
        else [desk.installation()]
    )
    for number, where in ((1, None), (2, tmp_path / "private" / "arun.tools")):
        scratch = tmp_path / f"run-{number}"
        # The dispatch's desk makes its directory beside its scratch directory.
        place = desk_place(scratch) if where is None else where
        place.parent.mkdir(exist_ok=True)
        made = held.desk(
            Caller("run_" + "1" * 32, "reviewer", "arun_" + "2" * 32),
            lambda: Terms(POLICY, IN_FORCE),
            place,
        )
        boundary = Recording()
        with made:
            task = clients.task(
                tmp_path,
                seat,
                tools=made.projection("claude-code", "reviewer"),
                number=number,
            )
            assert task.scratch == scratch
            outcome = claude_code.ClaudeCode(sandbox=boundary).execute(seat, task)
        assert outcome.run.state == "succeeded", outcome.run.error
        [asked] = [one for one in boundary.asked if "--print" in one["command"]]  # type: ignore[attr-defined]
        if where is None:
            # Its own: shown as one of its places, wherever it lies.
            assert asked["relay"] == place
            assert asked["also"] == (desk.interpreter(), *beyond)
        else:
            # Another directory is no place of the dispatch's: shown besides, if at all.
            assert asked["relay"] is None
            assert asked["also"] == (desk.interpreter(), place, *beyond)


def test_a_projection_for_the_run_s_broker_holds_its_relay_and_nothing_beside_it(
    tmp_path: Path,
) -> None:
    relay = str(tmp_path / "arun.tools")
    made = relayed("claude-code", relay, "worker")
    entry = relay_entry("claude-code", relay)
    assert made.document == {"mcpServers": {"tools": entry}}
    also = {"also": made.also}

    def refused(document: dict[str, Any], **more: Any) -> None:
        with pytest.raises(ValueError, match="holds its relay and no other"):
            Projected.of(
                "claude-code", document, {}, profile="worker", relay=relay, **{**also, **more}
            )

    # Another server beside it, another program, other arguments, a variable or a setting
    # of its own, another name, another directory to start in: none is the relay.
    refused({"mcpServers": {"tools": entry, "notes": {"command": "/usr/bin/true"}}})
    refused({"mcpServers": {"tools": {**entry, "command": "/usr/bin/true"}}})
    refused({"mcpServers": {"tools": {**entry, "args": [*entry["args"], "--more"]}}})
    refused({"mcpServers": {"tools": {**entry, "env": {"PYTHONSTARTUP": "/tmp/x.py"}}}})
    refused({"mcpServers": {"tools": {**entry, "cwd": "/"}}})
    refused({"mcpServers": {"relay": entry}})
    # Nor is a box shown more than its Python, or a relay that names an endpoint.
    refused({"mcpServers": {"tools": entry}}, also=(*made.also, "/home"))
    refused({"mcpServers": {"tools": entry}}, endpoints=("own-gateway",))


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
