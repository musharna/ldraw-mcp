"""Numerics audit, 2026-12-15: every numeric computation, asserted on exact values.

What a number goes through on its way from the caller to a pixel or a row:

- the render request: resolution, samples and azimuths are checked in
  `render.check_render_request` (a product against a budget), written into
  Blender's argv with `str()`, and read back by `blender_script.main` with
  `int()` / `float()`; the camera distance is `framing_distance`;
- the rendered frames: `render._frame_spread` against BLANK_FRAME_MAX_SPREAD,
  then `_stitch`;
- the parts list: colour tokens through `bom.parse_colour_code` and
  `direct_colour_rgb`, quantities summed per sub-model and multiplied up.

Tests marked `xfail(strict=True)` reproduce a bug present today; each runs its
positive control first, so it fails only on the bug it names.

Every Blender here is a real executable run by the real `subprocess.run`: a
Python stand-in that writes one view per azimuth, records its argv and prints
a well-formed report. What `blender_script.main` makes of that argv is decided
by running the real `main` against `blender_fake.FakeBlender`. Nothing is
installed and nothing touches the network.
"""

import asyncio
import json
import math
import sys
from fractions import Fraction
from pathlib import Path

import blender_fake
import numpy as np
import pytest
from blender_fake import FakeBlender, Matrix, obj
from mcp.client import Client
from PIL import Image

from ldraw_mcp import bom, render, server

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
BUDGET_MESSAGE = (
    "resolution^2 x samples x views = {work} is over the render budget of "
    "134217728; lower one of them"
)

# ---------------------------------------------------------------- stand-in Blender

STAND_IN = """\
import json, shutil, sys
from pathlib import Path

me = Path(sys.argv[0])
plan = json.loads(me.with_suffix(".json").read_text())
with open(me.with_suffix(".argv"), "a") as runs:
    runs.write(json.dumps(sys.argv) + "\\n")
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
print('LDRAW_MCP_REPORT {"missing": [], "refused": []}', flush=True)
"""


