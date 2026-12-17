"""Audit: hidden shared state between calls and between tests.

The server is one long-lived process, so anything a call leaves behind in a
module-level cache, a global, a default argument or the environment is read by
every later call. Each test here changes the shared thing between two calls in
one process and checks that the second call answers for the state as it is
NOW, beside a control that the first call answered correctly.

What holds state across calls in this package, and where it is exercised:

  - `bom._colours_cached`, an `lru_cache` over LDConfig.ldr: the values it
    hands out, and the key it is looked up by;
  - `bom._HEADER_CACHE`, the part-header cache behind `search_parts`;
  - `bom._Model`, per call: sibling listings and sub-model counts;
  - the environment (`LDRAW_LIBRARY_PATH`, `LDRAW_MCP_BLENDER`,
    `LDRAW_MCP_DISABLE`), read by `render` and `setup_cli`;
  - `render_ldraw_report`'s default azimuths and the temp folders the
    render tools make.

Nothing here touches the network or a real Blender: Blender is a stand-in for
`subprocess.run`, and every library, home folder and temp folder is under
tmp_path. Every test starts with a cold colour cache and an empty header
cache of its own, so no test can be answered from state another left behind.

Tests marked xfail(strict=True) reproduce a bug that is still in the code; the
reason names it. When the bug is fixed the test passes, strict xfail turns
that into a failure, and the marker is removed.
"""

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from ldraw_mcp import bom, render, server, setup_cli

DATA = Path(__file__).parent / "data"
VIEW = DATA / "good_render.png"

RED = "0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333\n"
BLUE = "0 !COLOUR Blue CODE 1 VALUE #1E5AA8 EDGE #333333\n"
RED_BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"

RED_ENTRY = {
    "code": 4,
    "name": "Red",
    "rgb": "#B40000",
    "edge": "#333333",
    "alpha": None,
    "finish": None,
}
BLUE_ENTRY = {**RED_ENTRY, "code": 1, "name": "Blue", "rgb": "#1E5AA8"}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    """A cold colour cache, an empty header cache, a HOME under tmp_path and
    none of the package's variables set, for this test alone."""
    bom._colours_cached.cache_clear()
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("LDRAW_LIBRARY_PATH", "LDRAW_MCP_BLENDER", "LDRAW_MCP_DISABLE"):
        monkeypatch.delenv(name, raising=False)
    yield
    bom._colours_cached.cache_clear()


def _library(folder: Path, ldconfig: str = RED, parts: dict | None = None) -> Path:
    (folder / "parts").mkdir(parents=True, exist_ok=True)
    (folder / "LDConfig.ldr").write_text(ldconfig, encoding="utf-8")
    for name, header in (parts or {}).items():
        (folder / "parts" / name).write_text(f"0 {header}\n0 Name: {name}\n")
    return folder


def _set_mtime(path: Path, ns: int) -> None:
    os.utime(path, ns=(ns, ns))


# --------------------------------------------------------------------------
# the LDConfig cache
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="lookup_colour returns the LDConfig cache's own entry dicts; a caller "
    "that edits a match changes every later lookup_colour and bill_of_materials",
)
def test_editing_a_lookup_colour_match_does_not_change_the_next_answer(tmp_path):
    library = _library(tmp_path / "lib", BLUE + RED)

    by_code = bom.lookup_colour("4", library)
    by_name = bom.lookup_colour("blue", library)
    # control: both paths answer from the file
    assert by_code["matches"] == [RED_ENTRY]
    assert by_name["matches"] == [BLUE_ENTRY]

    # A caller annotating its own result for display.
    by_code["matches"][0]["name"] = "Red (mine)"
    by_name["matches"][0]["rgb"] = "#000000"

    assert bom.lookup_colour("4", library)["matches"] == [RED_ENTRY]
    assert bom.lookup_colour("blue", library)["matches"] == [BLUE_ENTRY]
    row = bom.bill_of_materials(text=RED_BRICK, library=library)["rows"][0]
    assert (row["color_name"], row["color_rgb"]) == ("Red", "#B40000")


