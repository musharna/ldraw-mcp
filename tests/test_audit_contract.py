"""Contract audit, 2026-12-15: each public entry point against what it documents.

The documents read are the MCP tools' docstrings (what a client is shown), the
README, CONTRIBUTING.md, server.json and the Python docstrings of `render`,
`bom` and `setup_cli`. Each test drives the real entry point (an MCP client
against the in-process server, `setup_cli.main` with its own argument parser,
`render.render_ldraw_report` up to the subprocess) and reads the whole answer.

The tests marked `xfail(strict=True)` reproduce a defect: the documented
contract and the behaviour disagree. Each raises `ContractDefect` from its
defect check alone and names it in `raises=`, so a test failing for any other
reason (a positive control breaking, say) is reported as a failure rather than
as the expected one. When a defect is fixed its test passes, strict mode turns that into a
failure, and the marker is removed with the fix.

Nothing here starts Blender, touches a Blender install or reaches the
network: Blender is a shell script that exits 0 (or a file that cannot be
executed), every download is a spy serving an in-memory zip, and HOME, PATH
and every LDRAW_* variable point into `tmp_path`.
"""

import asyncio
import io
import json
import re
import subprocess
import zipfile
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client

from ldraw_mcp import bom as ldraw_bom
from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server, setup_cli

REPO = Path(__file__).resolve().parent.parent
FIXTURE_LIBRARY = Path(__file__).parent / "data" / "ldraw"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
LDCONFIG = "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"
RED = {
    "code": 4,
    "name": "Red",
    "rgb": "#C91A09",
    "edge": "#333333",
    "alpha": None,
    "finish": None,
}


# ---------------------------------------------------------------- helpers


class ContractDefect(Exception):
    """Raised by a defect's own check, and by nothing else.

    Every xfail below names this in `raises=`, so a positive control that
    fails (an AssertionError, or the tool's own exception raised early) is
    reported as a failure, never mistaken for the expected one.
    """


def defect(holds: bool, shown: object = "") -> None:
    if not holds:
        raise ContractDefect(shown)


@pytest.fixture
def home(monkeypatch, tmp_path):
    """A HOME, PATH and environment with nothing of the developer's in them."""
    home = tmp_path / "home"
    home.mkdir()
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(empty_bin))
    for var in ("LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH", "LDRAW_MCP_DISABLE"):
        monkeypatch.delenv(var, raising=False)
    return home


def _library(root: Path, ldconfig: bool = True) -> Path:
    """An LDraw library holding one part, 3001.dat, and (by default) LDConfig.ldr."""
    (root / "parts").mkdir(parents=True)
    (root / "parts" / "3001.dat").write_text("0 Brick  2 x  4\n")
    if ldconfig:
        (root / "LDConfig.ldr").write_text(LDCONFIG)
    return root


def _blender(path: Path, executable: bool = True) -> Path:
    """A stand-in for the blender binary. It is never run by the tests that
    use it for discovery; where one is run, it exits 0 and draws nothing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n")
    path.chmod(0o755 if executable else 0o644)
    return path


def _addon(home: Path) -> Path:
    """The ImportLDraw addon where `ldraw-mcp-setup` installs it for Blender 4.2."""
    pkg = home / ".config/blender/4.2/scripts/addons/io_scene_importldraw"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("bl_info = {}\n")
    return pkg


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result) -> str:
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _tools():
    async def go():
        async with Client(server.mcp) as client:
            return (await client.list_tools()).tools

    return {t.name: t for t in asyncio.run(go())}


def _zip(members: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _Net:
    """`urllib.request.urlopen` for setup_cli: records each URL, serves from memory."""

    def __init__(self, monkeypatch, responses: dict[str, bytes]):
        self.responses, self.urls = responses, []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self)

    def __call__(self, req, *args, **kwargs):
        url = getattr(req, "full_url", req)
        self.urls.append(url)
        return io.BytesIO(self.responses[url])


# ------------------------------------------------- documented signatures


def _readme_signatures() -> dict[str, dict]:
    """{tool: {parameter: default or REQUIRED}} from the README's tool table."""
    table = (REPO / "README.md").read_text()
    sigs = {}
    for name, params in re.findall(r"^\| `(\w+)\(([^)]*)\)`", table, re.MULTILINE):
        # each parameter is `name` or `name=default`; a quoted default may
        # itself hold a comma ("-60,120")
        sigs[name] = {
            key: json.loads(default) if default else "REQUIRED"
            for key, default in re.findall(r'(\w+)(?:=("[^"]*"|[^,\s]+))?', params)
        }
    return sigs


