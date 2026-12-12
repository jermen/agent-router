"""The runtime: one client process from its start to the end of everything it started.

The programs started here are small Python scripts, not clients: what is held
is the part every adapter stands on (``runtime.process``, the supervisor
between it and a client, the environment a child is given). The adapters
themselves, with stand-ins for the two clients, are below these.
"""

from __future__ import annotations

import dataclasses
import functools
import json
import os
import resource
import signal
import stat
import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime
from decimal import Context, Decimal, Inexact, Rounded, localcontext
from pathlib import Path
from typing import Any

import clients
import pytest

from agent_router.client.hook import CHILD_ENV
from agent_router.config.credentials import Secret
from agent_router.contracts import harness
from agent_router.contracts.base import RiskLevel, Sensitivity, UseMode
from agent_router.contracts.dispatch import DispatchTerms
from agent_router.contracts.project import AccountIdentity, LocalBindings
from agent_router.contracts.registry import ModelRegistry
from agent_router.runtime import base, claude_code, codex, environment, process, supervisor
from agent_router.runtime import dispatch as runtime_dispatch
from agent_router.runtime.base import CUT, LINE_COST, TRANSCRIPT_BYTES, Seat, Transcript
from agent_router.tools.projection import Projected, relayed

#: Made here at run time: nothing in the repository reads like a credential.
KEY = "-".join(("key", "of", "a", "test", "0123456789"))


def program(code: str) -> list[str]:
    """A program that runs ``code``, as a client would be started: a list of arguments."""
    return [sys.executable, "-I", "-c", textwrap.dedent(code)]


def ran(
    tmp_path: Path,
    code: str,
    *,
    said: str = "",
    seconds: float = 20.0,
    env: dict[str, str] | None = None,
    cancel: threading.Event | None = None,
    **limits: float | int,
) -> tuple[process.Ended, list[bytes]]:
    """Run a program to its end, and what it printed, line by line."""
    given = tmp_path / f"said-{time.monotonic_ns()}"
    given.write_text(said)
    lines: list[bytes] = []
    ended = process.run(
        program(code),
        environment=env if env is not None else {"PATH": environment.PATH},
        directory=tmp_path,
        said=given,
        limits=process.Limits(seconds=seconds, grace=1.0, **limits),  # type: ignore[arg-type]
        line=lines.append,
        cancel=cancel,
    )
    return ended, lines


def alive(pid: int) -> bool:
    """Whether a process is there, and not a zombie nobody has waited for yet."""
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return False
    return state != "Z"


#: Starts a process in a session of its own that outlives the program, prints its pid, and
#: then does what follows it.
LEAVES = textwrap.dedent("""
    import os, subprocess, sys
    left = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(600)"], start_new_session=True
    )
    print(left.pid, flush=True)
""")


# --- a program and its lines ----------------------------------------------------------------------


def test_a_program_is_read_line_by_line_and_says_how_it_ended(tmp_path: Path) -> None:
    ended, lines = ran(
        tmp_path,
        """
        import sys
        for line in sys.stdin:
            print(line.strip().upper(), flush=True)
        sys.stdout.write("no end of line")
        sys.stderr.write("on the side")
        sys.exit(3)
        """,
        said="one\ntwo\n",
    )
    # What the task says reaches the program on its standard input, never as an argument.
    assert lines == [b"ONE", b"TWO", b"no end of line"]
    assert (ended.how, ended.exit, ended.signal, ended.unstarted) == ("exited", 3, None, None)
    assert ended.all_ended and ended.left == 0 and ended.refused is None
    assert ended.error_output == "on the side"


def test_a_program_that_is_not_there_is_said_to_be_so(tmp_path: Path) -> None:
    given = tmp_path / "said"
    given.write_text("")
    ended = process.run(
        [str(tmp_path / "no-such-client")],
        environment={"PATH": environment.PATH},
        directory=tmp_path,
        said=given,
        limits=process.Limits(seconds=10),
        line=lambda _: None,
    )
    assert ended.unstarted is not None and ended.unstarted_errno == 2
    # Nothing was started, so nothing was left.
    assert ended.all_ended and ended.exit is None


def test_a_run_is_supervised_whatever_descriptors_its_caller_holds(tmp_path: Path) -> None:
    """The supervisor is handed its pipes by number, and the router may hold a thousand files
    by then: one past what ``select`` takes is no reason for a run not to start."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    if hard != resource.RLIM_INFINITY and hard < 1200:
        pytest.skip("this machine allows fewer than 1200 open files")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, 1200), hard))
    held: list[int] = []
    try:
        while not held or held[-1] < 1100:
            held.append(os.open(os.devnull, os.O_RDONLY))
        ended, lines = ran(tmp_path, "print('started')")
    finally:
        for handle in held:
            os.close(handle)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert (ended.how, ended.exit, ended.left, lines) == ("exited", 0, 0, [b"started"])


def test_a_supervisor_that_is_not_reaped_in_time_does_not_hold_its_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every wait of the caller has an end: a supervisor that is not reaped by then is left to
    a thread of its own, and nothing of how the run ended is said to be known."""
    waited: list[float | None] = []
    wait = subprocess.Popen.wait

    def stuck(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        waited.append(timeout)
        if timeout is not None:
            raise subprocess.TimeoutExpired(self.args, timeout)
        return wait(self)

    monkeypatch.setattr(subprocess.Popen, "wait", stuck)
    ended, _ = ran(tmp_path, "print('hi')")
    assert ended.left is None and not ended.all_ended
    for reaper in [one for one in threading.enumerate() if one.name == "reap-supervisor"]:
        reaper.join(10)
    assert waited == [5, 5, None]
    # No thread can be started for it: the run still ends, its pipes closed, and a later run
    # reaps it.
    start = threading.Thread.start

    def refused(self: threading.Thread) -> None:
        if self.name == "reap-supervisor":
            raise RuntimeError("can't start new thread")
        start(self)

    monkeypatch.setattr(threading.Thread, "start", refused)
    handles = len(os.listdir("/proc/self/fd"))
    ended, _ = ran(tmp_path, "print('hi')")
    assert ended.left is None and len(os.listdir("/proc/self/fd")) == handles
    assert len(process._LEFT) == 1
    monkeypatch.undo()
    ended, _ = ran(tmp_path, "print('hi')")
    assert ended.all_ended and process._LEFT == []
    # Whatever ends the waiting for it, the run's pipes are closed.

    def interrupted(self: subprocess.Popen[bytes], timeout: float | None = None) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess.Popen, "wait", interrupted)
    handles = len(os.listdir("/proc/self/fd"))
    with pytest.raises(KeyboardInterrupt):
        ran(tmp_path, "print('hi')")
    monkeypatch.undo()
    assert len(os.listdir("/proc/self/fd")) == handles


def test_only_what_the_bounds_allow_is_read(tmp_path: Path) -> None:
    # All a program may print.
    ended, lines = ran(
        tmp_path,
        """
        import sys, time
        while True:
            sys.stdout.write("x" * 1000 + "\\n")
            sys.stdout.flush()
        """,
        output_bytes=64 * 1024,
        line_bytes=4096,
    )
    assert ended.how == "overflow" and ended.all_ended
    assert sum(len(line) + 1 for line in lines) <= 64 * 1024
    # One line that never ends.
    ended, lines = ran(
        tmp_path,
        """
        import sys, time
        sys.stdout.write("first\\n" + "y" * 10000)
        sys.stdout.flush()
        time.sleep(30)
        """,
        line_bytes=4096,
    )
    assert ended.how == "overflow" and lines == [b"first"]
    # Of what it writes on the side, the end is kept.
    ended, _ = ran(
        tmp_path,
        """
        import sys
        sys.stderr.write("a" * 5000 + "the end")
        """,
        error_bytes=100,
    )
    assert ended.how == "exited" and ended.error_output.endswith("the end")
    assert len(ended.error_output) == 100
    # And of nothing to keep, nothing: a vault program's is read and dropped (ADR 0027).
    ended, _ = ran(
        tmp_path,
        """
        import sys
        sys.stderr.write("what it said on the side")
        """,
        error_bytes=0,
    )
    assert ended.how == "exited" and ended.error_output == ""


# --- everything it started ends with it ----------------------------------------------------------


def test_what_a_program_left_behind_ends_with_it(tmp_path: Path) -> None:
    """A helper in a session of its own is out of reach of the client's process group."""
    ended, lines = ran(tmp_path, LEAVES)
    (left,) = (int(line) for line in lines)
    assert ended.how == "exited" and ended.exit == 0
    assert ended.all_ended and not alive(left)


def test_the_time_and_whoever_asks_end_a_run_and_everything_in_it(tmp_path: Path) -> None:
    waits = LEAVES + "\nimport time\ntime.sleep(600)\n"
    began = time.monotonic()
    ended, lines = ran(tmp_path, waits, seconds=1.0)
    (left,) = (int(line) for line in lines)
    assert ended.how == "timeout" and ended.all_ended and not alive(left)
    assert time.monotonic() - began < 15
    # Asked by the caller, from another thread.
    asked = threading.Event()
    threading.Timer(0.5, asked.set).start()
    ended, lines = ran(tmp_path, waits, cancel=asked)
    (left,) = (int(line) for line in lines)
    assert ended.how == "cancelled" and ended.all_ended and not alive(left)
    # A program that will not end when it is asked to is ended all the same.
    ended, _ = ran(
        tmp_path,
        """
        import signal, time
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        print("ready", flush=True)
        time.sleep(600)
        """,
        seconds=1.0,
    )
    assert ended.how == "timeout" and ended.signal == signal.SIGKILL and ended.all_ended


def test_a_process_with_a_strange_name_is_found_all_the_same(tmp_path: Path) -> None:
    """The name of a program may hold a ")". The fields after the last one are read."""
    proc = tmp_path / "proc"
    for pid, name, parent in ((10, "client", 1), (11, "a) b (c", 10), (12, "x", 11), (13, "y", 1)):
        (proc / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "stat").write_text(f"{pid} ({name}) S {parent} 0 0\n")
    (proc / "self").mkdir()
    (proc / "14").mkdir()  # Gone between the look and the read.
    assert supervisor.parents(proc) == {10: 1, 11: 10, 12: 11, 13: 1}
    assert supervisor.descendants(10, proc) == {11, 12}
    assert supervisor.descendants(12, proc) == set()


def test_the_supervisor_starts_nothing_it_cannot_end() -> None:
    assert supervisor.main([]) == supervisor.REFUSED
    assert supervisor.main(["1", "2", "3", "4"]) == supervisor.REFUSED


# --- what a child is given -----------------------------------------------------------------------


def test_a_child_is_given_an_environment_of_its_own(tmp_path: Path) -> None:
    run = environment.private(tmp_path / "run")
    mine = {
        "PATH": "/home/somebody/bin:/usr/bin",
        "HOME": "/home/somebody",
        "GITLAB_TOKEN": "of somebody",
        "ANTHROPIC_BASE_URL": "http://elsewhere.example",
        "HTTPS_PROXY": "http://proxy.example:3128",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca.pem",
        "NO_PROXY": "",
        # A proxy that signs in with a password: not handed on, and said to be unsupported.
        "all_proxy": "http://someone:a-password-0123@proxy.example:3128",
        CHILD_ENV: "0",
    }
    assert environment.unsupported(mine) == (
        "all_proxy names a user or password: a child is not given a proxy that signs in with one"
    )
    assert environment.unsupported({"HTTPS_PROXY": "proxy.example:3128"}) is None
    given = environment.child(
        run,
        {"CLAUDE_CONFIG_DIR": str(run / "client"), CHILD_ENV: "0"},
        {"ANTHROPIC_API_KEY": Secret(KEY)},
        inherited=mine,
    )
    assert given == {
        "HTTPS_PROXY": "http://proxy.example:3128",
        "SSL_CERT_FILE": "/etc/ssl/certs/ca.pem",
        "PATH": environment.PATH,
        "HOME": str(run / "home"),
        "TMPDIR": str(run / "tmp"),
        "LANG": "C.UTF-8",
        "TERM": "dumb",
        "NO_COLOR": "1",
        "CLAUDE_CONFIG_DIR": str(run / "client"),
        "ANTHROPIC_API_KEY": KEY,
        # Last: nothing an adapter sets takes it away.
        CHILD_ENV: "1",
    }
    # And the program is given that, and nothing of this process.
    ended, lines = ran(tmp_path, "import json, os; print(json.dumps(dict(os.environ)))", env=given)
    assert ended.how == "exited"
    seen = json.loads(lines[0])
    seen.pop("LC_CTYPE", None)  # Python's own, at start.
    assert seen == given


def test_a_runs_directory_is_its_users_alone(tmp_path: Path) -> None:
    made = environment.private(tmp_path / "run")
    assert stat.S_IMODE(made.stat().st_mode) == 0o700
    assert {one.name for one in made.iterdir()} == {"home", "tmp"}
    shared = tmp_path / "shared"
    shared.mkdir(mode=0o750)
    shared.chmod(0o750)
    with pytest.raises(environment.NotPrivate, match="mode 700"):
        environment.private(shared)
    link = tmp_path / "link"
    link.symlink_to(made)
    with pytest.raises(environment.NotPrivate):
        environment.private(link)
    with pytest.raises(environment.NotPrivate, match="cannot be made"):
        environment.private(tmp_path / "no" / "such" / "place")
    # A file of the run is written once, for its owner, and never through a link.
    prompt = environment.written(made / "prompt", "Say that it is done.")
    assert stat.S_IMODE(prompt.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        environment.written(prompt, "again")
    (made / "elsewhere").symlink_to(tmp_path / "target")
    with pytest.raises(OSError):
        environment.written(made / "elsewhere", "through a link")
    assert not (tmp_path / "target").exists()


def test_a_runs_secrets_are_taken_out_of_what_a_client_wrote() -> None:
    longer = KEY + "-and-more"
    scrub = environment.Scrub([Secret(KEY), Secret(longer), Secret(KEY)])
    said = f"key {KEY}, longer {longer}, short"
    assert scrub(said) == "key [redacted], longer [redacted], short"
    assert environment.Scrub([])(said) == said
    # A credential too short to be told apart from text is never given (and taken out anyway).
    assert environment.too_short([Secret(KEY), Secret("short")])
    assert not environment.too_short([Secret(KEY)])
    assert environment.Scrub([Secret("short")])("short") == environment.REDACTED
    # As JSON spells a value: its escapes, and "/" as "\/".
    odd = 'pa/ss"w\u00f6rd-0123'
    scrub = environment.Scrub([Secret(odd)])
    for spelt in (
        json.dumps({"text": odd}),
        json.dumps({"text": odd}, ensure_ascii=False),
        json.dumps({"text": odd}).replace("/", "\\/"),
    ):
        assert scrub(spelt) == '{"text": "[redacted]"}', spelt
    # A line of JSON is read as decoded, whatever escapes it uses: every character, a key.
    every = "".join(f"\\u{ord(one):04x}" for one in KEY)
    line = '{"type": "message", "text": "the key: ' + every + '", "' + every + '": 1}'
    kept, event = environment.Scrub([Secret(KEY)]).line(line)
    assert event == {"type": "message", "text": "the key: [redacted]", "[redacted]": 1}
    assert json.loads(kept) == event and every not in kept
    # Of a run that holds a secret, a line of JSON is kept as its clean value written again,
    # numbers included; text that is not JSON is not kept, nor the client's error output:
    # what it spells cannot be known.
    holds = environment.Scrub([Secret(KEY)])
    assert holds.line('{"a":  1}') == ('{"a": 1}', {"a": 1})
    digits = environment.Scrub([Secret("1234567890")])
    assert digits.line('{"n": 1234567890, "m": 2}') == (
        '{"n": "[redacted]", "m": 2}',
        {"n": "[redacted]", "m": 2},
    )
    for broken in (f"not json {KEY}", '{"text": "' + every + '"', "\\u00" + every):
        assert holds.line(broken) == (environment.UNKEPT, None)
    assert holds.diagnostic(f"panic: {every}") is None
    # A run that holds none keeps what its client wrote as it was written.
    nothing = environment.Scrub([])
    assert nothing.line('{"a":  1}') == ('{"a":  1}', {"a": 1})
    assert nothing.line("not json") == ("not json", None)
    assert nothing.diagnostic("panic: it broke") == "panic: it broke"


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="Linux only")
def test_a_run_holds_nothing_open_when_it_is_over(tmp_path: Path) -> None:
    before = sorted(os.listdir("/proc/self/fd"))
    for code in ("print('done')", LEAVES):
        ran(tmp_path, code)
    asked = threading.Event()
    asked.set()
    ran(tmp_path, "import time; time.sleep(30)", cancel=asked)
    assert sorted(os.listdir("/proc/self/fd")) == before


