"""The task interface as an MCP server on standard input and output.

A front end and nothing more. It keeps no state, decides nothing and has no
authority of its own: each tool call is one operation of ``OPERATIONS``, handed
to the supervisor of this installation over its socket (``wire.supervisor``),
where the caller is whoever the system says runs this process. A call returns
at once with a contract or with a ``RouterError``; a run is followed by asking
again, never by one long request (ADR 0004).

Which tools it offers is decided when it is started, and not by anything it is
asked:

* ``task_status``, ``task_result`` and ``task_cancel`` always: what a session
  needs to follow a run that the activation hook started.
* ``task_submit`` only when it is started with it. In the default installation
  a session's model has no tool to start a run with. A prompt that did not
  pass the hook does not become a run through what a model makes of it, and
  that is what "an ordinary prompt reaches no router" rests on (ADR 0011).
  It is not a boundary against the session: one that can run commands has the
  command line, as its user. Where the tool is offered it takes no budget: an
  amount is stated with the command, and a tool call is a model's word.
* None in a child of the router (``CHILD_ENV``). An agent the router started
  does not route. The router's own lineage limits stay the authority; this
  only keeps the tools out of a child's sight.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
from typing import Any

import anyio
from mcp import types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from .. import __version__
from ..client.hook import CHILD_ENV
from ..contracts.api import ErrorCode
from . import OPERATIONS, Operation, Refused, Tasks, call, refusal

NAME = "agent-router"
SUBMIT = "task_submit"

_FOLLOW = (
    "Tools to follow a run of the agent router. A run starts when the user submits a prompt "
    "that begins with the autoroute command; the session is then told its run id in a block "
    "that begins with [agent-router]. Use task_status to follow it, task_result when it has "
    "ended, and task_cancel only when the user asks. A result's answer is the answer to the "
    "prompt; a delivery that was applied left the run's changes in the working tree, "
    "uncommitted, a conflicted one wrote nothing, a failed one may have left changes in the "
    "paths it names, and a patch without one is not in the tree. An error from a tool is a "
    "blocker to report as it is: never do the task another way because the router refused or "
    "could not be reached. "
)
#: Where the hook hands tasks over. A prompt without its block is not proof of
#: anything: a client drops the answer of a hook that was too slow, and the
#: router may have taken the task by then.
_NO_RECEIPT = (
    "A prompt that begins with autoroute and comes without that block came without the "
    "answer of the activation hook: the hook is not set up here, or its answer was lost. In "
    "the second case the router may have the task all the same, so whether it was handed "
    "over is not known. Say that, do not do the task, and do not hand it over another way."
)
#: Where the installation chose task_submit because this client has no hook.
_BY_TOOL = (
    "This installation has no activation hook for this client. A prompt that begins with "
    "autoroute and comes without that block is handed over with task_submit, once, as the "
    "text of the autoroute command says; do not do the task. Where the block did come, the "
    "task is handed over already: do not call task_submit."
)


def instructions(*, submit: bool = False) -> str:
    """What a client is told about the tools of a server started this way."""
    return _FOLLOW + (_BY_TOOL if submit else _NO_RECEIPT)


INSTRUCTIONS = instructions()


def _inlined(schema: Mapping[str, Any]) -> dict[str, Any]:
    """A JSON Schema with its definitions written out where they are used.

    Clients turn a tool's input schema into their own form, and not all of
    them follow references. The contracts do not refer to themselves.
    """
    definitions = schema.get("$defs", {})

    def resolve(node: Any, depth: int = 0) -> Any:
        if depth > 32:
            raise ValueError("a contract refers to itself")
        if isinstance(node, list):
            return [resolve(item, depth) for item in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            name = str(node["$ref"]).removeprefix("#/$defs/")
            merged = {**definitions[name], **{k: v for k, v in node.items() if k != "$ref"}}
            return resolve(merged, depth + 1)
        return {key: resolve(value, depth) for key, value in node.items() if key != "$defs"}

    resolved = resolve(dict(schema))
    assert isinstance(resolved, dict)
    return resolved


#: What a tool call cannot state, by operation. The contract has the field for
#: the hook and the command line, where a person typed it.
WITHHELD = {SUBMIT: ("budget",)}


def tool(operation: Operation) -> types.Tool:
    """An operation as a tool: its name, its contract as the input schema, what it may change."""
    schema = _inlined(operation.takes.model_json_schema(mode="validation"))
    for field in WITHHELD.get(operation.name, ()):
        schema.get("properties", {}).pop(field, None)
    return types.Tool(
        name=operation.name,
        description=operation.description,
        input_schema=schema,
        annotations=types.ToolAnnotations(
            read_only_hint=operation.read_only,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=not operation.read_only,
        ),
    )


def offered(*, submit: bool = False, child: bool = False) -> list[Operation]:
    """The operations a server started this way has tools for."""
    if child:
        return []
    return [op for op in OPERATIONS.values() if submit or op.name != SUBMIT]


def _answer(document: Mapping[str, Any], *, error: bool) -> types.CallToolResult:
    text = json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=text)],
        structured_content=dict(document),
        is_error=error,
    )


def build(tasks: Callable[[], Tasks], *, submit: bool = False, child: bool = False) -> Server[Any]:
    """The server. ``tasks`` gives the router to ask, anew for every call.

    A call that cannot be made is answered like one the router refused: with a
    ``RouterError``, marked as an error. Nothing is raised to the client, so
    there is no second kind of failure for a model to interpret.
    """
    operations = {operation.name: operation for operation in offered(submit=submit, child=child)}

    async def list_tools(
        context: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=[tool(operation) for operation in operations.values()])

    def one(name: str, arguments: Mapping[str, Any] | None) -> types.CallToolResult:
        try:
            if child:
                raise refusal(ErrorCode.RECURSION_DENIED, "an agent of the router does not route")
            if name not in operations:
                raise refusal(ErrorCode.INVALID_REQUEST, "no such tool")
            given = arguments if arguments is not None else {}
            for field in WITHHELD.get(name, ()):
                if given.get(field) is not None:
                    raise refusal(
                        ErrorCode.INVALID_REQUEST,
                        f"{field} is not taken from a tool call: a person states it with the "
                        "command, through the hook or agent-router task submit",
                    )
            done = call(tasks(), name, given)
        except Refused as refused:
            return _answer(refused.error.model_dump(mode="json"), error=True)
        except Exception:
            failed = refusal(
                ErrorCode.INTERNAL,
                "the front end failed. If the request had left, whether the router carried it "
                "out is not known: ask again with the same arguments",
            )
            return _answer(failed.error.model_dump(mode="json"), error=True)
        return _answer(done.model_dump(mode="json"), error=False)

    async def call_tool(
        context: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        # The supervisor is asked over a blocking socket: not on the event loop.
        return await anyio.to_thread.run_sync(one, params.name, params.arguments)

    return Server(
        NAME,
        version=__version__,
        instructions=instructions(submit=submit and not child),
        on_list_tools=list_tools,
        on_call_tool=call_tool,
    )


def serve(tasks: Callable[[], Tasks], *, submit: bool = False) -> None:
    """Serve standard input and output until the client closes them."""
    server = build(tasks, submit=submit, child=bool(os.environ.get(CHILD_ENV)))

    async def run() -> None:
        async with stdio_server() as (read, write):
            await server.run(read, write, server.create_initialization_options())

    anyio.run(run)
