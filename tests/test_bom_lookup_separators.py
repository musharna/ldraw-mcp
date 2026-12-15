"""`bom.lookup_colour`: a name query made only of separators is refused like
a blank one, instead of matching every colour.

A blank query is refused ("empty colour query"). A name is compared with `_`,
`-` and spaces squashed out, so a query of only those characters squashed to
"" and "" is a substring of every name: `lookup_color("_")` returned the whole
LDConfig.ldr table (about 200 colours) as "matches".
"""

import asyncio
import re
from pathlib import Path

import pytest
from mcp.client import Client

from ldraw_mcp import bom
from ldraw_mcp import render as ldraw_render
from ldraw_mcp.server import mcp

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"


@pytest.mark.parametrize("query", ["_", "-", " - ", "__", "_ -_"])
def test_a_query_of_only_separators_is_refused(query):
    with pytest.raises(ValueError) as caught:
        bom.lookup_colour(query, FIXTURE_LIBRARY)
    assert str(caught.value) == (
        f"colour query {query!r} has nothing but separators; "
        "give a code or part of a name"
    )


@pytest.mark.parametrize(
    ("query", "names"),
    [
        ("dark_blue", ["Dark_Blue"]),
        ("Dark Blue", ["Dark_Blue"]),
        ("dark-blue", ["Dark_Blue"]),
        ("_red_", ["Red"]),
    ],
)
def test_a_name_with_separators_around_letters_still_matches(query, names):
    """Positive control: separators are still ignored around real letters."""
    got = bom.lookup_colour(query, FIXTURE_LIBRARY)
    assert got["by"] == "name"
    assert [c["name"] for c in got["matches"]][: len(names)] == names


def test_a_negative_code_is_still_a_code_lookup_with_no_match():
    """`-` with digits is a code, not a separator-only name."""
    assert bom.lookup_colour("-1", FIXTURE_LIBRARY) == {
        "query": "-1",
        "by": "code",
        "matches": [],
    }


def test_the_refusal_reaches_an_mcp_client_beside_a_query_that_matches(monkeypatch):
    """Real execution at the MCP boundary: the ValueError arrives as the tool's
    error text, and a real name query through the same client still answers."""
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: FIXTURE_LIBRARY)

    async def call(query):
        async with Client(mcp) as client:
            return await client.call_tool("lookup_color", {"query": query})

    refused = asyncio.run(call("_"))
    text = "".join(b.text for b in refused.content if b.type == "text")
    assert refused.is_error
    assert re.fullmatch(r"Error executing tool lookup_color: (.+)", text).group(1) == (
        "colour query '_' has nothing but separators; give a code or part of a name"
    )

    answered = asyncio.run(call("dark_blue"))
    assert not answered.is_error
    assert answered.structured_content["matches"][0]["name"] == "Dark_Blue"
