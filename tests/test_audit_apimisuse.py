"""API-misuse audit: calls in the wrong order, twice, with the wrong types or
after a failure, and whether the caller is told clearly or gets a silent wrong
answer.

Every test here holds a positive control (the legitimate call, same test) next
to the misuse. A bug this audit found is kept as a strict xfail whose `raises=`
names the exception the bug produces, so the test fails for the stated reason
and an XPASS flags the fix.

Nothing leaves the process: `urllib.request.urlopen` is replaced by a stub that
serves from memory. No real Blender is started or installed into: every
library, addons folder and "blender" is under `tmp_path`. The one subprocess
started is a two-line shell stub standing in for Blender, so the timeout tests
drive the real `subprocess.run` boundary.
"""

import io
import json
import os
import sys
import zipfile
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest

from ldraw_mcp import bom, render, setup_cli

FIXTURE_LIBRARY = Path(__file__).parent / "data" / "ldraw"

RED_LINE = "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"
BLUE_LINE = "0 !COLOUR Blue CODE 1 VALUE #0055BF EDGE #333333\n"
RED = {
    "code": 4,
    "name": "Red",
    "rgb": "#C91A09",
    "edge": "#333333",
    "alpha": None,
    "finish": None,
}
BLUE = {
    "code": 1,
    "name": "Blue",
    "rgb": "#0055BF",
    "edge": "#333333",
    "alpha": None,
    "finish": None,
}
RED_BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


def _library(root: Path, ldconfig: str) -> Path:
    """A library under `root`: LDConfig.ldr and one part. Each test gets its own
    path, so `load_colours`' process-wide cache never shares an entry between
    tests (the aliasing test below edits one)."""
    (root / "parts").mkdir(parents=True)
    (root / "parts" / "3001.dat").write_text("0 Brick  2 x  4\n", encoding="utf-8")
    (root / "LDConfig.ldr").write_text(ldconfig, encoding="utf-8")
    return root


def _zip(members) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


RELEASE = {
    "assets": [
        {
            "name": "importldraw1.2.1.zip",
            "browser_download_url": "https://github.com/x/importldraw1.2.1.zip",
        }
    ]
}


class _Net:
    """`urllib.request.urlopen` for setup_cli: records each URL and serves the
    next archive queued (the last one again once the queue is down to it);
    the release API answers with RELEASE."""

    def __init__(self, monkeypatch, *archives):
        self.urls, self.archives = [], list(archives)
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self)

    def __call__(self, req, *args, **kwargs):
        url = getattr(req, "full_url", req)
        self.urls.append(url)
        if url == setup_cli.IMPORTLDRAW_LATEST_API:
            return io.BytesIO(json.dumps(RELEASE).encode())
        archive = self.archives.pop(0) if len(self.archives) > 1 else self.archives[0]
        return io.BytesIO(archive)


LIBRARY_ZIP = _zip(
    [
        ("ldraw/LDConfig.ldr", RED_LINE),
        ("ldraw/parts/3001.dat", "0 Brick  2 x  4\n"),
        ("ldraw/parts/3002.dat", "0 Brick  2 x  3\n"),
    ]
)
ADDON_ZIP = _zip(
    [
        ("ImportLDraw/__init__.py", "bl_info = {}\n"),
        ("ImportLDraw/importldraw.py", "# operator\n"),
        ("ImportLDraw/loadldraw/loadldraw.py", "# loader\n"),
    ]
)
ADDON_FILES = ["__init__.py", "importldraw.py", "loadldraw/loadldraw.py"]
# A member the filesystem refuses (ENAMETOOLONG) after others were written:
# what a full disk or an interrupted extraction leaves, reproduced with a
# real filesystem error rather than a patched `open`.
TOO_LONG = "x" * 300 + ".dat"


def _files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()
    )


def _run_setup(monkeypatch, *argv) -> int | str | None:
    """`ldraw-mcp-setup argv`; its exit code (None when it returned normally)."""
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", *argv])
    try:
        setup_cli.main()
    except SystemExit as exc:
        return exc.code
    return None