def _schema_signature(tool) -> dict:
    props = tool.input_schema["properties"]
    required = set(tool.input_schema.get("required", []))
    return {
        k: ("REQUIRED" if k in required else v["default"]) for k, v in props.items()
    }


def test_the_readme_table_matches_the_tools_the_server_advertises():
    """The README table is the only signature a user reads before installing.
    Every tool in it, and only those, is served, with the same parameters,
    defaults and required set; the server module's own docstring lists the
    same six. The types advertised are the ones the tools check."""
    readme = _readme_signatures()
    tools = _tools()
    docstring_names = re.findall(r"^  (\w+)\(", server.__doc__, re.MULTILINE)

    assert (
        sorted(readme)
        == sorted(tools)
        == sorted(docstring_names)
        == [
            "bill_of_materials",
            "check_renderer",
            "lookup_color",
            "render_ldraw_file",
            "render_ldraw_text",
            "search_parts",
        ]
    )
    assert {name: _schema_signature(t) for name, t in tools.items()} == readme
    assert readme["render_ldraw_file"] == {
        "path": "REQUIRED",
        "azimuths": "-60,120",
        "resolution": 640,
        "samples": 24,
    }
    types = {
        name: {k: v["type"] for k, v in t.input_schema["properties"].items()}
        for name, t in tools.items()
    }
    assert types == {
        "check_renderer": {},
        "render_ldraw_file": {
            "path": "string",
            "azimuths": "string",
            "resolution": "integer",
            "samples": "integer",
        },
        "render_ldraw_text": {
            "ldr": "string",
            "azimuths": "string",
            "resolution": "integer",
            "samples": "integer",
        },
        "bill_of_materials": {"path": "string", "ldr": "string"},
        "lookup_color": {"query": "string"},
        "search_parts": {"query": "string", "limit": "integer"},
    }


def test_the_schema_refuses_a_fractional_limit_and_reads_2_0_and_quoted_2_as_2(
    home, monkeypatch
):
    """`limit: integer` is enforced at the protocol boundary, before the tool
    runs: 2.5 is refused naming the argument; 2.0 and "2" are the integer 2."""
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    refused = _call("search_parts", {"query": "brick", "limit": 2.5})
    assert refused.is_error
    assert _text(refused).startswith(
        "Error executing tool search_parts: 1 validation error for "
        "search_partsArguments\nlimit\n  Input should be a valid integer, "
        "got a number with a fractional part"
    )
    # Positive control, same test: the integer the schema promises is served,
    # and the equivalent float and string are read as that integer.
    for limit in (2, 2.0, "2"):
        ok = _call("search_parts", {"query": "brick", "limit": limit})
        assert not ok.is_error, _text(ok)
        assert ok.structured_content == {
            "query": "brick",
            "total_matches": 3,
            "truncated": True,
            "parts": [
                {"part": "3001.dat", "description": "Brick  2 x  4"},
                {"part": "3002.dat", "description": "Brick  2 x  3"},
            ],
        }


# ------------------------------------------------- documented return shapes


