"""Optional-dependency audit, 2026-12-15: what the caller sees when a piece the
tools lean on is absent - Blender, the ImportLDraw addon, the LDraw library or
a file of it, the network, the package inside Blender's own Python.

The question each test asks is whether the absence reaches the caller as a
clear refusal that names the missing piece and a step that fixes it, or as a
crash from deep inside, a wrong "available", or advice that leads nowhere.

Nothing is installed and nothing is downloaded: HOME, PATH and the library
are folders under tmp_path, every `urlopen` is a fake that serves planned
bytes and fails the test on any URL it was not planned for, and every
"Blender" is a real executable stand-in run by the real `subprocess.run`.
Tools are called through a real MCP client, since what the caller sees is
what crosses that boundary.

Tests marked xfail(strict=True) reproduce a defect found by this audit; each
reason names it. Their positive control runs first, so a fix that breaks the
working path cannot turn them into an XPASS.
"""

import asyncio
import io
import json
import subprocess
import sys
import urllib.error
import zipfile
from pathlib import Path

import pytest
from mcp.client import Client

from ldraw_mcp import bom as ldraw_bom
from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server, setup_cli

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
SRC = Path(ldraw_render.__file__).resolve().parent
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
SMALL = {"azimuths": "0", "resolution": 64, "samples": 1}

NO_LIBRARY = "no LDraw library found (run `ldraw-mcp-setup` or set LDRAW_LIBRARY_PATH)"
UNAVAILABLE = (
    "render unavailable (need blender + ImportLDraw addon "
    "+ LDraw library in ~/.ldraw; run `ldraw-mcp-setup`)"
)
ADDON_ZIP_URL = "https://example.invalid/importldraw-1.2.3.zip"
RED = "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"
ADDON_INIT = "bl_info = {'name': 'Import LDraw'}\n"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _call(name: str, args: dict) -> tuple[bool, str]:
    """(is_error, text) of one tool call through a real MCP client."""

    async def go():
        async with Client(server.mcp) as client:
            result = await client.call_tool(name, args)
        text = "".join(b.text for b in result.content if b.type == "text")
        return result.is_error, text

    return asyncio.run(go())


def _refused(tool: str, message: str) -> tuple[bool, str]:
    """What a caller of `tool` sees for a refusal: the error flag and the
    refusal's own text after MCP's prefix."""
    return True, f"Error executing tool {tool}: {message}"


def _zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


COMPLETE_ZIP = _zip(
    {
        "ldraw/LDConfig.ldr": RED,
        "ldraw/parts/3001.dat": "0 Brick  2 x  4\n",
    }
)
ADDON_ZIP = _zip(
    {
        "io_scene_importldraw/__init__.py": ADDON_INIT,
        "io_scene_importldraw/loadldraw/loadldraw.py": "",
    }
)
RELEASE_JSON = json.dumps(
    {
        "assets": [
            {"name": "importldraw-1.2.3.zip", "browser_download_url": ADDON_ZIP_URL}
        ]
    }
).encode()


class _Net:
    """A fake `urllib.request.urlopen`: serves the planned body (or raises the
    planned exception) per URL and records every URL asked for. An unplanned
    URL raises, and is also kept in `unplanned`, since the installers' broad
    `except Exception` would otherwise log it as an ordinary download failure."""

    def __init__(self, plan: dict[str, bytes | Exception]):
        self.plan = plan
        self.asked: list[str] = []
        self.unplanned: list[str] = []

    def __call__(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        self.asked.append(url)
        if url not in self.plan:
            self.unplanned.append(url)
            raise AssertionError(f"unplanned network call to {url}")
        body = self.plan[url]
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(body)


ONLINE = {
    setup_cli.LDRAW_LIBRARY_URL: COMPLETE_ZIP,
    setup_cli.IMPORTLDRAW_LATEST_API: RELEASE_JSON,
    ADDON_ZIP_URL: ADDON_ZIP,
}


def _offline() -> dict[str, Exception]:
    return {
        setup_cli.LDRAW_LIBRARY_URL: urllib.error.URLError("no route to host"),
        setup_cli.IMPORTLDRAW_LATEST_API: urllib.error.URLError("no route to host"),
    }


@pytest.fixture
def env(monkeypatch, tmp_path):
    """An empty world: HOME and PATH are empty folders, no overrides set."""
    home = tmp_path / "home"
    home.mkdir()
    path_dir = tmp_path / "path"
    path_dir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path_dir))
    for var in ("LDRAW_LIBRARY_PATH", "LDRAW_MCP_BLENDER", "LDRAW_MCP_DISABLE"):
        monkeypatch.delenv(var, raising=False)
    if Path("/usr/share/ldraw/parts").is_dir():
        pytest.skip("this host has a system LDraw library the lookup falls back to")
    return home


def _setup(monkeypatch, net: _Net, *argv: str) -> int:
    """Run `ldraw-mcp-setup` with `argv` against the fake network."""
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", net)
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", *argv])
    try:
        setup_cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


STAND_IN_RENDERS = """\
import shutil, sys
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile({view!r}, f"{{out}}_{{i}}.png")
print('LDRAW_MCP_REPORT {{"missing": [], "refused": []}}', flush=True)
"""

# What Blender does when the -P script raises: it prints the traceback to
# stderr and, without --python-exit-code, carries on and exits 0. The lines
# below are blender_script.enable_addon's own failure.
STAND_IN_NO_ADDON = """\
import sys
print("Blender 4.2.0 (hash a51f293548ad built 2024-07-16)", flush=True)
sys.stderr.write(
    "Traceback (most recent call last):\\n"
    '  File "blender_script.py", line 176, in main\\n'
    "    enable_addon()\\n"
    '  File "blender_script.py", line 65, in enable_addon\\n'
    '    raise RuntimeError("ImportLDraw addon not found in Blender addons")\\n'
    "RuntimeError: ImportLDraw addon not found in Blender addons\\n"
)
print("\\nBlender quit", flush=True)
"""


def _blender(folder: Path, body: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + body)
    program.chmod(0o755)
    return program


def _install_fake_addon(home: Path, version: str = "4.2") -> Path:
    addon = home / ".config" / "blender" / version / "scripts" / "addons"
    package = addon / "io_scene_importldraw"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(ADDON_INIT)
    return addon


def _rows_without_library() -> dict:
    return {
        "model": "inline.ldr",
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
                "quantity": 1,
            }
        ],
        "total_parts": 1,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }


# --------------------------------------------------------------------------
# the LDraw library is absent
# --------------------------------------------------------------------------


def test_no_library_refuses_the_queries_that_need_one_and_counts_without_one(
    env, monkeypatch
):
    for tool, args in (
        ("lookup_color", {"query": "red"}),
        ("search_parts", {"query": "brick"}),
    ):
        assert _call(tool, args) == _refused(tool, NO_LIBRARY), tool
    # A parts list does not need the library: same counts, names left null.
    error, text = _call("bill_of_materials", {"ldr": BRICK})
    assert not error, text
    assert json.loads(text) == _rows_without_library()

    # Positive control: the same calls answer once the library is there.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    error, text = _call("lookup_color", {"query": "4"})
    assert not error, text
    assert [m["code"] for m in json.loads(text)["matches"]] == [4]
    error, text = _call("search_parts", {"query": "3001"})
    assert not error, text
    assert [p["part"] for p in json.loads(text)["parts"]] == ["3001.dat"]


def test_a_library_without_ldconfig_is_refused_by_name_not_by_a_crash(
    env, tmp_path, monkeypatch
):
    library = tmp_path / "partial"
    (library / "parts").mkdir(parents=True)
    (library / "parts" / "3001.dat").write_text("0 Brick  2 x  4\n")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    refusal = (
        f"no LDConfig.ldr in the LDraw library at {library}; run `ldraw-mcp-setup`"
    )
    assert _call("lookup_color", {"query": "red"}) == _refused("lookup_color", refusal)
    assert _call("bill_of_materials", {"ldr": BRICK}) == _refused(
        "bill_of_materials", refusal
    )
    # Positive control: the part search reads only parts/, and answers.
    error, text = _call("search_parts", {"query": "brick"})
    assert not error, text
    assert json.loads(text) == {
        "query": "brick",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }


@pytest.mark.xfail(
    strict=True,
    reason="a library with parts/ but no LDConfig.ldr is refused with 'run "
    "ldraw-mcp-setup', and ldraw-mcp-setup skips it as already present, so "
    "the advice never fixes it",
)
def test_following_the_missing_ldconfig_advice_fixes_the_library(
    env, tmp_path, monkeypatch, capsys
):
    # Positive control: a fresh folder is installed by the same command.
    fresh = tmp_path / "fresh"
    net = _Net(ONLINE)
    assert _setup(monkeypatch, net, "--skip-addon", "--ldraw-dir", str(fresh)) == 0
    assert ldraw_bom.lookup_colour("4", fresh)["matches"][0]["name"] == "Red"

    library = tmp_path / "partial"
    (library / "parts").mkdir(parents=True)
    with pytest.raises(ldraw_bom.LDrawLibraryError) as refused:
        ldraw_bom.lookup_colour("4", library)
    advice = str(refused.value)
    assert "ldraw-mcp-setup" in advice
    capsys.readouterr()
    # Run the command the refusal names, with --force only if it says so.
    argv = ["--skip-addon", "--ldraw-dir", str(library)]
    if "--force" in advice:
        argv.append("--force")
    assert _setup(monkeypatch, net, *argv) == 0
    out = capsys.readouterr().out
    # On the defect: "[ldraw] library already present at ... — skipping".
    assert "skipping" not in out, out
    assert ldraw_bom.lookup_colour("4", library)["matches"][0]["name"] == "Red"


@pytest.mark.xfail(
    strict=True,
    reason="an LDConfig.ldr that is not UTF-8 (a truncated or corrupt download) "
    "escapes as a bare UnicodeDecodeError naming neither the file nor the library",
)
def test_an_undecodable_ldconfig_is_refused_as_a_library_error(tmp_path):
    good = tmp_path / "good"
    (good / "parts").mkdir(parents=True)
    (good / "LDConfig.ldr").write_text(RED)
    # Positive control: the same line, decodable, is read.
    assert ldraw_bom.lookup_colour("4", good)["matches"][0]["rgb"] == "#C91A09"

    bad = tmp_path / "bad"
    (bad / "parts").mkdir(parents=True)
    (bad / "LDConfig.ldr").write_bytes(RED.encode() + b"0 // \xff\n")
    with pytest.raises(ldraw_bom.LDrawLibraryError) as refused:
        ldraw_bom.lookup_colour("4", bad)
    assert "LDConfig.ldr" in str(refused.value)


@pytest.mark.xfail(
    strict=True,
    reason="LDRAW_LIBRARY_PATH='~/x' is expanded by ldraw-mcp-setup (which "
    "installs there) but not by the server, which refuses it and says to run "
    "ldraw-mcp-setup",
)
def test_setup_and_server_read_a_tilde_library_path_the_same_way(env, monkeypatch):
    net = _Net(ONLINE)
    # Positive control: an absolute LDRAW_LIBRARY_PATH, installed by setup,
    # is the library the server answers from.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(env / "abs"))
    assert _setup(monkeypatch, net, "--skip-addon") == 0
    error, text = _call("search_parts", {"query": "3001"})
    assert not error, text
    assert json.loads(text)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4"}
    ]

    # The same variable written with a ~, as an MCP client's JSON env holds it
    # (no shell expands it there).
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lego")
    assert _setup(monkeypatch, net, "--skip-addon") == 0
    assert (env / "lego" / "parts" / "3001.dat").is_file()  # setup expanded it
    error, text = _call("search_parts", {"query": "3001"})
    assert not error, text
    assert json.loads(text)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4"}
    ]