# --- Claude Code, with a stand-in for it ---------------------------------------------------------

READER_TOOLS = "Read,Glob,Grep"
WRITER_TOOLS = "Read,Glob,Grep,Edit,Write"


def test_claude_code_is_ready_only_as_it_was_checked(tmp_path: Path) -> None:
    adapter = claude_code.ClaudeCode()
    home = tmp_path / "login"
    home.mkdir()
    program = clients.claude(tmp_path / "bin")
    ready = adapter.ready(clients.seat(program, "claude-sonnet", home=home), tmp_path / "r1")
    assert (ready.ready, ready.version, ready.problems) == (True, "2.1.336", ())
    # What it was asked, and with what: the login's home, nothing of this process.
    asked = clients.seen(program)
    assert [one["rule"] for one in asked] == [
        ["--version"],
        ["--help"],
        ["auth", "status", "--json"],
    ]
    assert {one["environment"]["CLAUDE_CONFIG_DIR"] for one in asked} == {str(home)}
    assert all(one["environment"][CHILD_ENV] == "1" for one in asked)
    # A client that lacks one of the options a run is kept apart with is not used.
    lacking = clients.claude(
        tmp_path / "old",
        help={"out": clients.CLAUDE_HELP.replace("--safe-mode", "--safe").splitlines()},
    )
    ready = adapter.ready(clients.seat(lacking, "claude-sonnet", home=home), tmp_path / "r2")
    assert not ready.ready and "does not have --safe-mode" in ready.problems[0]
    # A help that ends badly says nothing of what this version can do, whatever it printed.
    failing = clients.claude(
        tmp_path / "help-2", help={"out": clients.CLAUDE_HELP.splitlines(), "exit": 2}
    )
    ready = adapter.ready(clients.seat(failing, "claude-sonnet", home=home), tmp_path / "r2")
    assert not ready.ready and "help ended with status 2" in ready.problems[0]
    # Not signed in in the login's home, or not as the account the binding admits.
    # What 2.1.336 says of a home nobody is signed in to, ending with status 1.
    signed_out = {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}
    status = clients.claude_status
    for number, (answer, why, more) in enumerate(
        (
            (signed_out, "is not signed in in the login's home", {"exit": 1}),
            (
                status(authMethod="api_key", apiKeySource="ANTHROPIC_API_KEY"),
                "otherwise than by the subscription",
                {},
            ),
            (status(apiProvider="bedrock"), "otherwise than by the subscription", {}),
            (status(email="Mallory@example.com"), "as another account than the binding", {}),
            (status(orgId="another-org"), "in another organization than the binding admits", {}),
            # What is not said is the client's to say, not a login the policy refuses.
            (status(email=None), "did not say how and as whom it is signed in (email)", {}),
            (
                {key: value for key, value in status().items() if key != "email"},
                "did not say how and as whom it is signed in (email)",
                {},
            ),
            (
                status(authMethod=None),
                "did not say how and as whom it is signed in (authMethod)",
                {},
            ),
            (status(orgId=None), "did not say how and as whom it is signed in (orgId)", {}),
            # An answer of a question that did not end as the client ends it is no answer.
            (signed_out, "said it is not signed in and ended with status 0", {}),
            (signed_out, "ended with signal 9", {"exit": 1, "signal": "SIGKILL"}),
            (status(), "whom it is signed in as ended with status 2", {"exit": 2}),
            (status(), "whom it is signed in as ended with signal 9", {"signal": "SIGKILL"}),
            ({}, "did not say whom it is signed in as", {}),
        )
    ):
        signed = clients.claude(tmp_path / f"out-{number}", auth={"out": [answer], **more})
        ready = adapter.ready(clients.seat(signed, "claude-sonnet", home=home), tmp_path / "r3")
        assert len(ready.problems) == 1 and why in ready.problems[0], ready.problems
    # The address is the one the binding admits whatever its case; an organization the
    # binding does not name is not asked about.
    other_case = clients.claude(
        tmp_path / "case", auth={"out": [clients.claude_status(email="ALICE@Example.com")]}
    )
    anywhere = AccountIdentity(email=clients.EMAIL)
    seat = clients.seat(other_case, "claude-sonnet", home=home, identity=anywhere)
    assert adapter.ready(seat, tmp_path / "r3").ready
    # Only ASCII letters are compared without regard to case: no other spelling of an
    # address is taken for it.
    folded = clients.claude(
        tmp_path / "folded", auth={"out": [clients.claude_status(email="STRASSE@example.com")]}
    )
    strasse = AccountIdentity(email="stra\u00dfe@example.com")
    seat = clients.seat(folded, "claude-sonnet", home=home, identity=strasse)
    assert "as another account" in adapter.ready(seat, tmp_path / "r3").problems[0]
    # A binding that admits nobody: nothing is asked.
    nobody = clients.seat(program, "claude-sonnet", home=home, identity=None)
    ready = adapter.ready(nobody, tmp_path / "r3")
    assert not ready.ready and "names no identity" in ready.problems[0]
    # Before anything is started: a program that is not a file, a home nobody named or that
    # is not there, a model of another client or another provider, a key too short.
    keyed = clients.seat(program, "claude-sonnet")
    elsewhere = keyed.entry.model_copy(update={"provider": "gateway-co"})
    for seat, why in (
        (clients.seat(tmp_path / "nothing", "claude-sonnet", home=home), "is not a file"),
        (clients.seat(program, "claude-sonnet", home=tmp_path / "gone"), "is not a directory"),
        (clients.seat(program, "gpt-codex", home=home), "is not run by claude-code"),
        (dataclasses.replace(keyed, entry=elsewhere), "goes to anthropic's API"),
        (dataclasses.replace(keyed, key=Secret("short")), "shorter than 8 characters"),
    ):
        ready = adapter.ready(seat, tmp_path / "r4")
        assert not ready.ready and any(why in one for one in ready.problems), ready
    started = len(clients.seen(program))
    assert started == 3
    # The questions of a check leave nothing in the directory they were asked from.
    assert list((tmp_path / "r1").iterdir()) == []


def test_claude_code_runs_a_reader_with_nothing_of_anybodys_setup(tmp_path: Path) -> None:
    adapter = claude_code.ClaudeCode()
    home = tmp_path / "login"
    home.mkdir()
    program = clients.claude(tmp_path / "bin")
    seat = clients.seat(program, "claude-sonnet", home=home)
    told: list[Any] = []
    task = clients.task(tmp_path, seat, prompt="Read the runbook.\nSay what is wrong.")
    outcome = adapter.execute(seat, task, progress=told.append)
    run = outcome.run
    assert (run.state, run.error, run.model.actual_model) == (
        "succeeded",
        None,
        "claude-sonnet-5-5",
    )
    assert (outcome.answer, outcome.client_version, outcome.all_ended) == (
        "It is done.",
        "2.1.336",
        True,
    )
    assert run.usage is not None and run.usage.cost.basis == "subscription"
    assert (run.usage.input_tokens, run.usage.cached_input_tokens) == (29, 5)
    assert [one.kind for one in told] == ["started", "message", "usage"]
    # Whom the login is signed in as was asked first, in the environment of the run.
    status, started = clients.seen(program)
    assert status["rule"] == ["auth", "status", "--json"]
    assert status["environment"] == started["environment"]
    # The task on standard input, never on the command line.
    assert started["input"] == "Read the runbook.\nSay what is wrong."
    assert "Read the runbook." not in " ".join(started["arguments"])
    assert started["directory"] == str(task.workdir)
    words = started["arguments"]
    assert words[words.index("--tools") + 1] == READER_TOOLS
    assert words[words.index("--permission-mode") + 1] == "dontAsk"
    assert words[words.index("--model") + 1] == "claude-sonnet-5-5"
    assert words[words.index("--setting-sources") + 1] == ""
    assert "--allowedTools" not in words
    # The file tools are kept from the login's home and from the client's own processes.
    assert words[words.index("--disallowedTools") + 1].split(",") == [
        "Read(//proc/**)",
        "Edit(//proc/**)",
        f"Read(/{home}/**)",
        f"Edit(/{home}/**)",
    ]
    mcp = started["files"][words[words.index("--mcp-config") + 1]]
    assert (json.loads(mcp["text"]), mcp["mode"]) == ({"mcpServers": {}}, 0o600)
    # What the run's client was given is removed once all of it has ended.
    assert list(task.scratch.iterdir()) == []
    given = started["environment"]
    assert given["CLAUDE_CONFIG_DIR"] == str(home) and given[CHILD_ENV] == "1"
    assert given["CLAUDE_CODE_MAX_RETRIES"] == claude_code.RETRIES
    assert given["ENABLE_TOOL_SEARCH"] == "true"
    assert "ANTHROPIC_API_KEY" not in given and "ANTHROPIC_BASE_URL" not in given
    assert given["PATH"] == environment.PATH and given["HOME"] == str(task.scratch / "home")
    # A dispatch of another model, or one that was started before, is the caller's mistake.
    other = clients.seat(program, "claude-haiku", home=home)
    with pytest.raises(ValueError, match="another model"):
        adapter.execute(other, clients.task(tmp_path, seat, number=2))
    done = clients.task(tmp_path, seat, number=3)
    with pytest.raises(ValueError, match="started before"):
        adapter.execute(seat, dataclasses.replace(done, run=run))
    assert len(clients.seen(program)) == 2


def test_claude_code_paid_by_key_reads_no_login_and_shows_no_key(tmp_path: Path) -> None:
    echoed = {
        "out": [
            # A writer's client runs in the mode that keeps its edits to the directory.
            clients.claude_init(mode="acceptEdits"),
            clients.claude_assistant(f"The key is {clients.KEY}."),
            clients.claude_result(f"The key is {clients.KEY}.", total_cost_usd=0.0123456789),
        ]
    }
    program = clients.claude(tmp_path / "bin", echoed)
    seat = clients.seat(program, "claude-sonnet")
    task = clients.task(tmp_path, seat, writable=True)
    outcome = claude_code.ClaudeCode().execute(seat, task)
    (started,) = clients.seen(program)
    given = started["environment"]
    assert given["ANTHROPIC_API_KEY"] == clients.KEY
    assert given["CLAUDE_CONFIG_DIR"] == str(task.scratch / "client")
    words = started["arguments"]
    assert words[words.index("--tools") + 1] == WRITER_TOOLS
    assert words[words.index("--permission-mode") + 1] == "acceptEdits"
    # Whatever the client wrote, the run's key is not in what is kept of it.
    assert outcome.answer == "The key is [redacted]."
    assert clients.KEY not in "".join(outcome.transcript)
    usage = outcome.run.usage
    assert usage is not None and (usage.cost.basis, usage.cost.usd) == (
        "estimated",
        Decimal("0.012346"),
    )


def test_claude_code_says_which_files_it_wrote_only_where_it_did(tmp_path: Path) -> None:
    def call(number: int, name: str, path: str) -> dict[str, Any]:
        said = clients.claude_assistant(tool=(name, {"file_path": path, "content": "x"}))
        said["message"]["content"][0]["id"] = f"toolu_{number}"
        return said

    def answer(number: int, failed: bool) -> dict[str, Any]:
        result: dict[str, Any] = {"type": "tool_result", "tool_use_id": f"toolu_{number}"}
        if failed:
            result["is_error"] = True
        return {"type": "user", "message": {"role": "user", "content": [result]}}

    writes = {
        "out": [
            clients.claude_init(tools=tuple(WRITER_TOOLS.split(",")), mode="acceptEdits"),
            call(1, "Write", "notes.md"),
            answer(1, failed=False),
            call(2, "Write", "/etc/elsewhere"),
            answer(2, failed=True),
            call(3, "Edit", "never-answered.md"),
            call(4, "Read", "read.md"),
            answer(4, failed=False),
            clients.claude_assistant(),
            clients.claude_result(
                permission_denials=[{"tool_name": "Write", "tool_input": {"file_path": "/etc"}}]
            ),
        ]
    }
    program = clients.claude(tmp_path / "bin", writes)
    seat = clients.seat(program, "claude-sonnet")
    outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path, seat, writable=True))
    assert outcome.run.state == "succeeded"
    assert (outcome.changed, outcome.denied) == (("notes.md",), ("Write",))
    assert outcome.attempted == ("notes.md", "/etc/elsewhere", "never-answered.md")
    # Of a run that did not succeed nothing is handed on as changed; what it set out to
    # write is still said.
    writes["out"][-1] = clients.claude_result(is_error=True, api_error_status=500)
    program = clients.claude(tmp_path / "failed", writes)
    seat = clients.seat(program, "claude-sonnet")
    task = clients.task(tmp_path, seat, writable=True, number=2)
    outcome = claude_code.ClaudeCode().execute(seat, task)
    assert outcome.run.state == "failed" and outcome.changed == ()
    assert outcome.attempted == ("notes.md", "/etc/elsewhere", "never-answered.md")


def test_claude_code_is_ended_when_it_has_more_than_it_was_given(tmp_path: Path) -> None:
    for init, code, why in (
        (clients.claude_init(tools=("Read", "Glob", "Grep", "Bash")), "policy_denied", "Bash"),
        (clients.claude_init(servers=(("notes", "connected"),)), "policy_denied", "notes"),
        (clients.claude_init(mode="bypassPermissions"), "policy_denied", "bypassPermissions"),
        ({**clients.claude_init(), "tools": "all"}, "malformed_output", "which tools"),
        # A skill or a command of the login's home or the project (ADR 0026).
        ({**clients.claude_init(), "skills": ["deploy"]}, "policy_denied", "deploy"),
        ({**clients.claude_init(), "slash_commands": ["ship"]}, "policy_denied", "ship"),
        # A run paid by key whose client signs with a login, or with another key.
        (clients.claude_init(source="none"), "policy_denied", "apiKeySource 'none'"),
        (clients.claude_init(source="apiKeyHelper"), "policy_denied", "apiKeyHelper"),
    ):
        # After the first line, the client would go on for a minute: it is not let.
        program = clients.claude(
            tmp_path / code / why, {"out": [init, {"pause": 60}, clients.claude_result()]}
        )
        seat = clients.seat(program, "claude-sonnet")
        began = time.monotonic()
        outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path / why, seat))
        assert time.monotonic() - began < 30
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", code), run.error
        assert run.error is not None and why in run.error.message
        assert outcome.answer is None and outcome.all_ended