def test_the_query_tools_answer_over_mcp_exactly_what_the_python_api_returns(
    home, monkeypatch, tmp_path
):
    """The three query tools are thin wrappers: their structured output is the
    `bom` function's return value, key for key, and its text block is that same
    object as JSON. A wrapper that dropped, renamed or reshaped a key would
    show here; the refusal of a call with neither or both sources is the
    tool's own and names the tool's keywords, not the Python API's."""
    library = _library(tmp_path / "lib")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    model = tmp_path / "car.ldr"
    model.write_text(BRICK + "1 72 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")

    cases = [
        (
            "bill_of_materials",
            {"path": str(model)},
            ldraw_bom.bill_of_materials(path=model, library=library),
        ),
        (
            "bill_of_materials",
            {"ldr": BRICK},
            ldraw_bom.bill_of_materials(text=BRICK, library=library),
        ),
        ("lookup_color", {"query": "4"}, ldraw_bom.lookup_colour("4", library)),
        ("search_parts", {"query": "BRICK"}, ldraw_bom.search_parts("BRICK", library)),
    ]
    for name, args, expected in cases:
        result = _call(name, args)
        assert not result.is_error, _text(result)
        assert result.structured_content == expected
        assert json.loads(_text(result)) == expected

    # The expected values above are themselves exact.
    assert cases[0][2] == {
        "model": "car.ldr",
        "library": str(library),
        "rows": [
            {
                "part": "3001.dat",
                "description": "Brick  2 x  4",
                "in_library": True,
                "color_code": 4,
                "color_name": "Red",
                "color_rgb": "#C91A09",
                "color_known": True,
                "quantity": 1,
            },
            {
                "part": "3001.dat",
                "description": "Brick  2 x  4",
                "in_library": True,
                "color_code": 72,
                "color_name": None,
                "color_rgb": None,
                "color_known": False,
                "quantity": 1,
            },
        ],
        "total_parts": 2,
        "unknown_color_codes": [72],
        "parts_not_in_library": [],
    }
    assert cases[2][2] == {"query": "4", "by": "code", "matches": [RED]}

    for args in ({}, {"path": str(model), "ldr": BRICK}):
        refused = _call("bill_of_materials", args)
        assert refused.is_error
        assert _text(refused) == (
            "Error executing tool bill_of_materials: "
            "give exactly one of `path` and `ldr`"
        )


# ------------------------------------------------------- environment overrides


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="render.ldraw_library_dir does not expand ~ in LDRAW_LIBRARY_PATH, "
    "which ldraw-mcp-setup expands and installs into",
)
def test_a_library_path_with_a_tilde_is_the_folder_setup_installed_into(
    home, monkeypatch
):
    """server.json documents LDRAW_LIBRARY_PATH as "default ~/.ldraw", and an
    MCP client's `env` block is JSON, which no shell expands. `ldraw-mcp-setup`
    expands the variable (setup_cli.main) and installs into $HOME/lib; every
    tool then refuses that same variable as "has no parts/ folder"."""
    # Positive control: setup_cli.main reads the variable and expands it.
    seen = []
    monkeypatch.setattr(
        setup_cli,
        "install_ldraw_library",
        lambda ldraw_dir, force=False: seen.append(ldraw_dir) or True,
    )
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    monkeypatch.setattr("sys.argv", ["ldraw-mcp-setup", "--skip-addon"])
    setup_cli.main()
    assert seen == [home / "lib"]
    _library(home / "lib")

    # Positive control: the same folder, spelled absolutely, is the library.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(home / "lib"))
    assert ldraw_render.ldraw_library_dir() == home / "lib"

    # The defect: spelled as setup was given it, it is refused.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    try:
        found = ldraw_render.ldraw_library_dir()
    except ldraw_render.LDrawRenderError as exc:
        raise ContractDefect(exc) from exc
    assert found == home / "lib"


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="render.find_blender does not expand ~ in LDRAW_MCP_BLENDER, so an "
    "MCP client env of ~/blender/blender is refused as not existing",
)
def test_a_blender_path_with_a_tilde_names_the_blender_in_home(home, monkeypatch):
    blender = _blender(home / "blender" / "blender")
    # Positive control: spelled absolutely, the override is used as given.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    assert ldraw_render.find_blender() == str(blender)

    # The defect: `~` is never expanded, so Path("~/blender/blender") is looked
    # up relative to the server's working directory and the override is refused.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", "~/blender/blender")
    try:
        found = ldraw_render.find_blender()
    except ldraw_render.LDrawRenderError as exc:
        raise ContractDefect(exc) from exc
    assert Path(found) == blender


