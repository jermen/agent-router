"""The MCP front end: the task interface as tools, and nothing a model could start a run with."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from conftest import ROOT
from mcp import Client, StdioServerParameters, types
from test_interface import Served, serve

from agent_router import cli
from agent_router.client.hook import CHILD_ENV
from agent_router.contracts.api import (
    CancelResponse,
    ErrorCode,
    RouterError,
    RunState,
    RunStatus,
    SubmitResponse,
)
from agent_router.interface import OPERATIONS, Refused, refusal
from agent_router.interface.server import INSTRUCTIONS, build, instructions, offered, tool
from agent_router.interface.wire import Listener


@pytest.fixture
def served(tmp_path: Path) -> Served:
    return serve(tmp_path / "g")


def session(served: Served, steps: Any, **how: Any) -> Any:
    """Run ``steps`` as a client of a server built for this installation."""

    async def run() -> Any:
        async with Client(build(lambda: served.tasks, **how)) as client:
            return await steps(client)

    return anyio.run(run)


def document(result: types.CallToolResult) -> dict[str, Any]:
    """What a tool answered: one text block of JSON, the same as the structured content."""
    (block,) = result.content
    assert isinstance(block, types.TextContent)
    said = json.loads(block.text)
    assert said == result.structured_content
    assert isinstance(said, dict)
    return said


def test_a_session_gets_tools_to_follow_a_run_and_none_to_start_one(served: Served) -> None:
    async def listed(client: Client) -> tuple[list[types.Tool], str | None]:
        return (await client.list_tools()).tools, client.instructions

    tools, told = session(served, listed)
    assert [t.name for t in tools] == ["task_status", "task_result", "task_cancel"]
    assert told == INSTRUCTIONS and "never do the task another way" in INSTRUCTIONS
    # A prompt without the hook's block: the answer may have been lost after the
    # router took the task. Nothing is claimed, and no other way is offered.
    assert "whether it was handed over is not known" in INSTRUCTIONS
    assert "do not hand it over another way" in INSTRUCTIONS
    assert "task_submit" not in INSTRUCTIONS and "was not handed over" not in INSTRUCTIONS
    hints = {t.name: t.annotations for t in tools}
    assert hints["task_status"] is not None and hints["task_status"].read_only_hint is True
    assert hints["task_cancel"] is not None and hints["task_cancel"].read_only_hint is False
    assert all(h is not None and h.destructive_hint is False for h in hints.values())
    for listed_tool in tools:
        # The contract itself is the input schema, written out and closed.
        schema = listed_tool.input_schema
        assert schema["type"] == "object" and schema["additionalProperties"] is False
        assert "$ref" not in json.dumps(schema) and "$defs" not in schema
        assert "run_id" in schema["required"]
        assert listed_tool.output_schema is None
    # Started for a client without the hook, it has the fourth.
    with_submit, told = session(served, listed, submit=True)
    assert [t.name for t in with_submit] == list(OPERATIONS)
    # That is an installation without the hook, and its instructions say what holds there.
    assert told == instructions(submit=True) != INSTRUCTIONS
    assert "has no activation hook for this client" in told and "task_submit, once" in told
    assert "Where the block did come" in told and "do not call task_submit" in told
    submit = with_submit[0].input_schema
    assert "$ref" not in json.dumps(submit) and submit["additionalProperties"] is False
    assert {"mode", "task", "workspace", "idempotency_key"} <= set(submit["required"])
    # A project may be named, or left to the router (ADR 0024).
    assert "project" in submit["properties"] and "project" not in submit["required"]
    assert submit["properties"]["task"]["additionalProperties"] is False
    # Nothing in a request can say who asks.
    assert not {"principal", "tenant", "caller"} & set(submit["properties"])
    assert [op.name for op in offered()] == ["task_status", "task_result", "task_cancel"]
    assert tool(OPERATIONS["task_result"]).description == OPERATIONS["task_result"].description


def test_a_run_is_followed_and_cancelled_through_the_tools(served: Served) -> None:
    accepted = served.tasks.submit(served.request)

    async def follow(client: Client) -> list[types.CallToolResult]:
        return [
            await client.call_tool("task_status", {"run_id": accepted.run_id}),
            await client.call_tool("task_result", {"run_id": accepted.run_id}),
            await client.call_tool("task_cancel", {"run_id": accepted.run_id, "reason": "typo"}),
            await client.call_tool("task_status", {"run_id": accepted.run_id}),
        ]

    status, early, cancelled, after = session(served, follow)
    assert not status.is_error
    assert RunStatus.parse(document(status)).state is RunState.ACCEPTED
    # Not ready is a blocker with its code, marked as an error, and can be asked again.
    assert early.is_error
    error = RouterError.parse(document(early))
    assert (error.code, error.retryable, error.run_id) == (
        ErrorCode.NOT_READY,
        True,
        accepted.run_id,
    )
    assert CancelResponse.parse(document(cancelled)).effective
    assert RunStatus.parse(document(after)).state is RunState.CANCELLED


def test_what_a_session_cannot_do_is_refused_as_a_blocker(served: Served) -> None:
    accepted = served.tasks.submit(served.request)
    request = served.request.model_dump(mode="json")

    async def tried(client: Client) -> list[types.CallToolResult]:
        return [
            # The tool that is not offered is not there to be called either.
            await client.call_tool("task_submit", request),
            await client.call_tool("recover", {}),
            await client.call_tool("task_status", {"run_id": accepted.run_id, "as": "root"}),
            await client.call_tool("task_status", None),
            await client.call_tool("task_status", {"run_id": "run_" + "0" * 32}),
        ]

    hidden, unknown, extra, empty, foreign = [
        RouterError.parse(document(result)) for result in session(served, tried)
    ]
    assert (hidden.code, hidden.message) == (ErrorCode.INVALID_REQUEST, "no such tool")
    assert (unknown.code, unknown.message) == (ErrorCode.INVALID_REQUEST, "no such tool")
    assert extra.code is ErrorCode.INVALID_REQUEST and "as: extra_forbidden" in extra.message
    assert empty.code is ErrorCode.INVALID_REQUEST
    assert (foreign.code, foreign.message) == (ErrorCode.NOT_FOUND, "no such run")
    assert len(served.ledgers._state.runs) == 1


def test_with_the_submit_tool_a_request_is_the_contract_and_the_caller_is_not_in_it(
    served: Served,
) -> None:
    request = served.request.model_dump(mode="json")

    async def submitted(client: Client) -> list[types.CallToolResult]:
        return [
            await client.call_tool("task_submit", request),
            await client.call_tool("task_submit", request),
            await client.call_tool("task_submit", {**request, "principal": {"id": "root"}}),
        ]

    first, again, forged = session(served, submitted, submit=True)
    accepted = SubmitResponse.parse(document(first))
    assert accepted.created and not SubmitResponse.parse(document(again)).created
    assert RouterError.parse(document(forged)).code is ErrorCode.INVALID_REQUEST
    assert list(served.ledgers._state.runs) == [accepted.run_id]


def test_a_tool_call_cannot_state_a_budget(served: Served) -> None:
    """An amount is a person's consent to spending. A tool call is a model's word."""
    assert "budget" in OPERATIONS["task_submit"].takes.model_json_schema()["properties"]
    assert "budget" not in tool(OPERATIONS["task_submit"]).input_schema["properties"]
    request = served.request.model_dump(mode="json")
    other = {**request, "idempotency_key": "another-key-0001", "budget": {"max_cost_usd": "5"}}

    async def submitted(client: Client) -> list[types.CallToolResult]:
        return [
            await client.call_tool("task_submit", other),
            await client.call_tool("task_submit", {**other, "budget": None}),
        ]

    with_amount, without = session(served, submitted, submit=True)
    refused = RouterError.parse(document(with_amount))
    assert refused.code is ErrorCode.INVALID_REQUEST and "budget is not taken" in refused.message
    assert with_amount.is_error and not refused.retryable
    # The same request without the amount is a run, and it has no budget.
    accepted = SubmitResponse.parse(document(without))
    (run,) = served.ledgers._state.runs.values()
    assert run.request.budget is None and accepted.created


def test_a_child_of_the_router_has_no_tools(served: Served) -> None:
    accepted = served.tasks.submit(served.request)

    async def tried(client: Client) -> tuple[list[types.Tool], types.CallToolResult, str | None]:
        tools = (await client.list_tools()).tools
        result = await client.call_tool("task_cancel", {"run_id": accepted.run_id})
        return tools, result, client.instructions

    tools, result, told = session(served, tried, submit=True, child=True)
    assert tools == [] and result.is_error
    # Nor is it told of a tool it does not have.
    assert told == INSTRUCTIONS
    assert RouterError.parse(document(result)).code is ErrorCode.RECURSION_DENIED
    assert served.tasks.status(accepted.run_id).state is RunState.ACCEPTED


def test_a_front_end_that_cannot_ask_says_so_and_nothing_else(served: Served) -> None:
    def unavailable() -> Any:
        raise refusal(ErrorCode.ROUTER_UNAVAILABLE, "no router is running; nothing was executed")

    def broken() -> Any:
        raise RuntimeError("secret detail of the failure")

    async def asked(client: Client) -> types.CallToolResult:
        return await client.call_tool("task_status", {"run_id": "run_" + "0" * 32})

    async def run(tasks: Any) -> RouterError:
        async with Client(build(tasks)) as client:
            result = await asked(client)
        assert result.is_error
        return RouterError.parse(document(result))

    down = anyio.run(run, unavailable)
    assert (down.code, down.retryable) == (ErrorCode.ROUTER_UNAVAILABLE, True)
    failed = anyio.run(run, broken)
    assert failed.code is ErrorCode.INTERNAL and "secret" not in failed.message
    with pytest.raises(Refused):
        unavailable()


def test_the_installed_command_serves_the_supervisor_of_its_installation(served: Served) -> None:
    """``agent-router mcp serve`` as a client starts it: over stdio, to the socket, and back."""
    accepted = served.tasks.submit(served.request)
    program = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "agent_router.cli",
            "mcp",
            "serve",
            "--dir",
            str(served.installation.directory),
        ],
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )

    async def over_stdio(child: bool) -> tuple[list[str], dict[str, Any]]:
        environment = {**(program.env or {}), **({CHILD_ENV: "1"} if child else {})}
        async with Client(program.model_copy(update={"env": environment})) as client:
            names = [t.name for t in (await client.list_tools()).tools]
            result = await client.call_tool("task_status", {"run_id": accepted.run_id})
            return names, document(result)

    # Nothing listens yet: the tools are there and say so.
    names, said = anyio.run(over_stdio, False)
    assert names == ["task_status", "task_result", "task_cancel"]
    assert RouterError.parse(said).code is ErrorCode.ROUTER_UNAVAILABLE
    with Listener(served.socket, served.tasks, router=served.router):
        names, said = anyio.run(over_stdio, False)
        assert RunStatus.parse(said).run_id == accepted.run_id
        # The same command in a session the router started.
        names, said = anyio.run(over_stdio, True)
        assert names == [] and RouterError.parse(said).code is ErrorCode.RECURSION_DENIED


def test_the_task_commands_are_the_interface_from_a_shell(
    served: Served, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    here = ["--dir", str(served.installation.directory)]
    workspace = ["--cwd", str(served.installation.repository)]

    def ran(*arguments: str) -> tuple[int, Any, str]:
        status = cli.main(list(arguments))
        captured = capsys.readouterr()
        return status, json.loads(captured.out) if captured.out else None, captured.err

    # No supervisor: the blocker, on standard error, and a failing status.
    status, out, err = ran("task", "status", "run_" + "0" * 32, *here)
    assert (status, out) == (1, None)
    assert RouterError.parse(json.loads(err)).code is ErrorCode.ROUTER_UNAVAILABLE
    with Listener(served.socket, served.tasks, router=served.router):
        status, out, err = ran(
            "task", "submit", *here, *workspace, "--", "autoroute", "OPS-1240", "staging", "only"
        )
        assert (status, err) == (0, "")
        accepted = SubmitResponse.parse(out)
        (request,) = [run.request for run in served.ledgers._state.runs.values()]
        assert (request.task.jira_key, request.task.text) == ("OPS-1240", "staging only")
        assert request.client.model_dump() == {
            "name": "cli",
            "version": "0.1.0",
            "bundle_version": None,
        }
        # The same key is the same run; without one every call is its own.
        keyed = ["task", "submit", *here, *workspace, "--key", "by-hand-0001", "--", "autoroute"]
        first = SubmitResponse.parse(ran(*keyed, "fix", "the", "typo")[1])
        again = SubmitResponse.parse(ran(*keyed, "fix", "the", "typo")[1])
        assert first.created and not again.created and first.run_id == again.run_id
        status, out, err = ran(*keyed, "another", "task")
        assert status == 1
        assert RouterError.parse(json.loads(err)).code is ErrorCode.IDEMPOTENCY_CONFLICT
        # What is not the command is not routed, and the usage is the hook's.
        status, out, err = ran("task", "submit", *here, *workspace, "--", "fix", "the", "typo")
        assert (status, out) == (2, None) and "does not begin with the command" in err
        status, out, err = ran("task", "submit", *here, *workspace, "--", "autoroute", "plan")
        assert (status, out) == (2, None) and "the command needs a task" in err
        # A plan is refused for this caller as the router refuses it to anybody.
        status, out, err = ran(
            "task", "submit", *here, *workspace, "--", "autoroute", "plan", "a", "migration"
        )
        assert status == 1
        assert RouterError.parse(json.loads(err)).code is ErrorCode.MODE_NOT_ALLOWED

        status, out, err = ran("task", "status", accepted.run_id, *here)
        assert status == 0 and RunStatus.parse(out).state is RunState.ACCEPTED
        status, out, err = ran("task", "result", accepted.run_id, *here)
        assert status == 1
        assert RouterError.parse(json.loads(err)).code is ErrorCode.NOT_READY
        status, out, err = ran("task", "cancel", accepted.run_id, "--reason", "enough", *here)
        assert status == 0 and CancelResponse.parse(out).state is RunState.CANCELLED
    assert len(served.ledgers._state.runs) == 2
    # The directory of the installation can come from the environment.
    monkeypatch.setenv("AGENT_ROUTER_CONFIG_DIR", str(served.installation.directory))
    assert ran("task", "status", accepted.run_id)[0] == 1