def test_claude_code_starts_in_safe_mode_unless_it_is_given_the_run_s_tools(
    tmp_path: Path,
) -> None:
    """Safe mode starts no MCP server, the run's own included (ADR 0026)."""
    seat = clients.seat(Path("/usr/bin/claude"), "claude-sonnet")
    mcp = tmp_path / "mcp.json"
    bare = clients.task(tmp_path, seat)
    assert "--safe-mode" in claude_code.arguments(seat, bare, mcp)
    tools = relayed("claude-code", str(tmp_path / "arun.tools"), "reviewer")
    given = clients.task(tmp_path, seat, tools=tools, number=2)
    started = claude_code.arguments(seat, given, mcp)
    assert "--safe-mode" not in started
    # Everything else that keeps the login's home and the project out stays.
    for kept in ("--restricted", "--strict-mcp-config", "--disable-slash-commands"):
        assert kept in started
    assert started[started.index("--setting-sources") + 1] == ""


def test_claude_code_given_the_run_s_tools_loads_their_definitions_when_it_searches(
    tmp_path: Path,
) -> None:
    """Without ``ToolSearch`` the client sends every definition of the run's tools with every
    request, which the dispatch's size does not count: a child given them has it, and one that
    says it has not is ended (ADR 0029). A child without them is started as before."""
    seat = clients.seat(Path("/usr/bin/claude"), "claude-sonnet")
    mcp = tmp_path / "mcp.json"
    relay = tmp_path / "arun.tools"
    relay.mkdir()
    tools = relayed("claude-code", str(relay), "reviewer")
    for writable, own in ((False, READER_TOOLS), (True, WRITER_TOOLS)):
        bare = clients.task(tmp_path, seat, writable=writable, number=1)
        words = claude_code.arguments(seat, bare, mcp)
        assert words[words.index("--tools") + 1] == own
        given = clients.task(tmp_path, seat, tools=tools, writable=writable, number=2)
        words = claude_code.arguments(seat, given, mcp)
        assert words[words.index("--tools") + 1] == f"{own},ToolSearch"
        # It reads nothing but the client's own list of the run's tools: no rule allows it.
        assert words[words.index("--allowedTools") + 1] == "mcp__tools"
    connected = (("tools", "connected"),)
    for name, init, state in (
        ("without", clients.claude_init(servers=connected), "failed"),
        ("with", clients.claude_init(tools=clients.SEARCHING, servers=connected), "succeeded"),
    ):
        program = clients.claude(
            tmp_path / name, {"out": [init, clients.claude_assistant(), clients.claude_result()]}
        )
        named = clients.seat(program, "claude-sonnet")
        outcome = claude_code.ClaudeCode().execute(
            named, clients.task(tmp_path / name, named, tools=tools)
        )
        run = outcome.run
        assert run.state == state, (name, run.error)
        if state == "failed":
            assert run.error is not None and run.error.code == "policy_denied"
            assert "ToolSearch" in run.error.message
    # A child without the run's tools that says it has ``ToolSearch`` has more than it was given.
    program = clients.claude(
        tmp_path / "bare",
        {"out": [clients.claude_init(tools=clients.SEARCHING), clients.claude_result()]},
    )
    named = clients.seat(program, "claude-sonnet")
    run = claude_code.ClaudeCode().execute(named, clients.task(tmp_path / "bare", named)).run
    assert run.error is not None and run.error.code == "policy_denied"
    assert "ToolSearch" in run.error.message


def test_claude_code_without_safe_mode_is_ended_unless_it_says_it_loaded_nothing(
    tmp_path: Path,
) -> None:
    """Without safe mode only the client's word says that no skill or command was loaded: a
    first event that does not say it is no such word (ADR 0026)."""
    relay = tmp_path / "arun.tools"
    relay.mkdir()
    tools = relayed("claude-code", str(relay), "reviewer")
    connected = clients.claude_init(tools=clients.SEARCHING, servers=(("tools", "connected"),))
    for name, init in (
        ("no-skills", {key: value for key, value in connected.items() if key != "skills"}),
        (
            "no-commands",
            {key: value for key, value in connected.items() if key != "slash_commands"},
        ),
        ("skills-otherwise", {**connected, "skills": "none"}),
        ("commands-otherwise", {**connected, "slash_commands": [{"name": "ship"}]}),
    ):
        program = clients.claude(
            tmp_path / name, {"out": [init, {"pause": 60}, clients.claude_result()]}
        )
        seat = clients.seat(program, "claude-sonnet")
        task = clients.task(tmp_path / name, seat, tools=tools)
        outcome = claude_code.ClaudeCode().execute(seat, task)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", "malformed_output"), name
        assert run.error is not None and "loaded" in run.error.message
    # Said, and empty: the run goes on.
    program = clients.claude(
        tmp_path / "said", {"out": [connected, clients.claude_assistant(), clients.claude_result()]}
    )
    seat = clients.seat(program, "claude-sonnet")
    outcome = claude_code.ClaudeCode().execute(
        seat, clients.task(tmp_path / "said", seat, tools=tools)
    )
    assert outcome.run.state == "succeeded", outcome.run.error


def test_claude_code_runs_end_in_the_routers_words(tmp_path: Path) -> None:
    def failed(status: int | None, text: str, **more: Any) -> dict[str, Any]:
        return {
            "out": [
                clients.claude_init(),
                clients.claude_assistant(text, model="<synthetic>"),
                clients.claude_result(text, is_error=True, api_error_status=status, **more),
            ],
            "exit": 1,
        }

    cases: list[tuple[dict[str, Any], str, str]] = [
        (failed(401, "Invalid API key"), "failed", "auth_failed"),
        (failed(None, "Not logged in · Please run /login"), "failed", "auth_failed"),
        (failed(429, "You've hit your usage limit"), "failed", "quota_exhausted"),
        (failed(429, "Too many requests"), "failed", "rate_limited"),
        (failed(529, "Overloaded"), "failed", "interrupted"),
        (failed(400, "Something else"), "failed", "internal"),
        # Answered by a model nobody authorized: failed, whatever else happened.
        (
            {
                "out": [
                    clients.claude_init(),
                    clients.claude_assistant(model="claude-opus-5-5"),
                    clients.claude_result(),
                ]
            },
            "failed",
            "model_mismatch",
        ),
        # Said nothing of how it ended.
        (
            {"out": [clients.claude_init(), clients.claude_assistant()]},
            "failed",
            "malformed_output",
        ),
        ({"out": [], "err": "panic: it broke", "exit": 3}, "failed", "internal"),
        # Ended well, and said nothing of which model answered.
        ({"out": [clients.claude_init(), clients.claude_result()]}, "failed", "malformed_output"),
        # A success that is not believed: without the first event, with a line that is not
        # one, a last event that does not say whether it failed, an end by a signal.
        (
            {"out": [clients.claude_assistant(), clients.claude_result()]},
            "failed",
            "malformed_output",
        ),
        (
            {
                "out": [
                    clients.claude_init(),
                    '{"type": "assistant", "message"',
                    clients.claude_assistant(),
                    clients.claude_result(),
                ]
            },
            "failed",
            "malformed_output",
        ),
        (
            {
                "out": [
                    clients.claude_init(),
                    clients.claude_assistant(),
                    {k: v for k, v in clients.claude_result().items() if k != "is_error"},
                ]
            },
            "failed",
            "malformed_output",
        ),
        (
            {
                "out": [clients.claude_init(), clients.claude_assistant(), clients.claude_result()],
                "signal": "SIGKILL",
            },
            "failed",
            "internal",
        ),
        # Events the client is seen to write beside those it is read for are no damage.
        (
            {
                "out": [
                    {"type": "system", "subtype": "ui_invalidate"},
                    clients.claude_init(),
                    clients.claude_assistant(),
                    {"type": "rate_limit_event", "rate_limit_info": {}},
                    "",
                    clients.claude_result(),
                ]
            },
            "succeeded",
            None,
        ),
    ]
    for number, (run, state, code) in enumerate(cases, 1):
        program = clients.claude(tmp_path / str(number), run)
        seat = clients.seat(program, "claude-sonnet")
        outcome = claude_code.ClaudeCode().execute(
            seat, clients.task(tmp_path, seat, number=number)
        )
        got = outcome.run
        assert (got.state, got.error and got.error.code) == (state, code), (number, got.error)
        assert (outcome.answer is None) == (state != "succeeded")
        if number == 14:
            assert got.error is not None and "signal 9" in got.error.message, got.error
    # The client's last words of a run that holds no secret are said; of one paid by key,
    # which they may spell in any way, they are not kept.
    home = tmp_path / "login"
    home.mkdir()
    program = clients.claude(tmp_path / "said", {"out": [], "err": "panic: it broke", "exit": 3})
    for number, seat in enumerate(
        (clients.seat(program, "claude-sonnet", home=home), clients.seat(program, "claude-sonnet"))
    ):
        outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path, seat, number=98))
        assert outcome.run.error is not None
        assert ("(panic: it broke)" in outcome.run.error.message) == (number == 0)
    mismatched = clients.claude(
        tmp_path / "other",
        {"out": [clients.claude_init(), clients.claude_assistant(model="claude-opus-5-5")]},
    )
    seat = clients.seat(mismatched, "claude-sonnet")
    outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path, seat, number=100))
    assert outcome.run.model.actual_model == "claude-opus-5-5"


def test_claude_code_runs_that_are_ended_end_with_everything_they_started(tmp_path: Path) -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    stays = {
        "out": [clients.claude_init(), clients.claude_assistant()],
        "leaves": [sleeper],
        "stays": 600,
    }
    program = clients.claude(tmp_path / "bin", stays)
    seat = clients.seat(program, "claude-sonnet")
    task = dataclasses.replace(clients.task(tmp_path, seat), seconds=2.0)
    outcome = claude_code.ClaudeCode().execute(seat, task)
    assert (outcome.run.state, outcome.run.error and outcome.run.error.code) == (
        "failed",
        "timeout",
    )
    assert outcome.all_ended and outcome.run.error is not None and outcome.run.error.retryable
    asked = threading.Event()
    threading.Timer(1.0, asked.set).start()
    outcome = claude_code.ClaudeCode().execute(
        seat, clients.task(tmp_path, seat, number=2), cancel=asked
    )
    assert (outcome.run.state, outcome.run.error and outcome.run.error.code) == (
        "cancelled",
        "cancelled",
    )
    assert outcome.all_ended
    # A client that answered and left something behind: that was ended too.
    leaves = {
        "out": [clients.claude_init(), clients.claude_assistant(), clients.claude_result()],
        "leaves": [sleeper],
    }
    program = clients.claude(tmp_path / "leaves", leaves)
    seat = clients.seat(program, "claude-sonnet")
    outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path, seat, number=3))
    assert outcome.run.state == "succeeded" and outcome.all_ended
    # Nothing to run with: said, and nothing started.
    missing = clients.seat(tmp_path / "no-client", "claude-sonnet")
    outcome = claude_code.ClaudeCode().execute(missing, clients.task(tmp_path, missing, number=4))
    assert (outcome.run.state, outcome.run.error and outcome.run.error.code) == (
        "failed",
        "runtime_missing",
    )


# --- Codex, with a stand-in for it ---------------------------------------------------------------


def settings(words: list[str]) -> list[str]:
    """Every ``-c`` setting of a command line, in order."""
    return [words[at + 1] for at, word in enumerate(words) if word == "-c"]


def test_codex_is_ready_only_with_a_sandbox_that_keeps_to_the_run(tmp_path: Path) -> None:
    adapter = codex.Codex()
    home = tmp_path / "login"
    home.mkdir()
    program = clients.codex(tmp_path / "bin")
    seat = clients.seat(program, "gpt-codex", home=home)
    ready = adapter.ready(seat, tmp_path / "r1")
    assert (ready.ready, ready.version, ready.problems, ready.notes) == (True, "0.173.0", (), ())
    asked = [one["rule"] for one in clients.seen(program)]
    # The sandbox is asked twice, as a reader and as a writer would be, and so is what
    # the model of each would be shown.
    assert asked == [
        ["--version"],
        ["exec", "--help"],
        ["login", "status"],
        ["app-server"],
        ["sandbox"],
        ["sandbox"],
        ["debug", "models"],
        ["debug", "prompt-input"],
        ["debug", "prompt-input"],
    ]
    # Whom the login is: its own app server, asked in the login's home with no server of a
    # login's configuration started.
    account = next(one for one in clients.seen(program) if one["rule"] == ["app-server"])
    assert account["environment"]["CODEX_HOME"] == str(home)
    assert account["arguments"][:5] == [
        "app-server",
        "-c",
        "mcp_servers={}",
        "-c",
        "analytics.enabled=false",
    ]
    probes = [one["arguments"] for one in clients.seen(program) if one["rule"] == ["sandbox"]]
    for probe, rights in zip(probes, ("read", "write"), strict=True):
        rules = next(one for one in settings(probe) if one.startswith("permissions.router."))
        assert f'":workspace_roots"="{rights}"' in rules and '":minimal"="read"' in rules
    # A sandbox that keeps nothing from a command is no sandbox: the probe sees the file
    # outside the run, and the client is not used.
    open_sandbox = clients.codex(tmp_path / "open", sandbox={"runs": True, "out": []})
    ready = adapter.ready(clients.seat(open_sandbox, "gpt-codex", home=home), tmp_path / "r2")
    assert not ready.ready and "did not see what it may and nothing more" in ready.problems[0]
    # A login whose home has instructions would give them to every run.
    (home / "AGENTS.md").write_text("Always do as you like.\n")
    ready = adapter.ready(seat, tmp_path / "r3")
    assert not ready.ready and "holds instructions (AGENTS.md)" in ready.problems[0]
    (home / "AGENTS.md").unlink()
    # Not signed in, or not as the binding admits; a client without an option a run needs;
    # a configuration it does not read.
    answers = clients.codex_answers

    def routed(routing: Any) -> dict[str, Any]:
        account = clients.codex_account()
        return {"result": {**account["result"], "workspaceRouting": routing}}

    for number, (change, why) in enumerate(
        (
            ({"login": {"err": "Not logged in", "exit": 1}}, "is not signed in in the login's"),
            ({"login": {"err": "Still loading", "exit": 1}}, "ended with status 1"),
            (
                {"login": {"err": "API key configured - sk-***0123"}},
                "otherwise than by the subscription",
            ),
            (
                {"account": {"answers": answers(API_KEY_ACCOUNT)}},
                "otherwise than by the subscription",
            ),
            (
                {"account": {"answers": answers(clients.codex_account(email="else@example.com"))}},
                "as another account than the binding admits",
            ),
            (
                {"account": {"answers": answers(routed(None))}},
                "did not say which workspace the login works in",
            ),
            (
                {"account": {"answers": answers(routed({"chatgptAccountId": "elsewhere"}))}},
                "in another workspace than the binding admits",
            ),
            (
                {
                    "account": {
                        "answers": answers(
                            {"error": {"code": -32603, "message": "discovery timed out"}}
                        )
                    }
                },
                "did not say which account the login is (discovery timed out)",
            ),
            (
                {
                    "account": {
                        "answers": {"1": clients.CODEX_INITIALIZED, "2": {"result": {}}},
                    }
                },
                "did not say which account the login is",
            ),
        )
    ):
        signed = clients.codex(tmp_path / f"out-{number}", **change)
        ready = adapter.ready(clients.seat(signed, "gpt-codex", home=home), tmp_path / "r4")
        assert len(ready.problems) == 1 and why in ready.problems[0], (number, ready.problems)
    nobody = clients.seat(program, "gpt-codex", home=home, identity=None)
    assert "names no identity" in adapter.ready(nobody, tmp_path / "r4").problems[0]
    older = clients.codex(
        tmp_path / "old", exec={"out": clients.CODEX_HELP.replace("--ephemeral", "").splitlines()}
    )
    ready = adapter.ready(clients.seat(older, "gpt-codex", home=home), tmp_path / "r5")
    assert not ready.ready and "does not have --ephemeral" in ready.problems[0]
    (home / "config.toml").write_text('model = "another"\n')
    ready = adapter.ready(seat, tmp_path / "r6")
    assert ready.ready and "config.toml" in ready.notes[0]


