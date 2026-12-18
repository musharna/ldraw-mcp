"""Boundary audit of every public entry point: zero, one, the maximum and one
past it, empty and whitespace-only input, very long strings, NaN/inf and
integers past what `str()` and `float()` can hold.

Each test compares whole values and holds a positive control beside each
refusal, so a harness that refuses everything cannot pass.

The tests marked `xfail(strict=True)` reproduce a bug that is still in the
source (this audit edits no source module). Each states the bug in its reason.
The assertion that the bug breaks raises `Bug`, and the xfail names
`raises=Bug`: if anything else in such a test fails, a positive control or the
harness, pytest reports a real failure, not an expected one. So each xfail
fails for its stated reason only, and turns into an XPASS failure the day the
bug is fixed.

No network: every download is a fake `urlopen`. No real Blender: the render
tests use a subprocess spy, a stand-in program, or `blender_script.main`
in-process against `tests/blender_fake.py`. Every file lives under tmp_path.
"""

import asyncio
import io
import sys
import zipfile
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client

from ldraw_mcp import bom, setup_cli
from ldraw_mcp import render as ldraw_render
from ldraw_mcp.server import mcp

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
HUGE = 10**5000  # past the 4300 digits str() of an int allows


class Bug(AssertionError):
    """The assertion a known bug breaks; the only failure an xfail accepts."""


def bug_unless(condition, message):
    if not condition:
        raise Bug(message)


async def _acall(name, args):
    async with Client(mcp) as client:
        return await client.call_tool(name, args)


def _call(name, args):
    return asyncio.run(_acall(name, args))


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _refusal(tool, message):
    """What the client reads for a refusal that reached it intact."""
    return f"Error executing tool {tool}: {message}"


@pytest.fixture
def spied_blender(monkeypatch):
    """An available renderer whose subprocess is a spy: it records the command
    and times out, so a refusal is told from a render by whether it ran."""
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", sys.executable)
    commands = []

    def spy(cmd, **kwargs):
        commands.append(cmd)
        raise ldraw_render.subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(ldraw_render.subprocess, "run", spy)
    return commands


def _azimuth_arg(cmd):
    (arg,) = [a for a in cmd if a.startswith("--azimuths=")]
    return arg[len("--azimuths=") :]


# ======================================================= render request edges


@pytest.mark.parametrize(
    ("azimuths", "samples", "resolution", "message"),
    [
        ([0.0], 1, 31, "resolution 31 is outside 32..2048"),
        ([0.0], 1, 2049, "resolution 2049 is outside 32..2048"),
        ([0.0], 1, 0, "resolution 0 is outside 32..2048"),
        ([0.0], 1, -1, "resolution -1 is outside 32..2048"),
        ([0.0], 0, 64, "samples 0 is outside 1..1024"),
        ([0.0], 1025, 64, "samples 1025 is outside 1..1024"),
        ([], 1, 64, "0 azimuths given; between 1 and 8 views are rendered"),
        ([0.0] * 9, 1, 64, "9 azimuths given; between 1 and 8 views are rendered"),
        (
            [0.0],
            33,
            2048,
            (
                "resolution^2 x samples x views = 138412032 is over the render "
                "budget of 134217728; lower one of them"
            ),
        ),
        ([float("nan")], 1, 64, "azimuth nan is not a finite number of degrees"),
        ([float("-inf")], 1, 64, "azimuth -inf is not a finite number of degrees"),
    ],
    ids=[
        "res-min-1",
        "res-max+1",
        "res-zero",
        "res-negative",
        "samples-zero",
        "samples-max+1",
        "views-zero",
        "views-max+1",
        "budget+1-step",
        "nan",
        "-inf",
    ],
)
def test_each_render_bound_accepts_its_edge_and_refuses_one_past_it(
    azimuths, samples, resolution, message
):
    # positive controls: every edge itself, and the budget exactly at 2**27
    for edge in (
        ([0.0], 1, 32),
        ([0.0], 1, 2048),
        ([0.0], 1024, 64),
        ([0.0] * 8, 1, 64),
        ([-0.0, 1e308, -1e308, 5e-324], 1, 64),
        ([0.0], 32, 2048),  # 2048^2 x 32 x 1 == 2**27, the budget itself
    ):
        assert ldraw_render.check_render_request(*edge) is None, edge
    assert 2048 * 2048 * 32 == ldraw_render.MAX_PIXEL_SAMPLES

    with pytest.raises(ValueError) as caught:
        ldraw_render.check_render_request(azimuths, samples, resolution)
    assert str(caught.value) == message