# --------------------------------------------------------------- check_renderer


def _renderer_report() -> str:
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    return _text(result)


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="check_renderer never looks for the ImportLDraw addon: it reports "
    "available: True when the addon is not installed",
)
def test_check_renderer_reports_a_missing_importldraw_addon(
    home, monkeypatch, tmp_path
):
    """README: check_renderer "Diagnose[s] the Blender / addon / parts-library
    setup"; CONTRIBUTING.md: it "reports all three by name"; render.py:
    "Availability requires: a blender binary, the io_scene_importldraw addon,
    and an LDraw parts library ... callers check is_available()"."""
    blender = _blender(tmp_path / "bin" / "blender")
    library = _library(tmp_path / "lib")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    addon = _addon(home)

    # Positive control: with all three installed, the stack is available.
    with_addon = _renderer_report()
    assert with_addon.splitlines()[0] == f"blender: {blender}"
    assert with_addon.splitlines()[1] == f"ldraw library: {library}"
    assert with_addon.splitlines()[-1] == "available: True"

    # The defect: remove the addon and nothing in the report changes.
    (addon / "__init__.py").unlink()
    addon.rmdir()
    without = _renderer_report()
    defect(without.splitlines()[-1] == "available: False", without)
    assert "importldraw" in without.lower(), without


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="check_renderer with LDRAW_MCP_DISABLE=1 says available: False "
    "beside two found pieces and never says why",
)
def test_check_renderer_says_why_when_the_disable_switch_is_set(
    home, monkeypatch, tmp_path
):
    """The tool's description is "Report whether the LDraw rendering stack is
    available and why not". With the switch set, every piece is found and the
    report ends `available: False` with no line naming the cause."""
    blender = _blender(tmp_path / "bin" / "blender")
    library = _library(tmp_path / "lib")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    _addon(home)

    # Positive control: without the switch the same setup is available.
    assert _renderer_report().splitlines()[-1] == "available: True"

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    report = _renderer_report()
    assert report.splitlines()[:2] == [
        f"blender: {blender}",
        f"ldraw library: {library}",
    ]
    assert report.splitlines()[-1] == "available: False"
    # The defect: nothing says the switch is why.
    defect("LDRAW_MCP_DISABLE" in report, report)


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="check_renderer reports available: True for an LDRAW_MCP_BLENDER "
    "that cannot be executed; every render then fails",
)
def test_check_renderer_does_not_call_an_unexecutable_blender_available(
    home, monkeypatch, tmp_path
):
    """CONTRIBUTING.md: check_renderer "is the first thing to run when a render
    fails". For a Blender without an execute bit the render fails and names
    the cause, and check_renderer then says everything is available."""
    blender = _blender(tmp_path / "bin" / "blender")
    library = _library(tmp_path / "lib")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    _addon(home)
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)

    # Positive control: executable, it is available.
    assert _renderer_report().splitlines()[-1] == "available: True"

    blender.chmod(0o644)
    # The render really tries to run it (no spy) and is refused by the OS.
    render = _call("render_ldraw_file", {"path": str(model), "azimuths": "0"})
    assert render.is_error
    assert _text(render) == (
        "Error executing tool render_ldraw_file: "
        f"cannot execute blender at {str(blender)!r}: Permission denied "
        "(set LDRAW_MCP_BLENDER to the blender binary)"
    )
    # The defect: the diagnosis tool disagrees with the render it diagnoses.
    report = _renderer_report()
    defect(report.splitlines()[-1] == "available: False", report)


