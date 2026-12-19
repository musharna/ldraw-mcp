"""Cross-module property audit: invariants that hold across more than one
module of ldraw_mcp, checked with hypothesis (derandomized and bounded, so the
same examples run on every host).

The modules and the seams between them:

  bom.py          parses models and the library; its reference rule is loaded
                  by path into blender_script.py
  render.py       validates a render request, serialises it onto Blender's
                  command line and reads back the script's report
  blender_script  parses that command line inside Blender, renders and reports
  setup_cli.py    writes the library and the add-on the other three read
  server.py       the MCP tools over all of them

Each property here crosses at least one of those seams: a value written by one
module and read by another, or one question answered by two modules that must
agree. Nothing reaches the network (`urlopen` is replaced), a real Blender
(`subprocess.run` runs blender_script.main in-process against
tests/blender_fake.py) or the user's home folder (every target is a tmp_path).

Tests marked xfail(strict=True) reproduce a real bug found by this audit; each
holds a positive control that passes today, before the assertion that fails.
"""

from __future__ import annotations

import contextlib
import io
import json
import math
import ntpath
import os
import posixpath
import shutil
import subprocess
import sys
import tempfile
import traceback
import types
import zipfile
from collections import Counter
from fractions import Fraction
from pathlib import Path
from unittest import mock

import blender_fake
import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from PIL import Image

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
VIEW = Path(__file__).resolve().parent / "data" / "good_render.png"
MATRIX = "0 0 0 1 0 0 0 1 0 0 0 1"