def test_azimuth_edges_reach_blender_as_text_it_parses_and_one_past_is_refused(
    spied_blender,
):
    """`-0`, the largest finite double and a subnormal go to Blender as text
    `float()` reads back to the same number; `1e309` is inf and is refused."""
    reached = _call(
        "render_ldraw_text",
        {"ldr": BRICK, "azimuths": "-0,1.7976931348623157e308,5e-324",
         "resolution": 32, "samples": 1},
    )  # fmt: skip
    assert _text(reached) == _refusal(
        "render_ldraw_text", "blender render timed out after 600s"
    )
    (cmd,) = spied_blender
    sent = _azimuth_arg(cmd)
    assert sent == "-0.0,1.7976931348623157e+308,5e-324"
    assert [float(a) for a in sent.split(",")] == [-0.0, 1.7976931348623157e308, 5e-324]

    refused = _call(
        "render_ldraw_text",
        {"ldr": BRICK, "azimuths": "0,1e309", "resolution": 32, "samples": 1},
    )
    assert _text(refused) == _refusal(
        "render_ldraw_text", "azimuth inf is not a finite number of degrees"
    )
    assert len(spied_blender) == 1, "refused, so Blender must not have started"


def test_an_empty_or_trailing_azimuth_is_refused_before_blender(spied_blender):
    # The refusal names the piece that is not a number (#122's wording).
    for azimuths, piece in (("", "''"), ("0,", "''"), (",", "''"), (" ", "' '")):
        refused = _call(
            "render_ldraw_text",
            {"ldr": BRICK, "azimuths": azimuths, "resolution": 32, "samples": 1},
        )
        assert refused.is_error, azimuths
        assert _text(refused) == _refusal(
            "render_ldraw_text",
            f"azimuth {piece} is not a number of degrees; give azimuths as "
            "comma-separated degrees, e.g. '-60,120'",
        ), azimuths
    assert spied_blender == []

    ok = _call(
        "render_ldraw_text",
        {"ldr": BRICK, "azimuths": " 0 , 90 ", "resolution": 32, "samples": 1},
    )
    assert _text(ok) == _refusal(
        "render_ldraw_text", "blender render timed out after 600s"
    )
    assert _azimuth_arg(spied_blender[0]) == "0.0,90.0"


def _views_blender_script_renders(monkeypatch, tmp_path, cmd):
    """Run the real blender_script.main, in-process against the fake Blender,
    on the argument list render.py built; the number of views it rendered, or
    the error it raised."""
    fake = blender_fake.FakeBlender(
        monkeypatch,
        meshes=[blender_fake.obj("MESH", blender_fake.Matrix())],
    )
    script = blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    monkeypatch.setattr(sys, "argv", ["blender", *cmd[1:]])
    try:
        script.main()
    except ValueError as exc:
        return exc
    return sum(1 for entry in fake.journal if entry[0] == "render")


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="render.check_render_request accepts a Fraction azimuth, but render.py "
    "sends str(Fraction(1, 2)) == '1/2' and Blender's float() cannot parse it",
)
def test_every_azimuth_check_render_request_accepts_is_one_blender_can_read(
    spied_blender, monkeypatch, tmp_path
):
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)

    def command_for(azimuths):
        spied_blender.clear()
        with pytest.raises(ldraw_render.LDrawRenderError):
            ldraw_render.render_ldraw_report(
                str(model), str(tmp_path / "o.png"), azimuths=azimuths,
                samples=1, resolution=32,
            )  # fmt: skip
        (cmd,) = spied_blender
        return cmd

    # positive control: float and int azimuths are rendered once each
    cmd = command_for([0.5, 90])
    assert _azimuth_arg(cmd) == "0.5,90"
    assert _views_blender_script_renders(monkeypatch, tmp_path, cmd) == 2

    # Either fix is right: refuse a Fraction up front, or send it as a float.
    try:
        ldraw_render.check_render_request([Fraction(1, 2)], 1, 32)
    except ValueError as exc:
        assert str(exc) != "", "refused before Blender, which is a fix"
        return
    cmd = command_for([Fraction(1, 2)])
    views = _views_blender_script_renders(monkeypatch, tmp_path, cmd)
    bug_unless(
        views == 1,
        f"--azimuths={_azimuth_arg(cmd)} made blender_script raise {views!r}",
    )


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="a resolution, samples or limit past 4300 digits is refused with "
    "Python's int-to-str limit error, naming neither the argument nor its bound",
)
@pytest.mark.parametrize(
    ("tool", "args", "normal", "named"),
    [
        (
            "render_ldraw_text",
            {"ldr": BRICK, "azimuths": "0", "samples": 1, "resolution": HUGE},
            ({"resolution": 2049}, "resolution 2049 is outside 32..2048"),
            "resolution",
        ),
        (
            "render_ldraw_text",
            {"ldr": BRICK, "azimuths": "0", "resolution": 32, "samples": HUGE},
            ({"samples": 1025}, "samples 1025 is outside 1..1024"),
            "samples",
        ),
        (
            "search_parts",
            {"query": "brick", "limit": HUGE},
            ({"limit": 201}, "limit must be between 1 and 200, got 201"),
            "limit",
        ),
    ],
    ids=["resolution", "samples", "limit"],
)
def test_an_integer_too_long_to_print_is_refused_by_its_name(
    spied_blender, tool, args, normal, named
):
    # positive control: one past the bound is refused by name, exactly
    small, message = normal
    assert _text(_call(tool, {**args, **small})) == _refusal(tool, message)

    refused = _call(tool, args)
    assert refused.is_error
    assert spied_blender == []
    text = _text(refused)
    # every refusal of these arguments, like the control's, starts with its name
    bug_unless(
        text.startswith(_refusal(tool, f"{named} ")),
        f"the refusal does not name {named}: {text}",
    )


