"""`bom._read_model`, called directly, on real files in tmp_path.

Five of its seven mutants survived the nightly run (#40). Every model file the
other tests read is small, ASCII and saved without a byte order mark, and no
test read the text of either refusal. So none of them saw a model of exactly
the limit refused, a BOM kept as the first character of the first line, or a
refusal whose message had become `None`. Both messages are what an MCP client
reads: the server re-raises `LDrawModelError` as a `ToolError` carrying its
text, and the last test here checks that through a real client.

The limit is the real one, 32 MiB (SECURITY.md: "a model over 32 MiB ... is
refused"). The files at and past it are sparse where the filesystem allows,
so they take next to no disk, and reading one back takes tens of
milliseconds. The text read from one is checked
by its length, its head and its count of NULs rather than by `==`, which would
leave pytest diffing two 32 MiB strings if it ever failed.
"""

import asyncio
import codecs
import re

import pytest
from mcp.client import Client

from ldraw_mcp import bom
from ldraw_mcp import render as ldraw_render
from ldraw_mcp.server import mcp

LIMIT = 32 * 1024 * 1024  # 33554432, the documented limit

# `ç` is the one byte 0xE7 in Latin-1; in UTF-8 that byte opens a three-byte
# sequence, and the `a` after it is not a continuation byte.
LATIN1_TEXT = "0 Façade\n"
NOT_UTF8 = (
    "is not UTF-8 text: 'utf-8' codec can't decode byte 0xe7 in position 4: "
    "invalid continuation byte"
)


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _sized(path, head, size):
    """`head`, then NUL bytes up to `size` bytes in all, as a sparse file."""
    with path.open("wb") as fh:
        fh.write(head)
        fh.truncate(size)


def test_a_model_of_exactly_32_mib_is_read_whole_and_one_byte_more_is_refused(
    tmp_path,
):
    assert bom.MAX_MODEL_BYTES == LIMIT
    head = _line(4, "3001.dat") + "\n"

    at_limit = tmp_path / "at-limit.ldr"
    _sized(at_limit, head.encode(), LIMIT)
    text = bom._read_model(at_limit)
    assert (len(text), text[: len(head)], text.count("\0")) == (
        LIMIT,
        head,
        LIMIT - len(head),
    )

    over = tmp_path / "over.ldr"
    _sized(over, head.encode(), LIMIT + 1)
    with pytest.raises(bom.LDrawModelError) as caught:
        bom._read_model(over)
    assert str(caught.value) == (
        f"{over} is 33554433 bytes; the limit for a model is 33554432"
    )


def test_a_byte_order_mark_is_dropped_from_a_model_and_from_its_sibling_file(
    tmp_path,
):
    """Some Windows editors save a UTF-8 file with a byte order mark. Decoded
    as plain UTF-8 it stays on as U+FEFF, the first line's `1` reads as
    `\\ufeff1`, and that line's part drops out of the count with no error."""
    bom_utf8 = codecs.BOM_UTF8
    (tmp_path / "wheel.ldr").write_bytes(
        bom_utf8 + (_line(16, "3002.dat") + "\r\n").encode()
    )
    car = tmp_path / "car.ldr"
    car_lines = [_line(4, "3001.dat"), _line(4, "wheel.ldr"), _line(4, "wheel.ldr")]
    car.write_bytes(bom_utf8 + "\r\n".join([*car_lines, "0 Jörg\r\n"]).encode())

    assert bom._read_model(car) == "\n".join([*car_lines, "0 Jörg\n"])
    row = {
        "description": None,
        "in_library": None,
        "color_code": 4,
        "color_name": None,
        "color_rgb": None,
        "color_known": None,
    }
    assert bom.bill_of_materials(path=car) == {
        "model": "car.ldr",
        "library": None,
        "rows": [
            {"part": "3001.dat", **row, "quantity": 1},  # car.ldr's first line
            {"part": "3002.dat", **row, "quantity": 2},  # wheel.ldr's first line
        ],
        "total_parts": 3,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }


def test_a_model_that_is_not_utf8_is_refused_in_the_decoders_words_and_utf8_is_read(
    tmp_path,
):
    model = tmp_path / "facade.ldr"

    model.write_bytes(LATIN1_TEXT.encode("latin-1"))
    with pytest.raises(bom.LDrawModelError) as caught:
        bom._read_model(model)
    assert str(caught.value) == f"{model} {NOT_UTF8}"
    assert type(caught.value.__cause__) is UnicodeDecodeError

    model.write_bytes(LATIN1_TEXT.encode("utf-8"))
    assert bom._read_model(model) == "0 Façade\n"


async def _acall(args):
    async with Client(mcp) as client:
        return await client.call_tool("bill_of_materials", args)


def _text(result):
    return "".join(b.text for b in result.content if b.type == "text")


def _refusal(result):
    """The message after the `Error executing tool <name>: ` prefix that mcp
    puts on every ToolError."""
    assert result.is_error
    match = re.fullmatch(
        r"Error executing tool bill_of_materials: (.+)", _text(result), re.DOTALL
    )
    assert match, _text(result)
    return match.group(1)


def test_both_refusals_reach_an_mcp_client_word_for_word_beside_a_model_that_counts(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    latin1 = tmp_path / "latin1.ldr"
    latin1.write_bytes(LATIN1_TEXT.encode("latin-1"))
    over = tmp_path / "over.ldr"
    _sized(over, b"", LIMIT + 1)
    fine = tmp_path / "fine.ldr"
    fine.write_bytes(codecs.BOM_UTF8 + (_line(4, "3001.dat") + "\r\n").encode())

    assert _refusal(asyncio.run(_acall({"path": str(latin1)}))) == (
        f"{latin1} {NOT_UTF8}"
    )
    assert _refusal(asyncio.run(_acall({"path": str(over)}))) == (
        f"{over} is 33554433 bytes; the limit for a model is 33554432"
    )

    counted = asyncio.run(_acall({"path": str(fine)}))
    assert not counted.is_error, _text(counted)
    assert counted.structured_content == {
        "model": "fine.ldr",
        "library": None,
        "rows": [
            {
                "part": "3001.dat",
                "description": None,
                "in_library": None,
                "color_code": 4,
                "color_name": None,
                "color_rgb": None,
                "color_known": None,
                "quantity": 1,
            }
        ],
        "total_parts": 1,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }
