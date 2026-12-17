"""Config audit 2026-12-15: every environment variable and setup option, read
the way a user's configuration reaches them.

The three variables (`LDRAW_MCP_BLENDER`, `LDRAW_LIBRARY_PATH`,
`LDRAW_MCP_DISABLE`) and `ldraw-mcp-setup --ldraw-dir` are driven here for
precedence between them, values that are missing, unusable or conflicting,
and what each tool says back. Nothing is downloaded (the installers are spies)
and no Blender runs: where a process boundary is crossed, the program started
is a stand-in written into `tmp_path` that records its argv.

Tests marked `xfail(strict=True)` reproduce a bug found by this audit and fail
on the current code for the reason in their `reason=`; each one keeps its
positive control (the valid configuration working) in the same test.
"""

from __future__ import annotations

import asyncio
import json
import pwd
import re
import shutil
import sys
from pathlib import Path

import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from ldraw_mcp import render, server, setup_cli

REPO = Path(__file__).resolve().parent.parent
DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
VARIABLES = {"LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH", "LDRAW_MCP_DISABLE"}

DISABLED = "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"

STAND_IN = """\
import json, shutil, sys
from pathlib import Path

me = Path(sys.argv[0])
with open(me.with_suffix(".argv"), "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(me.with_suffix(".png"), f"{out}_{i}.png")
print('LDRAW_MCP_REPORT {"missing": [], "refused": []}', flush=True)
"""


def _stand_in(folder: Path) -> Path:
    """A real executable `blender` in `folder` that renders like
    blender_script.py and appends its argv to `<it>.argv`."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    shutil.copyfile(VIEW, program.with_suffix(".png"))
    return program


def _argvs(program: Path) -> list[list[str]]:
    log = program.with_suffix(".argv")
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _call(tool: str, args: dict):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def _text(result) -> str:
    return "".join(b.text for b in result.content if b.type == "text")


def _report() -> str:
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    return _text(result)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A HOME of its own, an empty PATH folder, and no variable set: nothing
    on this machine (a real Blender, a real ~/.ldraw) can answer."""
    home = tmp_path / "home"
    home.mkdir()
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path_bin))
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    return {"home": home, "path_bin": path_bin}


def _no_home(monkeypatch):
    """No HOME and no passwd entry for this uid (a container run under an
    arbitrary uid with a cleared environment): `Path.home()` cannot answer."""

    def no_entry(uid):
        raise KeyError(f"getpwuid(): uid not found: {uid}")

    monkeypatch.delenv("HOME", raising=False)
    monkeypatch.setattr(pwd, "getpwuid", no_entry)
    with pytest.raises(RuntimeError, match="Could not determine home directory"):
        Path.home()


# --- LDRAW_MCP_DISABLE against the other two ---------------------------------


def test_the_disable_switch_wins_over_overrides_that_name_nothing(world, monkeypatch):
    """With the switch on, a broken override cannot turn `is_available()` or a
    render into a different refusal: the switch is the answer. The report
    still names both broken overrides on their own lines."""
    missing_blender = str(world["home"] / "typo" / "blender")
    missing_library = str(world["home"] / "no-such-library")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", missing_blender)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", missing_library)
    blender_refused = (
        f"LDRAW_MCP_BLENDER is set to {missing_blender!r}, which does not exist; "
        "point it at the blender binary, or unset it to search PATH"
    )
    library_refused = (
        f"LDRAW_LIBRARY_PATH is set to {missing_library!r}, which has no parts/ "
        "folder; run `ldraw-mcp-setup` to install the library there, or point "
        "it at an LDraw library"
    )

    # Positive control: switch off, the first lookup's refusal is raised.
    with pytest.raises(render.LDrawRenderError) as info:
        render.is_available()
    assert str(info.value) == blender_refused

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    assert render.is_available() is False
    model = world["home"] / "m.ldr"
    model.write_text(BRICK)
    with pytest.raises(render.LDrawRenderError) as info:
        render.render_ldraw_report(str(model), str(world["home"] / "o.png"))
    assert str(info.value) == DISABLED
    assert _report() == (
        f"blender: REFUSED: {blender_refused}\n"
        f"ldraw library: REFUSED: {library_refused}\n"
        "available: False"
    )


def test_the_disable_switch_leaves_the_query_tools_on(world, monkeypatch):
    """README: the switch turns RENDERING off. The library queries answer
    exactly as they do without it, while a render in the same configuration
    is refused by the switch."""
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(_stand_in(world["path_bin"])))

    def answers():
        return [
            json.loads(_text(_call(tool, args)))
            for tool, args in (
                ("lookup_color", {"query": "4"}),
                ("search_parts", {"query": "brick 2 x"}),
                ("bill_of_materials", {"ldr": BRICK}),
            )
        ]

    expected = [
        {
            "query": "4",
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
        },
        {
            "query": "brick 2 x",
            "total_matches": 2,
            "truncated": False,
            "parts": [
                {"part": "3001.dat", "description": "Brick  2 x  4"},
                {"part": "3002.dat", "description": "Brick  2 x  3"},
            ],
        },
        {
            "model": "inline.ldr",
            "library": str(FIXTURE_LIBRARY),
            "rows": [
                {
                    "part": "3001.dat",
                    "description": "Brick  2 x  4",
                    "in_library": True,
                    "color_code": 4,
                    "color_name": "Red",
                    "color_rgb": "#B40000",
                    "color_known": True,
                    "quantity": 1,
                }
            ],
            "total_parts": 1,
            "unknown_color_codes": [],
            "parts_not_in_library": [],
        },
    ]
    assert answers() == expected  # switch off

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    assert answers() == expected
    refused = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    assert refused.is_error
    assert _text(refused) == f"Error executing tool render_ldraw_text: {DISABLED}"


# --- LDRAW_LIBRARY_PATH changed while the server runs --------------------------


