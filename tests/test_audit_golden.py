"""Golden outputs: the exact reports, tables, files and messages each public
path gives for a representative input, compared whole.

Every expected value below was worked out by hand from the code and from the
verbatim library slice in tests/data/ldraw (LDConfig.ldr and three part
headers), not copied from a run: the arithmetic is written next to each table.

Nothing here touches the network or a real Blender. Downloads go to a spy that
serves archives from memory, Blender is either a spy in `subprocess.run`'s
place or a stand-in executable run through the real `subprocess.run`, and
every folder the setup writes to (library, Blender config) is under tmp_path.

The tests marked xfail(strict=True) reproduce a bug in the current code: each
passes its positive control first, then fails on the assertion that names the
bug. A fix turns the xfail into an XPASS, which strict mode reports as a
failure, so the marker has to come off with the fix.
"""

import asyncio
import base64
import io
import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
import zipfile
from fractions import Fraction
from pathlib import Path

import pytest
from mcp.client import Client
from PIL import Image

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

DATA = Path(__file__).resolve().parent / "data"
LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"  # a real 200x200 RGBA view from Blender

BRICK_2X4 = "Brick  2 x  4"  # tests/data/ldraw/parts/3001.dat, line 1
BRICK_2X3 = "Brick  2 x  3"  # 3002.dat
BRICK_1X2 = "Brick  1 x  2"  # 3004.dat


def _line(colour, name, x=0):
    return f"1 {colour} {x} 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _error(tool):
    return f"Error executing tool {tool}: "


# --------------------------------------------------------------------------
# bill of materials
# --------------------------------------------------------------------------

# An MPD that uses every rule the parts list applies: a sub-model placed twice
# in two colours (16 inherits), a sub-model named in another case, edge colour
# 24 (kept as 24), a direct colour, a code LDConfig.ldr does not define, a part
# the library lacks, a backslash in a name, a comment that only looks like a
# FILE line, and a !DATA block whose lines are not counted.
MPD = "\n".join(
    [
        "0 FILE main.ldr",
        "0 File created by a tool that is not a META keyword",
        _line(4, "wheel.ldr"),
        _line(1, "Wheel.LDR", 40),
        _line("0x2FF8800", "3002.dat"),
        _line(999, "3001.DAT"),
        "0 NOFILE",
        "0 FILE wheel.ldr",
        _line(16, "3001.dat"),
        _line(16, "3001.dat"),
        _line(15, "3004.dat"),
        _line(24, "s\\9999s01.dat"),
        "0 NOFILE",
        "0 !DATA logo.png",
        _line(4, "3001.dat"),
        "0 NOFILE",
        "",
    ]
)

# By hand:
#   main:  wheel@4 x1, wheel@1 x1, 3002@0x2FF8800 x1, 3001@999 x1
#   wheel: 3001@16 x2, 3004@15 x1, s/9999s01.dat@24 x1
#   wheel@4 -> 3001@4 x2, 3004@15 x1, s/9999s01@24 x1
#   wheel@1 -> 3001@1 x2, 3004@15 x1, s/9999s01@24 x1
#   0x2FF8800 = 0x2000000 + 0xFF8800 = 33554432 + 16746496 = 50300928
#   total = 2 + 2 + 1 + 1 + 2 + 2 = 10; rows sorted by (part, code)
DIRECT = 50300928


def _row(part, description, in_library, code, name, rgb, known, qty):
    return {
        "part": part,
        "description": description,
        "in_library": in_library,
        "color_code": code,
        "color_name": name,
        "color_rgb": rgb,
        "color_known": known,
        "quantity": qty,
    }


MPD_WITH_LIBRARY = {
    "model": "main.ldr",
    "library": str(LIBRARY),
    "rows": [
        _row("3001.dat", BRICK_2X4, True, 1, "Blue", "#1E5AA8", True, 2),
        _row("3001.dat", BRICK_2X4, True, 4, "Red", "#B40000", True, 2),
        _row("3001.dat", BRICK_2X4, True, 999, None, None, False, 1),
        _row("3002.dat", BRICK_2X3, True, DIRECT, None, "#FF8800", True, 1),
        _row("3004.dat", BRICK_1X2, True, 15, "White", "#F4F4F4", True, 2),
        _row("s/9999s01.dat", None, False, 24, "Edge_Colour", "#7F7F7F", True, 2),
    ],
    "total_parts": 10,
    "unknown_color_codes": [999],
    "parts_not_in_library": ["s/9999s01.dat"],
}


def test_bom_of_a_representative_mpd_is_the_hand_worked_table():
    assert bom.bill_of_materials(text=MPD, library=LIBRARY) == MPD_WITH_LIBRARY

    # Without a library the counts are identical and every library-derived
    # field is None (unknown), not False (absent); a direct colour still has
    # its RGB, because that comes from the code itself.
    no_library = bom.bill_of_materials(text=MPD)
    assert no_library == {
        "model": "main.ldr",
        "library": None,
        "rows": [
            _row("3001.dat", None, None, 1, None, None, None, 2),
            _row("3001.dat", None, None, 4, None, None, None, 2),
            _row("3001.dat", None, None, 999, None, None, None, 1),
            _row("3002.dat", None, None, DIRECT, None, "#FF8800", True, 1),
            _row("3004.dat", None, None, 15, None, None, None, 2),
            _row("s/9999s01.dat", None, None, 24, None, None, None, 2),
        ],
        "total_parts": 10,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }

    # Negative, same test: the same model with a duplicated sub-model, on its
    # line 17 (MPD is 16 lines). Inline text is named `inline.ldr` in messages,
    # whatever its first FILE says.
    twice = MPD + "0 FILE WHEEL.ldr\n" + _line(4, "3001.dat") + "\n"
    with pytest.raises(bom.LDrawModelError) as dup:
        bom.bill_of_materials(text=twice, library=LIBRARY)
    assert str(dup.value) == "inline.ldr:17: sub-model 'wheel.ldr' is defined twice"


def test_bom_of_a_model_on_disk_reads_its_sibling_files(tmp_path):
    # tower.ldr places floor.ldr (a sibling file, not an MPD section) twice in
    # yellow; floor.ldr holds two 3001 in colour 16 and one 3004 in black.
    #   floor@14 -> 3001@14 x2, 3004@0 x1; twice -> 3001@14 x4, 3004@0 x2
    #   plus the tower's own 3002 in light bluish grey (71): total 4 + 2 + 1 = 7
    (tmp_path / "Tower.LDR").write_text(
        "\n".join(
            [
                "0 Tower",
                _line(14, "floor.ldr"),
                _line(14, "FLOOR.LDR", 80),
                _line(71, "3002.dat"),
            ]
        )
        + "\n"
    )
    (tmp_path / "floor.ldr").write_text(
        "\n".join([_line(16, "3001.dat"), _line(16, "3001.dat"), _line(0, "3004.dat")])
        + "\n"
    )
    result = bom.bill_of_materials(path=tmp_path / "Tower.LDR", library=LIBRARY)
    assert result == {
        "model": "tower.ldr",
        "library": str(LIBRARY),
        "rows": [
            _row("3001.dat", BRICK_2X4, True, 14, "Yellow", "#FAC80A", True, 4),
            _row(
                "3002.dat", BRICK_2X3, True, 71, "Light_Bluish_Grey", "#969696", True, 1
            ),
            _row("3004.dat", BRICK_1X2, True, 0, "Black", "#1B2A34", True, 2),
        ],
        "total_parts": 7,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }

    # Negative, same test: a reference that leaves the folder is refused by name.
    (tmp_path / "floor.ldr").write_text(_line(16, "../secret.ldr") + "\n")
    with pytest.raises(bom.LDrawModelError) as leaves:
        bom.bill_of_materials(path=tmp_path / "Tower.LDR", library=LIBRARY)
    assert str(leaves.value) == (
        "reference '../secret.ldr' leaves the model's directory; refusing to follow it"
    )


