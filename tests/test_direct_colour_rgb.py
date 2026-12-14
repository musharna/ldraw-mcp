"""`bom.direct_colour_rgb` at both edges of the direct-colour range.

A direct colour is `0x2RRGGBB` (https://www.ldraw.org/article/218.html,
Colours), so the range is 0x2000000 (black) to 0x2FFFFFF (white) inclusive.
The only direct colour any test used was 0x2FF8800, well inside, so moving
either edge by one, or turning `<=` into `<`, survived the nightly run (#40).
Each edge is tested where it is accepted and one step past it, and the
accepted edges are also read back through `bill_of_materials`, the tool that
reports them.
"""

from ldraw_mcp import bom


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def test_both_edges_of_the_range_are_direct_colours_and_one_past_each_is_not():
    # accepted, at each edge and inside
    assert bom.direct_colour_rgb(0x2000000) == "#000000"
    assert bom.direct_colour_rgb(0x2000001) == "#000001"
    assert bom.direct_colour_rgb(0x2FF8800) == "#FF8800"
    assert bom.direct_colour_rgb(0x2FFFFFE) == "#FFFFFE"
    assert bom.direct_colour_rgb(0x2FFFFFF) == "#FFFFFF"
    # refused, one step past each edge, and an ordinary code
    assert bom.direct_colour_rgb(0x1FFFFFF) is None
    assert bom.direct_colour_rgb(0x3000000) is None
    assert bom.direct_colour_rgb(4) is None


def test_the_edge_colours_reach_the_parts_list_as_direct_and_their_neighbours_do_not():
    text = "\n".join(
        [
            _line("0x2000000", "3001.dat"),
            _line("0x2FFFFFF", "3001.dat"),
            _line("0x3000000", "3001.dat"),
        ]
    )
    rows = bom.bill_of_materials(text=text)["rows"]
    assert [(r["color_code"], r["color_rgb"], r["color_known"]) for r in rows] == [
        (0x2000000, "#000000", True),
        (0x2FFFFFF, "#FFFFFF", True),
        # not a direct colour: without a library its name is simply unknown
        (0x3000000, None, None),
    ]
