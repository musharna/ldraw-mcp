"""Fail-loud audit, 2026-12-14: render.py, through a real MCP client.

Three things reached the caller as something other than the failure they were:

- `LDRAW_MCP_BLENDER` naming a path that does not exist was skipped, and the
  search went on to whichever Blender was on PATH;
- `LDRAW_LIBRARY_PATH` naming a folder without `parts/` was skipped, and
  renders and every query answered from `~/.ldraw` instead;
- a report line from the render script in any shape but the one it prints
  passed (no `refused` read as nothing refused), garbled the warning, or was
  masked as `Error executing tool`.

Every Blender here is a real executable run by the real `subprocess.run`: a
Python stand-in that writes one view per azimuth, prints a planned report and
records that it ran. Nothing is installed; HOME and PATH point into tmp_path.
"""

import asyncio
import json
import shutil
import sys
from pathlib import Path

import pytest
from mcp.client import Client

from ldraw_mcp import server

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"

STAND_IN = """\
import json, shutil, sys
from pathlib import Path

me = Path(sys.argv[0])
plan = json.loads(me.with_suffix(".json").read_text())
with open(me.with_suffix(".ran"), "a") as ran:
    ran.write("ran\\n")
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
print(plan["report"], flush=True)
"""

WELL_FORMED = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}'


def _blender(folder: Path, report: str = WELL_FORMED) -> Path:
    """A real executable named `blender` in `folder` that renders like
    blender_script.py and prints `report`; `<it>.ran` counts its runs."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan = {"view": str(VIEW), "report": report}
    program.with_suffix(".json").write_text(json.dumps(plan))
    return program


def _runs(program: Path) -> int:
    ran = program.with_suffix(".ran")
    return len(ran.read_text().splitlines()) if ran.exists() else 0


@pytest.fixture
def world(tmp_path, monkeypatch):
    """HOME with a ~/.ldraw that differs from the fixture library (its 3001 is
    described differently), a Blender on PATH, and neither override set."""
    home = tmp_path / "home"
    home_lib = home / ".ldraw"
    shutil.copytree(FIXTURE_LIBRARY, home_lib)
    (home_lib / "parts" / "3001.dat").write_text("0 Brick from HOME, not asked for\n")
    path_blender = _blender(tmp_path / "path-bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{path_blender.parent}:/usr/bin:/bin")
    monkeypatch.delenv("LDRAW_MCP_BLENDER", raising=False)
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    return {"home_lib": home_lib, "path_blender": path_blender}


def _call(tool: str, args: dict):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def _refusal(tool: str, text: str) -> list[str]:
    """The text blocks of a refusal that reached the caller: the client's
    prefix, then the reason. A masked crash is the prefix with no reason."""
    return [f"Error executing tool {tool}: {text}"]


def _texts(result) -> list[str]:
    return [b.text for b in result.content if b.type == "text"]


def _images(result) -> int:
    return sum(b.type == "image" for b in result.content)


def test_a_blender_override_that_names_nothing_is_refused_not_replaced(
    world, tmp_path, monkeypatch
):
    missing = str(tmp_path / "opt" / "blender-4.2" / "blender")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", missing)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))

    result = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})

    assert result.is_error
    assert _texts(result) == _refusal(
        "render_ldraw_text",
        f"LDRAW_MCP_BLENDER is set to {missing!r}, which does not exist; "
        "point it at the blender binary, or unset it to search PATH",
    )
    # The Blender on PATH was the old code's substitute; it must not have run.
    assert _runs(world["path_blender"]) == 0

    # Positive control, same test: the override naming a real Blender renders
    # with that one, and the one on PATH still does not run.
    chosen = _blender(tmp_path / "opt" / "chosen")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(chosen))
    result = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    assert not result.is_error
    assert (_images(result), _texts(result)) == (1, [])
    assert (_runs(chosen), _runs(world["path_blender"])) == (1, 0)


def test_a_library_override_without_parts_is_refused_by_every_tool(
    world, tmp_path, monkeypatch
):
    empty = tmp_path / "my-library"
    empty.mkdir()
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(empty))
    refusal = (
        f"LDRAW_LIBRARY_PATH is set to {str(empty)!r}, which has no parts/ "
        "folder; run `ldraw-mcp-setup` to install the library there, or point "
        "it at an LDraw library"
    )

    for tool, args in [
        ("bill_of_materials", {"ldr": BRICK}),
        ("search_parts", {"query": "brick"}),
        ("lookup_color", {"query": "4"}),
        ("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"}),
    ]:
        result = _call(tool, args)
        assert (tool, result.is_error, _texts(result)) == (
            tool,
            True,
            _refusal(tool, refusal),
        )
    assert _runs(world["path_blender"]) == 0

    # Positive control, same test: the override naming a library is the one
    # answered from (its 3001 description, not HOME's), and it renders.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    bom = _call("bill_of_materials", {"ldr": BRICK})
    assert not bom.is_error
    rows = json.loads(_texts(bom)[0])["rows"]
    assert [(r["part"], r["description"]) for r in rows] == [
        ("3001.dat", "Brick  2 x  4")
    ]
    render = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    assert (render.is_error, _images(render)) == (False, 1)


@pytest.mark.parametrize(
    "report",
    [
        'LDRAW_MCP_REPORT {"missing": [], "refused": [}',
        "LDRAW_MCP_REPORT []",
        'LDRAW_MCP_REPORT {"refused": []}',
        'LDRAW_MCP_REPORT {"missing": []}',
        'LDRAW_MCP_REPORT {"missing": "3001.dat", "refused": []}',
    ],
)
def test_a_malformed_report_from_blender_reaches_the_caller_by_name(
    world, tmp_path, monkeypatch, report
):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    blender = _blender(tmp_path / "bad-bin", report)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))

    result = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})

    assert result.is_error
    (text,) = _texts(result)
    assert text.startswith(
        "Error executing tool render_ldraw_text: blender's report is not "
    )
    assert text.endswith(f"{report!r}; blender_script.py and render.py are out of step")
    assert _runs(blender) == 1

    # Positive control, same test: the shape the script prints, naming one
    # missing part, renders with the warning naming it.
    good = _blender(
        tmp_path / "good-bin",
        'LDRAW_MCP_REPORT {"missing": ["3001x.dat"], "refused": []}',
    )
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(good))
    result = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    assert not result.is_error
    assert _images(result) == 1
    assert _texts(result) == [server._missing_files_warning(("3001x.dat",))]