# ------------------------------------------------------------- bill_of_materials


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="bill_of_materials looks only in parts/, so a library primitive "
    "(p/4-4cyli.dat) the renderer finds is listed as not in the library",
)
def test_a_library_primitive_is_in_the_library(home, monkeypatch, tmp_path):
    """bill_of_materials documents `parts_not_in_library` as "a part the
    library lacks", the counterpart of the render tools' "could not be found
    in the LDraw library" warning. ImportLDraw looks a reference up in the
    model's folder, parts/, p/, models/ (blender_script.watch_file_lookups),
    so a model that uses a primitive directly renders it with no warning,
    while its parts list says the library lacks it."""
    library = _library(tmp_path / "lib")
    (library / "p").mkdir()
    (library / "p" / "4-4cyli.dat").write_text("0 Cylinder 1.0\n")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    ldr = (
        BRICK
        + "1 4 0 0 0 1 0 0 0 1 0 0 0 1 4-4cyli.dat\n"
        + "1 4 0 0 0 1 0 0 0 1 0 0 0 1 nosuch.dat\n"
    )
    result = _call("bill_of_materials", {"ldr": ldr})
    assert not result.is_error, _text(result)
    rows = {r["part"]: r for r in result.structured_content["rows"]}

    # Positive controls: a part in parts/ is found with its description, and a
    # file in no folder of the library is reported as missing.
    assert (rows["3001.dat"]["in_library"], rows["3001.dat"]["description"]) == (
        True,
        "Brick  2 x  4",
    )
    assert (rows["nosuch.dat"]["in_library"], rows["nosuch.dat"]["description"]) == (
        False,
        None,
    )
    # The defect: the primitive is in the library and is reported as absent.
    not_found = result.structured_content["parts_not_in_library"]
    defect(not_found == ["nosuch.dat"], not_found)


# ----------------------------------------------------------------- render path


@pytest.fixture
def spied_command(home, monkeypatch, tmp_path):
    """A renderer that is available, with `subprocess.run` replaced by a spy
    that records the command and stops there as a timeout."""
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(_blender(tmp_path / "bin" / "blender")))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(_library(tmp_path / "lib")))
    commands = []

    def spy(cmd, **kwargs):
        commands.append(cmd)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(ldraw_render.subprocess, "run", spy)
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    return model, commands


def _azimuths_as_blender_reads_them(monkeypatch, cmd) -> list:
    """The azimuths blender_script.main renders: its own parse_args over the
    command, then `float()` of each comma-separated value, as main() does. A
    value float() rejects is kept as its text, so a mismatch reads as one."""
    script = blender_fake.load(monkeypatch)
    monkeypatch.setattr("sys.argv", cmd)
    values = []
    for text in script.parse_args().azimuths.split(","):
        try:
            values.append(float(text))
        except ValueError:
            values.append(text)
    return values


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="check_render_request accepts a Fraction azimuth, and "
    "render_ldraw_report writes it as '1/2', which blender_script's float() rejects",
)
def test_every_azimuth_the_request_check_accepts_is_one_blender_can_read(
    spied_command, monkeypatch, tmp_path
):
    """check_render_request's contract is to refuse what Blender would "reject
    late", and its own comment names a Fraction as an accepted azimuth type.
    The command line formats each azimuth with str(), and str(Fraction(1, 2))
    is "1/2"; Blender's script parses each with float() and stops."""
    model, commands = spied_command

    # Positive control: floats and ints reach Blender as the same numbers.
    with pytest.raises(
        ldraw_render.LDrawRenderError, match=r"^blender render timed out after 600s$"
    ):
        ldraw_render.render_ldraw_report(
            str(model),
            str(tmp_path / "o.png"),
            azimuths=(-60.0, 120),
            samples=1,
            resolution=32,
        )
    assert _azimuths_as_blender_reads_them(monkeypatch, commands[-1]) == [-60.0, 120.0]

    # A fix may refuse a Fraction up front instead; that, too, keeps it from
    # reaching Blender, and passes here.
    try:
        ldraw_render.render_ldraw_report(
            str(model),
            str(tmp_path / "o.png"),
            azimuths=[Fraction(1, 2)],
            samples=1,
            resolution=32,
        )
    except ValueError as refused:
        assert "azimuth" in str(refused)
        return
    except ldraw_render.LDrawRenderError:
        pass
    assert len(commands) == 2
    # The defect: Blender is handed an azimuth it cannot parse.
    read = _azimuths_as_blender_reads_them(monkeypatch, commands[-1])
    defect(read == [0.5], read)


