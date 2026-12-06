"""The hook of every submitted prompt: an ordinary prompt passes, a command is routed or stopped."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from conftest import ROOT
from test_interface import Breaks, Late, Served, another_store, serve

from agent_router import cli
from agent_router.client import hook, notes, routing
from agent_router.client.activation import Activation, Convention, match
from agent_router.client.routing import key_for, project_of
from agent_router.config import PROJECT_FILE
from agent_router.contracts import TaskRequest
from agent_router.contracts.api import ErrorCode, RouterError, RunState, SubmitResponse
from agent_router.contracts.base import Mode
from agent_router.interface import Refused, Unanswered, Unsent, refusal, wire
from agent_router.interface.wire import Listener, SocketTasks

CLAUDE = ["--client", "claude-code", "--bundle-version", "0.1.0"]
CODEX = ["--client", "codex", "--bundle-version", "0.1.0"]


class Never:
    """A router nobody may ask: an ordinary prompt is not its business."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the router was asked to {name}")


@pytest.fixture
def served(tmp_path: Path) -> Served:
    return serve(tmp_path / "g")


def claude(served: Served, prompt: str, /, **more: Any) -> bytes:
    """The event as Claude Code 2.1 sends it for a prompt a person submitted."""
    event = {
        "session_id": "0d6c1c7e-5f0b-4d0e-9d57-1a2b3c4d5e6f",
        "transcript_path": "/home/alice/.claude/projects/infra/0d6c1c7e.jsonl",
        "cwd": str(served.installation.repository),
        "permission_mode": "default",
        "hook_event_name": "UserPromptSubmit",
        "prompt": prompt,
        "prompt_id": "5a1e2f3c-0001",
    }
    event.update(more)
    return json.dumps({name: value for name, value in event.items() if value is not None}).encode()


def codex(served: Served, prompt: str, /, **more: Any) -> bytes:
    """The event as Codex 0.172 sends it."""
    event = {
        "session_id": "019b2f6e-aaaa-7bbb-8ccc-0123456789ab",
        "turn_id": "turn-7",
        "transcript_path": None,
        "cwd": str(served.installation.repository),
        "hook_event_name": "UserPromptSubmit",
        "model": "gpt-6.2-astra",
        "permission_mode": "default",
        "prompt": prompt,
    }
    event.update(more)
    return json.dumps(event).encode()


def told(output: str) -> str:
    """What a routed prompt puts into the session."""
    answer = json.loads(output)
    assert set(answer) == {"hookSpecificOutput"}
    assert answer["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    context = answer["hookSpecificOutput"]["additionalContext"]
    assert isinstance(context, str) and context.startswith("[agent-router] ")
    return context


def stopped(output: str) -> str:
    """Why a prompt was stopped, as the person is shown it."""
    answer = json.loads(output)
    assert set(answer) == {"decision", "reason"} and answer["decision"] == "block"
    assert isinstance(answer["reason"], str) and answer["reason"].startswith("agent-router: ")
    return answer["reason"]


def runs(served: Served) -> list[TaskRequest]:
    return [run.request for run in served.ledgers._state.runs.values()]


@pytest.mark.parametrize(
    "prompt",
    [
        "fix the typo in the README",
        "",
        "   \n",
        "please autoroute OPS-1240",
        "autoroutes OPS-1240",
        "autoroute, please: OPS-1240",
        "auto route OPS-1240",
        "> autoroute OPS-1240",
        "`autoroute OPS-1240`",
        "what does\nautoroute OPS-1240\ndo?",
        # The command is on the first line or it is not a command.
        "\nautoroute OPS-1240",
        "\n   autoroute OPS-1240",
        "  \n/autoroute OPS-1240",
        "\r\nautoroute OPS-1240",
        "/help",
        "$autoroute OPS-1240",
        "/autoroute-plan OPS-1240",
        "//autoroute OPS-1240",
    ],
)
def test_an_ordinary_prompt_is_answered_with_nothing(served: Served, prompt: str) -> None:
    assert hook.run(CLAUDE, claude(served, prompt), Never()) == (0, "", "")


def test_only_a_prompt_a_person_submitted_in_the_main_session_is_read(served: Served) -> None:
    command = "autoroute OPS-1240 only the staging group"
    # A prompt of a sub-agent, whatever it says: both clients mark it with its id.
    for mark in ({"agent_id": "a-17"}, {"agent_id": "a-17", "agent_type": "Explore"}):
        assert hook.run(CLAUDE, claude(served, command, **mark), Never()) == (0, "", "")
        assert hook.run(CODEX, codex(served, command, **mark), Never()) == (0, "", "")
    assert runs(served) == []
    # The main session under an agent the person chose (claude --agent reviewer) has a
    # type and no id. Its prompts are a person's, and its command is a command.
    for number, mark in enumerate(({"agent_type": "reviewer"}, {"agent_id": "", "agent_type": ""})):
        event = claude(served, command, prompt_id=f"named-{number}", **mark)
        assert "[agent-router]" in hook.run(CLAUDE, event, served.tasks)[1]
        assert len(runs(served)) == number + 1
    # Another event, and an event that is not one.
    for name in ("PreToolUse", "UserPromptExpansion", "SessionStart", None, 7):
        event = claude(served, command, hook_event_name=name)
        assert hook.run(CLAUDE, event, Never()) == (0, "", "")
    for prompt in (None, 7, ["autoroute OPS-1240"], {"text": command}):
        assert hook.run(CLAUDE, claude(served, "x", prompt=prompt), Never()) == (0, "", "")
    assert hook.run(CLAUDE, b'["autoroute OPS-1240"]', Never()) == (0, "", "")
    # What cannot be read is a failed hook the client shows, not a silent pass.
    status, output, problem = hook.run(CLAUDE, b"autoroute OPS-1240", Never())
    assert (status, output) == (1, "") and "not JSON" in problem


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--client", "cursor"],
        ["--client"],
        ["--client", "codex", "--client", "codex"],
        ["--client", "codex", "--mode", "execute"],
        ["--client", "codex", "--prefix", ""],
        ["--client", "codex", "--command", "two words"],
        ["--client", "codex", "--bundle-version", "0.1.0", "--bundle-version", "0.2.0"],
        ["--client", "codex", "--routed", "quietly"],
    ],
)
def test_a_wrong_entry_is_a_failed_hook(served: Served, arguments: list[str]) -> None:
    status, output, problem = hook.run(arguments, claude(served, "autoroute OPS-1240"), Never())
    assert (status, output) == (1, "") and problem.startswith("agent-router hook: ")


def test_a_command_with_nothing_to_route_is_stopped_with_its_usage(served: Served) -> None:
    for prompt, said in (
        ("autoroute", "the command needs a task"),
        ("AUTOROUTE PLAN  ", "the command needs a task"),
        ("autoroute --budget five OPS-1240", "--budget takes an amount"),
        ("autoroute --mode=execute OPS-1240", "the only option is --budget"),
        ("/autoroute", "the command needs a task"),
    ):
        status, output, problem = hook.run(CLAUDE, claude(served, prompt), Never())
        reason = stopped(output)
        assert (status, problem) == (0, "") and said in reason
        assert "autoroute plan [--budget <USD>]" in reason
    assert runs(served) == []


def test_a_command_becomes_a_run_and_the_session_is_told_which(served: Served) -> None:
    prompt = "autoroute OPS-1240 only the staging group"
    status, output, problem = hook.run(CLAUDE, claude(served, prompt), served.tasks)
    assert (status, problem) == (0, "")
    (request,) = runs(served)
    (run_id,) = served.ledgers._state.runs
    context = told(output)
    assert f"as run {run_id} (mode execute, project infra)" in context
    assert "Do not do the task yourself" in context and "task_status" in context
    # The command names the installation by its directory, whatever shell it is run in.
    follow = routing.command_line(wire.directory(None), "status", run_id)
    assert follow in context and os.path.isabs(str(wire.directory(None)))
    # Everything of the request is what the person typed, where they typed it.
    assert (request.mode, request.project) == (Mode.EXECUTE, "infra")
    assert (request.task.jira_key, request.task.text) == ("OPS-1240", "only the staging group")
    assert request.workspace.cwd == str(served.installation.repository)
    assert request.budget is None
    assert request.client.model_dump() == {
        "name": "claude-code",
        "version": "unknown",
        "bundle_version": "0.1.0",
    }
    assert served.tasks.status(run_id).state is RunState.ACCEPTED

    # An installation that keeps the task from the session's model: the same run, told
    # to the person, and nothing for the session to read.
    kept = stopped(hook.run([*CLAUDE, "--routed", "stop"], claude(served, prompt), served.tasks)[1])
    assert f"routed as run {run_id} (mode execute, project infra)" in kept
    assert "already started" in kept and "was not given the task" in kept
    assert follow in kept and len(runs(served)) == 1

    # The hook run again for the same prompt is the same run.
    again = told(hook.run(CLAUDE, claude(served, prompt), served.tasks)[1])
    assert run_id in again and "already started" in again and len(runs(served)) == 1
    # The next prompt of the session is another one.
    other = claude(served, prompt, prompt_id="5a1e2f3c-0002")
    assert run_id not in told(hook.run(CLAUDE, other, served.tasks)[1])
    assert len(runs(served)) == 2


def test_spaces_and_tabs_before_the_command_do_not_count(served: Served) -> None:
    """The command starts the first line. Indentation is not a line."""
    for number, prompt in enumerate(
        (" \t autoroute OPS-1240 staging", "\t/autoroute OPS-1240 staging")
    ):
        event = claude(served, prompt, prompt_id=f"indented-{number}")
        assert "[agent-router]" in hook.run(CLAUDE, event, served.tasks)[1]
    assert [(run.task.jira_key, run.task.text) for run in runs(served)] == [
        ("OPS-1240", "staging")
    ] * 2


def test_each_client_spells_the_command_its_own_way(served: Served) -> None:
    hook.run(CLAUDE, claude(served, "/autoroute OPS-1240 staging"), served.tasks)
    hook.run(CODEX, codex(served, "$AutoRoute --budget 2.50 fix the flaky test"), served.tasks)
    first, second = runs(served)
    assert (first.task.jira_key, first.task.text, first.client.name) == (
        "OPS-1240",
        "staging",
        "claude-code",
    )
    assert (second.task.jira_key, second.task.text, second.client.name) == (
        None,
        "fix the flaky test",
        "codex",
    )
    assert second.budget is not None and second.budget.max_cost_usd == Decimal("2.50")
    # The other client's spelling is not this client's command.
    assert hook.run(CODEX, codex(served, "/autoroute OPS-1240"), Never()) == (0, "", "")
    # An installation names its own prefixes, and its command stands for the first.
    local = [*CODEX, "--prefix", "autoroutuj", "--prefix", "route this", "--command", "ar"]
    for prompt in ("autoroutuj OPS-7", "Route This OPS-8", "$ar OPS-9"):
        assert (
            "[agent-router]"
            in hook.run(local, codex(served, prompt, turn_id=prompt), served.tasks)[1]
        )
    assert hook.run(local, codex(served, "autoroute OPS-1240"), Never()) == (0, "", "")
    assert hook.run(local, codex(served, "route OPS-1240"), Never()) == (0, "", "")
    assert [run.task.jira_key for run in runs(served)[2:]] == ["OPS-7", "OPS-8", "OPS-9"]


def test_a_prompt_is_one_run_however_often_its_hook_runs(served: Served) -> None:
    event = json.loads(codex(served, "autoroute OPS-1240"))
    assert key_for("codex", event) == key_for("codex", dict(event))
    assert key_for("codex", event).startswith("prompt-")
    for other in ({"turn_id": "turn-8"}, {"session_id": "another"}):
        assert key_for("codex", {**event, **other}) != key_for("codex", event)
    assert key_for("claude-code", event) != key_for("codex", event)
    # Claude Code names the prompt, Codex the turn.
    assert key_for("codex", {**event, "prompt_id": "p"}) != key_for("codex", event)
    # A client that names neither: every submission is its own, never a guess.
    for missing in ({"turn_id": None}, {"session_id": ""}, {"turn_id": 7}):
        nameless = {**event, **missing}
        assert key_for("codex", nameless).startswith("once-")
        assert key_for("codex", nameless) != key_for("codex", nameless)
    hook.run(CODEX, codex(served, "autoroute OPS-1240"), served.tasks)
    hook.run(CODEX, codex(served, "autoroute OPS-1240"), served.tasks)
    assert len(runs(served)) == 1
    hook.run(CODEX, codex(served, "autoroute OPS-1240", turn_id=None), served.tasks)
    hook.run(CODEX, codex(served, "autoroute OPS-1240", turn_id=None), served.tasks)
    assert len(runs(served)) == 3