@pytest.mark.xfail(
    strict=True,
    reason="load_colours returns the lru_cache's own dict; a caller that adds or "
    "removes a code changes which codes every later call reports as known",
)
def test_editing_the_dict_load_colours_returns_does_not_change_the_next_call(
    tmp_path,
):
    library = _library(tmp_path / "lib", RED)
    colours = bom.load_colours(library)
    assert colours == {4: RED_ENTRY}  # control: the file's one colour

    colours[99] = {**RED_ENTRY, "code": 99, "name": "Invented"}
    del colours[4]

    assert bom.load_colours(library) == {4: RED_ENTRY}
    result = bom.bill_of_materials(
        text=RED_BRICK + "1 99 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n", library=library
    )
    assert result["unknown_color_codes"] == [99]
    assert [r["color_name"] for r in result["rows"]] == ["Red", None]


@pytest.mark.xfail(
    strict=True,
    reason="_colours_cached is keyed on LDConfig.ldr's mtime alone; a rewrite "
    "that keeps the mtime (coarse-timestamp filesystem, cp -p, rsync -t) "
    "serves the old colours for the life of the process",
)
def test_an_ldconfig_rewritten_with_its_old_mtime_is_read_again(tmp_path):
    library = _library(tmp_path / "lib", RED)
    config = library / "LDConfig.ldr"
    _set_mtime(config, 1_000_000_000)
    assert bom.load_colours(library) == {4: RED_ENTRY}

    # control: a rewrite that moves the mtime is read again
    config.write_text(BLUE, encoding="utf-8")
    _set_mtime(config, 2_000_000_000)
    assert bom.load_colours(library) == {1: BLUE_ENTRY}

    # The same rewrite under the mtime it already had. The size changes
    # (one colour -> two), which the part-header cache in the same module
    # does key on.
    assert len(BLUE + RED) != len(BLUE)
    config.write_text(BLUE + RED, encoding="utf-8")
    _set_mtime(config, 2_000_000_000)
    assert bom.load_colours(library) == {1: BLUE_ENTRY, 4: RED_ENTRY}


def test_two_libraries_with_the_same_mtime_keep_their_own_colours(tmp_path):
    red = _library(tmp_path / "red", RED)
    blue = _library(tmp_path / "blue", BLUE)
    for lib in (red, blue):
        _set_mtime(lib / "LDConfig.ldr", 5_000_000_000)

    assert bom.load_colours(red) == {4: RED_ENTRY}
    assert bom.load_colours(blue) == {1: BLUE_ENTRY}
    # and in the other order, through the cache
    assert bom.load_colours(red) == {4: RED_ENTRY}
    assert bom._colours_cached.cache_info().currsize == 2


# --------------------------------------------------------------------------
# the part-header cache
# --------------------------------------------------------------------------


def test_switching_the_library_between_searches_answers_from_the_new_one(
    tmp_path, monkeypatch
):
    # Same part name, same header length, same mtime: only the path tells the
    # two cache entries apart.
    a = _library(tmp_path / "a", parts={"3001.dat": "Brick  2 x  4 AAA"})
    b = _library(tmp_path / "b", parts={"3001.dat": "Brick  2 x  4 BBB"})
    for lib in (a, b):
        _set_mtime(lib / "parts" / "3001.dat", 7_000_000_000)

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(a))
    first = server.search_parts("brick")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(b))
    second = server.search_parts("brick")

    assert first["parts"] == [{"part": "3001.dat", "description": "Brick  2 x  4 AAA"}]
    assert second["parts"] == [{"part": "3001.dat", "description": "Brick  2 x  4 BBB"}]
    assert server.search_parts("aaa")["total_matches"] == 0  # b is current