def prop(examples: int):
    """Same examples on every run; no deadline, since a slow host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )


def line(colour: int | str, name: str) -> str:
    return f"1 {colour} {MATRIX} {name}"


# ======================================================================
# Model generator shared by the BOM properties: a DAG of sub-models.
# ======================================================================

# Reference spellings a model may use; each names one library part (or none).
PART_SPELLINGS = [
    "3001.dat",
    "3001.DAT",
    "3002.dat",
    "3004.dat",
    "s\\9s01.dat",
    "9999.dat",
]
COLOURS = [16, 24, 0, 4, 15, 0x2FF8800, 999]


@st.composite
def dag_models(draw, max_subs: int = 4):
    """{section name: [(colour, target)]}, main first. A sub-model only
    references sub-models after it, so the graph has no cycle."""
    n = draw(st.integers(0, max_subs))
    subs = [f"s{i}.ldr" for i in range(n)]
    model = {}
    for idx, name in enumerate(["main.ldr", *subs]):
        later = subs[idx:]  # main may reference every sub; s_i only s_{i+1}..
        target = st.one_of(
            st.sampled_from(PART_SPELLINGS),
            *([st.sampled_from(later)] if later else []),
        )
        refs = draw(st.lists(st.tuples(st.sampled_from(COLOURS), target), max_size=4))
        model[name] = refs
    return model


def mpd_text(model: dict, order: list[str] | None = None, newline: str = "\n") -> str:
    out = []
    for name in order or list(model):
        out.append(f"0 FILE {name}")
        out.extend(line(c, t) for c, t in model[name])
    return newline.join(out) + newline


def expand(model: dict) -> Counter:
    """The parts list instance by instance, written from the spec (LDraw
    article 218 / bom's docstring), not from bom._Model: names lower-cased
    with `/` separators, colour 16 taking the colour of the referencing line,
    nothing memoised or multiplied."""
    total: Counter = Counter()

    def walk(section: str, context: int) -> None:
        for colour, target in model[section]:
            actual = context if colour == 16 else colour
            if target in model:
                walk(target, actual)
            else:
                total[(target.strip().replace("\\", "/").lower(), actual)] += 1

    walk("main.ldr", 16)
    return total


def counts_of(result: dict) -> Counter:
    return Counter(
        {(r["part"], r["color_code"]): r["quantity"] for r in result["rows"]}
    )


def write_bytes(path: Path, text: str) -> Path:
    path.write_bytes(text.encode("utf-8"))
    return path


# ======================================================================
# bom: conservation, ordering and representation invariance
# ======================================================================


@prop(150)
@given(dag_models())
@example(
    {
        "main.ldr": [(4, "s0.ldr"), (1, "s0.ldr"), (16, "3001.dat")],
        "s0.ldr": [(16, "3002.dat"), (24, "3004.dat")],
    }
)
def test_bom_conserves_parts_and_passes_colour_down_like_an_instance_expansion(model):
    result = bom.bill_of_materials(text=mpd_text(model))
    expected = expand(model)
    assert counts_of(result) == expected
    assert (
        result["total_parts"]
        == sum(expected.values())
        == sum(r["quantity"] for r in result["rows"])
    )
    # rows are sorted and each (part, colour) appears once
    keys = [(r["part"], r["color_code"]) for r in result["rows"]]
    assert keys == sorted(set(keys))
    assert result["model"] == "main.ldr"
    # positive control: the explicit example's exact answer
    if model == {
        "main.ldr": [(4, "s0.ldr"), (1, "s0.ldr"), (16, "3001.dat")],
        "s0.ldr": [(16, "3002.dat"), (24, "3004.dat")],
    }:
        assert expected == Counter(
            {
                ("3002.dat", 4): 1,
                ("3002.dat", 1): 1,
                ("3004.dat", 24): 2,
                ("3001.dat", 16): 1,
            }
        )


@prop(120)
@given(dag_models(), st.data())
def test_bom_does_not_depend_on_line_or_sub_model_order(model, data):
    baseline = bom.bill_of_materials(text=mpd_text(model))
    shuffled = {name: data.draw(st.permutations(refs)) for name, refs in model.items()}
    later = data.draw(st.permutations(list(model)[1:]))
    again = bom.bill_of_materials(text=mpd_text(shuffled, ["main.ldr", *later]))
    assert again == baseline
    assert counts_of(again) == expand(model)  # positive control: still the right answer


@prop(80)
@given(dag_models(), st.sampled_from(["\n", "\r\n"]))
def test_bom_of_inline_text_equals_bom_of_the_same_text_on_disk(model, newline):
    """server.bill_of_materials(ldr=...) and (path=...) for the same model,
    with and without a library: one answer."""
    text = mpd_text(model, newline=newline)
    with tempfile.TemporaryDirectory() as td:
        path = write_bytes(Path(td) / "main.ldr", text)
        for library in (None, FIXTURE_LIBRARY):
            inline = bom.bill_of_materials(text=text, library=library)
            on_disk = bom.bill_of_materials(path=path, library=library)
            assert on_disk == inline
            assert counts_of(inline) == expand(model)


@prop(60)
@given(dag_models())
def test_mpd_sections_and_sibling_files_count_the_same(model):
    """An MPD's sub-models moved into sibling .ldr files beside the main model
    (what an editor's 'unpack MPD' does): same rows."""
    with (
        tempfile.TemporaryDirectory() as mpd_dir,
        tempfile.TemporaryDirectory() as split_dir,
    ):
        mpd = write_bytes(Path(mpd_dir) / "main.ldr", mpd_text(model))
        for name, refs in model.items():
            write_bytes(
                Path(split_dir) / name, "\n".join(line(c, t) for c, t in refs) + "\n"
            )
        packed = bom.bill_of_materials(path=mpd, library=FIXTURE_LIBRARY)
        split = bom.bill_of_materials(
            path=Path(split_dir) / "main.ldr", library=FIXTURE_LIBRARY
        )
    assert split == {**packed, "model": "main.ldr"}
    assert counts_of(split) == expand(model)


@prop(60)
@given(dag_models(max_subs=2), st.integers(1, 5))
def test_bom_is_linear_in_how_many_times_a_model_is_placed(model, times):
    """Wrapping the whole model in a new main that places it `times` times in
    colour 4 multiplies every quantity and resolves top-level 16 to 4."""
    once = counts_of(bom.bill_of_materials(text=mpd_text(model)))
    renamed = {("inner.ldr" if k == "main.ldr" else k): v for k, v in model.items()}
    wrapper = "0 FILE top.ldr\n" + "\n".join([line(4, "inner.ldr")] * times) + "\n"
    wrapped = bom.bill_of_materials(
        text=wrapper + mpd_text(renamed, ["inner.ldr", *list(renamed)[1:]])
    )
    expected = Counter()
    for (part, colour), qty in once.items():
        expected[(part, 4 if colour == 16 else colour)] += qty * times
    assert counts_of(wrapped) == expected
    assert wrapped["total_parts"] == times * sum(once.values())


def _depth_outcome(order: list[str], chain_a: int, chain_x: int) -> tuple:
    """main places a0 (a chain of `chain_a` sub-models ending at x0) and b
    (which places x0 directly); x0 starts a chain of `chain_x` ending at a part.
    The deepest path is main -> a0..a{n} -> x0..x{m} -> part."""

    def chain(prefix, n, end):
        out = []
        for i in range(n):
            out += [
                f"0 FILE {prefix}{i}.ldr",
                line(16, f"{prefix}{i + 1}.ldr" if i + 1 < n else end),
            ]
        return out

    lines = ["0 FILE main.ldr", *(line(4, name) for name in order)]
    lines += (
        chain("a", chain_a, "x0.ldr")
        + ["0 FILE b.ldr", line(16, "x0.ldr")]
        + chain("x", chain_x, "3001.dat")
    )
    try:
        return (
            "counted",
            counts_of(bom.bill_of_materials(text="\n".join(lines) + "\n")),
        )
    except bom.LDrawModelError as exc:
        return ("refused", type(exc).__name__)


def test_the_nesting_cap_does_not_depend_on_line_order():
    # positive control: a shallow model counts the same either way round
    shallow = [
        _depth_outcome(order, 3, 3)
        for order in (["b.ldr", "a0.ldr"], ["a0.ldr", "b.ldr"])
    ]
    assert shallow[0] == shallow[1] == ("counted", Counter({("3001.dat", 4): 2}))
    # 1 + 60 + 10 levels: past the cap of 64 only through a0
    deep = [
        _depth_outcome(order, 60, 10)
        for order in (["b.ldr", "a0.ldr"], ["a0.ldr", "b.ldr"])
    ]
    assert deep[0] == deep[1], deep


def test_a_sub_model_placed_again_deeper_is_refused_with_the_same_message():
    """main places x0 and y, and y places x0 again: x0 starts a chain of
    `n` sub-models. Counted first from main, x0 is memoised; its second
    placement, one level deeper, is past the cap only there, and is refused
    naming the same four sub-models as the walk that meets it there first."""

    def outcome(order: list[str], n: int) -> tuple:
        lines = ["0 FILE main.ldr", *(line(4, name) for name in order)]
        lines += ["0 FILE y.ldr", line(16, "x0.ldr")]
        for i in range(n):
            lines += [
                f"0 FILE x{i}.ldr",
                line(16, f"x{i + 1}.ldr" if i + 1 < n else "3001.dat"),
            ]
        try:
            result = bom.bill_of_materials(text="\n".join(lines) + "\n")
        except bom.LDrawModelError as exc:
            return ("refused", str(exc))
        return ("counted", counts_of(result))

    orders = (["x0.ldr", "y.ldr"], ["y.ldr", "x0.ldr"])
    # Positive control: one level shorter, both orders count both copies.
    for order in orders:
        assert outcome(order, 62) == ("counted", Counter({("3001.dat", 4): 2}))
    refused = (
        "refused",
        "sub-models nest deeper than 64: main.ldr -> y.ldr -> x0.ldr -> x1.ldr ...",
    )
    assert [outcome(order, 63) for order in orders] == [refused, refused]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom._split_sections: inline text keeps a leading U+FEFF, so the first line is dropped; the same text read from a file (utf-8-sig) counts it",
)
def test_inline_text_with_a_byte_order_mark_counts_like_the_file(tmp_path):
    plain = line(4, "3001.dat") + "\n"
    path = write_bytes(tmp_path / "m.ldr", "\ufeff" + plain)
    # positive control: without the mark, and from the file with it, one brick
    assert bom.bill_of_materials(text=plain)["total_parts"] == 1
    assert bom.bill_of_materials(path=path)["total_parts"] == 1
    # server.render_ldraw_text writes this text to a file and Blender renders
    # the brick; server.bill_of_materials(ldr=...) of the same text says 0.
    assert bom.bill_of_materials(text="\ufeff" + plain)["total_parts"] == 1


# ======================================================================
# bom <-> bom: colours in a BOM row agree with lookup_colour
# ======================================================================

_FIXTURE_CODES = sorted(bom.load_colours(FIXTURE_LIBRARY))


@prop(150)
@given(
    st.one_of(
        st.sampled_from(_FIXTURE_CODES),
        st.integers(0, 0x3000000),
        st.integers(0x2000000, 0x2FFFFFF),
    ),
    st.booleans(),
)
@example(4, False)
@example(0x2FF8800, True)
@example(12345, False)
@example(0x2000000, False)
@example(0x2FFFFFF, False)
@example(0x3000000, True)
def test_bom_colour_fields_agree_with_lookup_colour(code, as_hex):
    token = hex(code) if as_hex else str(code)
    result = bom.bill_of_materials(
        text=line(token, "3001.dat") + "\n", library=FIXTURE_LIBRARY
    )
    (row,) = result["rows"]
    looked = bom.lookup_colour(token, FIXTURE_LIBRARY)
    assert looked["by"] == "code"
    assert row["color_code"] == code
    if looked["matches"]:
        (match,) = looked["matches"]
        assert match["code"] == code
        assert (row["color_name"], row["color_rgb"], row["color_known"]) == (
            match["name"],
            match["rgb"],
            True,
        )
    else:
        assert (row["color_name"], row["color_rgb"], row["color_known"]) == (
            None,
            None,
            False,
        )
    assert result["unknown_color_codes"] == ([] if looked["matches"] else [code])
    if (code, as_hex) == (4, False):  # positive control, exact
        assert (row["color_name"], row["color_rgb"]) == ("Red", "#B40000")
    if code == 0x2FF8800:
        assert row["color_rgb"] == looked["matches"][0]["rgb"] == "#FF8800"
    # the direct-colour range is inclusive at both ends, and stops there
    edges = {0x2000000: "#000000", 0x2FFFFFF: "#FFFFFF", 0x3000000: None}
    if code in edges:
        assert row["color_rgb"] == edges[code]
        assert row["color_known"] is (edges[code] is not None)


@prop(80)
@given(st.sampled_from(_FIXTURE_CODES))
def test_every_library_colour_round_trips_by_name_and_by_code(code):
    entry = bom.load_colours(FIXTURE_LIBRARY)[code]
    by_code = bom.lookup_colour(str(code), FIXTURE_LIBRARY)["matches"]
    by_name = bom.lookup_colour(entry["name"], FIXTURE_LIBRARY)["matches"]
    assert by_code == [entry]
    # an exact name sorts first; ties among exact names go to the lowest code
    exact = sorted(
        c["code"]
        for c in by_name
        if bom._squash(c["name"]) == bom._squash(entry["name"])
    )
    assert by_name[0]["code"] == exact[0]
    assert entry in by_name


def test_editing_a_lookup_result_does_not_change_later_answers():
    model = line(4, "3001.dat") + "\n"
    before = bom.bill_of_materials(text=model, library=FIXTURE_LIBRARY)["rows"][0][
        "color_name"
    ]
    assert before == "Red"  # positive control
    result = bom.lookup_colour("4", FIXTURE_LIBRARY)
    result["matches"][0]["name"] = "Edited by the caller"
    try:
        after = bom.bill_of_materials(text=model, library=FIXTURE_LIBRARY)["rows"][0][
            "color_name"
        ]
        assert after == "Red", after
    finally:
        bom._colours_cached.cache_clear()


# ======================================================================
# bom: search_parts, part_description and the BOM's description agree
# ======================================================================


ALL = ["3001.dat", "3002.dat", "3004.dat"]


@pytest.mark.parametrize(
    ("query", "parts"),
    [
        ("brick", ALL),
        ("BRICK  2", ["3001.dat", "3002.dat"]),  # runs of spaces collapse
        ("x  4", ["3001.dat"]),
        ("3001", ["3001.dat"]),  # by file name
        ("300", ALL),
        (".DAT", ALL),
        ("1 x 2", ["3004.dat"]),
        ("nothing-matches", []),
    ],
)
def test_search_hits_are_parts_the_bom_finds_with_the_same_description(query, parts):
    found = bom.search_parts(query, FIXTURE_LIBRARY, limit=200)
    assert [h["part"] for h in found["parts"]] == parts
    assert (found["total_matches"], found["truncated"]) == (len(parts), False)
    for hit in found["parts"]:
        assert bom.part_description(FIXTURE_LIBRARY, hit["part"]) == hit["description"]
        result = bom.bill_of_materials(
            text=line(4, hit["part"]) + "\n", library=FIXTURE_LIBRARY
        )
        (row,) = result["rows"]
        assert (row["part"], row["description"], row["in_library"]) == (
            hit["part"],
            hit["description"],
            True,
        )
        assert result["parts_not_in_library"] == []
    if parts:  # the limit truncates the same list, in the same order
        cut = bom.search_parts(query, FIXTURE_LIBRARY, limit=1)
        assert (cut["parts"], cut["total_matches"], cut["truncated"]) == (
            found["parts"][:1],
            len(parts),
            len(parts) > 1,
        )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom.part_description looks up parts/<lower-cased name>: a part file named 3001.DAT is found by search_parts but listed in parts_not_in_library on a case-sensitive filesystem",
)
def test_a_part_search_finds_is_in_the_library_for_the_bom(tmp_path):
    library = tmp_path / "ldraw"
    shutil.copytree(FIXTURE_LIBRARY, library)
    # positive control: the lower-case file is found by both
    hit = bom.search_parts("3002", library)["parts"]
    assert hit == [{"part": "3002.dat", "description": "Brick  2 x  3"}]
    assert (
        bom.bill_of_materials(text=line(4, "3002.dat") + "\n", library=library)[
            "parts_not_in_library"
        ]
        == []
    )
    os.rename(library / "parts" / "3001.dat", library / "parts" / "3001.DAT")
    (hit,) = bom.search_parts("3001", library)["parts"]
    assert hit == {"part": "3001.dat", "description": "Brick  2 x  4"}
    result = bom.bill_of_materials(text=line(4, hit["part"]) + "\n", library=library)
    assert result["parts_not_in_library"] == [], result["parts_not_in_library"]