def test_two_commands_in_one_turn_are_two_tasks(served: Served) -> None:
    """Codex names the turn, and a turn takes more input while it runs (steering)."""
    event = json.loads(codex(served, "autoroute OPS-1240"))
    steered = {**event, "prompt": "autoroute OPS-1241 the other one"}
    assert key_for("codex", steered) != key_for("codex", event)
    assert key_for("codex", steered).startswith("prompt-")
    first = told(hook.run(CODEX, codex(served, "autoroute OPS-1240"), served.tasks)[1])
    second = told(
        hook.run(CODEX, codex(served, "autoroute OPS-1241 the other one"), served.tasks)[1]
    )
    assert "idempotency_conflict" not in second
    assert [run.task.jira_key for run in runs(served)] == ["OPS-1240", "OPS-1241"]
    # The same text under the same turn is the same prompt delivered twice: one run.
    again = told(hook.run(CODEX, codex(served, "autoroute OPS-1240"), served.tasks)[1])
    assert "already started" in again and len(runs(served)) == 2
    assert first.split(" as run ")[1][:36] == again.split(" as run ")[1][:36]


def test_what_the_router_refuses_stops_the_prompt_with_the_blocker(served: Served) -> None:
    # This caller's grant is for execution only.
    output = hook.run(CLAUDE, claude(served, "autoroute plan a migration to RDS"), served.tasks)[1]
    reason = stopped(output)
    assert reason.startswith("agent-router: not routed (mode_not_allowed). ")
    assert "This prompt started no run, and the task was not started another way." in reason
    assert "will be refused again" in reason
    # A directory that is in no project is sent naming none, for the router to judge
    # (ADR 0024); this one's ledger knows it as no workspace. One whose project file says
    # nothing is no request at all.
    outside = served.installation.repository.parent
    sent: list[TaskRequest] = []

    class Recording:
        def submit(self, request: TaskRequest) -> SubmitResponse:
            sent.append(request)
            return served.tasks.submit(request)

    reason = stopped(
        hook.run(CLAUDE, claude(served, "autoroute OPS-1", cwd=str(outside)), Recording())[1]
    )
    assert "(workspace_not_authorized)" in reason
    assert [one.project for one in sent] == [None]
    for cwd in (None, "relative/path", 7):
        reason = stopped(hook.run(CLAUDE, claude(served, "autoroute OPS-1", cwd=cwd), Never())[1])
        assert "(invalid_request)" in reason
    # What the contract does not take is said by field and rule, never repeated.
    (outside / ".agent-router").mkdir()
    (outside / PROJECT_FILE).write_text("project: The Billing Team\n")
    reason = stopped(
        hook.run(CLAUDE, claude(served, "autoroute OPS-1", cwd=str(outside)), Never())[1]
    )
    assert "(invalid_request)" in reason and "project: string_pattern_mismatch" in reason
    assert "Billing" not in reason
    assert runs(served) == []


def test_a_project_is_the_nearest_definition_above_the_directory(tmp_path: Path) -> None:
    def refused(cwd: Path) -> ErrorCode:
        with pytest.raises(Refused) as no:
            project_of(str(cwd))
        return no.value.error.code

    outer = tmp_path / "outer"
    inner = outer / "services" / "billing"
    deep = inner / "src" / "pkg"
    deep.mkdir(parents=True)
    # None above: the router is to choose (ADR 0024).
    assert project_of(str(deep)) is None
    (outer / ".agent-router").mkdir()
    (outer / PROJECT_FILE).write_text("project: infra\n")
    assert project_of(str(deep)) == project_of(str(outer)) == "infra"
    (inner / ".agent-router").mkdir()
    (inner / PROJECT_FILE).write_text("project: billing\nmore: [1, 2]\n")
    assert (project_of(str(deep)), project_of(str(outer))) == ("billing", "infra")
    # A definition that names no project is not skipped for the one above it.
    for text in ("", "- infra\n", "project: [infra]\n", "project: {a: 1}\n", "{", "x" * 300_000):
        (inner / PROJECT_FILE).write_text(text)
        assert refused(deep) is ErrorCode.INVALID_CONFIGURATION
        assert project_of(str(outer)) == "infra"
    # One that cannot be read is not taken for none: the project is not known. A link that
    # leads to itself, or a directory at its name, cannot be read by root either.
    definition = inner / PROJECT_FILE
    definition.unlink()
    definition.symlink_to(definition.name)
    assert refused(deep) is ErrorCode.INVALID_CONFIGURATION
    definition.unlink()
    definition.mkdir()
    assert refused(deep) is ErrorCode.INVALID_CONFIGURATION
    definition.rmdir()
    definition.write_text("project: billing\n")
    if os.geteuid() != 0:  # root reads a file of mode 000
        definition.chmod(0o000)
        try:
            assert refused(deep) is ErrorCode.INVALID_CONFIGURATION
        finally:
            definition.chmod(0o600)
    assert project_of(str(deep)) == "billing"


def test_a_project_file_that_leads_nowhere_is_not_taken_for_none(tmp_path: Path) -> None:
    """A link at the project file's name, or at its directory's, that leads nowhere is a
    file that cannot be read: not none, and not the project above it either."""
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    (outer / ".agent-router").mkdir()
    (outer / PROJECT_FILE).write_text("project: infra\n")
    (inner / ".agent-router").mkdir()
    (inner / PROJECT_FILE).symlink_to(tmp_path / "missing")
    with pytest.raises(Refused) as refused:
        project_of(str(inner))
    assert refused.value.error.code is ErrorCode.INVALID_CONFIGURATION
    (inner / PROJECT_FILE).unlink()
    (inner / ".agent-router").rmdir()
    (inner / ".agent-router").symlink_to(tmp_path / "gone")
    with pytest.raises(Refused) as refused:
        project_of(str(inner))
    assert refused.value.error.code is ErrorCode.INVALID_CONFIGURATION
    (inner / ".agent-router").unlink()
    assert project_of(str(inner)) == "infra"


def _repository_at(where: Path) -> None:
    where.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(where)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(where),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "start",
        ],
        check=True,
    )


def test_a_checkout_in_another_one_is_not_the_other_s_project(tmp_path: Path) -> None:
    """Above the top of the checkout it starts in, the hook looks only in directories in no
    repository (an operator's): a file of the repository around it is not this one's."""
    outer = tmp_path / "outer"
    _repository_at(outer)
    (outer / ".agent-router").mkdir()
    (outer / PROJECT_FILE).write_text("project: notes\n")
    (outer / "vendor" / "lib").mkdir(parents=True)
    assert project_of(str(outer / "vendor" / "lib")) == "notes"
    _repository_at(outer / "vendor" / "inner")
    (outer / "vendor" / "inner" / "src").mkdir()
    assert project_of(str(outer / "vendor" / "inner" / "src")) is None
    _repository_at(outer / "vendor" / "inner" / "deeper")
    assert project_of(str(outer / "vendor" / "inner" / "deeper")) is None
    subprocess.run(
        ["git", "-C", str(outer), "worktree", "add", "-q", "-b", "side", str(outer / "side")],
        check=True,
    )
    assert project_of(str(outer / "side")) is None
    # A directory in no repository above a checkout, the operator's, still names it.
    operators = tmp_path / "operators"
    (operators / ".agent-router").mkdir(parents=True)
    (operators / PROJECT_FILE).write_text("project: infra\n")
    _repository_at(operators / "repo")
    assert project_of(str(operators / "repo")) == "infra"


class Broken:
    def submit(self, request: TaskRequest) -> SubmitResponse:
        raise RuntimeError("the supervisor's answer could not be made sense of")


def replayed(reason: str) -> list[str]:
    """The command an unknown outcome names, as the words a shell would make of it."""
    assert reason.startswith("agent-router: it is not known whether the router took this task.")
    assert "Do not type the task again" in reason and "started no run" not in reason
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    words = shlex.split(line)
    assert words[:3] == ["agent-router", "task", "submit"] and "--key" in words
    return words[1:]


def keyed(reason: str) -> list[str]:
    """The command with the key that a reason names, whatever the reason is."""
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    words = shlex.split(line)
    assert words[:3] == ["agent-router", "task", "submit"] and "--key" in words
    return words[1:]


def for_now(reason: str, code: str = "router_unavailable") -> list[str]:
    """The command that a refusal which need not last names.

    Such a refusal is said of this run of the hook, with its code, and the
    person is given the key and is not sent back to the keyboard.
    """
    assert reason.startswith(f"agent-router: not routed by this run of the hook ({code}). ")
    assert (
        "This run of the hook started nothing, and the task was not started another way." in reason
    )
    assert "Do not type the task again" in reason
    assert "started no run" not in reason and "again is safe" not in reason
    return keyed(reason)


def test_once_a_prompt_asked_for_routing_nothing_lets_it_through(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("AGENT_ROUTER_CONFIG_DIR", raising=False)
    event = claude(served, "autoroute OPS-1240")
    # Something broke while the router was being asked: what it did is not known.
    status, output, problem = hook.run(CLAUDE, event, Broken())
    assert (status, problem) == (0, "")
    first = replayed(stopped(output))
    assert "could not be made sense of" not in output
    # No supervisor is running for this installation: nothing was sent, and that is said.
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    reason = stopped(hook.run(here, claude(served, "autoroute OPS-1240", prompt_id="second"))[1])
    assert "nothing was sent to a router" in reason
    assert for_now(reason)[2:4] == ["--dir", str(served.installation.directory)]
    # The installation is not there at all.
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(served.installation.directory / "none"))
    reason = stopped(hook.run(CLAUDE, claude(served, "autoroute OPS-1240", prompt_id="third"))[1])
    assert "no router is running for" in reason and for_now(reason)
    # The first prompt again is still the request nobody can account for,
    # whichever installation is selected by now, and the command is the same.
    assert replayed(stopped(hook.run(here, event)[1])) == first
    assert runs(served) == []


