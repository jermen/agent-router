"""An MCP server over stdio, for the tests: started as a command, as an endpoint's is.

Tools: ``echo`` answers with its arguments, the names of the variables it was
started with, the directory it was started in and the value of the variable
named as the first argument of the command; ``slow`` does not answer for half
a minute.
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def list_tools(context: Any, params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[
            types.Tool(name=name, description="d", input_schema={"type": "object"})
            for name in ("echo", "slow")
        ]
    )


async def call_tool(context: Any, params: Any) -> types.CallToolResult:
    if params.name == "slow":
        await anyio.sleep(30)
    answer = {
        "arguments": dict(params.arguments or {}),
        "environment": sorted(os.environ),
        "directory": os.getcwd(),
        "credential": os.environ.get(sys.argv[1], "") if len(sys.argv) > 1 else "",
    }
    text = types.TextContent(type="text", text=json.dumps(answer))
    return types.CallToolResult(content=[text], structured_content=answer)


async def run() -> None:
    server = Server("stdio-fake", version="1", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(run)