# ---------------------------------------------------- timeout of render_ldraw

STAND_IN = """
import json, sys
from pathlib import Path
from PIL import Image

argv = sys.argv[sys.argv.index("--") + 1 :]
Path(argv[argv.index("--out") + 1] + ".ran").write_text("ran")
out = argv[argv.index("--out") + 1]
(azimuths,) = [a for a in argv if a.startswith("--azimuths=")]
for i, _ in enumerate(azimuths.split("=", 1)[1].split(",")):
    im = Image.new("RGB", (32, 32), (255, 255, 255))
    im.putpixel((0, 0), (0, 0, 0))
    im.save(f"{out}_{i}.png")
print("LDRAW_MCP_REPORT " + json.dumps({"missing": [], "refused": []}))
"""


@pytest.fixture
def stand_in_blender(monkeypatch, tmp_path):
    """A real program in Blender's place that renders one non-blank view per
    azimuth and leaves `<prefix>.ran` behind when it is started."""
    program = tmp_path / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(program))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    started = []
    real_run = ldraw_render.subprocess.run

    def run(cmd, **kwargs):
        started.append(cmd[cmd.index("--out") + 1])
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(ldraw_render.subprocess, "run", run)
    return started


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="render.render_ldraw passes timeout to subprocess.run unchecked: nan "
    "and inf start Blender, then escape as ValueError/OverflowError from "
    "subprocess internals naming no argument",
)
@pytest.mark.parametrize("timeout", [float("nan"), float("inf")], ids=["nan", "inf"])
def test_a_non_finite_timeout_is_refused_by_name_or_honoured(
    stand_in_blender, tmp_path, timeout
):
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"

    # positive control: a finite timeout renders through the real program
    png = ldraw_render.render_ldraw(
        str(model), str(out), azimuths=[0.0, 90.0], samples=1, resolution=32,
        timeout=60,
    )  # fmt: skip
    assert png == str(out)
    from PIL import Image

    with Image.open(out) as im:
        assert im.size == (64, 32)
    assert len(stand_in_blender) == 1
    out.unlink()

    try:
        png = ldraw_render.render_ldraw(
            str(model), str(out), azimuths=[0.0], samples=1, resolution=32,
            timeout=timeout,
        )  # fmt: skip
    except (ValueError, ArithmeticError, ldraw_render.LDrawRenderError) as exc:
        refused_by_name = (
            isinstance(exc, ValueError)
            and "timeout" in str(exc)
            and len(stand_in_blender) == 1  # refused before Blender started
        )
        bug_unless(refused_by_name, f"{type(exc).__name__}: {exc}")
    else:
        assert png == str(out) and out.is_file()


# ================================================================ search_parts


def _library(tmp_path, parts):
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    for name, header in parts.items():
        (lib / "parts" / name).write_text(f"0 {header}\n")
    return lib