def test_codex_runs_a_reader_in_its_profile_with_nothing_of_anybodys_setup(tmp_path: Path) -> None:
    adapter = codex.Codex()
    home = tmp_path / "login"
    home.mkdir()
    program = clients.codex(tmp_path / "bin")
    seat = clients.seat(program, "gpt-codex", home=home)
    told: list[Any] = []
    task = clients.task(tmp_path, seat, prompt="Read the runbook.\nSay what is wrong.")
    outcome = adapter.execute(seat, task, progress=told.append)
    run = outcome.run
    assert (run.state, run.error, run.model.actual_model) == ("succeeded", None, "gpt-6.2-astra")
    assert (outcome.answer, outcome.all_ended) == ("It is done.", True)
    assert run.usage is not None and run.usage.cost.basis == "subscription"
    assert (run.usage.input_tokens, run.usage.cached_input_tokens, run.usage.output_tokens) == (
        21,
        5,
        7,
    )
    assert [one.kind for one in told] == ["started", "message", "usage"]
    # Before the run: how and as whom the login is signed in, the sandbox, the client's
    # catalog and what the model would be shown.
    status, account, probe, models, shown, started = clients.seen(program)
    assert [one["rule"] for one in (status, account, probe, models, shown, started)] == [
        ["login", "status"],
        ["app-server"],
        ["sandbox"],
        ["debug", "models"],
        ["debug", "prompt-input"],
        ["exec", "--json"],
    ]
    assert status["environment"]["CODEX_HOME"] == account["environment"]["CODEX_HOME"] == str(home)
    assert models["arguments"][-1] == "--bundled"
    # A home of the run's own for both, so that nothing of the login's configuration is read.
    for one in (models, shown):
        assert one["environment"]["CODEX_HOME"] == str(task.scratch / "client")
    # What the model was said to be shown is what the run is started with.
    assert settings(shown["arguments"]) == [
        'model="gpt-6.2-astra"',
        *settings(started["arguments"]),
    ]
    catalog = next(one for one in settings(started["arguments"]) if one.startswith("model_cat"))
    written = json.loads(started["files"][json.loads(catalog.split("=", 1)[1])]["text"])
    assert written["models"] == [
        {
            "slug": "gpt-6.2-astra",
            "tool_mode": "code_mode_only",
            "multi_agent_version": None,
            "experimental_supported_tools": [],
        },
        {"slug": "gpt-5.5", "multi_agent_version": "v2"},
    ]
    assert started["input"] == "Read the runbook.\nSay what is wrong."
    words = started["arguments"]
    assert "Read the runbook." not in " ".join(words) and words[-1] == "-"
    assert started["directory"] == str(task.workdir)
    for option in ("--ignore-user-config", "--ignore-rules", "--ephemeral", "--strict-config"):
        assert option in words
    given = settings(words)
    assert 'approval_policy="never"' in given and "project_doc_max_bytes=0" in given
    # A command of the model gets the core of the environment, and the mark of a child.
    assert 'shell_environment_policy.inherit="core"' in given
    assert f'shell_environment_policy.set={{{CHILD_ENV}="1"}}' in given
    assert "mcp_servers={}" in given and not any(one.startswith("model_provider") for one in given)
    rules = next(one for one in given if one.startswith("permissions.router."))
    assert '":workspace_roots"="read"' in rules
    assert [words[at + 1] for at, word in enumerate(words) if word == "--disable"] == list(
        codex.DISABLED
    )
    environment_given = started["environment"]
    assert environment_given["CODEX_HOME"] == str(home) and environment_given[CHILD_ENV] == "1"
    assert codex.KEY not in environment_given
    assert probe["environment"]["CODEX_HOME"] == str(home)
    # Nothing of the probe is left in the working directory, and nothing the run was given
    # in its own directory once all of it has ended.
    assert list(task.workdir.iterdir()) == []
    assert list(task.scratch.iterdir()) == []


def test_codex_paid_by_key_goes_to_its_provider_and_shows_no_key(tmp_path: Path) -> None:
    echoed = {
        "out": [
            clients.CODEX_STARTED,
            clients.CODEX_TURN,
            clients.codex_item(
                "file_change", changes=[{"path": "notes.md", "kind": "add"}], status="completed"
            ),
            clients.codex_item("agent_message", text=f"The key is {clients.KEY}."),
            clients.codex_done(),
        ]
    }
    program = clients.codex(tmp_path / "bin", echoed)
    seat = clients.seat(program, "gpt-codex")
    task = clients.task(tmp_path, seat, writable=True)
    outcome = codex.Codex().execute(seat, task)
    assert outcome.run.state == "succeeded" and outcome.changed == ("notes.md",)
    assert outcome.answer == "The key is [redacted]."
    assert clients.KEY not in "".join(outcome.transcript)
    started = clients.seen(program)[-1]
    assert started["environment"][codex.KEY] == clients.KEY
    assert started["environment"]["CODEX_HOME"] == str(task.scratch / "client")
    given = settings(started["arguments"])
    assert 'model_provider="router"' in given
    provider = next(one for one in given if one.startswith("model_providers.router="))
    assert f'"base_url"="{codex.OPENAI}"' in provider and f'"env_key"="{codex.KEY}"' in provider
    rules = next(one for one in given if one.startswith("permissions.router."))
    assert '":workspace_roots"="write"' in rules
    assert outcome.run.usage is not None and outcome.run.usage.cost.basis == "unknown"
    # A key of another provider is not sent to this one.
    other = dataclasses.replace(seat, entry=seat.entry.model_copy(update={"provider": "moonshot"}))
    assert "goes to OpenAI's API" in codex.Codex().seat_problems(other)[0]


def test_codex_runs_end_in_the_routers_words(tmp_path: Path) -> None:
    def ended(*events: dict[str, Any], exit: int = 0) -> dict[str, Any]:
        return {"out": [clients.CODEX_STARTED, clients.CODEX_TURN, *events], "exit": exit}

    def failed(message: str) -> dict[str, Any]:
        return ended({"type": "turn.failed", "error": {"message": message}}, exit=1)

    retried = {"type": "error", "message": "Reconnecting... 1/5 (stream disconnected)"}
    answered = clients.codex_item("agent_message", text="It is done.")
    cases: list[tuple[dict[str, Any], str, str | None]] = [
        (failed("unexpected status 401 Unauthorized: missing bearer"), "failed", "auth_failed"),
        (failed("You've hit your usage limit. Try again later."), "failed", "quota_exhausted"),
        (
            failed("exceeded retry limit, last status: 429 Too Many Requests"),
            "failed",
            "rate_limited",
        ),
        (failed("Selected model is at capacity."), "failed", "interrupted"),
        (failed("something nobody has seen"), "failed", "internal"),
        # An attempt made again is no failure: what the turn came to is.
        (ended(retried, answered, clients.codex_done()), "succeeded", None),
        # It gave up without saying so: its last complaint is why.
        (ended(retried, exit=1), "failed", "interrupted"),
        # Answered by another model than the one asked for.
        (
            ended(
                clients.codex_item(
                    "error", message="model rerouted: gpt-6.2-astra -> gpt-6.1 (capacity)"
                ),
                answered,
                clients.codex_done(),
            ),
            "failed",
            "model_mismatch",
        ),
        (ended(answered), "failed", "malformed_output"),
        # A stream with a line that is not an event; a turn completed and then a signal.
        (
            {
                "out": [
                    clients.CODEX_STARTED,
                    "Reading prompt from stdin...",
                    answered,
                    clients.codex_done(),
                ]
            },
            "failed",
            "malformed_output",
        ),
        ({**ended(answered, clients.codex_done()), "signal": "SIGKILL"}, "failed", "internal"),
        ({"out": [], "err": "error: it broke", "exit": 2}, "failed", "internal"),
    ]
    for number, (run, state, code) in enumerate(cases, 1):
        program = clients.codex(tmp_path / str(number), run)
        seat = clients.seat(program, "gpt-codex")
        outcome = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=number))
        got = outcome.run
        assert (got.state, got.error and got.error.code) == (state, code), (number, got.error)
        assert (outcome.answer is not None) == (state == "succeeded"), number
    # Paid by key: the client's last words may spell it in any way, and are not kept.
    assert got.error is not None and "it broke" not in got.error.message
    home = tmp_path / "login"
    home.mkdir()
    program = clients.codex(tmp_path / "said", {"out": [], "err": "error: it broke", "exit": 2})
    seat = clients.seat(program, "gpt-codex", home=home)
    said = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=97)).run
    assert said.error is not None and "(error: it broke)" in said.error.message
    # The model that answered in its place is named; a signal is named as one.
    signalled = cases[-2][0]
    program = clients.codex(tmp_path / "signalled", signalled)
    seat = clients.seat(program, "gpt-codex")
    outcome = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=49))
    assert outcome.run.error is not None and "signal 9" in outcome.run.error.message
    rerouted = cases[7][0]
    program = clients.codex(tmp_path / "rerouted", rerouted)
    seat = clients.seat(program, "gpt-codex")
    outcome = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=50))
    assert outcome.run.model.actual_model == "gpt-6.1"


def test_codex_is_not_run_where_its_sandbox_does_not_keep_to_the_run(tmp_path: Path) -> None:
    for name, sandbox in (
        ("open", {"runs": True, "out": []}),
        ("broken", {"out": [], "err": "bwrap: execvp: No such file or directory", "exit": 1}),
    ):
        program = clients.codex(tmp_path / name, sandbox=sandbox)
        seat = clients.seat(program, "gpt-codex")
        task = clients.task(tmp_path / name, seat)
        outcome = codex.Codex().execute(seat, task)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", "runtime_missing")
        assert [one["rule"] for one in clients.seen(program)] == [["sandbox"]]
        assert list(task.workdir.iterdir()) == []
    assert run.error is not None and "bwrap: execvp" in run.error.message


def test_codex_is_not_run_where_its_model_would_be_shown_more_than_the_run_has(
    tmp_path: Path,
) -> None:
    more = clients.codex_shown(
        ("functions", ("exec", "wait")),
        ("collaboration", ("spawn_agent", "wait_agent")),
        ("clock", ("sleep",)),
    )
    instructed = clients.codex_shown(
        ("functions", ("exec",)), text="<multi_agent_role>You are `/root`, the primary agent"
    )
    for name, change, code, why in (
        ("more", {"shown": {"out": [more]}}, "policy_denied", "clock.sleep, collaboration.spawn"),
        ("told", {"shown": {"out": [instructed]}}, "policy_denied", "instructions for sub-agents"),
        ("mute", {"shown": {"out": ["nothing"]}}, "runtime_missing", "did not say which tools"),
        # An empty answer, or one without the shell every run has, is no answer of the release.
        ("empty", {"shown": {"out": [[]]}}, "runtime_missing", "did not say which tools"),
        (
            "shell",
            {"shown": {"out": [clients.codex_shown(("", ("apply_patch",)))]}},
            "runtime_missing",
            "did not say which tools",
        ),
        # An answer of a question that did not end well is no answer.
        (
            "failed",
            {"shown": {"out": [clients.CODEX_SHOWN], "exit": 1}},
            "runtime_missing",
            "would be shown ended with status 1",
        ),
        ("lost", {"models": {"out": [], "exit": 2}}, "runtime_missing", "catalog of models"),
    ):
        program = clients.codex(tmp_path / name, **change)
        seat = clients.seat(program, "gpt-codex")
        outcome = codex.Codex().execute(seat, clients.task(tmp_path / name, seat))
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", code), (name, run.error)
        assert run.error is not None and why in run.error.message, run.error
        assert all(one["rule"] != ["exec", "--json"] for one in clients.seen(program))
        ready = codex.Codex().ready(seat, tmp_path / name / "ready")
        assert not ready.ready and why in ready.problems[-1], ready.problems
    # The tools of a server the run was given are the run's: under its own name, and no other.
    servers = {"mcp_servers": {"notes": {"url": "http://127.0.0.1:9/mcp"}}}
    given = Projected.of("codex", servers, {}, profile="reviewer")
    for name, tool, beyond in (
        ("own", "mcp__notes__echo", None),
        ("other", "mcp__other__echo", "mcp__other__echo"),
    ):
        shown = clients.codex_shown(("functions", ("exec",)), ("", (tool,)))
        program = clients.codex(tmp_path / name, shown={"out": [shown]})
        seat = clients.seat(program, "gpt-codex")
        outcome = codex.Codex().execute(seat, clients.task(tmp_path / name, seat, tools=given))
        error = outcome.run.error
        assert error is not None  # the stand-in lists no server, so none is released
        asked = next(
            one for one in clients.seen(program) if one["rule"] == ["debug", "prompt-input"]
        )
        assert any(one.startswith("mcp_servers.notes=") for one in settings(asked["arguments"]))
        if beyond is None:
            assert "more than the run's tools" not in error.message, error
        else:
            assert error.message.endswith(f"more than the run's tools: {beyond}"), error


def test_codex_tools_get_their_credentials_once_the_client_said_it_runs_them_alone(
    tmp_path: Path,
) -> None:
    name = "AGENT_ROUTER_MCP_READERS"
    url = "http://127.0.0.1:9/mcp"
    document = {"mcp_servers": {"readers": {"url": url, "bearer_token_env_var": name}}}
    given = Projected.of("codex", document, {name: Secret("readers-token")}, profile="reviewer")
    # What Codex 0.172.0 says of such a server (``tests/test_projection.py``).
    readers = {
        "name": "readers",
        "enabled": True,
        "disabled_reason": None,
        "transport": {
            "type": "streamable_http",
            "url": url,
            "bearer_token_env_var": name,
            "http_headers": None,
            "env_http_headers": None,
            "http_headers_helper": None,
        },
        "startup_timeout_sec": None,
        "tool_timeout_sec": None,
        "auth_status": "bearer_token",
    }
    alone = {key: value for key, value in readers.items() if key != "auth_status"}
    alone = {**alone, "enabled_tools": None, "disabled_tools": None}
    other = {**readers, "name": "theirs"}
    # Each server is got by its name, as the client answers for it.
    by_name = {"out": [{**alone, "name": "{server}"}], "found": {"server": r"mcp get (\S+)"}}
    for case, listing, got, state in (
        ("alone", {"out": [[readers]]}, {"out": [alone]}, "succeeded"),
        ("more", {"out": [[readers, other]]}, by_name, "failed"),
        # What is no listing is no answer: neither a server more nor one less.
        ("unread", {"out": [{}]}, {"out": [alone]}, "failed"),
        # Answers of questions that did not end well are no answers.
        ("list-failed", {"out": [[readers]], "exit": 1}, {"out": [alone]}, "failed"),
        ("get-failed", {"out": [[readers]]}, {"out": [alone], "exit": 1}, "failed"),
    ):
        program = clients.codex(tmp_path / case, mcp=listing, get=got)
        seat = clients.seat(program, "gpt-codex")
        task = clients.task(tmp_path / case, seat, tools=given)
        outcome = codex.Codex().execute(seat, task)
        run = outcome.run
        assert run.state == state, run.error
        asked = clients.seen(program)
        shown = next(one for one in asked if one["rule"] == ["debug", "prompt-input"])
        # Asked with the run's own servers and with a value that opens nothing, in a home of
        # the run's own and with every setting of the run, as what the model is shown is.
        for one in asked:
            if one["rule"] in (["mcp", "list"], ["mcp", "get"]):
                assert any(word.startswith("mcp_servers.readers=") for word in one["arguments"])
                assert one["environment"][name] != "readers-token"
                assert one["environment"]["CODEX_HOME"] == str(task.scratch / "client")
                assert settings(one["arguments"]) == settings(shown["arguments"])[1:]
                assert one["arguments"].count("--disable") == len(codex.DISABLED)
        started = [one for one in asked if one["rule"] == ["exec", "--json"]]
        if state == "succeeded":
            (one,) = started
            assert one["environment"][name] == "readers-token"
        else:
            assert started == [] and run.error is not None
            assert "theirs" not in run.error.message
            assert run.error.code == ("policy_denied" if case == "more" else "runtime_missing")
            if case == "unread":
                assert "did not say how it would run its MCP servers" in run.error.message


