"""Documentation drift audit: what README.md, docs/, SECURITY.md and the
docstrings show, run against the real code.

Every example, command, flag, tool name, default and message the docs show is
read from the doc text where it can be (the README tool table, the env-var
table, the bounds in a tool's docstring, the known answers in
bench/cases.json) and checked against the code, so a doc edit and a code edit
that stop agreeing fail here.

Boundaries driven for real, not faked: the MCP server over stdio as a separate
process (`ldraw-mcp`, `python -m ldraw_mcp.server`), and the Blender
subprocess, whose binary is a stand-in script on disk that records its argv
and writes PNG views, so the real `subprocess.run`, report parsing, blank
check and stitch all run. No real Blender is started or installed into; every
HOME, addon folder and library target is under tmp_path; every download in
ldraw-mcp-setup is replaced, and a real network call fails the test.

Each xfail(strict=True) test reproduces a doc/code disagreement that is a bug
today; see its reason.
"""

import ast
import asyncio
import base64
import inspect
import io
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import urllib.request
import zipfile
from importlib import metadata
from pathlib import Path

import blender_fake
import pytest
from addon_report import ADDON_LINE
from mcp import ClientSession, StdioServerParameters
from mcp.client import Client
from mcp.client.stdio import stdio_client
from PIL import Image

from ldraw_mcp import __version__, server, setup_cli
from ldraw_mcp import bom as ldraw_bom
from ldraw_mcp import render as ldraw_render

ROOT = Path(__file__).resolve().parents[1]
README = (ROOT / "README.md").read_text(encoding="utf-8")
SECURITY = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
CONTRIBUTING = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
BENCHMARK = (ROOT / "docs" / "BENCHMARK.md").read_text(encoding="utf-8")
CASES = json.loads((ROOT / "bench" / "cases.json").read_text(encoding="utf-8"))
LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
ENV_VARS = ("LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH", "LDRAW_MCP_DISABLE")


# ---------------------------------------------------------------- fixtures


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Every download is replaced per test; anything that slips through fails."""

    def refuse(*args, **kwargs):
        raise AssertionError(f"real network call attempted: {args!r}")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


@pytest.fixture
def home(monkeypatch, tmp_path):
    """A fresh HOME, no ldraw-mcp variables set, PATH without any blender."""
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    empty = tmp_path / "emptybin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    return h


FAKE_BLENDER = r"""
import json, os, sys, time
from PIL import Image, ImageDraw