# ---------------------------------------------------------------- bom: called twice


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="lookup_colour returns load_colours' lru_cache entries themselves; "
    "a caller editing a returned match rewrites every later lookup and BOM",
)
def test_editing_a_returned_colour_does_not_change_the_next_answer(tmp_path):
    library = _library(tmp_path / "lib", RED_LINE + BLUE_LINE)

    # Positive control: the first answers are the library's entries, whole.
    by_code = bom.lookup_colour("4", library)
    by_name = bom.lookup_colour("blue", library)
    assert by_code == {"query": "4", "by": "code", "matches": [RED]}
    assert by_name == {"query": "blue", "by": "name", "matches": [BLUE]}

    # The caller post-processes its own result in place.
    by_code["matches"][0]["name"] = "Edited"
    by_name["matches"][0]["rgb"] = "#000000"

    # A later, independent call must still answer from the library.
    assert bom.lookup_colour("4", library)["matches"] == [RED]
    assert bom.lookup_colour("1", library)["matches"] == [BLUE]
    row = bom.bill_of_materials(text=RED_BRICK, library=library)["rows"][0]
    assert (row["color_name"], row["color_rgb"]) == ("Red", "#C91A09")


def test_bom_and_search_results_are_the_callers_own_to_edit(tmp_path):
    """The counterpart that works: bill_of_materials and search_parts build
    fresh rows each call, so editing one answer leaves the next intact."""
    library = _library(tmp_path / "lib", RED_LINE)
    first = bom.bill_of_materials(text=RED_BRICK, library=library)
    expected_row = {
        "part": "3001.dat",
        "description": "Brick  2 x  4",
        "in_library": True,
        "color_code": 4,
        "color_name": "Red",
        "color_rgb": "#C91A09",
        "color_known": True,
        "quantity": 1,
    }
    assert first["rows"] == [expected_row]
    first["rows"][0]["color_name"] = "Edited"
    first["rows"].clear()
    assert bom.bill_of_materials(text=RED_BRICK, library=library)["rows"] == [
        expected_row
    ]

    hits = bom.search_parts("brick", library)
    assert hits["parts"] == [{"part": "3001.dat", "description": "Brick  2 x  4"}]
    hits["parts"][0]["description"] = "Edited"
    assert bom.search_parts("brick", library)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4"}
    ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="load_colours caches on (path, mtime) alone; an LDConfig.ldr "
    "rewritten without an mtime change is served stale for the process's life",
)
def test_an_ldconfig_rewritten_within_one_timestamp_tick_is_read_again(tmp_path):
    library = _library(tmp_path / "lib", RED_LINE)
    config = library / "LDConfig.ldr"
    tick = (7_000_000_000, 7_000_000_000)
    os.utime(config, ns=tick)
    assert bom.load_colours(library) == {4: RED}

    # Positive control: the part index, asked the same thing about a part
    # rewritten in the same tick, keys on (mtime, size) and sees it.
    part = library / "parts" / "3001.dat"
    os.utime(part, ns=tick)
    assert bom.search_parts("3001", library)["parts"][0]["description"] == (
        "Brick  2 x  4"
    )
    part.write_text("0 Brick  2 x  4 (renamed)\n", encoding="utf-8")
    os.utime(part, ns=tick)
    assert bom.search_parts("3001", library)["parts"][0]["description"] == (
        "Brick  2 x  4 (renamed)"
    )

    # Same name, new and longer content, same mtime: a second write inside one
    # timestamp tick of a coarse-clock filesystem, or a copy that keeps mtimes.
    config.write_text(BLUE_LINE + RED_LINE, encoding="utf-8")
    os.utime(config, ns=tick)
    assert bom.load_colours(library) == {1: BLUE, 4: RED}


# ---------------------------------------------------------------- bom: wrong type


@pytest.mark.xfail(
    strict=True,
    raises=pytest.fail.Exception,
    reason="parse_ldconfig(bytes) compares bytes tokens to str, matches no "
    "line, and returns {} instead of refusing the type",
)
def test_ldconfig_bytes_are_refused_not_read_as_a_library_with_no_colours():
    text = RED_LINE + BLUE_LINE
    # Positive control: the text parses to both colours.
    assert bom.parse_ldconfig(text) == {4: RED, 1: BLUE}
    # `config.read_bytes()` handed over by mistake: the same lines, as bytes.
    with pytest.raises((TypeError, ValueError), match="bytes"):
        bom.parse_ldconfig(text.encode("utf-8"))