def test_a_part_changed_under_a_warm_cache_is_read_again_and_no_other_is(
    tmp_path, monkeypatch
):
    library = _library(
        tmp_path / "lib",
        parts={"3001.dat": "Brick  2 x  4", "3002.dat": "Brick  2 x  3"},
    )
    parts = library / "parts"
    for name in ("3001.dat", "3002.dat"):
        _set_mtime(parts / name, 3_000_000_000)

    read = []
    real = bom._header_description

    def counting(path):
        read.append(path.name)
        return real(path)

    monkeypatch.setattr(bom, "_header_description", counting)

    assert bom.search_parts("brick", library)["total_matches"] == 2
    assert sorted(read) == ["3001.dat", "3002.dat"]

    # control for the cache itself: nothing changed, nothing is re-read
    read.clear()
    assert bom.search_parts("brick", library)["total_matches"] == 2
    assert read == []

    # Same mtime, different size: read again (and only that one).
    (parts / "3001.dat").write_text("0 Plate  2 x  4 longer\n")
    _set_mtime(parts / "3001.dat", 3_000_000_000)
    # Deleted: gone from the answer, though its entry is still cached.
    (parts / "3002.dat").unlink()
    # Added: found.
    (parts / "3003.dat").write_text("0 Brick  2 x  2\n")

    read.clear()
    result = bom.search_parts("2 x", library)
    assert sorted(read) == ["3001.dat", "3003.dat"]
    assert result["parts"] == [
        {"part": "3001.dat", "description": "Plate  2 x  4 longer"},
        {"part": "3003.dat", "description": "Brick  2 x  2"},
    ]


def test_editing_a_search_result_does_not_change_the_next_search(tmp_path):
    library = _library(tmp_path / "lib", parts={"3001.dat": "Brick  2 x  4"})
    first = bom.search_parts("brick", library)
    assert first["parts"] == [{"part": "3001.dat", "description": "Brick  2 x  4"}]

    first["parts"][0]["description"] = "edited"
    first["parts"].append({"part": "x.dat", "description": "x"})

    assert bom.search_parts("brick", library) == {
        "query": "brick",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }


# --------------------------------------------------------------------------
# bill_of_materials: nothing of one call's model survives into the next
# --------------------------------------------------------------------------


def test_a_sibling_model_changed_between_calls_is_read_again(tmp_path):
    folder = tmp_path / "model"
    folder.mkdir()
    main = folder / "main.ldr"
    main.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n")

    # No sibling yet: the reference is a part.
    first = bom.bill_of_materials(path=main)
    assert [(r["part"], r["quantity"]) for r in first["rows"]] == [("sub.ldr", 1)]

    # The sibling appears: the listing of the folder is not remembered.
    (folder / "sub.ldr").write_text(RED_BRICK.replace("1 4 ", "1 16 ") * 2)
    second = bom.bill_of_materials(path=main)
    assert [(r["part"], r["color_code"], r["quantity"]) for r in second["rows"]] == [
        ("3001.dat", 4, 2)
    ]

    # The sibling changes: its counts are not remembered either.
    (folder / "sub.ldr").write_text(RED_BRICK.replace("1 4 ", "1 16 ") * 3)
    third = bom.bill_of_materials(path=main)
    assert [(r["part"], r["color_code"], r["quantity"]) for r in third["rows"]] == [
        ("3001.dat", 4, 3)
    ]


def test_editing_a_bill_of_materials_does_not_change_the_next_one(tmp_path):
    library = _library(tmp_path / "lib", RED, parts={"3001.dat": "Brick  2 x  4"})
    model = "0 FILE main.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n" + (
        "0 FILE sub.ldr\n" + RED_BRICK.replace("1 4 ", "1 16 ")
    )
    first = bom.bill_of_materials(text=model, library=library)
    expected_row = {
        "part": "3001.dat",
        "description": "Brick  2 x  4",
        "in_library": True,
        "color_code": 4,
        "color_name": "Red",
        "color_rgb": "#B40000",
        "color_known": True,
        "quantity": 1,
    }
    assert first["rows"] == [expected_row]

    first["rows"][0]["quantity"] = 1000
    first["rows"][0]["color_name"] = "edited"
    first["unknown_color_codes"].append(4)

    second = bom.bill_of_materials(text=model, library=library)
    assert second["rows"] == [expected_row]
    assert second["unknown_color_codes"] == []
    assert second["total_parts"] == 1