argv = sys.argv[1:]
with open(os.environ["FAKE_BLENDER_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")
if os.environ.get("FAKE_BLENDER_HANG"):
    time.sleep(60)  # stands in for a Blender that never finishes
rest = argv[argv.index("--") + 1 :]


def opt(name):
    for i, a in enumerate(rest):
        if a == name:
            return rest[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]


out, res = opt("--out"), int(opt("--resolution"))
missing = json.loads(os.environ.get("FAKE_BLENDER_MISSING", "[]"))
print("LDRAW_MCP_REPORT " + json.dumps({"missing": missing, "refused": []}), flush=True)
for i, _ in enumerate(opt("--azimuths").split(",")):
    im = Image.new("RGB", (res, res), (255, 255, 255))
    ImageDraw.Draw(im).rectangle([res // 4, res // 4, res // 2, res // 2], fill=(0, 0, 0))
    im.save(f"{out}_{i}.png")
"""


class FakeBlender:
    """An executable `blender` on disk that logs its argv and renders squares."""

    def __init__(self, directory: Path, monkeypatch):
        directory.mkdir(parents=True, exist_ok=True)
        script = directory / "fake_blender.py"
        script.write_text(FAKE_BLENDER)
        self.path = directory / "blender"
        self.path.write_text(
            "#!/bin/sh\nexec "
            f'{shlex.quote(sys.executable)} {shlex.quote(str(script))} "$@"\n'
        )
        self.path.chmod(0o755)
        self.log = directory / "argv.jsonl"
        monkeypatch.setenv("FAKE_BLENDER_LOG", str(self.log))

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


@pytest.fixture
def blender(home, monkeypatch, tmp_path):
    """The fake Blender named by LDRAW_MCP_BLENDER, the test library by
    LDRAW_LIBRARY_PATH: everything a render needs, no real Blender."""
    fake = FakeBlender(tmp_path / "fakeblender", monkeypatch)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(fake.path))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    return fake


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _tools():
    async def go():
        async with Client(server.mcp) as client:
            return (await client.list_tools()).tools

    return {t.name: t for t in asyncio.run(go())}


def _text(result) -> str:
    return "".join(b.text for b in result.content if b.type == "text")


def _refusal(name: str, message: str) -> str:
    """What the caller reads for a refusal: the message, intact."""
    return f"Error executing tool {name}: {message}"


def _png_size(block) -> tuple[int, int]:
    with Image.open(io.BytesIO(base64.b64decode(block.data))) as im:
        return im.size


def _section(markdown: str, heading: str) -> str:
    start = markdown.index(f"\n{heading}\n")
    level = heading.split(" ")[0]
    rest = markdown[start + len(heading) + 2 :]
    nxt = re.search(rf"^{re.escape(level)} ", rest, flags=re.MULTILINE)
    return rest[: nxt.start()] if nxt else rest


def _table(section: str) -> list[list[str]]:
    rows = [ln for ln in section.splitlines() if ln.startswith("|")]
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows[2:]]


def _signature(doc_sig: str) -> tuple[str, list[tuple[str, object]]]:
    """`name(a, b="x", c=1)` -> ("name", [("a", REQUIRED), ("b", "x"), ("c", 1)])."""
    fn = ast.parse(f"def {doc_sig}: pass").body[0]
    names = [a.arg for a in fn.args.args]
    defaults = [ast.literal_eval(d) for d in fn.args.defaults]
    padded = [inspect.Parameter.empty] * (len(names) - len(defaults)) + defaults
    return fn.name, list(zip(names, padded, strict=True))


def _code_signature(fn) -> list[tuple[str, object]]:
    return [(p.name, p.default) for p in inspect.signature(fn).parameters.values()]


def _schema_signature(tool) -> list[tuple[str, object]]:
    props = tool.input_schema["properties"]
    return [(k, v.get("default", inspect.Parameter.empty)) for k, v in props.items()]


# ------------------------------------------------- tool names and signatures


def _readme_tools() -> dict[str, list[tuple[str, object]]]:
    table = _table(_section(README, "## Tools"))
    return dict(_signature(row[0].strip("`")) for row in table)


def test_readme_tool_table_is_the_advertised_tool_list_with_its_defaults():
    documented = _readme_tools()
    advertised = _tools()
    assert (
        sorted(documented)
        == sorted(advertised)
        == [
            "bill_of_materials",
            "check_renderer",
            "lookup_color",
            "render_ldraw_file",
            "render_ldraw_text",
            "search_parts",
        ]
    )
    for name, sig in documented.items():
        assert _code_signature(getattr(server, name)) == sig, name
        assert _schema_signature(advertised[name]) == sig, name
        required = [p for p, d in sig if d is inspect.Parameter.empty]
        assert sorted(advertised[name].input_schema.get("required", [])) == sorted(
            required
        ), name
    # Control: the comparison sees a changed default.
    _, drifted = _signature(
        'render_ldraw_file(path, azimuths="-60,120", resolution=641, samples=24)'
    )
    assert drifted != _code_signature(server.render_ldraw_file)


def test_server_docstring_and_benchmark_list_the_same_six_tools():
    advertised = sorted(_tools())
    in_docstring = sorted(re.findall(r"^  (\w+)\(", server.__doc__, flags=re.MULTILINE))
    assert in_docstring == advertised
    line = next(
        ln for ln in BENCHMARK.splitlines() if ln.startswith("| ldraw-mcp | with")
    )
    listed = re.search(r"\| 6: ([\w, ]+) \|", line).group(1).split(", ")
    assert listed == advertised
    # Control: a seventh tool would not match the documented six.
    assert sorted([*listed, "extra_tool"]) != advertised


def test_tool_descriptions_are_the_function_docstrings():
    advertised = _tools()
    for name, tool in advertised.items():
        doc = inspect.getdoc(getattr(server, name))
        assert tool.description.split("\n")[0] == doc.split("\n")[0], name
    assert "Bounds: resolution 32..2048" in advertised["render_ldraw_file"].description
    assert "Bounds:" not in advertised["lookup_color"].description


def test_quickstart_commands_are_the_installed_entry_points():
    scripts = {
        ep.name: ep.value
        for ep in metadata.entry_points(group="console_scripts")
        if ep.dist is not None and ep.dist.name == "ldraw-mcp"
    }
    quick = _section(README, "## Quickstart")
    commands = re.findall(r"^(ldraw-mcp\S*)$", quick, flags=re.MULTILINE)
    assert commands == ["ldraw-mcp-setup"]
    assert "claude mcp add ldraw -- ldraw-mcp" in quick
    assert scripts == {
        "ldraw-mcp": "ldraw_mcp.server:main",
        "ldraw-mcp-setup": "ldraw_mcp.setup_cli:main",
    }
    # The name registered in the quickstart is the server's own name.
    assert server.mcp.name == "ldraw"
    assert json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["ldraw"][
        "args"
    ] == ["ldraw-mcp"]


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(None, id="ldraw-mcp"),
        pytest.param([sys.executable, "-m", "ldraw_mcp.server"], id="python -m"),
    ],
)
def test_the_documented_server_commands_serve_mcp_over_stdio(
    command, home, monkeypatch
):
    """server.py docstring: `Run (stdio): ldraw-mcp / python -m ldraw_mcp.server`."""
    if command is None:
        exe = Path(sys.executable).parent / "ldraw-mcp"
        assert exe.is_file(), "the README quickstart's `ldraw-mcp` is not installed"
        command = [str(exe)]
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    model = ROOT / "bench" / "cases" / "c01_flat.ldr"
    params = StdioServerParameters(
        command=command[0], args=command[1:], env=dict(os.environ)
    )

    async def go():
        async with (
            stdio_client(params) as (read, write),
            ClientSession(read, write) as session,
        ):
            init = await session.initialize()
            tools = sorted(t.name for t in (await session.list_tools()).tools)
            good = await session.call_tool("bill_of_materials", {"path": str(model)})
            bad = await session.call_tool("bill_of_materials", {})
            return init, tools, good, bad

    init, tools, good, bad = asyncio.run(go())
    assert (init.server_info.name, init.server_info.version) == ("ldraw", __version__)
    assert tools == sorted(_readme_tools())
    assert not good.is_error
    assert good.structured_content["total_parts"] == 3
    assert bad.is_error
    assert _text(bad) == _refusal(
        "bill_of_materials", "give exactly one of `path` and `ldr`"
    )


# --------------------------------------------------- environment variables


def test_readme_env_table_names_the_variables_the_code_reads():
    documented = [
        row[0].strip("`")
        for row in _table(_section(README, "### Environment variables"))
    ]
    assert sorted(documented) == sorted(ENV_VARS)
    source = Path(ldraw_render.__file__).read_text()
    read = set(re.findall(r'os\.environ\.get\("([A-Z_]+)"\)', source))
    assert read == set(ENV_VARS)
    for var in ENV_VARS:
        assert re.search(rf"^  {var} ", ldraw_render.__doc__, flags=re.MULTILINE), var
    # Control: the regex finds what is there and nothing that is not.
    assert "LDRAW_MCP_NOPE" not in read


def test_a_blender_override_that_names_nothing_is_refused_not_skipped(
    blender, monkeypatch, tmp_path
):
    """README env table + Troubleshooting: the variable's own message, and the
    PATH blender is not used instead."""
    on_path = FakeBlender(tmp_path / "pathbin", monkeypatch)
    monkeypatch.setenv("PATH", str(on_path.path.parent))
    assert ldraw_render.find_blender() == str(blender.path)  # control: set + exists
    gone = str(tmp_path / "no" / "blender")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", gone)
    expected = (
        f"LDRAW_MCP_BLENDER is set to {gone!r}, which does not exist; "
        "point it at the blender binary, or unset it to search PATH"
    )
    report = _text(_call("check_renderer", {}))
    assert report == (
        f"blender: REFUSED: {expected}\nldraw library: {LIBRARY}\n{ADDON_LINE}\navailable: False"
    )
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert _text(result) == _refusal("render_ldraw_text", expected)
    assert on_path.calls() == [] and blender.calls() == []


def test_a_library_override_without_parts_is_refused_not_skipped(
    blender, home, monkeypatch, tmp_path
):
    (home / ".ldraw" / "parts").mkdir(
        parents=True
    )  # the fallback that must not be used
    assert ldraw_render.ldraw_library_dir() == LIBRARY  # control: set + has parts/
    empty = tmp_path / "nolib"
    empty.mkdir()
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(empty))
    expected = (
        f"LDRAW_LIBRARY_PATH is set to {str(empty)!r}, which has no parts/ folder; "
        "run `ldraw-mcp-setup` to install the library there, or point it "
        "at an LDraw library"
    )
    for tool, args in (
        ("bill_of_materials", {"ldr": BRICK}),
        ("lookup_color", {"query": "4"}),
        ("search_parts", {"query": "brick"}),
        ("render_ldraw_text", {"ldr": BRICK}),
    ):
        assert _text(_call(tool, args)) == _refusal(tool, expected), tool
    assert _text(_call("check_renderer", {})) == (
        f"blender: {blender.path}\nldraw library: REFUSED: {expected}\n{ADDON_LINE}\navailable: False"
    )


def test_disable_switch_reports_unavailable_and_renders_refuse(blender, monkeypatch):
    """README: `LDRAW_MCP_DISABLE=1`: check_renderer reports unavailable, renders refuse."""
    ok = _call("render_ldraw_text", {"ldr": BRICK, "resolution": 32, "samples": 1})
    assert not ok.is_error and len(blender.calls()) == 1  # control
    assert _text(_call("check_renderer", {})).endswith("\navailable: True")

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    assert _text(_call("check_renderer", {})) == (
        f"blender: {blender.path}\nldraw library: {LIBRARY}\n{ADDON_LINE}\navailable: False "
        "(rendering is disabled by LDRAW_MCP_DISABLE=1; unset it to render)"
    )
    message = "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"
    assert _text(_call("render_ldraw_text", {"ldr": BRICK})) == _refusal(
        "render_ldraw_text", message
    )
    with pytest.raises(ldraw_render.LDrawRenderError, match=re.escape(message)):
        ldraw_render.render_ldraw(str(LIBRARY / "parts" / "3001.dat"), "x.png")
    assert ldraw_render.is_available() is False
    assert len(blender.calls()) == 1  # Blender was not started again


def test_not_found_report_tells_the_caller_what_to_do(home):
    """README Troubleshooting: `check_renderer says NOT FOUND: run ldraw-mcp-setup,
    or set the relevant env var`."""
    system = Path("/usr/share/ldraw")
    library = system if (system / "parts").is_dir() else None
    assert _text(_call("check_renderer", {})) == (
        "blender: NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)\n"
        f"ldraw library: {library or 'NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)'}\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )
    # Control: the home library is found once it exists.
    (home / ".ldraw" / "parts").mkdir(parents=True)
    assert f"ldraw library: {home / '.ldraw'}\n" in _text(_call("check_renderer", {}))


def test_check_renderer_reports_the_importldraw_addon(blender, home, real_addon_lookup):
    """README: check_renderer() "Diagnose the Blender / addon / parts-library
    setup"; CONTRIBUTING: "`check_renderer` reports all three by name"; render.py:
    "Availability requires: a blender binary, the io_scene_importldraw addon, and
    an LDraw parts library". No addon is installed under this HOME."""
    assert setup_cli.detect_blender_addon_dirs() == []
    assert "reports all three by name" in CONTRIBUTING
    report = _text(_call("check_renderer", {}))
    # Control: the two pieces it does report are found.
    assert f"blender: {blender.path}\nldraw library: {LIBRARY}\n" in report
    assert report.splitlines()[2:] == [
        (
            "importldraw addon: NOT FOUND in Blender's usual folders (run ldraw-mcp-setup; "
            "a render still works if Blender loads it from somewhere else)"
        ),
        "available: False",
    ]
    # That claim, driven: the missing add-on is a diagnosis, not a refusal.
    result = _call("render_ldraw_text", {"ldr": BRICK, "resolution": 32, "samples": 1})
    assert not result.is_error, _text(result)


def test_find_blender_search_order_is_the_documented_one(home, monkeypatch, tmp_path):
    """find_blender docstring: LDRAW_MCP_BLENDER, else `blender` on PATH, else
    ~/.local/bin/blender; None when nothing is found. Empty means unset."""
    assert ldraw_render.find_blender() is None
    local = FakeBlender(home / ".local" / "bin", monkeypatch)
    assert ldraw_render.find_blender() == str(local.path)
    on_path = FakeBlender(tmp_path / "pathbin", monkeypatch)
    monkeypatch.setenv("PATH", str(on_path.path.parent))
    assert ldraw_render.find_blender() == str(on_path.path)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", "")
    assert ldraw_render.find_blender() == str(on_path.path)
    named = FakeBlender(tmp_path / "named", monkeypatch)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(named.path))
    assert ldraw_render.find_blender() == str(named.path)


def test_library_search_order_is_the_documented_one(home, monkeypatch, tmp_path):
    """ldraw_library_dir docstring: LDRAW_LIBRARY_PATH, else ~/.ldraw, else
    /usr/share/ldraw, the first with parts/. Empty means unset."""
    system = Path("/usr/share/ldraw")
    assert ldraw_render.ldraw_library_dir() == (
        system if (system / "parts").is_dir() else None
    )
    (home / ".ldraw").mkdir()
    assert ldraw_render.ldraw_library_dir() != home / ".ldraw"  # no parts/ yet
    (home / ".ldraw" / "parts").mkdir()
    assert ldraw_render.ldraw_library_dir() == home / ".ldraw"
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "")
    assert ldraw_render.ldraw_library_dir() == home / ".ldraw"
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    assert ldraw_render.ldraw_library_dir() == LIBRARY


# ------------------------------------------------------------ render tools


def test_default_render_is_two_views_stitched_side_by_side(blender):
    """README: azimuths "-60,120", resolution 640, samples 24; each azimuth is a
    view, stitched horizontally; elevation fixed at 22 degrees. SECURITY: argv
    list, bundled script, --factory-startup."""
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert [b.type for b in result.content] == ["image"], _text(result)
    assert result.content[0].mime_type == "image/png"
    assert _png_size(result.content[0]) == (2 * 640, 640)
    (argv,) = blender.calls()
    ldr = argv[argv.index("--ldr") + 1]
    out = argv[argv.index("--out") + 1]
    assert Path(ldr).name == "model.ldr"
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
        "24",
        "--resolution",
        "640",
        "--ldraw-dir",
        str(LIBRARY),
    ]
    assert ldraw_render.BLENDER_SCRIPT.is_file()
    assert ldraw_render.BLENDER_SCRIPT.parent == Path(ldraw_render.__file__).parent
    assert "--elevation" not in " ".join(argv)
    assert "Elevation is fixed at\n22°" in README
    # Control: three azimuths are three views.
    three = _call(
        "render_ldraw_text", {"ldr": BRICK, "azimuths": "0,90,180", "resolution": 40}
    )
    assert _png_size(three.content[0]) == (120, 40)
    assert "--azimuths=0.0,90.0,180.0" in blender.calls()[1]