def _blender(folder: Path, view: Path) -> Path:
    """A real executable that renders every view as a copy of `view`;
    `<it>.argv` holds the argv of each run, one JSON list per line."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    program.with_suffix(".json").write_text(json.dumps({"view": str(view)}))
    return program


def _runs(program: Path) -> list[list[str]]:
    log = program.with_suffix(".argv")
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _frame(path: Path, odd_pixel=None, base=(255, 255, 255)) -> Path:
    """A 64x64 RGBA frame of `base`, with one pixel of `odd_pixel` if given."""
    im = Image.new("RGBA", (64, 64), (*base, 255))
    if odd_pixel is not None:
        im.putpixel((10, 20), (*odd_pixel, 255))
    im.save(path)
    return path


@pytest.fixture
def stage(tmp_path, monkeypatch):
    """A model on disk, the fixture library, and a stand-in Blender whose
    views are a good (non-blank) frame unless the test swaps the view."""
    model = tmp_path / "model" / "m.ldr"
    model.parent.mkdir()
    model.write_text(BRICK)
    good = _frame(tmp_path / "good.png", odd_pixel=(0, 0, 0))
    blender = _blender(tmp_path / "bin", good)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    return {"model": model, "blender": blender, "out": tmp_path / "out.png"}


# ------------------------------------------------- the render script, in-process

# A box from (0, 2, 4) to (2, 6, 5): what the fake scene holds.
BOX = [(x, y, z) for x in (0.0, 2.0) for y in (2.0, 6.0) for z in (4.0, 5.0)]
LO, HI = (0.0, 2.0, 4.0), (2.0, 6.0, 5.0)
CENTER = (1.0, 4.0, 4.5)


def _script_reads(monkeypatch, argv: list[str]):
    """Run the real `blender_script.main` on the argv render.py gave Blender.

    Returns (each rendered view's camera location, the fake camera data, how
    the run ended: "returned" or the exception it raised)."""
    fake = FakeBlender(monkeypatch, meshes=[obj("MESH", Matrix(), box=BOX)])
    script = blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    monkeypatch.setattr(sys, "argv", argv)
    ended = "returned"
    try:
        script.main()
    except (ValueError, SystemExit, RuntimeError) as exc:
        ended = exc
    views = [j[2]["location"] for j in fake.journal if j[0] == "render"]
    return views, (fake.cameras[0] if fake.cameras else None), script, ended


def _camera_at(script, cam_data, azimuth_degrees: float, resolution: int):
    """Where main() should stand the camera for this azimuth, by its formula:
    the default 22 degree elevation, framing_distance for the box above."""
    d = script.framing_distance(LO, HI, cam_data, resolution, resolution)
    e, a = math.radians(22.0), math.radians(azimuth_degrees)
    return (
        CENTER[0] + d * math.cos(e) * math.cos(a),
        CENTER[1] + d * math.cos(e) * math.sin(a),
        CENTER[2] + d * math.sin(e),
    )


# ===================================================== azimuths across the argv


def test_float_azimuths_reach_the_render_script_bit_for_bit(stage, monkeypatch):
    """`str()` of a float is its shortest round-tripping repr, so the value
    Blender's `float()` reads back is the caller's value exactly. A format
    that rounds (`%g`, `:.6f`) would move 0.1 + 0.2 and 1/3 by a few ULPs or
    more and every camera with them; equality here is bitwise."""
    azimuths = [0.1 + 0.2, 1 / 3, -0.0, 5e-324, 359.99999999999994, np.float64(-60.1)]
    result = render.render_ldraw_report(
        str(stage["model"]), str(stage["out"]), azimuths=azimuths, samples=2,
        resolution=64,
    )  # fmt: skip
    assert result == render.RenderResult(str(stage["out"]), ())
    (argv,) = _runs(stage["blender"])
    assert argv[argv.index("--") + 1 :][4] == (
        "--azimuths=0.30000000000000004,0.3333333333333333,-0.0,5e-324,"
        "359.99999999999994,-60.1"
    )

    views, cam_data, script, ended = _script_reads(monkeypatch, argv)
    assert ended == "returned"
    assert views == [
        _camera_at(script, cam_data, float(a), 64) for a in azimuths
    ]  # exact, not approx
    # Negative control: the camera moves when the azimuth is rounded the way
    # `%g` would round it, so the equality above can fail on such an argv. (A
    # one-ULP change does not move the camera; the argv string above pins that.)
    assert _camera_at(script, cam_data, 1 / 3, 64) != _camera_at(
        script, cam_data, float(f"{1 / 3:g}"), 64
    )


@pytest.mark.xfail(
    strict=True,
    reason="check_render_request accepts a Fraction azimuth, but render.py "
    "writes it as str() = '1/2' and blender_script's float('1/2') raises "
    "inside Blender, so the render fails late instead of being refused",
)
def test_a_fraction_azimuth_is_refused_or_reaches_the_render_script_as_its_value(
    stage, monkeypatch
):
    # Positive control: the same angle as a float renders, and the render
    # script reads it back as 0.5 degrees.
    render.render_ldraw_report(
        str(stage["model"]), str(stage["out"]), azimuths=[0.5, 120.0],
        samples=2, resolution=64,
    )  # fmt: skip
    (float_argv,) = _runs(stage["blender"])
    views, cam_data, script, ended = _script_reads(monkeypatch, float_argv)
    assert ended == "returned"
    assert views == [_camera_at(script, cam_data, a, 64) for a in (0.5, 120.0)]

    # The bug: Fraction is a numbers.Real, passes check_render_request (whose
    # comment names Fraction), and goes into argv as "1/2". Either a refusal
    # before Blender starts or an argv Blender can read is a fix.
    try:
        render.render_ldraw_report(
            str(stage["model"]), str(stage["out"]),
            azimuths=[Fraction(1, 2), 120.0], samples=2, resolution=64,
        )  # fmt: skip
    except ValueError:
        assert len(_runs(stage["blender"])) == 1, "refused, but after Blender ran"
        return
    fraction_argv = _runs(stage["blender"])[1]
    views, cam_data, script, ended = _script_reads(monkeypatch, fraction_argv)
    assert ended == "returned", (
        "the render script could not read the argv render.py built "
        f"({[a for a in fraction_argv if a.startswith('--azimuths=')]}): {ended!r}"
    )
    assert views == [_camera_at(script, cam_data, a, 64) for a in (0.5, 120.0)]


# ============================================== the work budget, fixed-width ints


@pytest.mark.filterwarnings("ignore:overflow encountered:RuntimeWarning")
@pytest.mark.parametrize(
    ("dtype", "resolution", "samples", "work"),
    [
        # 2048^2 x 1024 = 2**32: int32 wraps it to 0
        (np.int32, 2048, 1024, 2**32),
        # 2048^2 = 2**22: int16 wraps it to 0 before samples multiply in
        (np.int16, 2048, 64, 2**28),
    ],
    ids=["int32", "int16"],
)
@pytest.mark.xfail(
    strict=True,
    reason="check_render_request multiplies resolution^2 x samples in the "
    "caller's integer type, so numpy int32/int16 values it accepts as "
    "integers wrap to 0 and an over-budget render starts Blender",
)
def test_a_fixed_width_integer_request_over_the_budget_is_refused_before_blender(
    stage, dtype, resolution, samples, work
):
    # Positive controls: the same request in Python ints is refused by its
    # true work; an in-budget request in the same dtype renders.
    with pytest.raises(ValueError) as caught:
        render.check_render_request([0.0], samples, resolution)
    assert str(caught.value) == BUDGET_MESSAGE.format(work=work)
    assert render.check_render_request([0.0], dtype(64), dtype(64)) is None
    rendered = render.render_ldraw(
        str(stage["model"]), str(stage["out"]), azimuths=[0.0],
        samples=dtype(8), resolution=dtype(64),
    )  # fmt: skip
    assert rendered == str(stage["out"])
    assert len(_runs(stage["blender"])) == 1

    # The bug: the same over-budget request in a fixed-width numpy integer.
    with pytest.raises(ValueError):
        render.render_ldraw(
            str(stage["model"]), str(stage["out"]), azimuths=[0.0],
            samples=dtype(samples), resolution=dtype(resolution),
        )  # fmt: skip
    assert len(_runs(stage["blender"])) == 1, "Blender ran an over-budget render"


def test_numpy_int64_and_python_ints_meet_the_budget_at_the_same_boundary():
    """int64 holds every product the bounds allow (at most 2**35), so it must
    agree with Python ints exactly at the budget and one step past it."""
    for to in (int, np.int64):
        assert render.check_render_request([0.0, 1.0], to(16), to(2048)) is None
        with pytest.raises(ValueError) as caught:
            render.check_render_request([0.0, 1.0], to(17), to(2048))
        assert str(caught.value) == BUDGET_MESSAGE.format(work=2048 * 2048 * 17 * 2)


# ====================================================== framing_distance


@pytest.mark.parametrize(
    ("res", "sin_half_narrow"),
    [
        # tan(45 deg) = 1 on a square frame: the half-angle is 45 deg
        ((800, 800), 1 / math.sqrt(2)),
        # 2:1 frame: tan(half_narrow) = 1 x 1/2, so sin = 1/sqrt(5)
        ((1600, 800), 1 / math.sqrt(5)),
        ((800, 1600), 1 / math.sqrt(5)),
    ],
    ids=["square", "wide", "tall"],
)
def test_framing_distance_fits_the_bounding_sphere_in_the_narrower_half_angle(
    monkeypatch, res, sin_half_narrow
):
    script = blender_fake.load(monkeypatch)
    cam = type("Cam", (), {"angle": math.pi / 2})()
    # box (0,0,0)-(2,2,1): diagonal 3, sphere radius 1.5
    d = script.framing_distance((0.0, 0.0, 0.0), (2.0, 2.0, 1.0), cam, *res)
    assert d == pytest.approx(1.1 * 1.5 / sin_half_narrow, rel=1e-15)
    # The sphere's angular radius is the narrow half-angle shrunk by the margin.
    assert 1.5 / d == pytest.approx(sin_half_narrow / 1.1, rel=1e-15)
    # Negative control: framing by the wide half-angle would stand closer on a
    # non-square frame, which is the cut-off this guards against.
    wide = 1.1 * 1.5 / math.sin(math.pi / 4)
    assert (d > wide) == (res[0] != res[1])


# ====================================================== blank frames and stitching


@pytest.mark.parametrize(
    ("odd_pixel", "spread"),
    [
        ((231, 255, 255), 24),  # the threshold itself: blank
        ((255, 255, 230), 25),  # one more, in a different channel: drawn
    ],
    ids=["spread-24", "spread-25"],
)
def test_the_blank_frame_threshold_is_inclusive_and_per_channel(
    stage, tmp_path, odd_pixel, spread
):
    view = _frame(tmp_path / "view.png", odd_pixel=odd_pixel)
    assert render._frame_spread(view) == spread
    stage["blender"].with_suffix(".json").write_text(json.dumps({"view": str(view)}))
    request = {"azimuths": [0.0, 180.0], "samples": 2, "resolution": 64}
    if spread <= render.BLANK_FRAME_MAX_SPREAD:
        with pytest.raises(render.LDrawRenderError) as caught:
            render.render_ldraw(str(stage["model"]), str(stage["out"]), **request)
        assert str(caught.value) == (
            "blender exited 0 but 2 of 2 view(s) rendered blank -- no visible "
            "geometry. The model may be empty, hidden, or outside the camera "
            "frustum."
        )
        assert not stage["out"].exists()
    else:
        assert render.render_ldraw(
            str(stage["model"]), str(stage["out"]), **request
        ) == str(stage["out"])
        with Image.open(stage["out"]) as stitched:
            assert stitched.size == (128, 64)
            assert stitched.mode == "RGB"
            # the odd pixel at (10, 20) in each view, the second offset by 64
            assert stitched.getpixel((10, 20)) == odd_pixel
            assert stitched.getpixel((74, 20)) == odd_pixel
            assert stitched.getpixel((11, 20)) == (255, 255, 255)


def test_frame_spread_is_the_largest_channel_range_not_a_pixel_count(tmp_path):
    uniform = _frame(tmp_path / "grey.png", base=(128, 64, 200))
    assert render._frame_spread(uniform) == 0
    # one pixel of pure black on white: the full range, in all three channels
    assert render._frame_spread(_frame(tmp_path / "dot.png", (0, 0, 0))) == 255
    # grey L-mode frame: converted to RGB, its one range is the answer
    im = Image.new("L", (8, 8), 100)
    im.putpixel((0, 0), 103)
    im.save(tmp_path / "l.png")
    assert render._frame_spread(tmp_path / "l.png") == 3


def test_stitch_centres_a_shorter_view_by_floor_division(tmp_path):
    tall = Image.new("RGB", (4, 7), (0, 0, 0))
    short = Image.new("RGB", (3, 4), (10, 20, 30))
    tall.save(tmp_path / "a.png")
    short.save(tmp_path / "b.png")
    render._stitch([tmp_path / "a.png", tmp_path / "b.png"], str(tmp_path / "s.png"))
    with Image.open(tmp_path / "s.png") as s:
        assert s.size == (7, 7)
        # (7 - 4) // 2 = 1: rows 1..4 hold the short view, rows 0, 5, 6 are white
        column = [s.getpixel((5, y)) for y in range(7)]
    assert column == [(255, 255, 255)] + [(10, 20, 30)] * 4 + [(255, 255, 255)] * 2


# ====================================================== colour codes


@pytest.mark.parametrize(
    ("token", "code", "rgb"),
    [
        ("0x2000000", 0x2000000, "#000000"),
        ("0x2FFFFFF", 0x2FFFFFF, "#FFFFFF"),
        ("0X2aBcDeF", 0x2ABCDEF, "#ABCDEF"),
        # the same number written in decimal is the same direct colour
        ("33554432", 0x2000000, "#000000"),
    ],
)
def test_direct_colours_at_both_ends_of_the_range_keep_their_rgb_exactly(
    token, code, rgb
):
    result = bom.bill_of_materials(
        text=f"1 {token} 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n", library=FIXTURE_LIBRARY
    )
    (row,) = result["rows"]
    assert (row["color_code"], row["color_name"], row["color_rgb"]) == (code, None, rgb)
    assert row["color_known"] is True
    assert result["unknown_color_codes"] == []


@pytest.mark.parametrize("code", [0x1FFFFFF, 0x3000000])
def test_codes_one_past_the_direct_range_are_unknown_not_direct(code):
    assert bom.direct_colour_rgb(code) is None
    assert bom.direct_colour_rgb(code + (1 if code < 0x2000000 else -1)) is not None
    result = bom.bill_of_materials(
        text=f"1 {hex(code)} 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n",
        library=FIXTURE_LIBRARY,
    )
    (row,) = result["rows"]
    assert (row["color_code"], row["color_rgb"], row["color_known"]) == (
        code,
        None,
        False,
    )
    assert result["unknown_color_codes"] == [code]


@pytest.mark.parametrize(
    "token",
    ["1_6", "١٦", "0x2_FF_00_00"],
    ids=["underscore", "arabic-indic-digits", "hex-underscores"],
)
@pytest.mark.xfail(
    strict=True,
    reason="parse_colour_code uses int(), which also takes digit-group "
    "underscores and non-ASCII digits, so '1_6' or Arabic-Indic '16' is read "
    "as colour 16 instead of refused as neither a code nor 0x2RRGGBB",
)
def test_a_colour_token_outside_the_ldraw_grammar_is_refused_by_name(token):
    # Positive controls: a decimal code and a direct colour are read, and a
    # token that is no integer at all is refused with this message.
    assert bom.parse_colour_code("16") == 16
    assert bom.parse_colour_code("0x2FF0000") == 0x2FF0000
    with pytest.raises(bom.LDrawModelError) as caught:
        bom.bill_of_materials(text="1 1.6 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    assert str(caught.value) == (
        "inline.ldr:1: colour '1.6' is neither a code nor 0x2RRGGBB"
    )

    with pytest.raises(bom.LDrawModelError) as caught:
        bom.bill_of_materials(text=f"1 {token} 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    assert str(caught.value) == (
        f"inline.ldr:1: colour {token!r} is neither a code nor 0x2RRGGBB"
    )


def test_colour_name_matches_rank_by_code_as_a_number_not_as_text():
    result = bom.lookup_colour("medium blue", FIXTURE_LIBRARY)
    codes = [m["code"] for m in result["matches"]]
    # The exact name first, then every other match by numeric code.
    assert codes[0] == 73
    assert codes[1:] == sorted(codes[1:])
    blue = [m["code"] for m in bom.lookup_colour("blue", FIXTURE_LIBRARY)["matches"]]
    assert blue[0] == 1
    assert blue[1:] == sorted(blue[1:])
    # Negative control: as strings these codes would order differently, so the
    # check above can tell the two orders apart.
    assert sorted(blue[1:]) != sorted(blue[1:], key=str)


# ====================================================== quantities


DEPTH = 60  # sub-models nested 60 deep, under MAX_SUBMODEL_DEPTH (64)


def _nested_mpd(depth: int) -> str:
    """main -> 3 x s1 (colour 4) -> 3 x s2 (16) -> ... -> s<depth>.

    main and every s<i> under the last hold one a.dat in colour 16; the last
    holds b.dat in 16 and c.dat in 2."""

    def ref(colour, name):
        return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"

    lines = ["0 FILE main.ldr", *[ref(4, "s1.ldr")] * 3, ref(16, "a.dat")]
    for i in range(1, depth):
        lines += [f"0 FILE s{i}.ldr", *[ref(16, f"s{i + 1}.ldr")] * 3, ref(16, "a.dat")]
    lines += [f"0 FILE s{depth}.ldr", ref(16, "b.dat"), ref(2, "c.dat")]
    return "\n".join(lines) + "\n"


def _expected_nested(depth: int) -> dict:
    # s<i> is instanced 3**i times; a.dat in s1..s<depth-1> inherits main's 4.
    return {
        ("a.dat", 16): 1,
        ("a.dat", 4): (3**depth - 3) // 2,  # 3 + 9 + ... + 3**(depth-1)
        ("b.dat", 4): 3**depth,
        ("c.dat", 2): 3**depth,
    }


def test_quantities_multiplied_through_sixty_levels_are_exact_integers():
    """3**60 is about 4.2e28: past 2**53, where a float accumulator would
    start dropping units, and past int64. Every count must be exact."""
    result = bom.bill_of_materials(text=_nested_mpd(DEPTH))
    got = {(r["part"], r["color_code"]): r["quantity"] for r in result["rows"]}
    expected = _expected_nested(DEPTH)
    assert got == expected
    assert all(type(r["quantity"]) is int for r in result["rows"])
    assert result["total_parts"] == sum(expected.values())
    assert result["total_parts"] == 1 + (3**DEPTH - 3) // 2 + 2 * 3**DEPTH
    # Negative control: the same sum in floats is wrong at this size.
    assert int(float(3**DEPTH) + 1.0) != 3**DEPTH + 1


def test_exact_quantities_survive_the_mcp_boundary(monkeypatch):
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("HOME", "/nonexistent-home-for-ldraw-mcp-tests")

    async def go(args):
        async with Client(server.mcp) as client:
            return await client.call_tool("bill_of_materials", args)

    result = asyncio.run(go({"ldr": _nested_mpd(DEPTH)}))
    assert not result.is_error, result.content
    data = result.structured_content
    got = {(r["part"], r["color_code"]): r["quantity"] for r in data["rows"]}
    assert got == _expected_nested(DEPTH)
    assert data["total_parts"] == sum(_expected_nested(DEPTH).values())
    # Positive control that the tool can refuse on this path: a malformed line.
    bad = asyncio.run(go({"ldr": "1 4 0 0 0 3001.dat\n"}))
    assert bad.is_error
    assert [b.text for b in bad.content] == [
        (
            "Error executing tool bill_of_materials: "
            "inline.ldr:1: type-1 line has 6 fields, needs 15"
        )
    ]