# --------------------------------------------------------------------------
# Blender is absent or unusable
# --------------------------------------------------------------------------


def test_no_blender_anywhere_is_refused_before_anything_runs(env, monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    assert _call("check_renderer", {}) == (
        False,
        (
            "blender: NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)\n"
            f"ldraw library: {FIXTURE_LIBRARY}\n"
            "available: False"
        ),
    )
    assert _call("render_ldraw_text", {"ldr": BRICK, **SMALL}) == _refused(
        "render_ldraw_text", UNAVAILABLE
    )

    # Positive control: ~/.local/bin/blender, the last place searched, is
    # found, reported, and run.
    blender = _blender(env / ".local" / "bin", STAND_IN_RENDERS.format(view=str(VIEW)))
    _install_fake_addon(env)
    error, text = _call("check_renderer", {})
    assert (error, text.splitlines()[0]) == (False, f"blender: {blender}")
    assert text.splitlines()[-1] == "available: True"
    error, text = _call("render_ldraw_text", {"ldr": BRICK, **SMALL})
    assert (error, text) == (False, "")  # the image alone, no warning


def test_blender_without_the_addon_names_the_addon_in_the_failure(
    env, tmp_path, monkeypatch
):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv(
        "LDRAW_MCP_BLENDER", str(_blender(tmp_path / "noaddon", STAND_IN_NO_ADDON))
    )
    assert _call("render_ldraw_text", {"ldr": BRICK, **SMALL}) == _refused(
        "render_ldraw_text",
        "blender render failed (exit 0, missing 1 view(s)):\n"
        "Blender 4.2.0 (hash a51f293548ad built 2024-07-16)\n"
        "\n"
        "Blender quit\n"
        "Traceback (most recent call last):\n"
        '  File "blender_script.py", line 176, in main\n'
        "    enable_addon()\n"
        '  File "blender_script.py", line 65, in enable_addon\n'
        '    raise RuntimeError("ImportLDraw addon not found in Blender addons")\n'
        "RuntimeError: ImportLDraw addon not found in Blender addons",
    )

    # Positive control: a Blender that has the addon renders the same call.
    monkeypatch.setenv(
        "LDRAW_MCP_BLENDER",
        str(_blender(tmp_path / "withaddon", STAND_IN_RENDERS.format(view=str(VIEW)))),
    )
    assert _call("render_ldraw_text", {"ldr": BRICK, **SMALL}) == (False, "")


@pytest.mark.xfail(
    strict=True,
    reason="check_renderer says 'available: True' when LDRAW_MCP_BLENDER names "
    "a directory, which every render then fails to execute",
)
def test_check_renderer_does_not_call_an_unexecutable_blender_available(
    env, tmp_path, monkeypatch
):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    _install_fake_addon(env)
    # Positive control: an executable Blender is available and renders.
    monkeypatch.setenv(
        "LDRAW_MCP_BLENDER",
        str(_blender(tmp_path / "good", STAND_IN_RENDERS.format(view=str(VIEW)))),
    )
    assert _call("check_renderer", {})[1].splitlines()[-1] == "available: True"
    assert _call("render_ldraw_text", {"ldr": BRICK, **SMALL}) == (False, "")

    folder = tmp_path / "blender-4.2"
    folder.mkdir()
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(folder))
    # Every render with it is refused (today as "cannot execute blender").
    error, text = _call("render_ldraw_text", {"ldr": BRICK, **SMALL})
    assert error and str(folder) in text, text
    error, report = _call("check_renderer", {})
    assert not error
    assert "available: True" not in report, report