def test_blender_script_defaults_match_what_the_docs_and_render_py_say(monkeypatch):
    script = blender_fake.load(monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["blender", "--", "--ldr", "m.ldr", "--out", "/o/p"]
    )
    args = script.parse_args()
    assert args.elevation == 22.0  # README: "Elevation is fixed at 22°"
    # parse_args reads azimuths as degrees; the default is the tools' default
    assert args.azimuths == [-60.0, 120.0]
    assert args.samples == 32  # docstring: [--samples 32]
    assert args.ldraw_dir == str(Path.home() / ".ldraw")  # "(default ~/.ldraw)"
    assert ldraw_render.DEFAULT_AZIMUTHS == tuple(args.azimuths)
    tool_default = server.render_ldraw_file.__wrapped__.__defaults__[0]
    assert tool_default == "-60,120"
    assert [float(a) for a in tool_default.split(",")] == args.azimuths
    # render.py: "These two are exactly 180 degrees apart".
    a, b = ldraw_render.DEFAULT_AZIMUTHS
    assert b - a == 180.0
    # Control: the form render.py passes parses to the same value.
    monkeypatch.setattr(
        sys, "argv", ["blender", "--", "--ldr", "m", "--out", "o", "--azimuths=-60,120"]
    )
    assert script.parse_args().azimuths == [-60.0, 120.0]