# ======================================================================
# bom <-> blender_script: one reference rule, two callers
# ======================================================================

# Names a model line can carry unchanged: no line breaks (str.splitlines
# splits on more than \n), no surrounding whitespace, not the inline model's
# own section name.
_LINE_BREAKS = "\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029"
_REF_NAMES = (
    st.one_of(
        st.sampled_from(
            [
                "3001.dat",
                "s\\3001s01.dat",
                "../x.dat",
                "..\\x.dat",
                "~/x.dat",
                "~user/x.dat",
                "c:x.dat",
                "C:\\x.dat",
                "a//b.dat",
                "./a.dat",
                "a/./b.dat",
                "/etc/passwd",
                "a/../../b.dat",
                "...dat",
                "a/~b.dat",
                "d:/x.ldr",
            ]
        ),
        st.lists(
            st.sampled_from(["a", "b.dat", "..", ".", "~", "c:", "", "x.ldr", "\\"]),
            min_size=1,
            max_size=4,
        ).map("/".join),
        st.text(
            alphabet=st.characters(
                blacklist_characters=_LINE_BREAKS, blacklist_categories=["Cs"]
            ),
            min_size=1,
            max_size=12,
        ),
    )
    .map(str.strip)
    .filter(lambda s: s and s.replace("\\", "/").lower() != "inline.ldr")
)


