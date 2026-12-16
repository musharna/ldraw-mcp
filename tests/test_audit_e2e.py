"""End-to-end audit: every public entry point driven the way a caller drives it.

The MCP tools go through a real `mcp.client.Client` over in-memory transport,
so registration, argument validation, the refusal-to-ToolError boundary and
result serialisation are all on the path. The renderer starts a real
subprocess: a stand-in `blender` executable written into tmp_path that parses
its command line with `blender_script.parse_args` itself (the real parser, the
real argv render.py built), writes one PNG per view and prints the report line.
Nothing starts Blender, nothing is installed into a Blender config outside
tmp_path, and `ldraw-mcp-setup` runs against a fake `urlopen` with the socket
layer closed underneath it.

Every test asserts exact values and carries a positive control. Tests marked
`xfail(strict=True)` reproduce a defect in the code as it stands; each reason
names it, and each passes its positive control before reaching the defect.
"""

import asyncio
import base64
import io
import json
import shutil
import socket
import sys
import urllib.request
import zipfile
from pathlib import Path

import pytest
from mcp.client import Client
from PIL import Image

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import setup_cli
from ldraw_mcp.server import mcp

DATA_LIBRARY = Path(__file__).parent / "data" / "ldraw"
ORANGE = 0x2FF8800  # a direct colour, 0x2RRGGBB


# --------------------------------------------------------------------------
# harness
# --------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Every network call in this file is mocked; a real one is a test bug."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"real network call attempted: {args!r}")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    """No override from the host leaks in; HOME has no library and no Blender."""
    for var in ("LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH", "LDRAW_MCP_DISABLE"):
        monkeypatch.delenv(var, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _call(name, args):
    async def go():
        async with Client(mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result):
    return "".join(b.text for b in result.content if getattr(b, "type", "") == "text")


def _refusal(result, tool):
    """The refusal's own text; mcp prefixes it with the tool's name, exactly."""
    assert result.is_error
    text = _text(result)
    prefix = f"Error executing tool {tool}: "
    assert text.startswith(prefix), text
    return text.removeprefix(prefix)


def _ok(result):
    assert not result.is_error, _text(result)
    return result.structured_content


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A copy of the test library, named by LDRAW_LIBRARY_PATH."""
    lib = tmp_path / "ldraw"
    shutil.copytree(DATA_LIBRARY, lib)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(lib))
    return lib


FAKE_BLENDER = """\
#!{python}
import importlib.util, json, os, sys, types
from pathlib import Path

with open(os.environ["FAKE_BLENDER_LOG"], "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")

# The real script, loaded the way Blender would run it, minus main().
sys.modules["bpy"] = types.ModuleType("bpy")
script = sys.argv[sys.argv.index("-P") + 1]
spec = importlib.util.spec_from_file_location("fake_blender_script", script)
bs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bs)
args = bs.parse_args()  # argparse exits 2 on a command line it cannot read

control = json.loads(Path(os.environ["FAKE_BLENDER_CONTROL"]).read_text())
report = {{"missing": control["missing"], "refused": control["refused"]}}
print(bs.REPORT_PREFIX + json.dumps(report), flush=True)
if control["refused"]:
    sys.exit(3)

from PIL import Image

for i, _ in enumerate(args.azimuths):  # parse_args reads them as degrees
    im = Image.new("RGB", (args.resolution, args.resolution), (255, 255, 255))
    if i not in control["blank"]:
        colour = tuple(control["colours"][i % len(control["colours"])])
        q = args.resolution // 4
        im.paste(colour, (q, q, 3 * q, 3 * q))
    im.save(f"{{args.out}}_{{i}}.png")