def test_search_limit_edges_and_the_truncated_flag(tmp_path):
    lib = _library(tmp_path, {f"{i:04d}.dat": f"Brick  1 x {i}" for i in range(201)})
    every = [
        {"part": f"{i:04d}.dat", "description": f"Brick  1 x {i}"} for i in range(201)
    ]

    at_max = bom.search_parts("brick", lib, 200)
    assert at_max == {
        "query": "brick",
        "total_matches": 201,
        "truncated": True,
        "parts": every[:200],
    }
    assert bom.search_parts("brick", lib, 1) == {
        "query": "brick",
        "total_matches": 201,
        "truncated": True,
        "parts": every[:1],
    }
    # exactly `limit` hits is not truncated; one more is
    assert bom.search_parts("1 x 5", lib, 11)["truncated"] is False
    assert bom.search_parts("1 x 5", lib, 11)["total_matches"] == 11  # 5, 50..59
    assert bom.search_parts("1 x 5", lib, 10)["truncated"] is True

    for limit, message in (
        (0, "limit must be between 1 and 200, got 0"),
        (-1, "limit must be between 1 and 200, got -1"),
        (201, "limit must be between 1 and 200, got 201"),
        (float("nan"), "limit must be an integer, got nan"),
        (float("inf"), "limit must be an integer, got inf"),
        (True, "limit must be an integer, got True"),
    ):
        with pytest.raises(ValueError) as caught:
            bom.search_parts("brick", lib, limit)
        assert str(caught.value) == message


def test_a_query_of_only_whitespace_is_refused_and_a_long_one_is_answered(tmp_path):
    lib = _library(tmp_path, {"3001.dat": "Brick  2 x  4"})
    for query in ("", " ", "\t\n", "　 "):
        with pytest.raises(ValueError) as caught:
            bom.search_parts(query, lib)
        assert str(caught.value) == (
            "empty part query; give one or more words from a description"
        )

    long = "brick " * 50_000
    assert bom.search_parts(long, lib) == {
        "query": long,
        "total_matches": 0,
        "truncated": False,
        "parts": [],
    }
    assert bom.search_parts("  BRICK   2 X 4 ", lib) == {
        "query": "  BRICK   2 X 4 ",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }


def test_an_empty_parts_folder_answers_no_matches(tmp_path):
    lib = _library(tmp_path, {})
    assert bom.search_parts("brick", lib, 1) == {
        "query": "brick",
        "total_matches": 0,
        "truncated": False,
        "parts": [],
    }
    empty_header = _library(tmp_path / "e", {"3001.dat": ""})
    (empty_header / "parts" / "3002.dat").write_text("")
    assert bom.search_parts("300", empty_header) == {
        "query": "300",
        "total_matches": 2,
        "truncated": False,
        "parts": [
            {"part": "3001.dat", "description": ""},
            {"part": "3002.dat", "description": ""},
        ],
    }


# ================================================================ lookup_colour


RED = {
    "code": 4,
    "name": "Red",
    "rgb": "#B40000",
    "edge": "#333333",
    "alpha": None,
    "finish": None,
}


def test_colour_code_edges():
    lib = FIXTURE_LIBRARY
    assert bom.lookup_colour(" 4 ", lib) == {
        "query": " 4 ",
        "by": "code",
        "matches": [RED],
    }
    assert bom.lookup_colour("-1", lib) == {"query": "-1", "by": "code", "matches": []}
    assert bom.lookup_colour(str(2**64), lib)["matches"] == []
    for query, rgb in (("0x2000000", "#000000"), ("0x2FFFFFF", "#FFFFFF")):
        assert bom.lookup_colour(query, lib) == {
            "query": query,
            "by": "code",
            "matches": [
                {
                    "code": int(query, 16),
                    "name": None,
                    "rgb": rgb,
                    "edge": None,
                    "alpha": None,
                    "finish": None,
                    "direct": True,
                }
            ],
        }
    # one past each end of the direct range is an ordinary, unknown code
    for query in ("0x1FFFFFF", "0x3000000"):
        assert bom.lookup_colour(query, lib) == {
            "query": query,
            "by": "code",
            "matches": [],
        }