@pytest.fixture(scope="module")
def hooked_locate():
    """blender_script.watch_file_lookups around a fake importer whose
    FileSystem.locate finds nothing: returns (locate, missing, refused)."""
    mp = pytest.MonkeyPatch()
    try:
        fake = blender_fake.FakeBlender(mp)
        script = blender_fake.load(mp, bpy=fake.bpy, addon_utils=fake.addon_utils)
        with tempfile.TemporaryDirectory() as td:
            # The library beside the model's folder, as render.py passes it.
            library = os.path.join(os.path.dirname(td), "ldraw")
            missing, refused = script.watch_file_lookups(fake.addon, td, library)
            yield fake.FileSystem.locate, missing, refused
    finally:
        mp.undo()


@prop(300)
@given(_REF_NAMES)
@example("3001.dat")
@example("../x.dat")
def test_bom_and_the_render_hook_refuse_exactly_the_same_references(
    hooked_locate, name
):
    locate, missing, refused = hooked_locate
    missing.clear()
    refused.clear()
    try:
        bom.bill_of_materials(text=line(4, name) + "\n")
        bom_refusal = None
    except bom.LDrawModelError as exc:
        bom_refusal = str(exc)
    assert locate(name) is None
    if bom_refusal is None:
        assert (missing, refused) == ([name], [])
    else:
        assert (missing, refused) == ([], [bom_refusal])
        assert "leaves the model's directory" in bom_refusal
    # positive controls, exact
    if name == "3001.dat":
        assert bom_refusal is None
    if name == "../x.dat":
        assert (
            bom_refusal
            == "reference '../x.dat' leaves the model's directory; refusing to follow it"
        )


