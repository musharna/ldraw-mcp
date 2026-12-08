"""`bom.parse_ldconfig`, called directly.

The other colour tests reach the parser through `load_colours`, whose
`_colours_cached` is an `lru_cache`: only the first of them in a process runs
the parser, and mutmut's forked mutant runs inherit a cache that is already
warm. Every one of the parser's 111 mutants survived the nightly run (#40) for
that reason, not because nothing asserted on colours. These tests call the
parser itself, so the cache cannot stand between them and the code, and they
compare whole entries so a renamed key or a dropped field is a failure.
"""

import re
from pathlib import Path

import pytest

from ldraw_mcp import bom

_ROOT = Path(__file__).resolve().parent.parent
REAL_LDCONFIG = _ROOT / "tests" / "data" / "ldraw" / "LDConfig.ldr"


def _entry(code, name, rgb, edge=None, alpha=None, finish=None):
    return {
        "code": code,
        "name": name,
        "rgb": rgb,
        "edge": edge,
        "alpha": alpha,
        "finish": finish,
    }


def test_the_real_ldconfig_text_parses_to_exact_entries():
    text = REAL_LDCONFIG.read_text(encoding="utf-8-sig")
    declared = [ln for ln in text.splitlines() if ln.startswith("0 !COLOUR")]

    colours = bom.parse_ldconfig(text)

    # Header, comment and blank lines precede the first colour and sit between
    # them: all are skipped, none stops the parse, every declaration is kept.
    assert len(declared) > 200
    assert len(colours) == len(declared)
    assert colours[0] == _entry(0, "Black", "#1B2A34", "#808080")
    assert colours[16] == _entry(16, "Main_Colour", "#FFFF80", "#333333")
    assert colours[36] == _entry(36, "Trans_Red", "#C91A09", "#660D05", 128)
    assert colours[61] == _entry(
        61, "Chrome_Blue", "#6C96BF", "#3D638A", finish="CHROME"
    )
    assert colours[65] == _entry(
        65, "Rubber_Yellow", "#FAC80A", "#333333", finish="RUBBER"
    )
    assert colours[80] == _entry(
        80, "Metallic_Silver", "#767676", "#333333", finish="METAL"
    )
    assert colours[83] == _entry(
        83, "Pearl_Black", "#0A1327", "#333333", finish="PEARLESCENT"
    )
    # LUMINANCE and a MATERIAL block with its own VALUE: the colour's own
    # VALUE is the first one, and the finish is the MATERIAL keyword.
    assert colours[367] == _entry(
        367, "Opal_Trans_Bright_Green", "#56E646", "#27AF18", 200, "MATERIAL"
    )


def test_fields_are_found_by_keyword_and_normalised():
    lines = (
        # lower-case hex is upper-cased; the meta keyword is case-blind
        "0 !colour Lower CODE 5 VALUE #abcdef EDGE #0a0b0c",
        # keys out of the usual order; a finish keyword straight after the name
        "0 !COLOUR Shuffled MATTE_METALLIC ALPHA 64 EDGE #111111 VALUE #222222 CODE 6",
        # no EDGE, no ALPHA, no finish
        "0 !COLOUR Bare CODE 7 VALUE #333333",
        # a name that is itself a keyword is the name, not a field or finish
        "0 !COLOUR VALUE CODE 8 VALUE #444444 EDGE #555555",
        "0 !COLOUR CHROME CODE 9 VALUE #666666 EDGE #777777",
        # LUMINANCE is read and does not disturb the fields after it
        "0 !COLOUR Glow CODE 10 VALUE #888888 EDGE #999999 ALPHA 250 LUMINANCE 15",
        # lines that are not colour declarations
        "0 // !COLOUR in a comment",
        "1 !COLOUR Not CODE 11 VALUE #000000",
        "",
        "0",
    )

    assert bom.parse_ldconfig("\n".join(lines)) == {
        5: _entry(5, "Lower", "#ABCDEF", "#0A0B0C"),
        6: _entry(6, "Shuffled", "#222222", "#111111", 64, "MATTE_METALLIC"),
        7: _entry(7, "Bare", "#333333"),
        8: _entry(8, "VALUE", "#444444", "#555555"),
        9: _entry(9, "CHROME", "#666666", "#777777"),
        10: _entry(10, "Glow", "#888888", "#999999", 250),
    }


@pytest.mark.parametrize(
    "finish", ["CHROME", "PEARLESCENT", "RUBBER", "MATTE_METALLIC", "METAL"]
)
def test_each_finish_keyword_is_reported(finish):
    line = f"0 !COLOUR F CODE 3 VALUE #010203 EDGE #040506 {finish}"
    assert bom.parse_ldconfig(line) == {
        3: _entry(3, "F", "#010203", "#040506", finish=finish)
    }
    # the same keyword in lower case is not a finish
    lower = f"0 !COLOUR F CODE 3 VALUE #010203 EDGE #040506 {finish.lower()}"
    assert bom.parse_ldconfig(lower)[3]["finish"] is None


def test_material_finish_is_reported_and_lower_case_is_not():
    line = "0 !COLOUR Cloth CODE 4 VALUE #1E5AA8 EDGE #333333 MATERIAL FABRIC CANVAS"
    assert bom.parse_ldconfig(line) == {
        4: _entry(4, "Cloth", "#1E5AA8", "#333333", finish="MATERIAL")
    }
    lower = "0 !COLOUR Cloth CODE 4 VALUE #1E5AA8 EDGE #333333 material"
    assert bom.parse_ldconfig(lower)[4]["finish"] is None


GOOD = "0 !COLOUR Good CODE 1 VALUE #0055BF EDGE #05131D"


@pytest.mark.parametrize(
    "bad, message",
    [
        ("0 !COLOUR Bad CODE", "LDConfig.ldr:3: CODE has no value"),
        ("0 !COLOUR Bad CODE 2 VALUE", "LDConfig.ldr:3: VALUE has no value"),
        (
            "0 !COLOUR Bad CODE 2 VALUE #000000 EDGE",
            "LDConfig.ldr:3: EDGE has no value",
        ),
        (
            "0 !COLOUR Bad CODE 2 VALUE #000000 ALPHA",
            "LDConfig.ldr:3: ALPHA has no value",
        ),
        (
            "0 !COLOUR Bad CODE 2 VALUE #000000 LUMINANCE",
            "LDConfig.ldr:3: LUMINANCE has no value",
        ),
        (
            "0 !COLOUR Bad VALUE #000000",
            "LDConfig.ldr:3: !COLOUR without CODE and VALUE",
        ),
        ("0 !COLOUR Bad CODE 2", "LDConfig.ldr:3: !COLOUR without CODE and VALUE"),
        ("0 !COLOUR Bad", "LDConfig.ldr:3: !COLOUR without CODE and VALUE"),
    ],
)
def test_a_malformed_declaration_is_refused_with_its_line_number(bad, message):
    # positive control: the same file without the bad line parses
    assert bom.parse_ldconfig(f"0 header\n{GOOD}\n") == {
        1: _entry(1, "Good", "#0055BF", "#05131D")
    }
    with pytest.raises(bom.LDrawLibraryError, match=f"^{re.escape(message)}$"):
        bom.parse_ldconfig(f"0 header\n{GOOD}\n{bad}\n")