# ------------------------------------------------------------------ setup CLI

ADDON_API = setup_cli.IMPORTLDRAW_LATEST_API
ADDON_ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/x.zip"
ADDON_ZIP = _zip(
    {
        "ImportLDraw/__init__.py": "bl_info = {}\n",
        "ImportLDraw/loadldraw/loadldraw.py": "# loader\n",
    }
)
RELEASE = json.dumps(
    {"assets": [{"name": "x.zip", "browser_download_url": ADDON_ASSET}]}
).encode()


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="install_importldraw_addon skips every Blender when any one has the "
    "addon, so a newly installed Blender version never gets it",
)
def test_the_addon_is_installed_into_each_blender_that_lacks_it(
    home, monkeypatch, tmp_path, capsys
):
    """Its docstring: "install into each addon dir". After a Blender upgrade
    (4.1 has the addon, 4.2 is new) setup prints "already installed in: 4.1
    — skipping" and succeeds, and 4.2, the Blender on PATH, has no addon."""
    net = _Net(monkeypatch, {ADDON_API: RELEASE, ADDON_ASSET: ADDON_ZIP})
    old, new = tmp_path / "4.1" / "addons", tmp_path / "4.2" / "addons"

    # Positive control: where the only Blender has it, nothing is fetched.
    (old / "io_scene_importldraw").mkdir(parents=True)
    (old / "io_scene_importldraw" / "__init__.py").write_text("old\n")
    assert setup_cli.install_importldraw_addon([old]) is True
    assert net.urls == []
    capsys.readouterr()

    assert setup_cli.install_importldraw_addon([old, new]) is True
    # The defect: the new Blender is skipped along with the old one.
    installed = new / "io_scene_importldraw" / "__init__.py"
    defect(installed.is_file(), capsys.readouterr().out)
    assert installed.read_text() == "bl_info = {}\n"


@pytest.mark.xfail(
    strict=True,
    raises=ContractDefect,
    reason="a library with parts/ but no LDConfig.ldr is refused with 'run "
    "ldraw-mcp-setup', and ldraw-mcp-setup skips it as already present",
)
def test_following_the_missing_ldconfig_advice_repairs_the_library(
    home, monkeypatch, tmp_path
):
    """lookup_color/bill_of_materials refuse a library without LDConfig.ldr
    and tell the caller to run `ldraw-mcp-setup`. Setup decides "present" by
    parts/ alone, so it prints "already present — skipping", exits 0, and the
    next lookup refuses exactly as before. An interrupted extraction leaves
    this state, and so does any library copied without its root files."""
    library = _library(tmp_path / "lib", ldconfig=False)
    complete = _zip(
        {
            "ldraw/LDConfig.ldr": LDCONFIG,
            "ldraw/parts/3001.dat": "0 Brick  2 x  4\n",
        }
    )
    net = _Net(monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: complete})

    with pytest.raises(ldraw_bom.LDrawLibraryError) as refused:
        ldraw_bom.lookup_colour("4", library)
    advice = str(refused.value)
    assert advice == (
        f"no LDConfig.ldr in the LDraw library at {library}; run `ldraw-mcp-setup`"
    )

    # Follow the advice as written (with --force only if it says so).
    argv = ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", str(library)]
    monkeypatch.setattr("sys.argv", argv + (["--force"] if "--force" in advice else []))
    setup_cli.main()

    # Positive control: setup did run, against this folder, and exited 0.
    assert (library / "parts" / "3001.dat").is_file()
    # The defect: nothing was fetched, and the library is refused as before.
    try:
        answer = ldraw_bom.lookup_colour("4", library)
    except ldraw_bom.LDrawLibraryError as exc:
        raise ContractDefect(f"{exc}; fetched {net.urls}") from exc
    assert answer == {"query": "4", "by": "code", "matches": [RED]}