@prop(300)
@given(_REF_NAMES)
@example("s\\3001s01.dat")
@example("~/x.dat")
@example("d:/x.ldr")
def test_an_accepted_reference_stays_inside_the_folder_it_is_joined_to(name):
    try:
        normal = bom.check_reference(name)
    except bom.LDrawModelError:
        return
    assert bom.check_reference(normal) == normal  # idempotent
    # The importer may expand `~` and, on Windows, join with a drive: an
    # accepted name stays under the folder either way.
    base = "/model/dir"
    joined = posixpath.normpath(posixpath.join(base, posixpath.expanduser(normal)))
    assert joined.startswith(base + "/"), joined
    win_base = "C:\\model\\dir"
    win_joined = ntpath.normpath(ntpath.join(win_base, normal))
    assert win_joined.lower().startswith(win_base.lower() + "\\"), win_joined
    if name == "s\\3001s01.dat":  # positive control, exact
        assert (joined, win_joined) == (
            "/model/dir/s/3001s01.dat",
            "C:\\model\\dir\\s\\3001s01.dat",
        )


# ======================================================================
# render.py -> command line -> blender_script.main -> report -> render.py
# ======================================================================


class _WritingBlender(blender_fake.FakeBlender):
    """FakeBlender whose render writes the view file, as Blender does."""

    def _render(self, kwargs):
        super()._render(kwargs)
        shutil.copyfile(VIEW, self.scene.render.filepath)