# --------------------------------------------------------------------------
# the environment: read on every call, never at import
# --------------------------------------------------------------------------


def test_the_library_lookup_follows_the_environment_from_call_to_call(
    tmp_path, monkeypatch
):
    a = _library(tmp_path / "a")
    b = _library(tmp_path / "b")
    home_library = _library(Path(os.environ["HOME"]) / ".ldraw")

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(a))
    assert render.ldraw_library_dir() == a
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(b))
    assert render.ldraw_library_dir() == b
    # an empty value is unset, not the current directory
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "")
    assert render.ldraw_library_dir() == home_library
    monkeypatch.delenv("LDRAW_LIBRARY_PATH")
    assert render.ldraw_library_dir() == home_library

    # a value naming no library is refused on the next call, not skipped
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / "nothing"))
    with pytest.raises(render.LDrawRenderError) as caught:
        render.ldraw_library_dir()
    assert str(caught.value) == (
        f"LDRAW_LIBRARY_PATH is set to {str(tmp_path / 'nothing')!r}, which has no "
        "parts/ folder; run `ldraw-mcp-setup` to install the library there, or "
        "point it at an LDraw library"
    )


def test_the_blender_lookup_and_the_switch_follow_the_environment(
    tmp_path, monkeypatch
):
    def program(path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    on_path = program(tmp_path / "bin" / "blender")
    override = program(tmp_path / "other" / "blender")
    monkeypatch.setenv("PATH", str(on_path.parent))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(_library(tmp_path / "lib")))

    assert render.find_blender() == str(on_path)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(override))
    assert render.find_blender() == str(override)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(tmp_path / "gone"))
    with pytest.raises(render.LDrawRenderError):
        render.find_blender()
    monkeypatch.delenv("LDRAW_MCP_BLENDER")
    assert render.find_blender() == str(on_path)

    assert render.is_available() is True
    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    assert render.is_available() is False
    monkeypatch.setenv("LDRAW_MCP_DISABLE", "0")
    assert render.is_available() is True


def test_check_renderer_reports_the_environment_as_it_is_now(tmp_path, monkeypatch):
    blender = tmp_path / "blender"
    blender.write_text("")
    library = _library(tmp_path / "lib")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / "nothing"))

    refused = server.check_renderer().splitlines()
    assert refused[0] == f"blender: {blender}"
    assert refused[1].startswith("ldraw library: REFUSED: LDRAW_LIBRARY_PATH is set")
    assert refused[2] == "available: False"

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    assert server.check_renderer().splitlines() == [
        f"blender: {blender}",
        f"ldraw library: {library}",
        "available: True",
    ]


def test_setup_reads_the_library_variable_at_each_run_not_at_import(
    tmp_path, monkeypatch
):
    seen = []

    def library(ldraw_dir, force=False):
        seen.append(ldraw_dir)
        return True

    monkeypatch.setattr(setup_cli, "install_ldraw_library", library)
    for value in ("first", "second"):
        monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / value))
        monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--skip-addon"])
        setup_cli.main()
    monkeypatch.delenv("LDRAW_LIBRARY_PATH")
    setup_cli.main()

    home = Path(os.environ["HOME"])
    assert seen == [tmp_path / "first", tmp_path / "second", home / ".ldraw"]