def test_an_empty_colour_query_is_refused_and_a_long_one_is_answered():
    for query in ("", " ", "\t\n　"):
        with pytest.raises(ValueError) as caught:
            bom.lookup_colour(query, FIXTURE_LIBRARY)
        assert str(caught.value) == "empty colour query; give a code or part of a name"
    long = "red" * 100_000
    assert bom.lookup_colour(long, FIXTURE_LIBRARY) == {
        "query": long,
        "by": "name",
        "matches": [],
    }


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="bom.lookup_colour checks for an empty query before squashing out "
    "'_', '-' and ' ', so '_' or '-' is an empty needle and returns every colour",
)
@pytest.mark.parametrize("query", ["_", "-", " - _ "])
def test_a_query_that_squashes_to_nothing_is_refused_like_an_empty_one(query):
    # positive control: a name with the same separators still matches by name
    dark_blue = bom.lookup_colour("dark_blue", FIXTURE_LIBRARY)
    assert dark_blue["by"] == "name"
    assert dark_blue["matches"][0]["name"] == "Dark_Blue"
    assert len(dark_blue["matches"]) == 6

    try:
        result = bom.lookup_colour(query, FIXTURE_LIBRARY)
    except ValueError as exc:
        assert str(exc) == "empty colour query; give a code or part of a name"
    else:
        bug_unless(
            False, f"{query!r} returned {len(result['matches'])} colours, not a refusal"
        )


# ============================================================ bill_of_materials


def test_an_empty_model_has_an_empty_bill_and_one_part_has_a_one_row_bill():
    empty = {
        "model": "inline.ldr",
        "library": None,
        "rows": [],
        "total_parts": 0,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }
    for text in ("", "\n", "   \n\t\n", "0\n", "0 FILE main.ldr\n"):
        result = bom.bill_of_materials(text=text)
        expected_model = "main.ldr" if "FILE" in text else "inline.ldr"
        assert result == {**empty, "model": expected_model}, text

    assert bom.bill_of_materials(text=BRICK) == {
        **empty,
        "rows": [
            {
                "part": "3001.dat",
                "description": None,
                "in_library": None,
                "color_code": 4,
                "color_name": None,
                "color_rgb": None,
                "color_known": None,
                "quantity": 1,
            }
        ],
        "total_parts": 1,
    }


def test_a_type_1_line_needs_exactly_15_fields():
    fourteen = "1 4 0 0 0 1 0 0 0 1 0 0 0 1"
    for line in (fourteen, fourteen + "   ", fourteen + "\t"):
        with pytest.raises(bom.LDrawModelError) as caught:
            bom.bill_of_materials(text=line + "\n")
        assert str(caught.value) == "inline.ldr:1: type-1 line has 14 fields, needs 15"

    rows = bom.bill_of_materials(text=fourteen + "  3001.DAT  \n")["rows"]
    assert [(r["part"], r["quantity"]) for r in rows] == [("3001.dat", 1)]
    # a name of more than one word keeps its inner spaces
    rows = bom.bill_of_materials(text=fourteen + " my  part.dat\n")["rows"]
    assert [r["part"] for r in rows] == ["my  part.dat"]


def test_a_very_long_reference_is_a_part_not_a_crash(tmp_path):
    deep = "/".join(["a"] * 10_000) + ".ldr"
    model = tmp_path / "m.ldr"
    model.write_text(f"1 4 0 0 0 1 0 0 0 1 0 0 0 1 {deep}\n" + BRICK)
    result = bom.bill_of_materials(path=model)
    assert [(r["part"], r["quantity"]) for r in result["rows"]] == [
        ("3001.dat", 1),
        (deep, 1),
    ]
    assert result["total_parts"] == 2


def test_the_mcp_tool_wants_exactly_one_of_path_and_ldr(monkeypatch, tmp_path):
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    message = _refusal("bill_of_materials", "give exactly one of `path` and `ldr`")
    for args in ({}, {"path": "", "ldr": ""}, {"path": str(model), "ldr": BRICK}):
        assert _text(_call("bill_of_materials", args)) == message, args

    by_path = _call("bill_of_materials", {"path": str(model)})
    by_text = _call("bill_of_materials", {"ldr": BRICK})
    assert by_path.structured_content["rows"] == by_text.structured_content["rows"]
    assert by_text.structured_content["total_parts"] == 1


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="bom.bill_of_materials(text=...) keeps a leading U+FEFF, so the first "
    "line's '1' token reads as '\\ufeff1' and that part is silently not counted; "
    "the same bytes read from a file are counted (utf-8-sig)",
)
def test_a_leading_byte_order_mark_counts_the_same_inline_as_on_disk(tmp_path):
    text = "﻿" + BRICK
    model = tmp_path / "m.ldr"
    model.write_text(text, encoding="utf-8")
    assert model.read_bytes()[:3] == b"\xef\xbb\xbf"

    # positive controls: on disk the mark is dropped; inline without it counts
    from_disk = bom.bill_of_materials(path=model)
    assert from_disk["total_parts"] == 1
    assert bom.bill_of_materials(text=BRICK)["rows"] == from_disk["rows"]

    inline = bom.bill_of_materials(text=text)
    bug_unless(
        inline["rows"] == from_disk["rows"] and inline["total_parts"] == 1,
        f"inline text with a BOM counted {inline['total_parts']} parts, not 1",
    )