def test_bom_tool_returns_the_table_as_structured_content(monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    result = _call("bill_of_materials", {"ldr": MPD})
    assert not result.is_error
    assert result.structured_content == MPD_WITH_LIBRARY

    malformed = _call("bill_of_materials", {"ldr": "1 4 0 0 0 3001.dat\n"})
    assert malformed.is_error
    assert _text(malformed) == (
        _error("bill_of_materials") + "inline.ldr:1: type-1 line has 6 fields, needs 15"
    )


def test_an_mpd_reference_cycle_message_names_the_chain():
    cyclic = "\n".join(
        ["0 FILE a.ldr", _line(16, "b.ldr"), "0 FILE b.ldr", _line(16, "a.ldr"), ""]
    )
    with pytest.raises(bom.LDrawReferenceCycleError) as cycle:
        bom.bill_of_materials(text=cyclic)
    assert str(cycle.value) == "sub-model reference cycle: a.ldr -> b.ldr -> a.ldr"

    # Positive control: break the cycle and the same model counts.
    fixed = cyclic.replace(_line(16, "a.ldr"), _line(4, "3001.dat"))
    assert bom.bill_of_materials(text=fixed)["total_parts"] == 1


@pytest.mark.xfail(
    strict=True,
    reason="bom._count: a cycle (or nesting) through sibling files names internal "
    "section keys like 'file:b.ldr#b.ldr' instead of the files",
)
def test_a_sibling_file_cycle_message_names_the_files_not_internal_keys(tmp_path):
    (tmp_path / "a.ldr").write_text(_line(16, "b.ldr") + "\n")
    (tmp_path / "b.ldr").write_text(_line(16, "3001.dat") + "\n")
    # Positive control: the acyclic pair counts through the sibling.
    assert bom.bill_of_materials(path=tmp_path / "a.ldr")["rows"] == [
        _row("3001.dat", None, None, 16, None, None, None, 1)
    ]

    (tmp_path / "b.ldr").write_text(_line(16, "a.ldr") + "\n")
    with pytest.raises(bom.LDrawReferenceCycleError) as cycle:
        bom.bill_of_materials(path=tmp_path / "a.ldr")
    message = str(cycle.value)
    assert message.startswith("sub-model reference cycle: ")
    assert "a.ldr" in message and "b.ldr" in message
    # Today: "sub-model reference cycle: file:b.ldr#b.ldr -> file:a.ldr#a.ldr
    # -> file:b.ldr#b.ldr" - the caller reads the parser's private key syntax.
    assert "file:" not in message and "#" not in message, message


# --------------------------------------------------------------------------
# colour lookup and part search
# --------------------------------------------------------------------------


def _colour(code, name, rgb, edge, alpha=None, finish=None):
    return {
        "code": code,
        "name": name,
        "rgb": rgb,
        "edge": edge,
        "alpha": alpha,
        "finish": finish,
    }


def test_colour_lookup_by_name_code_and_direct_colour_are_the_ldconfig_entries():
    # `dark blue` squashes to `darkblue`. LDConfig.ldr has six names holding
    # it (grep -i 'COLOUR \S*dark_blue'): the exact one first, then by code.
    assert bom.lookup_colour("dark blue", LIBRARY) == {
        "query": "dark blue",
        "by": "name",
        "matches": [
            _colour(272, "Dark_Blue", "#19325A", "#333333"),
            _colour(23, "Dark_Blue_Violet", "#0E3E9A", "#333333"),
            _colour(33, "Trans_Dark_Blue", "#0020A0", "#000B38", alpha=128),
            _colour(406, "Rubber_Dark_Blue", "#19325A", "#333333", finish="RUBBER"),
            # the MATERIAL block's own VALUE (#001D38) is not the colour's
            _colour(
                10366,
                "Opal_Trans_Dark_Blue",
                "#0020A0",
                "#000B38",
                alpha=200,
                finish="MATERIAL",
            ),
            _colour(30086, "Modulex_Foil_Dark_Blue", "#0057A6", "#333333"),
        ],
    }
    assert bom.lookup_colour(" 15 ", LIBRARY) == {
        "query": " 15 ",
        "by": "code",
        "matches": [_colour(15, "White", "#F4F4F4", "#333333")],
    }
    assert bom.lookup_colour("0x2ff8800", LIBRARY) == {
        "query": "0x2ff8800",
        "by": "code",
        "matches": [{**_colour(DIRECT, None, "#FF8800", None), "direct": True}],
    }
    # An unknown code is an empty answer, not a refusal.
    assert bom.lookup_colour("999", LIBRARY) == {
        "query": "999",
        "by": "code",
        "matches": [],
    }
    with pytest.raises(bom.LDrawLibraryError) as no_library:
        bom.lookup_colour("dark blue", None)
    assert str(no_library.value) == (
        "no LDraw library found (run `ldraw-mcp-setup` or set LDRAW_LIBRARY_PATH)"
    )


def test_an_ldconfig_line_parses_to_one_normalised_entry():
    # Hex is upper-cased, ALPHA is an int, the first finish keyword wins, and a
    # line that is not a !COLOUR (or is a comment) is skipped.
    text = (
        "0 // 0 !COLOUR Not_A_Colour CODE 1 VALUE #000000\n"
        "0 !COLOUR My_Red CODE 4 VALUE #c91a09 EDGE #33333f ALPHA 128 RUBBER\n"
        "0 !COLOUR Plain CODE 7 VALUE #a0a5a9\n"
    )
    assert bom.parse_ldconfig(text) == {
        4: _colour(4, "My_Red", "#C91A09", "#33333F", alpha=128, finish="RUBBER"),
        7: _colour(7, "Plain", "#A0A5A9", None),
    }
    with pytest.raises(bom.LDrawLibraryError) as bad:
        bom.parse_ldconfig(text + "0 !COLOUR Broken CODE 9\n")
    assert str(bad.value) == "LDConfig.ldr:4: !COLOUR without CODE and VALUE"


EMPTY_COLOUR = "empty colour query; give a code or part of a name"


@pytest.mark.parametrize("query", ["_", " - "])
def test_a_query_of_only_separators_is_refused_like_a_blank_one(query):
    # Positive control: a real name is answered.
    assert [m["code"] for m in bom.lookup_colour("white", LIBRARY)["matches"]][:2] == [
        15,
        79,
    ]
    with pytest.raises(ValueError, match=f"^{re.escape(EMPTY_COLOUR)}$"):
        bom.lookup_colour(query, LIBRARY)


def test_lookup_color_tool_returns_the_entry_and_refuses_a_blank_query(monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    found = _call("lookup_color", {"query": "4"})
    assert not found.is_error
    assert found.structured_content == {
        "query": "4",
        "by": "code",
        "matches": [_colour(4, "Red", "#B40000", "#333333")],
    }
    blank = _call("lookup_color", {"query": "  "})
    assert blank.is_error
    assert _text(blank) == _error("lookup_color") + EMPTY_COLOUR


def test_part_search_is_the_sorted_index_with_its_counts():
    brick = [
        {"part": "3001.dat", "description": BRICK_2X4},
        {"part": "3002.dat", "description": BRICK_2X3},
        {"part": "3004.dat", "description": BRICK_1X2},
    ]
    assert bom.search_parts("BRICK", LIBRARY) == {
        "query": "BRICK",
        "total_matches": 3,
        "truncated": False,
        "parts": brick,
    }
    assert bom.search_parts("brick", LIBRARY, limit=2) == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": brick[:2],
    }
    # A limit equal to the match count leaves nothing out.
    assert bom.search_parts("brick", LIBRARY, limit=3)["truncated"] is False
    # Runs of spaces in the query and the header both collapse; the file name
    # is searched too.
    assert bom.search_parts("  2   x 4 ", LIBRARY)["parts"] == brick[:1]
    assert bom.search_parts("3004", LIBRARY)["parts"] == brick[2:]
    assert bom.search_parts("plate", LIBRARY) == {
        "query": "plate",
        "total_matches": 0,
        "truncated": False,
        "parts": [],
    }
    with pytest.raises(ValueError) as bad:
        bom.search_parts("brick", LIBRARY, limit=0)
    assert str(bad.value) == "limit must be between 1 and 200, got 0"


# --------------------------------------------------------------------------
# check_renderer
# --------------------------------------------------------------------------


def _renderer_report():
    result = _call("check_renderer", {})
    assert not result.is_error
    return _text(result)


@pytest.fixture
def stack(monkeypatch, tmp_path):
    """A Blender path that exists and the fixture library, by environment."""
    blender = tmp_path / "blender"
    blender.write_text("")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    return blender


def test_check_renderer_reports_each_piece_on_its_own_line(monkeypatch, stack):
    assert _renderer_report() == (
        f"blender: {stack}\nldraw library: {LIBRARY}\navailable: True"
    )
    gone = stack.parent / "gone"
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(gone))
    assert _renderer_report() == (
        f"blender: REFUSED: LDRAW_MCP_BLENDER is set to {str(gone)!r}, which does "
        "not exist; point it at the blender binary, or unset it to search PATH\n"
        f"ldraw library: {LIBRARY}\n"
        "available: False"
    )