# ---------------------------------------------------------------- render: wrong type


@pytest.fixture
def spied_blender(monkeypatch, tmp_path):
    """An available renderer whose subprocess is a spy: it records the command
    and times out, so no Blender ever runs."""
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", sys.executable)
    commands = []

    def spy(cmd, **kwargs):
        commands.append(cmd)
        raise render.subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(render.subprocess, "run", spy)
    model = tmp_path / "model.ldr"
    model.write_text(RED_BRICK, encoding="utf-8")
    return commands, str(model), str(tmp_path / "out.png")


def _blender_reads(script, monkeypatch, cmd):
    """The azimuths blender_script.py's main() would render, read from `cmd`
    by its own parse_args and the `float()` main() applies to each; a token
    float() rejects comes back as the token itself."""
    monkeypatch.setattr(sys, "argv", cmd)
    tokens = script.parse_args().azimuths.split(",")
    read = []
    for token in tokens:
        try:
            read.append(float(token))
        except ValueError:
            read.append(token)
    return read


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="check_render_request accepts a Fraction azimuth (numbers.Real), "
    "render formats it as '1/3', and Blender's float() rejects it after import",
)
def test_a_fraction_azimuth_reaches_blender_as_a_number_it_can_read(
    spied_blender, monkeypatch
):
    commands, model, out = spied_blender
    script = blender_fake.load(monkeypatch)

    # Positive control: float azimuths reach Blender and read back unchanged.
    with pytest.raises(
        render.LDrawRenderError, match=r"^blender render timed out after 600s$"
    ):
        render.render_ldraw_report(model, out, azimuths=[0.5, 120.0])
    assert _blender_reads(script, monkeypatch, commands[-1]) == [0.5, 120.0]

    try:
        render.render_ldraw_report(model, out, azimuths=[Fraction(1, 3), 120])
    except ValueError as exc:
        # Refusing it by name before Blender would be a fix too.
        assert "azimuth" in str(exc)
        assert len(commands) == 1
        return
    except render.LDrawRenderError:
        pass  # the spy's timeout: the request reached Blender
    assert _blender_reads(script, monkeypatch, commands[-1]) == [1 / 3, 120.0]


def test_an_azimuth_that_is_not_a_real_number_is_refused_by_name(spied_blender):
    """Decimal and complex are numbers but not numbers.Real: refused before
    Blender, by name, while a float beside them would have passed."""
    commands, model, out = spied_blender
    for azimuth in (Decimal("1.5"), 1 + 0j):
        with pytest.raises(ValueError) as info:
            render.render_ldraw_report(model, out, azimuths=[azimuth])
        assert str(info.value) == f"azimuth {azimuth!r} is not a number of degrees"
    assert commands == []
    # Positive control: the same call with a float reaches Blender.
    with pytest.raises(
        render.LDrawRenderError, match=r"^blender render timed out after 600s$"
    ):
        render.render_ldraw_report(model, out, azimuths=[1.5])
    assert len(commands) == 1


@pytest.fixture
def stub_blender(monkeypatch, tmp_path):
    """A real executable in Blender's place: it records that it ran and exits
    0 without rendering, so a call that reaches it fails as "missing views"."""
    mark = tmp_path / "ran"
    stub = tmp_path / "blender"
    stub.write_text('#!/bin/sh\necho ran >> "$LDRAW_AUDIT_MARK"\n', encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(stub))
    monkeypatch.setenv("LDRAW_AUDIT_MARK", str(mark))
    model = tmp_path / "model.ldr"
    model.write_text(RED_BRICK, encoding="utf-8")
    return mark, str(model), str(tmp_path / "out.png")


