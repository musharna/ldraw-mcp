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


def test_a_link_through_a_regular_file_is_skipped_as_path_is_file_does(tmp_path):
    """`x.dat -> plain/sub` where `plain` is a file: `DirEntry.is_file()`
    raises NotADirectoryError (ENOTDIR) on 3.11-3.13, `Path.is_file()` answers
    False. The search used to fail on it as it did on a loop."""
    library = _library(tmp_path)
    (library / "plain").write_text("not a folder\n")
    os.symlink(library / "plain" / "sub", library / "parts" / "notdir.dat")
    bom._HEADER_CACHE.clear()

    got = bom.search_parts("brick", library)

    assert [p["part"] for p in got["parts"]] == ["3001.dat", "3003.dat"]
    assert bom.part_description(library, "notdir.dat") is None


class _Unlookable:
    """A scandir entry whose target the filesystem will not let us look at.

    Root (which this suite may run as) passes every permission check, so EACCES
    cannot be made with chmod here; this entry raises it the way
    `DirEntry.is_file()` does for a link into a folder without search
    permission."""

    name = "denied.dat"
    path = "/nonexistent/denied.dat"

    def is_file(self):
        raise PermissionError(13, "Permission denied", self.path)


class _Listing:
    def __init__(self, entries):
        self._entries = entries

    def __enter__(self):
        return iter(self._entries)

    def __exit__(self, *exc):
        return False


def test_an_entry_the_library_will_not_let_us_look_at_is_still_refused(
    tmp_path, monkeypatch
):
    """Only the errors `Path.is_file()` reads as "no file" (ENOENT, ENOTDIR,
    EBADF, ELOOP) mean "not a part". Any other is the library unreadable, and
    part_description raises it for the same entry, so the search must too
    rather than drop the entry from every result without a word."""
    library = _library(tmp_path)
    os.symlink("loop.dat", library / "parts" / "loop.dat")
    real_scandir = os.scandir

    def with_denied(path):
        with real_scandir(path) as listing:
            entries = list(listing)
        return _Listing([*entries, _Unlookable()])

    monkeypatch.setattr(bom.os, "scandir", with_denied)
    bom._HEADER_CACHE.clear()
    with pytest.raises(PermissionError) as caught:
        bom.search_parts("brick", library)
    assert caught.value.errno == 13

    # control, same listing without the denied entry: the loop is skipped
    monkeypatch.setattr(bom.os, "scandir", real_scandir)
    got = bom.search_parts("brick", library)
    assert [p["part"] for p in got["parts"]] == ["3001.dat", "3003.dat"]
