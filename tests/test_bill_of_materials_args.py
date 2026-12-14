"""`bom.bill_of_materials`: exactly one of `path` and `text`, by its message.

The MCP tool checks its own `path`/`ldr` pair before it calls this, so no
test reached this function's refusal, and its message becoming `None`, gaining
`XX` or changing case all survived the nightly run (#40). It is the message a
caller of the Python API reads, so it names this function's keywords, `path`
and `text`; it used to name the MCP tool's `ldr`, which this function rejects
with a TypeError. Both wrong shapes are compared whole here, beside each right
shape, which counts the same model.
"""

import pytest

from ldraw_mcp import bom

MODEL = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
REFUSAL = "give exactly one of `path` and `text`"


def _refusal(**kwargs):
    with pytest.raises(ValueError) as caught:
        bom.bill_of_materials(**kwargs)
    return str(caught.value)


def test_neither_or_both_sources_are_refused_and_either_one_alone_is_counted(
    tmp_path,
):
    path = tmp_path / "m.ldr"
    path.write_text(MODEL, encoding="utf-8")

    assert _refusal() == REFUSAL
    assert _refusal(path=path, text=MODEL) == REFUSAL
    # an empty string is still given: it is not `None`
    assert _refusal(path=path, text="") == REFUSAL
    # `ldr` is the MCP tool's keyword, not this function's, so the refusal must
    # not name it
    with pytest.raises(TypeError, match="unexpected keyword argument 'ldr'"):
        bom.bill_of_materials(ldr=MODEL)

    expected_rows = [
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
    ]
    by_path = bom.bill_of_materials(path=path)
    by_text = bom.bill_of_materials(text=MODEL)
    assert (by_path["model"], by_path["rows"]) == ("m.ldr", expected_rows)
    assert (by_text["model"], by_text["rows"]) == ("inline.ldr", expected_rows)
    # empty text is a model with nothing in it, not a refusal
    assert bom.bill_of_materials(text="") == {
        "model": "inline.ldr",
        "library": None,
        "rows": [],
        "total_parts": 0,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }
