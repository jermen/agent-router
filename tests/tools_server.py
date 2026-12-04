"""An MCP server over stdio whose tools are named on its command line.

For a gateway that starts its servers as local processes: each tool answers
with its own name and the arguments it was called with.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import anyio
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

NAMES = sys.argv[1:]


async def list_tools(context: Any, params: Any) -> types.ListToolsResult:
    return types.ListToolsResult(
        tools=[
            types.Tool(name=name, description=f"tool {name}", input_schema={"type": "object"})
            for name in NAMES
        ]
    )


async def call_tool(context: Any, params: Any) -> types.CallToolResult:
    answer = {"called": params.name, "arguments": dict(params.arguments or {})}
    return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(answer))])


async def run() -> None:
    server = Server("named", version="1", on_list_tools=list_tools, on_call_tool=call_tool)
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    anyio.run(run)