def _documented_blender_argv() -> list[str]:
    doc = ast.get_docstring(ast.parse(Path(ldraw_render.BLENDER_SCRIPT).read_text()))
    block = doc.split("Runs INSIDE Blender (never import this from the package):\n")[1]
    command = (
        block.split("\n\n")[0].replace("\\\n", " ").replace("[", "").replace("]", "")
    )
    words = shlex.split(command)
    assert words[:4] == ["blender", "-b", "-P", "blender_script.py"]
    return words


def test_blender_script_docstring_command_parses(monkeypatch):
    script = blender_fake.load(monkeypatch)
    words = _documented_blender_argv()
    assert words[words.index("--azimuths") + 1] == "-60,120"
    # Control: the same command with `=` (what render.py sends) parses.
    joined = [*words]
    i = joined.index("--azimuths")
    joined[i : i + 2] = ["--azimuths=-60,120"]
    monkeypatch.setattr(sys, "argv", joined)
    assert script.parse_args().azimuths == [-60.0, 120.0]
    monkeypatch.setattr(sys, "argv", words)
    try:
        args = script.parse_args()
    except SystemExit as exc:
        pytest.fail(f"documented command exits {exc.code} in argparse")
    assert (args.ldr, args.out, args.azimuths, args.samples) == (
        "model.ldr",
        "/dir/prefix",
        [-60.0, 120.0],
        32,
    )


def test_missing_files_come_after_the_image_and_a_whole_model_comes_alone(
    blender, monkeypatch
):
    """README: the render still returns the picture, followed by a text block
    naming each file the importer could not find; otherwise the image alone."""
    whole = _call("render_ldraw_text", {"ldr": BRICK, "resolution": 32, "samples": 1})
    assert [b.type for b in whole.content] == ["image"]
    monkeypatch.setenv(
        "FAKE_BLENDER_MISSING", json.dumps(["3001x_nope.dat", "s\\x.dat"])
    )
    partial = _call("render_ldraw_text", {"ldr": BRICK, "resolution": 32, "samples": 1})
    assert not partial.is_error
    assert [b.type for b in partial.content] == ["image", "text"]
    assert partial.content[1].text == (
        "WARNING: 2 file(s) the model references could not be found in the LDraw "
        "library and are missing from this picture: 3001x_nope.dat, s\\x.dat. "
        "Check the names; search_parts finds a part number by its description."
    )


def _bounds_from_docstring() -> dict[str, int]:
    doc = inspect.getdoc(server.render_ldraw_file)
    m = re.search(
        r"Bounds: resolution (\d+)\.\.(\d+) px per view, samples (\d+)\.\.(\d+), "
        r"(\d+)\.\.(\d+) azimuths,\s+and resolution\^2 x samples x views at most 2\*\*(\d+)\.",
        doc,
    )
    lo_r, hi_r, lo_s, hi_s, lo_v, hi_v, exp = (int(g) for g in m.groups())
    return {
        "lo_r": lo_r,
        "hi_r": hi_r,
        "lo_s": lo_s,
        "hi_s": hi_s,
        "lo_v": lo_v,
        "hi_v": hi_v,
        "budget": 2**exp,
    }


def test_docstring_bounds_are_the_enforced_bounds():
    b = _bounds_from_docstring()
    assert b == {
        "lo_r": ldraw_render.MIN_RESOLUTION,
        "hi_r": ldraw_render.MAX_RESOLUTION,
        "lo_s": 1,
        "hi_s": ldraw_render.MAX_SAMPLES,
        "lo_v": 1,
        "hi_v": ldraw_render.MAX_VIEWS,
        "budget": ldraw_render.MAX_PIXEL_SAMPLES,
    }
    assert "Same bounds as render_ldraw_file." in " ".join(
        server.render_ldraw_text.__doc__.split()
    )
    # render.py's arithmetic in the comment above the bounds.
    assert 640 * 640 * 24 * 2 == 19_660_800  # "19.7M"
    assert 1024 * 1024 * 128 == 2**27  # "(134M)"


@pytest.mark.parametrize("tool", ["render_ldraw_file", "render_ldraw_text"])
def test_each_documented_bound_is_accepted_at_its_edge_and_refused_past_it(
    tool, blender, tmp_path
):
    b = _bounds_from_docstring()
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    target = {"path": str(model)} if tool == "render_ldraw_file" else {"ldr": BRICK}

    def run(azimuths, resolution, samples):
        return _call(
            tool,
            {
                **target,
                "azimuths": azimuths,
                "resolution": resolution,
                "samples": samples,
            },
        )

    eight = ",".join(str(10 * i) for i in range(b["hi_v"]))
    accepted = [
        ("0", b["lo_r"], b["lo_s"], (32, 32)),
        ("0", b["lo_r"], b["hi_s"], (32, 32)),
        (eight, b["lo_r"], 1, (32 * 8, 32)),
        ("0", 2048, 32, (2048, 2048)),  # 2048^2 x 32 x 1 == 2**27 exactly
    ]
    for azimuths, res, samples, size in accepted:
        result = run(azimuths, res, samples)
        assert not result.is_error, (azimuths, res, samples, _text(result))
        assert _png_size(result.content[0]) == size
    started = len(blender.calls())
    assert started == len(accepted)

    refused = [
        ("0", b["lo_r"] - 1, 1, "resolution 31 is outside 32..2048"),
        ("0", b["hi_r"] + 1, 1, "resolution 2049 is outside 32..2048"),
        ("0", 32, b["lo_s"] - 1, "samples 0 is outside 1..1024"),
        ("0", 32, b["hi_s"] + 1, "samples 1025 is outside 1..1024"),
        (eight + ",80", 32, 1, "9 azimuths given; between 1 and 8 views are rendered"),
        (
            "0",
            2048,
            33,
            (
                "resolution^2 x samples x views = 138412032 is over the render "
                "budget of 134217728; lower one of them"
            ),
        ),
    ]
    for azimuths, res, samples, message in refused:
        assert _text(run(azimuths, res, samples)) == _refusal(tool, message)
    assert len(blender.calls()) == started  # refused before Blender starts