@pytest.mark.parametrize(
    "timeout",
    [
        pytest.param(
            "600",
            marks=pytest.mark.xfail(
                strict=True,
                raises=TypeError,
                reason="timeout is never checked: a str starts Blender, then "
                "subprocess leaks a raw TypeError and kills it",
            ),
        ),
        pytest.param(
            0,
            marks=pytest.mark.xfail(
                strict=True,
                raises=render.LDrawRenderError,
                reason="timeout is never checked: 0 starts and kills Blender "
                "and reports 'blender render timed out after 0s'",
            ),
        ),
        pytest.param(
            -1,
            marks=pytest.mark.xfail(
                strict=True,
                raises=render.LDrawRenderError,
                reason="timeout is never checked: -1 starts and kills Blender "
                "and reports 'blender render timed out after -1s'",
            ),
        ),
    ],
)
def test_a_timeout_that_cannot_bound_a_render_is_refused_before_blender(
    stub_blender, timeout
):
    mark, model, out = stub_blender
    # Positive control: a usable timeout reaches the real executable, which
    # ran and rendered nothing.
    with pytest.raises(render.LDrawRenderError) as info:
        render.render_ldraw_report(model, out, timeout=60)
    assert str(info.value).startswith(
        "blender render failed (exit 0, missing 2 view(s)):"
    )
    assert mark.read_text() == "ran\n"
    mark.unlink()

    with pytest.raises(ValueError, match="timeout"):
        render.render_ldraw_report(model, out, timeout=timeout)
    assert not mark.exists(), "refused, so Blender must never have started"


# ---------------------------------------------------------------- setup: wrong type


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param(
            "one-folder generator",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="install_importldraw_addon's `already` scan consumes an "
                "iterator, so the install loop runs zero times and returns True",
            ),
        ),
        pytest.param(
            "empty iterator",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="an empty iterator is truthy: the 'no addons directory' "
                "refusal is skipped, the addon downloaded, nothing installed, True",
            ),
        ),
    ],
)
def test_addon_folders_given_as_an_iterator_are_installed_into_or_refused(
    monkeypatch, tmp_path, capsys, kind
):
    net = _Net(monkeypatch, ADDON_ZIP)

    # Positive control: the documented list form, both ways.
    listed = tmp_path / "listed"
    assert setup_cli.install_importldraw_addon([listed]) is True
    assert _files(listed / "io_scene_importldraw") == ADDON_FILES
    assert setup_cli.install_importldraw_addon([]) is False
    assert len(net.urls) == 2  # the [] call went nowhere
    capsys.readouterr()

    addons = tmp_path / "addons"
    folders = (d for d in [addons]) if kind == "one-folder generator" else iter(())
    try:
        ok = setup_cli.install_importldraw_addon(folders)
    except (TypeError, ValueError):
        ok = None  # refusing the type is a fix too, if it is before the network
        assert len(net.urls) == 2
    printed = capsys.readouterr().out
    installed = _files(addons / "io_scene_importldraw") if addons.exists() else []
    if kind == "one-folder generator":
        # Either it installed into the folder it was given, or it said no.
        assert (ok, installed) in [(True, ADDON_FILES), (False, []), (None, [])]
    else:
        # Nothing to install into is the [] case: no download, no success.
        assert ok in (False, None)
        assert len(net.urls) == 2
    if not installed:
        assert "[addon] installed." not in printed


