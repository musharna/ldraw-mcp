"""`bom.lookup_colour`, asserted on whole results.

The nightly run (#40) left 30 of its mutants alive: the existing test read
`matches[0]["rgb"]` and `["name"]` but never the result's own keys, the
direct-colour entry's other fields, or the empty-query message. A renamed
key is a broken MCP tool result, so each test here compares the whole dict.
"""

import re
from pathlib import Path

import pytest

from ldraw_mcp import bom

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"

EMPTY = "empty colour query; give a code or part of a name"


def _solid(code, name, rgb, edge="#333333", alpha=None, finish=None):
    return {
        "code": code,
        "name": name,
        "rgb": rgb,
        "edge": edge,
        "alpha": alpha,
        "finish": finish,
    }


def test_a_code_lookup_returns_the_whole_entry_and_echoes_the_raw_query():
    assert bom.lookup_colour("  4  ", FIXTURE_LIBRARY) == {
        "query": "  4  ",
        "by": "code",
        "matches": [_solid(4, "Red", "#B40000")],
    }
    assert bom.lookup_colour("9999", FIXTURE_LIBRARY) == {
        "query": "9999",
        "by": "code",
        "matches": [],
    }


def test_a_direct_colour_lookup_returns_the_whole_synthetic_entry():
    assert bom.lookup_colour("0x2FF8800", FIXTURE_LIBRARY) == {
        "query": "0x2FF8800",
        "by": "code",
        "matches": [
            {
                "code": 0x2FF8800,
                "name": None,
                "rgb": "#FF8800",
                "edge": None,
                "alpha": None,
                "finish": None,
                "direct": True,
            }
        ],
    }
    # Library colours carry no "direct" key at all; only synthetic ones do.
    assert "direct" not in bom.lookup_colour("4", FIXTURE_LIBRARY)["matches"][0]


def test_a_name_lookup_returns_every_match_exact_name_first_then_by_code():
    dark_blue = [
        _solid(272, "Dark_Blue", "#19325A"),
        _solid(23, "Dark_Blue_Violet", "#0E3E9A"),
        _solid(33, "Trans_Dark_Blue", "#0020A0", edge="#000B38", alpha=128),
        _solid(406, "Rubber_Dark_Blue", "#19325A", finish="RUBBER"),
        _solid(
            10366,
            "Opal_Trans_Dark_Blue",
            "#0020A0",
            edge="#000B38",
            alpha=200,
            finish="MATERIAL",
        ),
        _solid(30086, "Modulex_Foil_Dark_Blue", "#0057A6"),
    ]
    assert bom.lookup_colour(" dark blue ", FIXTURE_LIBRARY) == {
        "query": " dark blue ",
        "by": "name",
        "matches": dark_blue,
    }
    assert bom.lookup_colour("no such colour name", FIXTURE_LIBRARY) == {
        "query": "no such colour name",
        "by": "name",
        "matches": [],
    }


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_a_blank_query_is_refused_by_name_and_a_real_one_is_answered(blank):
    with pytest.raises(ValueError, match=f"^{re.escape(EMPTY)}$"):
        bom.lookup_colour(blank, FIXTURE_LIBRARY)
    # The blank check comes before the library check: the caller is told
    # what is wrong with the query even when no library is configured.
    with pytest.raises(ValueError, match=f"^{re.escape(EMPTY)}$"):
        bom.lookup_colour(blank, None)

    assert bom.lookup_colour("4", FIXTURE_LIBRARY)["matches"] == [
        _solid(4, "Red", "#B40000")
    ]