def test_caller_values_reach_blender_as_separate_argv_entries(blender, tmp_path):
    """SECURITY: argv list, no shell; a path with shell syntax is one argument."""
    folder = tmp_path / "a b; touch pwned $(id)"
    folder.mkdir()
    model = folder / "m'odel.ldr"
    model.write_text(BRICK)
    result = _call(
        "render_ldraw_file", {"path": str(model), "resolution": 32, "samples": 1}
    )
    assert not result.is_error, _text(result)
    (argv,) = blender.calls()
    assert argv[argv.index("--ldr") + 1] == str(model)
    assert not (Path.cwd() / "pwned").exists()
    assert not (folder / "pwned").exists()


def test_a_render_is_bounded_by_a_timeout(blender, monkeypatch, tmp_path):
    """SECURITY: "Renders are bounded by a timeout"."""
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"
    # Control: the same call finishes when Blender does.
    result = ldraw_render.render_ldraw_report(
        str(model), str(out), azimuths=[0], samples=1, resolution=32, timeout=60
    )
    assert result == ldraw_render.RenderResult(str(out), ())
    with Image.open(out) as im:
        assert im.size == (32, 32)
    monkeypatch.setenv("FAKE_BLENDER_HANG", "1")
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(
            str(model), str(out), azimuths=[0], samples=1, resolution=32, timeout=1
        )
    assert str(caught.value) == "blender render timed out after 1s"


def test_a_model_that_is_not_a_regular_file_or_too_big_is_refused_before_blender(
    blender, tmp_path
):
    """SECURITY: both render tools refuse, before Blender starts, a model that is
    not a regular file (a device, a named pipe, a directory) or is over 32 MiB."""
    assert ldraw_bom.MAX_MODEL_BYTES == 32 * 1024 * 1024
    fifo = tmp_path / "pipe.ldr"
    os.mkfifo(fifo)
    folder = tmp_path / "dir.ldr"
    folder.mkdir()
    big = tmp_path / "big.ldr"
    with open(big, "wb") as fh:
        fh.truncate(ldraw_bom.MAX_MODEL_BYTES + 1)
    for path, message in (
        (fifo, f"{fifo} is not a regular file; refusing to read it"),
        (folder, f"{folder} is not a regular file; refusing to read it"),
        (Path("/dev/zero"), "/dev/zero is not a regular file; refusing to read it"),
        (big, f"{big} is 33554433 bytes; the limit for a model is 33554432"),
    ):
        result = _call("render_ldraw_file", {"path": str(path)})
        assert _text(result) == _refusal("render_ldraw_file", message)
    assert blender.calls() == []
    # Control: exactly at the limit passes the check, and a small model renders.
    at_limit = tmp_path / "limit.ldr"
    with open(at_limit, "wb") as fh:
        fh.truncate(ldraw_bom.MAX_MODEL_BYTES)
    ldraw_bom.check_model_file(at_limit)
    small = tmp_path / "ok.ldr"
    small.write_text(BRICK)
    assert not _call(
        "render_ldraw_file", {"path": str(small), "resolution": 32, "samples": 1}
    ).is_error
    assert len(blender.calls()) == 1


# -------------------------------------------------------- bill_of_materials


def _rows_as_cases_json(result: dict) -> list[list]:
    rows = []
    for r in result["rows"]:
        colour = r["color_code"]
        if ldraw_bom.direct_colour_rgb(colour):
            colour = r["color_rgb"]
        rows.append([r["part"].removesuffix(".dat"), colour, r["quantity"]])
    return sorted(rows, key=repr)


@pytest.mark.parametrize("case", CASES["bom"][:9], ids=lambda c: c["id"])
def test_benchmark_bom_cases_give_the_known_answers(case, home, monkeypatch):
    """docs/BENCHMARK.md marks ldraw-mcp ✓ on c01-c09; bench/cases.json holds
    the known answers. Run through the MCP tool with the test library."""
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    path = ROOT / "bench" / case["file"]
    result = _call("bill_of_materials", {"path": str(path)})
    expect = case["expect"]
    if expect.get("cycle"):
        assert result.is_error
        assert _text(result) == _refusal(
            "bill_of_materials", "sub-model reference cycle: a.ldr -> b.ldr -> a.ldr"
        )
        return
    assert not result.is_error, _text(result)
    got = result.structured_content
    assert _rows_as_cases_json(got) == sorted(expect["rows"], key=repr)
    assert got["total_parts"] == sum(q for *_, q in expect["rows"])
    assert got["parts_not_in_library"] == [
        f"{p}.dat" for p in expect.get("missing", [])
    ]
    assert got["unknown_color_codes"] == expect.get("unknown_colours", [])