class InProcessBlender:
    """`subprocess.run` for the Blender command: blender_script.main runs on
    the exact argv render.py built, against _WritingBlender."""

    def __init__(self, references=(), library=None):
        self.references, self.library = list(references), dict(library or {})
        self.fake = None
        self.calls = 0

    def run(self, cmd, **kwargs):
        self.calls += 1
        stdout, stderr, code = io.StringIO(), "", 0
        with pytest.MonkeyPatch.context() as mp:
            fake = _WritingBlender(
                mp,
                references=self.references,
                library=self.library,
                meshes=[blender_fake.obj("MESH")],
            )
            script = blender_fake.load(
                mp,
                bpy=fake.bpy,
                addon_utils=fake.addon_utils,
                mathutils=blender_fake.mathutils_module(),
            )
            mp.setattr(sys, "argv", list(cmd))
            with contextlib.redirect_stdout(stdout):
                try:
                    script.main()
                except SystemExit as exc:
                    code = exc.code
                except Exception:  # noqa: BLE001 - Blender prints the traceback
                    code, stderr = 1, traceback.format_exc()
        self.fake = fake
        return subprocess.CompletedProcess(cmd, code, stdout.getvalue(), stderr)


@contextlib.contextmanager
def blender(tmp: Path, references=(), library=None):
    double = InProcessBlender(references, library)
    with (
        mock.patch.dict(os.environ, {}),
        mock.patch.object(ldraw_render, "find_blender", lambda: "/fake/blender"),
        mock.patch.object(ldraw_render, "ldraw_library_dir", lambda: tmp / "ldraw"),
        mock.patch.object(ldraw_render.subprocess, "run", double.run),
    ):
        os.environ.pop("LDRAW_MCP_DISABLE", None)
        yield double


def camera_azimuths(fake) -> list[float]:
    """The azimuth each view was rendered from, read off the camera location
    (the unit box the fake imports is centred on the origin)."""
    views = [entry[2] for entry in fake.journal if entry[0] == "render"]
    return [math.degrees(math.atan2(v["location"][1], v["location"][0])) for v in views]


def same_angle(a: float, b: float) -> bool:
    d = (a - b) % 360.0
    return min(d, 360.0 - d) < 1e-9


def _model(tmp: Path) -> str:
    (tmp / "model").mkdir(exist_ok=True)
    return str(write_bytes(tmp / "model" / "m.ldr", line(4, "3001.dat") + "\n"))


@prop(40)
@given(
    st.lists(
        st.one_of(st.floats(-720, 720), st.integers(-720, 720)), min_size=1, max_size=3
    ),
    st.integers(1, 6),
    st.integers(32, 48),
)
@example([-60.0, 120.0], 4, 32)
def test_a_render_request_reaches_blender_as_asked(azimuths, samples, resolution):
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with blender(tmp) as double:
            out = str(tmp / "out.png")
            result = ldraw_render.render_ldraw_report(
                _model(tmp),
                out,
                azimuths=azimuths,
                samples=samples,
                resolution=resolution,
            )
            fake = double.fake
            assert result == ldraw_render.RenderResult(out, ())
            assert double.calls == 1
            assert fake.scene.cycles.samples == samples
            assert (fake.scene.render.resolution_x, fake.scene.render.resolution_y) == (
                resolution,
                resolution,
            )
            seen = camera_azimuths(fake)
            assert len(seen) == len(azimuths)
            assert all(
                same_angle(s, float(a)) for s, a in zip(seen, azimuths, strict=True)
            ), (seen, azimuths)
            with Image.open(out) as im:
                assert im.size == (200 * len(azimuths), 200)


def test_every_azimuth_check_render_request_accepts_reaches_blender(tmp_path):
    with blender(tmp_path) as double:
        out = str(tmp_path / "out.png")
        # positive control: the same angle as a float renders at 0.5 degrees
        ldraw_render.render_ldraw_report(
            _model(tmp_path), out, azimuths=[0.5], samples=1, resolution=32
        )
        assert same_angle(camera_azimuths(double.fake)[0], 0.5)
        ldraw_render.check_render_request([Fraction(1, 2)], 1, 32)  # accepted
        ldraw_render.render_ldraw_report(
            _model(tmp_path), out, azimuths=[Fraction(1, 2)], samples=1, resolution=32
        )
        assert same_angle(camera_azimuths(double.fake)[0], 0.5)


