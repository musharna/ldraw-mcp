"""Property tests of `bom`'s invariants that tests/test_fuzz_properties.py does
not already state: how a model is cut into lines, that comment text cannot
change a count, that a cached colour table cannot be changed through a result,
which library folder answers for a part, and that a model file is read exactly
as a text-mode read of it would be.

Derandomized and bounded, like the fuzz file: the same examples on every run.
Every file is under a fresh temporary directory; nothing reaches the network.
"""

from __future__ import annotations

import os
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from ldraw_mcp import bom


def bounded(examples: int):
    """Same examples on every run; no deadline, since a slow CI host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )


PLACE = "0 0 0 1 0 0 0 1 0 0 0 1"

# Characters a text-mode read keeps inside a line but str.splitlines() breaks
# at, plus ordinary noise; every one of them is drawn often.
_ODD = st.sampled_from(
    [" ", " ", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\t", " "]
)
_LINE_TEXT = st.text(
    alphabet=st.one_of(
        _ODD,
        st.characters(blacklist_categories=("Cs",), blacklist_characters="\r\n"),
    ),
    max_size=30,
)
_ENDING = st.sampled_from(["\n", "\r\n", "\r"])

_PART = st.sampled_from(["3001.dat", "3002.dat", "s/3001s01.dat", "Brick 2x2.dat"])
_COLOUR = st.sampled_from([0, 1, 4, 16, 24, 0x2FF8800])


# ------------------------------------------------------------------- _lines


@bounded(300)
@given(st.text(alphabet=st.one_of(_ODD, st.sampled_from("\r\n01 ab")), max_size=60))
@example("a\r\nb\rc\nd e\x0cf")
@example("\r\r\n\n")
def test_lines_are_what_a_text_mode_read_of_the_same_bytes_gives(text):
    """Real execution: the text goes to a file byte for byte and is read back
    with universal newlines, the way the importer reads a model."""
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "model.ldr"
        path.write_bytes(text.encode("utf-8"))
        with open(path, encoding="utf-8", newline=None) as fh:
            read = fh.read().split("\n")
    assert bom._lines(text) == read


# ------------------------------------------- comments and line endings inert


def _comment(text: str) -> str:
    # `0 //` is a comment by the spec; nothing in it is a META keyword
    return f"0 // {text}"


@bounded(150)
@given(
    st.lists(st.tuples(_COLOUR, _PART), min_size=0, max_size=8),
    st.lists(_LINE_TEXT, max_size=6),
    st.data(),
)
def test_comments_and_line_endings_never_change_a_flat_model_s_counts(
    refs, comments, data
):
    """Whatever a comment holds, and whichever ending each line has, the
    count is the type-1 lines tallied by (normalised name, colour)."""
    lines = [f"1 {c} {PLACE} {p}" for c, p in refs]
    for comment in comments:
        at = data.draw(st.integers(min_value=0, max_value=len(lines)))
        lines.insert(at, _comment(comment))
    text = "".join(line + data.draw(_ENDING) for line in lines)

    got = bom.bill_of_materials(text=text)

    expected = Counter((bom.normalise_name(p), c) for c, p in refs)
    assert {(r["part"], r["color_code"]): r["quantity"] for r in got["rows"]} == dict(
        expected
    )
    assert got["total_parts"] == len(refs)
    assert [(r["part"], r["color_code"]) for r in got["rows"]] == sorted(expected)


@bounded(100)
@given(
    st.integers(min_value=1, max_value=5),
    st.lists(st.tuples(_COLOUR, _PART), min_size=1, max_size=5),
    _COLOUR,
    _ENDING,
)
def test_a_sub_model_counts_times_its_uses_under_any_line_ending(
    uses, inner, outer_colour, ending
):
    text = ending.join(
        ["0 FILE main.ldr"]
        + [f"1 {outer_colour} {PLACE} sub.ldr"] * uses
        + ["0 FILE sub.ldr"]
        + [f"1 {c} {PLACE} {p}" for c, p in inner]
    )

    got = bom.bill_of_materials(text=text)

    expected: Counter = Counter()
    for c, p in inner:
        colour = outer_colour if c == bom.MAIN_COLOUR else c
        expected[(bom.normalise_name(p), colour)] += uses
    assert {(r["part"], r["color_code"]): r["quantity"] for r in got["rows"]} == dict(
        expected
    )
    assert got["model"] == "main.ldr"


# ------------------------------------------------------ the colour table copy

_NAME = st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ_", min_size=1, max_size=10)


@bounded(60)
@given(
    st.dictionaries(
        st.integers(min_value=0, max_value=600), _NAME, min_size=1, max_size=6
    ),
    st.lists(st.sampled_from(["rename", "clear", "pop", "add"]), max_size=6),
)
def test_no_edit_to_a_result_reaches_the_next_load(table, edits):
    text = "".join(
        f"0 !COLOUR {name} CODE {code} VALUE #123456 EDGE #333333\n"
        for code, name in table.items()
    )
    with tempfile.TemporaryDirectory() as td:
        library = Path(td)
        (library / "LDConfig.ldr").write_text(text)
        bom._colours_cached.cache_clear()
        try:
            pristine = bom.parse_ldconfig(text)
            first = bom.load_colours(library)
            assert first == pristine
            code = next(iter(first))
            for edit in edits:
                if edit == "rename" and code in first:
                    first[code]["name"] = "EDITED"
                elif edit == "clear" and code in first:
                    first[code].clear()
                elif edit == "pop":
                    first.pop(code, None)
                else:
                    first[10**6] = {"code": 10**6}
            matches = bom.lookup_colour(str(code), library)["matches"]
            matches[0]["rgb"] = "#000000"

            assert bom.load_colours(library) == pristine
            assert bom.lookup_colour(str(code), library)["matches"] == [pristine[code]]
            assert bom._colours_cached.cache_info().misses == 1
        finally:
            bom._colours_cached.cache_clear()


# -------------------------------------------------- which folder describes a part


@bounded(60)
@given(
    st.booleans(),
    st.booleans(),
    st.sampled_from(["stud.dat", "48/4-4cyli.dat", "s/3001s01.dat"]),
    st.sampled_from([str.lower, str.upper]),
)
def test_parts_answers_first_then_p_then_none(in_parts, in_p, name, case):
    with tempfile.TemporaryDirectory() as td:
        library = Path(td)
        for present, folder in ((in_parts, "parts"), (in_p, "p")):
            if present:
                path = library / folder / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"0 From {folder}\n")
        got = bom.part_description(library, case(name).replace("/", "\\"))
    if in_parts:
        assert got == "From parts"
    elif in_p:
        assert got == "From p"
    else:
        assert got is None


# ------------------------------------------------------------- _read_model


@bounded(150)
@given(st.binary(max_size=64))
@example(b"\xef\xbb\xbf1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\r\n")
@example(b"0 Fa\xe7ade\n")
@example(b"a\rb\r\nc")
def test_read_model_reads_a_file_as_its_text_mode_read_does_or_refuses_it(data):
    """The bounded descriptor read must give what `read_text` gave before it:
    the same text (BOM dropped, newlines translated) or the same decode error."""
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "model.ldr"
        path.write_bytes(data)
        try:
            expected = path.read_text(encoding="utf-8-sig")
        except UnicodeDecodeError as exc:
            with pytest.raises(bom.LDrawModelError) as caught:
                bom._read_model(path)
            assert str(caught.value) == f"{path} is not UTF-8 text: {exc}"
            return
        assert bom._read_model(path) == expected


def test_read_model_leaves_no_descriptor_open(tmp_path):
    """Each read, refused or not, closes what it opened."""
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("no /proc/self/fd to count descriptors")
    good = tmp_path / "good.ldr"
    good.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    bad = tmp_path / "bad.ldr"
    bad.write_bytes(b"\xff\xfe")
    big = tmp_path / "big.ldr"
    with big.open("wb") as fh:
        fh.truncate(bom.MAX_MODEL_BYTES + 1)

    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        assert bom._read_model(good).startswith("1 4")
        with pytest.raises(bom.LDrawModelError):
            bom._read_model(bad)
        with pytest.raises(bom.LDrawModelError):
            bom._read_model(big)
    assert len(os.listdir("/proc/self/fd")) == before
