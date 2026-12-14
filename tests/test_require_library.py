"""`bom._require_library`: the refusal both library queries give without one.

The existing test matched it with `match="no LDraw library"`, so its text
could gain `XX` at the end or lose the case of `LDRAW_LIBRARY_PATH`, the name
of the variable it tells the user to set, and both survived the nightly run
(#40). It is compared whole here, at the function and from both tools that
call it, beside the same calls with a library, which work.
"""

from pathlib import Path

import pytest

from ldraw_mcp import bom

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
REFUSAL = "no LDraw library found (run `ldraw-mcp-setup` or set LDRAW_LIBRARY_PATH)"


def _refusal(call):
    with pytest.raises(bom.LDrawLibraryError) as caught:
        call()
    return str(caught.value)


def test_no_library_is_refused_by_its_whole_message_and_a_library_is_returned():
    assert _refusal(lambda: bom._require_library(None)) == REFUSAL
    assert bom._require_library(FIXTURE_LIBRARY) is FIXTURE_LIBRARY


def test_both_library_queries_give_that_message_and_answer_with_a_library():
    assert _refusal(lambda: bom.lookup_colour("4", None)) == REFUSAL
    assert _refusal(lambda: bom.search_parts("brick", None)) == REFUSAL

    assert [m["name"] for m in bom.lookup_colour("4", FIXTURE_LIBRARY)["matches"]] == [
        "Red"
    ]
    assert [p["part"] for p in bom.search_parts("brick", FIXTURE_LIBRARY)["parts"]] == [
        "3001.dat",
        "3002.dat",
        "3004.dat",
    ]