# ======================================================= library location env


def _serve_library(monkeypatch):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ldraw/parts/3001.dat", "0 Brick  2 x  4\n")
        zf.writestr(
            "ldraw/LDConfig.ldr", (FIXTURE_LIBRARY / "LDConfig.ldr").read_text()
        )
    calls = []

    def urlopen(*args, **kwargs):
        calls.append(args)
        return io.BytesIO(buf.getvalue())

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    return calls


def _setup(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--skip-addon", *argv])
    try:
        setup_cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="ldraw-mcp-setup expands ~ in LDRAW_LIBRARY_PATH and installs there, but "
    "render.ldraw_library_dir does not, so the server refuses the library it installed",
)
def test_a_library_path_with_a_tilde_is_the_same_folder_for_setup_and_server(
    monkeypatch, tmp_path
):
    calls = _serve_library(monkeypatch)
    home = tmp_path / "home"
    home.mkdir()
    elsewhere = tmp_path / "cwd"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("HOME", str(home))

    # positive control: an absolute path is one folder for both
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / "abs"))
    assert _setup(monkeypatch) == 0
    assert ldraw_render.ldraw_library_dir() == tmp_path / "abs"

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    assert _setup(monkeypatch) == 0
    assert (home / "lib" / "parts" / "3001.dat").read_text() == "0 Brick  2 x  4\n"
    assert len(calls) == 2
    assert list(elsewhere.iterdir()) == []
    try:
        found = ldraw_render.ldraw_library_dir()
    except ldraw_render.LDrawRenderError as exc:
        found = exc
    bug_unless(found == home / "lib", f"the server answered {found!s}")


@pytest.mark.xfail(
    strict=True,
    raises=Bug,
    reason="ldraw-mcp-setup --ldraw-dir '' is Path('.'), so the whole library is "
    "downloaded and unpacked into the current directory instead of being refused",
)
def test_an_empty_library_folder_argument_is_refused(monkeypatch, tmp_path):
    calls = _serve_library(monkeypatch)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)

    # positive control: a named folder is installed into
    assert _setup(monkeypatch, "--ldraw-dir", str(tmp_path / "lib")) == 0
    assert (tmp_path / "lib" / "parts" / "3001.dat").is_file()
    assert len(calls) == 1

    code = _setup(monkeypatch, "--ldraw-dir", "")
    unpacked = sorted(p.name for p in cwd.iterdir())
    bug_unless(
        code != 0 and unpacked == [] and len(calls) == 1,
        f"exit {code}, {len(calls) - 1} download(s), unpacked into the cwd: {unpacked}",
    )


def test_a_zip_member_at_the_edge_of_the_install_folder(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    assert setup_cli._contained(root, "") == root
    assert setup_cli._contained(root, ".") == root
    assert setup_cli._contained(root, "parts/x.dat") == root / "parts" / "x.dat"
    assert setup_cli._contained(root, "a/../b") == root / "b"
    for rel in ("..", "../root2", "/etc/x", "a/../../x"):
        with pytest.raises(ValueError) as caught:
            setup_cli._contained(root, rel)
        assert str(caught.value) == f"zip member {rel!r} would extract outside {root}"


def test_frame_spread_edge_against_the_blank_threshold(tmp_path):
    from PIL import Image

    threshold = ldraw_render.BLANK_FRAME_MAX_SPREAD
    assert threshold == 24
    spreads = {}
    for delta in (0, threshold, threshold + 1, 155):
        im = Image.new("RGB", (1, 2), (100, 100, 100))
        im.putpixel((0, 1), (100, 100 + delta, 100))
        path = tmp_path / f"{delta}.png"
        im.save(path)
        spreads[delta] = ldraw_render._frame_spread(path)
    assert spreads == {0: 0, 24: 24, 25: 25, 155: 155}
    assert {d for d, s in spreads.items() if s <= threshold} == {0, 24}