def test_benchmark_names_check_descriptions_and_colour_names(home, monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    names = CASES["names"]
    result = _call(
        "bill_of_materials",
        {"path": str(ROOT / "bench" / "cases" / f"{names['case']}.ldr")},
    )
    rows = result.structured_content["rows"]
    for r in rows:
        part = r["part"].removesuffix(".dat")
        assert " ".join(r["description"].split()) == names["description"][part]
        assert r["color_name"] == names["colour_name"][str(r["color_code"])]
        assert r["in_library"] is True and r["color_known"] is True
    assert len(rows) == 2


def test_readme_bom_paragraph(home, monkeypatch):
    """README: colour 16 resolves to the referencing line's colour; colour 24 is
    reported as 24; without a library the counts are the same and descriptions
    and colour names are null; unknown colours and missing parts are listed,
    not dropped."""
    text = (
        "0 FILE main.ldr\n"
        "1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n"
        "1 9999 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
        "1 1 0 0 0 1 0 0 0 1 0 0 0 1 nope.dat\n"
        "0 NOFILE\n"
        "0 FILE sub.ldr\n"
        "1 16 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
        "1 24 0 0 0 1 0 0 0 1 0 0 0 1 3004.dat\n"
    )
    bare = _call("bill_of_materials", {"ldr": text}).structured_content
    assert [(r["part"], r["color_code"], r["quantity"]) for r in bare["rows"]] == [
        ("3001.dat", 4, 1),
        ("3001.dat", 9999, 1),
        ("3004.dat", 24, 1),
        ("nope.dat", 1, 1),
    ]
    assert all(
        r["description"] is None and r["color_name"] is None for r in bare["rows"]
    )
    assert bare["library"] is None
    assert (bare["unknown_color_codes"], bare["parts_not_in_library"]) == ([], [])

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    full = _call("bill_of_materials", {"ldr": text}).structured_content
    assert [(r["part"], r["color_code"], r["quantity"]) for r in full["rows"]] == [
        (r["part"], r["color_code"], r["quantity"]) for r in bare["rows"]
    ]
    assert full["unknown_color_codes"] == [9999]
    assert full["parts_not_in_library"] == ["nope.dat"]
    assert full["rows"][0]["color_name"] == "Red"
    # 24 stays 24 under the red placing line; LDConfig names it Edge_Colour.
    assert (full["rows"][2]["color_code"], full["rows"][2]["color_name"]) == (
        24,
        "Edge_Colour",
    )
    assert full["total_parts"] == bare["total_parts"] == 4


def test_bill_of_materials_takes_exactly_one_of_path_and_ldr(tmp_path, home):
    """Tool docstring: "Give `path` ... or `ldr` ..., not both"."""
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    message = _refusal("bill_of_materials", "give exactly one of `path` and `ldr`")
    assert _text(_call("bill_of_materials", {})) == message
    assert (
        _text(_call("bill_of_materials", {"path": str(model), "ldr": BRICK})) == message
    )
    for args in ({"path": str(model)}, {"ldr": BRICK}):
        assert _call("bill_of_materials", args).structured_content["total_parts"] == 1


@pytest.mark.parametrize(
    "reference",
    ["../outside.ldr", "/etc/outside.ldr", "c:\\outside.ldr", "~/outside.ldr"],
    ids=["dotdot", "absolute", "drive", "tilde"],
)
def test_references_that_leave_the_folder_are_refused_with_one_message(
    reference, home, tmp_path
):
    """README: `..`, an absolute path, a drive, `~` are refused with the same
    message by every tool; inline text follows the same rule. Files next to the
    model (`sub.ldr`, `models/wheel.ldr`) are followed."""
    folder = tmp_path / "model"
    (folder / "models").mkdir(parents=True)
    (folder / "sub.ldr").write_text(BRICK)
    (folder / "models" / "wheel.ldr").write_text(BRICK + BRICK)
    (tmp_path / "outside.ldr").write_text(BRICK)
    good = folder / "good.ldr"
    good.write_text(
        "1 16 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n1 2 0 0 0 1 0 0 0 1 0 0 0 1 models\\wheel.ldr\n"
    )
    got = _call("bill_of_materials", {"path": str(good)}).structured_content
    assert [(r["part"], r["color_code"], r["quantity"]) for r in got["rows"]] == [
        ("3001.dat", 4, 3)
    ]

    line = f"1 4 0 0 0 1 0 0 0 1 0 0 0 1 {reference}\n"
    bad = folder / "bad.ldr"
    bad.write_text(line)
    normal = ldraw_bom.normalise_name(reference)
    message = (
        f"reference {normal!r} leaves the model's directory; refusing to follow it"
    )
    with pytest.raises(ldraw_bom.LDrawModelError) as caught:
        ldraw_bom.check_reference(reference)
    assert str(caught.value) == message
    assert _text(_call("bill_of_materials", {"path": str(bad)})) == _refusal(
        "bill_of_materials", message
    )
    assert _text(_call("bill_of_materials", {"ldr": line})) == _refusal(
        "bill_of_materials", message
    )


def test_a_file_in_the_folder_that_links_outside_is_refused(home, tmp_path):
    """README/SECURITY: a file in the model's folder that links outside it is refused."""
    folder = tmp_path / "model"
    folder.mkdir()
    (tmp_path / "secret.ldr").write_text(BRICK)
    (folder / "inside.ldr").write_text(BRICK)
    (folder / "link.ldr").symlink_to(tmp_path / "secret.ldr")
    ok = folder / "ok.ldr"
    ok.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 inside.ldr\n")
    assert (
        _call("bill_of_materials", {"path": str(ok)}).structured_content["total_parts"]
        == 1
    )
    model = folder / "m.ldr"
    model.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 link.ldr\n")
    assert _text(_call("bill_of_materials", {"path": str(model)})) == _refusal(
        "bill_of_materials",
        "reference 'link.ldr' resolves outside the model's directory; refusing to follow it",
    )


def _chain(depth: int) -> str:
    """main.ldr placing s1, s1 placing s2, ... s<depth> holding one brick."""
    lines = []
    for i in range(depth + 1):
        name = "main.ldr" if i == 0 else f"s{i}.ldr"
        lines.append(f"0 FILE {name}")
        lines.append(
            f"1 4 0 0 0 1 0 0 0 1 0 0 0 1 s{i + 1}.ldr" if i < depth else BRICK.strip()
        )
    return "\n".join(lines) + "\n"


def test_nesting_is_refused_past_64_sub_models():
    """SECURITY/CHANGELOG: nesting past 64 sub-models is refused."""
    assert ldraw_bom.MAX_SUBMODEL_DEPTH == 64
    ok = ldraw_bom.bill_of_materials(text=_chain(63))
    assert ok["total_parts"] == 1 and ok["model"] == "main.ldr"
    with pytest.raises(ldraw_bom.LDrawModelError) as caught:
        ldraw_bom.bill_of_materials(text=_chain(64))
    assert str(caught.value) == (
        "sub-models nest deeper than 64: main.ldr -> s1.ldr -> s2.ldr -> s3.ldr ..."
    )


def test_an_unparseable_line_is_reported_by_number_not_echoed(home, tmp_path):
    """SECURITY: bill_of_materials "returns counts and file names - not file
    content; a line it cannot parse is reported by number, not echoed"."""
    assert "a line it cannot parse is reported by number, not echoed" in " ".join(
        SECURITY.split()
    )
    secret = "hunter2-s3cret-token"
    short = tmp_path / "short.ldr"
    short.write_text(f"0 ok\n1 {secret} 0 0\n")
    # Control: a line with too few fields is reported by number alone.
    assert _text(_call("bill_of_materials", {"path": str(short)})) == _refusal(
        "bill_of_materials", "short.ldr:2: type-1 line has 4 fields, needs 15"
    )
    model = tmp_path / "m.ldr"
    model.write_text(f"0 ok\n1 {secret} 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    text = _text(_call("bill_of_materials", {"path": str(model)}))
    assert text == _refusal(
        "bill_of_materials", "m.ldr:2: colour is neither a code nor 0x2RRGGBB"
    )
    # A sibling file the model names is read from disk too.
    model.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n")
    (tmp_path / "sub.ldr").write_text(f"1 {secret} 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    assert _text(_call("bill_of_materials", {"path": str(model)})) == _refusal(
        "bill_of_materials", "sub.ldr:1: colour is neither a code nor 0x2RRGGBB"
    )
    # Control: text the caller typed is no file's content, so it is quoted back.
    typed = "1 red 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
    assert _text(_call("bill_of_materials", {"ldr": typed})) == _refusal(
        "bill_of_materials",
        "inline.ldr:1: colour 'red' is neither a code nor 0x2RRGGBB",
    )


def test_bom_module_docstring_rules(home):
    """bom.py docstring: the file name is everything after the 14th token and may
    contain spaces; names are case-insensitive with either separator; the first
    `0 FILE` is the main model; `0 File created by MLCad` is a comment."""
    text = (
        "0 FILE Main.ldr\n"
        "0 File created by MLCad\n"
        "1 4 0 0 0 1 0 0 0 1 0 0 0 1 My Sub.LDR\n"
        "1 1 0 0 0 1 0 0 0 1 0 0 0 1 S\\3001S01.DAT\n"
        "0 FILE my sub.ldr\n"
        "1 16 0 0 0 1 0 0 0 1 0 0 0 1 part with  spaces.dat\n"
    )
    got = ldraw_bom.bill_of_materials(text=text)
    assert got["model"] == "main.ldr"
    assert [(r["part"], r["color_code"], r["quantity"]) for r in got["rows"]] == [
        ("part with  spaces.dat", 4, 1),
        ("s/3001s01.dat", 1, 1),
    ]
    # Control: the same line in capitals is a META and opens a section.
    with pytest.raises(ldraw_bom.LDrawModelError) as caught:
        ldraw_bom.bill_of_materials(
            text=text.replace("0 File created by MLCad", "0 FILE main.ldr")
        )
    assert str(caught.value) == "inline.ldr:2: sub-model 'main.ldr' is defined twice"


# ------------------------------------------------- lookup_color, search_parts


def test_lookup_color_docstring_examples(home, monkeypatch):
    """Tool docstring: `4`, `0x2FF8800`, `dark blue`, `Trans_Red`; code, name,
    RGB, edge, alpha and finish per match; an unknown code has no matches."""
    message = "no LDraw library found (run `ldraw-mcp-setup` or set LDRAW_LIBRARY_PATH)"
    if not (Path("/usr/share/ldraw") / "parts").is_dir():
        assert _text(_call("lookup_color", {"query": "4"})) == _refusal(
            "lookup_color", message
        )
        assert _text(_call("search_parts", {"query": "brick"})) == _refusal(
            "search_parts", message
        )
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    fields = {"code", "name", "rgb", "edge", "alpha", "finish"}

    def look(query):
        result = _call("lookup_color", {"query": query})
        assert not result.is_error, _text(result)
        return result.structured_content

    red = look("4")
    assert red["by"] == "code"
    assert red["matches"] == [
        {
            "code": 4,
            "name": "Red",
            "rgb": "#B40000",
            "edge": "#333333",
            "alpha": None,
            "finish": None,
        }
    ]
    direct = look("0x2FF8800")["matches"]
    assert [m["rgb"] for m in direct] == ["#FF8800"] and fields <= set(direct[0])
    dark = look("dark blue")
    assert dark["by"] == "name" and dark["matches"][0]["code"] == 272
    trans = look("Trans_Red")["matches"]
    assert trans[0] == {
        "code": 36,
        "name": "Trans_Red",
        "rgb": "#C91A09",
        "edge": "#660D05",
        "alpha": 128,
        "finish": None,
    }
    assert all(set(m) == fields for m in trans)
    assert look("9999")["matches"] == []


@pytest.mark.parametrize("case", CASES["colour"], ids=lambda c: c["query"])
def test_benchmark_colour_cases(case, home, monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    matches = _call("lookup_color", {"query": case["query"]}).structured_content[
        "matches"
    ]
    expect = case["expect"]
    codes = [m["code"] for m in matches]
    if "codes_first" in expect:
        assert codes[: len(expect["codes_first"])] == expect["codes_first"]
    if "codes_include" in expect:
        assert set(expect["codes_include"]) <= set(codes)
    if "rgb" in expect:
        assert {str(m["code"]): m["rgb"] for m in matches[:1]} == expect["rgb"]
    if "rgb_first" in expect:
        assert matches[0]["rgb"] == expect["rgb_first"]
    assert (codes == []) is bool(expect.get("empty"))


def test_search_parts_docstring_and_benchmark_claims(home, monkeypatch):
    """Tool docstring: case-insensitive, runs of spaces collapsed (`brick 2 x 4`
    matches `Brick  2 x  4`), at most `limit` parts (max 200) plus the total.
    README: description or file name. BENCHMARK: `2 x 4 brick` finds nothing."""
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))

    def search(query, **kw):
        result = _call("search_parts", {"query": query, **kw})
        assert not result.is_error, _text(result)
        return result.structured_content

    for query in ("brick 2 x 4", "Brick  2 x  4", "BRICK 2 X 4"):
        assert search(query)["parts"] == [
            {"part": "3001.dat", "description": "Brick  2 x  4"}
        ]
    assert [p["part"] for p in search("3001")["parts"]] == ["3001.dat"]
    assert search("2 x 4 brick")["total_matches"] == 0
    one = search("brick", limit=1)
    assert (one["total_matches"], one["truncated"], len(one["parts"])) == (3, True, 1)
    every = search("brick", limit=200)
    assert (every["total_matches"], every["truncated"]) == (3, False)
    assert [p["part"] for p in every["parts"]] == ["3001.dat", "3002.dat", "3004.dat"]
    assert _text(_call("search_parts", {"query": "brick", "limit": 201})) == _refusal(
        "search_parts", "limit must be between 1 and 200, got 201"
    )
    assert _tools()["search_parts"].input_schema["properties"]["limit"]["default"] == 50


# -------------------------------------------------------- ldraw-mcp-setup


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _serve(monkeypatch, routes: dict[str, bytes]) -> list[str]:
    """Replace urlopen in setup_cli with a table of URL -> body; record URLs."""
    asked = []

    def urlopen(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        asked.append(url)
        if url not in routes:
            raise AssertionError(f"unexpected download {url}")
        return _Response(routes[url])

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    return asked


LIBRARY_ZIP = _zip(
    {
        "ldraw/": b"",
        "ldraw/parts/3001.dat": b"0 Brick  2 x  4\n",
        "ldraw/LDConfig.ldr": b"0 x\n",
    }
)
ADDON_URL = "https://example.invalid/importldraw.zip"
ADDON_ZIP = _zip(
    {
        "importldraw/__init__.py": b"# addon\n",
        "importldraw/loadldraw/loadldraw.py": b"\n",
    }
)
RELEASE = json.dumps(
    {"assets": [{"name": "importldraw1.2.zip", "browser_download_url": ADDON_URL}]}
).encode()


def _setup(monkeypatch, *argv) -> int:
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", *argv])
    try:
        setup_cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def test_setup_installs_into_the_documented_places_and_prints_the_verify_command(
    home, monkeypatch, capsys
):
    """setup_cli docstring + README: library into ~/.ldraw, the addon into every
    ~/.config/blender/<version>/scripts/addons/io_scene_importldraw/; the success
    message names a verify command, which is run here for real."""
    config = home / ".config" / "blender"
    for version in ("4.1", "4.2"):
        (config / version).mkdir(parents=True)
    (config / "not-a-version.txt").write_text("")
    asked = _serve(
        monkeypatch,
        {
            setup_cli.LDRAW_LIBRARY_URL: LIBRARY_ZIP,
            setup_cli.IMPORTLDRAW_LATEST_API: RELEASE,
            ADDON_URL: ADDON_ZIP,
        },
    )
    assert setup_cli.LDRAW_LIBRARY_URL in README  # the Manual setup link
    assert _setup(monkeypatch) == 0
    assert asked == [
        setup_cli.LDRAW_LIBRARY_URL,
        setup_cli.IMPORTLDRAW_LATEST_API,
        ADDON_URL,
    ]
    assert (home / ".ldraw" / "parts" / "3001.dat").read_bytes() == b"0 Brick  2 x  4\n"
    for version in ("4.1", "4.2"):
        addon = config / version / "scripts" / "addons" / "io_scene_importldraw"
        assert (addon / "__init__.py").read_bytes() == b"# addon\n"
        assert (addon / "loadldraw" / "loadldraw.py").is_file()
    out = capsys.readouterr().out.splitlines()
    verify = (
        'python -c "from ldraw_mcp.render import is_available; print(is_available())"'
    )
    assert out[-2:] == [
        "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)",
        f"Or:  {verify}",
    ]

    # The printed verify command, run as printed: True once Blender is there,
    # False with rendering disabled.
    fake = FakeBlender(home / ".local" / "bin", monkeypatch)
    words = shlex.split(verify)
    words[0] = sys.executable
    env = {**os.environ}
    assert (
        subprocess.run(
            words, env=env, capture_output=True, text=True, check=True
        ).stdout
        == "True\n"
    )
    env["LDRAW_MCP_DISABLE"] = "1"
    assert (
        subprocess.run(
            words, env=env, capture_output=True, text=True, check=True
        ).stdout
        == "False\n"
    )
    assert fake.calls() == []  # checking availability does not run Blender

    # Run again: both already present, so nothing is downloaded.
    asked.clear()
    assert _setup(monkeypatch) == 0
    assert asked == []


def test_setup_prints_manual_steps_when_detection_fails(home, monkeypatch, capsys):
    """setup_cli docstring: "When automatic detection fails, clear manual
    instructions are printed"; README: Blender is not installed by setup."""
    _serve(monkeypatch, {})
    (home / ".ldraw" / "parts").mkdir(parents=True)
    (home / ".ldraw" / "LDConfig.ldr").write_text("0 LDraw.org Configuration File\n")
    assert _setup(monkeypatch) == 1
    out = capsys.readouterr().out
    assert f"[ldraw] library already present at {home / '.ldraw'} — skipping" in out
    assert "manual step: launch Blender once (creates the config dir)" in out
    assert setup_cli.IMPORTLDRAW_RELEASES_PAGE in out
    assert out.rstrip().endswith(
        "Setup finished with warnings — see messages above for manual steps."
    )
    # Control: skipping the addon is a clean run.
    assert _setup(monkeypatch, "--skip-addon") == 0
    assert "Blender itself is a prerequisite and is NOT installed" in setup_cli.__doc__


def test_setup_help_states_the_real_library_default(
    home, monkeypatch, capsys, tmp_path
):
    elsewhere = tmp_path / "elsewhere"
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(elsewhere))
    asked = _serve(monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: LIBRARY_ZIP})
    assert _setup(monkeypatch, "--skip-addon") == 0
    # Control: the real default is the variable, not ~/.ldraw.
    assert (elsewhere / "parts" / "3001.dat").is_file()
    assert not (home / ".ldraw").exists()
    assert asked == [setup_cli.LDRAW_LIBRARY_URL]
    capsys.readouterr()
    assert _setup(monkeypatch, "--help") == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "(default: ~/.ldraw)" in help_text or "LDRAW_LIBRARY_PATH" in help_text
    assert "LDRAW_LIBRARY_PATH" in help_text, help_text