def test_changing_the_library_override_changes_every_answer(
    world, monkeypatch, tmp_path
):
    """The colour and header caches outlive a call; neither may answer from
    the library the variable named before. A then B then A again."""
    lib_a = tmp_path / "lib-a"
    lib_b = tmp_path / "lib-b"
    shutil.copytree(FIXTURE_LIBRARY, lib_a)
    shutil.copytree(FIXTURE_LIBRARY, lib_b)
    (lib_b / "parts" / "3001.dat").write_text("0 Brick from library B\n")
    config = lib_b / "LDConfig.ldr"
    renamed = config.read_text().replace("0 !COLOUR Red ", "0 !COLOUR Rojo ", 1)
    assert renamed != config.read_text()
    config.write_text(renamed)

    def answer(library: Path):
        monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
        colour = server.lookup_color("4")["matches"][0]["name"]
        parts = server.search_parts("3001")["parts"]
        return colour, parts

    assert answer(lib_a) == (
        "Red",
        [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    )
    assert answer(lib_b) == (
        "Rojo",
        [{"part": "3001.dat", "description": "Brick from library B"}],
    )
    assert answer(lib_a) == (
        "Red",
        [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    )

    # Negative half: an override that stops naming a library is refused, not
    # answered from the last library that worked.
    shutil.rmtree(lib_b / "parts")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(lib_b))
    with pytest.raises(ToolError) as info:
        server.search_parts("3001")
    assert str(info.value) == (
        f"LDRAW_LIBRARY_PATH is set to {str(lib_b)!r}, which has no parts/ folder; "
        "run `ldraw-mcp-setup` to install the library there, or point it at an "
        "LDraw library"
    )


# --- the configured Blender and library reach the process ----------------------


def test_the_configured_blender_and_library_are_what_the_render_process_gets(
    world, monkeypatch, tmp_path
):
    """Real execution across the process boundary: whichever Blender the
    configuration chooses is the program started, and whichever library it
    chooses is its --ldraw-dir. Override beats PATH beats nothing; override
    library beats ~/.ldraw."""
    on_path = _stand_in(world["path_bin"])
    chosen = _stand_in(tmp_path / "opt" / "blender-4.2")
    home_lib = world["home"] / ".ldraw"
    shutil.copytree(FIXTURE_LIBRARY, home_lib)
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"

    def render_once():
        return render.render_ldraw_report(
            str(model), str(out), azimuths=(30.0,), samples=1, resolution=64
        )

    def expected_argv(prefix: str, library: Path) -> list[str]:
        return [
            "-b",
            "--factory-startup",
            "-P",
            str(render.BLENDER_SCRIPT),
            "--",
            "--ldr",
            str(model),
            "--out",
            prefix,
            "--azimuths=30.0",
            "--samples",
            "1",
            "--resolution",
            "64",
            "--ldraw-dir",
            str(library),
        ]

    # Both overrides set: the chosen Blender runs on the fixture library.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(chosen))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    assert render_once() == render.RenderResult(str(out), ())
    (argv,) = _argvs(chosen)
    prefix = argv[argv.index("--out") + 1]
    assert Path(prefix).name == "view"
    assert not Path(prefix).parent.exists(), "the views' folder was not removed"
    assert argv == expected_argv(prefix, FIXTURE_LIBRARY)
    assert _argvs(on_path) == []

    # Negative: a library override without parts/ is refused before any
    # process starts, even though ~/.ldraw would have answered.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path))
    with pytest.raises(render.LDrawRenderError):
        render_once()
    assert (len(_argvs(chosen)), len(_argvs(on_path))) == (1, 0)

    # Neither override: PATH's Blender runs on ~/.ldraw.
    monkeypatch.delenv("LDRAW_MCP_BLENDER")
    monkeypatch.delenv("LDRAW_LIBRARY_PATH")
    out.unlink()
    assert render_once() == render.RenderResult(str(out), ())
    (argv,) = _argvs(on_path)
    assert argv == expected_argv(argv[argv.index("--out") + 1], home_lib)
    assert len(_argvs(chosen)) == 1


# --- ldraw-mcp-setup: --ldraw-dir against LDRAW_LIBRARY_PATH -------------------


class _Installers:
    """Both installers replaced by spies: nothing is downloaded and no
    Blender configuration is read or written."""

    def __init__(self, monkeypatch):
        self.library_dirs: list[Path] = []
        self.addon_calls = 0

        def library(ldraw_dir, force=False):
            self.library_dirs.append(ldraw_dir)
            return True

        def addon(dirs, force=False):
            self.addon_calls += 1
            return True

        monkeypatch.setattr(setup_cli, "install_ldraw_library", library)
        monkeypatch.setattr(setup_cli, "install_importldraw_addon", addon)
        monkeypatch.setattr(setup_cli, "detect_blender_addon_dirs", list)


def _setup(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", *argv])
    setup_cli.main()


SETUP_COMPLETE = (
    "\n"
    "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
    'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"\n'
)


def test_the_library_flag_beats_the_variable(world, monkeypatch, capsys, tmp_path):
    spies = _Installers(monkeypatch)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / "from-env"))

    _setup(monkeypatch, "--skip-addon")  # positive control: the variable alone
    _setup(monkeypatch, "--skip-addon", "--ldraw-dir", str(tmp_path / "from-flag"))

    assert spies.library_dirs == [tmp_path / "from-env", tmp_path / "from-flag"]
    assert spies.addon_calls == 0
    assert capsys.readouterr().out == SETUP_COMPLETE * 2


# --- the variables are documented where a user configures them ---------------


def _variables_read_by_the_package() -> set[str]:
    names = set()
    for source in (REPO / "src" / "ldraw_mcp").glob("*.py"):
        names |= set(re.findall(r'os\.environ\.get\("([A-Z_]+)"\)', source.read_text()))
    return names


