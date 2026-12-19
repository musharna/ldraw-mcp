"""Which file a name finds, for a sibling model and for a library part.

LDraw names compare case-insensitively, so where a folder holds two files
that differ only in case, the parts list must choose one, and choose it the
same way whatever order the folder lists in. ImportLDraw looks a name up as
written, then in lower case, then case-insensitively; the parts list has only
the lower-case name, so the file already in lower case is found first.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from ldraw_mcp import bom


def _line(colour: int, name: str) -> str:
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}\n"


def _parts(result: dict) -> list[tuple[str, int, int]]:
    return [(r["part"], r["color_code"], r["quantity"]) for r in result["rows"]]


def _in_both_orders(monkeypatch, run):
    """run() with Path.iterdir listing names ascending, then descending."""
    real = Path.iterdir
    answers = []
    for reverse in (False, True):
        with monkeypatch.context() as m:
            m.setattr(
                Path,
                "iterdir",
                lambda self, r=reverse: iter(
                    sorted(real(self), key=lambda p: p.name, reverse=r)
                ),
            )
            answers.append(run())
    return answers


def _case_sensitive(folder: Path) -> bool:
    (folder / "probe").write_text("")
    sensitive = not (folder / "PROBE").exists()
    (folder / "probe").unlink()
    return sensitive


def test_the_lower_case_sibling_is_the_one_counted_in_either_listing_order(
    tmp_path, monkeypatch
):
    if not _case_sensitive(tmp_path):
        pytest.skip("case-insensitive filesystem: Sub.ldr and sub.ldr are one file")
    (tmp_path / "main.ldr").write_text(_line(4, "sub.ldr") + _line(1, "other.ldr"))
    (tmp_path / "Sub.ldr").write_text(_line(16, "3001.dat"))
    (tmp_path / "sub.ldr").write_text(_line(16, "3002.dat"))
    (tmp_path / "OTHER.LDR").write_text(_line(16, "3003.dat"))

    answers = _in_both_orders(
        monkeypatch, lambda: _parts(bom.bill_of_materials(path=tmp_path / "main.ldr"))
    )
    # sub.ldr, not Sub.ldr; OTHER.LDR, the only spelling, found in upper case
    assert answers == [[("3002.dat", 4, 1), ("3003.dat", 1, 1)]] * 2


def test_of_two_spellings_neither_in_lower_case_the_choice_ignores_listing_order(
    tmp_path, monkeypatch
):
    if not _case_sensitive(tmp_path):
        pytest.skip("case-insensitive filesystem")
    (tmp_path / "main.ldr").write_text(_line(4, "sub.ldr"))
    (tmp_path / "Sub.ldr").write_text(_line(16, "3001.dat"))
    (tmp_path / "SUB.ldr").write_text(_line(16, "3002.dat"))

    answers = _in_both_orders(
        monkeypatch, lambda: _parts(bom.bill_of_materials(path=tmp_path / "main.ldr"))
    )
    assert answers[0] == answers[1]
    assert answers[0] in ([("3001.dat", 4, 1)], [("3002.dat", 4, 1)])


@pytest.mark.skipif(sys.platform != "linux", reason="needs a non-UTF-8 file name")
def test_a_file_name_that_is_not_utf8_beside_the_model_does_not_stop_the_count(
    tmp_path,
):
    (tmp_path / "main.ldr").write_text(_line(4, "sub.ldr"))
    (tmp_path / "sub.ldr").write_text(_line(16, "3001.dat"))
    try:
        os.close(os.open(bytes(tmp_path) + b"/caf\xe9.ldr", os.O_CREAT | os.O_WRONLY))
    except OSError:
        pytest.skip("filesystem refuses a name that is not UTF-8")

    assert _parts(bom.bill_of_materials(path=tmp_path / "main.ldr")) == [
        ("3001.dat", 4, 1)
    ]


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "ldraw"
    (lib / "parts" / "S").mkdir(parents=True)
    (lib / "LDConfig.ldr").write_text("0 !COLOUR Red CODE 4 VALUE #C91A09\n")
    (lib / "parts" / "3001.dat").write_text("0 Brick  2 x  4\n")
    (lib / "parts" / "S" / "3001S01.DAT").write_text("0 ~Brick  2 x  4 without Front\n")
    (lib / "parts" / "3002.DAT").mkdir()  # a folder, not a part
    bom._colours_cached.cache_clear()
    yield lib
    bom._colours_cached.cache_clear()


def test_a_library_part_is_found_in_whatever_case_each_folder_stores_it(library):
    if not _case_sensitive(library):
        pytest.skip("case-insensitive filesystem: every lookup finds the file")
    # Positive control: the lower-case name, as stored.
    assert bom.part_description(library, "3001.dat") == "Brick  2 x  4"
    # Upper case at every level below parts/, given in any case.
    assert (
        bom.part_description(library, "s\\3001s01.dat")
        == "~Brick  2 x  4 without Front"
    )
    # A folder of that name is no part, and a name the library lacks is None.
    assert bom.part_description(library, "3002.dat") is None
    assert bom.part_description(library, "9999.dat") is None


def test_a_parts_list_lists_each_library_folder_once_however_many_parts_miss(
    library, monkeypatch
):
    listed = []
    real = Path.iterdir

    def iterdir(self):
        listed.append(self.relative_to(library).as_posix())
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    text = _line(4, "3001.dat") + "".join(_line(4, f"m{i}.dat") for i in range(20))

    result = bom.bill_of_materials(text=text, library=library)

    assert result["parts_not_in_library"] == sorted(f"m{i}.dat" for i in range(20))
    assert [r["in_library"] for r in result["rows"] if r["part"] == "3001.dat"] == [
        True
    ]
    # parts/ once, not once per missing part; p/ does not exist, so it is
    # never listed.
    assert listed == ["parts"]
