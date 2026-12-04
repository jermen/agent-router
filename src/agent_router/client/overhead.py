"""What the installed client side adds to a session's context, as an estimate.

Three numbers, as ``ClientOverhead`` has them (ADR 0010):

* what is there for every prompt, routed or not: the tools of the MCP entry
  and the server's instructions. The command adds nothing here. It is
  generated so that neither client lists it to its model;
* what the hook adds to an ordinary prompt: nothing. It prints nothing for
  one, and that is a measurement (``tests/test_hook.py``);
* what an explicit activation adds. That depends on how the person asked and
  on how the hook is installed, so it is three numbers and not one:
  ``prefix`` (the bare prefix, ``--routed tell``) is the hook's block about
  the run; ``native_command`` (``/autoroute``, ``$autoroute``) is the
  command's own text, which the client loads because its command was typed,
  and that block; ``stopped`` (``--routed stop``) is nothing, because the
  prompt is kept from the model and the person reads the answer.

The first and the third are estimates, and are called that. They are counted
from the bytes this installation would hand to a client, at three bytes to a
token. Four is the usual figure for English text, and schemas run denser. No
client was asked. A client's own count for a session (Claude Code shows one
under ``/context``) is the measurement, and it also says whether the client
loads tool definitions at once or on demand.
"""

from __future__ import annotations

import json
from typing import Any

from ..contracts.api import SubmitResponse
from ..contracts.task import TaskRequest
from ..interface.server import instructions, offered, tool
from . import install, routing

BYTES_PER_TOKEN = 3


def _tokens(text: str) -> int:
    return -(-len(text.encode("utf-8")) // BYTES_PER_TOKEN)


def installed(*, submit: bool = False) -> str:
    """What an MCP client is handed when it lists the entry's tools."""
    tools = [
        tool(operation).model_dump(mode="json", by_alias=True, exclude_none=True)
        for operation in offered(submit=submit)
    ]
    return json.dumps(
        {"instructions": instructions(submit=submit), "tools": tools}, separators=(",", ":")
    )


def command() -> str:
    """The command's text as a client loads it when a person types the command."""
    text = (install.bundle_source() / ".ai-rulez/commands/autoroute.md").read_text("utf-8")
    return text.split("---\n", 2)[2]


def routed() -> str:
    """The hook's block about a run, for a run like any other."""
    asked = TaskRequest.parse(
        {
            "contract_version": "1",
            "mode": "execute",
            "task": {"jira_key": "OPS-1240", "text": "staging only"},
            "project": "infra",
            "workspace": {"cwd": "/home/alice/src/infra"},
            "idempotency_key": "prompt-" + "0" * 48,
            "client": {"name": "claude-code", "version": "unknown"},
        }
    )
    answer = SubmitResponse.parse(
        {
            "contract_version": "1",
            "run_id": "run_" + "0" * 32,
            "mode": "execute",
            "state": "accepted",
            "created": True,
            "poll_after_s": 10,
        }
    )
    return routing.routed(answer, asked, "/home/alice/.config/agent-router")


def estimate(*, submit: bool = False) -> dict[str, Any]:
    """The three numbers, with how they were got."""
    return {
        "basis": "estimated",
        "method": f"UTF-8 bytes / {BYTES_PER_TOKEN}, rounded up; no client was asked",
        "bundle_version": install.bundle_version(),
        "installed_context_tokens": _tokens(installed(submit=submit)),
        "ordinary_prompt_tokens": 0,
        "routed_prompt_tokens": {
            "prefix": _tokens(routed()),
            "native_command": _tokens(command()) + _tokens(routed()),
            "stopped": 0,
        },
        "parts": {
            "tools_and_instructions_bytes": len(installed(submit=submit).encode("utf-8")),
            "command_bytes": len(command().encode("utf-8")),
            "run_block_bytes": len(routed().encode("utf-8")),
        },
    }
