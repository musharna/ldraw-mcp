"""`bom` reads a model, and LDConfig.ldr, line by line the way a file opened in
text mode is read: a line ends at `\\n`, `\\r\\n` or a lone `\\r`, and nowhere else.

`str.splitlines()` also ends a line at U+2028, U+2029, U+0085, form feed,
vertical tab and `\\x1c`-`\\x1e`. The importer in Blender reads the model as a
text file, where those are ordinary characters inside a line, so a comment that
held one of them could carry a type-1 line the parts list counted and the
render never drew, and every line number after it in a refusal was off by one.
"""

import pytest

from ldraw_mcp import bom

PLACE = "0 0 0 1 0 0 0 1 0 0 0 1"

# Each is a line break to `str.splitlines()` and an ordinary character to a
# file opened in text mode (universal newlines).
NOT_LINE_BREAKS = [" ", " ", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]


@pytest.mark.parametrize("char", NOT_LINE_BREAKS, ids=lambda c: f"U+{ord(c):04X}")
def test_a_part_line_inside_a_comment_is_not_counted(char):
    hidden = f"0 Author: someone{char}1 4 {PLACE} 3002.dat"
    text = f"{hidden}\n1 4 {PLACE} 3001.dat\n"

    got = bom.bill_of_materials(text=text)

    assert [(r["part"], r["color_code"], r["quantity"]) for r in got["rows"]] == [
        ("3001.dat", 4, 1)
    ]
    assert got["total_parts"] == 1


@pytest.mark.parametrize("ending", ["\n", "\r\n", "\r"], ids=["LF", "CRLF", "CR"])
def test_each_real_line_ending_still_ends_a_line(ending):
    """Positive control: the three endings a text-mode read honours."""
    text = ending.join(
        [
            "0 FILE main.ldr",
            f"1 4 {PLACE} 3001.dat",
            f"1 1 {PLACE} sub.ldr",
            "0 FILE sub.ldr",
            f"1 16 {PLACE} 3002.dat",
            "",
        ]
    )

    got = bom.bill_of_materials(text=text)

    assert [(r["part"], r["color_code"], r["quantity"]) for r in got["rows"]] == [
        ("3001.dat", 4, 1),
        ("3002.dat", 1, 1),
    ]


def test_a_refusal_names_the_line_a_text_editor_shows():
    """A form feed in a comment on line 1 no longer pushes the broken line on
    line 2 to "line 3"."""
    text = f"0 page one\x0cpage two\n1 16 {' '.join(['0'] * 12)}\n"

    with pytest.raises(bom.LDrawModelError) as caught:
        bom.bill_of_materials(text=text)

    assert str(caught.value) == "inline.ldr:2: type-1 line has 14 fields, needs 15"


def test_ldconfig_reads_a_colour_hidden_in_a_comment_as_part_of_the_comment():
    text = (
        "0 // retired 0 !COLOUR Ghost CODE 999 VALUE #FFFFFF EDGE #000000\n"
        "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\r\n"
        "0 !COLOUR Blue CODE 1 VALUE #0055BF EDGE #333333\r"
        "0 !COLOUR Green CODE 2 VALUE #237841 EDGE #333333"
    )

    colours = bom.parse_ldconfig(text)

    assert sorted(colours) == [1, 2, 4]
    assert colours[4]["name"] == "Red"
    assert colours[2]["edge"] == "#333333"