@pytest.mark.xfail(
    strict=True,
    reason="server.check_renderer: with LDRAW_MCP_DISABLE=1 it reports "
    "'available: False' beside two healthy lines and never says why",
)
def test_check_renderer_says_why_when_rendering_is_switched_off(monkeypatch, stack):
    healthy = f"blender: {stack}\nldraw library: {LIBRARY}"
    assert _renderer_report() == healthy + "\navailable: True"

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    report = _renderer_report()
    assert report.startswith(healthy + "\navailable: False")
    # Today the report is exactly `healthy + "\navailable: False"`: both pieces
    # found, nothing named as the cause. Its docstring promises "why not".
    assert "LDRAW_MCP_DISABLE" in report, report


# --------------------------------------------------------------------------
# rendering: the command line, the tool's content blocks, the failure text
# --------------------------------------------------------------------------


def _report_line(missing=(), refused=()):
    fields = {"missing": list(missing), "refused": list(refused)}
    return ldraw_render.REPORT_PREFIX + json.dumps(fields) + "\n"


class SpyBlender:
    """`subprocess.run` for Blender: records the command, writes each view
    where blender_script.py would (`<--out>_<i>.png`), returns the plan."""

    def __init__(self, library):
        self.library = library
        self.views = 2
        self.returncode = 0
        self.stdout = _report_line()
        self.stderr = ""
        self.calls = []

    def run(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        prefix = cmd[cmd.index("--out") + 1]
        for i in range(self.views):
            Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
        return subprocess.CompletedProcess(
            cmd, self.returncode, self.stdout, self.stderr
        )


@pytest.fixture
def spy(monkeypatch, tmp_path):
    fake = SpyBlender(tmp_path / "ldraw")
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: fake.library)
    monkeypatch.setattr(ldraw_render.subprocess, "run", fake.run)
    return fake