def test_a_task_the_router_took_without_answering_is_not_called_not_routed(
    served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case, on a real socket: accepted by the router, and the answer too late."""
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute --budget 2.50 OPS-1240 only the staging group")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        began = time.monotonic()
        status, output, problem = hook.run(here, event, deadline=0.6)
        assert time.monotonic() - began < 1.2
        assert (status, problem) == (0, "")
        words = replayed(stopped(output))
        # The router has the run all the while.
        (run_id,) = served.ledgers._state.runs
        # The command the person was given finds that run. It starts nothing.
        assert words[2:6] == [
            "--dir",
            str(served.installation.directory),
            "--router",
            served.router,
        ]
        assert cli.main(words) == 0
        found = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert (found.run_id, found.created) == (run_id, False)
        # The hook run again for the same prompt is that run too.
        assert run_id in told(hook.run(here, event)[1])
        assert len(served.ledgers._state.runs) == 1
        # What the message warns against: the task typed again is a second run.
        hook.run(here, claude(served, "autoroute OPS-1240", prompt_id="typed-again"))
        assert len(served.ledgers._state.runs) == 2


def test_the_command_line_names_the_key_of_a_request_it_cannot_account_for(
    served: Served, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --key the key is made up for the call. It is said before it is lost."""
    here = ["--dir", str(served.installation.directory)]
    typed = ["--cwd", str(served.installation.repository), "--", "autoroute", "OPS-1240"]
    monkeypatch.setattr(
        cli,
        "supervisor",
        lambda _, router=None, greeted=None: SocketTasks(
            served.socket, timeout=0.3, router=router, greeted=greeted
        ),
    )
    with Listener(served.socket, Late(served.tasks, 1.0), timeout=5, router=served.router):
        assert cli.main(["task", "submit", *here, *typed]) == 1
        said = capsys.readouterr()
        assert said.out == "" and "is not known" in said.err
        (line,) = [line for line in said.err.splitlines() if line.startswith("  agent-router ")]
        assert "Do not type the task again" in said.err
        words = shlex.split(line)[1:]
        assert words[words.index("--key") + 1].startswith("once-")
        assert words[2:6] == [
            "--dir",
            str(served.installation.directory),
            "--router",
            served.router,
        ]
        (run_id,) = served.ledgers._state.runs
        # Asked again as the message says: the run the router has, and no second one.
        assert cli.main(words) == 0
        found = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert (found.run_id, found.created) == (run_id, False)
        # A run that is named is simply asked for again.
        monkeypatch.undo()
        assert cli.main(["task", "status", run_id, *here]) == 0
    assert len(served.ledgers._state.runs) == 1


class Flaky:
    """Tasks that carry a submission out and then fail to answer, as often as ``fail`` says."""

    def __init__(self, served: Served, fail: int, then: type[Refused] | None = None) -> None:
        self._served = served
        self._fail = fail
        self._then = then
        self.asked = 0

    def submit(self, request: TaskRequest) -> SubmitResponse:
        self.asked += 1
        if self.asked > self._fail and self._then is not None:
            raise refusal(ErrorCode.ROUTER_UNAVAILABLE, "nobody there", kind=self._then)
        answer = self._served.tasks.submit(request)
        if self.asked <= self._fail:
            raise refusal(ErrorCode.ROUTER_UNAVAILABLE, "no answer", kind=Unanswered)
        return answer


def test_the_hook_asks_again_with_the_same_key_while_it_has_time(served: Served) -> None:
    event = claude(served, "autoroute OPS-1240")
    flaky = Flaky(served, fail=2)
    context = told(hook.run(CLAUDE, event, flaky, deadline=5)[1])
    (run_id,) = served.ledgers._state.runs
    assert flaky.asked == 3 and run_id in context and "already started" in context
    # A router that cannot be reached afterwards does not make an earlier attempt undone.
    other = claude(served, "autoroute OPS-1241", prompt_id="5a1e2f3c-0002")
    gone = Flaky(served, fail=1, then=Unsent)
    began = time.monotonic()
    replayed(stopped(hook.run(CLAUDE, other, gone, deadline=1.2)[1]))
    assert gone.asked > 2 and time.monotonic() - began < 1.2
    assert len(served.ledgers._state.runs) == 2
    # The router's own refusal is an answer: it is reported, and nothing is asked again.
    never = Flaky(served, fail=0, then=Refused)
    third = claude(served, "autoroute OPS-1242", prompt_id="5a1e2f3c-0003")
    reason = stopped(hook.run(CLAUDE, third, never, deadline=5)[1])
    assert for_now(reason) and "nobody there" in reason
    assert never.asked == 1 and len(served.ledgers._state.runs) == 2


def test_a_refusal_of_the_second_asking_does_not_settle_the_first(served: Served) -> None:
    """The reviewer's case: taken, not answered, and then refused when asked again.

    The router judges an attempt by what holds when it arrives. That it
    refuses the second says nothing about the first, and the hook says that.
    """
    event = claude(served, "autoroute OPS-1240")
    flaky = Flaky(served, fail=1, then=Refused)
    reason = stopped(hook.run(CLAUDE, event, flaky, deadline=5)[1])
    assert flaky.asked == 2 and len(served.ledgers._state.runs) == 1
    replayed(reason)
    assert "Asked again, the router refused (router_unavailable): nobody there" in reason
    assert "does not say what became of the first" in reason


def test_a_run_the_router_kept_before_it_failed_is_not_called_not_started(served: Served) -> None:
    """The reviewer's case, on a real socket: the run is recorded, then the service breaks."""
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    broken = Breaks(served.tasks, RuntimeError("no receipt"))
    with Listener(served.socket, broken, timeout=5, router=served.router):
        reason = stopped(hook.run(here, event, deadline=1.5)[1])
    words = replayed(reason)
    assert words[2:6] == ["--dir", str(served.installation.directory), "--router", served.router]
    # One run, however often the hook asked again while it had time.
    assert len(served.ledgers._state.runs) == 1


def test_the_recovery_command_means_the_router_the_request_was_sent_to(
    served: Served,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's case: the printed command run in a shell that selects another installation.

    It names the installation, so it goes where the request went. And it names
    the router, so a store that knows none of that installation's runs is not
    asked: the key would be new there, and the task would start a second time.
    """
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(served.installation.directory))
    event = claude(served, "autoroute OPS-1240 only the staging group")
    other = another_store(served)
    elsewhere = tmp_path / "another-installation"
    elsewhere.mkdir(mode=0o700)
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        # The installation comes from the environment here, as the documents allow.
        words = replayed(stopped(hook.run(CLAUDE, event, deadline=0.6)[1]))
        (run_id,) = served.ledgers._state.runs
        with Listener(wire.make_room(elsewhere), other.tasks, router=other.router):
            monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(elsewhere))
            assert cli.main(words) == 0
            found = SubmitResponse.parse(json.loads(capsys.readouterr().out))
            assert (found.run_id, found.created) == (run_id, False)
    assert other.ledgers._state.runs == {}
    # The same place, and a router that keeps other runs: it is not asked.
    with Listener(served.socket, other.tasks, router=other.router):
        assert cli.main(words) == 1
        said = capsys.readouterr()
        assert said.out == "" and "nothing was sent to a router" in said.err
        assert other.router in said.err and served.router in said.err
        # Nor without the router's name on the command line: the note of the key has it.
        assert cli.main([word for word in words if word not in ("--router", served.router)]) == 1
        assert "nothing was sent to a router" in capsys.readouterr().err
    assert other.ledgers._state.runs == {} and len(served.ledgers._state.runs) == 1


def test_the_hook_run_again_for_a_prompt_goes_by_what_its_earlier_run_left(
    served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: the same event again, after a run that lost the router's receipt.

    Every run of the hook makes the same key of the event, and a run starts
    from the note the earlier one left, not from nothing.
    """
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute --budget 2.50 OPS-1240 only the staging group")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        first = replayed(stopped(hook.run(here, event, deadline=0.6)[1]))
    (run_id,) = served.ledgers._state.runs
    # Nobody listens now, and the very same event comes again.
    reason = stopped(hook.run(here, event)[1])
    assert replayed(reason) == first
    assert "An earlier run of the hook for this same prompt sent it, or was about to" in reason
    assert "This run reached no router (router_unavailable): no router is running" in reason
    # A router with another store at that place is not asked: the note names the router.
    other = another_store(served)
    with Listener(served.socket, other.tasks, router=other.router):
        reason = stopped(hook.run(here, event)[1])
        assert replayed(reason) == first and other.router in reason
    assert other.ledgers._state.runs == {}
    # The router refuses the later asking: that is not about the earlier one.
    refusing = Flaky(served, fail=0, then=Refused)
    reason = stopped(hook.run(here, event, refusing)[1])
    assert replayed(reason) == first and refusing.asked == 1
    assert "This run was refused (router_unavailable): nobody there" in reason
    assert "does not say what became of the earlier one" in reason
    # Nor is a run that could not even make the request, its project file naming none.
    definition = served.installation.repository / PROJECT_FILE
    kept = definition.read_bytes()
    definition.write_text("project: [infra]\n")
    reason = stopped(hook.run(here, event, Never())[1])
    # It has no request to hold against the note, so it speaks of the key's
    # earlier use, names no router's refusal, and gives the same command.
    assert reason.startswith(
        "agent-router: nothing was sent by this run of the hook. The request of this prompt "
        "could not be made (invalid_configuration): "
    )
    assert "and has no answer that this machine knows of." in reason
    assert "Whether this prompt is that request could not be told" in reason
    assert "refused (" not in reason and "started no run" not in reason
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    assert shlex.split(line)[1:] == first
    definition.write_bytes(kept)
    # A prompt typed anew is another request, and knows nothing of this.
    reason = stopped(hook.run(here, claude(served, "autoroute OPS-1241", prompt_id="another"))[1])
    assert for_now(reason) != first
    # The router is back: the answer is the run it has had all along.
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        context = told(hook.run(here, event)[1])
        assert run_id in context and "already started" in context
    # From then on the prompt is that run, with a router to say so or without.
    for tasks in (None, Flaky(served, fail=0, then=Refused), Flaky(served, fail=9)):
        reason = stopped(hook.run(here, event, tasks, deadline=1.0)[1])
        assert reason.startswith(f"agent-router: this prompt is run {run_id} already.")
        assert "started no run" not in reason and "Typing the command again" not in reason
        assert shlex.join(["task", "status", "--dir", str(served.installation.directory)]) in reason
    assert len(served.ledgers._state.runs) == 1


def test_the_command_a_person_ran_for_a_request_settles_the_hooks_note_of_it(
    served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        words = replayed(stopped(hook.run(here, event, deadline=0.6)[1]))
        assert cli.main(words) == 0
    (run_id,) = served.ledgers._state.runs
    assert SubmitResponse.parse(json.loads(capsys.readouterr().out)).run_id == run_id
    reason = stopped(hook.run(here, event)[1])
    assert reason.startswith(f"agent-router: this prompt is run {run_id} already.")
    kept = notes.directory()
    assert kept == Path.home() / ".local/state/agent-router/run/asked"
    assert len(list(kept.iterdir())) == 1
    # A key a person made up is a request like any other: noted before it is
    # sent, and then that run wherever the command is run again.
    typed = ["--cwd", str(served.installation.repository), "--", "autoroute", "OPS-1241"]
    by_hand = ["task", "submit", "--dir", str(served.installation.directory), "--key", "by-hand-1"]
    seen = Seen(served.tasks)
    seen.go.set()
    with Listener(served.socket, seen, timeout=5, router=served.router):
        assert cli.main([*by_hand, *typed]) == 0
        made = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert cli.main([*by_hand, *typed]) == 0
        again = SubmitResponse.parse(json.loads(capsys.readouterr().out))
    assert made.created and (again.run_id, again.created) == (made.run_id, False)
    there = {
        "to": str(served.installation.directory),
        "of": of(served, "autoroute OPS-1241"),
        "router": served.router,
    }
    asked = {"said": "asked", **there, "run": None}
    assert asked in seen.noted[0] and {"said": "run", **there, "run": made.run_id} in seen.noted[1]
    assert len(list(kept.iterdir())) == 2
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in kept.iterdir())
    assert kept.stat().st_mode & 0o777 == 0o700
    # Refused, or with nobody there, such a command leaves no note. Without a key it makes none.
    assert cli.main([*by_hand[:-1], "by-hand-2", *typed]) == 1
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        assert cli.main([*by_hand[:-2], "--cwd", "/nonexistent", "--", "autoroute", "x"]) == 1
        assert (
            cli.main([*by_hand[:-1], "by-hand-3", "--cwd", "/nonexistent", "--", *typed[3:]]) == 1
        )
        assert cli.main([*by_hand[:-2], *typed]) == 0
    capsys.readouterr()
    assert len(list(kept.iterdir())) == 2


def test_a_prompt_that_was_refused_or_never_sent_leaves_no_note(served: Served) -> None:
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    kept = notes.directory()
    # Nobody listens. The key the person is given needs no note: it is the prompt's.
    nobody = for_now(stopped(hook.run(here, event)[1]))
    assert nobody[nobody.index("--key") + 1] == key_for("claude-code", json.loads(event))
    assert list(kept.iterdir()) == []
    # The router refuses the first asking there is.
    reason = stopped(hook.run(here, event, Flaky(served, fail=0, then=Refused))[1])
    assert for_now(reason) and list(kept.iterdir()) == []
    # A run that was stopped before it sent anything says nothing to the next one.
    held = notes.Note(key_for("claude-code", json.loads(event)))
    assert held.take(lambda: 1.0) is False
    held.close()
    assert for_now(stopped(hook.run(here, event)[1])) == nobody
    # A note nobody settled is forgotten in the end.
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        replayed(stopped(hook.run(here, event, deadline=0.6)[1]))
    (note,) = kept.iterdir()
    assert [json.loads(line) for line in note.read_text().splitlines()] == [
        {
            "said": "asked",
            "to": str(served.installation.directory),
            "of": of(served),
            "router": served.router,
            "run": None,
        }
    ]
    long_ago = time.time() - notes.KEPT_S - 60
    os.utime(note, (long_ago, long_ago))
    assert for_now(stopped(hook.run(here, event)[1])) == nobody
    assert list(kept.iterdir()) == []


def test_two_runs_of_the_hook_for_one_prompt_take_their_turns(served: Served) -> None:
    """Two hook entries of one client both run for a prompt, at the same time."""
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    key = key_for("claude-code", json.loads(event))
    held = notes.Note(key)
    held.take(lambda: 1.0)
    # The other run is still at it when this one's time is up: this one sent
    # nothing, does not speak for the other, and does not send the person
    # back to the keyboard.
    began = time.monotonic()
    reason = stopped(hook.run(here, event, Never(), deadline=0.8)[1])
    assert time.monotonic() - began < 0.8
    assert reason.startswith(
        "agent-router: not routed by this run of the hook (internal). Another run for this "
        "same prompt, the hook's or the command with its key, was handing it over"
    )
    assert "Its answer is the one to go by." in reason
    assert "This run sent nothing to the router" in reason
    assert "started no run" not in reason and "Typing the command again" not in reason
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    words = shlex.split(line)
    assert words[words.index("--key") + 1] == key and "--router" not in words
    # Once the other run has noted where the request goes, that is what is said.
    held.write(served.installation.directory, served.router, of(served))
    reason = stopped(hook.run(here, event, Never(), deadline=0.8)[1])
    assert "Another run for this same prompt" in reason
    assert replayed(reason)[2:6] == [
        "--dir",
        str(served.installation.directory),
        "--router",
        served.router,
    ]
    # The other run ends with the router's receipt while this one waits: it is that run.
    answer = served.tasks.submit(
        routing.request(
            match("autoroute OPS-1240"),  # type: ignore[arg-type]
            cwd=str(served.installation.repository),
            client="claude-code",
            key=key,
            bundle_version="0.1.0",
        )
    )
    timer = threading.Timer(
        0.3,
        lambda: held.settle(
            served.installation.directory, answer.run_id, served.router, of(served)
        ),
    )
    timer.start()
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        context = told(hook.run(here, event, deadline=5)[1])
    timer.join()
    assert answer.run_id in context and "already started" in context
    # A run that holds a note which says the run: that is what is said, without waiting.
    held = notes.Note(key)
    held.take(lambda: 1.0)
    reason = stopped(hook.run(here, event, Never(), deadline=0.8)[1])
    held.close()
    assert reason.startswith(f"agent-router: this prompt is run {answer.run_id} already.")
    assert "This run of the hook sent nothing" in reason
    assert len(served.ledgers._state.runs) == 1


def test_a_run_that_was_stopped_while_it_took_the_note_leaves_it_as_it_was(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        first = replayed(stopped(hook.run(here, event, deadline=0.6)[1]))
    (note,) = notes.directory().iterdir()
    said = note.read_text()

    def stopped_here(*_: Any) -> bytes:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(os, "pread", stopped_here)
        reason = stopped(hook.run(here, event, Never())[1])
    assert "This run sent nothing to the router" in reason
    assert "started no run" not in reason and "Typing the command again" not in reason
    # It knows the key of the prompt, and that is what it tells the person to ask with.
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    assert shlex.split(line)[1:] == [w for w in first if w not in ("--router", served.router)]
    # The note still says what the earlier run left, and the next run goes by it.
    assert note.read_text() == said
    assert replayed(stopped(hook.run(here, event)[1])) == first


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes where nobody may")
def test_nothing_is_sent_that_could_not_be_noted(served: Served) -> None:
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    kept = notes.directory()
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.mkdir(mode=0o500)
    try:
        reason = stopped(hook.run(here, event, Never())[1])
    finally:
        kept.chmod(0o700)
    assert reason.startswith(
        "agent-router: not routed by this run of the hook (internal). The hook could not look "
        "for its note of this prompt (Permission denied), and it sends nothing it has not noted."
    )
    assert "This run sent nothing to the router" in reason
    # The reviewer's case: this prompt may be one an earlier run handed over.
    # The person is not told that typing it again is safe. They are given its key.
    assert "started no run" not in reason and "Typing the command again" not in reason
    assert "Do not type the task again" in reason
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    words = shlex.split(line)
    assert words[1:5] == ["task", "submit", "--dir", str(served.installation.directory)]
    assert words[words.index("--key") + 1] == key_for("claude-code", json.loads(event))


#: Two requests, by their fingerprints, for what a note does with any request.
ONE, TWO = "sha256:" + "1" * 64, "sha256:" + "2" * 64


def of(served: Served, text: str = "autoroute OPS-1240") -> str:
    """The fingerprint of the request that text is, typed in the served repository."""
    return routing.request(
        match(text),  # type: ignore[arg-type]
        cwd=str(served.installation.repository),
        client="claude-code",
        key="k" * 16,
    ).fingerprint()


def whole(line: bytes) -> bool:
    """Whether a line of a file is a whole line of a note."""
    try:
        return notes.Said.read(json.loads(line)) is not None
    except ValueError:
        return False


class Seen:
    """Tasks that say what the notes held when a request arrived, and keep the receipt back."""

    def __init__(self, tasks: Any) -> None:
        self._tasks = tasks
        self.noted: list[list[dict[str, Any]]] = []
        self.arrived, self.go = threading.Event(), threading.Event()

    def submit(self, request: TaskRequest) -> SubmitResponse:
        answer: SubmitResponse = self._tasks.submit(request)
        self.noted.append(
            [
                json.loads(line)
                for note in notes.directory().iterdir()
                for line in note.read_text().splitlines()
            ]
        )
        self.arrived.set()
        self.go.wait(20)
        return answer


def test_where_a_request_goes_is_noted_before_its_first_byte_is_sent(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: the hook is killed while the router that took the request is silent.

    Then another router is at that place, with a store that knows nothing of
    the request, and the client delivers the same event again.
    """
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    seen = Seen(served.tasks)
    with Listener(served.socket, seen, timeout=30, router=served.router):
        process = subprocess.Popen(
            [sys.executable, "-m", "agent_router.client.hook", *here],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert process.stdin is not None
        process.stdin.write(event)
        process.stdin.close()
        try:
            assert seen.arrived.wait(30)
        finally:
            process.kill()
            process.wait()
            seen.go.set()
    (run_id,) = served.ledgers._state.runs
    # When the router had the request, the note already said where it went.
    there = {
        "said": "asked",
        "to": str(served.installation.directory),
        "of": of(served),
        "router": served.router,
    }
    assert seen.noted == [[{**there, "run": None}]]
    other = another_store(served)
    with Listener(served.socket, other.tasks, timeout=5, router=other.router):
        reason = stopped(hook.run(here, event)[1])
    assert other.ledgers._state.runs == {} and other.router in reason
    assert replayed(reason)[2:6] == [
        "--dir",
        str(served.installation.directory),
        "--router",
        served.router,
    ]
    # The router that has it is back: it is the run it has had all along.
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        context = told(hook.run(here, event)[1])
    assert run_id in context and "already started" in context
    assert len(served.ledgers._state.runs) == 1
    # A note that cannot be written at that point stops the request. Nothing is sent.
    asked = Flaky(served, fail=0)

    def full(*_: Any) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    another = claude(served, "autoroute OPS-1241", prompt_id="another")
    with (
        Listener(served.socket, asked, timeout=5, router=served.router),
        monkeypatch.context() as patched,
    ):
        patched.setattr(notes.Note, "write", full)
        reason = stopped(hook.run(here, another)[1])
    assert asked.asked == 0 and len(served.ledgers._state.runs) == 1
    # The router that greeted is the one the command asks: nothing else knows the key's place.
    assert for_now(reason)[2:6] == [
        "--dir",
        str(served.installation.directory),
        "--router",
        served.router,
    ]
    assert (
        "the request could not be noted before it was sent (No space left on device); "
        "nothing was sent to a router" in reason
    )
    assert len(list(notes.directory().iterdir())) == 1


def test_a_note_keeps_what_it_said_when_a_later_line_cannot_be_written(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: the disk is full when the router's receipt is to be noted."""
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    write = os.write

    def full_for_a_receipt(handle: int, data: bytes) -> int:
        if b'"said":"run"' in data:
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        return write(handle, data)

    def cut_short(handle: int, data: bytes) -> int:
        return write(handle, data[: len(data) // 2] if b'"said":"run"' in data else data)

    with (
        Listener(served.socket, served.tasks, timeout=5, router=served.router),
        monkeypatch.context() as patched,
    ):
        patched.setattr(os, "write", full_for_a_receipt)
        context = told(hook.run(here, event)[1])
    (run_id,) = served.ledgers._state.runs
    assert run_id in context
    # The note still says where the request went, and the next run goes by it.
    reason = stopped(hook.run(here, event)[1])
    assert "started no run" not in reason
    words = replayed(reason)
    assert words[2:6] == ["--dir", str(served.installation.directory), "--router", served.router]
    # A line that was cut short is no line. The one before it stands.
    with (
        Listener(served.socket, served.tasks, timeout=5, router=served.router),
        monkeypatch.context() as patched,
    ):
        patched.setattr(os, "write", cut_short)
        assert run_id in told(hook.run(here, event)[1])
    assert replayed(stopped(hook.run(here, event)[1])) == words
    # And the next whole line is one: the cut one before it does not swallow it.
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        assert run_id in told(hook.run(here, event)[1])
    reason = stopped(hook.run(here, event)[1])
    assert reason.startswith(f"agent-router: this prompt is run {run_id} already.")
    (note,) = notes.directory().iterdir()
    lines = note.read_bytes().split(b"\n")
    assert [whole(line) for line in lines] == [True, False, True, False]
    assert len(served.ledgers._state.runs) == 1


def test_a_note_is_read_at_its_most_careful(served: Served) -> None:
    kept = notes.directory(make=True)
    key = "prompt-" + "a" * 48
    path = kept / hashlib.sha256(key.encode()).hexdigest()[:32]
    to = str(served.installation.directory)
    asked = json.dumps({"said": "asked", "to": to, "of": ONE, "router": served.router, "run": None})
    run = json.dumps({"said": "run", "to": to, "of": ONE, "router": None, "run": "run_" + "1" * 32})
    for text, said in (
        ("", None),
        (asked + "\n", "asked"),
        (asked + "\n" + run + "\n", "run"),
        # A line of a note that lacks only its end says what it says: the
        # next line that is added would end it.
        (asked, "asked"),
        (asked + "\n" + run, "run"),
        (asked + "\n" + run[:-1], "asked"),
        (run + "\n" + asked + "\n" + '{"said":"run"', "asked"),
        # Lines that were cut, however many, do not hide the whole one before them.
        (asked + "\n" + (run[:40] + "\n") * 3000, "asked"),
    ):
        path.write_text(text)
        note = notes.Note(key)
        assert note.take(lambda: 1.0) is (said == "asked"), text[:80]
        assert (note.says.state if note.says else None) == said, text[:80]
        assert note.fresh is (said is None) and note.path == path
        note.close()
    # Something is there and no line of it is a note's: where the request went
    # is not known. That is not a note that says nothing, and it is not taken.
    # Only a file of no bytes is a note in which nothing was written.
    later = json.dumps({**json.loads(run), "said": "moved", "version": 2})
    for text, why in (
        ("\n", "no line of a note"),
        ("\n\n", "no line of a note"),
        (f"asked {served.router}\n", "no line of a note"),
        (asked[:-1], "no line of a note"),
        ('{"said":"asked"', "no line of a note"),
        ("x" * (notes.LIMIT + 1), "larger than a note gets"),
        (asked + "\n" + "x" * notes.LIMIT, "larger than a note gets"),
        # The reviewer's case: a whole line that a later version wrote. It is
        # not a line that was cut short, and what it says is not passed over,
        # wherever it lies.
        (asked.replace("asked", "sent") + "\n", "does not know"),
        (asked + "\n" + later + "\n", "does not know"),
        (later + "\n" + asked + "\n", "does not know"),
        (asked + "\n7\n", "does not know"),
        (asked + "\n" + json.dumps({"said": "asked", "to": to}) + "\n", "does not know"),
        # The reviewer's case: such a line that lacks only its end. It is a
        # whole document already, and the next line added would end it.
        (asked + "\n" + later, "does not know"),
        (asked + "\n7", "does not know"),
        (later, "does not know"),
        # The reviewer's case: a line the reader gives up on, nested too deep
        # or with a number too long for it. That says nothing of bytes that
        # are missing, so it is not passed over as a line that was cut short.
        (asked + "\n" + "[" * 100_000 + "]" * 100_000 + "\n", "cannot read"),
        (asked + "\n" + "[" * 100_000, "cannot read"),
        (asked + "\n" + '{"said":"later","n":' + "1" * 5000 + "}", "cannot read"),
    ):
        path.write_text(text)
        note = notes.Note(key)
        with pytest.raises(notes.Unreadable, match=why):
            note.take(lambda: 1.0)
        assert not note.taken and path.read_text() == text
        # Read by a run that could not take it, it is a request on its way.
        note.peek()
        assert note.earlier and note.says is None
    good = json.loads(asked)
    for wrong in (
        {**good, "more": 1},
        {name: value for name, value in good.items() if name != "run"},
        {**good, "to": "relative/place"},
        {**good, "to": 5},
        {**good, "router": "the-router"},
        {**good, "run": "run_" + "1" * 32},
        {**good, "said": "run"},
        {**good, "said": "run", "run": "one"},
        {**good, "said": "done"},
        {name: value for name, value in good.items() if name != "of"},
        {**good, "of": "sha256:1"},
        {**good, "of": None},
        [],
    ):
        assert notes.Said.read(wrong) is None, wrong
    assert not whole(b"\xff{")
    read = notes.Said.read(good)
    assert read is not None and notes.Said.read(json.loads(read.line())) == read


def test_a_line_that_lacks_only_its_end_stops_the_command_before_it_sends(
    served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: a line of a later version, whole but for its end of line.

    Passed over, it would be ended by the receipt this command adds, and the
    command would have answered once and be refused its own note ever after.
    """
    key = "by-hand-0002"
    here = served.installation.directory
    words = ["task", "submit", "--dir", str(here), "--key", key]
    words += ["--cwd", str(served.installation.repository), "--", "autoroute", "OPS-1240"]
    kept = notes.directory(make=True)
    path = kept / hashlib.sha256(key.encode()).hexdigest()[:32]
    asked = notes.Said("asked", here, of(served), served.router).line()
    later = json.dumps(
        {"said": "moved", "to": str(here), "of": of(served), "router": None, "run": None, "v": 2}
    ).encode()
    router = Flaky(served, fail=0)
    with Listener(served.socket, router, timeout=5, router=served.router):
        path.write_bytes(asked + later)
        for _ in range(2):
            assert cli.main(words) == 1
            said = capsys.readouterr()
            assert said.out == "" and "nothing was sent" in said.err
            assert "a line this version of the router does not know" in said.err
            assert router.asked == 0 and path.read_bytes() == asked + later
        # The same line cut anywhere before its end is a line that was cut
        # short: where the request went is still known, and it is asked for there.
        path.write_bytes(asked + later[:-1])
        assert cli.main(words) == 0
        made = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert made.created and router.asked == 1
        receipt = notes.Said("run", here, of(served), served.router, made.run_id).line()
        assert path.read_bytes() == asked + later[:-1] + b"\n" + receipt
        # And the note it left is one the next command reads.
        assert cli.main(words) == 0
        again = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert (again.run_id, again.created) == (made.run_id, False)
        # A receipt that lacks only its end is the receipt: confirmed, with nothing added.
        path.write_bytes(asked + receipt[:-1])
        assert cli.main(words) == 0
        again = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert (again.run_id, again.created) == (made.run_id, False)
        assert path.read_bytes() == asked + receipt[:-1]
    assert list(served.ledgers._state.runs) == [made.run_id]


def test_a_note_names_one_destination_and_keeps_what_an_earlier_run_wrote(
    served: Served,
) -> None:
    """What holds for a note whoever uses it: the hook, or the command a person runs."""
    here, there = served.installation.directory, Path("/srv/another-installation")
    one, other = "1" * 32, "2" * 32
    run, another = "run_" + "a" * 32, "run_" + "b" * 32
    key = "prompt-" + "a" * 48

    def taken() -> notes.Note:
        note = notes.Note(key)
        note.take(lambda: 1.0)
        return note

    def lines() -> list[str]:
        return notes.Note(key).path.read_text().splitlines()

    # A note that held nothing goes with the run that made it, written in or not.
    note = taken()
    assert note.fresh and not note.path.read_bytes()
    note.drop()
    assert not note.path.exists()
    note = taken()
    note.write(here, one, ONE)
    note.drop()
    assert not note.path.exists()
    note = taken()
    note.write(here, one, ONE)
    note.close()
    # What an earlier run wrote is not a later run's to remove, or to send elsewhere.
    note = taken()
    assert not note.fresh and (note.installation, note.router, note.of) == (here, one, ONE)
    for installation, router in ((there, one), (there, None), (here, other)):
        with pytest.raises(OSError, match="went elsewhere"):
            note.write(installation, router, ONE)
    # Nor is the note another request's, at that place or at any.
    for installation in (here, there):
        with pytest.raises(notes.Other, match="of another request"):
            note.write(installation, one, TWO)
    # The same place again, with the router's name or without, changes nothing.
    note.write(here, None, ONE)
    note.write(here, one, ONE)
    note.drop()
    assert len(lines()) == 1 and notes.Note(key).path.exists()
    # A receipt from another place or another router, or for another request,
    # is not this request's.
    for installation, router, request in ((there, one, ONE), (here, other, ONE), (here, one, TWO)):
        note = taken()
        assert note.settle(installation, another, router, request) is False
    assert len(lines()) == 1
    assert taken().settle(here, "not-a-run", one, ONE) is False
    # Its own receipt is. And then it is that run: no other one, and not "asked" again.
    assert taken().settle(here, run, None, ONE) is True
    note = taken()
    assert (note.run, note.router, note.earlier, note.of) == (run, one, False, ONE)
    note.write(here, one, ONE)
    with pytest.raises(notes.Other):
        note.write(here, one, TWO)
    assert note.run == run and note.settle(here, another, one, ONE) is False
    assert taken().settle(here, run, one, TWO) is False
    note = taken()
    assert note.run == run and note.settle(here, run, one, ONE) is True
    assert len(lines()) == 2
    # Nothing is written through a note that is not held.
    with pytest.raises(OSError):
        note.write(here, one, ONE)
    assert note.settle(here, run, one, ONE) is False


def test_a_hook_that_cannot_load_the_routers_code_still_names_the_key(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whatever stops a run of the hook, the person is not sent back to the keyboard."""
    import agent_router.client

    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute --budget 2.50 OPS-1240 only the staging group")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        first = replayed(stopped(hook.run(here, event, deadline=0.6)[1]))
    with monkeypatch.context() as patched:
        patched.delattr(agent_router.client, "routing")
        patched.setitem(sys.modules, "agent_router.client.routing", None)
        reason = stopped(hook.run(here, event)[1])
    assert reason.startswith(
        "agent-router: not routed by this run of the hook (internal). The hook could not load "
        "the router's code in time."
    )
    assert "started no run" not in reason and "Typing the command again" not in reason
    assert "Do not type the task again" in reason
    # The same command, but for the router's name, which only the note has.
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    assert shlex.split(line)[1:] == [w for w in first if w not in ("--router", served.router)]
    # What that needs is loaded with nothing of the router's heavier code.
    code = (
        "import sys, agent_router.client.again, agent_router.client.hook;"
        "print(sorted({'pydantic', 'yaml', 'mcp'} & set(sys.modules)))"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"


def test_a_prompt_goes_where_its_first_run_sent_it_whichever_installation_is_selected(
    served: Served, tmp_path: Path
) -> None:
    """The reviewer's case: A took the prompt and its receipt was lost, and then B is selected.

    The same account, home, workspace and event. B's router would take the
    task as a new one: it is not asked.
    """
    first_place = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        first = replayed(stopped(hook.run(first_place, event, deadline=0.6)[1]))
    (run_id,) = served.ledgers._state.runs
    other = another_store(served)
    elsewhere = tmp_path / "another-installation"
    elsewhere.mkdir(mode=0o700)
    second_place = [*CLAUDE, "--config-dir", str(elsewhere)]
    with Listener(wire.make_room(elsewhere), other.tasks, router=other.router):
        # A's router is down: not known, and the command is the one for A.
        assert replayed(stopped(hook.run(second_place, event)[1])) == first
        assert other.ledgers._state.runs == {}
        # A's router is up: the run it has. The session is not given it, because
        # the tools of this session ask the installation it selects.
        with Listener(served.socket, served.tasks, timeout=5, router=served.router):
            reason = stopped(hook.run(second_place, event)[1])
        assert reason.startswith(f"agent-router: routed as run {run_id} ")
        assert "It is the run this prompt already started." in reason
        assert f"It went to the router of {served.installation.directory}" in reason
        assert f"The installation selected now is {elsewhere}." in reason
        # From then on it is that run, with B selected and A down.
        reason = stopped(hook.run(second_place, event)[1])
        assert reason.startswith(f"agent-router: this prompt is run {run_id} already.")
        assert shlex.join(["--dir", str(served.installation.directory)]) in reason
        assert other.ledgers._state.runs == {}
        # A prompt typed anew goes where the session selects.
        another = claude(served, "autoroute OPS-1241", prompt_id="another")
        assert "[agent-router]" in told(hook.run(second_place, another)[1])
    assert len(other.ledgers._state.runs) == 1 and len(served.ledgers._state.runs) == 1


def test_a_note_that_a_run_holds_is_not_forgotten_under_it(served: Served) -> None:
    """The reviewer's case: a note becomes thirty days old while a run of the hook holds it."""
    kept = notes.directory(make=True)
    key, run = "prompt-" + "a" * 48, "run_" + "1" * 32
    long_ago = time.time() - notes.KEPT_S - 60

    def collected() -> list[str]:
        """Another prompt's run comes by and forgets what is old."""
        other = notes.Note("prompt-" + "c" * 48)
        other.take(lambda: 1.0)
        other.drop()
        return sorted(path.name for path in kept.iterdir())

    held = notes.Note(key)
    held.take(lambda: 1.0)
    held.write(served.installation.directory, served.router, ONE)
    (path,) = kept.iterdir()
    os.utime(path, (long_ago, long_ago))
    # What lies there and is no note is nobody's to remove.
    (kept / "README").write_text("mine\n")
    (kept / ("b" * 32)).mkdir()
    for other in (kept / "README", kept / ("b" * 32)):
        os.utime(other, (long_ago, long_ago))
    everything = sorted(["README", "b" * 32, path.name])
    assert collected() == everything
    # The run that holds it writes its receipt into the note everybody finds.
    held.settle(served.installation.directory, run, served.router, ONE)
    again = notes.Note(key)
    assert again.take(lambda: 1.0) is False and again.run == run
    # Held, it stays, however old.
    os.utime(path, (long_ago, long_ago))
    assert collected() == everything
    again.close()
    # Let go of and old, it goes.
    assert collected() == ["README", "b" * 32]


def test_the_persons_command_goes_by_the_note_of_its_key_before_it_sends_anything(
    served: Served,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reviewer's cases: the command a hook printed while it could not read its note.

    Router A took the prompt and its receipt was lost. Then B is selected, the
    note cannot be read for a moment, and the hook prints a command that names
    B and no router. Run as it is, it must not start the task at B.
    """
    first_place = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    key = key_for("claude-code", json.loads(event))
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        stopped(hook.run(first_place, event, deadline=0.6)[1])
    (run_id,) = served.ledgers._state.runs
    other = another_store(served)
    elsewhere = tmp_path / "another-installation"
    elsewhere.mkdir(mode=0o700)
    second_place = [*CLAUDE, "--config-dir", str(elsewhere)]
    kept = notes.directory()
    (note,) = kept.iterdir()
    before = note.read_bytes()

    def closed(_: Path) -> None:
        # What the directory of the notes answers while it is not this user's to use.
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES))

    with monkeypatch.context() as patched:
        patched.setattr(notes, "own_directory", closed)
        reason = stopped(hook.run(second_place, event)[1])
    assert "The hook could not look for its note of this prompt (Permission denied)" in reason
    (line,) = [line for line in reason.splitlines() if line.startswith("  agent-router ")]
    words = shlex.split(line)[1:]
    assert words[2:4] == ["--dir", str(elsewhere)] and "--router" not in words
    assert words[words.index("--key") + 1] == key
    with (
        Listener(wire.make_room(elsewhere), other.tasks, router=other.router),
        Listener(served.socket, served.tasks, timeout=5, router=served.router),
    ):
        # While the note still cannot be read, the command sends nothing anywhere.
        with monkeypatch.context() as patched:
            patched.setattr(notes, "own_directory", closed)
            assert cli.main(words) == 1
        said = capsys.readouterr()
        assert said.out == "" and "nothing was sent. The note of this request cannot be read" in (
            said.err
        )
        assert other.ledgers._state.runs == {} and note.read_bytes() == before
        # Once it can be read, the command goes where the note says the request went.
        assert cli.main(words) == 0
        said = capsys.readouterr()
        found = SubmitResponse.parse(json.loads(said.out))
        assert (found.run_id, found.created) == (run_id, False)
        assert f"note: this request went to the router of {served.installation.directory}" in (
            said.err
        )
        assert f"and not at {elsewhere}" in said.err
    assert other.ledgers._state.runs == {} and len(served.ledgers._state.runs) == 1
    # The reviewer's case: what the router refuses there is printed as the one
    # JSON document it is, with nothing of this command's before or after it.
    with Listener(
        served.socket, Flaky(served, fail=0, then=Refused), timeout=5, router=served.router
    ):
        assert cli.main(words) == 1
        said = capsys.readouterr()
        assert said.out == ""
        assert RouterError.parse(json.loads(said.err)).code is ErrorCode.ROUTER_UNAVAILABLE
    # Another router at the place the note names: it is not asked, with the
    # router named on the command line or without, and the note stays as it is.
    after = note.read_bytes()
    with Listener(served.socket, other.tasks, router=other.router):
        assert cli.main(words) == 1
        said = capsys.readouterr()
        assert said.out == "" and "nothing was sent to a router" in said.err
        assert other.router in said.err and served.router in said.err
        assert f"note: an earlier answer for this request named run {run_id}" in said.err
        assert cli.main([*words[:4], "--router", other.router, *words[4:]]) == 2
        assert f"This request went to router {served.router}" in capsys.readouterr().err
    assert other.ledgers._state.runs == {} and note.read_bytes() == after
    # A note nobody can read as one stops the command as it stops the hook.
    note.write_text("asked somewhere\n")
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        assert cli.main(words) == 1
        said = capsys.readouterr()
        assert "the note holds no line of a note" in said.err and str(note) in said.err
        reason = stopped(hook.run(first_place, event)[1])
        assert "The hook's note of this prompt cannot be read as one" in reason
        assert str(note) in reason and "started no run" not in reason
    assert len(served.ledgers._state.runs) == 1 and note.read_text() == "asked somewhere\n"


def test_the_persons_command_waits_for_a_run_of_the_hook_that_holds_the_note(
    served: Served, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: the printed command, run while a hook has the note of that request."""
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    key = key_for("claude-code", json.loads(event))
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        words = replayed(stopped(hook.run(here, event, deadline=0.6)[1]))
    (run_id,) = served.ledgers._state.runs

    def says() -> str | None:
        note = notes.Note(key)
        note.peek()
        return note.run

    asked = Flaky(served, fail=0)
    with Listener(served.socket, asked, timeout=5, router=served.router):
        # Held for longer than the command waits: it says so, and sends nothing.
        held = notes.Note(key)
        held.take(lambda: 1.0)
        monkeypatch.setattr(cli, "_NOTE_WAIT", 0.2)
        assert cli.main(words) == 1
        said = capsys.readouterr()
        assert said.out == "" and "nothing was sent. A run of the hook holds its note" in said.err
        assert asked.asked == 0 and says() is None
        # Let go of while the command waits: it asks, and the receipt is in the note.
        monkeypatch.setattr(cli, "_NOTE_WAIT", 10.0)
        timer = threading.Timer(0.4, held.close)
        timer.start()
        began = time.monotonic()
        assert cli.main(words) == 0
        timer.join()
        assert 0.3 < time.monotonic() - began < 5
        said = capsys.readouterr()
        assert SubmitResponse.parse(json.loads(said.out)).run_id == run_id
        assert said.err == "" and says() == run_id and asked.asked == 1


def test_a_key_that_was_used_is_that_requests_and_no_other(
    served: Served, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: a key a person made up, used again for another task, with B named.

    The first command reached A, and A stopped before it took the task. The
    note says that the request went to A, and A's store knows nothing of the
    key. A second command names B and the key, and is another task: sent
    where the note says, A would start it, which nobody asked for.
    """

    class Lost:
        """A router that greets and is gone before it takes anything."""

        def submit(self, request: TaskRequest) -> SubmitResponse:
            raise refusal(ErrorCode.ROUTER_UNAVAILABLE, "no answer", kind=Unanswered)

    key = ["--key", "by-hand-0001"]
    here = ["task", "submit", "--dir", str(served.installation.directory), *key]
    typed = ["--cwd", str(served.installation.repository), "--", "autoroute"]
    with Listener(served.socket, Lost(), timeout=5, router=served.router):
        assert cli.main([*here, *typed, "fix", "the", "typo"]) == 1
    assert routing.UNKNOWN in capsys.readouterr().err
    assert served.ledgers._state.runs == {}
    (note,) = notes.directory().iterdir()
    before = note.read_bytes()
    other = another_store(served)
    elsewhere = tmp_path / "another-installation"
    elsewhere.mkdir(mode=0o700)
    there = ["task", "submit", "--dir", str(elsewhere), *key]

    def conflict(*words: str) -> RouterError:
        assert cli.main(list(words)) == 1
        said = capsys.readouterr()
        error = RouterError.parse(json.loads(said.err))
        assert said.out == "" and error.code is ErrorCode.IDEMPOTENCY_CONFLICT
        assert "nothing was sent" in error.message
        assert f"went to the router of {served.installation.directory}" in error.message
        return error

    with (
        Listener(wire.make_room(elsewhere), other.tasks, router=other.router),
        Listener(served.socket, served.tasks, timeout=5, router=served.router),
    ):
        # Another task under the key goes nowhere, whichever installation is
        # named, and so does the same task asked from another directory.
        for place in (there, here):
            assert conflict(*place, *typed, "another", "task").run_id is None
        below = served.installation.repository / "docs"
        below.mkdir()
        conflict(*there, "--cwd", str(below), "--", "autoroute", "fix", "the", "typo")
        assert served.ledgers._state.runs == {} and other.ledgers._state.runs == {}
        assert note.read_bytes() == before
        # The same request under the key is asked for where it went, whatever is named.
        assert cli.main([*there, *typed, "fix", "the", "typo"]) == 0
        said = capsys.readouterr()
        made = SubmitResponse.parse(json.loads(said.out))
        assert made.created and "It was asked there, and not at" in said.err
        # And then the key is that run's: another task under it is told the run.
        assert conflict(*there, *typed, "another", "task").run_id == made.run_id
    assert list(served.ledgers._state.runs) == [made.run_id]
    assert other.ledgers._state.runs == {}


def test_the_hook_sends_nothing_under_a_key_that_is_another_requests(
    served: Served, tmp_path: Path
) -> None:
    """The same text under the same prompt id, asked from another directory."""
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        stopped(hook.run(here, event, deadline=0.6)[1])
    (run_id,) = served.ledgers._state.runs
    (note,) = notes.directory().iterdir()
    before = note.read_bytes()
    below = served.installation.repository / "docs"
    below.mkdir()
    moved = claude(served, "autoroute OPS-1240", cwd=str(below))
    assert key_for("claude-code", json.loads(moved)) == key_for("claude-code", json.loads(event))
    asked = Flaky(served, fail=0)
    with Listener(served.socket, asked, timeout=5, router=served.router):
        reason = stopped(hook.run(here, moved)[1])
        assert asked.asked == 0 and note.read_bytes() == before
        assert reason.startswith(
            "agent-router: nothing was sent. The key of this prompt was used before for a "
            "request that differs from this one"
        )
        assert (
            f"That request went to the router of {served.installation.directory} and has no "
            "answer that this machine knows of." in reason
        )
        assert "Typed again, the command is a new request with a key of its own." in reason
        assert "started no run" not in reason and "is safe" not in reason
        # Once the note names the run of the first request, that run is named.
        assert run_id in told(hook.run(here, event)[1])
        reason = stopped(hook.run(here, moved)[1])
    assert f"and is run {run_id}. Follow that run with: " in reason
    assert asked.asked == 1 and len(served.ledgers._state.runs) == 1
    # The reviewer's cases. A prompt that can be no request where it was asked
    # has nothing to hold against the note: the run is named as the earlier
    # use of the key, never as this prompt, and no router is said to have refused.
    outside = tmp_path / "no-project"
    (outside / ".agent-router").mkdir(parents=True)
    (outside / PROJECT_FILE).write_text("project: [infra]\n")
    nowhere = claude(served, "autoroute OPS-1240", cwd=str(outside))
    assert key_for("claude-code", json.loads(nowhere)) == key_for("claude-code", json.loads(event))

    def unmatched(reason: str) -> None:
        assert reason.startswith(
            "agent-router: nothing was sent by this run of the hook. The request of this "
            "prompt could not be made (invalid_configuration): "
        )
        assert (
            "The key of this prompt was used before, for a request that went to the router "
            f"of {served.installation.directory} and is run {run_id}. Follow that run with: "
        ) in reason
        assert "Whether this prompt is that request could not be told" in reason
        assert "router refused" not in reason and "this prompt is run" not in reason
        assert "started no run" not in reason and "is safe" not in reason

    after = note.read_bytes()
    with Listener(served.socket, asked, timeout=5, router=served.router):
        unmatched(stopped(hook.run(here, nowhere)[1]))
    # Another run holds the note of the key. What it says is read, and is held
    # against this prompt's request before any of it is said of this prompt.
    held = notes.Note(key_for("claude-code", json.loads(event)))
    held.take(lambda: 1.0)
    try:
        reason = stopped(hook.run(here, moved, Never(), deadline=0.8)[1])
        assert reason.startswith(
            "agent-router: nothing was sent. The key of this prompt was used before for a "
            "request that differs from this one"
        )
        assert f"and is run {run_id}. Follow that run with: " in reason
        assert "this prompt is run" not in reason
        unmatched(stopped(hook.run(here, nowhere, Never(), deadline=0.8)[1]))
        # The prompt whose request the note is of is that run, held or not.
        reason = stopped(hook.run(here, event, Never(), deadline=0.8)[1])
        assert reason.startswith(f"agent-router: this prompt is run {run_id} already.")
        assert "This run of the hook sent nothing" in reason
    finally:
        held.close()
    assert asked.asked == 1 and note.read_bytes() == after
    assert len(served.ledgers._state.runs) == 1


def test_a_run_that_was_stopped_at_any_point_leaves_where_the_request_went(
    served: Served, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: a note names A, B is selected, and the hook is stopped early.

    A run that sent nothing has no destination to write down. Whatever it is
    stopped at, the note says afterwards what it said before.
    """
    from agent_router.client.deadline import Overdue

    first_place = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    with Listener(served.socket, Late(served.tasks, 1.5), timeout=5, router=served.router):
        first = replayed(stopped(hook.run(first_place, event, deadline=0.6)[1]))
    (run_id,) = served.ledgers._state.runs
    (note,) = notes.directory().iterdir()
    before = note.read_bytes()
    other = another_store(served)
    elsewhere = tmp_path / "another-installation"
    elsewhere.mkdir(mode=0o700)
    second_place = [*CLAUDE, "--config-dir", str(elsewhere)]

    def stop(*_: Any, **__: Any) -> None:
        raise Overdue

    with Listener(wire.make_room(elsewhere), other.tasks, router=other.router):
        for where, what in (
            (routing.Handoff, "_adopt"),
            (routing, "request"),
            (routing.Handoff, "_submit"),
            (routing, "supervisor"),
        ):
            with monkeypatch.context() as patched:
                patched.setattr(where, what, stop)
                reason = stopped(hook.run(second_place, event)[1])
            assert "started no run" not in reason and "Typing the command again" not in reason
            assert note.read_bytes() == before, what
            assert other.ledgers._state.runs == {}, what
            # The reviewer's case: stopped before it took up where the note
            # points, the run still names that place and not the selected
            # one. The command it gives is the one the first run gave.
            assert keyed(reason) == first and str(elsewhere) not in reason, what
            if what in ("_adopt", "request"):
                # No request was held against the note's: nothing of it is this prompt's.
                assert reason.startswith(
                    "agent-router: nothing was sent by this run of the hook. The hook failed "
                    "or ran out of time before it had made the request.\nThe key of this "
                    "prompt was used before, for a request that went to the router of "
                    f"{served.installation.directory} and has no answer that this machine "
                    "knows of.\n"
                ), what
            else:
                assert reason.startswith("agent-router: it is not known whether the router took")
                assert (
                    "This run of the hook failed or ran out of time before it had asked a "
                    "router.\n" in reason
                ), what
        # And the next run, with B still selected, goes where the request went.
        assert replayed(stopped(hook.run(second_place, event)[1])) == first
        assert other.ledgers._state.runs == {} and note.read_bytes() == before
        with Listener(served.socket, served.tasks, timeout=5, router=served.router):
            reason = stopped(hook.run(second_place, event)[1])
        assert reason.startswith(f"agent-router: routed as run {run_id} ")
    assert other.ledgers._state.runs == {} and len(served.ledgers._state.runs) == 1


def test_a_run_stopped_between_two_steps_says_what_one_line_says_and_what_it_did(
    served: Served, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's cases, with a receipt in the note.

    The hook's time is up while it compares, before it took up where the note
    points, and just before it sends. It names the run as its own prompt's
    only when the comparison came to its end, names the installation the
    run is in and never the selected one, and says "asked" only of a request
    it put to a router.
    """
    from agent_router.client.deadline import Overdue

    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    asked = Flaky(served, fail=0)
    with Listener(served.socket, asked, timeout=5, router=served.router):
        routed = told(hook.run(here, event)[1])
    (run_id,) = served.ledgers._state.runs
    assert run_id in routed
    (note,) = notes.directory().iterdir()
    before = note.read_bytes()
    follow = routing.command_line(served.installation.directory, "status", run_id)
    other = another_store(served)
    elsewhere = tmp_path / "another-installation"
    elsewhere.mkdir(mode=0o700)
    there = [*CLAUDE, "--config-dir", str(elsewhere)]
    below = served.installation.repository / "docs"
    below.mkdir()
    moved = claude(served, "autoroute OPS-1240", cwd=str(below))

    def stop(*_: Any, **__: Any) -> None:
        raise Overdue

    def unmatched(reason: str, why: str) -> None:
        assert reason.startswith(f"agent-router: nothing was sent by this run of the hook. {why}\n")
        assert (
            "The key of this prompt was used before, for a request that went to the router "
            f"of {served.installation.directory} and is run {run_id}. Follow that run with: "
            f"{follow}\n"
        ) in reason
        assert "this prompt is run" not in reason and "with the same key" not in reason
        assert "router refused" not in reason and str(elsewhere) not in reason

    with (
        Listener(served.socket, asked, timeout=5, router=served.router),
        Listener(wire.make_room(elsewhere), other.tasks, router=other.router),
    ):
        # The same text from another directory is another request. Stopped
        # while it compares, the hook has a request and no answer to "is it
        # that one": the run is not this prompt's, and nobody was asked.
        with monkeypatch.context() as patched:
            patched.setattr(TaskRequest, "fingerprint", stop)
            reason = stopped(hook.run(here, moved)[1])
        unmatched(
            reason,
            "The hook failed or ran out of time before it had held the request of this "
            "prompt against that one.",
        )
        # Another installation is selected, and the hook is stopped before it
        # took up where the note points: the run is followed where it is.
        for where, what in ((routing.Handoff, "_adopt"), (routing, "request")):
            with monkeypatch.context() as patched:
                patched.setattr(where, what, stop)
                reason = stopped(hook.run(there, event)[1])
            unmatched(reason, "The hook failed or ran out of time before it had made the request.")
        # The request is the note's, and the hook is stopped just before it
        # sends: the run is this prompt's, and this run asked nobody.
        for where, what in ((routing.Handoff, "_submit"), (routing, "supervisor")):
            for place in (here, there):
                with monkeypatch.context() as patched:
                    patched.setattr(where, what, stop)
                    reason = stopped(hook.run(place, event)[1])
                assert reason == (
                    f"agent-router: this prompt is run {run_id} already. An earlier asking "
                    "for it got the router's receipt.\nThis run of the hook failed or ran "
                    "out of time before it had asked a router.\nThis run of the hook sent "
                    "nothing, and the task was not started another way. Follow the run by "
                    f"asking for it, or with: {follow}"
                ), (what, place)
            # Stopped inside the exchange before a router greeted, it sent nothing either.
            for place in (here, there):
                with monkeypatch.context() as patched:
                    patched.setattr(wire.SocketTasks, "_connect", stop)
                    reason = stopped(hook.run(place, event)[1])
                assert (
                    "before it had asked a router.\nThis run of the hook sent nothing, " in reason
                )
        # Stopped between the router's greeting and the first byte to it, it
        # cannot say that it asked, and does not say that it sent nothing.
        noting = routing.Handoff._noting

        def noted_and_stopped(self: routing.Handoff, router: str | None) -> None:
            noting(self, router)
            raise Overdue

        with monkeypatch.context() as patched:
            patched.setattr(routing.Handoff, "_noting", noted_and_stopped)
            reason = stopped(hook.run(here, event)[1])
        assert reason == (
            f"agent-router: this prompt is run {run_id} already. An earlier asking for it got "
            "the router's receipt.\nThis run of the hook got no answer from the router in "
            "time.\nIt was asked for with the same key, or was just about to be, which starts "
            "no second run, and the task was not started another way. Follow the run by "
            f"asking for it, or with: {follow}"
        )
        assert asked.asked == 1 and other.ledgers._state.runs == {}
        assert note.read_bytes() == before
        # Not stopped, the same prompt is answered by the router with its run.
        assert run_id in told(hook.run(here, event)[1])
    assert asked.asked == 2 and len(served.ledgers._state.runs) == 1


def test_a_run_says_that_it_sent_only_from_where_a_request_can_leave(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first run for a prompt, stopped on either side of the router's greeting.

    Before the greeting nothing of the run has left, it says so of itself and
    keeps no note. After it the request was sent or was just about to be.
    Either way the person is given the key and is not sent back to the
    keyboard: what another run for the same prompt does is not this run's to say.
    """
    from agent_router.client.deadline import Overdue

    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    asked = Flaky(served, fail=0)

    def stop(*_: Any, **__: Any) -> None:
        raise Overdue

    noting = routing.Handoff._noting

    def noted_and_stopped(self: routing.Handoff, router: str | None) -> None:
        noting(self, router)
        raise Overdue

    with Listener(served.socket, asked, timeout=5, router=served.router):
        for where, what in (
            (routing, "supervisor"),
            (wire.SocketTasks, "submit"),
            (wire.SocketTasks, "_connect"),
        ):
            with monkeypatch.context() as patched:
                patched.setattr(where, what, stop)
                reason = stopped(hook.run(here, event)[1])
            assert reason.startswith(
                "agent-router: not routed by this run of the hook (internal). The hook failed "
                "or ran out of time before it had asked a router.\nThis run sent nothing to "
                "the router, and the task was not started another way. Whether another run of "
                "the hook for this same prompt sent it, or sends it after this one, is not "
                "known to this one.\nDo not type the task again"
            ), what
            assert "started no run" not in reason and "is safe" not in reason, what
            assert keyed(reason)[2:4] == ["--dir", str(served.installation.directory)], what
            assert list(notes.directory().iterdir()) == [] and asked.asked == 0, what
            stopped_before = reason
        with monkeypatch.context() as patched:
            patched.setattr(routing.Handoff, "_noting", noted_and_stopped)
            reason = stopped(hook.run(here, event)[1])
        assert (
            "It was sent, or was just about to be, and no answer that settles it came back.\n"
            in reason
        )
        command = replayed(reason)
        # The command is the one the run gave when it had sent nothing, with the
        # router that greeted since.
        assert [word for word in command if word != served.router and word != "--router"] == [
            word for word in keyed(stopped_before) if word != "--router"
        ]
        (note,) = notes.directory().iterdir()
        assert asked.asked == 0 and b'"said":"asked"' in note.read_bytes()
        # The next run for the prompt starts from "not known" and asks with the key.
        with monkeypatch.context() as patched:
            patched.setattr(routing, "supervisor", stop)
            reason = stopped(hook.run(here, event)[1])
        assert replayed(reason) == command and asked.asked == 0
        assert "An earlier run of the hook for this same prompt sent it, or was about to" in reason
        assert "This run of the hook failed or ran out of time before it had asked a" in reason
        routed = told(hook.run(here, event)[1])
    (run_id,) = served.ledgers._state.runs
    assert asked.asked == 1 and f"as run {run_id} " in routed


def test_a_run_that_ran_out_of_time_does_not_send_the_person_back_to_the_keyboard(
    served: Served, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: a second delivery of the prompt waits for the note of the first.

    The first is held where it connects until its own time is up. It sent
    nothing. The one that waited has the note the moment the first lets go
    and hands the prompt over. Whatever the first tells the person to do
    must start nothing twice: it gives the key, which finds that run.
    """
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    asked = Flaky(served, fail=0)
    connect = SocketTasks._connect
    held, second = threading.Event(), []
    key = key_for("claude-code", json.loads(event))

    def first_one_hangs(self: SocketTasks, until: float) -> Any:
        if not held.is_set():
            held.set()
            time.sleep(30)
        return connect(self, until)

    def delivered_again() -> None:
        held.wait(10)
        second.append(hook.run(here, event, deadline=10)[1])

    monkeypatch.setattr(SocketTasks, "_connect", first_one_hangs)
    waiting = threading.Thread(target=delivered_again)
    with Listener(served.socket, asked, timeout=5, router=served.router):
        waiting.start()
        began = time.monotonic()
        reason = stopped(hook.run(here, event, deadline=1.0)[1])
        assert time.monotonic() - began < 3 and held.is_set()
        waiting.join(15)
        assert not waiting.is_alive()
        # The one that waited was handed the note and routed the prompt.
        (run_id,) = served.ledgers._state.runs
        assert run_id in told(second[0]) and asked.asked == 1
        # The first sent nothing and says that, of itself and of nothing else.
        assert reason.startswith(
            "agent-router: not routed by this run of the hook (internal). The hook failed or "
            "ran out of time before it had asked a router.\nThis run sent nothing to the router"
        )
        assert "started no run" not in reason and "again is safe" not in reason
        assert "Do not type the task again" in reason
        # What it tells the person to do finds the run and starts nothing.
        words = keyed(reason)
        assert words[words.index("--key") + 1] == key
        capsys.readouterr()
        assert cli.main(words) == 0
        found = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert (found.run_id, found.created) == (run_id, False)
    assert len(served.ledgers._state.runs) == 1 and asked.asked == 2


class NotReadyOnce:
    """A router that is not ready for the first asking, says so slowly, and takes the next."""

    def __init__(self, served: Served) -> None:
        self._served = served
        self.asked = 0
        self.arrived = threading.Event()

    def submit(self, request: TaskRequest) -> SubmitResponse:
        self.asked += 1
        if self.asked == 1:
            self.arrived.set()
            time.sleep(0.5)
            raise refusal(ErrorCode.NOT_READY, "the router is starting")
        return self._served.tasks.submit(request)


def test_a_refusal_that_need_not_last_does_not_send_the_person_back_to_the_keyboard(
    served: Served, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's cases: a second delivery of the prompt waits for the note of the first.

    The first is refused for now. The router did not greet it within the
    transport's own time, which is shorter than the hook's; or the router
    answered that it is not ready. The delivery that waited asks a moment
    later, on the same router, and is given a run. So the first does not say
    that typing the task again is safe: it keeps the code, says what it did
    itself, and gives the key, which finds that run.
    """
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    second: list[str] = []

    def delivered_again(event: str, held: threading.Event) -> threading.Thread:
        def run() -> None:
            held.wait(10)
            second.append(hook.run(here, event, deadline=10)[1])

        waiting = threading.Thread(target=run)
        waiting.start()
        return waiting

    def found_by(words: list[str]) -> SubmitResponse:
        capsys.readouterr()
        assert cli.main(words) == 0
        return SubmitResponse.parse(json.loads(capsys.readouterr().out))

    # No greeting in time for the first connection, and only for that one.
    event = claude(served, "autoroute OPS-1240")
    serve, late = Listener._serve, threading.Event()

    def greets_the_first_late(self: Listener, connection: Any) -> None:
        if not late.is_set():
            late.set()
            time.sleep(2.5)
        serve(self, connection)

    asked = Flaky(served, fail=0)
    with (
        monkeypatch.context() as patched,
        Listener(served.socket, asked, timeout=5, router=served.router),
    ):
        patched.setattr(Listener, "_serve", greets_the_first_late)
        waiting = delivered_again(event, late)
        began = time.monotonic()
        reason = stopped(hook.run(here, event, deadline=1.4)[1])
        # The transport gave up, within the hook's time, and the hook answered itself.
        assert time.monotonic() - began < 1.4
        assert "no router greeted on its socket in time; nothing was sent to a router" in reason
        words = for_now(reason)
        assert words[words.index("--key") + 1] == key_for("claude-code", json.loads(event))
        waiting.join(15)
        assert not waiting.is_alive()
        (run_id,) = served.ledgers._state.runs
        assert run_id in told(second[0]) and asked.asked == 1
        found = found_by(words)
        assert (found.run_id, found.created) == (run_id, False)
    assert len(served.ledgers._state.runs) == 1

    # The router's own answer, with a code to retry.
    event = claude(served, "autoroute OPS-1241", prompt_id="5a1e2f3c-0002")
    starting = NotReadyOnce(served)
    with Listener(served.socket, starting, timeout=5, router=served.router):
        waiting = delivered_again(event, starting.arrived)
        reason = stopped(hook.run(here, event, deadline=5)[1])
        assert "the router is starting" in reason
        words = for_now(reason, "not_ready")
        # A router greeted, and the command asks that one.
        assert words[2:6] == [
            "--dir",
            str(served.installation.directory),
            "--router",
            served.router,
        ]
        waiting.join(15)
        assert not waiting.is_alive()
        (run_id,) = set(served.ledgers._state.runs) - {found.run_id}
        assert run_id in told(second[1]) and starting.asked == 2
        found = found_by(words)
        assert (found.run_id, found.created) == (run_id, False)
    assert len(served.ledgers._state.runs) == 2


def test_a_command_that_names_another_router_than_the_note_still_says_the_run(
    served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: the command of a refused delivery, after another router took the prompt.

    A router greeted the first delivery and answered that it is not ready,
    so the command it was given names that router. The prompt then reached
    another router (a second hook entry for another installation, or the
    same place with another store) and is a run there. The command is not
    sent to a router it does not name. What the note knows of this same
    request is said all the same: the run, and the command that shows it.
    """
    here = [*CLAUDE, "--config-dir", str(served.installation.directory)]
    event = claude(served, "autoroute OPS-1240")
    starting = NotReadyOnce(served)
    with Listener(served.socket, starting, timeout=5, router=served.router):
        words = for_now(stopped(hook.run(here, event, deadline=5)[1]), "not_ready")
    assert words[4:6] == ["--router", served.router] and served.ledgers._state.runs == {}
    other = another_store(served)
    with Listener(served.socket, other.tasks, timeout=5, router=other.router):
        context = told(hook.run(here, event)[1])
        (run_id,) = other.ledgers._state.runs
        assert run_id in context
        capsys.readouterr()
        assert cli.main(words) == 2
        said = capsys.readouterr()
        first, second = said.err.splitlines()
        assert said.out == "" and first == (
            f"agent-router: nothing was sent. This request went to router {other.router} of "
            f"{served.installation.directory} before, and the command names router "
            f"{served.router}."
        )
        receipt, found, follow = second.partition(" Follow it with: ")
        assert found and receipt == (
            f"It is run {run_id} there: that router's receipt for this same request."
        )
        # The command is one a shell reads, whatever the installation's path holds.
        status = shlex.split(follow)
        assert status == [
            "agent-router",
            "task",
            "status",
            "--dir",
            str(served.installation.directory),
            run_id,
        ]
        # It reads, and finds the run where it is.
        assert cli.main(status[1:]) == 0
        assert json.loads(capsys.readouterr().out)["run_id"] == run_id
        # Without a receipt in the note there is no run to name, and none is made up.
        another = claude(served, "autoroute OPS-1241", prompt_id="5a1e2f3c-0002")
        key = key_for("claude-code", json.loads(another))
        asked = routing.request(
            match("autoroute OPS-1241", Convention.of("autoroute")),
            cwd=str(served.installation.repository),
            client="claude-code",
            key=key,
        )
        note = notes.Note(key)
        assert note.take(lambda: 1.0) is False
        note.write(served.installation.directory, other.router, asked.fingerprint())
        note.close()
        again = shlex.split(routing.replay(asked, served.installation.directory, served.router))
        assert cli.main(again[1:]) == 2
        said = capsys.readouterr()
        assert said.out == "" and said.err == (
            f"agent-router: nothing was sent. This request went to router {other.router} of "
            f"{served.installation.directory} before, and the command names router "
            f"{served.router}.\n"
        )
    assert served.ledgers._state.runs == {} and len(other.ledgers._state.runs) == 1


def test_a_receipt_confirmed_again_is_kept_for_thirty_days_from_then(served: Served) -> None:
    """The reviewer's case: the same receipt settled into an old note, and then a collection."""
    kept = notes.directory(make=True)
    key, run = "prompt-" + "a" * 48, "run_" + "1" * 32
    here = served.installation.directory

    def collected() -> list[str]:
        other = notes.Note("prompt-" + "c" * 48)
        other.take(lambda: 1.0)
        other.drop()
        return sorted(path.name for path in kept.iterdir())

    note = notes.Note(key)
    note.take(lambda: 1.0)
    note.write(here, served.router, ONE)
    assert note.settle(here, run, served.router, ONE)
    (path,) = kept.iterdir()
    nearly = time.time() - notes.KEPT_S + 5
    os.utime(path, (nearly, nearly))
    # Taken just inside the thirty days, and held past them.
    held = notes.Note(key)
    held.take(lambda: 1.0)
    past = time.time() - notes.KEPT_S - 60
    os.utime(path, (past, past))
    assert collected() == [path.name]
    # The router says the same run again. That is news of today.
    assert held.settle(here, run, served.router, ONE) is True
    assert path.stat().st_mtime > time.time() - 60
    assert collected() == [path.name] and len(path.read_text().splitlines()) == 2
    # The same for a request that is asked for again and still not answered.
    other = notes.Note("prompt-" + "d" * 48)
    other.take(lambda: 1.0)
    other.write(here, served.router, ONE)
    other.close()
    os.utime(other.path, (past, past))
    again = notes.Note("prompt-" + "d" * 48)
    again.take(lambda: 1.0)
    again.write(here, served.router, ONE)
    again.close()
    assert other.path.stat().st_mtime > time.time() - 60


def test_a_confirmation_that_cannot_be_kept_is_not_reported_as_kept(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: the time of a note cannot be set when its receipt is confirmed."""
    kept = notes.directory(make=True)
    key, run = "prompt-" + "a" * 48, "run_" + "1" * 32
    here = served.installation.directory
    past = time.time() - notes.KEPT_S - 60

    def failing(*_: Any, **__: Any) -> None:
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    def collected() -> list[str]:
        other = notes.Note("prompt-" + "c" * 48)
        other.take(lambda: 1.0)
        other.drop()
        return sorted(path.name for path in kept.iterdir())

    note = notes.Note(key)
    note.take(lambda: 1.0)
    note.write(here, served.router, ONE)
    assert note.settle(here, run, served.router, ONE)
    (path,) = kept.iterdir()
    held = notes.Note(key)
    held.take(lambda: 1.0)
    os.utime(path, (past, past))
    # The time cannot be set: the line is written again, which counts as well.
    with monkeypatch.context() as patched:
        patched.setattr(os, "utime", failing)
        assert held.settle(here, run, served.router, ONE) is True
    assert path.stat().st_mtime > time.time() - 60
    assert collected() == [path.name] and len(path.read_text().splitlines()) == 3
    # Neither can be done: that is said, and not "confirmed".
    held = notes.Note(key)
    held.take(lambda: 1.0)
    os.utime(path, (past, past))
    before = path.read_bytes()
    with monkeypatch.context() as patched:
        patched.setattr(os, "utime", failing)
        patched.setattr(os, "write", failing)
        with pytest.raises(OSError):
            held.settle(here, run, served.router, ONE)
    assert path.read_bytes() == before and path.stat().st_mtime < time.time() - notes.KEPT_S
    # A request is not sent on such a confirmation either.
    held = notes.Note(key)
    held.take(lambda: 1.0)
    with monkeypatch.context() as patched:
        patched.setattr(os, "utime", failing)
        patched.setattr(os, "write", failing)
        with pytest.raises(OSError):
            held.write(here, served.router, ONE)
    held.close()


def test_a_note_is_never_made_longer_than_a_note_is_read(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: a receipt appended to a note that is nearly as long as one gets."""
    kept = notes.directory(make=True)
    key, run = "prompt-" + "a" * 48, "run_" + "1" * 32
    here = served.installation.directory
    note = notes.Note(key)
    note.take(lambda: 1.0)
    note.write(here, served.router, ONE)
    note.close()
    (path,) = kept.iterdir()
    asked = path.read_bytes()
    # Lines that were cut short, up to a few bytes below what a note holds.
    piece = b'{"said":"run","to":"' + b"x" * 940 + b"\n"
    with open(path, "ab") as file:
        file.write(piece * ((notes.LIMIT - len(asked) - 40) // len(piece)))
        file.write(b"y" * (notes.LIMIT - 40 - file.tell()) + b"\n")
    before = path.read_bytes()
    assert notes.LIMIT - 40 < len(before) <= notes.LIMIT
    held = notes.Note(key)
    assert held.take(lambda: 1.0) is True and held.router == served.router
    # The receipt does not fit. It is not written, and that is said.
    with pytest.raises(OSError, match="the note is full"):
        held.settle(here, run, served.router, ONE)
    assert path.read_bytes() == before
    # So the note is still one that is read, and says where the request went.
    again = notes.Note(key)
    assert again.take(lambda: 1.0) is True
    assert (again.installation, again.router, again.run) == (here, served.router, None)
    # Asked for again there, it is confirmed without a line.
    again.write(here, served.router, ONE)
    again.close()
    assert path.read_bytes() == before
    # The hook's own run goes by it: the router is asked, and its answer is said.
    event = claude(served, "autoroute OPS-1240")
    key = key_for("claude-code", json.loads(event))
    full = kept / hashlib.sha256(key.encode()).hexdigest()[:32]
    first = notes.Said("asked", here, of(served), served.router).line()
    full.write_bytes(first + b"z" * (notes.LIMIT - len(first) - 10) + b"\n")
    kept_as = full.read_bytes()
    with Listener(served.socket, served.tasks, timeout=5, router=served.router):
        context = told(
            hook.run([*CLAUDE, "--config-dir", str(served.installation.directory)], event)[1]
        )
    (run_id,) = served.ledgers._state.runs
    assert run_id in context and full.read_bytes() == kept_as


def test_the_command_for_a_prompt_whose_request_was_not_made_is_the_same_command(
    served: Served,
) -> None:
    for prompt in (
        "autoroute OPS-1240",
        "autoroute plan OPS-1240 only the staging group",
        "autoroute --budget 2.50 fix the flaky test",
        'autoroute plan --budget 10 OPS-7 it\'s "quoted"\nand goes on',
        "autoroute --budget 0.10 OPS-7",
        "autoroute --budget 100 tidy up",
    ):
        found = match(prompt)
        assert isinstance(found, Activation)
        asked = routing.request(
            found, cwd=str(served.installation.repository), client="codex", key="prompt-0123456789"
        )
        assert routing.typed_as(found) == routing.typed(asked)


def test_a_task_no_command_line_can_carry_is_refused_before_it_is_sent(served: Served) -> None:
    reason = stopped(hook.run(CLAUDE, claude(served, "autoroute fix\x00it"), Never())[1])
    assert "(invalid_request)" in reason and "NUL character" in reason
    assert "This prompt started no run" in reason


def test_the_deadline_is_for_everything_after_the_prompt_was_recognized(
    served: Served, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reviewer's case: time spent before the socket is the hook's time too."""
    event = claude(served, "autoroute OPS-1240")
    lookup = routing.project_of

    def slow_lookup(cwd: str) -> str | None:
        time.sleep(3)
        return lookup(cwd)

    monkeypatch.setattr(routing, "project_of", slow_lookup)
    began = time.monotonic()
    reason = stopped(hook.run(CLAUDE, event, Never(), deadline=0.3)[1])
    assert time.monotonic() - began < 1.0
    # Nothing had been sent by this run, and it says that of itself. It gives
    # the key and does not send the person back to the keyboard: another run
    # for the same prompt may have waited for this one.
    assert "ran out of time before it had asked a router" in reason
    assert "This run sent nothing to the router" in reason and runs(served) == []
    assert "started no run" not in reason and "is safe" not in reason
    monkeypatch.setattr(routing, "project_of", lookup)
    assert "--key" in keyed(reason)

    class Slow:
        def submit(self, request: TaskRequest) -> SubmitResponse:
            answer = served.tasks.submit(request)
            time.sleep(3)
            return answer

    began = time.monotonic()
    replayed(stopped(hook.run(CLAUDE, event, Slow(), deadline=0.3)[1]))
    assert time.monotonic() - began < 1.0 and len(runs(served)) == 1


@pytest.mark.parametrize(
    ("prefixes", "prompt"),
    [
        (("autoroute",), "autoroute OPS-1240"),
        (("autoroute",), "AutoRoute   plan   a migration to RDS\n\nin two steps"),
        (("autoroute",), "autoroute --budget 2.50 OPS-1240 only the staging group"),
        (("autoroute",), 'autoroute --budget 0.000001 it\'s "quoted" and $HOME; rm -rf'),
        (("autoroute",), "autoroute OPS-1 --force OPS-2 plan --budget 3"),
        (("autoroute",), "autoroute plan --budget 12 OPS-1240"),
        (("autoroutuj", "route this"), "Route This plan the migration"),
        (("autoroutuj", "route this"), "autoroutuj --budget 1 OPS-7 plan it"),
    ],
)
def test_the_recovery_command_is_the_same_request(
    served: Served, prefixes: tuple[str, ...], prompt: str
) -> None:
    """Typed as the message gives it, a request is the one the hook sent: same key, same run."""
    found = match(prompt, Convention.of(*prefixes))
    assert isinstance(found, Activation)
    cwd = str(served.installation.repository)
    asked = routing.request(found, cwd=cwd, client="codex", key="prompt-" + "0" * 48)
    words = shlex.split(routing.replay(asked, "/etc/agent router", "ab" * 16))
    assert words[:5] == ["agent-router", "task", "submit", "--dir", "/etc/agent router"]
    assert words[5:9] == ["--router", "ab" * 16, "--client", "codex"]
    assert words[9:14] == ["--key", asked.idempotency_key, "--cwd", cwd, "--"]
    (typed,) = words[14:]
    # A request that no router greeted names none, and the installation by its whole path.
    assert shlex.split(routing.replay(asked, "relative", None))[3:6] == [
        "--dir",
        os.path.abspath("relative"),
        "--client",
    ]
    # A request of the command line names no client: it has none to prefer.
    typed_in = routing.request(found, cwd=cwd, client="cli", key=asked.idempotency_key)
    assert "--client" not in shlex.split(routing.replay(typed_in, "/etc/agent router", None))
    again = match(typed)
    assert isinstance(again, Activation)
    replay = routing.request(again, cwd=cwd, client="cli", key=asked.idempotency_key)
    assert replay.fingerprint() == asked.fingerprint()
    assert (replay.mode, replay.task, replay.budget) == (asked.mode, asked.task, asked.budget)


def test_the_recovery_command_starts_the_run_as_the_client_it_came_from(
    served: Served, capsys: pytest.CaptureFixture[str]
) -> None:
    """The reviewer's case: the printed command is what first reaches a router.

    The run is the client's all the same: its manufacturer's models are the ones
    it prefers (ADR 0021). Asked again, it is the same run.
    """
    here = [*CODEX, "--config-dir", str(served.installation.directory)]
    event = codex(served, "autoroute OPS-1240 only the staging group")
    # Nobody listens: the hook reaches no router, and says how to ask.
    words = keyed(stopped(hook.run(here, event)[1]))
    assert words[words.index("--client") + 1] == "codex"
    assert runs(served) == []
    with Listener(served.socket, served.tasks, router=served.router):
        assert cli.main(words) == 0
        first = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert first.created
        (asked,) = runs(served)
        assert asked.client.name == "codex"
        # Its version is not known here, and is not the router's.
        assert asked.client.version == "unknown"
        assert cli.main(words) == 0
        again = SubmitResponse.parse(json.loads(capsys.readouterr().out))
        assert (again.run_id, again.created) == (first.run_id, False)
        # The hook run again for the same prompt finds that run too.
        assert first.run_id in told(hook.run(here, event)[1])
    assert len(runs(served)) == 1


def test_the_hook_reaches_the_supervisor_of_its_installation(served: Served) -> None:
    here = [*CODEX, "--config-dir", str(served.installation.directory)]
    with Listener(served.socket, served.tasks, router=served.router):
        context = told(hook.run(here, codex(served, "autoroute OPS-1240 staging"))[1])
    (run_id,) = served.ledgers._state.runs
    assert run_id in context and "mode execute, project infra" in context
    # The command for following the run names the installation the hook was given.
    assert routing.command_line(served.installation.directory, "status", run_id) in context


def test_an_ordinary_prompt_loads_nothing_of_the_router(served: Served) -> None:
    """The hook runs for every prompt of every session. Most of them are not for the router."""
    program = (
        "import json, sys\n"
        "from agent_router.client import hook\n"
        "outcome = hook.run(sys.argv[1:], sys.stdin.buffer.read())\n"
        "loaded = sorted(m for m in sys.modules if m.split('.')[0] in "
        "('agent_router', 'pydantic', 'yaml', 'decimal', 'socket', 'hashlib', 'subprocess'))\n"
        "print(json.dumps([outcome, loaded]))\n"
    )

    def loaded(prompt: str) -> tuple[list[Any], list[str]]:
        done = subprocess.run(
            [sys.executable, "-c", program, *CLAUDE],
            input=claude(served, prompt),
            capture_output=True,
            check=True,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        )
        outcome, modules = json.loads(done.stdout)
        return outcome, modules

    outcome, modules = loaded("fix the typo in the README, then autoroute nothing")
    assert outcome == [0, "", ""]
    assert modules == ["agent_router", "agent_router.client", "agent_router.client.hook"]
    # A prompt that only begins like the command loads the matcher and nothing more.
    outcome, modules = loaded("autoroute")
    assert outcome[0] == 0 and "nothing was routed" in outcome[1]
    assert "agent_router.client.activation" in modules
    assert not [name for name in modules if name.startswith(("pydantic", "yaml"))]
    assert "agent_router.contracts" not in modules