@pytest.mark.xfail(
    strict=True,
    reason="LDRAW_LIBRARY_PATH='~/ldraw': ldraw-mcp-setup expands the ~ and "
    "installs into $HOME/ldraw, the server does not and refuses that library",
)
def test_a_library_path_with_a_tilde_names_the_same_folder_for_setup_and_server(
    tmp_path, monkeypatch
):
    home = Path(os.environ["HOME"])
    # An MCP client's `env` block is JSON, not a shell: the ~ arrives as typed.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/ldraw")

    installed = []

    def library(ldraw_dir, force=False):
        installed.append(ldraw_dir)
        _library(ldraw_dir)  # what a successful install leaves
        return True

    monkeypatch.setattr(setup_cli, "install_ldraw_library", library)
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--skip-addon"])
    setup_cli.main()
    # control: setup put the library under HOME
    assert installed == [home / "ldraw"]
    assert (home / "ldraw" / "parts").is_dir()

    # control: the same folder, spelled out, is accepted by the server
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(home / "ldraw"))
    assert render.ldraw_library_dir() == home / "ldraw"

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/ldraw")
    assert render.ldraw_library_dir() == home / "ldraw"


# --------------------------------------------------------------------------
# rendering: default arguments and temp folders
# --------------------------------------------------------------------------


class _FakeBlender:
    """`subprocess.run` standing in for Blender: writes one view per azimuth
    where blender_script.py writes them and reports nothing missing."""

    def __init__(self):
        self.commands = []

    def run(self, cmd, **kwargs):
        self.commands.append(cmd)
        prefix = cmd[cmd.index("--out") + 1]
        (azimuths,) = [a for a in cmd if a.startswith("--azimuths=")]
        for i in range(len(azimuths.split(","))):
            Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
        report = render.REPORT_PREFIX + '{"missing": [], "refused": []}\n'
        return subprocess.CompletedProcess(cmd, 0, report, "")


@pytest.fixture
def blender(tmp_path, monkeypatch):
    fake = _FakeBlender()
    program = tmp_path / "blender"
    program.write_text("")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(program))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(_library(tmp_path / "lib")))
    monkeypatch.setattr(render.subprocess, "run", fake.run)
    return fake


def test_a_caller_list_of_azimuths_does_not_become_the_next_default(tmp_path, blender):
    model = tmp_path / "m.ldr"
    model.write_text(RED_BRICK)
    mine = [10.0, 20.0, 30.0]

    render.render_ldraw_report(str(model), str(tmp_path / "a.png"), azimuths=mine)
    mine.append(40.0)  # the caller reuses its list
    render.render_ldraw_report(str(model), str(tmp_path / "b.png"))

    azimuth_args = [
        next(a for a in cmd if a.startswith("--azimuths=")) for cmd in blender.commands
    ]
    assert azimuth_args == ["--azimuths=10.0,20.0,30.0", "--azimuths=-60.0,120.0"]
    assert render.DEFAULT_AZIMUTHS == (-60.0, 120.0)
    assert render.render_ldraw_report.__defaults__ == (
        (-60.0, 120.0),
        32,
        800,
        600,
    )


def test_render_tools_leave_no_temp_folder_behind_between_calls(
    tmp_path, blender, monkeypatch
):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # tempfile's module-level default directory, pointed at one we can list
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    model = tmp_path / "m.ldr"
    model.write_text(RED_BRICK)

    for call in (
        lambda: server.render_ldraw_text(RED_BRICK, "-60,120", 64, 1),
        lambda: server.render_ldraw_file(str(model), "0", 64, 1),
    ):
        content = call()
        assert len(content) == 1 and content[0].data[:8] == b"\x89PNG\r\n\x1a\n"
        assert sorted(os.listdir(scratch)) == []

    # control: the temp folders really were made under `scratch`
    outs = [cmd[cmd.index("--out") + 1] for cmd in blender.commands]
    assert len(outs) == 2
    assert all(Path(o).parent.parent == scratch for o in outs)
