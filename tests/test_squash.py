"""`bom._squash`, the key `lookup_colour` matches colour names on.

LDConfig.ldr spells names with underscores (`Trans_Dark_Blue`) and a user
types spaces or hyphens, so all three are dropped and case is folded. Every
lookup test used underscores and spaces only, so a hyphen kept, or replaced by
`XXXX`, survived the nightly run (#40), and so did `upper()` for `lower()`,
since both sides of each comparison change together for ASCII. The key is
compared exactly here, and the hyphen is also driven through `lookup_colour`
beside the spelling with spaces, which must find the same colours.
"""

from pathlib import Path

from ldraw_mcp import bom

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"


def test_the_key_is_lower_case_without_underscores_spaces_or_hyphens():
    assert bom._squash("Trans_Dark-Blue Glitter") == "transdarkblueglitter"
    assert bom._squash("--Red__ _-") == "red"
    assert bom._squash("") == ""
    # only those three are dropped
    assert bom._squash("Pearl.Gold/2") == "pearl.gold/2"


def test_a_hyphen_finds_the_same_colours_as_a_space():
    def found(query):
        return [m["code"] for m in bom.lookup_colour(query, FIXTURE_LIBRARY)["matches"]]

    by_space = found("trans dark blue")
    assert by_space[:2] == [33, 10366]  # Trans_Dark_Blue, then Opal_Trans_Dark_Blue
    assert found("trans-dark-blue") == by_space
    assert found("TRANS-DARK_BLUE") == by_space