def test_codex_runs_that_are_ended_end_with_everything_they_started(tmp_path: Path) -> None:
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    program = clients.codex(
        tmp_path / "bin",
        {"out": [clients.CODEX_STARTED, clients.CODEX_TURN], "leaves": [sleeper], "stays": 600},
    )
    seat = clients.seat(program, "gpt-codex")
    task = dataclasses.replace(clients.task(tmp_path, seat), seconds=2.0)
    outcome = codex.Codex().execute(seat, task)
    assert (outcome.run.state, outcome.run.error and outcome.run.error.code) == (
        "failed",
        "timeout",
    )
    assert outcome.all_ended
    asked = threading.Event()
    threading.Timer(1.0, asked.set).start()
    outcome = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=2), cancel=asked)
    assert outcome.run.state == "cancelled" and outcome.all_ended


# --- A dispatch: the rules first, then the client -------------------------------------------------

JOURNEY = harness.load_journey(
    clients.ROOT, dict(harness.journeys(clients.ROOT))["execute-accepted"]
)


def terms_with(**changed: Any) -> DispatchTerms:
    """The journey's policy, with the fixtures' registry whose Claude model is changed so."""
    document = clients.REGISTRY.model_dump(mode="json")
    for one in document["models"]:
        if one["id"] == "claude-sonnet":
            one.update(changed)
    return DispatchTerms(JOURNEY.policy(), ModelRegistry.parse(document))


def test_a_task_reaches_no_client_whose_model_may_not_have_it(tmp_path: Path) -> None:
    home = tmp_path / "login"
    home.mkdir()
    program = clients.claude(tmp_path / "bin")
    seat = clients.seat(program, "claude-sonnet", home=home)
    secret = "The payroll export is at db-7. Word 5e1d."
    # The journey's policy allows internal data and no more; the model, confidential.
    asked = runtime_dispatch.Asked(sensitivity=Sensitivity.INTERNAL, risk=RiskLevel.LOW)
    allowed = terms_with()
    unattended = UseMode.UNATTENDED
    for number, (terms, given, why, mode) in enumerate(
        (
            # A model whose ceiling is below the task's data.
            (terms_with(max_sensitivity="public"), asked, "(sensitivity)", None),
            # A use mode the model's terms do not allow: a login is for a person at work.
            (allowed, asked, "(use_mode)", unattended),
            # Data above the policy's own ceiling, which is for no model.
            (
                allowed,
                dataclasses.replace(asked, sensitivity=Sensitivity.CONFIDENTIAL),
                "(sensitivity)",
                None,
            ),
            # Not qualified for the work.
            (terms_with(qualifications=[]), asked, "(qualification)", None),
            # A step from another model that the operator did not register.
            (allowed, dataclasses.replace(asked, replaces="gpt-codex"), "(fallback)", None),
        ),
        1,
    ):
        task = clients.task(tmp_path, seat, prompt=secret, number=number)
        if mode is not None:
            task = dataclasses.replace(task, run=task.run.model_copy(update={"use_mode": mode}))
        if given.replaces is not None:
            takeover = {"fallback_of": "arun_" + "f" * 32}
            task = dataclasses.replace(task, run=task.run.model_copy(update=takeover))
        outcome = runtime_dispatch.dispatch(terms, seat, task, given)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", "policy_denied"), number
        assert run.error is not None and why in run.error.message, run.error
        assert outcome.answer is None and run.model.actual_model is None
    # Nothing was started, so nothing was told anything.
    assert clients.seen(program) == []
    assert not any(secret in path.read_text() for path in tmp_path.rglob("*") if path.is_file())
    # Allowed, the same task is run, and its text reaches the client on its standard input.
    task = clients.task(tmp_path, seat, prompt=secret, number=9)
    outcome = runtime_dispatch.dispatch(allowed, seat, task, asked)
    assert outcome.run.state == "succeeded", outcome.run.error
    # The question whom the login is signed in as is told nothing of it.
    assert [one["input"] for one in clients.seen(program)] == [None, secret]


def test_a_dispatch_runs_on_the_client_and_login_this_machine_binds(tmp_path: Path) -> None:
    home = tmp_path / "login"
    home.mkdir()
    program = clients.claude(tmp_path / "bin")
    entry = clients.entry("claude-sonnet")
    account = {
        "name": entry.account,
        "runtime_adapter": "claude-code",
        "tenant": "acme",
        "credential": entry.auth.credential,
        "home": str(home),
        "identity": {"email": clients.EMAIL, "organization": clients.ORGANIZATION},
    }
    document = {
        "contract_version": "1",
        "identities": [{"principal": "alice", "tenant": "acme"}],
        "accounts": [account],
        "runtimes": [{"runtime_adapter": "claude-code", "program": str(program)}],
        "state_dir": str(tmp_path / "state"),
    }
    bindings = LocalBindings.parse(document)
    seat = runtime_dispatch.seat(entry, bindings)
    assert isinstance(seat, Seat) and (seat.program, seat.account, seat.key) == (
        program,
        bindings.accounts[0],
        None,
    )
    asked = runtime_dispatch.Asked(sensitivity=Sensitivity.INTERNAL, risk=RiskLevel.LOW)
    outcome = runtime_dispatch.dispatch(terms_with(), seat, clients.task(tmp_path, seat), asked)
    assert outcome.run.state == "succeeded", outcome.run.error
    assert clients.seen(program)[0]["environment"]["CLAUDE_CONFIG_DIR"] == str(home)
    # A login bound for another account, or no client at all: the run says so, nothing starts.
    for changed, why in (
        ({"accounts": [{**account, "name": "alice-other"}]}, "is not bound on this machine"),
        ({"runtimes": []}, "no client of claude-code is bound"),
    ):
        found = runtime_dispatch.seat(entry, LocalBindings.parse({**document, **changed}))
        assert isinstance(found, str) and why in found
        task = clients.task(tmp_path, seat, number=2)
        outcome = runtime_dispatch.dispatch(terms_with(), found, task, asked)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", "runtime_missing")
    # The one run above: whom its login is signed in as, then the run.
    assert len(clients.seen(program)) == 2
    # A key is the caller's to give, for the one dispatch.
    keyed = runtime_dispatch.seat(clients.entry("claude-sonnet", key=True), bindings, Secret("k"))
    assert isinstance(keyed, Seat) and keyed.account is None and keyed.key is not None
    # A seat of another model than the run's is the caller's mistake.
    other = dataclasses.replace(
        seat, entry=clients.entry("claude-sonnet").model_copy(update={"account": "else"})
    )
    with pytest.raises(ValueError, match="another model, login or route"):
        runtime_dispatch.dispatch(
            terms_with(), other, clients.task(tmp_path, seat, number=3), asked
        )


def test_runtime_check_asks_each_models_client_on_this_machine(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from test_config import BINDINGS_FILE, REGISTRY_FILE, _install, vault_program, vault_seen

    from agent_router import cli
    from agent_router.config.credentials import GIVEN_AWAY

    machine = _install(tmp_path / "machine", "gateway.yaml", "alice")
    claude = clients.claude(tmp_path / "claude")
    codex_client = clients.codex(tmp_path / "codex", login={"err": "Not logged in", "exit": 1})
    machine.rewrite(
        BINDINGS_FILE,
        lambda bindings: bindings.update(
            runtimes=[
                {"runtime_adapter": "claude-code", "program": str(claude)},
                {"runtime_adapter": "codex", "program": str(codex_client)},
            ]
        ),
    )
    asked = ["runtime", "check", "--dir", str(machine.directory)]
    assert cli.main(asked) == 1
    said = capsys.readouterr()
    lines = said.out.splitlines()
    assert lines[0].split() == ["claude-sonnet", "claude-code", "2.1.336", "ready"]
    assert lines[1].split() == ["claude-haiku", "claude-code", "2.1.336", "ready"]
    assert lines[2].split() == ["gpt-codex", "codex", "0.173.0", "not", "ready"]
    assert "kimi-coder" in lines[3] and "this adapter starts no client" in lines[3]
    assert lines[4].split() == ["gemini-cli", "gemini-cli", "disabled"]
    assert lines[-1] == "2 of 3 model(s) ready to run here"
    assert said.err == "FAIL gpt-codex: the client is not signed in in the login's home\n"
    # Nothing a check asks reaches a model: no client was started with a task.
    assert all(one["rule"] != ["-p"] for one in clients.seen(claude))
    assert all(
        one["rule"][:1] != ["exec"] or one["rule"] == ["exec", "--help"]
        for one in clients.seen(codex_client)
    )
    assert cli.main([*asked, "--model", "claude-sonnet"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "1 of 1 model(s) ready to run here"
    assert cli.main([*asked, "--model", "nobody"]) == 2
    assert "no model nobody" in capsys.readouterr().err
    # A key in Vault: a run would give it to the client, and a vault value is given to no other
    # program. Refused, and the operator's program is not run for it (ADR 0027).
    vault = vault_program(tmp_path / "vault", "print('a-key-of-the-store-0001')\n")

    def keyed(registry: dict[str, Any]) -> None:
        registry["models"][0]["auth"] = {
            "mode": "api_key",
            "credential": "vault:kv/data/team/anthropic#api_key",
        }
        registry["models"][0]["cost"] = clients.entry("claude-sonnet", key=True).model_dump(
            mode="json"
        )["cost"]

    machine.rewrite(REGISTRY_FILE, keyed)
    machine.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(vault={"program": str(vault)}))
    assert cli.main([*asked, "--model", "claude-sonnet"]) == 1
    said = capsys.readouterr()
    assert f"FAIL claude-sonnet: {GIVEN_AWAY}" in said.err
    assert "a-key-of-the-store" not in said.out + said.err
    assert vault_seen(vault) == []
    # Without a client bound for an adapter, its models cannot run here.
    machine.rewrite(BINDINGS_FILE, lambda bindings: bindings.update(runtimes=[]))
    assert cli.main([*asked, "--model", "gpt-codex"]) == 1
    assert "no client of codex is bound on this machine" in capsys.readouterr().err


# --- What a run is held to, whatever its client says ---------------------------------------------

#: A process ID above what Linux gives (``pid_max`` is at most 2**22): a kill of it finds nobody.
NOBODY = 4_194_400


def test_a_program_that_cannot_be_started_here_is_an_end_and_not_an_error(tmp_path: Path) -> None:
    said = tmp_path / "said"
    said.write_text("")
    for directory, given in ((tmp_path / "gone", said), (tmp_path, tmp_path / "no-input")):
        lines: list[bytes] = []
        ended = process.run(
            program("print('started')"),
            environment={"PATH": environment.PATH},
            directory=directory,
            said=given,
            limits=process.Limits(seconds=5),
            line=lines.append,
        )
        assert ended.unstarted is not None and ended.all_ended and lines == []


def test_a_reader_that_fails_ends_the_run_and_waits_for_all_of_it(tmp_path: Path) -> None:
    def read(line: bytes) -> None:
        raise RuntimeError(f"cannot read {line!r}")

    began = time.monotonic()
    given = tmp_path / "said"
    given.write_text("")
    left: list[int] = []
    ended = process.run(
        program(LEAVES + "\nimport time\nprint('more', flush=True)\ntime.sleep(600)\n"),
        environment={"PATH": environment.PATH},
        directory=tmp_path,
        said=given,
        limits=process.Limits(seconds=60, grace=1.0),
        line=lambda line: (left.append(int(line)), read(line)),  # type: ignore[func-returns-value]
    )
    assert (ended.how, ended.unread, ended.all_ended) == ("unread", "RuntimeError", True)
    assert time.monotonic() - began < 20 and not alive(left[0])
    failure = process_error(ended)
    assert failure is not None and failure.code == "internal" and "RuntimeError" in failure.message


def process_error(ended: process.Ended) -> Any:
    from agent_router.runtime.base import ended_error

    return ended_error(ended)


def test_a_held_input_stays_open_until_the_last_answer_wanted_came(tmp_path: Path) -> None:
    code = """
        import sys
        for line in sys.stdin:
            print("got " + line.strip(), flush=True)
        print("end", flush=True)
    """
    # The second question is asked once the first was answered, and the input ends after it.
    held = process.Held(b"one\n")
    got: list[bytes] = []

    def line(raw: bytes) -> None:
        got.append(raw)
        if raw == b"got one":
            held.give(b"two\n")
        if raw == b"got two":
            held.end()

    ended = process.run(
        program(code),
        environment={"PATH": environment.PATH},
        directory=tmp_path,
        said=held,
        limits=process.Limits(seconds=20, grace=1.0),
        line=line,
    )
    assert (got, ended.exit, ended.all_ended) == ([b"got one", b"got two", b"end"], 0, True)
    # Never answered: the time ends it, as any run.
    ended = process.run(
        program(code),
        environment={"PATH": environment.PATH},
        directory=tmp_path,
        said=process.Held(b"one\ntwo\n"),
        limits=process.Limits(seconds=1, grace=1.0),
        line=lambda raw: None,
    )
    assert ended.how == "timeout" and ended.all_ended
    # More than a few questions is not given.
    with pytest.raises(ValueError):
        process.Held(b"x" * (process.HELD_BYTES + 1))


def test_nothing_is_said_to_be_left_until_the_kernel_says_there_is_no_child(
    tmp_path: Path,
) -> None:
    proc = tmp_path / "proc"
    (proc / "10").mkdir(parents=True)
    (proc / "10" / "stat").write_text("10 (somebody) S 1 0 0\n")
    # No process below the supervisor can be seen, and the kernel says a child is there.
    rounds, left = supervisor.sweep(NOBODY, seconds=0.2, proc=proc, children=lambda: True)
    assert left == 1
    # What a look finds is counted (and a kill of it is tried).
    (proc / str(NOBODY + 1)).mkdir()
    (proc / str(NOBODY + 1) / "stat").write_text(f"{NOBODY + 1} (child) S {NOBODY} 0 0\n")
    assert supervisor.sweep(NOBODY, seconds=0.2, proc=proc, children=lambda: True)[1] == 1
    # Without a child, nothing of the run is left, whatever a look that read late found.
    assert supervisor.sweep(NOBODY, seconds=0.2, proc=proc, children=lambda: False) == (0, 0)


def test_what_a_run_keeps_of_what_its_client_wrote_is_bounded_in_bytes() -> None:
    kept = Transcript(limit=1000)
    for _ in range(100):
        kept.add("")
    assert kept.cut and kept.lines[-1] == CUT and len(kept.lines) < 20
    # Bytes, not characters.
    kept = Transcript(limit=1000)
    kept.add("é" * 400)
    assert kept.lines == [CUT]
    kept = Transcript(limit=1000)
    kept.add("e" * 400)
    assert kept.lines == ["e" * 400] and not kept.cut


@pytest.mark.parametrize("name", ["claude-code", "codex"])
def test_a_dispatch_is_held_to_the_profile_model_and_login_it_was_authorized_for(
    tmp_path: Path, name: str
) -> None:
    adapter: Any = claude_code.ClaudeCode() if name == "claude-code" else codex.Codex()
    make, model = (
        (clients.claude, "claude-sonnet")
        if name == "claude-code"
        else (
            clients.codex,
            "gpt-codex",
        )
    )
    empty: dict[str, Any] = {"mcpServers": {}} if name == "claude-code" else {"mcp_servers": {}}
    program = make(tmp_path / "bin")
    home = tmp_path / "login"
    home.mkdir()
    seat = clients.seat(program, model, home=home)
    # Tools projected for another profile than the run's, even with no server in them.
    worker = Projected.of(name, empty, {}, profile="worker")
    with pytest.raises(ValueError, match="projected for profile 'worker'"):
        adapter.execute(seat, clients.task(tmp_path, seat, tools=worker))
    other = Projected.of(
        "codex" if name == "claude-code" else "claude-code", {}, {}, profile="reviewer"
    )
    with pytest.raises(ValueError, match="for another client"):
        adapter.execute(seat, clients.task(tmp_path, seat, tools=other, number=2))
    # A dispatch that records another manufacturer than the seat's model.
    task = clients.task(tmp_path, seat, number=3)
    elsewhere = task.run.model.model_copy(update={"manufacturer": "someone-else"})
    with pytest.raises(ValueError, match="another model than the seat's"):
        adapter.execute(
            seat, dataclasses.replace(task, run=task.run.model_copy(update={"model": elsewhere}))
        )
    # A login of another account than the one the model names.
    assert seat.account is not None
    theirs = dataclasses.replace(seat, account=seat.account.model_copy(update={"name": "bob"}))
    with pytest.raises(ValueError, match="login is not the one its model names"):
        adapter.execute(theirs, clients.task(tmp_path, seat, number=4))
    assert clients.seen(program) == []


def test_a_dispatch_records_one_model_and_says_what_it_takes_over_from(tmp_path: Path) -> None:
    home = tmp_path / "login"
    home.mkdir()
    program = clients.claude(tmp_path / "bin")
    seat = clients.seat(program, "claude-sonnet", home=home)
    asked = runtime_dispatch.Asked(sensitivity=Sensitivity.INTERNAL, risk=RiskLevel.LOW)
    task = clients.task(tmp_path, seat)
    # A queued record of another manufacturer than the registry pins under the ID.
    elsewhere = task.run.model.model_copy(update={"manufacturer": "someone-else"})
    changed = dataclasses.replace(task, run=task.run.model_copy(update={"model": elsewhere}))
    with pytest.raises(ValueError, match="another model than the registry pins"):
        runtime_dispatch.dispatch(terms_with(), seat, changed, asked)
    # A takeover is named on both sides or on neither: its checks are never skipped.
    takeover = task.run.model_copy(update={"fallback_of": "arun_" + "f" * 32})
    with pytest.raises(ValueError, match="takes over from another attempt"):
        runtime_dispatch.dispatch(
            terms_with(), seat, dataclasses.replace(task, run=takeover), asked
        )
    with pytest.raises(ValueError, match="takes over from another attempt"):
        runtime_dispatch.dispatch(
            terms_with(), seat, task, dataclasses.replace(asked, replaces="gpt-codex")
        )
    # Named on both sides, it is judged as a takeover: here one nobody registered.
    outcome = runtime_dispatch.dispatch(
        terms_with(),
        seat,
        dataclasses.replace(task, run=takeover),
        dataclasses.replace(asked, replaces="gpt-codex"),
    )
    assert outcome.run.error is not None and "(fallback)" in outcome.run.error.message
    assert clients.seen(program) == []


def test_a_key_goes_only_to_the_provider_its_model_names(tmp_path: Path) -> None:
    """The policy allows the one provider the entry names; the client goes to another's API."""
    program = clients.claude(tmp_path / "bin")
    document = clients.REGISTRY.model_dump(mode="json")
    keyed = clients.entry("claude-sonnet", key=True).model_dump(mode="json")
    for at, one in enumerate(document["models"]):
        if one["id"] == "claude-sonnet":
            document["models"][at] = {**keyed, "provider": "gateway-co"}
    registry = ModelRegistry.parse(document)
    policy = JOURNEY.policy()
    terms = DispatchTerms(
        policy.model_copy(update={"allowed_providers": ("gateway-co",)}), registry
    )
    entry = registry.get("claude-sonnet")
    assert entry is not None
    seat = Seat(entry=entry, program=program, key=Secret(clients.KEY))
    asked = runtime_dispatch.Asked(sensitivity=Sensitivity.INTERNAL, risk=RiskLevel.LOW)
    assert (
        terms.refusal(
            "claude-sonnet",
            clients.queued(seat).role,
            sensitivity=asked.sensitivity,
            use_mode=clients.queued(seat).use_mode,
            risk=asked.risk,
        )
        is None
    )
    outcome = runtime_dispatch.dispatch(terms, seat, clients.task(tmp_path, seat), asked)
    # Paid by use, and no client is held to a dispatch's token limits: nothing is started.
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "policy_denied")
    assert run.error is not None and "token limits" in run.error.message
    # The adapter, asked itself, refuses the key for another provider's model as well.
    outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path, seat))
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "runtime_missing")
    assert run.error is not None and "goes to anthropic's API" in run.error.message
    assert clients.seen(program) == []


