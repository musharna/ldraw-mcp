"""server.search_parts: the limit a caller gives, or 50, reaches the search.

Mutation sweep of ``ldraw_mcp.server`` (issue #40). mutmut generates no
mutants for a decorated function, so the tool never reached the nightly;
mutmut's own operators applied by hand left 2 of 7 alive: a default of 51,
and a call that drops ``limit`` (the search's own default of 50 fills in).
``bom.search_parts`` is tested on its own; nothing called the tool with more
than 50 matches or with a limit of its own. A real MCP client searches a
library of 51 parts here, with the default, with ``limit=51`` and with
``limit=2``, each result compared whole, beside a refused limit.
"""

import asyncio

from mcp.client import Client

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server


def _call(args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool("search_parts", args)

    return asyncio.run(go())


def _library(tmp_path):
    parts = tmp_path / "ldraw" / "parts"
    parts.mkdir(parents=True)
    for n in range(51):
        (parts / f"t{n:02d}.dat").write_text(f"0 Tile  1 x {n}\n0 Name: t{n:02d}.dat\n")
    return tmp_path / "ldraw"


def _hits(count):
    return [
        {"part": f"t{n:02d}.dat", "description": f"Tile  1 x {n}"} for n in range(count)
    ]


def test_the_default_limit_is_50_and_a_given_limit_is_used(monkeypatch, tmp_path):
    library = _library(tmp_path)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)

    async def schema():
        async with Client(server.mcp) as client:
            return (await client.list_tools()).tools

    (tool,) = [t for t in asyncio.run(schema()) if t.name == "search_parts"]
    assert tool.input_schema["properties"]["limit"]["default"] == 50

    result = _call({"query": "tile"})
    assert not result.is_error
    assert result.structured_content == {
        "query": "tile",
        "total_matches": 51,
        "truncated": True,
        "parts": _hits(50),
    }

    result = _call({"query": "tile", "limit": 51})
    assert result.structured_content == {
        "query": "tile",
        "total_matches": 51,
        "truncated": False,
        "parts": _hits(51),
    }

    result = _call({"query": "tile", "limit": 2})
    assert result.structured_content == {
        "query": "tile",
        "total_matches": 51,
        "truncated": True,
        "parts": _hits(2),
    }

    result = _call({"query": "tile", "limit": 0})
    assert result.is_error
    assert "".join(b.text for b in result.content) == (
        "Error executing tool search_parts: limit must be between 1 and 200, got 0"
    )