"""


class FakeBlender:
    def __init__(self, tmp_path, monkeypatch):
        bindir = tmp_path / "bin"
        bindir.mkdir()
        self.path = bindir / "blender"
        self.path.write_text(FAKE_BLENDER.format(python=sys.executable))
        self.path.chmod(0o755)
        self.log = tmp_path / "blender-argv.jsonl"
        self.control = tmp_path / "blender-control.json"
        monkeypatch.setenv("LDRAW_MCP_BLENDER", str(self.path))
        monkeypatch.setenv("FAKE_BLENDER_LOG", str(self.log))
        monkeypatch.setenv("FAKE_BLENDER_CONTROL", str(self.control))
        self.configure()

    def configure(self, *, missing=(), refused=(), blank=(), colours=None):
        self.control.write_text(
            json.dumps(
                {
                    "missing": list(missing),
                    "refused": list(refused),
                    "blank": list(blank),
                    "colours": colours or [[200, 0, 0], [0, 0, 200]],
                }
            )
        )

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def blender(tmp_path, monkeypatch, library):
    return FakeBlender(tmp_path, monkeypatch)


def _image(result):
    (block,) = [b for b in result.content if getattr(b, "type", "") == "image"]
    assert block.mime_type == "image/png"
    return Image.open(io.BytesIO(base64.b64decode(block.data))).convert("RGB")


BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


# --------------------------------------------------------------------------
# the tool surface
# --------------------------------------------------------------------------


def test_the_server_lists_exactly_its_six_tools_and_their_arguments():
    async def go():
        async with Client(mcp) as client:
            return await client.list_tools()

    tools = {t.name: t for t in asyncio.run(go()).tools}
    assert sorted(tools) == [
        "bill_of_materials",
        "check_renderer",
        "lookup_color",
        "render_ldraw_file",
        "render_ldraw_text",
        "search_parts",
    ]
    props = {n: sorted(t.input_schema.get("properties", {})) for n, t in tools.items()}
    assert props == {
        "bill_of_materials": ["ldr", "path"],
        "check_renderer": [],
        "lookup_color": ["query"],
        "render_ldraw_file": ["azimuths", "path", "resolution", "samples"],
        "render_ldraw_text": ["azimuths", "ldr", "resolution", "samples"],
        "search_parts": ["limit", "query"],
    }
    # Positive control: a listed tool answers when called.
    assert "available:" in _text(_call("check_renderer", {}))


# --------------------------------------------------------------------------
# bill_of_materials
# --------------------------------------------------------------------------

HOUSE = """\
0 FILE main.ldr
1 4 0 0 0 1 0 0 0 1 0 0 0 1 wall.ldr
1 1 0 0 0 1 0 0 0 1 0 0 0 1 WALL.LDR
1 71 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat
1 16 0 0 0 1 0 0 0 1 0 0 0 1 roof.ldr
0 FILE wall.ldr
1 16 0 0 0 1 0 0 0 1 0 0 0 1 3004.dat
1 16 0 0 0 1 0 0 0 1 0 0 0 1 3004.DAT
1 0 0 0 0 1 0 0 0 1 0 0 0 1 3002.dat
0 !DATA texture.png
1 4 0 0 0 1 0 0 0 1 0 0 0 1 notapart.dat
"""

ROOF = f"""\
0 roof, a sibling file beside the model
1 16 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat
1 999 0 0 0 1 0 0 0 1 0 0 0 1 9999.dat
1 {ORANGE:#x} 0 0 0 1 0 0 0 1 0 0 0 1 3004.dat
1 4 0 0 0 1 0 0 0 1 0 0 0 1 Chimney.ldr
"""

# A second sibling, found from inside the first: the folder listing is reused.
CHIMNEY = "1 16 0 0 0 1 0 0 0 1 0 0 0 1 3004.dat\n"


def _row(part, code, qty, *, desc, name, rgb, known=True, in_library=True):
    return {
        "part": part,
        "description": desc,
        "in_library": in_library,
        "color_code": code,
        "color_name": name,
        "color_rgb": rgb,
        "color_known": known,
        "quantity": qty,
    }


def test_bill_of_materials_of_a_file_expands_sections_and_sibling_files(
    library, tmp_path
):
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "house.mpd").write_text(HOUSE)
    (folder / "roof.ldr").write_text(ROOF)
    (folder / "chimney.ldr").write_text(CHIMNEY)

    bom = _ok(_call("bill_of_materials", {"path": str(folder / "house.mpd")}))

    assert bom == {
        "model": "main.ldr",
        "library": str(library),
        "rows": [
            # roof.ldr was referenced with colour 16 from the main model, so
            # its colour-16 part stays 16 (Main_Colour) at the top.
            _row(
                "3001.dat",
                16,
                1,
                desc="Brick  2 x  4",
                name="Main_Colour",
                rgb="#FFFF80",
            ),
            _row(
                "3001.dat",
                71,
                1,
                desc="Brick  2 x  4",
                name="Light_Bluish_Grey",
                rgb="#969696",
            ),
            _row("3002.dat", 0, 2, desc="Brick  2 x  3", name="Black", rgb="#1B2A34"),
            _row("3004.dat", 1, 2, desc="Brick  1 x  2", name="Blue", rgb="#1E5AA8"),
            # two from the walls, one from the chimney roof.ldr placed in red
            _row("3004.dat", 4, 3, desc="Brick  1 x  2", name="Red", rgb="#B40000"),
            _row("3004.dat", ORANGE, 1, desc="Brick  1 x  2", name=None, rgb="#FF8800"),
            _row(
                "9999.dat",
                999,
                1,
                desc=None,
                name=None,
                rgb=None,
                known=False,
                in_library=False,
            ),
        ],
        "total_parts": 11,
        "unknown_color_codes": [999],
        "parts_not_in_library": ["9999.dat"],
    }
    # The text block carries the same answer for clients that read only text.
    result = _call("bill_of_materials", {"path": str(folder / "house.mpd")})
    assert json.loads(_text(result)) == bom


def test_bill_of_materials_of_inline_text_has_no_siblings_to_follow(library):
    """The same model inline: there is no folder, so roof.ldr is a leaf."""
    bom = _ok(_call("bill_of_materials", {"ldr": HOUSE}))

    assert bom["model"] == "main.ldr"
    assert bom["rows"] == [
        _row(
            "3001.dat",
            71,
            1,
            desc="Brick  2 x  4",
            name="Light_Bluish_Grey",
            rgb="#969696",
        ),
        _row("3002.dat", 0, 2, desc="Brick  2 x  3", name="Black", rgb="#1B2A34"),
        _row("3004.dat", 1, 2, desc="Brick  1 x  2", name="Blue", rgb="#1E5AA8"),
        _row("3004.dat", 4, 2, desc="Brick  1 x  2", name="Red", rgb="#B40000"),
        _row(
            "roof.ldr",
            16,
            1,
            desc=None,
            name="Main_Colour",
            rgb="#FFFF80",
            in_library=False,
        ),
    ]
    assert bom["total_parts"] == 8
    assert bom["parts_not_in_library"] == ["roof.ldr"]
    assert bom["unknown_color_codes"] == []


def test_bill_of_materials_wants_exactly_one_source(library, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    for args in ({}, {"path": str(model), "ldr": BRICK}):
        result = _call("bill_of_materials", args)
        assert result.is_error
        assert (
            _refusal(result, "bill_of_materials")
            == "give exactly one of `path` and `ldr`"
        )
    # Positive control: either one alone answers the same rows.
    by_path = _ok(_call("bill_of_materials", {"path": str(model)}))
    by_text = _ok(_call("bill_of_materials", {"ldr": BRICK}))
    assert (
        by_path["rows"]
        == by_text["rows"]
        == [_row("3001.dat", 4, 1, desc="Brick  2 x  4", name="Red", rgb="#B40000")]
    )
    assert (by_path["model"], by_text["model"]) == ("brick.ldr", "inline.ldr")


def test_bill_of_materials_refuses_a_cycle_and_an_escape_by_name(library, tmp_path):
    cycle = "0 FILE a.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 b.ldr\n0 FILE b.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 A.ldr\n"
    result = _call("bill_of_materials", {"ldr": cycle})
    assert result.is_error
    assert (
        _refusal(result, "bill_of_materials")
        == "sub-model reference cycle: a.ldr -> b.ldr -> a.ldr"
    )

    secret = tmp_path / "secret.ldr"
    secret.write_text(BRICK * 3)
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "escape.ldr").write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 ..\\secret.ldr\n")
    result = _call("bill_of_materials", {"path": str(folder / "escape.ldr")})
    assert result.is_error
    assert _refusal(result, "bill_of_materials") == (
        "reference '../secret.ldr' leaves the model's directory; refusing to follow it"
    )

    # Positive control: the same sibling, referenced from its own folder, counts.
    (tmp_path / "ok.ldr").write_text("1 1 0 0 0 1 0 0 0 1 0 0 0 1 secret.ldr\n")
    bom = _ok(_call("bill_of_materials", {"path": str(tmp_path / "ok.ldr")}))
    assert [(r["part"], r["color_code"], r["quantity"]) for r in bom["rows"]] == [
        ("3001.dat", 4, 3)
    ]


def test_bill_of_materials_counts_without_a_library_and_says_so(tmp_path):
    if Path("/usr/share/ldraw/parts").is_dir():
        pytest.skip("this host has a system LDraw library, which the lookup would find")
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK * 2)

    bom = _ok(_call("bill_of_materials", {"path": str(model)}))
    assert bom == {
        "model": "brick.ldr",
        "library": None,
        "rows": [
            {
                "part": "3001.dat",
                "description": None,
                "in_library": None,
                "color_code": 4,
                "color_name": None,
                "color_rgb": None,
                "color_known": None,
                "quantity": 2,
            }
        ],
        "total_parts": 2,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }
    # Positive control (refusal side): the colour tool needs the library.
    result = _call("lookup_color", {"query": "4"})
    assert result.is_error
    assert _refusal(result, "lookup_color") == (
        "no LDraw library found (run `ldraw-mcp-setup` or set LDRAW_LIBRARY_PATH)"
    )


@pytest.mark.xfail(
    strict=True,
    reason="bom.part_description looks only in parts/, so a file the library has in p/ "
    "(which the renderer's importer finds) is reported as not in the library",
)
def test_a_primitive_the_library_has_is_not_reported_missing(library):
    (library / "p").mkdir()
    (library / "p" / "stud.dat").write_text("0 Stud\n0 Name: stud.dat\n")
    model = BRICK + "1 4 0 0 0 1 0 0 0 1 0 0 0 1 stud.dat\n"

    bom = _ok(_call("bill_of_materials", {"ldr": model}))
    # Positive control: a part in parts/ is found.
    assert bom["rows"][0]["part"] == "3001.dat"
    assert bom["rows"][0]["in_library"] is True
    # The defect: stud.dat is in the library (p/stud.dat).
    assert bom["parts_not_in_library"] == []
    assert bom["rows"][1]["description"] == "Stud"


# --------------------------------------------------------------------------
# lookup_color
# --------------------------------------------------------------------------


def test_lookup_color_by_code_direct_colour_and_name(library):
    red = _ok(_call("lookup_color", {"query": " 4 "}))
    assert red == {
        "query": " 4 ",
        "by": "code",
        "matches": [
            {
                "code": 4,
                "name": "Red",
                "rgb": "#B40000",
                "edge": "#333333",
                "alpha": None,
                "finish": None,
            }
        ],
    }
    direct = _ok(_call("lookup_color", {"query": "0X2ff8800"}))
    assert direct["matches"] == [
        {
            "code": ORANGE,
            "name": None,
            "rgb": "#FF8800",
            "edge": None,
            "alpha": None,
            "finish": None,
            "direct": True,
        }
    ]
    clear = _ok(_call("lookup_color", {"query": "trans clear"}))
    assert clear["by"] == "name"
    assert clear["matches"][0] == {
        "code": 47,
        "name": "Trans_Clear",
        "rgb": "#FCFCFC",
        "edge": "#C9C9C9",
        "alpha": 128,
        "finish": None,
    }
    gold = _ok(_call("lookup_color", {"query": "chrome_gold"}))
    assert [(m["code"], m["finish"]) for m in gold["matches"]] == [(334, "CHROME")]
    # An unknown code is no match, not an error.
    assert _ok(_call("lookup_color", {"query": "9999"}))["matches"] == []
    # Negative control: an empty query is refused with its instruction.
    result = _call("lookup_color", {"query": "   "})
    assert result.is_error
    assert (
        _refusal(result, "lookup_color")
        == "empty colour query; give a code or part of a name"
    )


@pytest.mark.xfail(
    strict=True,
    reason="bom.lookup_colour refuses an empty query but squashes '_'/'-' to an empty "
    "needle, which matches and returns every colour in LDConfig.ldr",
)
def test_a_query_of_only_separators_is_refused_like_an_empty_one(library):
    # Positive control: a real fragment returns just its matches.
    assert [
        m["code"]
        for m in _ok(_call("lookup_color", {"query": "chrome_gold"}))["matches"]
    ] == [334]
    result = _call("lookup_color", {"query": "_"})
    assert result.is_error, (
        f"returned {len(result.structured_content['matches'])} colours"
    )
    assert (
        _refusal(result, "lookup_color")
        == "empty colour query; give a code or part of a name"
    )


# --------------------------------------------------------------------------
# search_parts
# --------------------------------------------------------------------------


def test_search_parts_collapses_spaces_limits_and_sees_a_header_rewritten(library):
    found = _ok(_call("search_parts", {"query": "BRICK 2 x 4"}))
    assert found == {
        "query": "BRICK 2 x 4",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }
    page = _ok(_call("search_parts", {"query": "brick", "limit": 2}))
    assert page == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3002.dat", "description": "Brick  2 x  3"},
        ],
    }
    # A part rewritten in place (what `ldraw-mcp-setup --force` does) is read again.
    (library / "parts" / "3002.dat").write_text("0 Plate  2 x  3 renamed\n")
    again = _ok(_call("search_parts", {"query": "brick", "limit": 200}))
    assert [p["part"] for p in again["parts"]] == ["3001.dat", "3004.dat"]
    assert _ok(_call("search_parts", {"query": "renamed"}))["parts"] == [
        {"part": "3002.dat", "description": "Plate  2 x  3 renamed"}
    ]
    # Negative control: a limit off the range is refused by name.
    for limit in (0, 201):
        result = _call("search_parts", {"query": "brick", "limit": limit})
        assert result.is_error
        assert (
            _refusal(result, "search_parts")
            == f"limit must be between 1 and 200, got {limit}"
        )


# --------------------------------------------------------------------------
# check_renderer
# --------------------------------------------------------------------------


def test_check_renderer_reports_each_piece(blender, library, monkeypatch):
    text = _text(_call("check_renderer", {}))
    assert text == f"blender: {blender.path}\nldraw library: {library}\navailable: True"

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library / "nowhere"))
    text = _text(_call("check_renderer", {}))
    assert text.splitlines() == [
        f"blender: {blender.path}",
        (
            f"ldraw library: REFUSED: LDRAW_LIBRARY_PATH is set to '{library / 'nowhere'}', "
            "which has no parts/ folder; run `ldraw-mcp-setup` to install the library "
            "there, or point it at an LDraw library"
        ),
        "available: False",
    ]
    assert blender.calls() == []  # a diagnosis never starts Blender


@pytest.mark.xfail(
    strict=True,
    reason="server.check_renderer says 'available: False' under LDRAW_MCP_DISABLE=1 "
    "without naming the switch, so the tool meant to say why not does not",
)
def test_check_renderer_names_the_switch_that_turned_rendering_off(
    blender, monkeypatch
):
    # Positive control: on, the stack is available.
    assert _text(_call("check_renderer", {})).endswith("available: True")
    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    text = _text(_call("check_renderer", {}))
    assert text.endswith("available: False")
    assert "LDRAW_MCP_DISABLE" in text


# --------------------------------------------------------------------------
# render_ldraw_text / render_ldraw_file, through a real subprocess
# --------------------------------------------------------------------------


def test_render_text_runs_blender_with_the_request_and_stitches_its_views(
    blender, library
):
    result = _call(
        "render_ldraw_text",
        {"ldr": BRICK, "azimuths": "-60, 120", "resolution": 64, "samples": 2},
    )
    assert not result.is_error, _text(result)
    assert [b.type for b in result.content] == ["image"]  # nothing missing, no warning
    image = _image(result)
    assert image.size == (128, 64)
    assert image.getpixel((32, 32)) == (200, 0, 0)  # view 0 on the left
    assert image.getpixel((96, 32)) == (0, 0, 200)  # view 1 on the right
    assert image.getpixel((2, 2)) == image.getpixel((126, 62)) == (255, 255, 255)

    (argv,) = blender.calls()
    ldr, out = argv[argv.index("--ldr") + 1], argv[argv.index("--out") + 1]
    assert Path(ldr).name == "model.ldr" and Path(out).name == "view"
    assert argv == [
        "-b",
        "--factory-startup",
        "-P",
        str(ldraw_render.BLENDER_SCRIPT),
        "--",
        "--ldr",
        ldr,
        "--out",
        out,
        "--azimuths=-60.0,120.0",
        "--samples",
        "2",
        "--resolution",
        "64",
        "--ldraw-dir",
        str(library),
    ]
    # The temporary model and views are gone once the tool has answered.
    assert not Path(ldr).exists() and not Path(ldr).parent.exists()
    assert not Path(out).parent.exists()

    # Negative control: a request Blender would clamp never reaches it.
    result = _call("render_ldraw_text", {"ldr": BRICK, "resolution": 16})
    assert result.is_error
    assert _refusal(result, "render_ldraw_text") == "resolution 16 is outside 32..2048"
    assert len(blender.calls()) == 1


def test_render_file_names_the_files_the_importer_dropped(blender, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK + "1 4 0 0 0 1 0 0 0 1 0 0 0 1 nope.dat\n")
    blender.configure(missing=["nope.dat", "s\\gone.dat"])

    result = _call(
        "render_ldraw_file",
        {"path": str(model), "azimuths": "0", "resolution": 32, "samples": 1},
    )
    assert not result.is_error, _text(result)
    assert [b.type for b in result.content] == ["image", "text"]
    assert _image(result).size == (32, 32)
    assert result.content[1].text == (
        "WARNING: 2 file(s) the model references could not be found in the LDraw "
        "library and are missing from this picture: nope.dat, s\\gone.dat. Check the "
        "names; search_parts finds a part number by its description."
    )
    (argv,) = blender.calls()
    assert argv[argv.index("--ldr") + 1] == str(model)
    assert "--azimuths=0.0" in argv


def test_render_stops_on_a_refusal_and_on_a_blank_view(blender, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    args = {"path": str(model), "resolution": 32, "samples": 1}

    blender.configure(
        refused=[
            "reference '../x.dat' leaves the model's directory; refusing to follow it",
            "second",
        ]
    )
    result = _call("render_ldraw_file", args)
    assert result.is_error
    assert _refusal(result, "render_ldraw_file") == (
        "reference '../x.dat' leaves the model's directory; refusing to follow it (and 1 more)"
    )

    blender.configure(blank=[1])
    result = _call("render_ldraw_file", args)
    assert result.is_error
    assert _refusal(result, "render_ldraw_file") == (
        "blender exited 0 but 1 of 2 view(s) rendered blank -- no visible geometry. "
        "The model may be empty, hidden, or outside the camera frustum."
    )

    # Positive control: the same model and request render when nothing is wrong.
    blender.configure()
    assert _image(_ok_render(_call("render_ldraw_file", args))).size == (64, 32)
    assert len(blender.calls()) == 3


def _ok_render(result):
    assert not result.is_error, _text(result)
    return result


def test_render_refuses_a_model_past_the_size_limit_before_blender(blender, tmp_path):
    big = tmp_path / "big.ldr"
    with big.open("wb") as fh:
        fh.truncate(32 * 1024 * 1024 + 1)
    result = _call(
        "render_ldraw_file", {"path": str(big), "resolution": 32, "samples": 1}
    )
    assert result.is_error
    assert (
        _refusal(result, "render_ldraw_file")
        == f"{big} is 33554433 bytes; the limit for a model is 33554432"
    )
    missing = _call("render_ldraw_file", {"path": str(tmp_path / "absent.ldr")})
    assert missing.is_error
    assert (
        _refusal(missing, "render_ldraw_file")
        == f"no such LDraw file: {tmp_path / 'absent.ldr'}"
    )
    assert blender.calls() == []

    # Positive control: a model at the limit goes to Blender.
    with big.open("r+b") as fh:
        fh.truncate(32 * 1024 * 1024)
    _ok_render(
        _call("render_ldraw_file", {"path": str(big), "resolution": 32, "samples": 1})
    )
    assert len(blender.calls()) == 1


@pytest.mark.xfail(
    strict=True,
    reason="render.render_ldraw_report passes the model as `--ldr <path>`, so a "
    "relative path starting with '-' is read by blender_script's argparse as an option",
)
def test_a_model_whose_relative_name_starts_with_a_dash_renders(
    blender, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "car.ldr").write_text(BRICK)
    (tmp_path / "-car.ldr").write_text(BRICK)
    args = {"azimuths": "0", "resolution": 32, "samples": 1}
    # Positive control: the same model under a plain name renders.
    assert _image(
        _ok_render(_call("render_ldraw_file", {"path": "car.ldr", **args}))
    ).size == (32, 32)
    # The defect: Blender's argument parser exits 2, the render "fails".
    result = _call("render_ldraw_file", {"path": "-car.ldr", **args})
    assert not result.is_error, _text(result)
    assert _image(result).size == (32, 32)


# --------------------------------------------------------------------------
# ldraw-mcp-setup, with the network mocked
# --------------------------------------------------------------------------


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


LIBRARY_ZIP = _zip(
    {
        "ldraw/": b"",
        "ldraw/parts/": b"",
        "ldraw/parts/3001.dat": (DATA_LIBRARY / "parts" / "3001.dat").read_bytes(),
        "ldraw/LDConfig.ldr": (DATA_LIBRARY / "LDConfig.ldr").read_bytes(),
    }
)
ADDON_ZIP = _zip(
    {
        "io_scene_importldraw/__init__.py": b"bl_info = {}\n",
        "io_scene_importldraw/loadldraw/__init__.py": b"",
        "io_scene_importldraw/loadldraw/loadldraw.py": b"class FileSystem: pass\n",
    }
)
ASSET_URL = (
    "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/importldraw.zip"
)


class FakeWeb:
    """`urllib.request.urlopen` serving fixed bodies by URL, recording each request."""

    def __init__(
        self, monkeypatch, *, release=None, addon=ADDON_ZIP, library=LIBRARY_ZIP
    ):
        self.urls = []
        release = release or {
            "assets": [
                {"name": "notes.txt", "browser_download_url": "https://x/notes"},
                {"name": "importldraw.zip", "browser_download_url": ASSET_URL},
            ]
        }
        self.bodies = {
            setup_cli.LDRAW_LIBRARY_URL: library,
            setup_cli.IMPORTLDRAW_LATEST_API: json.dumps(release).encode(),
            ASSET_URL: addon,
        }
        monkeypatch.setattr(urllib.request, "urlopen", self.urlopen)

    def urlopen(self, req, timeout=None):
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        self.urls.append(url)
        return io.BytesIO(self.bodies[url])


def _setup(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", *argv])
    try:
        setup_cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def test_setup_installs_both_pieces_then_the_tools_use_them(
    monkeypatch, capsys, _clean_env
):
    home = _clean_env
    addons = home / ".config" / "blender" / "4.2" / "scripts" / "addons"
    (home / ".config" / "blender" / "4.2").mkdir(parents=True)
    web = FakeWeb(monkeypatch)

    assert _setup(monkeypatch) == 0
    out = capsys.readouterr().out
    assert (
        out.splitlines()[-2]
        == "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)"
    )
    assert web.urls == [
        setup_cli.LDRAW_LIBRARY_URL,
        setup_cli.IMPORTLDRAW_LATEST_API,
        ASSET_URL,
    ]

    lib = home / ".ldraw"
    assert sorted(p.relative_to(lib).as_posix() for p in lib.rglob("*")) == [
        "LDConfig.ldr",
        "parts",
        "parts/3001.dat",
    ]
    dest = addons / "io_scene_importldraw"
    assert (
        dest / "loadldraw" / "loadldraw.py"
    ).read_bytes() == b"class FileSystem: pass\n"
    assert (dest / "__init__.py").read_bytes() == b"bl_info = {}\n"

    # Across the boundary: the server finds the default library setup made.
    found = _ok(_call("search_parts", {"query": "2 x 4"}))
    assert found["parts"] == [{"part": "3001.dat", "description": "Brick  2 x  4"}]
    assert _ok(_call("bill_of_materials", {"ldr": BRICK}))["library"] == str(lib)

    # Negative control: a second run downloads nothing.
    web.urls.clear()
    assert _setup(monkeypatch) == 0
    assert web.urls == []
    assert "[ldraw] library already present at" in capsys.readouterr().out


def test_setup_refuses_a_zip_slip_addon_and_a_plain_http_asset(
    monkeypatch, capsys, tmp_path, _clean_env
):
    home = _clean_env
    (home / ".config" / "blender" / "4.2").mkdir(parents=True)
    evil = _zip(
        {
            "io_scene_importldraw/__init__.py": b"",
            "io_scene_importldraw/../../../../../../escaped.py": b"pwned",
        }
    )
    FakeWeb(monkeypatch, addon=evil)
    assert _setup(monkeypatch, "--skip-library") == 1
    out = capsys.readouterr().out
    assert "[addon] refusing the downloaded archive: zip member " in out
    assert (
        out.splitlines()[-1]
        == "Setup finished with warnings — see messages above for manual steps."
    )
    assert not (home / ".config" / "blender" / "4.2" / "scripts").exists()
    assert list(tmp_path.rglob("escaped.py")) == []

    web = FakeWeb(
        monkeypatch,
        release={
            "assets": [{"name": "a.zip", "browser_download_url": "http://x/a.zip"}]
        },
    )
    assert _setup(monkeypatch, "--skip-library") == 1
    assert (
        "[addon] refusing non-https asset URL from the release API: 'http://x/a.zip'"
        in capsys.readouterr().out
    )
    assert web.urls == [setup_cli.IMPORTLDRAW_LATEST_API]

    # Positive control: the good archive installs.
    FakeWeb(monkeypatch)
    assert _setup(monkeypatch, "--skip-library") == 0
    assert (
        home / ".config/blender/4.2/scripts/addons/io_scene_importldraw/__init__.py"
    ).is_file()


@pytest.mark.xfail(
    strict=True,
    reason="setup_cli.install_importldraw_addon skips EVERY Blender version once one "
    "already has the addon, so a newly installed Blender never gets it",
)
def test_setup_installs_the_addon_into_a_new_blender_version(
    monkeypatch, capsys, _clean_env
):
    home = _clean_env
    old = home / ".config/blender/4.1/scripts/addons/io_scene_importldraw"
    old.mkdir(parents=True)
    (old / "__init__.py").write_text("old\n")
    new = home / ".config/blender/4.2"
    new.mkdir(parents=True)
    FakeWeb(monkeypatch)

    assert _setup(monkeypatch, "--skip-library") == 0
    # Positive control: the version that had it keeps it.
    assert (old / "__init__.py").read_text() == "old\n"
    # The defect: 4.2 has no addon, and setup reported success.
    assert (new / "scripts/addons/io_scene_importldraw/__init__.py").is_file()


@pytest.mark.xfail(
    strict=True,
    reason="ldraw-mcp-setup expands '~' in LDRAW_LIBRARY_PATH but render.ldraw_library_dir "
    "does not, so the server refuses the library setup just installed there",
)
def test_a_library_installed_at_a_tilde_path_is_used_by_the_server(
    monkeypatch, capsys, _clean_env
):
    home = _clean_env
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    FakeWeb(monkeypatch)

    # Positive control: setup reads the same variable and installs there.
    assert _setup(monkeypatch, "--skip-addon") == 0
    assert (home / "lib" / "parts" / "3001.dat").is_file()
    assert f"[ldraw] installed at {home / 'lib'}" in capsys.readouterr().out
    # The defect: the server, given the same environment, refuses it.
    found = _call("search_parts", {"query": "2 x 4"})
    assert not found.is_error, _text(found)
    assert found.structured_content["total_matches"] == 1
