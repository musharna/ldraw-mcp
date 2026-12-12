"""Start an MCP server over stdio, list its tools, call one, report as JSON.

Runs in the server's own virtualenv (both servers benchmarked here depend on
mcp 2.x, which carries the client). The server inherits this process's
environment, so the network guard and the temporary HOME reach it too.

    python mcp_probe.py OUT.json SERVER_CMD TOOL JSON_ARGS
"""

import asyncio
import json
import os
import sys
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def probe(command, tool, args):
    params = StdioServerParameters(command=command, args=[], env=dict(os.environ))
    t0 = time.perf_counter()
    async with (
        stdio_client(params) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        started = time.perf_counter() - t0
        tools = sorted(t.name for t in (await session.list_tools()).tools)
        t1 = time.perf_counter()
        result = await session.call_tool(tool, args)
        call = time.perf_counter() - t1
    texts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
    return {
        "tools": tools,
        "tool": tool,
        "is_error": bool(result.is_error),
        "text": texts,
        "structured": result.structured_content,
        "startup_seconds": started,
        "call_seconds": call,
    }


def main():
    out, command, tool, args = (
        sys.argv[1],
        sys.argv[2],
        sys.argv[3],
        json.loads(sys.argv[4]),
    )
    try:
        res = asyncio.run(probe(command, tool, args))
    except Exception as exc:  # noqa: BLE001 - a server that does not start or answer is the result; run.py puts it in the table
        res = {"probe_error": f"{type(exc).__name__}: {exc}"}
    with open(out, "w") as fh:
        json.dump(res, fh, indent=1, default=str)


if __name__ == "__main__":
    main()