def test_render_builds_the_exact_blender_command_and_stitches_the_views(spy, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(_line(4, "3001.dat") + "\n")
    out = tmp_path / "out.png"

    result = ldraw_render.render_ldraw_report(str(model), str(out))
    assert result == ldraw_render.RenderResult(str(out), ())

    ((cmd, kwargs),) = spy.calls
    prefix = cmd[cmd.index("--out") + 1]
    assert Path(prefix).name == "view"
    assert cmd == [
        "/opt/blender/blender",
        "-b",
        "--factory-startup",
        "-P",
        str(ldraw_render.BLENDER_SCRIPT),
        "--",
        "--ldr",
        str(model),
        "--out",
        prefix,
        "--azimuths=-60.0,120.0",
        "--samples",
        "32",
        "--resolution",
        "800",
        "--ldraw-dir",
        str(spy.library),
    ]
    # The render's own process group: a pid, so its type is what is pinned.
    assert isinstance(kwargs.pop("process_group"), int)
    assert kwargs == {
        "capture_output": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 600,
        "check": False,
    }
    # Two 200x200 views side by side, flattened onto RGB.
    with Image.open(out) as stitched, Image.open(VIEW) as view:
        assert (stitched.mode, stitched.size) == ("RGB", (400, 200))
        right = stitched.crop((200, 0, 400, 200))
        assert right.tobytes() == view.convert("RGB").tobytes()

    # Negative, same test: Blender exits 1 without views; the message carries
    # the last lines of its output and the names the library lacked.
    spy.views, spy.returncode = 0, 1
    spy.stdout = _report_line(missing=["9999.dat", "s\\9999s01.dat"])
    spy.stderr = "Error: Not freed memory blocks: 1\n"
    with pytest.raises(ldraw_render.LDrawRenderError) as failed:
        ldraw_render.render_ldraw_report(str(model), str(out))
    assert str(failed.value) == (
        "blender render failed (exit 1, missing 2 view(s)):\n"
        + spy.stdout.rstrip("\n")
        + "\nError: Not freed memory blocks: 1"
        + "\nnot found in the LDraw library: 9999.dat, s\\9999s01.dat"
    )


def test_render_tool_returns_the_picture_then_the_missing_files_warning(spy):
    spy.stdout = _report_line(missing=["9999.dat", "s\\9999s01.dat"])
    result = _call(
        "render_ldraw_text",
        {"ldr": _line(4, "9999.dat") + "\n", "resolution": 200, "samples": 8},
    )
    assert not result.is_error, _text(result)
    image, warning = result.content
    assert (image.type, image.mime_type) == ("image", "image/png")
    with Image.open(io.BytesIO(base64.b64decode(image.data))) as png:
        assert png.size == (400, 200)
    assert warning.text == (
        "WARNING: 2 file(s) the model references could not be found in the LDraw "
        "library and are missing from this picture: 9999.dat, s\\9999s01.dat. "
        "Check the names; search_parts finds a part number by its description."
    )
    ((cmd, _),) = spy.calls
    assert cmd[cmd.index("--ldr") + 1].endswith("/model.ldr")
    assert cmd[10:15] == [
        "--azimuths=-60.0,120.0",
        "--samples",
        "8",
        "--resolution",
        "200",
    ]

    # A complete picture is the image alone.
    spy.stdout = _report_line()
    complete = _call("render_ldraw_text", {"ldr": _line(4, "3001.dat") + "\n"})
    assert [block.type for block in complete.content] == ["image"]

    # Negative, same test: an azimuth that is not finite is refused by name,
    # before Blender is started.
    refused = _call("render_ldraw_text", {"ldr": "0\n", "azimuths": "-60,nan"})
    assert refused.is_error
    assert _text(refused) == (
        _error("render_ldraw_text") + "azimuth nan is not a finite number of degrees"
    )
    assert len(spy.calls) == 2


# The real `subprocess.run` starts this in Blender's place. It parses its
# command line with blender_script.parse_args itself - the parser Blender
# runs, which also converts the azimuths to degrees - so the
# test reads what the render script would actually receive. `bpy` is an empty
# module: nothing of Blender is imported.
STAND_IN = """\
import json, shutil, sys, types
from pathlib import Path

sys.modules["bpy"] = types.ModuleType("bpy")
from ldraw_mcp import blender_script

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
args = blender_script.parse_args()
azimuths = args.azimuths  # parse_args reads them as degrees
seen = {
    "ldr": args.ldr,
    "azimuths": azimuths,
    "samples": args.samples,
    "resolution": args.resolution,
    "ldraw_dir": args.ldraw_dir,
}
Path(plan["seen"]).write_text(json.dumps(seen))
for i in range(len(azimuths)):
    shutil.copyfile(plan["view"], f"{args.out}_{i}.png")
print(blender_script.REPORT_PREFIX + json.dumps({"missing": [], "refused": []}))
"""


@pytest.fixture
def stand_in(monkeypatch, tmp_path):
    """Run a render through a real process that parses what render.py sends;
    returns a function giving (what it parsed, or None; the error, or None)."""
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir()
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    seen = tmp_path / "seen.json"
    plan = {"view": str(VIEW), "seen": str(seen)}
    program.with_suffix(".json").write_text(json.dumps(plan))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(program))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: LIBRARY)

    def render(model, azimuths):
        seen.unlink(missing_ok=True)
        try:
            ldraw_render.render_ldraw_report(
                model,
                str(tmp_path / "out.png"),
                azimuths=azimuths,
                samples=8,
                resolution=64,
                timeout=60,
            )
        except ldraw_render.LDrawRenderError as exc:
            return None, str(exc)
        return json.loads(seen.read_text()), None

    return render


