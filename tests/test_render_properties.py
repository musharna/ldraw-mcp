"""Property tests for render.py's main invariants.

- What render_ldraw_report puts on Blender's command line is read back by the
  render script's own parser (blender_script.parse_args, loaded against
  blender_fake) as exactly the model, library, samples, resolution and
  azimuths that were asked for, for any model name and any accepted azimuths.
- _read_report finds the one report line among any other output and returns
  it whole; on any output at all it returns a report or None, or refuses with
  LDrawRenderError, never another exception.
- _frame_spread is the largest per-channel range of the frame's RGB values.
- _stitch places every view side by side, vertically centred, on white.
- The two lookups answer a path or None, or refuse with LDrawRenderError, for
  any value of their variable; `~/x` in LDRAW_LIBRARY_PATH is $HOME/x.

Nothing here starts Blender: `subprocess.run` is replaced by a double that
writes one view per azimuth (the real subprocess is driven in
test_render_review_1215.py). Every folder is a fresh temporary directory.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from fractions import Fraction
from pathlib import Path
from unittest import mock

import blender_fake
import numpy
import pytest
from blender_fake import FakeBlender
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from PIL import Image

from ldraw_mcp import render as ldraw_render

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


def fuzz(examples: int):
    """Same examples on every run; no deadline, since a slow CI host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[
            HealthCheck.too_slow,
            HealthCheck.function_scoped_fixture,
        ],
    )


# ----------------------------------------------------------- the command line

# A file name: any characters but `/` and NUL, at most 40 of them (160 bytes
# of UTF-8, under NAME_MAX), never `.` or `..`.
_NAMES = (
    st.text(
        st.characters(blacklist_characters="/\x00", blacklist_categories=("Cs",)),
        min_size=1,
        max_size=40,
    )
    .filter(lambda n: n not in (".", ".."))
    .filter(lambda n: len(n.encode()) <= 255)
)
_AZIMUTH = st.one_of(
    st.floats(-1e300, 1e300),
    st.integers(-(10**300), 10**300),
    st.builds(Fraction, st.integers(-(10**6), 10**6), st.integers(1, 10**6)),
)


@pytest.fixture
def script(monkeypatch):
    """blender_script, imported against a fake Blender, for its parse_args."""
    fake = FakeBlender(monkeypatch)
    return blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )


def _blender_run(cmd, **kwargs):
    prefix = cmd[cmd.index("--out") + 1]
    (azimuths,) = [a for a in cmd if a.startswith("--azimuths=")]
    for i in range(len(azimuths.split(","))):
        Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
    report = ldraw_render.REPORT_PREFIX + '{"missing": [], "refused": []}\n'
    return subprocess.CompletedProcess(cmd, 0, report, "")


@fuzz(150)
@given(
    name=_NAMES,
    library=_NAMES,
    azimuths=st.lists(_AZIMUTH, min_size=1, max_size=ldraw_render.MAX_VIEWS),
    samples=st.integers(1, 4),
    resolution=st.integers(ldraw_render.MIN_RESOLUTION, 64),
)
@example(name="-m.ldr", library="--lib", azimuths=[Fraction(1, 3)], samples=1,
         resolution=32)  # fmt: skip
def test_the_script_reads_back_exactly_what_was_asked_for(
    script, name, library, azimuths, samples, resolution
):
    seen = []

    def run(cmd, **kwargs):
        seen.append(cmd)
        return _blender_run(cmd, **kwargs)

    with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
        mp.chdir(td)
        Path(name).write_text(BRICK)
        lib = Path(td) / ("lib-" + library)
        (lib / "parts").mkdir(parents=True)
        mp.setattr(ldraw_render, "find_blender", lambda: "/fake/blender")
        mp.setattr(ldraw_render, "ldraw_library_dir", lambda: lib)
        mp.setattr(ldraw_render.subprocess, "run", run)
        mp.delenv("LDRAW_MCP_DISABLE", raising=False)

        ldraw_render.render_ldraw_report(
            name, str(Path(td) / "out.png"), azimuths=azimuths, samples=samples,
            resolution=resolution,
        )  # fmt: skip

        (cmd,) = seen
        mp.setattr(sys, "argv", cmd)
        args = script.parse_args()
        assert Path(args.ldr).read_text() == BRICK
        assert Path(args.ldr) == Path.cwd() / name
        assert Path(args.ldraw_dir) == lib
        assert (args.samples, args.resolution) == (samples, resolution)
        # parse_args reads --azimuths into the list of floats the script
        # renders; consumed as returned, never re-split.
        assert args.azimuths == [float(a) for a in azimuths]


# --------------------------------------------------------------- the report

_LOG_LINE = st.text(max_size=40).filter(lambda s: ldraw_render.REPORT_PREFIX not in s)


@fuzz(200)
@given(
    before=st.lists(_LOG_LINE, max_size=4),
    after=st.lists(_LOG_LINE, max_size=4),
    missing=st.lists(st.text(max_size=20), max_size=4),
    refused=st.lists(st.text(max_size=20), max_size=4),
)
def test_the_one_report_line_is_read_back_whole_from_any_log(
    before, after, missing, refused
):
    # json.dumps as blender_script prints it: ASCII, so it stays one line.
    line = ldraw_render.REPORT_PREFIX + json.dumps(
        {"missing": missing, "refused": refused}
    )
    # Log lines may hold any line break splitlines() honours (\r, \x0b, \x1c,
    #  , ...); none of them is inside the ASCII report line.
    output = "\n".join([*before, line, *after])
    assert ldraw_render._read_report(output) == {
        "missing": missing,
        "refused": refused,
    }


