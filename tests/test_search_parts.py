"""`bom.search_parts`, asserted on whole results.

The nightly run (#40) left 10 of its 41 mutants alive. The tests in
test_bom.py pick single fields out of the result (`["parts"]`,
`["total_matches"]`), so none of them saw the `query` key renamed, `truncated`
set when exactly `limit` parts match, a limit of 1 or 200 refused, a default
limit of 51, or the blank-query refusal's message changed. Each test here
compares the whole result dict, and each refusal by its exact message, beside
a call that succeeds.

The real library slice in tests/data/ldraw pads numbers in its headers
(`0 Brick  2 x  4`) and ends lines with CRLF, as the full library does.
"""

from pathlib import Path

import pytest

from ldraw_mcp import bom

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"

EMPTY = "empty part query; give one or more words from a description"

# The slice's three parts, in the order a search lists them: by file name.
BRICK_2X4 = {"part": "3001.dat", "description": "Brick  2 x  4"}
BRICK_2X3 = {"part": "3002.dat", "description": "Brick  2 x  3"}
BRICK_1X2 = {"part": "3004.dat", "description": "Brick  1 x  2"}
BRICKS = [BRICK_2X4, BRICK_2X3, BRICK_1X2]


def _refusal(*args, **kwargs):
    """The message of the ValueError that search_parts(*args, **kwargs) raises."""
    with pytest.raises(ValueError) as caught:
        bom.search_parts(*args, **kwargs)
    return str(caught.value)


def test_a_search_returns_four_keys_and_the_query_as_it_was_sent():
    # Case and runs of spaces do not matter to the match, and the query comes
    # back as sent, not normalised.
    assert bom.search_parts("  BRICK 2   x 4 ", FIXTURE_LIBRARY) == {
        "query": "  BRICK 2   x 4 ",
        "total_matches": 1,
        "truncated": False,
        "parts": [BRICK_2X4],
    }
    # A file-name match and no match at all carry the same four keys.
    assert bom.search_parts("3004", FIXTURE_LIBRARY) == {
        "query": "3004",
        "total_matches": 1,
        "truncated": False,
        "parts": [BRICK_1X2],
    }
    assert bom.search_parts("windscreen", FIXTURE_LIBRARY) == {
        "query": "windscreen",
        "total_matches": 0,
        "truncated": False,
        "parts": [],
    }


def test_truncated_means_a_match_was_left_out_not_that_the_limit_was_reached():
    assert bom.search_parts("brick", FIXTURE_LIBRARY, limit=3) == {
        "query": "brick",
        "total_matches": 3,
        "truncated": False,
        "parts": BRICKS,
    }
    assert bom.search_parts("brick", FIXTURE_LIBRARY, limit=2) == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": BRICKS[:2],
    }


def test_the_limit_takes_1_to_200_inclusive_and_refuses_one_past_either_end():
    assert bom.search_parts("brick", FIXTURE_LIBRARY, limit=1) == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": [BRICK_2X4],
    }
    assert bom.search_parts("brick", FIXTURE_LIBRARY, limit=200) == {
        "query": "brick",
        "total_matches": 3,
        "truncated": False,
        "parts": BRICKS,
    }
    assert (
        _refusal("brick", FIXTURE_LIBRARY, limit=0)
        == "limit must be between 1 and 200, got 0"
    )
    assert (
        _refusal("brick", FIXTURE_LIBRARY, limit=201)
        == "limit must be between 1 and 200, got 201"
    )


def test_the_default_limit_is_50(tmp_path):
    parts = tmp_path / "parts"
    parts.mkdir()
    widgets = []
    for i in range(51):
        (parts / f"9{i:03d}.dat").write_text(f"0 Widget {i}\n")
        widgets.append({"part": f"9{i:03d}.dat", "description": f"Widget {i}"})
    (parts / "8000.dat").write_text("0 Gadget\n")  # indexed, but no match

    # 51 matches and no limit given: the first 50 by file name, marked cut.
    assert bom.search_parts("widget", tmp_path) == {
        "query": "widget",
        "total_matches": 51,
        "truncated": True,
        "parts": widgets[:50],
    }
    # Control: the 51st comes back when the caller asks for it, so the cut
    # above is the default's doing, not the library's.
    assert bom.search_parts("widget", tmp_path, limit=51) == {
        "query": "widget",
        "total_matches": 51,
        "truncated": False,
        "parts": widgets,
    }


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_a_blank_query_is_refused_by_name_and_a_real_one_is_answered(blank):
    assert _refusal(blank, FIXTURE_LIBRARY) == EMPTY
    # The query is checked before the library, as in lookup_colour: the caller
    # is told what is wrong with the query even when no library is set up.
    assert _refusal(blank, None) == EMPTY

    assert bom.search_parts("brick 1 x 2", FIXTURE_LIBRARY) == {
        "query": "brick 1 x 2",
        "total_matches": 1,
        "truncated": False,
        "parts": [BRICK_1X2],
    }