def _expected_seen(model, azimuths):
    return {
        "ldr": model,
        "azimuths": azimuths,
        "samples": 8,
        "resolution": 64,
        "ldraw_dir": str(LIBRARY),
    }


def test_the_render_script_parses_the_command_line_render_sends(tmp_path, stand_in):
    model = tmp_path / "brick.ldr"
    model.write_text(_line(4, "3001.dat") + "\n")
    # A negative azimuth must not read as an option; an int and a float both
    # reach the script as the same number of degrees.
    assert stand_in(str(model), [-60, 120.5, 1e-07]) == (
        _expected_seen(str(model), [-60.0, 120.5, 1e-07]),
        None,
    )
    # Negative, same test: nine views is one past the cap, refused before
    # Blender starts, so the stand-in never runs and parses nothing.
    seen = tmp_path / "seen.json"
    seen.unlink()
    with pytest.raises(ValueError) as nine:
        stand_in(str(model), [0.0] * 9)
    assert str(nine.value) == "9 azimuths given; between 1 and 8 views are rendered"
    assert not seen.exists()


def test_a_fraction_azimuth_reaches_the_render_script_as_a_number(tmp_path, stand_in):
    model = tmp_path / "brick.ldr"
    model.write_text(_line(4, "3001.dat") + "\n")
    # Positive control: the request is valid by render.py's own check.
    assert ldraw_render.check_render_request([Fraction(1, 3)], 8, 64) is None
    assert stand_in(str(model), [Fraction(-60)]) == (
        _expected_seen(str(model), [-60.0]),
        None,
    )
    # It is sent as '1/3'. Before the script read fractions, that failed as
    # "blender render failed (exit 1, ...) ValueError: could not convert
    # string to float: '1/3'".
    seen, error = stand_in(str(model), [Fraction(1, 3)])
    assert error is None, error
    assert seen == _expected_seen(str(model), [1 / 3])


