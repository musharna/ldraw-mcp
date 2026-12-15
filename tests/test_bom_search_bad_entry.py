"""`bom.search_parts`: one entry of the parts folder that cannot be looked at
is not a part, and does not take every other part's search down with it.

`_part_index` asked each entry `DirEntry.is_file()`, which turns a missing
target into False but raises for any other error, so one symlink loop among
the ~24,000 parts made every search fail with `[Errno 40] Too many levels of
symbolic links`. `part_description` asks `Path.is_file()` about the same
library, which reads that loop as "not a file", so the two queries disagreed
about the same entry.
"""

import os

import pytest

from ldraw_mcp import bom

pytestmark = pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")


def _library(tmp_path):
    parts = tmp_path / "parts"
    parts.mkdir()
    (parts / "3001.dat").write_text("0 Brick  2 x  4\n")
    (parts / "3003.dat").write_text("0 Brick  2 x  2\n")
    return tmp_path


def test_a_symlink_loop_in_parts_is_skipped_and_the_real_parts_still_found(tmp_path):
    library = _library(tmp_path)
    os.symlink("loop.dat", library / "parts" / "loop.dat")
    os.symlink("b.dat", library / "parts" / "a.dat")
    os.symlink("a.dat", library / "parts" / "b.dat")
    bom._HEADER_CACHE.clear()

    got = bom.search_parts("brick", library)

    assert got == {
        "query": "brick",
        "total_matches": 2,
        "truncated": False,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3003.dat", "description": "Brick  2 x  2"},
        ],
    }
    # and the other query agrees that the loop names no part
    assert bom.part_description(library, "loop.dat") is None
    assert bom.part_description(library, "3001.dat") == "Brick  2 x  4"


def test_a_dangling_link_was_and_is_skipped(tmp_path):
    """Control: the case DirEntry.is_file() already absorbed."""
    library = _library(tmp_path)
    os.symlink("gone.dat", library / "parts" / "dangling.dat")
    bom._HEADER_CACHE.clear()

    got = bom.search_parts("2 x 2", library)

    assert got["parts"] == [{"part": "3003.dat", "description": "Brick  2 x  2"}]


def test_an_unreadable_parts_folder_is_still_refused(tmp_path):
    """The fix skips a bad ENTRY; a parts folder that is not there at all is
    the library missing and still refuses the search."""
    with pytest.raises(FileNotFoundError):
        bom.search_parts("brick", tmp_path)
