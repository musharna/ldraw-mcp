"""server.bill_of_materials: which model, which library, which refusal.

Mutation sweep of ``ldraw_mcp.server`` (issue #40). mutmut generates no
mutants for a decorated function, so the tool never reached the nightly;
mutmut's own operators applied by hand left 4 of 21 alive. Its refusal tests
matched fragments of the message, so "give exactly one" could gain ``XX`` and
"not a file" could be ``ValueError(None)``, and no test called it on a path
with a library installed, so the path branch could drop the library (the
counts are the same; only the descriptions and colour names go null). Each
result is compared whole through a real MCP client, against the fixture
library in ``tests/data/ldraw``, with each refusal beside a call that works.
"""

import asyncio
from pathlib import Path

from mcp.client import Client

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server

LIBRARY = Path(__file__).parent / "data" / "ldraw"
MODEL = (
    "0 tower\n"
    "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
    "1 4 0 24 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
    "1 1 0 48 0 1 0 0 0 1 0 0 0 1 3004.dat\n"
    "1 1 0 72 0 1 0 0 0 1 0 0 0 1 9999.dat\n"
)


def _call(args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool("bill_of_materials", args)

    return asyncio.run(go())


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _expected(model: str) -> dict:
    def row(part, description, code, name, rgb, qty):
        return {
            "part": part,
            "description": description,
            "in_library": description is not None,
            "color_code": code,
            "color_name": name,
            "color_rgb": rgb,
            "color_known": True,
            "quantity": qty,
        }

    return {
        "model": model,
        "library": str(LIBRARY),
        "rows": [
            row("3001.dat", "Brick  2 x  4", 4, "Red", "#B40000", 2),
            row("3004.dat", "Brick  1 x  2", 1, "Blue", "#1E5AA8", 1),
            row("9999.dat", None, 1, "Blue", "#1E5AA8", 1),
        ],
        "total_parts": 4,
        "unknown_color_codes": [],
        "parts_not_in_library": ["9999.dat"],
    }


def test_a_path_and_inline_text_are_both_read_against_the_library(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: LIBRARY)
    model = tmp_path / "tower.ldr"
    model.write_text(MODEL)

    result = _call({"path": str(model)})
    assert not result.is_error
    assert result.structured_content == _expected("tower.ldr")

    result = _call({"ldr": MODEL})
    assert not result.is_error
    assert result.structured_content == _expected("inline.ldr")


def test_each_refusal_is_its_whole_message_beside_a_call_that_works(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: LIBRARY)
    model = tmp_path / "tower.ldr"
    model.write_text(MODEL)
    assert _call({"path": str(model)}).structured_content == _expected("tower.ldr")

    prefix = "Error executing tool bill_of_materials: "
    for args in ({}, {"path": str(model), "ldr": MODEL}, {"path": "", "ldr": ""}):
        result = _call(args)
        assert result.is_error, args
        assert _text(result) == prefix + "give exactly one of `path` and `ldr`"

    result = _call({"path": str(tmp_path)})
    assert result.is_error
    assert _text(result) == prefix + f"not a file: {tmp_path}"

    result = _call({"path": str(tmp_path / "gone.ldr")})
    assert result.is_error
    assert _text(result) == prefix + f"no such LDraw file: {tmp_path / 'gone.ldr'}"
