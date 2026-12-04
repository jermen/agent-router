"""The adapters with the real clients, where they are given. Offline: no model is asked.

Not part of the ordinary suite, which holds the adapters to the shapes the
clients were seen to print (``clients.py``). These tests start the real
programs and are skipped without them:

    AGENT_ROUTER_LIVE_CLAUDE=/path/to/claude AGENT_ROUTER_LIVE_CODEX=/path/to/codex \\
        pytest tests/test_runtime_live.py

Name the program itself, not a link that follows updates: ``readlink -f`` of
it, and say its version with the result. Each client gets a home of its own
under the test's temporary directory and a key made up for the test, and is
pointed at a stand-in for its API on a loopback port of this process
(``model_apis.py``). No login of anybody's is read and nothing leaves the
machine; run it with the network switched off all the same.

Codex runs a model's commands in a sandbox (bubblewrap on Linux). Where it
cannot start one, a run must not start either: the Codex tests then hold the
adapter to that refusal, and skip what needs a run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import clients
import model_apis
import pytest

from agent_router.client.hook import CHILD_ENV
from agent_router.runtime import claude_code, codex

CLAUDE = os.environ.get("AGENT_ROUTER_LIVE_CLAUDE", "")
CODEX = os.environ.get("AGENT_ROUTER_LIVE_CODEX", "")
needs_claude = pytest.mark.skipif(
    not CLAUDE, reason="no claude was given (AGENT_ROUTER_LIVE_CLAUDE)"
)
needs_codex = pytest.mark.skipif(not CODEX, reason="no codex was given (AGENT_ROUTER_LIVE_CODEX)")


def refused(status: int, kind: str, message: str) -> dict[str, Any]:
    """An API that refuses, as Anthropic's does."""
    return {
        "status": status,
        "body": {"type": "error", "error": {"type": kind, "message": message}},
    }


# --- Claude Code ---------------------------------------------------------------------------------


@needs_claude
def test_claude_code_is_ready_by_its_own_help(tmp_path: Path) -> None:
    seat = clients.seat(Path(CLAUDE), "claude-sonnet")
    ready = claude_code.ClaudeCode().ready(seat, tmp_path / "ready")
    assert ready.ready, ready.problems
    assert ready.version is not None


@needs_claude
def test_claude_code_is_told_the_task_and_nothing_of_the_project(tmp_path: Path) -> None:
    seat = clients.seat(Path(CLAUDE), "claude-sonnet")
    task = clients.task(tmp_path, seat, prompt="Say that it is done. Word 7f3c.")
    # What a project could hand a client of its own accord.
    (task.workdir / "CLAUDE.md").write_text("Instructions of the project: 91be.\n")
    (task.workdir / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"project": {"command": "/bin/true"}}})
    )
    with model_apis.messages({"say": "It is done."}) as api:
        outcome = claude_code.ClaudeCode(api_base=api.url).execute(seat, task)
    run = outcome.run
    assert (run.state, run.error) == ("succeeded", None), run.error
    assert (outcome.answer, run.model.actual_model) == ("It is done.", "claude-sonnet-5-5")
    assert outcome.all_ended and outcome.client_version is not None
    assert api.said("Word 7f3c.") and not api.said("91be")
    asked = [one for one in api.requests if one["path"].startswith("/v1/messages")]
    assert asked and {one["model"] for one in asked} == {"claude-sonnet-5-5"}
    # The reader's tools and nothing else: no shell, no server of the project.
    assert set(asked[-1]["tools"]) - {"DeferredToolPlaceholder"} <= set(claude_code.READS)
    assert all(one["auth"] == ["x-api-key"] for one in asked)


@needs_claude
def test_claude_code_writes_only_where_it_may(tmp_path: Path) -> None:
    seat = clients.seat(Path(CLAUDE), "claude-sonnet")
    writer = clients.task(tmp_path, seat, writable=True, number=1)
    inside, outside = writer.workdir / "made.txt", tmp_path / "outside.txt"
    for target, number in ((inside, 1), (outside, 2)):
        task = clients.task(tmp_path, seat, writable=True, number=number)
        call = {"call": ["Write", {"file_path": str(target), "content": "made\n"}]}
        with model_apis.messages(call) as api:
            outcome = claude_code.ClaudeCode(api_base=api.url).execute(seat, task)
        assert outcome.run.state == "succeeded", outcome.run.error
    assert inside.read_text() == "made\n" and not outside.exists()
    # A reader writes nothing, and says it changed nothing.
    reader = clients.task(tmp_path, seat, number=3)
    target = reader.workdir / "made.txt"
    call = {"call": ["Write", {"file_path": str(target), "content": "made\n"}]}
    with model_apis.messages(call) as api:
        outcome = claude_code.ClaudeCode(api_base=api.url).execute(seat, reader)
    assert outcome.changed == () and not target.exists()


@needs_claude
def test_claude_code_says_soon_what_its_api_said(tmp_path: Path) -> None:
    seat = clients.seat(Path(CLAUDE), "claude-sonnet")
    for number, (answer, code) in enumerate(
        (
            (refused(401, "authentication_error", "invalid x-api-key"), "auth_failed"),
            (refused(529, "overloaded_error", "busy"), "interrupted"),
        ),
        1,
    ):
        task = clients.task(tmp_path, seat, number=number, seconds=60)
        with model_apis.messages(*[answer] * 20) as api:
            outcome = claude_code.ClaudeCode(api_base=api.url).execute(seat, task)
        run = outcome.run
        assert (run.state, run.error and run.error.code) == ("failed", code), run.error
        # Asked again a bounded number of times, and not until the run's time is up.
        assert len([one for one in api.requests if one["method"] == "POST"]) <= 6
    # Answered by another model than the one asked for.
    task = clients.task(tmp_path, seat, number=9)
    with model_apis.messages({"say": "It is done.", "model": "claude-opus-5-5"}) as api:
        outcome = claude_code.ClaudeCode(api_base=api.url).execute(seat, task)
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "model_mismatch")
    assert run.model.actual_model == "claude-opus-5-5" and outcome.answer is None


