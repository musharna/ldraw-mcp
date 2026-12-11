"""`bom._header_description` and `bom._part_index`, called directly.

The nightly run (#40) left 9 of `_header_description`'s 14 mutants and 6 of
`_part_index`'s 25 alive. Every header a test read was ASCII, saved without a
byte order mark and began `0 `, so the file's encoding and error handler, and
the `0` it strips, could change freely. Every parts folder a test indexed held
only `.dat` files, so the filter's `or`, and its `continue`, were never
reached; and nothing counted how often a header was read, so the cache that
keeps a search from re-reading ~24k files could be bypassed entirely.

Each test here compares whole values: the header's exact text, the whole
index, and the exact set of files read on each call.
"""

import contextlib
import os
from pathlib import Path

from ldraw_mcp import bom


def _part(path: Path, first_line: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(first_line + b"\r\n0 Name: " + path.name.encode() + b"\r\n")
    return path


def test_a_header_is_its_first_line_without_the_leading_0(tmp_path):
    def header(first_line: bytes) -> str:
        return bom._header_description(_part(tmp_path / "p.dat", first_line))

    # The library's own form: padded numbers, CRLF, a `0 ` to strip.
    assert header(b"0 Brick  2 x  4") == "Brick  2 x  4"
    # A byte order mark (Notepad's UTF-8) is not part of the text; kept, it
    # would hide the `0` and come back as `﻿0 Brick  2 x  4`.
    assert header(b"\xef\xbb\xbf0 Brick  2 x  4") == "Brick  2 x  4"
    # A byte UTF-8 cannot decode (Latin-1 a-umlaut) is replaced, not an error.
    assert header(b"0 Fl\xe4che  1 x  1") == "Fl�che  1 x  1"
    # Only a leading `0` is stripped: a first line without one comes back whole,
    assert header(b"Brick  2 x  4") == "Brick  2 x  4"
    # and the strip takes the `0` alone, not the character after it.
    assert header(b"0~Moved to 3001") == "~Moved to 3001"
    assert header(b"0") == ""
    (tmp_path / "empty.dat").write_bytes(b"")
    assert bom._header_description(tmp_path / "empty.dat") == ""


@contextlib.contextmanager
def _scandir_others_first(path):
    """The real `os.scandir` of `path`, its entries reordered so every one that
    is not a `.dat` file comes before the `.dat` files.

    The order `os.scandir` yields is the filesystem's, so a real folder alone
    cannot show that a skipped entry does not end the listing: the skipped
    ones may happen to come last.
    """
    with _REAL_SCANDIR(path) as listing:
        entries = list(listing)
    yield sorted(
        entries,
        key=lambda e: (e.name.lower().endswith(".dat") and e.is_file(), e.name),
    )


_REAL_SCANDIR = os.scandir


def _folder(tmp_path):
    parts = tmp_path / "parts"
    _part(parts / "3002.dat", b"0 Brick  2 x  3")
    _part(parts / "3001.DAT", b"0 Brick  2 x  4")  # upper case, as on Windows
    _part(parts / "readme.txt", b"0 Not a part")  # a file, not .dat
    _part(parts / "folder.dat" / "inner.dat", b"0 Not a part")  # a folder named .dat
    _part(parts / "s" / "3001s01.dat", b"0 ~Brick  2 x  4 Subpart")  # sub-folder
    return parts


INDEX = [("3001.dat", "Brick  2 x  4"), ("3002.dat", "Brick  2 x  3")]


def test_the_index_is_the_dat_files_directly_in_the_folder_by_lower_name(
    tmp_path, monkeypatch
):
    parts = _folder(tmp_path)

    # In the filesystem's own order,
    assert bom._part_index(parts) == INDEX
    # and with every entry that is skipped listed before every part: a skip
    # moves on to the next entry, it does not end the listing.
    monkeypatch.setattr(bom.os, "scandir", _scandir_others_first)
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    assert bom._part_index(parts) == INDEX


def test_a_header_is_read_again_only_when_its_size_or_mtime_changed(
    tmp_path, monkeypatch
):
    parts = tmp_path / "parts"
    brick = _part(parts / "3001.dat", b"0 Brick  2 x  4")
    plate = _part(parts / "3024.dat", b"0 Plate  1 x  1")

    read = []
    real = bom._header_description

    def spy(part_file):
        read.append(Path(part_file).name)
        return real(part_file)

    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    monkeypatch.setattr(bom, "_header_description", spy)

    def index():
        read.clear()
        result = bom._part_index(parts)
        return result, sorted(read)

    # The first search reads every header,
    assert index() == (
        [("3001.dat", "Brick  2 x  4"), ("3024.dat", "Plate  1 x  1")],
        ["3001.dat", "3024.dat"],
    )
    # and the next, with nothing changed, reads none: the cache answers.
    assert index() == (
        [("3001.dat", "Brick  2 x  4"), ("3024.dat", "Plate  1 x  1")],
        [],
    )

    # A part rewritten at a new size is read again, and only that part.
    _part(brick, b"0 Brick  2 x  4 with Bottom Tube")
    assert index() == (
        [
            ("3001.dat", "Brick  2 x  4 with Bottom Tube"),
            ("3024.dat", "Plate  1 x  1"),
        ],
        ["3001.dat"],
    )

    # Same size and same text, a new mtime alone: read again, and only that part.
    stat = plate.stat()
    os.utime(plate, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert index() == (
        [
            ("3001.dat", "Brick  2 x  4 with Bottom Tube"),
            ("3024.dat", "Plate  1 x  1"),
        ],
        ["3024.dat"],
    )