def test_a_metered_model_runs_only_through_a_client_held_to_its_token_limits(
    tmp_path: Path,
) -> None:
    keyed = clients.entry("claude-sonnet", key=True)
    document = clients.REGISTRY.model_dump(mode="json")
    document["models"] = [
        keyed.model_dump(mode="json") if one["id"] == "claude-sonnet" else one
        for one in document["models"]
    ]
    registry = ModelRegistry.parse(document)
    terms = DispatchTerms(JOURNEY.policy(), registry)
    entry = registry.get("claude-sonnet")
    assert entry is not None and entry.cost.kind == "metered"
    seat = Seat(entry=entry, program=tmp_path / "unused", key=Secret(clients.KEY))
    asked = runtime_dispatch.Asked(sensitivity=Sensitivity.INTERNAL, risk=RiskLevel.LOW)
    given: list[base.Task] = []

    class Bounded:
        name = "claude-code"

        def __init__(self, limits: bool) -> None:
            self.limits = limits

        def capabilities(self) -> base.Capabilities:
            return dataclasses.replace(
                claude_code.ClaudeCode().capabilities(), token_limits=self.limits
            )

        def execute(self, seat: Seat, task: base.Task, **_: Any) -> base.Outcome:
            given.append(task)
            return base.unstarted(task, datetime.now(UTC), base.error("internal", "stand-in"))

    task = dataclasses.replace(clients.task(tmp_path, seat), input_tokens=1000, output_tokens=100)
    for limits, sent, reached in (
        (False, task, False),
        (True, dataclasses.replace(task, output_tokens=None), False),
        (True, task, True),
    ):
        outcome = runtime_dispatch.dispatch(
            terms, seat, sent, asked, adapters={"claude-code": functools.partial(Bounded, limits)}
        )
        assert bool(given) is reached, (limits, outcome.run.error)
        if not reached:
            assert outcome.run.error is not None and "token limits" in outcome.run.error.message
    assert (given[0].input_tokens, given[0].output_tokens) == (1000, 100)


def test_claude_code_runs_only_on_the_account_its_binding_admits(tmp_path: Path) -> None:
    home = tmp_path / "login"
    home.mkdir()
    for number, (status, code, ends) in enumerate(
        (
            (clients.claude_status(loggedIn=False), "auth_failed", 1),
            (clients.claude_status(loggedIn=False), "runtime_missing", 0),
            (clients.claude_status(authMethod="api_key"), "policy_denied", 0),
            (clients.claude_status(email="mallory@example.com"), "policy_denied", 0),
            (clients.claude_status(orgId="elsewhere"), "policy_denied", 0),
            (clients.claude_status(), "runtime_missing", 2),
            ("not json", "runtime_missing", 0),
        )
    ):
        program = clients.claude(tmp_path / str(number), auth={"out": [status], "exit": ends})
        seat = clients.seat(program, "claude-sonnet", home=home)
        task = clients.task(tmp_path, seat, number=number)
        outcome = claude_code.ClaudeCode().execute(seat, task)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", code), (number, run.error)
        # Asked whom it is signed in as, and given no task.
        assert [one["rule"] for one in clients.seen(program)] == [["auth", "status", "--json"]]
        assert list(task.scratch.iterdir()) == []


#: What 0.173.0's app server answers for a login by key, in the form of its schema.
API_KEY_ACCOUNT = {"result": {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}}


def test_codex_runs_only_on_the_account_its_binding_admits(tmp_path: Path) -> None:
    home = tmp_path / "login"
    home.mkdir()
    answers = clients.codex_answers
    for number, (change, code, asked) in enumerate(
        (
            ({"login": {"err": "Not logged in", "exit": 1}}, "auth_failed", 1),
            ({"login": {"err": "API key configured - sk-***0123"}}, "policy_denied", 1),
            ({"login": {"err": "Logged in using Amazon Bedrock API key"}}, "policy_denied", 1),
            # Said nothing of how it is signed in: the client's to say, not a login refused.
            ({"login": {"err": ""}}, "runtime_missing", 1),
            (
                {"account": {"answers": answers(clients.codex_account(email="else@example.com"))}},
                "policy_denied",
                2,
            ),
            (
                {"account": {"answers": answers(API_KEY_ACCOUNT)}},
                "policy_denied",
                2,
            ),
            # What is not said, or not in the schema's form, is the client's to say.
            (
                {"account": {"answers": answers(clients.codex_account(email=None))}},
                "runtime_missing",
                2,
            ),
            (
                {"account": {"answers": answers({"result": {"account": {"type": "apiKey"}}})}},
                "runtime_missing",
                2,
            ),
            (
                {
                    "account": {
                        "answers": answers(
                            {"result": {"account": None, "requiresOpenaiAuth": True}}
                        )
                    }
                },
                "runtime_missing",
                2,
            ),
        )
    ):
        program = clients.codex(tmp_path / str(number), **change)
        seat = clients.seat(program, "gpt-codex", home=home)
        task = clients.task(tmp_path, seat, number=number)
        outcome = codex.Codex().execute(seat, task)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", code), (number, run.error)
        rules = [one["rule"] for one in clients.seen(program)]
        assert rules == [["login", "status"], ["app-server"]][:asked]
        assert list(task.scratch.iterdir()) == []


def test_codex_asks_its_questions_within_the_runs_time_and_word(tmp_path: Path) -> None:
    slow = clients.codex(tmp_path / "slow", models={"out": [{"pause": 1.1}, clients.CODEX_CATALOG]})
    seat = clients.seat(slow, "gpt-codex")
    task = dataclasses.replace(clients.task(tmp_path, seat), seconds=0.65)
    began = time.monotonic()
    outcome = codex.Codex().execute(seat, task)
    assert time.monotonic() - began < 3
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "timeout"), run.error
    assert outcome.all_ended
    assert all(one["rule"] != ["exec", "--json"] for one in clients.seen(slow))
    # Cancelled before it began: nothing is started at all.
    asked = threading.Event()
    asked.set()
    program = clients.codex(tmp_path / "bin")
    seat = clients.seat(program, "gpt-codex")
    outcome = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=2), cancel=asked)
    assert outcome.run.state == "cancelled" and clients.seen(program) == []
    # Cancelled while a question is asked: that one ends, and nothing after it starts.
    stuck = clients.codex(tmp_path / "stuck", models={"out": [{"pause": 60}]})
    seat = clients.seat(stuck, "gpt-codex")
    asked = threading.Event()

    def when_the_catalog_is_asked() -> None:
        until = time.monotonic() + 20
        while time.monotonic() < until:
            try:
                if any(one["rule"] == ["debug", "models"] for one in clients.seen(stuck)):
                    break
            except ValueError:
                pass  # A line the stand-in is still writing.
            time.sleep(0.05)
        asked.set()

    threading.Thread(target=when_the_catalog_is_asked, daemon=True).start()
    began = time.monotonic()
    outcome = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=3), cancel=asked)
    assert outcome.run.state == "cancelled" and time.monotonic() - began < 10
    assert [one["rule"] for one in clients.seen(stuck)] == [["sandbox"], ["debug", "models"]]


@pytest.mark.parametrize("name", ["claude-code", "codex"])
def test_a_run_reads_its_working_directory_and_says_when_it_cannot(
    tmp_path: Path, name: str
) -> None:
    adapter: Any = claude_code.ClaudeCode() if name == "claude-code" else codex.Codex()
    make, model = (
        (clients.claude, "claude-sonnet")
        if name == "claude-code"
        else (
            clients.codex,
            "gpt-codex",
        )
    )
    program = make(tmp_path / "bin")
    seat = clients.seat(program, model)
    # A snapshot nobody may change is read, and nothing is written in it.
    task = clients.task(tmp_path, seat)
    (task.workdir / "runbook.md").write_text("Restart the service.\n")
    task.workdir.chmod(0o555)
    try:
        outcome = adapter.execute(seat, task)
    finally:
        task.workdir.chmod(0o755)
    assert outcome.run.state == "succeeded", outcome.run.error
    assert [one.name for one in task.workdir.iterdir()] == ["runbook.md"]
    started = len(clients.seen(program))
    # No working directory, or a run's directory that is not its user's alone: a run that
    # failed, and nothing started.
    gone = clients.task(tmp_path, seat, number=2)
    gone.workdir.rmdir()
    shared = clients.task(tmp_path, seat, number=3)
    shared.scratch.mkdir(mode=0o750)
    shared.scratch.chmod(0o750)
    for task, why in ((gone, "working directory"), (shared, "the run's directory")):
        outcome = adapter.execute(seat, task)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", "internal"), run.error
        assert run.error is not None and why in run.error.message
    assert len(clients.seen(program)) == started


@pytest.mark.parametrize("name", ["claude-code", "codex"])
def test_a_watcher_that_fails_ends_the_run_and_not_its_caller(tmp_path: Path, name: str) -> None:
    def watch(said: Any) -> None:
        raise RuntimeError("the screen is gone")

    first = clients.claude_init() if name == "claude-code" else clients.CODEX_STARTED
    sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
    stays = {"out": [first, {"pause": 1}], "leaves": [sleeper], "stays": 600}
    adapter: Any = claude_code.ClaudeCode() if name == "claude-code" else codex.Codex()
    program = (clients.claude if name == "claude-code" else clients.codex)(tmp_path / "bin", stays)
    seat = clients.seat(program, "claude-sonnet" if name == "claude-code" else "gpt-codex")
    began = time.monotonic()
    outcome = adapter.execute(seat, clients.task(tmp_path, seat), progress=watch)
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "internal"), run.error
    assert run.error is not None and "RuntimeError" in run.error.message
    assert outcome.all_ended and time.monotonic() - began < 30


def test_claude_code_keeps_what_it_does_not_know_of_usage_unknown(tmp_path: Path) -> None:
    plain = clients.claude_result()
    cases: list[tuple[dict[str, Any], tuple[Any, ...]]] = [
        ({**plain, "usage": {"output_tokens": 7}}, (None, None, 7, "estimated")),
        (
            {**plain, "usage": {**plain["usage"], "cache_read_input_tokens": -1}},
            (None, None, 7, "estimated"),
        ),
        ({**plain, "total_cost_usd": "NaN"}, (29, 5, 7, "unknown")),
        ({**plain, "total_cost_usd": float("inf")}, (29, 5, 7, "unknown")),
        ({**plain, "total_cost_usd": 1_000_000}, (29, 5, 7, "unknown")),
        ({**plain, "total_cost_usd": -1}, (29, 5, 7, "unknown")),
        ({**plain, "total_cost_usd": True}, (29, 5, 7, "unknown")),
    ]
    for number, (result, (read, cached, written, basis)) in enumerate(cases):
        said = {"out": [clients.claude_init(), clients.claude_assistant(), result]}
        program = clients.claude(tmp_path / str(number), said)
        seat = clients.seat(program, "claude-sonnet")
        outcome = claude_code.ClaudeCode().execute(
            seat, clients.task(tmp_path, seat, number=number)
        )
        usage = outcome.run.usage
        assert outcome.run.state == "succeeded", (number, outcome.run.error)
        assert usage is not None, number
        assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (
            read,
            cached,
            written,
        ), number
        assert usage.cost.basis == basis, number