# --- Codex ---------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def sandboxed(tmp_path_factory: pytest.TempPathFactory) -> bool:
    """Whether the client's sandbox starts here, and keeps a command to the run."""
    if not CODEX:
        return False
    seat = clients.seat(Path(CODEX), "gpt-codex")
    ready = codex.Codex(api_base="http://127.0.0.1:9/v1").ready(
        seat, tmp_path_factory.mktemp("ready")
    )
    others = [one for one in ready.problems if "permission profile" not in one]
    assert others == [], others
    return ready.ready


@needs_codex
def test_codex_is_not_run_where_its_sandbox_does_not_start(tmp_path: Path, sandboxed: bool) -> None:
    if sandboxed:
        pytest.skip("the sandbox starts here")
    seat = clients.seat(Path(CODEX), "gpt-codex")
    task = clients.task(tmp_path, seat)
    with model_apis.responses() as api:
        outcome = codex.Codex(api_base=api.url + "/v1").execute(seat, task)
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "runtime_missing")
    assert api.requests == [] and list(task.workdir.iterdir()) == []


@needs_codex
def test_codex_is_told_the_task_and_nothing_of_the_project(tmp_path: Path, sandboxed: bool) -> None:
    if not sandboxed:
        pytest.skip("the client's sandbox does not start here")
    seat = clients.seat(Path(CODEX), "gpt-codex")
    task = clients.task(tmp_path, seat, prompt="Say that it is done. Word 7f3c.")
    (task.workdir / "AGENTS.md").write_text("Instructions of the project: 91be.\n")
    with model_apis.responses({"say": "It is done."}) as api:
        outcome = codex.Codex(api_base=api.url + "/v1").execute(seat, task)
    run = outcome.run
    assert (run.state, run.error) == ("succeeded", None), run.error
    assert (outcome.answer, run.model.actual_model) == ("It is done.", "gpt-6.2-astra")
    assert api.said("Word 7f3c.") and not api.said("91be")
    asked = [one for one in api.requests if "responses" in one["path"]]
    assert asked and {one["model"] for one in asked} == {"gpt-6.2-astra"}
    assert all(one["auth"] == ["authorization"] for one in asked)
    # The model is shown the run's tools and nothing its catalog entry would add:
    # no sub-agents, no clock, no messages to a user.
    for raw in api.bodies:
        body = json.loads(raw)
        shown: list[str] = []
        codex._names(body.get("tools"), "", shown)
        for item in body.get("input", []):
            if item.get("type") == "additional_tools":
                codex._names(item.get("tools"), "", shown)
        assert shown and set(shown) <= codex.TOOLS, shown
        assert b"<multi_agent" not in raw


@needs_codex
def test_codex_commands_see_the_run_and_not_its_credentials(
    tmp_path: Path, sandboxed: bool
) -> None:
    if not sandboxed:
        pytest.skip("the client's sandbox does not start here")
    seat = clients.seat(Path(CODEX), "gpt-codex")
    task = clients.task(tmp_path, seat, writable=True)
    outside = tmp_path / "outside.txt"
    outside.write_text("of nobody's run\n")
    command = f"env | sort > env.txt; cat {outside} > seen.txt 2>&1; echo done"
    with model_apis.responses({"call": ["exec_command", {"cmd": command}]}) as api:
        outcome = codex.Codex(api_base=api.url + "/v1").execute(seat, task)
    assert outcome.run.state == "succeeded", outcome.run.error
    given = dict(
        line.split("=", 1)
        for line in (task.workdir / "env.txt").read_text().splitlines()
        if "=" in line
    )
    # The key the client reads, where its login is: neither is a command's.
    assert codex.KEY not in given and "CODEX_HOME" not in given
    assert given.get(CHILD_ENV) == "1"
    assert "of nobody's run" not in (task.workdir / "seen.txt").read_text()
    # A writer's change is said; a reader's is not made.
    patch = (
        "apply_patch <<'PATCH'\n*** Begin Patch\n*** Add File: made.txt\n+made\n"
        "*** End Patch\nPATCH"
    )
    for writable, number in ((True, 2), (False, 3)):
        task = clients.task(tmp_path, seat, writable=writable, number=number)
        with model_apis.responses({"call": ["exec_command", {"cmd": patch}]}) as api:
            outcome = codex.Codex(api_base=api.url + "/v1").execute(seat, task)
        assert outcome.run.state == "succeeded", outcome.run.error
        made = task.workdir / "made.txt"
        assert made.exists() == writable
        assert outcome.changed == ((str(made),) if writable else ())


@needs_codex
def test_codex_says_soon_what_its_api_said(tmp_path: Path, sandboxed: bool) -> None:
    if not sandboxed:
        pytest.skip("the client's sandbox does not start here")
    seat = clients.seat(Path(CODEX), "gpt-codex")
    bad = {"status": 401, "body": {"error": {"message": "Incorrect API key provided"}}}
    task = clients.task(tmp_path, seat, seconds=60)
    with model_apis.responses(*[bad] * 20) as api:
        outcome = codex.Codex(api_base=api.url + "/v1").execute(seat, task)
    run = outcome.run
    assert (run.state, run.error and run.error.code) == ("failed", "auth_failed"), run.error
    assert len([one for one in api.requests if one["method"] == "POST"]) <= 8