@prop(40)
@given(
    st.lists(_REF_NAMES, min_size=1, max_size=4),
    st.sets(st.integers(0, 3), max_size=4),
)
@example(["3001.dat", "nope.dat", "nope.dat"], {0})
@example(["3001.dat", "../x.dat"], {0})
def test_what_blender_reports_missing_or_refused_reaches_the_caller_intact(
    references, found
):
    """The report line crosses three modules: the hook in blender_script
    fills it, main prints it, render._read_report parses it. Names are model
    data (any text); what the caller gets is exactly what the hook saw."""
    library = {
        name: f"/lib/parts/{i}.dat" for i, name in enumerate(references) if i in found
    }
    rule_refusals = []
    for name in references:
        try:
            bom.check_reference(name)
        except bom.LDrawModelError as exc:
            if str(exc) not in rule_refusals:
                rule_refusals.append(str(exc))
    expected_missing = []
    for name in references:
        if name not in library and name not in expected_missing:
            with contextlib.suppress(bom.LDrawModelError):
                bom.check_reference(name)
                expected_missing.append(name)
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with blender(tmp, references, library):
            try:
                result = ldraw_render.render_ldraw_report(
                    _model(tmp), str(tmp / "o.png"), samples=1, resolution=32
                )
            except bom.LDrawModelError as exc:
                assert rule_refusals, exc
                more = (
                    f" (and {len(rule_refusals) - 1} more)"
                    if len(rule_refusals) > 1
                    else ""
                )
                assert str(exc) == rule_refusals[0] + more
                return
    assert not rule_refusals
    assert result.missing_files == tuple(expected_missing)
    if (references, found) == (
        ["3001.dat", "nope.dat", "nope.dat"],
        {0},
    ):  # positive control
        assert result.missing_files == ("nope.dat",)


# ======================================================================
# setup_cli -> library/add-on on disk -> render / bom / blender_script
# ======================================================================


def _zip_dir(root: Path, prefix: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(prefix, "")
        for path in sorted(root.rglob("*")):
            rel = path.relative_to(root).as_posix()
            if path.is_dir():
                zf.writestr(f"{prefix}{rel}/", "")
            else:
                zf.writestr(f"{prefix}{rel}", path.read_bytes())
    return buf.getvalue()


class Network:
    """`urlopen` double: serves `payloads[url]`, records every URL asked."""

    def __init__(self, payloads):
        self.payloads, self.asked = payloads, []

    def urlopen(self, req, *args, **kwargs):
        url = str(getattr(req, "full_url", req))
        self.asked.append(url)
        return io.BytesIO(self.payloads[url])

    def patch(self):
        return mock.patch.object(setup_cli.urllib.request, "urlopen", self.urlopen)


def _tree(root: Path) -> dict[str, bytes | None]:
    return {
        p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
        for p in sorted(root.rglob("*"))
    }


LIBRARY_ZIP = _zip_dir(FIXTURE_LIBRARY, "ldraw/")


def test_an_installed_library_answers_every_query_like_its_source(
    tmp_path, monkeypatch, capsys
):
    """setup_cli writes complete.zip; render.ldraw_library_dir finds it; the
    MCP query tools answer from it exactly as from the folder it was zipped
    from. Installing again is a no-op without --force and the same tree with."""
    dest = tmp_path / "home" / ".ldraw"
    net = Network({setup_cli.LDRAW_LIBRARY_URL: LIBRARY_ZIP})
    with net.patch():
        assert setup_cli.install_ldraw_library(dest) is True
    assert net.asked == [setup_cli.LDRAW_LIBRARY_URL]
    assert _tree(dest) == _tree(FIXTURE_LIBRARY)

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(dest))
    assert ldraw_render.ldraw_library_dir() == dest
    model = line(4, "3001.dat") + "\n" + line(999, "9999.dat") + "\n"
    installed = (
        server.search_parts("brick", 200),
        server.lookup_color("red"),
        server.bill_of_materials(ldr=model),
    )
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    source = (
        server.search_parts("brick", 200),
        server.lookup_color("red"),
        server.bill_of_materials(ldr=model),
    )
    assert installed[:2] == source[:2]
    assert {**installed[2], "library": None} == {**source[2], "library": None}
    assert installed[2]["rows"][0]["description"] == "Brick  2 x  4"  # positive control
    assert installed[2]["parts_not_in_library"] == ["9999.dat"]
    assert installed[2]["unknown_color_codes"] == [999]

    with net.patch():
        assert setup_cli.install_ldraw_library(dest) is True  # present: skipped
        assert net.asked == [setup_cli.LDRAW_LIBRARY_URL]
        assert setup_cli.install_ldraw_library(dest, force=True) is True
        assert net.asked == [setup_cli.LDRAW_LIBRARY_URL] * 2
    assert _tree(dest) == _tree(FIXTURE_LIBRARY)