# ---------------------------------------------------------------- setup, then serve


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ldraw-mcp-setup expands ~ in LDRAW_LIBRARY_PATH and installs there; "
    "render.ldraw_library_dir does not, refuses it, and says to run setup",
)
def test_a_library_path_with_a_tilde_names_the_same_folder_to_setup_and_server(
    monkeypatch, tmp_path, capsys
):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    _Net(monkeypatch, LIBRARY_ZIP)
    # What an MCP client config's env block passes: no shell expanded it.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/ldraw")

    assert _run_setup(monkeypatch, "--skip-addon") is None
    printed = capsys.readouterr().out
    assert f"[ldraw] installed at {home / 'ldraw'}\n" in printed
    assert _files(home / "ldraw") == [
        "LDConfig.ldr",
        "parts/3001.dat",
        "parts/3002.dat",
    ]

    # Positive control: the same folder named absolutely is found by the server.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(home / "ldraw"))
    assert render.ldraw_library_dir() == home / "ldraw"

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/ldraw")
    try:
        found = render.ldraw_library_dir()
    except render.LDrawRenderError as exc:
        found = f"REFUSED: {exc}"
    assert found == home / "ldraw"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ldraw-mcp-setup --ldraw-dir '' is Path('') = '.', so the library is "
    "extracted into the working directory and setup reports complete",
)
def test_an_empty_library_folder_argument_does_not_extract_into_the_cwd(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    _Net(monkeypatch, LIBRARY_ZIP)

    # Positive control: a named folder gets the library; the cwd stays empty.
    assert (
        _run_setup(monkeypatch, "--skip-addon", "--ldraw-dir", str(tmp_path / "lib"))
        is None
    )
    assert _files(tmp_path / "lib") == [
        "LDConfig.ldr",
        "parts/3001.dat",
        "parts/3002.dat",
    ]
    assert os.listdir(work) == []

    # `--ldraw-dir "$LDRAW_DIR"` with the variable unset.
    _run_setup(monkeypatch, "--skip-addon", "--ldraw-dir", "")
    capsys.readouterr()
    assert sorted(os.listdir(work)) == []


# ---------------------------------------------------------------- setup: run twice


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="install_ldraw_library treats any parts/ folder as installed, so a "
    "re-run after a failed extraction skips and returns True on a partial library",
)
def test_a_rerun_after_a_failed_library_extraction_does_not_report_success(
    monkeypatch, tmp_path, capsys
):
    # Positive control: a clean install, and a re-run of it that skips offline.
    net = _Net(monkeypatch, LIBRARY_ZIP)
    clean = tmp_path / "clean"
    assert setup_cli.install_ldraw_library(clean) is True
    assert setup_cli.install_ldraw_library(clean) is True
    assert len(net.urls) == 1
    assert _files(clean) == ["LDConfig.ldr", "parts/3001.dat", "parts/3002.dat"]

    broken = _zip(
        [
            ("ldraw/LDConfig.ldr", RED_LINE),
            ("ldraw/parts/3001.dat", "0 Brick  2 x  4\n"),
            ("ldraw/parts/" + TOO_LONG, "0 refused by the filesystem\n"),
            ("ldraw/parts/3002.dat", "0 Brick  2 x  3\n"),
        ]
    )
    _Net(monkeypatch, broken, LIBRARY_ZIP)
    target = tmp_path / "ldraw"
    capsys.readouterr()
    assert setup_cli.install_ldraw_library(target) is False
    assert (
        "[ldraw] refusing the downloaded archive: [Errno 36]" in capsys.readouterr().out
    )
    assert _files(target) == ["LDConfig.ldr", "parts/3001.dat"]

    # The user runs setup again, as the failure invites.
    ok = setup_cli.install_ldraw_library(target)
    if ok:
        assert _files(target) == ["LDConfig.ldr", "parts/3001.dat", "parts/3002.dat"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="install_importldraw_addon treats any io_scene_importldraw/ folder as "
    "installed, so a re-run after a failed extraction skips and returns True",
)
def test_a_rerun_after_a_failed_addon_extraction_does_not_report_success(
    monkeypatch, tmp_path, capsys
):
    broken = _zip(
        [
            ("ImportLDraw/__init__.py", "bl_info = {}\n"),
            ("ImportLDraw/" + TOO_LONG, "# refused by the filesystem\n"),
            ("ImportLDraw/importldraw.py", "# operator\n"),
            ("ImportLDraw/loadldraw/loadldraw.py", "# loader\n"),
        ]
    )
    _Net(monkeypatch, broken, ADDON_ZIP)
    addons = tmp_path / "addons"
    dest = addons / "io_scene_importldraw"
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert (
        "[addon] refusing the downloaded archive: [Errno 36]" in capsys.readouterr().out
    )
    assert _files(dest) == ["__init__.py"]

    # Positive control: --force over the partial install completes it.
    _Net(monkeypatch, ADDON_ZIP)
    forced = tmp_path / "forced"
    (forced / "io_scene_importldraw").mkdir(parents=True)
    assert setup_cli.install_importldraw_addon([forced], force=True) is True
    assert _files(forced / "io_scene_importldraw") == ADDON_FILES

    # A plain re-run on the partial install.
    ok = setup_cli.install_importldraw_addon([addons])
    if ok:
        assert _files(dest) == ADDON_FILES