def _readme_table() -> set[str]:
    readme = (REPO / "README.md").read_text()
    section = readme.split("### Environment variables", 1)[1].split("\n### ", 1)[0]
    return set(re.findall(r"^\| `([A-Z_]+)`", section, flags=re.MULTILINE))


def test_the_readme_and_render_docstring_list_every_variable_the_package_reads():
    assert _variables_read_by_the_package() == VARIABLES
    assert _readme_table() == VARIABLES
    docstring = render.__doc__.split("Environment variables:", 1)[1]
    assert (
        set(re.findall(r"^  ([A-Z_]+)\s", docstring, flags=re.MULTILINE)) == VARIABLES
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server.json (the MCP registry manifest) does not declare LDRAW_MCP_DISABLE",
)
def test_the_registry_manifest_declares_every_variable_the_package_reads():
    manifest = json.loads((REPO / "server.json").read_text())
    (package,) = manifest["packages"]
    declared = {v["name"] for v in package["environmentVariables"]}
    # Positive control: what it does declare is real, and optional.
    assert declared <= VARIABLES
    assert all(v["isRequired"] is False for v in package["environmentVariables"])
    assert declared == VARIABLES


# --- bugs: a value the user would expect to work ------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=render.LDrawRenderError,
    reason="LDRAW_LIBRARY_PATH='~/lib' is expanded by ldraw-mcp-setup (installs "
    "into $HOME/lib) but not by render.ldraw_library_dir, which refuses it",
)
def test_a_library_variable_with_a_tilde_names_the_same_folder_to_setup_and_server(
    world, monkeypatch
):
    """An MCP client's JSON `env` block, or a quoted `export`, passes `~`
    through unexpanded. Setup installs into the home folder; every tool then
    refuses the same value and says to run setup, which says it is done."""
    spies = _Installers(monkeypatch)
    installed = world["home"] / "lib"
    (installed / "parts").mkdir(parents=True)

    # Positive control: an absolute value names one folder to both.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(installed))
    _setup(monkeypatch, "--skip-addon")
    assert spies.library_dirs == [installed]
    assert render.ldraw_library_dir() == installed

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    _setup(monkeypatch, "--skip-addon")
    assert spies.library_dirs == [installed, installed]
    assert render.ldraw_library_dir() == installed


# --- bugs: no home folder -----------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=RuntimeError,
    reason="ldraw-mcp-setup --ldraw-dir DIR crashes with RuntimeError when no home "
    "folder can be found: the ~/.ldraw default is computed before args are parsed",
)
def test_setup_with_an_explicit_folder_needs_no_home(
    world, monkeypatch, capsys, tmp_path
):
    spies = _Installers(monkeypatch)
    target = tmp_path / "opt-ldraw"

    # Positive control: with a home folder, the named folder is installed.
    _setup(monkeypatch, "--skip-addon", "--ldraw-dir", str(target))
    assert spies.library_dirs == [target]
    assert capsys.readouterr().out == SETUP_COMPLETE

    _no_home(monkeypatch)
    _setup(monkeypatch, "--skip-addon", "--ldraw-dir", str(target))
    assert spies.library_dirs == [target, target]
    assert capsys.readouterr().out == SETUP_COMPLETE


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="with no home folder, render.ldraw_library_dir raises RuntimeError from "
    "Path.home(); check_renderer and the query tools mask it as 'Error executing tool'",
)
def test_check_renderer_reports_without_a_home_folder(world, monkeypatch):
    blender = _stand_in(world["path_bin"])
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    shutil.copytree(FIXTURE_LIBRARY, world["home"] / ".ldraw")

    # Positive control: with a home folder, its library is found.
    assert _report() == (
        f"blender: {blender}\nldraw library: {world['home'] / '.ldraw'}\navailable: True"
    )

    _no_home(monkeypatch)
    result = _call("check_renderer", {})
    assert _text(result) != "Error executing tool check_renderer"
    assert not result.is_error
    lines = _text(result).split("\n")
    assert lines[0] == f"blender: {blender}"
    assert lines[1].startswith("ldraw library: ")