@pytest.mark.xfail(
    strict=True,
    raises=bom.LDrawLibraryError,
    reason="setup_cli.install_ldraw_library calls a folder with parts/ but no LDConfig.ldr present and skips it; lookup_color/bill_of_materials refuse that library and tell the user to run ldraw-mcp-setup",
)
def test_a_library_setup_calls_present_answers_colour_queries(tmp_path, capsys):
    net = Network({setup_cli.LDRAW_LIBRARY_URL: LIBRARY_ZIP})
    # positive control: a fresh install answers
    fresh = tmp_path / "fresh"
    with net.patch():
        assert setup_cli.install_ldraw_library(fresh) is True
    assert bom.lookup_colour("4", fresh)["matches"][0]["name"] == "Red"
    # an install interrupted after parts/ was written
    partial = tmp_path / "partial"
    shutil.copytree(FIXTURE_LIBRARY / "parts", partial / "parts")
    with net.patch():
        assert setup_cli.install_ldraw_library(partial) is True
    assert bom.lookup_colour("4", partial)["matches"][0]["name"] == "Red"


ADDON_RELEASE = {
    "assets": [
        {"name": "importldraw.zip", "browser_download_url": "https://x/importldraw.zip"}
    ]
}


def _addon_zip(top: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(f"{top}__init__.py", "# addon\n")
        zf.writestr(f"{top}loadldraw/__init__.py", "")
        zf.writestr(f"{top}loadldraw/loadldraw.py", "class FileSystem: ...\n")
    return buf.getvalue()


def _addon_network(top: str) -> Network:
    return Network(
        {
            setup_cli.IMPORTLDRAW_LATEST_API: json.dumps(ADDON_RELEASE).encode(),
            "https://x/importldraw.zip": _addon_zip(top),
        }
    )


def _enables(script, addon_dir: Path):
    """blender_script.enable_addon against addon_utils.enable that, like
    Blender, finds an add-on only as a package folder in its addons dir."""

    def enable(name, **kwargs):
        return (
            types.ModuleType(name)
            if (addon_dir / name / "__init__.py").is_file()
            else None
        )

    with mock.patch.dict(sys.modules, {"addon_utils": mock.Mock(enable=enable)}):
        try:
            return script.enable_addon().__name__
        except RuntimeError:
            return None


@prop(20)
@given(
    st.sampled_from(
        [
            "",
            "io_scene_importldraw/",
            "ImportLDraw-1.2.3/io_scene_importldraw/",
            "addon/",
        ]
    ),
    st.integers(1, 3),
)
def test_an_installed_addon_is_one_blender_script_enables_in_every_dir(top, n_dirs):
    with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
        script = blender_fake.load(mp)
        dirs = [Path(td) / f"{v}.0" / "scripts" / "addons" for v in range(n_dirs)]
        assert all(
            _enables(script, d) is None for d in dirs
        )  # positive control: none yet
        net = _addon_network(top)
        with net.patch(), contextlib.redirect_stdout(io.StringIO()):
            assert setup_cli.install_importldraw_addon(dirs) is True
        assert [_enables(script, d) for d in dirs] == ["io_scene_importldraw"] * n_dirs
        with net.patch(), contextlib.redirect_stdout(io.StringIO()):
            before = [_tree(d) for d in dirs]
            assert setup_cli.install_importldraw_addon(dirs) is True  # idempotent
            assert [_tree(d) for d in dirs] == before
        assert len(net.asked) == 2  # the second call asked nothing


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli.install_importldraw_addon skips EVERY addons dir when ANY already holds the add-on, so a newly installed Blender version never gets it",
)
def test_setup_installs_the_addon_into_a_new_blender_version_beside_an_old_one(
    tmp_path, monkeypatch
):
    script = blender_fake.load(monkeypatch)
    old, new = (tmp_path / v / "scripts" / "addons" for v in ("4.1", "4.2"))
    # positive control: the first setup installs into the one version there is
    with (
        _addon_network("io_scene_importldraw/").patch(),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        assert setup_cli.install_importldraw_addon([old]) is True
    assert _enables(script, old) == "io_scene_importldraw"
    # Blender 4.2 is installed and run once (creating its config dir), then
    # ldraw-mcp-setup is run again, as the README says to.
    new.mkdir(parents=True)
    with (
        _addon_network("io_scene_importldraw/").patch(),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        assert setup_cli.install_importldraw_addon([old, new]) is True
    assert _enables(script, new) == "io_scene_importldraw"