def test_library_installed_by_setup_at_the_variable_is_the_library_the_tools_use(
    home, monkeypatch
):
    """The refusal text says: run `ldraw-mcp-setup` to install the library
    there. Setup reads the same variable, expands `~`, installs, and on a rerun
    reports the library present; the tools keep refusing the same value."""
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    _serve(monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: LIBRARY_ZIP})
    assert _setup(monkeypatch, "--skip-addon") == 0
    assert (home / "lib" / "parts" / "3001.dat").is_file()  # control: setup worked
    # Control: the same folder named without `~` is accepted.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(home / "lib"))
    assert ldraw_render.ldraw_library_dir() == home / "lib"
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    result = _call("search_parts", {"query": "brick"})
    assert not result.is_error, _text(result)
    assert result.structured_content["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4"}
    ]


# ---------------------------------------------------------------- versions


def test_security_policy_names_the_current_release():
    project = (ROOT / "pyproject.toml").read_text()
    version = re.search(r'^version = "([^"]+)"', project, flags=re.MULTILINE).group(1)
    assert version == __version__
    flat = " ".join(SECURITY.split())
    assert f"The current release is **v{__version__}**" in flat
    major_minor = ".".join(__version__.split(".")[:2])
    assert f"latest ({major_minor}.x)" in flat
    assert json.loads((ROOT / "server.json").read_text())["version"] == __version__
    # Control: a different version would not be found.
    assert "The current release is **v0.0.0**" not in flat