def _as_file(seen, folder):
    """`seen` with its model named as the file it is from `folder`: render.py
    names the model absolutely (#119), so the script receives the same file
    under its absolute name, not the relative string the caller gave."""
    return {**seen, "ldr": folder / seen["ldr"]}


def test_a_model_whose_relative_path_starts_with_a_dash_is_rendered(
    monkeypatch, tmp_path, stand_in
):
    monkeypatch.chdir(tmp_path)
    Path("draft.ldr").write_text(_line(4, "3001.dat") + "\n")
    Path("-draft.ldr").write_text(_line(4, "3001.dat") + "\n")
    # Positive control: the same model under an ordinary relative name reaches
    # the script as the same file.
    seen, error = stand_in("draft.ldr", [-60.0])
    assert error is None, error
    assert _as_file(seen, tmp_path) == _as_file(
        _expected_seen("draft.ldr", [-60.0]), tmp_path
    )
    # The bug: "blender render failed (exit 2, missing 1 view(s)): ...
    # error: argument --ldr: expected one argument".
    seen, error = stand_in("-draft.ldr", [-60.0])
    assert error is None, error
    assert _as_file(seen, tmp_path) == _as_file(
        _expected_seen("-draft.ldr", [-60.0]), tmp_path
    )


# --------------------------------------------------------------------------
# ldraw-mcp-setup: the whole transcript of a run
# --------------------------------------------------------------------------

LIBRARY_URL = "https://library.ldraw.org/library/updates/complete.zip"
API = "https://api.github.com/repos/TobyLobster/ImportLDraw/releases/latest"
PAGE = "https://github.com/TobyLobster/ImportLDraw/releases/latest"
ASSET = (
    "https://github.com/TobyLobster/ImportLDraw/releases/download/v1.2.1/"
    "importldraw1.2.1.zip"
)


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in members:
            zf.writestr(name, text)
    return buf.getvalue()


COMPLETE_ZIP = _zip(
    [
        ("ldraw/", ""),
        ("ldraw/LDConfig.ldr", "0 LDraw.org Configuration File\n"),
        ("ldraw/parts/", ""),
        ("ldraw/parts/3001.dat", "0 Brick  2 x  4\n"),
    ]
)
ADDON_ZIP = _zip(
    [
        ("ImportLDraw-1.2.1/", ""),
        ("ImportLDraw-1.2.1/__init__.py", "bl_info = {}\n"),
        ("ImportLDraw-1.2.1/loadldraw/loadldraw.py", "# loader\n"),
    ]
)


