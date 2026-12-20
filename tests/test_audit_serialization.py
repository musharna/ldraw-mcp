"""Serialization audit: every format this package writes and reads back.

The wires, each driven through the real code on both ends where the package
owns both:

- MCP JSON: the dicts `bill_of_materials`, `lookup_color` and `search_parts`
  return, read back by a real MCP client from both the structured result and
  the JSON text block, with None, unicode and direct-colour ints in them
  (the parts list also over a real stdio pipe to `python -m ldraw_mcp.server`);
- LDraw model text: a file on disk (BOM, CRLF, lone CR) against the same model
  given inline, and the line rule against the importer's `readlines()`;
- Blender's command line: `render_ldraw_report` builds argv, the real
  `blender_script.parse_args` and `main` (against the fakes in blender_fake.py)
  read it back, in-process;
- the report line: `blender_script.main` prints it, `render._read_report`
  parses it, and the names reach the MCP caller;
- the host's locale codec, where the server writes the model for Blender and
  reads Blender's output: a real child interpreter in a non-UTF-8 locale, a
  real stand-in Blender executable.

Nothing here starts Blender, touches a Blender install or the network.
Each `xfail(strict=True)` reproduces one bug; its reason names it.
"""

import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from fractions import Fraction
from pathlib import Path

import blender_fake
import numpy
import pytest
from blender_fake import FakeBlender, obj
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from ldraw_mcp import bom, render, server

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src"
DATA = TESTS / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"

BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat"