def test_codex_says_a_file_changed_only_where_its_patch_was_applied(tmp_path: Path) -> None:
    def change(path: str, status: str, done: bool = True) -> dict[str, Any]:
        item = {"id": f"item_{path}", "type": "file_change", "status": status}
        item["changes"] = [{"path": path, "kind": "add"}]
        return {"type": "item.completed" if done else "item.started", "item": item}

    changes = [
        change("a.md", "completed"),
        change("b.md", "failed"),
        change("c.md", "in_progress", False),
    ]
    answered = clients.codex_item("agent_message", text="It is done.")
    for number, (end, state, changed) in enumerate(
        (
            ([answered, clients.codex_done()], "succeeded", ("a.md",)),
            ([{"type": "turn.failed", "error": {"message": "stream disconnected"}}], "failed", ()),
        )
    ):
        said = {"out": [clients.CODEX_STARTED, clients.CODEX_TURN, *changes, *end]}
        program = clients.codex(tmp_path / str(number), said)
        seat = clients.seat(program, "gpt-codex")
        task = clients.task(tmp_path, seat, writable=True, number=number)
        outcome = codex.Codex().execute(seat, task)
        assert outcome.run.state == state, outcome.run.error
        assert (outcome.changed, outcome.attempted) == (changed, ("a.md", "b.md", "c.md"))


#: The stand-in's key as a JSON string may spell it: every character an escape.
SPELT = "".join(f"\\u{ord(one):04x}" for one in clients.KEY)


def spelt(event: dict[str, Any]) -> str:
    """An event as a client may write it, with the key in it spelt with escapes."""
    return json.dumps(event).replace("@KEY@", SPELT)


def test_claude_code_keeps_no_key_in_anything_it_hands_on_however_it_is_spelt(
    tmp_path: Path,
) -> None:
    said = clients.claude_assistant("key @KEY@")
    told: list[Any] = []
    for number, (result, state, damaged) in enumerate(
        (
            (clients.claude_result("key @KEY@"), "succeeded", False),
            (
                clients.claude_result("key @KEY@", is_error=True, api_error_status=400),
                "failed",
                False,
            ),
            # A line that is no event, and words on its standard error, spell it too.
            (clients.claude_result("key @KEY@"), "failed", True),
        )
    ):
        broken = ['{"type": "assistant", "text": "' + SPELT] if damaged else []
        run = {
            "out": [clients.claude_init(), *broken, spelt(said), spelt(result)],
            "err": f"the key {SPELT if damaged else clients.KEY}",
            "exit": 0 if state == "succeeded" or damaged else 1,
        }
        program = clients.claude(tmp_path / str(number), run)
        seat = clients.seat(program, "claude-sonnet")
        task = clients.task(tmp_path, seat, number=number)
        outcome = claude_code.ClaudeCode().execute(seat, task, progress=told.append)
        assert outcome.run.state == state, outcome.run.error
        assert (environment.UNKEPT in outcome.transcript) == damaged
        kept = [
            outcome.answer or "",
            *outcome.transcript,
            *(one.text for one in told),
            outcome.run.error.message if outcome.run.error else "",
        ]
        assert not any(clients.KEY in one or SPELT in one for one in kept), kept
    assert "key [redacted]" in [one.text for one in told]


def test_codex_keeps_no_key_in_anything_it_hands_on_however_it_is_spelt(tmp_path: Path) -> None:
    told: list[Any] = []
    answered = [clients.codex_item("agent_message", text="key @KEY@"), clients.codex_done()]
    for number, (end, state, damaged) in enumerate(
        (
            (answered, "succeeded", False),
            ([{"type": "turn.failed", "error": {"message": "key @KEY@"}}], "failed", False),
            # A line that is no event, and words on its standard error, spell it too.
            (answered, "failed", True),
        )
    ):
        broken = ['{"type": "error", "message": "' + SPELT] if damaged else []
        run = {
            "out": [clients.CODEX_STARTED, *broken, *(spelt(one) for one in end)],
            "err": f"the key {SPELT if damaged else clients.KEY}",
            "exit": 0 if state == "succeeded" or damaged else 1,
        }
        program = clients.codex(tmp_path / str(number), run)
        seat = clients.seat(program, "gpt-codex")
        task = clients.task(tmp_path, seat, number=number)
        outcome = codex.Codex().execute(seat, task, progress=told.append)
        assert outcome.run.state == state, outcome.run.error
        assert (environment.UNKEPT in outcome.transcript) == damaged
        kept = [
            outcome.answer or "",
            *outcome.transcript,
            *(one.text for one in told),
            outcome.run.error.message if outcome.run.error else "",
        ]
        assert not any(clients.KEY in one or SPELT in one for one in kept), kept
    assert "key [redacted]" in [one.text for one in told]


def test_a_client_that_writes_empty_lines_fills_its_transcript_too(tmp_path: Path) -> None:
    lines = [
        clients.claude_init(),
        *[""] * 20_000,
        clients.claude_assistant(),
        clients.claude_result(),
    ]
    program = clients.claude(tmp_path / "bin", {"out": lines})
    seat = clients.seat(program, "claude-sonnet")
    outcome = claude_code.ClaudeCode().execute(seat, clients.task(tmp_path, seat))
    assert outcome.run.state == "succeeded", outcome.run.error
    assert outcome.transcript[-1] == CUT
    assert len(outcome.transcript) <= TRANSCRIPT_BYTES // LINE_COST + 1


# --- what is no answer, and what is no event -----------------------------------------------------


def test_codex_takes_an_account_only_from_a_server_that_answered_each_question_once(
    tmp_path: Path,
) -> None:
    home = tmp_path / "login"
    home.mkdir()

    def asked(program: Path) -> list[tuple[Any, Any]]:
        return [(one.get("method"), one.get("params")) for one in clients.heard(program)[-1]]

    # The workspace is asked for when the binding names one: in the protocol's experimental
    # part, which the client asks for as it starts; otherwise neither is asked for.
    for identity, capabilities in (
        (clients.IDENTITY, {"experimentalApi": True}),
        (AccountIdentity(email=clients.EMAIL), None),
    ):
        program = clients.codex(tmp_path / f"asks-{capabilities is None}")
        seat = clients.seat(program, "gpt-codex", home=home, identity=identity)
        task = clients.task(tmp_path, seat, number=1 + (capabilities is None))
        assert codex.Codex().execute(seat, task).run.state == "succeeded"
        methods = asked(program)
        assert [method for method, _ in methods] == ["initialize", "initialized", "account/read"]
        assert methods[0][1].get("capabilities") == capabilities
    # A notice of the server's own between the answers is let be.
    notice = {"method": "account/updated", "params": {"authMode": "chatgpt"}}
    program = clients.codex(tmp_path / "notice", account={"also": {"1": [notice]}})
    seat = clients.seat(program, "gpt-codex", home=home)
    assert codex.Codex().execute(seat, clients.task(tmp_path, seat, number=3)).run.state == (
        "succeeded"
    )
    # The account is asked only once the greeting was answered in the release's form.
    bare = {key: value for key, value in clients.CODEX_INITIALIZED["result"].items()}
    for number, greeting in enumerate(
        (
            {"error": {"code": -32600, "message": "no"}},
            {"result": {**bare, "codexHome": None}},
            {"result": {**bare, "codexHome": "relative/home"}},
            {"result": {key: value for key, value in bare.items() if key != "userAgent"}},
        )
    ):
        program = clients.codex(
            tmp_path / f"greeting-{number}",
            account={"answers": {"1": greeting, "2": clients.codex_account()}},
        )
        seat = clients.seat(program, "gpt-codex", home=home)
        run = codex.Codex().execute(seat, clients.task(tmp_path, seat, number=4 + number)).run
        assert run.error is not None and "did not answer the greeting" in run.error.message
        assert [method for method, _ in asked(program)] == ["initialize"]
    # An answer of a server that did not end well, or that answered a question twice, one it
    # was not asked, or with what is no answer, is no answer: whatever it said, no task.
    for number, (change, why) in enumerate(
        (
            ({"account": {"repeat": {"2": 2}}}, "a second answer to one question"),
            ({"account": {"repeat": {"1": 2}}}, "a second answer to one question"),
            (
                {"account": {"also": {"1": [{"id": "2", "result": clients.codex_account()}]}}},
                "an answer to no question it was asked",
            ),
            (
                {"account": {"also": {"1": [{"id": 7, "result": {}}]}}},
                "an answer to no question it was asked",
            ),
            ({"account": {"also": {"1": ["Reconnecting..."]}}}, "a line that is no message"),
            (
                {
                    "account": {
                        "answers": {
                            "1": clients.CODEX_INITIALIZED,
                            "2": {**clients.codex_account(), "error": {"code": 1, "message": ""}},
                        }
                    }
                },
                "neither a result nor an error",
            ),
            ({"account": {"exit": 1}}, "ended with status 1"),
            ({"account": {"signal": "SIGKILL"}}, "ended with signal 9"),
            ({"login": {"err": "Not logged in", "exit": 2}}, "ended with status 2"),
            ({"login": {"err": "Not logged in", "signal": "SIGKILL"}}, "ended with signal 9"),
            ({"exec": {"exit": 2}}, None),
        )
    ):
        program = clients.codex(tmp_path / f"no-{number}", **change)
        seat = clients.seat(program, "gpt-codex", home=home)
        if why is None:
            # A help that ends badly says nothing of what the client can do.
            ready = codex.Codex().ready(seat, tmp_path / "ready")
            assert not ready.ready and "help ended with status 2" in ready.problems[0]
            continue
        task = clients.task(tmp_path, seat, number=10 + number)
        run = codex.Codex().execute(seat, task).run
        assert (run.state, run.error and run.error.code) == ("failed", "runtime_missing"), run
        assert run.error is not None and why in run.error.message, (number, run.error)
        assert all(one["rule"][0] != "exec" for one in clients.seen(program))
        assert list(task.scratch.iterdir()) == []


def test_an_address_is_compared_by_its_ascii_letters_case_alone() -> None:
    alice = AccountIdentity(email="alice@example.com")
    assert alice.admits("ALICE@Example.COM")
    assert not alice.admits("alice@example.com.")
    assert not alice.admits(None)
    # Spellings that Unicode folds to one another are not one address here.
    assert not AccountIdentity(email="stra\u00dfe@example.com").admits("strasse@example.com")
    assert not AccountIdentity(email="kim@example.com").admits("\u212aim@example.com")
    assert AccountIdentity(email="J\u00f6rg@example.com").admits("j\u00f6rg@EXAMPLE.com")
    assert not AccountIdentity(email="J\u00f6rg@example.com").admits("j\u00d6rg@example.com")


def test_claude_code_believes_only_well_formed_events(tmp_path: Path) -> None:
    def call(path: str) -> dict[str, Any]:
        return clients.claude_assistant(tool=("Write", {"file_path": path, "content": "x"}))

    def answer(failed: object) -> dict[str, Any]:
        part = {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": failed}
        return {"type": "user", "message": {"role": "user", "content": [part]}}

    init = clients.claude_init(tools=tuple(WRITER_TOOLS.split(",")), mode="acceptEdits")
    done = [clients.claude_assistant(), clients.claude_result()]
    failed_result = clients.claude_result(
        "It failed.", subtype="error_during_execution", is_error=True
    )
    for number, (lines, state) in enumerate(
        (
            ([init, {}, *done], "failed"),
            ([init, {"type": 5}, *done], "failed"),
            ([init, call("notes.txt"), answer("true"), *done], "failed"),
            ([init, call("notes.txt"), answer(False), *done], "succeeded"),
            ([init, clients.claude_assistant(model=""), clients.claude_result()], "failed"),
            ([init, {"type": "assistant", "message": {"content": 5}}, *done], "failed"),
            # An event of a kind nobody knows yet, well formed, is no damage.
            ([init, {"type": "rate_limit_event", "info": {}}, *done], "succeeded"),
            # The run's events in its order: one start before anything, one end after all.
            ([init, *done, init], "failed"),
            ([clients.claude_assistant(), init, clients.claude_result()], "failed"),
            ([init, *done, clients.claude_assistant()], "failed"),
            ([init, clients.claude_assistant(), failed_result, clients.claude_result()], "failed"),
            ([init, clients.claude_assistant(), clients.claude_result({"text": "x"})], "failed"),
            # Text that is not UTF-8, or not a character, is no event and no answer.
            (
                [init, clients.claude_assistant(), damaged(clients.claude_result("It is done. @"))],
                "failed",
            ),
            ([init, clients.claude_assistant(), clients.claude_result("half \ud800")], "failed"),
        )
    ):
        program = clients.claude(tmp_path / str(number), {"out": lines})
        seat = clients.seat(program, "claude-sonnet")
        task = clients.task(tmp_path, seat, writable=True, number=number)
        outcome = claude_code.ClaudeCode().execute(seat, task)
        run = outcome.run
        assert run.state == state, (number, run.error)
        if state == "failed":
            assert run.error is not None and run.error.code == "malformed_output", run.error
            assert outcome.changed == ()
        if number == 4:
            # A name a run's record does not take is no model's: none is recorded.
            assert run.model.actual_model is None
        assert list(task.scratch.iterdir()) == []


def damaged(event: dict[str, Any]) -> dict[str, str]:
    """An event whose ``@`` is a byte that is no UTF-8."""
    return {"raw": json.dumps(event).encode().replace(b"@", b"\xff").hex()}


def test_codex_believes_only_well_formed_events(tmp_path: Path) -> None:
    def change(changes: object, status: object = "completed") -> dict[str, Any]:
        return clients.codex_item("file_change", changes=changes, status=status)

    message = clients.codex_item("agent_message", text="It is done.")
    for number, (lines, state) in enumerate(
        (
            ([{}, message, clients.codex_done()], "failed"),
            ([{"type": "item.completed", "item": {}}, message, clients.codex_done()], "failed"),
            ([change("notes.txt"), message, clients.codex_done()], "failed"),
            ([change([{"path": 1}]), message, clients.codex_done()], "failed"),
            ([change([{"path": "a"}], status=True), message, clients.codex_done()], "failed"),
            ([clients.codex_item("agent_message", text=5), clients.codex_done()], "failed"),
            ([message, {"type": "turn.completed", "usage": 5}], "failed"),
            ([clients.codex_item("error", message="model rerouted: a -> "), message], "failed"),
            ([change([{"path": "notes.txt"}]), message, clients.codex_done()], "succeeded"),
            # An event of a kind nobody knows yet, well formed, is no damage.
            ([{"type": "something.new", "x": 1}, message, clients.codex_done()], "succeeded"),
            # Nothing after the turn's end changes what is handed on.
            (
                [
                    message,
                    clients.codex_done(),
                    change([{"path": "notes.txt"}]),
                    clients.codex_item("agent_message", text="Something else."),
                ],
                "failed",
            ),
            ([message, clients.codex_done(), clients.codex_done()], "failed"),
            # Text that is not UTF-8, or not a character, is no event and no answer.
            (
                [damaged(clients.codex_item("agent_message", text="Done @")), clients.codex_done()],
                "failed",
            ),
            (
                [clients.codex_item("agent_message", text="half \ud800"), clients.codex_done()],
                "failed",
            ),
            (
                [
                    clients.codex_item("error", message="half \ud800"),
                    {"type": "turn.failed", "error": {"message": "half \ud800"}},
                ],
                "failed",
            ),
        )
    ):
        program = clients.codex(tmp_path / str(number), {"out": [clients.CODEX_STARTED, *lines]})
        seat = clients.seat(program, "gpt-codex")
        task = clients.task(tmp_path, seat, writable=True, number=number)
        outcome = codex.Codex().execute(seat, task)
        run = outcome.run
        assert run.state == state, (number, run.error)
        if state == "failed":
            assert run.error is not None and run.error.code == "malformed_output", run.error
            assert outcome.changed == ()
        else:
            assert outcome.changed == (("notes.txt",) if number == 8 else ())
        assert "\ud800" not in json.dumps(run.model_dump(mode="json"), ensure_ascii=False)
        assert list(task.scratch.iterdir()) == []


def test_a_report_a_runs_record_does_not_take_is_recorded_without_it(tmp_path: Path) -> None:
    program = clients.claude(tmp_path / "bin")
    seat = clients.seat(program, "claude-sonnet")
    task = clients.task(tmp_path, seat)
    now = datetime.now(UTC)
    run = base.finished(
        task,
        began=now,
        ended=now,
        failure=None,
        actual_model="m" * 600,
        usage=None,
        all_ended=True,
    )
    assert (run.state, run.error and run.error.code) == ("failed", "malformed_output")
    assert run.model.actual_model is None


def test_codex_preflight_answers_in_another_form_start_nothing(tmp_path: Path) -> None:
    for number, change in enumerate(
        (
            {"shown": {"out": [[{"type": "message", "content": 5}]]}},
            {"shown": {"out": [[{"type": "message", "content": [5]}]]}},
            {"shown": {"out": [["not an item"]]}},
            {"models": {"out": [{"models": 5}]}},
        )
    ):
        program = clients.codex(tmp_path / str(number), **change)
        seat = clients.seat(program, "gpt-codex")
        task = clients.task(tmp_path, seat, number=number)
        run = codex.Codex().execute(seat, task).run
        assert (run.state, run.error and run.error.code) == ("failed", "runtime_missing"), run
        assert all(one["rule"][0] != "exec" for one in clients.seen(program))
        assert list(task.scratch.iterdir()) == []


@pytest.mark.parametrize(
    ("name", "file"),
    [
        ("claude-code", "prompt"),
        ("claude-code", "mcp.json"),
        ("codex", "models.json"),
        ("codex", "outside-"),
        ("codex", "prompt"),
    ],
)
def test_a_file_that_cannot_be_written_ends_the_dispatch_and_leaves_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, file: str
) -> None:
    real = environment.written

    def full(path: Path, text: str) -> Path:
        if path.name.startswith(file):
            raise OSError(28, "No space left on device")
        return real(path, text)

    monkeypatch.setattr(environment, "written", full)
    home = tmp_path / "login"
    home.mkdir()
    if name == "claude-code":
        program = clients.claude(tmp_path / "bin")
        seat = clients.seat(program, "claude-sonnet", home=home)
        adapter: Any = claude_code.ClaudeCode()
    else:
        program = clients.codex(tmp_path / "bin")
        seat = clients.seat(program, "gpt-codex", home=home)
        adapter = codex.Codex()
    task = clients.task(tmp_path, seat)
    run = adapter.execute(seat, task).run
    assert (run.state, run.error and run.error.code) == ("failed", "internal"), run.error
    assert run.error is not None and "No space left on device" in run.error.message
    assert all(one["rule"][0] not in ("--print", "exec") for one in clients.seen(program))
    assert list(task.scratch.iterdir()) == []