@pytest.mark.xfail(
    strict=True,
    reason="check_renderer, documented as diagnosing the Blender / addon / "
    "parts-library setup, never looks for the ImportLDraw addon",
)
def test_check_renderer_reports_on_the_addon(env, tmp_path, monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv(
        "LDRAW_MCP_BLENDER",
        str(_blender(tmp_path / "bin", STAND_IN_RENDERS.format(view=str(VIEW)))),
    )
    addons = _install_fake_addon(env)
    # Positive control: with the addon installed the stack is available.
    error, report = _call("check_renderer", {})
    assert (error, report.splitlines()[-1]) == (False, "available: True")

    (addons / "io_scene_importldraw" / "__init__.py").unlink()
    (addons / "io_scene_importldraw").rmdir()
    error, report = _call("check_renderer", {})
    assert not error
    others = [
        line
        for line in report.splitlines()
        if not line.startswith(("blender:", "ldraw library:"))
    ]
    assert any("addon" in line.lower() for line in others), report


# --------------------------------------------------------------------------
# the network is absent, or the setup finds only part of what it needs
# --------------------------------------------------------------------------


def test_setup_with_no_network_prints_every_manual_step_and_exits_1(
    env, monkeypatch, capsys
):
    addons = env / ".config" / "blender" / "4.2" / "scripts" / "addons"
    addons.mkdir(parents=True)
    library = env / ".ldraw"
    net = _Net(_offline())
    assert _setup(monkeypatch, net) == 1
    assert net.unplanned == []
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {setup_cli.LDRAW_LIBRARY_URL} ...\n"
        "[ldraw] download FAILED: <urlopen error no route to host>\n"
        "[ldraw] manual step: download complete.zip from\n"
        f"          {setup_cli.LDRAW_LIBRARY_URL}\n"
        f"        and unzip it so that {library}/parts/ exists.\n"
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...\n"
        "[addon] could not query GitHub release: <urlopen error no route to host>\n"
        f"[addon] manual step: download the addon zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
        "\n"
        "Setup finished with warnings — see messages above for manual steps.\n"
    )
    assert sorted(p.name for p in library.iterdir()) == []
    assert sorted(p.name for p in addons.iterdir()) == []

    # Positive control: the same command online installs both and exits 0.
    net = _Net(ONLINE)
    assert _setup(monkeypatch, net) == 0
    assert net.asked == [
        setup_cli.LDRAW_LIBRARY_URL,
        setup_cli.IMPORTLDRAW_LATEST_API,
        ADDON_ZIP_URL,
    ]
    assert (library / "LDConfig.ldr").read_text() == RED
    assert (addons / "io_scene_importldraw" / "__init__.py").read_text() == ADDON_INIT


def test_a_rate_limited_release_query_is_a_manual_step_not_a_crash(
    env, monkeypatch, capsys
):
    addons = env / ".config" / "blender" / "4.2" / "scripts" / "addons"
    addons.mkdir(parents=True)
    limited = urllib.error.HTTPError(
        setup_cli.IMPORTLDRAW_LATEST_API, 403, "rate limit exceeded", {}, None
    )
    net = _Net({setup_cli.IMPORTLDRAW_LATEST_API: limited})
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", net)
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert capsys.readouterr().out == (
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...\n"
        "[addon] could not query GitHub release: HTTP Error 403: rate limit exceeded\n"
        f"[addon] manual step: download the addon zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
    )
    assert list(addons.iterdir()) == []

    # Positive control: the release answers, the addon is installed.
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", _Net(ONLINE))
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert (addons / "io_scene_importldraw" / "__init__.py").read_text() == ADDON_INIT