def _line(colour: str, name: str) -> str:
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _stdio_server() -> StdioServerParameters:
    """`python -m ldraw_mcp.server` as a real child process. `Client(server.mcp)`
    dispatches in process with no JSON-RPC framing, so only this transport
    serializes the structured result the way a real client receives it."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LDRAW_LIBRARY_PATH": os.environ["LDRAW_LIBRARY_PATH"],
        "LDRAW_MCP_DISABLE": "1",
    }
    return StdioServerParameters(
        command=sys.executable, args=["-m", "ldraw_mcp.server"], env=env
    )


def _call(tool: str, args: dict, transport: str = "memory"):
    assert transport in ("memory", "stdio"), transport
    target = server.mcp if transport == "memory" else _stdio_server()

    async def go():
        async with Client(target) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def _typed(value):
    """`value` with every scalar paired with its type, so that `==` tells
    False from 0 and True from 1, which plain JSON-document equality does not."""
    if isinstance(value, dict):
        return {key: _typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_typed(item) for item in value]
    return (type(value), value)


def _texts(result) -> list[str]:
    return [b.text for b in result.content if b.type == "text"]


def _images(result) -> int:
    return sum(b.type == "image" for b in result.content)


@pytest.fixture
def library(monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    return FIXTURE_LIBRARY


@pytest.fixture
def no_library(monkeypatch, tmp_path):
    """No override, and a HOME with no ~/.ldraw: the tools run library-less."""
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    assert render.ldraw_library_dir() is None  # /usr/share/ldraw would void this


# --------------------------------------------------------------------------
# MCP JSON: what the query tools return, read back by a client
# --------------------------------------------------------------------------

# A sub-model with a unicode name and a part name with spaces and non-ASCII,
# a direct colour inherited through colour 16, a code LDConfig lacks, and a
# library part, so every kind of value a row holds is in one model.
MODEL = "\n".join(
    [
        "0 FILE Façade 日本.ldr",
        _line("0x2FF8800", "wing  ünit.ldr"),
        _line("0x2FF8800", "wing  ünit.ldr"),
        BRICK,
        "0 FILE wing  ünit.ldr",
        _line("16", "brïque 日本.dat"),
        _line("9999", "3001.dat"),
        "",
    ]
)

ROWS_WITH_LIBRARY = [
    {
        "part": "3001.dat",
        "description": "Brick  2 x  4",
        "in_library": True,
        "color_code": 4,
        "color_name": "Red",
        "color_rgb": "#B40000",
        "color_known": True,
        "quantity": 1,
    },
    {
        "part": "3001.dat",
        "description": "Brick  2 x  4",
        "in_library": True,
        "color_code": 9999,
        "color_name": None,
        "color_rgb": None,
        "color_known": False,
        "quantity": 2,
    },
    {
        "part": "brïque 日本.dat",
        "description": None,
        "in_library": False,
        "color_code": 0x2FF8800,
        "color_name": None,
        "color_rgb": "#FF8800",
        "color_known": True,
        "quantity": 2,
    },
]


@pytest.mark.parametrize("transport", ["memory", "stdio"])
def test_bill_of_materials_survives_the_mcp_json_wire_exactly(library, transport):
    result = _call("bill_of_materials", {"ldr": MODEL}, transport)

    assert not result.is_error
    expected = {
        "model": "façade 日本.ldr",
        "library": str(FIXTURE_LIBRARY),
        "rows": ROWS_WITH_LIBRARY,
        "total_parts": 5,
        "unknown_color_codes": [9999],
        "parts_not_in_library": ["brïque 日本.dat"],
    }
    # The JSON text block and the structured result carry the same document,
    # and it is the direct call's, value for value and type for type: every
    # None an explicit null (not dropped, not "None"), every False `false`
    # (not 0). The text's whitespace is the SDK's choice and is not asserted:
    # mcp <= 2.3 indented it, mcp 2.4 sends it compact.
    (text,) = _texts(result)
    assert _typed(json.loads(text)) == _typed(expected)
    assert _typed(result.structured_content) == _typed(expected)
    assert bom.bill_of_materials(text=MODEL, library=library) == expected

    # Negative control in the same test: a model the parser refuses comes
    # back as a refusal naming the line, not as a document.
    bad = _call(
        "bill_of_materials",
        {"ldr": "1 red 0 0 0 1 0 0 0 1 0 0 0 1 x.dat\n"},
        transport,
    )
    assert bad.is_error
    assert _texts(bad) == [
        (
            "Error executing tool bill_of_materials: inline.ldr:1: colour 'red' "
            "is neither a code nor 0x2RRGGBB"
        )
    ]


def test_bill_of_materials_without_a_library_sends_null_not_false(no_library):
    """Without a library `in_library`, names and `color_known` are unknown: null
    on the wire. A False there would list every part as not in the library."""
    result = _call("bill_of_materials", {"ldr": MODEL})

    assert not result.is_error
    rows = json.loads(_texts(result)[0])["rows"]
    assert [(r["part"], r["color_code"], r["quantity"]) for r in rows] == [
        ("3001.dat", 4, 1),
        ("3001.dat", 9999, 2),
        ("brïque 日本.dat", 0x2FF8800, 2),
    ]
    assert [
        (r["description"], r["in_library"], r["color_name"], r["color_known"])
        for r in rows
    ] == [(None, None, None, None), (None, None, None, None), (None, None, None, True)]
    # A direct colour needs no library: its RGB still crosses the wire.
    assert [r["color_rgb"] for r in rows] == [None, None, "#FF8800"]
    doc = result.structured_content
    assert (
        doc["library"],
        doc["unknown_color_codes"],
        doc["parts_not_in_library"],
    ) == (
        None,
        [],
        [],
    )


def test_lookup_color_round_trips_codes_names_and_direct_colours(library):
    red = {
        "code": 4,
        "name": "Red",
        "rgb": "#B40000",
        "edge": "#333333",
        "alpha": None,
        "finish": None,
    }
    direct = {
        "code": 0x2FF8800,
        "name": None,
        "rgb": "#FF8800",
        "edge": None,
        "alpha": None,
        "finish": None,
        "direct": True,
    }
    cases = {
        "4": {"query": "4", "by": "code", "matches": [red]},
        "0x2ff8800": {"query": "0x2ff8800", "by": "code", "matches": [direct]},
        # unknown code: an empty list, not null
        "9999": {"query": "9999", "by": "code", "matches": []},
    }
    for query, expected in cases.items():
        result = _call("lookup_color", {"query": query})
        assert not result.is_error, query
        assert json.loads(_texts(result)[0]) == expected, query
        assert result.structured_content == expected, query

    by_name = _call("lookup_color", {"query": " red "}).structured_content
    assert by_name["query"] == " red "  # the caller's query, echoed unstripped
    assert by_name["by"] == "name"
    assert by_name["matches"][0] == red  # exact name first

    # Negative control: an empty query is a refusal with the reason.
    empty = _call("lookup_color", {"query": "  "})
    assert empty.is_error
    assert _texts(empty) == [
        (
            "Error executing tool lookup_color: empty colour query; give a code or "
            "part of a name"
        )
    ]


def test_ldconfig_with_a_byte_order_mark_is_read_whole(tmp_path):
    """LDConfig.ldr is read as utf-8-sig: a BOM before the first `0 !COLOUR`
    would otherwise make its first token `\\ufeff0` and drop that colour."""
    lib = tmp_path / "lib"
    lib.mkdir()
    text = (
        "0 !COLOUR Black CODE 0 VALUE #1B2A34 EDGE #808080\r\n"
        "0 !COLOUR Trans_Clear CODE 47 VALUE #FCFCFC EDGE #C3C3C3 ALPHA 128\r\n"
        "0 !COLOUR Chrome_Gold CODE 334 VALUE #BBA53D EDGE #BBB23D CHROME\r\n"
    )
    (lib / "LDConfig.ldr").write_bytes(b"\xef\xbb\xbf" + text.encode("utf-8"))

    colours = bom.load_colours(lib)

    assert colours == {
        0: {
            "code": 0,
            "name": "Black",
            "rgb": "#1B2A34",
            "edge": "#808080",
            "alpha": None,
            "finish": None,
        },
        47: {
            "code": 47,
            "name": "Trans_Clear",
            "rgb": "#FCFCFC",
            "edge": "#C3C3C3",
            "alpha": 128,
            "finish": None,
        },
        334: {
            "code": 334,
            "name": "Chrome_Gold",
            "rgb": "#BBA53D",
            "edge": "#BBB23D",
            "alpha": None,
            "finish": "CHROME",
        },
    }
    # Negative control: a non-integer ALPHA is refused by line, not skipped.
    (lib / "LDConfig.ldr").write_text(
        text + "0 !COLOUR Odd CODE 5 VALUE #000000 ALPHA half\n", encoding="utf-8"
    )
    with pytest.raises(bom.LDrawLibraryError) as info:
        bom.load_colours(lib)
    assert str(info.value) == "LDConfig.ldr:4: ALPHA 'half' is not an integer"


def test_search_parts_headers_in_any_encoding_reach_the_caller_as_text(
    tmp_path, monkeypatch
):
    """Part headers are read utf-8-sig with errors=replace: a BOM is dropped, an
    undecodable byte becomes U+FFFD, and either way the result is JSON text."""
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    (lib / "parts" / "1.dat").write_bytes(
        b"\xef\xbb\xbf0 Brique  1 x 1 \xc3\xa9tag\xc3\xa8re\r\n0 Name: 1.dat\r\n"
    )
    (lib / "parts" / "2.dat").write_bytes(b"0 Brick  1 x 2 caf\xe9\n")
    (lib / "parts" / "3.dat").write_bytes("0 Brick  日本 \u2028x\n".encode())
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(lib))
    bom._HEADER_CACHE.clear()

    result = _call("search_parts", {"query": "1 x"})

    assert not result.is_error
    expected = {
        "query": "1 x",
        "total_matches": 2,
        "truncated": False,
        "parts": [
            {"part": "1.dat", "description": "Brique  1 x 1 étagère"},
            {"part": "2.dat", "description": "Brick  1 x 2 caf\ufffd"},
        ],
    }
    assert json.loads(_texts(result)[0]) == expected
    assert result.structured_content == expected
    # The third header keeps its U+2028: readline() ends a line only at \n.
    found = _call("search_parts", {"query": "日本"}).structured_content
    assert found["parts"] == [{"part": "3.dat", "description": "Brick  日本 \u2028x"}]
    # Negative control: a limit past the cap is refused with the bound.
    over = _call("search_parts", {"query": "brick", "limit": 201})
    assert over.is_error
    assert _texts(over) == [
        "Error executing tool search_parts: limit must be between 1 and 200, got 201"
    ]


def test_a_lone_surrogate_from_the_json_wire_is_a_refusal_not_a_crash(library):
    """JSON can carry `\\ud800`, which no UTF-8 file can hold. Both tools that
    take model text must say so to the caller, not answer `Error executing
    tool` with the reason left in the server log."""
    text = BRICK[:-8] + "\ud800.dat\n"
    for tool, key in (("bill_of_materials", "ldr"), ("render_ldraw_text", "ldr")):
        result = _call(tool, {key: text})
        assert result.is_error, tool
        assert _texts(result) == [
            (
                f"Error executing tool {tool}: 'utf-8' codec can't encode character "
                f"'\\ud800' in position {len(BRICK) - 8}: surrogates not allowed"
            )
        ], tool

    # Positive control: the same line with a real non-ASCII character counts.
    ok = _call("bill_of_materials", {"ldr": BRICK[:-8] + "é.dat\n"})
    assert not ok.is_error
    assert [(r["part"], r["quantity"]) for r in ok.structured_content["rows"]] == [
        ("é.dat", 1)
    ]


# --------------------------------------------------------------------------
# LDraw model text: on disk against inline
# --------------------------------------------------------------------------

MPD = [
    "0 FILE Main Façade.ldr",
    _line("4", "Sub Ünit.ldr"),
    _line("1", "sub ünit.LDR"),
    _line("0x2ABCDEF", "s\\3001s01.dat"),
    "0 NOFILE",
    "0 FILE sub ünit.ldr",
    _line("16", "3001.dat"),
    _line("16", "brïque.dat"),
    "0 NOFILE",
]


@pytest.mark.parametrize(
    ("label", "prefix", "eol"),
    [
        ("LF", b"", "\n"),
        ("CRLF + BOM", b"\xef\xbb\xbf", "\r\n"),
        ("lone CR", b"", "\r"),
    ],
)
def test_a_model_read_from_disk_counts_the_same_as_its_text(
    tmp_path, label, prefix, eol
):
    model = tmp_path / "model.mpd"
    model.write_bytes(prefix + eol.join(MPD).encode("utf-8") + eol.encode())

    on_disk = bom.bill_of_materials(path=model)
    inline = bom.bill_of_materials(text="\n".join(MPD))

    counts = [(r["part"], r["color_code"], r["quantity"]) for r in on_disk["rows"]]
    assert counts == [
        ("3001.dat", 1, 1),
        ("3001.dat", 4, 1),
        ("brïque.dat", 1, 1),
        ("brïque.dat", 4, 1),
        ("s/3001s01.dat", 0x2ABCDEF, 1),
    ], label
    assert on_disk["model"] == inline["model"] == "main façade.ldr", label
    assert on_disk["rows"] == inline["rows"], label

    # Negative control, same file name: Latin-1 bytes are refused, by name.
    model.write_bytes(prefix + "0 FILE caf\xe9.ldr\n".encode("latin-1") + b"\n")
    with pytest.raises(bom.LDrawModelError) as info:
        bom.bill_of_materials(path=model)
    assert str(info.value).startswith(f"{model} is not UTF-8 text: ")


def test_only_cr_and_lf_end_an_ldraw_line():
    # Positive control: on its own line the brick is counted.
    assert bom.bill_of_materials(text=f"0 note\n{BRICK}\n")["total_parts"] == 1
    # What ImportLDraw reads: one line, a comment, for every separator here.
    separators = ["\u2028", "\u2029", "\x85", "\x0c", "\x0b", "\x1c", "\x1d", "\x1e"]
    for sep in separators:
        assert io.StringIO(f"0 note{sep}{BRICK}\n").readlines() == [
            f"0 note{sep}{BRICK}\n"
        ]
    totals = {
        sep: bom.bill_of_materials(text=f"0 note{sep}{BRICK}\n")["total_parts"]
        for sep in separators
    }
    assert totals == dict.fromkeys(separators, 0)


# --------------------------------------------------------------------------
# Blender's command line and report line, both ends in-process
# --------------------------------------------------------------------------


@pytest.fixture
def blender_in_process(monkeypatch, tmp_path, library):
    """`subprocess.run` replaced by the real blender_script.main, run in this
    process on the argv render_ldraw_report built, against FakeBlender. What the
    script printed is handed back as its stdout, as Blender would."""
    stand_in = tmp_path / "bin" / "blender"
    stand_in.parent.mkdir()
    stand_in.write_text("not run\n")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(stand_in))
    seen = {}

    def configure(references=(), found=None):
        seen["references"], seen["found"] = list(references), dict(found or {})

    def run(cmd, **kwargs):
        # The render's own process group: a pid, so its type is what is pinned.
        assert isinstance(kwargs.pop("process_group"), int)
        assert kwargs == {
            "capture_output": True,
            "encoding": "utf-8",
            "errors": "replace",
            "timeout": 600,
            "check": False,
        }
        fake = FakeBlender(
            monkeypatch,
            references=seen.get("references", []),
            library=seen.get("found", {}),
            meshes=[obj("MESH")],
        )
        script = blender_fake.load(
            monkeypatch,
            bpy=fake.bpy,
            addon_utils=fake.addon_utils,
            mathutils=blender_fake.mathutils_module(),
        )
        monkeypatch.setattr(sys, "argv", list(cmd))
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                seen["args"] = script.parse_args()
                script.main()
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
            except Exception:  # noqa: BLE001 - Blender prints it and exits 1
                traceback.print_exc()
                code = 1
        seen["imported"] = [
            j[1]["filepath"] for j in fake.journal if j[0] == "importldraw"
        ]
        for entry in fake.journal:
            if entry[0] == "render":
                shutil.copyfile(VIEW, entry[2]["filepath"])
        return subprocess.CompletedProcess(cmd, code, out.getvalue(), err.getvalue())

    monkeypatch.setattr(render.subprocess, "run", run)
    configure.seen = seen
    return configure


def _model(folder: Path, name: str = "model.ldr") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_text(BRICK + "\n", encoding="utf-8")
    return path


def test_numbers_cross_blenders_command_line_unchanged(blender_in_process, tmp_path):
    model = _model(tmp_path / "modèle 日本", "a b.ldr")
    azimuths = [-60, 120.5, numpy.float64(-0.25), 1e-07, Fraction(3, 1), -1e16]

    result = render.render_ldraw_report(
        str(model),
        str(tmp_path / "out.png"),
        azimuths=azimuths,
        samples=numpy.int64(3),
        resolution=32,
    )

    args = blender_in_process.seen["args"]
    assert args.azimuths == [
        -60.0,
        120.5,
        -0.25,
        1e-07,
        3.0,
        -1e16,
    ]
    assert (args.samples, args.resolution) == (3, 32)
    assert (args.ldr, args.ldraw_dir) == (str(model), str(FIXTURE_LIBRARY))
    assert blender_in_process.seen["imported"] == [str(model)]
    assert result == render.RenderResult(str(tmp_path / "out.png"), ())
    assert (tmp_path / "out.png").is_file()

    # Negative control: a non-finite azimuth never reaches the command line.
    blender_in_process.seen.clear()
    with pytest.raises(ValueError, match=r"^azimuth nan is not a finite number"):
        render.render_ldraw_report(
            str(model), str(tmp_path / "x.png"), azimuths=[float("nan")]
        )
    assert "args" not in blender_in_process.seen


def test_a_fraction_azimuth_is_rendered_or_refused_before_blender(
    blender_in_process, tmp_path
):
    model = _model(tmp_path / "m")
    # Positive control: a whole Fraction prints as "3" and renders.
    ok = render.render_ldraw_report(
        str(model), str(tmp_path / "ok.png"), azimuths=[Fraction(3)], resolution=32
    )
    assert ok.missing_files == ()

    render.check_render_request([Fraction(1, 3)], 32, 32)  # accepted up front
    result = render.render_ldraw_report(
        str(model), str(tmp_path / "out.png"), azimuths=[Fraction(1, 3)], resolution=32
    )
    assert result.missing_files == ()
    args = blender_in_process.seen["args"]
    assert args.azimuths == [float(Fraction(1, 3))]


def test_a_model_path_that_starts_with_a_dash_reaches_the_importer(
    blender_in_process, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    # Positive control: the same file under a name without the dash renders.
    # render.py names the model to Blender absolutely (#119), so a relative
    # name that starts with '-' cannot be read as an option.
    _model(tmp_path, "plain.ldr")
    render.render_ldraw_report("plain.ldr", str(tmp_path / "a.png"), resolution=32)
    assert blender_in_process.seen["imported"] == [str(Path.cwd() / "plain.ldr")]

    _model(tmp_path, "-dash.ldr")
    render.render_ldraw_report("-dash.ldr", str(tmp_path / "b.png"), resolution=32)
    assert blender_in_process.seen["imported"] == [str(Path.cwd() / "-dash.ldr")]


ODD_NAMES = [
    "brïque 日本.dat",  # non-ASCII, a space
    's\\3001s01 "q".dat',  # the LDraw separator, double quotes
    "tab\there.dat",
    "emoji 🧱.dat",  # outside the BMP: a surrogate pair in JSON
    "line\u2028sep.dat",
]


def test_missing_names_cross_the_report_line_to_the_caller_exactly(
    blender_in_process,
):
    """blender_script prints the names the importer did not find; render.py
    parses them back; the server names them in its warning. Each step is the
    real code, so the names must arrive as the importer passed them."""
    blender_in_process(
        references=["3001.dat", *ODD_NAMES, ODD_NAMES[0]],
        found={"3001.dat": str(FIXTURE_LIBRARY / "parts" / "3001.dat")},
    )

    result = _call("render_ldraw_text", {"ldr": BRICK + "\n", "azimuths": "0"})

    assert not result.is_error, _texts(result)
    assert _images(result) == 1
    # Each name once, in the order looked up, byte for byte.
    assert _texts(result) == [server._missing_files_warning(tuple(ODD_NAMES))]
    for name in ODD_NAMES:
        assert name in _texts(result)[0]


def test_a_refusal_crosses_the_report_line_with_its_message_intact(
    blender_in_process,
):
    blender_in_process(references=["3001.dat", "..\\sécret 日本.ldr", "9.dat"])

    result = _call("render_ldraw_text", {"ldr": BRICK + "\n", "azimuths": "0"})

    assert result.is_error
    expected = bom.LDrawModelError(
        "reference '../sécret 日本.ldr' leaves the model's directory; "
        "refusing to follow it"
    )
    with pytest.raises(bom.LDrawModelError) as info:
        bom.check_reference("..\\sécret 日本.ldr")
    assert str(info.value) == str(expected)
    assert _texts(result) == [f"Error executing tool render_ldraw_text: {expected}"]

    # Positive control: without the refused name the same model renders.
    blender_in_process(references=["9.dat"])
    ok = _call("render_ldraw_text", {"ldr": BRICK + "\n", "azimuths": "0"})
    assert not ok.is_error
    assert _texts(ok) == [server._missing_files_warning(("9.dat",))]


# --------------------------------------------------------------------------
# The host's locale codec: a real child interpreter, a real stand-in Blender
# --------------------------------------------------------------------------

UNICODE_MODEL = "0 Name: Façade 日本\n" + BRICK + "\n"
ASCII_MODEL = "0 Name: Facade\n" + BRICK + "\n"


def _non_utf8_child(tmp_path: Path, body: str, payload: dict, env: dict) -> dict:
    """Run `body` in a fresh interpreter whose locale codec is ASCII, as on a
    host whose locale is not UTF-8 (Windows' cp1252, a POSIX locale with
    coercion off). `payload` goes in and the result comes out as ASCII JSON
    files, so neither crosses the child's own codec."""
    inp, out = tmp_path / "in.json", tmp_path / "out.json"
    inp.write_text(json.dumps(payload), encoding="ascii")
    script = tmp_path / "child.py"
    script.write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "payload = json.loads(Path(sys.argv[1]).read_text(encoding='ascii'))\n"
        "result = {}\n" + body + "\n"
        "Path(sys.argv[2]).write_text(json.dumps(result), encoding='ascii')\n",
        encoding="utf-8",
    )
    child_env = {
        k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))
    }
    child_env.update(
        LC_ALL="C",
        PYTHONUTF8="0",
        PYTHONCOERCECLOCALE="0",
        PYTHONPATH=str(SRC),
        HOME=str(tmp_path / "home"),
        **env,
    )
    child_env.pop("LDRAW_MCP_DISABLE", None)
    proc = subprocess.run(
        [sys.executable, str(script), str(inp), str(out)],
        env=child_env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    result = json.loads(out.read_text(encoding="ascii"))
    # The precondition: without it every assertion below is vacuous.
    assert result["codec"] == "ANSI_X3.4-1968"
    return result


def test_render_ldraw_text_hands_blender_utf8_whatever_the_host_locale(tmp_path):
    body = """
import locale
from ldraw_mcp import render, server
result["codec"] = locale.getpreferredencoding(False)
written = {}
def report(ldr_path, output_png, **kwargs):
    written["hex"] = Path(ldr_path).read_bytes().hex()
    Path(output_png).write_bytes(Path(payload["view"]).read_bytes())
    return render.RenderResult(output_png, ())
render.render_ldraw_report = report
for key in ("ascii", "unicode"):
    written.clear()
    try:
        server.render_ldraw_text(payload[key], azimuths="0")
        result[key] = written["hex"]
    except Exception as exc:
        result[key] = f"{type(exc).__name__}: {exc}"
    rows = server.bill_of_materials(ldr=payload[key])["rows"]
    result[key + "_bom"] = [(r["part"], r["quantity"]) for r in rows]
"""
    payload = {"ascii": ASCII_MODEL, "unicode": UNICODE_MODEL, "view": str(VIEW)}
    result = _non_utf8_child(tmp_path, body, payload, {})

    # Positive controls: ASCII model text reaches Blender byte for byte, and
    # the parts list reads the unicode model on this same host.
    assert result["ascii"] == ASCII_MODEL.encode("utf-8").hex()
    assert result["ascii_bom"] == result["unicode_bom"] == [["3001.dat", 1]]
    # The LDraw standard and the importer's first choice: UTF-8.
    assert result["unicode"] == UNICODE_MODEL.encode("utf-8").hex()


STAND_IN = """\
import json, shutil, sys
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text(encoding="ascii"))
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
shutil.copyfile(plan["view"], f"{out}_0.png")
# Bytes, as Blender writes them: its own Python prints UTF-8.
sys.stdout.buffer.write(plan["log"].encode("utf-8"))
sys.stdout.buffer.write((plan["report"] + "\\n").encode("ascii"))
sys.stdout.buffer.flush()
"""


def test_blenders_output_is_read_whatever_the_host_locale(tmp_path):
    missing = "brique_é.dat"
    report = render.REPORT_PREFIX + json.dumps({"missing": [missing], "refused": []})
    stand_ins = {}
    for key, log in (("ascii", ""), ("unicode", f"Missing file {missing}\n")):
        program = tmp_path / key / "blender"
        program.parent.mkdir()
        program.write_text(f"#!{sys.executable}\n" + STAND_IN, encoding="utf-8")
        program.chmod(0o755)
        plan = {"view": str(VIEW), "log": log, "report": report}
        program.with_suffix(".json").write_text(json.dumps(plan), encoding="ascii")
        stand_ins[key] = str(program)
    model = _model(tmp_path / "m")

    body = """
import locale, os
from ldraw_mcp import render
result["codec"] = locale.getpreferredencoding(False)
for key, program in payload["blenders"].items():
    os.environ["LDRAW_MCP_BLENDER"] = program
    try:
        done = render.render_ldraw_report(
            payload["model"], payload["out"] + key + ".png",
            azimuths=[0.0], samples=1, resolution=32,
        )
        result[key] = list(done.missing_files)
    except Exception as exc:
        result[key] = f"{type(exc).__name__}: {exc}"
"""
    payload = {"blenders": stand_ins, "model": str(model), "out": str(tmp_path / "o")}
    result = _non_utf8_child(
        tmp_path, body, payload, {"LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY)}
    )

    # Positive control: the report alone (JSON escapes the é) is read back.
    assert result["ascii"] == [missing]
    # The importer's own log line names the same file in UTF-8.
    assert result["unicode"] == [missing]
