"""`bom._colour_fields`, every branch compared whole.

These three keys are spread into every row `bill_of_materials` returns, so a
renamed key is a renamed field in the tool's wire result. The existing tests
read single fields off the rows they cared about, and a renamed key on the
direct-colour and unknown-colour branches survived the nightly run (#40). Each
branch is compared whole here, at the function and in a whole row of the
parts list with the real LDConfig.ldr slice.
"""

from pathlib import Path

from ldraw_mcp import bom

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
_RED = {4: {"name": "Red", "rgb": "#B40000"}}


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def test_each_branch_returns_all_three_keys_by_their_names():
    # a direct colour, with and without a colour table
    direct = {"color_name": None, "color_rgb": "#FF8800", "color_known": True}
    assert bom._colour_fields(0x2FF8800, _RED) == direct
    assert bom._colour_fields(0x2FF8800, None) == direct
    # no colour table: nothing is known either way
    assert bom._colour_fields(4, None) == {
        "color_name": None,
        "color_rgb": None,
        "color_known": None,
    }
    # a table without the code
    assert bom._colour_fields(9999, _RED) == {
        "color_name": None,
        "color_rgb": None,
        "color_known": False,
    }
    # a table with it
    assert bom._colour_fields(4, _RED) == {
        "color_name": "Red",
        "color_rgb": "#B40000",
        "color_known": True,
    }


def test_rows_carry_the_same_three_keys_on_every_branch():
    text = "\n".join(
        [
            _line(4, "3001.dat"),
            _line(9999, "3001.dat"),
            _line("0x2FF8800", "3001.dat"),
        ]
    )
    common = {"part": "3001.dat", "description": "Brick  2 x  4", "in_library": True}
    assert bom.bill_of_materials(text=text, library=FIXTURE_LIBRARY)["rows"] == [
        {
            **common,
            "color_code": 4,
            "color_name": "Red",
            "color_rgb": "#B40000",
            "color_known": True,
            "quantity": 1,
        },
        {
            **common,
            "color_code": 9999,
            "color_name": None,
            "color_rgb": None,
            "color_known": False,
            "quantity": 1,
        },
        {
            **common,
            "color_code": 0x2FF8800,
            "color_name": None,
            "color_rgb": "#FF8800",
            "color_known": True,
            "quantity": 1,
        },
    ]