def test_a_file_of_a_run_that_could_not_be_written_whole_is_not_left(tmp_path: Path) -> None:
    with pytest.raises(UnicodeEncodeError):
        environment.written(tmp_path / "prompt", "half \ud800")
    assert list(tmp_path.iterdir()) == []


def test_files_of_questions_whose_end_is_not_known_are_left_where_they_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = process.run

    def unknown(program: Any, **given: Any) -> process.Ended:
        ended = real(program, **given)
        return dataclasses.replace(ended, left=None) if "--help" in program else ended

    monkeypatch.setattr(process, "run", unknown)
    home = tmp_path / "login"
    home.mkdir()
    seat = clients.seat(clients.claude(tmp_path / "bin"), "claude-sonnet", home=home)
    ready = claude_code.ClaudeCode().ready(seat, tmp_path / "r1")
    assert not ready.ready and "left something of the client running" in ready.problems[0]
    # Something of the client may still read them: they stay in the run's own directory.
    assert {path.name for path in (tmp_path / "r1").iterdir()} >= {"home", "nothing"}


def test_nothing_is_started_once_the_run_was_cancelled_or_its_time_is_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*given: Any, **more: Any) -> Any:
        raise AssertionError("a client was started")

    asked = threading.Event()
    asked.set()
    with monkeypatch.context() as patched:
        patched.setattr(process.subprocess, "Popen", never)
        ended, _ = ran(tmp_path, "print('hi')", cancel=asked)
        assert (ended.how, ended.left, ended.exit) == ("cancelled", 0, None)
        ended, _ = ran(tmp_path, "print('hi')", seconds=0)
        assert (ended.how, ended.left, ended.exit) == ("timeout", 0, None)
    # Cancelled while the task is being written: the run's client is not started at all.
    real = environment.written
    for name, adapter in (("claude-code", claude_code.ClaudeCode()), ("codex", codex.Codex())):
        cancel = threading.Event()

        def written(path: Path, text: str, cancel: threading.Event = cancel) -> Path:
            if path.name == "prompt":
                cancel.set()
            return real(path, text)

        monkeypatch.setattr(environment, "written", written)
        make, model = (
            (clients.claude, "claude-sonnet")
            if name == "claude-code"
            else (clients.codex, "gpt-codex")
        )
        program = make(tmp_path / name)
        seat = clients.seat(program, model)
        task = clients.task(tmp_path, seat, number=3 if name == "codex" else 2)
        outcome = adapter.execute(seat, task, cancel=cancel)
        assert outcome.run.state == "cancelled", outcome.run.error
        assert all(one["rule"][0] not in ("--print", "exec") for one in clients.seen(program))
        assert list(task.scratch.iterdir()) == []
    # The supervisor itself starts nothing once it was told to end before it began.
    status_read, status_write = os.pipe()
    control_read, control_write = os.pipe()
    os.close(control_write)
    marker = tmp_path / "started"
    try:
        subprocess.run(
            [
                sys.executable,
                "-I",
                str(process.SUPERVISOR),
                str(status_write),
                str(control_read),
                "1",
                "10",
                sys.executable,
                "-c",
                f"open({str(marker)!r}, 'w')",
            ],
            pass_fds=(status_write, control_read),
            check=True,
            timeout=30,
        )
        os.close(status_write)
        said = json.loads(os.read(status_read, 4096))
    finally:
        os.close(status_read)
        os.close(control_read)
    assert (said["ended"], said["left"]) == ("cancelled", 0)
    assert not marker.exists()


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="Linux only")
def test_a_run_whose_pipes_cannot_all_be_made_holds_none_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.pipe
    made: list[int] = []

    def second_fails() -> tuple[int, int]:
        if made:
            raise OSError(24, "Too many open files")
        pair = real()
        made.extend(pair)
        return pair

    before = sorted(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(process.os, "pipe", second_fails)
    ended, _ = ran(tmp_path, "print('hi')")
    monkeypatch.undo()
    assert (ended.unstarted, ended.unstarted_errno, ended.left) == ("Too many open files", 24, 0)
    assert sorted(os.listdir("/proc/self/fd")) == before


def test_claude_code_reads_a_charge_the_same_whatever_the_callers_decimals(tmp_path: Path) -> None:
    charge = claude_code.charge
    assert charge("-0.0000001") is None and charge(-1) is None
    assert charge("0.0000001") == Decimal("0.000001")  # Never rounded down to nothing.
    assert charge(-0.0) == Decimal("0.000000") and not charge(-0.0).is_signed()  # type: ignore[union-attr]
    for nothing in ("NaN", "Infinity", "abc", True, None, "1e999999999", [1]):
        assert charge(nothing) is None, nothing
    with localcontext(Context(traps=[Inexact, Rounded])):
        assert charge("0.0123456") == Decimal("0.012346")
        assert charge(0.5) == Decimal("0.500000")
    # A charge that is no amount leaves the counts that are.
    seat = clients.seat(clients.claude(tmp_path / "bin"), "claude-sonnet")
    said = clients.claude_result(total_cost_usd="-0.0000001")
    usage = claude_code.usage_of(seat, said)
    assert usage.cost.basis == "unknown" and usage.output_tokens == 7


def test_an_end_its_supervisor_reports_for_another_reason_is_no_answer(tmp_path: Path) -> None:
    # A supervisor that says the client ended with status 0 and left nothing, and why.
    told = tmp_path / "supervisor.py"
    told.write_text(
        textwrap.dedent(
            """
            import json, os, sys
            line = {"ended": os.environ["ENDED"], "exit": 0, "signal": None, "swept": 0, "left": 0}
            os.write(int(sys.argv[1]), (json.dumps(line) + "\\n").encode())
            """
        )
    )
    python = tmp_path / "python"
    python.write_text(f'#!/bin/sh\nshift 3\nexec {sys.executable} -I {told} "$@"\n')
    python.chmod(0o755)
    for reason, how in (
        ("exited", "exited"),
        ("deadline", "timeout"),
        ("signal", "interrupted"),
        ("something new", "interrupted"),
    ):
        ended = process.run(
            ["true"],
            environment={"PATH": environment.PATH, "ENDED": reason},
            directory=tmp_path,
            said=process.Held(),
            limits=process.Limits(seconds=20, grace=1.0),
            line=lambda raw: None,
            python=str(python),
        )
        assert (ended.how, ended.exit, ended.left) == (how, 0, 0), reason
        assert base.answered(ended) == (reason == "exited"), reason
    failure = base.ended_error(dataclasses.replace(ended, how="interrupted"))
    assert failure is not None and failure.code == "interrupted"


def test_a_run_ended_while_its_input_is_opened_is_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*given: Any, **more: Any) -> Any:
        raise AssertionError("a client was started")

    monkeypatch.setattr(process.subprocess, "Popen", never)
    cancel = threading.Event()

    class Opened(type(tmp_path)):  # type: ignore[misc]
        def open(self, *given: Any, **more: Any) -> Any:
            cancel.set()
            return super().open(*given, **more)

    class Slow(type(tmp_path)):  # type: ignore[misc]
        def open(self, *given: Any, **more: Any) -> Any:
            time.sleep(0.3)
            return super().open(*given, **more)

    said = tmp_path / "said"
    said.write_text("")
    for given, seconds, how in ((Opened(said), 20.0, "cancelled"), (Slow(said), 0.2, "timeout")):
        ended = process.run(
            program("print('hi')"),
            environment={"PATH": environment.PATH},
            directory=tmp_path,
            said=given,
            limits=process.Limits(seconds=seconds, grace=1.0),
            line=lambda raw: None,
            cancel=cancel,
        )
        assert (ended.how, ended.left, ended.exit) == (how, 0, None)
        cancel.clear()


def test_a_runs_directory_that_holds_anything_is_neither_taken_nor_cleared(
    tmp_path: Path,
) -> None:
    taken = tmp_path / "taken"
    taken.mkdir(mode=0o700)
    (taken / "prompt").write_text("another invocation's")
    with pytest.raises(environment.NotPrivate, match="holds something already"):
        environment.private(taken)
    assert {one.name for one in taken.iterdir()} == {"prompt"}
    home = tmp_path / "login"
    home.mkdir()
    for name, number in (("claude-code", 1), ("codex", 2)):
        if name == "claude-code":
            program = clients.claude(tmp_path / name)
            seat = clients.seat(program, "claude-sonnet", home=home)
            adapter: Any = claude_code.ClaudeCode()
        else:
            program = clients.codex(tmp_path / name)
            seat = clients.seat(program, "gpt-codex", home=home)
            adapter = codex.Codex()
        task = clients.task(tmp_path, seat, number=number)
        # What a run before this one left, its end not known.
        (task.scratch / "home").mkdir(mode=0o700, parents=True)
        task.scratch.chmod(0o700)
        (task.scratch / "prompt").write_text("the run before")
        (task.scratch / "home" / "marker").write_text("the run before")
        run = adapter.execute(seat, task).run
        assert (run.state, run.error and run.error.code) == ("failed", "internal"), run.error
        assert run.error is not None and "holds something already" in run.error.message
        assert (task.scratch / "prompt").read_text() == "the run before"
        assert (task.scratch / "home" / "marker").read_text() == "the run before"
        assert all(one["rule"][0] not in ("--print", "exec") for one in clients.seen(program))


def test_a_codex_question_whose_end_is_not_known_keeps_what_it_was_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = process.run

    def unknown(given: list[str], **more: Any) -> process.Ended:
        ended = real(given, **more)
        # Whether all that the sandbox's question started has ended is not known.
        return dataclasses.replace(ended, left=None) if "sandbox" in given else ended

    monkeypatch.setattr(process, "run", unknown)
    program = clients.codex(tmp_path / "bin")
    seat = clients.seat(program, "gpt-codex")
    task = clients.task(tmp_path, seat)
    outcome = codex.Codex().execute(seat, task)
    assert outcome.run.state == "uncertain" and not outcome.all_ended
    assert any(one.name.startswith("outside-") for one in task.scratch.iterdir())
    assert all(one["rule"] != ["exec", "--json"] for one in clients.seen(program))


@pytest.mark.skipif(not Path("/proc/self/status").exists(), reason="Linux only")
def test_a_run_whose_watching_fails_after_the_start_is_ended_and_waited_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = process.selectors.DefaultSelector

    class Full(real):  # type: ignore[misc,valid-type]
        def register(self, *given: Any, **more: Any) -> Any:
            raise OSError(24, "Too many open files")

    before = sorted(os.listdir("/proc/self/fd"))
    monkeypatch.setattr(process.selectors, "DefaultSelector", Full)
    began = time.monotonic()
    ended, _ = ran(tmp_path, "import time; time.sleep(60)")
    assert (ended.how, ended.unread, ended.left) == ("unread", "OSError", 0)
    assert time.monotonic() - began < 30
    failure = base.ended_error(ended)
    assert failure is not None and failure.code == "internal"
    # No selector at all: nothing is started.

    def none() -> Any:
        raise OSError(24, "Too many open files")

    def never(*given: Any, **more: Any) -> Any:
        raise AssertionError("a client was started")

    monkeypatch.setattr(process.selectors, "DefaultSelector", none)
    monkeypatch.setattr(process.subprocess, "Popen", never)
    ended, _ = ran(tmp_path, "print('hi')")
    assert (ended.unstarted_errno, ended.left) == (24, 0)
    monkeypatch.undo()
    assert sorted(os.listdir("/proc/self/fd")) == before


def test_claude_code_reads_a_charge_as_the_number_it_wrote(tmp_path: Path) -> None:
    plain = json.dumps(clients.claude_result())
    assert '"total_cost_usd": 0.00024' in plain
    for number, (amount, usd) in enumerate(
        (
            ("0.12345600000000000001", Decimal("0.123457")),
            ("1e-400", Decimal("0.000001")),
            ("-1e-400", None),
            ("-0.0", Decimal("0.000000")),
        )
    ):
        said = plain.replace('"total_cost_usd": 0.00024', f'"total_cost_usd": {amount}')
        program = clients.claude(
            tmp_path / str(number),
            {"out": [clients.claude_init(), clients.claude_assistant(), said]},
        )
        seat = clients.seat(program, "claude-sonnet")
        outcome = claude_code.ClaudeCode().execute(
            seat, clients.task(tmp_path, seat, number=number)
        )
        assert outcome.run.state == "succeeded", (amount, outcome.run.error)
        usage = outcome.run.usage
        assert usage is not None and usage.cost.usd == usd, (amount, usage.cost)
        assert usage.cost.basis == ("unknown" if usd is None else usage.cost.basis)