@fuzz(300)
@given(
    st.one_of(
        st.binary(max_size=200).map(lambda b: b.decode("utf-8", "replace")),
        st.lists(
            st.one_of(
                st.text(max_size=30),
                st.text(max_size=30).map(lambda t: ldraw_render.REPORT_PREFIX + t),
            ),
            max_size=4,
        ).map("\n".join),
    )
)
@example("")
@example('LDRAW_MCP_REPORT {"missing": [], "refused": []}')
def test_any_output_is_a_report_none_or_a_named_refusal(output):
    try:
        report = ldraw_render._read_report(output)
    except ldraw_render.LDrawRenderError as exc:
        assert str(exc)
        return
    if report is not None:
        assert sorted(report) == ["missing", "refused"]
        assert all(isinstance(x, str) for v in report.values() for x in v)


# ------------------------------------------------------------- the pictures

_SIZE = st.integers(1, 12)
_COLOUR = st.tuples(*[st.integers(0, 255)] * 3)


@fuzz(100)
@given(
    width=_SIZE,
    height=_SIZE,
    pixels=st.data(),
    mode=st.sampled_from(["RGB", "RGBA", "L", "P"]),
)
def test_frame_spread_is_the_largest_channel_range(width, height, pixels, mode):
    colours = pixels.draw(
        st.lists(_COLOUR, min_size=width * height, max_size=width * height)
    )
    im = Image.new("RGB", (width, height))
    im.putdata(colours)
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "v.png"
        im.convert(mode).save(path)
        with Image.open(path) as saved:
            rgb = numpy.asarray(saved.convert("RGB"), dtype=int)
        expected = int((rgb.max(axis=(0, 1)) - rgb.min(axis=(0, 1))).max())
        assert ldraw_render._frame_spread(path) == expected


@fuzz(60)
@given(st.lists(st.tuples(_SIZE, _SIZE, _COLOUR), min_size=1, max_size=4))
def test_stitch_puts_each_view_side_by_side_centred_on_white(views):
    with tempfile.TemporaryDirectory() as td:
        paths = []
        for i, (w, h, colour) in enumerate(views):
            paths.append(Path(td) / f"v{i}.png")
            Image.new("RGB", (w, h), colour).save(paths[-1])
        out = str(Path(td) / "out.png")
        ldraw_render._stitch(paths, out)
        with Image.open(out) as stitched:
            height = max(h for _, h, _ in views)
            assert stitched.size == (sum(w for w, _, _ in views), height)
            x = 0
            for w, h, colour in views:
                top = (height - h) // 2
                for xx in range(x, x + w):
                    column = [stitched.getpixel((xx, y)) for y in range(height)]
                    want = [
                        colour if top <= y < top + h else (255, 255, 255)
                        for y in range(height)
                    ]
                    assert column == want
                x += w


# ---------------------------------------------------------------- the lookups

_VALUES = st.one_of(
    st.text(st.characters(blacklist_characters="\x00", blacklist_categories=("Cs",)),
            max_size=300),
    st.sampled_from(["~", "~/", "~/lib", "~nobody-ldraw-mcp/x", "-x", "x" * 300]),
)  # fmt: skip


@fuzz(150)
@given(value=_VALUES, var=st.sampled_from(["LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH"]))
@example(value="x" * 300, var="LDRAW_MCP_BLENDER")
@example(value="~nobody-ldraw-mcp/x", var="LDRAW_LIBRARY_PATH")
def test_a_lookup_answers_or_refuses_by_name_for_any_value(value, var):
    with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
        mp.chdir(td)
        mp.setenv("HOME", td)
        mp.setenv("PATH", "")
        mp.delenv("LDRAW_MCP_BLENDER", raising=False)
        mp.delenv("LDRAW_LIBRARY_PATH", raising=False)
        mp.setenv(var, value)
        lookup = {
            "LDRAW_MCP_BLENDER": ldraw_render.find_blender,
            "LDRAW_LIBRARY_PATH": ldraw_render.ldraw_library_dir,
        }[var]
        try:
            found = lookup()
        except ldraw_render.LDrawRenderError as exc:
            assert str(exc).startswith(f"{var} is set to {value!r}, which ")
            return
        # Accepted: the value was empty (unset), or names what it should.
        if value == "":
            assert found is None or "/usr/share/ldraw" in str(found)
        elif var == "LDRAW_MCP_BLENDER":
            # As given, but a leading ~ expanded as the library's is.
            given = str(Path(value).expanduser()) if value.startswith("~") else value
            assert found == given and Path(found).exists()
        else:
            assert found == Path(value).expanduser()
            assert (found / "parts").is_dir()


@fuzz(60)
@given(_NAMES)
def test_tilde_in_the_library_path_is_the_home_folder(name):
    with tempfile.TemporaryDirectory() as td, pytest.MonkeyPatch.context() as mp:
        home = Path(td)
        (home / name / "parts").mkdir(parents=True)
        mp.setenv("HOME", str(home))
        mp.setenv("LDRAW_LIBRARY_PATH", "~/" + name)
        assert ldraw_render.ldraw_library_dir() == home / name
        # The variable read literally names nothing (no `~` folder here).
        mp.chdir(td)
        assert not (Path("~") / name).exists()


def test_os_environ_cannot_hold_a_nul_so_the_lookups_need_not_refuse_one():
    """Why _VALUES never holds NUL: the environment refuses it first."""
    with pytest.raises(ValueError, match="embedded null byte"):
        os.environ["LDRAW_LIBRARY_PATH"] = "a\x00b"
    with mock.patch.dict(os.environ, {"LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY)}):
        assert ldraw_render.ldraw_library_dir() == FIXTURE_LIBRARY