def test_a_release_without_a_zip_or_zipball_is_a_manual_step(env, monkeypatch, capsys):
    addons = env / ".config" / "blender" / "4.2" / "scripts" / "addons"
    addons.mkdir(parents=True)
    bare = json.dumps({"assets": [{"name": "notes.txt"}]}).encode()
    net = _Net({setup_cli.IMPORTLDRAW_LATEST_API: bare})
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", net)
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert net.asked == [setup_cli.IMPORTLDRAW_LATEST_API]
    assert capsys.readouterr().out == (
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...\n"
        "[addon] no downloadable zip asset found in the latest release\n"
        f"[addon] manual step: download the addon zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
    )
    # Positive control: a release with a zip asset is downloaded and installed.
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", _Net(ONLINE))
    assert setup_cli.install_importldraw_addon([addons]) is True


@pytest.mark.xfail(
    strict=True,
    reason="ldraw-mcp-setup skips the addon for every Blender when one "
    "version's addons dir already has it, so a newly installed Blender "
    "never gets it and setup still reports success",
)
def test_setup_installs_the_addon_into_a_new_blender_beside_an_old_one(
    tmp_path, monkeypatch
):
    def addon_dirs(home: Path) -> list[Path]:
        for version in ("4.1", "4.2"):
            (home / ".config" / "blender" / version / "scripts" / "addons").mkdir(
                parents=True
            )
        monkeypatch.setenv("HOME", str(home))
        return setup_cli.detect_blender_addon_dirs()

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", _Net(ONLINE))
    # Positive control: neither has it, both get it.
    dirs = addon_dirs(tmp_path / "fresh")
    assert setup_cli.install_importldraw_addon(dirs) is True
    assert [(d / "io_scene_importldraw" / "__init__.py").is_file() for d in dirs] == [
        True,
        True,
    ]

    # Blender 4.1 had it; 4.2 was installed (and launched once) since.
    dirs = addon_dirs(tmp_path / "upgraded")
    (dirs[0] / "io_scene_importldraw").mkdir()
    (dirs[0] / "io_scene_importldraw" / "__init__.py").write_text(ADDON_INIT)
    assert setup_cli.install_importldraw_addon(dirs) is True
    assert (dirs[1] / "io_scene_importldraw" / "__init__.py").read_text() == ADDON_INIT


# --------------------------------------------------------------------------
# Blender's own Python has none of this package's dependencies
# --------------------------------------------------------------------------

# Blender's bundled Python has neither ldraw_mcp nor mcp nor pillow installed.
# blender_script.py imports `bpy` (given a stub here) and loads bom.py by path;
# -I -S hides site-packages and the working directory, as Blender's does.
LOAD_IN_BARE_PYTHON = """\
import sys, types, runpy
sys.modules["bpy"] = types.ModuleType("bpy")
script = runpy.run_path(sys.argv[1], run_name="not_main")
rule = script["ldraw_bom"]
print(rule.check_reference("S\\\\3001s01.dat"))
try:
    rule.check_reference("../etc/passwd")
except rule.LDrawModelError as exc:
    print(exc)
for name in ("ldraw_mcp", "mcp", "PIL"):
    print(name, name in sys.modules)
"""


def test_the_render_script_loads_its_reference_rule_without_site_packages(tmp_path):
    def bare(code: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", "-S", "-c", code, *args],
            capture_output=True,
            text=True,
            cwd=tmp_path,
            timeout=60,
            check=False,
        )

    # Control: the bare interpreter really cannot see the installed package,
    # so a pass below is not the package leaking in.
    hidden = bare("import ldraw_mcp")
    assert hidden.returncode == 1
    assert hidden.stderr.splitlines()[-1] == (
        "ModuleNotFoundError: No module named 'ldraw_mcp'"
    )

    loaded = bare(LOAD_IN_BARE_PYTHON, str(SRC / "blender_script.py"))
    assert (loaded.returncode, loaded.stderr) == (0, "")
    assert loaded.stdout.splitlines() == [
        "s/3001s01.dat",
        "reference '../etc/passwd' leaves the model's directory; refusing to follow it",
        "ldraw_mcp False",
        "mcp False",
        "PIL False",
    ]
