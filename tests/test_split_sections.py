"""`bom._split_sections`, called directly, compared whole.

The other model tests reach the splitter through `bill_of_materials`, which
reports totals per part and colour. Totals cannot see a line number, a `None`
where an empty list belongs, a refusal whose message is gone, or a parse that
stopped early when nothing after the stopping point happened to change the
total, and 23 mutants of this function survived the nightly run (#40) for that
reason. These tests compare the returned (main, sections) pair whole, line
numbers included, and every refusal by its exact message beside the same text
without the bad line.
"""

import re

import pytest

from ldraw_mcp import bom
from ldraw_mcp.bom import _Ref, _split_sections


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _text(*lines):
    return "\n".join(lines) + "\n"


def _refused(text, message):
    with pytest.raises(bom.LDrawModelError) as caught:
        _split_sections(text, "m.ldr")
    assert str(caught.value) == message


def test_a_model_with_no_part_lines_is_its_origin_with_an_empty_list():
    # An empty list, not None: the counter iterates it.
    assert _split_sections("", "Main.LDR") == ("main.ldr", {"main.ldr": []})
    assert _split_sections("0 just a comment\n", "m.ldr") == ("m.ldr", {"m.ldr": []})
    assert bom.bill_of_materials(text="0 just a comment\n")["rows"] == []


def test_every_line_type_and_blank_line_is_passed_over_and_line_numbers_are_kept():
    text = _text(
        "0",  # a bare `0`: no keyword to read
        _line(4, "3001.dat"),
        "",
        "   ",
        _line(1, "3002.dat"),
        "2 24 0 0 0 1 1 1",
        "3 16 0 0 0 1 0 0 0 1 0",
        "4 16 0 0 0 1 0 0 1 1 0 0 1 0",
        "5 24 0 0 0 1 0 0 0 1 0 0 1 0",
        _line("0x2FF0000", "3004.dat"),
    )
    assert _split_sections(text, "m.ldr") == (
        "m.ldr",
        {
            "m.ldr": [
                _Ref(4, "3001.dat", 2),
                _Ref(1, "3002.dat", 5),
                _Ref(0x2FF0000, "3004.dat", 10),
            ]
        },
    )


def test_files_nofile_and_data_blocks_split_into_exact_sections():
    text = _text(
        "0 FILE Main.ldr",
        _line(1, "s.ldr"),
        "0 NOFILE",
        "0 !DATA tex.png",
        "0 !: iVBORw0KGgo=",
        "0 NOFILE",
        "0 FILE s.ldr",
        _line(4, "3001.dat"),
        "0 !DATA other.png",
        "0 !: iVBORw0KGgo=",
        "0 FILE t.ldr",
        _line(14, "3002.dat"),
    )
    # Data blocks are not sections; the block ends at the next FILE, and the
    # parts after it are read.
    assert _split_sections(text, "m.ldr") == (
        "main.ldr",
        {
            "main.ldr": [_Ref(1, "s.ldr", 2)],
            "s.ldr": [_Ref(4, "3001.dat", 8)],
            "t.ldr": [_Ref(14, "3002.dat", 12)],
        },
    )


def test_a_part_after_nofile_is_refused_and_before_it_is_kept():
    good = _text("0 FILE a.ldr", _line(4, "3001.dat"), "0 NOFILE")
    assert _split_sections(good, "m.ldr") == (
        "a.ldr",
        {"a.ldr": [_Ref(4, "3001.dat", 2)]},
    )
    _refused(
        good + _line(4, "3002.dat") + "\n",
        "m.ldr:4: part reference outside any `0 FILE` section",
    )


@pytest.mark.parametrize(
    ("meta", "named_sections"),
    [
        ("FILE", {"a.ldr": [_Ref(4, "3001.dat", 2)], "b.ldr": []}),
        ("!DATA", {"a.ldr": [_Ref(4, "3001.dat", 2)]}),  # a data block is no section
    ],
)
def test_a_file_or_data_line_without_a_name_is_refused_by_its_keyword(
    meta, named_sections
):
    good = _text("0 FILE a.ldr", _line(4, "3001.dat"))
    assert _split_sections(good + f"0 {meta} b.ldr\n", "m.ldr") == (
        "a.ldr",
        named_sections,
    )
    _refused(good + f"0 {meta}\n", f"m.ldr:3: `0 {meta}` without a file name")


def test_a_section_defined_twice_is_refused_and_two_distinct_ones_are_kept():
    good = _text("0 FILE a.ldr", _line(4, "3001.dat"), "0 FILE b.ldr")
    assert _split_sections(good, "m.ldr") == (
        "a.ldr",
        {"a.ldr": [_Ref(4, "3001.dat", 2)], "b.ldr": []},
    )
    _refused(
        good + "0 FILE A.LDR\n",
        f"m.ldr:4: sub-model {'a.ldr'!r} is defined twice",
    )


def test_the_refusal_messages_reach_bill_of_materials_unchanged():
    text = _text("0 FILE a.ldr", "0 NOFILE", _line(4, "3001.dat"))
    with pytest.raises(
        bom.LDrawModelError,
        match=re.escape("inline.ldr:3: part reference outside any `0 FILE` section"),
    ):
        bom.bill_of_materials(text=text)
    assert (
        bom.bill_of_materials(text=_text("0 FILE a.ldr", _line(4, "3001.dat")))["rows"][
            0
        ]["quantity"]
        == 1
    )