class Network:
    """`urllib.request.urlopen`: records (url, timeout, headers) and serves
    from memory, or raises `fail` for every request."""

    def __init__(self, fail=None):
        self.fail = fail
        self.requests = []

    def urlopen(self, req, timeout):
        if isinstance(req, urllib.request.Request):
            self.requests.append((req.full_url, timeout, dict(req.header_items())))
            url = req.full_url
        else:
            self.requests.append((req, timeout, {}))
            url = req
        if self.fail is not None:
            raise self.fail
        body = {
            LIBRARY_URL: COMPLETE_ZIP,
            API: json.dumps(
                {
                    "assets": [
                        {"name": "README.md", "browser_download_url": ASSET + ".md"},
                        {"name": "importldraw1.2.1.zip", "browser_download_url": ASSET},
                    ]
                }
            ).encode(),
            ASSET: ADDON_ZIP,
        }[url]
        return io.BytesIO(body)


def _setup(monkeypatch, tmp_path, network):
    """Run `ldraw-mcp-setup --ldraw-dir <tmp>/ldraw` with HOME under tmp_path
    and one Blender config (4.2) there; return (library dir, addons dir)."""
    home = tmp_path / "home"
    (home / ".config" / "blender" / "4.2").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", network.urlopen)
    library = tmp_path / "ldraw"
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--ldraw-dir", str(library)])
    setup_cli.main()
    return library, home / ".config" / "blender" / "4.2" / "scripts" / "addons"


def test_a_setup_run_prints_the_exact_transcript_and_installs_both(
    monkeypatch, tmp_path, capsys
):
    network = Network()
    library, addons = _setup(monkeypatch, tmp_path, network)
    dest = addons / "io_scene_importldraw"
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        f"[ldraw] installed at {library}\n"
        f"[addon] querying {API} ...\n"
        f"[addon] downloading {ASSET} ...\n"
        f"[addon] installing into {dest}\n"
        "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed.\n"
        "\n"
        "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
        'Or:  python -c "from ldraw_mcp.render import is_available; '
        'print(is_available())"\n'
    )
    assert network.requests == [
        (LIBRARY_URL, 120, {}),
        (API, 60, {"Accept": "application/vnd.github+json"}),
        (ASSET, 120, {"User-agent": "ldraw-mcp"}),
    ]
    files = sorted(
        str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file()
    )
    assert files == [
        "home/.config/blender/4.2/scripts/addons/io_scene_importldraw/__init__.py",
        "home/.config/blender/4.2/scripts/addons/io_scene_importldraw/loadldraw/loadldraw.py",
        "ldraw/LDConfig.ldr",
        "ldraw/parts/3001.dat",
    ]
    assert (library / "parts" / "3001.dat").read_text() == "0 Brick  2 x  4\n"
    assert (dest / "__init__.py").read_text() == "bl_info = {}\n"


def test_an_offline_setup_run_prints_both_manual_steps_and_exits_1(
    monkeypatch, tmp_path, capsys
):
    network = Network(fail=urllib.error.URLError("offline"))
    with pytest.raises(SystemExit) as exit_:
        _setup(monkeypatch, tmp_path, network)
    assert exit_.value.code == 1
    library = tmp_path / "ldraw"
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] download FAILED: <urlopen error offline>\n"
        "[ldraw] manual step: download complete.zip from\n"
        f"          {LIBRARY_URL}\n"
        f"        and unzip it so that {library}/parts/ exists.\n"
        f"[addon] querying {API} ...\n"
        "[addon] could not query GitHub release: <urlopen error offline>\n"
        f"[addon] manual step: download the addon zip from {PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
        "\n"
        "Setup finished with warnings — see messages above for manual steps.\n"
    )
    # Two requests, nothing written beyond the empty library folder the
    # installer made before downloading.
    assert [url for url, _, _ in network.requests] == [LIBRARY_URL, API]
    assert sorted(p.name for p in library.iterdir()) == []
    assert not (tmp_path / "home" / ".config" / "blender" / "4.2" / "scripts").exists()