# --- bugs: check_renderer's diagnosis ----------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="with LDRAW_MCP_DISABLE=1 check_renderer says 'available: False' beside "
    "two found pieces and never says why",
)
def test_check_renderer_names_the_disable_switch_when_it_is_the_reason(
    world, monkeypatch
):
    blender = _stand_in(world["path_bin"])
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    found = f"blender: {blender}\nldraw library: {FIXTURE_LIBRARY}\n"

    assert _report() == found + "available: True"  # positive control

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    report = _report()
    assert report.startswith(found + "available: False")
    assert "LDRAW_MCP_DISABLE" in report, report


@pytest.mark.parametrize("variable", ["LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH"])
def test_an_override_the_filesystem_rejects_is_reported_on_its_line(
    world, monkeypatch, tmp_path, variable
):
    """A name past NAME_MAX. On Python 3.11-3.13 `exists()`/`is_dir()` raise
    OSError (ENAMETOOLONG), which check_renderer let escape and the whole
    report was lost (fixed in #122); on 3.14 they return False and the lookup
    refuses the override. Either way the piece's own line is the refusal,
    naming the value, and the other piece is still reported."""
    blender = _stand_in(world["path_bin"])
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    # (line index, label, line when valid) per variable
    pieces = {
        "LDRAW_MCP_BLENDER": (0, "blender", f"blender: {blender}"),
        "LDRAW_LIBRARY_PATH": (1, "ldraw library", f"ldraw library: {FIXTURE_LIBRARY}"),
    }
    # Positive control: both overrides valid.
    assert _report() == "\n".join(
        [
            pieces["LDRAW_MCP_BLENDER"][2],
            pieces["LDRAW_LIBRARY_PATH"][2],
            "available: True",
        ]
    )

    too_long = str(tmp_path / ("x" * 300))  # NAME_MAX is 255
    monkeypatch.setenv(variable, too_long)
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    got = _text(result).split("\n")
    index, label, _ = pieces[variable]
    (other_index, _, other_line) = next(v for k, v in pieces.items() if k != variable)
    assert len(got) == 3
    assert got[other_index] == other_line
    assert got[index].startswith(f"{label}: REFUSED: ")
    assert too_long in got[index]
    assert got[2] == "available: False"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="LDRAW_MCP_BLENDER naming a directory or a non-executable file is "
    "reported 'available: True' by check_renderer; every render then fails",
)
@pytest.mark.parametrize("kind", ["directory", "not-executable"])
def test_check_renderer_does_not_call_an_unrunnable_blender_available(
    world, monkeypatch, tmp_path, kind
):
    blender = _stand_in(tmp_path / "good")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    # Positive control: a runnable Blender and a library are available, and
    # the render that report promises works.
    assert _report() == (
        f"blender: {blender}\nldraw library: {FIXTURE_LIBRARY}\navailable: True"
    )
    out = tmp_path / "ok.png"
    assert render.render_ldraw_report(
        str(model), str(out), azimuths=(0.0,), samples=1, resolution=64
    ) == render.RenderResult(str(out), ())

    if kind == "directory":
        unrunnable = tmp_path / "blender-dir"
        unrunnable.mkdir()
    else:
        unrunnable = tmp_path / "blender-file"
        unrunnable.write_text("not a program\n")
        unrunnable.chmod(0o644)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(unrunnable))
    # The renders this report vouches for are refused:
    with pytest.raises(render.LDrawRenderError, match="^cannot execute blender at "):
        render.render_ldraw_report(
            str(model),
            str(tmp_path / "o.png"),
            azimuths=(0.0,),
            samples=1,
            resolution=64,
        )
    assert _report().split("\n")[2] == "available: False"
