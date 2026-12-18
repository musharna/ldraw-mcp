"""State-machine audit: every lifecycle this package drives, through each
transition, including the illegal ones and the same event twice.

The lifecycles:

- `ldraw-mcp-setup`: library and addon each go absent -> installed, or
  absent -> failed, and are re-run (retried) from whatever state the last run
  left on disk. A new Blender version appearing between runs is a transition
  too.
- `render_ldraw_report`: a request goes refused (disabled, bad arguments,
  unavailable, bad model) or started; a started render ends timed out,
  unexecutable, refused by the reference rule, failed, blank or done, and
  every one of those ends must leave no temporary directory behind.
- `check_renderer`: the status it reports for each state of the two lookups
  and the disable switch.
- `blender_script.watch_file_lookups`: the importer asking for the same file
  over and over.

Every network call goes to a spy that serves bytes from memory; every install
target is under `tmp_path`; no Blender is started (the one subprocess is a
spy). Tests marked xfail(strict=True) reproduce a bug found by this audit; the
positive control in each runs first and passes. The assertion naming the bug
is the only plain `assert` in each and the mark says `raises=AssertionError`;
every control goes through `xfail_controls`, so a broken one fails the run
instead of passing for the bug.
"""

import asyncio
import io
import json
import subprocess
import sys
import tempfile
import types
import zipfile
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client
from PIL import Image
from xfail_controls import control, require

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

TESTS = Path(__file__).resolve().parent
VIEW = TESTS / "data" / "good_render.png"
FIXTURE_LIBRARY = TESTS / "data" / "ldraw"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
LIBRARY_URL = "https://library.ldraw.org/library/updates/complete.zip"
ASSET_URL = "https://example.invalid/ImportLDraw.zip"


# ---------------------------------------------------------------- helpers


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


# An archive whose third member cannot be written: its parent `x` is the
# file the second member just wrote. The filesystem refuses it with an
# OSError part-way through, as it would on a full disk.
LIBRARY_ZIP = _zip(
    {"ldraw/LDConfig.ldr": b"0 cfg\n", "ldraw/parts/3001.dat": b"0 Brick\n"}
)
LIBRARY_ZIP_BREAKS = _zip(
    {
        "ldraw/parts/3001.dat": b"0 Brick\n",
        "ldraw/parts/x": b"file\n",
        "ldraw/parts/x/y.dat": b"0 unreachable\n",
    }
)
ADDON_ZIP = _zip(
    {
        "ImportLDraw/__init__.py": b"# addon\n",
        "ImportLDraw/loadldraw/loadldraw.py": b"# loader\n",
    }
)
ADDON_ZIP_BREAKS = _zip(
    {
        "ImportLDraw/__init__.py": b"# addon\n",
        "ImportLDraw/x": b"file\n",
        "ImportLDraw/x/y.py": b"# unreachable\n",
    }
)
RELEASE = json.dumps(
    {"assets": [{"name": "ImportLDraw.zip", "browser_download_url": ASSET_URL}]}
).encode()


class Network:
    """`urllib.request.urlopen`, answered from memory. Records each URL."""

    def __init__(self, monkeypatch, *, library=LIBRARY_ZIP, addon=ADDON_ZIP):
        self.urls = []
        self.library, self.addon = library, addon
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, req, timeout=None):
        url = getattr(req, "full_url", req)
        self.urls.append(url)
        body = {
            LIBRARY_URL: self.library,
            setup_cli.IMPORTLDRAW_LATEST_API: RELEASE,
            ASSET_URL: self.addon,
        }[url]
        if isinstance(body, Exception):
            raise body
        return io.BytesIO(body)


@pytest.fixture
def home(monkeypatch, tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    return h


def _setup(monkeypatch, *argv):
    """Run `ldraw-mcp-setup` with `argv`; its exit status."""
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", *argv])
    try:
        setup_cli.main()
    except SystemExit as exc:
        return exc.code
    return 0


def _addons(home, version):
    return home / ".config" / "blender" / version / "scripts" / "addons"


# ---------------------------------------------------------------- setup: library


def test_a_failed_download_leaves_nothing_a_retry_mistakes_for_an_install(
    monkeypatch, home, capsys
):
    lib = home / ".ldraw"
    net = Network(monkeypatch, library=OSError("network down"))
    assert _setup(monkeypatch, "--skip-addon") == 1
    assert net.urls == [LIBRARY_URL]
    assert not (lib / "parts").exists()
    out = capsys.readouterr().out
    assert "[ldraw] download FAILED: network down\n" in out
    assert out.endswith(
        "Setup finished with warnings — see messages above for manual steps.\n"
    )

    # Retried with the network back: downloads again and installs.
    net.library = LIBRARY_ZIP
    assert _setup(monkeypatch, "--skip-addon") == 0
    assert net.urls == [LIBRARY_URL, LIBRARY_URL]
    assert (lib / "parts" / "3001.dat").read_bytes() == b"0 Brick\n"
    assert capsys.readouterr().out.endswith(
        "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
        'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"\n'
    )

    # Third run, installed: skipped without a network call, still success.
    assert _setup(monkeypatch, "--skip-addon") == 0
    assert net.urls == [LIBRARY_URL, LIBRARY_URL]
    assert capsys.readouterr().out.startswith(
        f"[ldraw] library already present at {lib} — skipping\n"
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli.install_ldraw_library: an extraction that fails after "
    "parts/ exists leaves a half library that the next run skips as present "
    "and reports 'Setup complete'",
)
def test_a_library_extraction_that_failed_part_way_is_not_present_on_retry(
    monkeypatch, home, capsys
):
    lib = home / ".ldraw"
    net = Network(monkeypatch, library=LIBRARY_ZIP_BREAKS)
    # Positive control: the first run sees the failure and says so.
    with control("the first run sees the failure and says so"):
        require(_setup(monkeypatch, "--skip-addon") == 1, "the first run exits 1")
        require(net.urls == [LIBRARY_URL], f"one download: {net.urls}")
        out = capsys.readouterr().out
        require(
            f"[ldraw] refusing the downloaded archive: [Errno 17] File exists: '{lib / 'parts' / 'x'}'\n"
            in out,
            f"the refusal is logged: {out!r}",
        )
        require(
            (lib / "parts" / "3001.dat").exists(), "the failure left a half library"
        )
        require(
            not (lib / "parts" / "x" / "y.dat").exists(), "the break is where planned"
        )

    # The retry, against the same broken archive, must not end in success:
    # nothing has made the library whole since the run that failed.
    with control("the retry runs to an exit code"):
        code = _setup(monkeypatch, "--skip-addon")
    out = capsys.readouterr().out
    assert code == 1, out


# ---------------------------------------------------------------- setup: addon


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli.install_importldraw_addon: the addon in ANY detected "
    "Blender skips the install for ALL of them, so a newly added Blender "
    "version never gets it and setup reports success",
)
def test_a_blender_version_added_after_the_install_gets_the_addon(
    monkeypatch, home, capsys
):
    v41 = _addons(home, "4.1")
    v41.parent.mkdir(parents=True)  # Blender 4.1 has been launched once
    net = Network(monkeypatch)

    # Positive control: the first run installs into the one version there is.
    with control("the first run installs into the one version there is"):
        require(_setup(monkeypatch, "--skip-library") == 0, "the first run exits 0")
        require(
            net.urls == [setup_cli.IMPORTLDRAW_LATEST_API, ASSET_URL],
            f"one release query, one download: {net.urls}",
        )
        require(
            (v41 / "io_scene_importldraw" / "__init__.py").read_bytes() == b"# addon\n",
            "the addon is in 4.1",
        )
    capsys.readouterr()

    # Blender 4.2 is installed and launched; setup is run again.
    v42 = _addons(home, "4.2")
    v42.parent.mkdir(parents=True)
    with control("setup runs again with both versions detected"):
        require(
            setup_cli.detect_blender_addon_dirs() == [v41, v42], "both are detected"
        )
        code = _setup(monkeypatch, "--skip-library")
    out = capsys.readouterr().out
    require(code == 0, f"the second run exits 0, not {code}: {out}")
    assert (v42 / "io_scene_importldraw" / "__init__.py").exists(), out


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli.install_importldraw_addon: an extraction that fails "
    "part-way leaves io_scene_importldraw/ behind, and the next run skips it "
    "as installed and reports 'Setup complete'",
)
def test_an_addon_extraction_that_failed_part_way_is_not_installed_on_retry(
    monkeypatch, home, capsys
):
    v41 = _addons(home, "4.1")
    v41.parent.mkdir(parents=True)
    dest = v41 / "io_scene_importldraw"
    net = Network(monkeypatch, addon=ADDON_ZIP_BREAKS)

    # Positive control: the first run sees the failure and says so.
    with control("the first run sees the failure and says so"):
        require(_setup(monkeypatch, "--skip-library") == 1, "the first run exits 1")
        out = capsys.readouterr().out
        require(
            f"[addon] refusing the downloaded archive: [Errno 17] File exists: '{dest / 'x'}'\n"
            in out,
            f"the refusal is logged: {out!r}",
        )
        require(
            net.urls == [setup_cli.IMPORTLDRAW_LATEST_API, ASSET_URL],
            f"one release query, one download: {net.urls}",
        )
        require(dest.is_dir(), "the failure left a half addon")

    # Same broken release, run again: nothing has completed the addon.
    with control("the retry runs to an exit code"):
        code = _setup(monkeypatch, "--skip-library")
    out = capsys.readouterr().out
    assert code == 1, out


def test_setup_moves_check_renderer_from_not_found_to_the_installed_library(
    monkeypatch, home
):
    """The status `check_renderer` reports follows setup's transitions:
    not found -> (failed install) still not found -> (install) found."""
    if Path("/usr/share/ldraw/parts").is_dir():
        pytest.skip("a system library at /usr/share/ldraw would answer the lookup")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", sys.executable)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    lib = home / ".ldraw"
    not_found = (
        f"blender: {sys.executable}\n"
        "ldraw library: NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)\n"
        "available: False"
    )
    assert server.check_renderer() == not_found

    net = Network(monkeypatch, library=b"not a zip")
    assert _setup(monkeypatch, "--skip-addon") == 1
    assert lib.is_dir() and not (lib / "parts").exists()
    assert server.check_renderer() == not_found

    net.library = LIBRARY_ZIP
    assert _setup(monkeypatch, "--skip-addon") == 0
    assert server.check_renderer() == (
        f"blender: {sys.executable}\nldraw library: {lib}\navailable: True"
    )


# ---------------------------------------------------------------- render lifecycle


class Blender:
    """`subprocess.run` standing in for Blender: writes `views` at the paths
    blender_script.py writes (None leaves one unwritten), then returns
    `returncode`/`stdout`/`stderr`, or raises `raises`.

    With `script` set (blender_script imported against fake `bpy`), it first
    reads the azimuths the way blender_script.main does: its own
    `parse_args`, then `float()` of each (blender_script.py:243-244). Where
    that raises, it ends as that script does: the report was already printed
    after the import, the traceback goes to stderr, and no view is written."""

    def __init__(self):
        self.views, self.returncode = [VIEW, VIEW], 0
        self.stdout, self.stderr, self.raises = _report(), "", None
        self.calls = []
        self.script = None

    def azimuths_as_blender_reads(self, cmd):
        saved = sys.argv
        sys.argv = list(cmd)
        try:
            args = self.script.parse_args()
        finally:
            sys.argv = saved
        return [float(a) for a in args.azimuths.split(",")]

    def run(self, cmd, **kwargs):
        prefix = cmd[cmd.index("--out") + 1]
        self.calls.append((cmd, prefix, Path(prefix).parent.is_dir()))
        if self.raises is not None:
            raise self.raises
        if self.script is not None:
            try:
                self.azimuths_as_blender_reads(cmd)
            except ValueError as exc:
                return subprocess.CompletedProcess(
                    cmd, 1, _report(), f"Traceback ...\nValueError: {exc}\n"
                )
        for i, source in enumerate(self.views):
            if source is not None:
                Path(f"{prefix}_{i}.png").write_bytes(Path(source).read_bytes())
        return subprocess.CompletedProcess(
            cmd, self.returncode, self.stdout, self.stderr
        )


def _report(missing=(), refused=()):
    return (
        ldraw_render.REPORT_PREFIX
        + json.dumps({"missing": list(missing), "refused": list(refused)})
        + "\n"
    )


@pytest.fixture
def blender(monkeypatch, tmp_path):
    fake = Blender()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    fake.scratch = scratch
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")
    monkeypatch.setattr(ldraw_render.subprocess, "run", fake.run)
    return fake


@pytest.fixture
def blank_view(tmp_path):
    p = tmp_path / "blank.png"
    Image.new("RGB", (200, 200), (255, 255, 255)).save(p)
    return p


def _model(tmp_path):
    m = tmp_path / "m.ldr"
    m.write_text(BRICK)
    return str(m)


FAILED = "blender render failed (exit {}, missing {} view(s)):\n{}"
BLANK = (
    "blender exited 0 but 1 of 2 view(s) rendered blank -- no visible geometry. "
    "The model may be empty, hidden, or outside the camera frustum."
)
NO_REPORT = (
    "blender rendered but the render script did not report which referenced "
    "files it could not find; blender_script.py and render.py are out of step"
)


@pytest.mark.parametrize(
    "returncode, stdout, stderr, views, error, message",
    [
        # exit non-zero, nothing written, no report
        (
            1,
            "boom\n",
            "trace\n",
            (None, None),
            ldraw_render.LDrawRenderError,
            FAILED.format(1, 2, "boom\ntrace"),
        ),
        # exit non-zero although every view was written
        (
            1,
            _report(),
            "",
            ("view", "view"),
            ldraw_render.LDrawRenderError,
            FAILED.format(1, 0, _report().rstrip("\n")),
        ),
        # exit 0 with a view missing: names what the library lacked
        (
            0,
            _report(["x.dat"]),
            "",
            ("view", None),
            ldraw_render.LDrawRenderError,
            FAILED.format(0, 1, _report(["x.dat"]).rstrip("\n"))
            + "\nnot found in the LDraw library: x.dat",
        ),
        # refused inside Blender (exit 3, nothing rendered): the model's error
        (
            3,
            _report(refused=["a", "b"]),
            "",
            (None, None),
            bom.LDrawModelError,
            "a (and 1 more)",
        ),
        # refused, yet every view written and exit 0: refused still wins
        (0, _report(refused=["a"]), "", ("view", "view"), bom.LDrawModelError, "a"),
        # done, but the script never reported
        (0, "", "", ("view", "view"), ldraw_render.LDrawRenderError, NO_REPORT),
        # the report printed twice
        (
            0,
            _report() * 2,
            "",
            ("view", "view"),
            ldraw_render.LDrawRenderError,
            "blender reported 2 times; expected once",
        ),
        # done, one view blank
        (0, _report(), "", ("view", "blank"), ldraw_render.LDrawRenderError, BLANK),
    ],
    ids=[
        "crashed",
        "nonzero-all-views",
        "view-missing",
        "refused-exit3",
        "refused-exit0",
        "no-report",
        "reported-twice",
        "one-blank",
    ],
)
def test_every_terminal_state_of_a_started_render_and_no_tempdir_survives_it(
    blender, tmp_path, blank_view, returncode, stdout, stderr, views, error, message
):
    out = tmp_path / "out.png"
    # Positive control: the done state, in the same test, writes the picture.
    result = ldraw_render.render_ldraw_report(
        _model(tmp_path), str(out), azimuths=(0.0, 90.0), samples=1, resolution=64
    )
    assert result == ldraw_render.RenderResult(str(out), ())
    with Image.open(out) as im:
        assert im.size == (400, 200)
    out.unlink()

    source = {"view": VIEW, "blank": blank_view, None: None}
    blender.views = [source[v] for v in views]
    blender.returncode, blender.stdout, blender.stderr = returncode, stdout, stderr
    with pytest.raises(error) as caught:
        ldraw_render.render_ldraw_report(
            _model(tmp_path), str(out), azimuths=(0.0, 90.0), samples=1, resolution=64
        )
    assert type(caught.value) is error
    assert str(caught.value) == message
    assert not out.exists(), "a failed render must not leave a picture"
    # Both runs worked inside a temporary directory under `scratch`, and
    # neither left it behind.
    assert [
        (p.startswith(str(blender.scratch)), existed) for _, p, existed in blender.calls
    ] == [
        (True, True),
        (True, True),
    ]
    assert list(blender.scratch.iterdir()) == []


@pytest.mark.parametrize(
    "raised, error, message",
    [
        (
            subprocess.TimeoutExpired(["blender"], 7),
            ldraw_render.LDrawRenderError,
            "blender render timed out after 7s",
        ),
        (
            PermissionError(13, "Permission denied"),
            ldraw_render.LDrawRenderError,
            (
                "cannot execute blender at '/opt/blender': Permission denied "
                "(set LDRAW_MCP_BLENDER to the blender binary)"
            ),
        ),
    ],
    ids=["timed-out", "not-executable"],
)
def test_a_render_that_never_finishes_leaves_no_tempdir(
    blender, tmp_path, raised, error, message
):
    out = tmp_path / "out.png"
    assert ldraw_render.render_ldraw(
        _model(tmp_path),
        str(out),
        azimuths=(0.0, 90.0),
        samples=1,
        resolution=64,
        timeout=7,
    ) == str(out)
    assert blender.calls[-1][0][0] == "/opt/blender"
    blender.raises = raised
    with pytest.raises(error) as caught:
        ldraw_render.render_ldraw(
            _model(tmp_path),
            str(out) + ".2",
            azimuths=(0.0, 90.0),
            samples=1,
            resolution=64,
            timeout=7,
        )
    assert str(caught.value) == message
    assert len(blender.calls) == 2
    assert not Path(str(out) + ".2").exists()
    assert list(blender.scratch.iterdir()) == []


def test_rendering_to_the_same_path_twice_replaces_the_first_picture(blender, tmp_path):
    out = tmp_path / "out.png"
    small = tmp_path / "small.png"
    with Image.open(VIEW) as im:
        im.resize((100, 100)).save(small)
    blender.stdout = _report(["a.dat"])
    first = ldraw_render.render_ldraw_report(
        _model(tmp_path), str(out), azimuths=(0.0, 90.0), samples=1, resolution=64
    )
    assert first.missing_files == ("a.dat",)
    with Image.open(out) as im:
        assert im.size == (400, 200)

    blender.views, blender.stdout = [small, small, small], _report()
    second = ldraw_render.render_ldraw_report(
        _model(tmp_path),
        str(out),
        azimuths=(0.0, 90.0, 180.0),
        samples=1,
        resolution=64,
    )
    # The second run's report, not the first's, and its picture alone.
    assert second == ldraw_render.RenderResult(str(out), ())
    with Image.open(out) as im:
        assert im.size == (300, 100)
    # Each run had its own temporary directory, and both are gone.
    assert blender.calls[0][1] != blender.calls[1][1]
    assert list(blender.scratch.iterdir()) == []


def test_a_request_is_refused_in_order_and_blender_starts_only_when_all_pass(
    blender, monkeypatch, tmp_path
):
    """disabled -> bad arguments -> renderer unavailable -> bad model -> started.
    Each refusal is the one for the first state that fails."""
    model = tmp_path / "later.ldr"  # does not exist yet
    args = {"azimuths": (0.0,), "samples": 1, "resolution": 3}
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: None)

    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(tmp_path / "o.png"), **args)
    assert str(caught.value) == (
        "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"
    )

    monkeypatch.delenv("LDRAW_MCP_DISABLE")
    with pytest.raises(ValueError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(tmp_path / "o.png"), **args)
    assert str(caught.value) == "resolution 3 is outside 32..2048"

    args["resolution"] = 64
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(tmp_path / "o.png"), **args)
    assert str(caught.value) == (
        "render unavailable (need blender + ImportLDraw addon "
        "+ LDraw library in ~/.ldraw; run `ldraw-mcp-setup`)"
    )

    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    with pytest.raises(FileNotFoundError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(tmp_path / "o.png"), **args)
    assert caught.value.filename == str(model)
    assert blender.calls == []

    model.write_text(BRICK)
    blender.views = [VIEW]
    result = ldraw_render.render_ldraw_report(
        str(model), str(tmp_path / "o.png"), **args
    )
    assert result == ldraw_render.RenderResult(str(tmp_path / "o.png"), ())
    assert len(blender.calls) == 1


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.check_render_request accepts a Fraction azimuth: Blender is "
    "started with --azimuths=1/3, and blender_script's float() rejects it only "
    "after the import, as a late LDrawRenderError",
)
def test_an_azimuth_blender_cannot_parse_is_refused_before_blender_starts(
    blender, monkeypatch, tmp_path
):
    blender.script = blender_fake.load(monkeypatch)
    blender.views = [VIEW]

    # Positive control: a float azimuth renders, and the stand-in read it
    # back through blender_script's own parser as the same angle.
    with control("a float azimuth renders and reads back as the same angle"):
        result = ldraw_render.render_ldraw_report(
            _model(tmp_path),
            str(tmp_path / "a.png"),
            azimuths=[1 / 3],
            samples=1,
            resolution=64,
        )
        require(
            result == ldraw_render.RenderResult(str(tmp_path / "a.png"), ()),
            f"the float render's result: {result}",
        )
        require(len(blender.calls) == 1, f"one Blender call: {blender.calls}")
        require(
            blender.azimuths_as_blender_reads(blender.calls[0][0]) == [1 / 3],
            "Blender reads the same angle",
        )
    # The stand-in's parse rejects the text a Fraction is sent as.
    with (
        control("the stand-in's parse rejects '1/3'"),
        pytest.raises(ValueError, match="could not convert string to float: '1/3'"),
    ):
        blender.azimuths_as_blender_reads(
            ["blender", "--", "--ldr", "m", "--out", "p", "--azimuths=1/3"]
        )

    # The same angle as a Fraction: whatever the call ends in is recorded,
    # and the call count is checked before anything else about it.
    outcome = None
    try:
        ldraw_render.render_ldraw_report(
            _model(tmp_path),
            str(tmp_path / "b.png"),
            azimuths=[Fraction(1, 3)],
            samples=1,
            resolution=64,
        )
    except (ValueError, ldraw_render.LDrawRenderError) as exc:
        outcome = exc
    assert len(blender.calls) == 1, (
        f"Blender started for a request it must reject; the caller got {outcome!r}"
    )
    require(type(outcome) is ValueError, f"refused as ValueError: {outcome!r}")
    require("azimuth" in str(outcome), f"the refusal names the azimuth: {outcome}")


# ---------------------------------------------------------------- check_renderer status


def _check_renderer():
    async def go():
        async with Client(server.mcp) as client:
            result = await client.call_tool("check_renderer", {})
        # Not the bug any xfail below names: a failure, never an xfail.
        require(not result.is_error, f"check_renderer answered: {result.content}")
        return "".join(b.text for b in result.content)

    return asyncio.run(go())


@pytest.mark.parametrize(
    "blender_state, library_state, available",
    [
        ("found", "found", "True"),
        ("found", "absent", "False"),
        ("absent", "found", "False"),
        ("refused", "found", "False"),
        ("found", "refused", "False"),
        ("refused", "refused", "False"),
    ],
)
def test_check_renderer_reports_each_state_of_each_piece(
    monkeypatch, tmp_path, blender_state, library_state, available
):
    """Real lookups from the environment, through a real MCP client."""
    if Path("/usr/share/ldraw/parts").is_dir():
        pytest.skip("a system library at /usr/share/ldraw would answer the lookup")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    nowhere = str(tmp_path / "nowhere")
    blender_env = {"found": sys.executable, "absent": None, "refused": nowhere}
    library_env = {"found": str(FIXTURE_LIBRARY), "absent": None, "refused": nowhere}
    for var, value in (
        ("LDRAW_MCP_BLENDER", blender_env[blender_state]),
        ("LDRAW_LIBRARY_PATH", library_env[library_state]),
    ):
        if value is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, value)
    blender_line = {
        "found": sys.executable,
        "absent": "NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)",
        "refused": f"REFUSED: LDRAW_MCP_BLENDER is set to {nowhere!r}, which does "
        "not exist; point it at the blender binary, or unset it to search PATH",
    }[blender_state]
    library_line = {
        "found": str(FIXTURE_LIBRARY),
        "absent": "NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)",
        "refused": f"REFUSED: LDRAW_LIBRARY_PATH is set to {nowhere!r}, which has no "
        "parts/ folder; run `ldraw-mcp-setup` to install the library there, or "
        "point it at an LDraw library",
    }[library_state]
    assert _check_renderer() == (
        f"blender: {blender_line}\nldraw library: {library_line}\navailable: {available}"
    )
    if "refused" in (blender_state, library_state):
        # is_available() repeats the lookups, so it raises what was refused.
        with pytest.raises(ldraw_render.LDrawRenderError):
            ldraw_render.is_available()
    else:
        assert ldraw_render.is_available() is (available == "True")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server.check_renderer: with LDRAW_MCP_DISABLE=1 and both pieces "
    "found it reports 'available: False' and gives no reason, though its job "
    "is to say why not",
)
def test_check_renderer_says_why_when_the_disable_switch_is_the_reason(monkeypatch):
    monkeypatch.setenv("LDRAW_MCP_BLENDER", sys.executable)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    # Positive control: everything there, switch off.
    with control("everything there, switch off: available"):
        require(
            _check_renderer()
            == (
                f"blender: {sys.executable}\nldraw library: {FIXTURE_LIBRARY}\n"
                "available: True"
            ),
            "both pieces found, available",
        )
    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")
    with control("check_renderer answers with the switch on"):
        report = _check_renderer()
    require(
        report.startswith(
            f"blender: {sys.executable}\nldraw library: {FIXTURE_LIBRARY}\n"
            "available: False"
        ),
        f"both pieces found, not available: {report!r}",
    )
    # The one thing that made it unavailable is named.
    assert "LDRAW_MCP_DISABLE" in report, report


# ---------------------------------------------------------------- the lookup hook, repeated


def test_repeated_lookups_report_each_missing_and_refused_name_once(
    monkeypatch, tmp_path
):
    script = blender_fake.load(monkeypatch)
    addon = "io_scene_importldraw"
    calls = []
    lib = tmp_path / "ldraw" / "parts"
    lib.mkdir(parents=True)
    (lib / "3001.dat").write_text("0 brick\n")
    found = {"3001.dat": str(lib / "3001.dat")}

    class FileSystem:
        @staticmethod
        def locate(filename, rootPath=None):
            calls.append(filename)
            return found.get(filename)

    loader = types.ModuleType(addon + ".loadldraw.loadldraw")
    loader.FileSystem = FileSystem
    monkeypatch.setitem(sys.modules, addon + ".loadldraw.loadldraw", loader)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    missing, refused = script.watch_file_lookups(
        types.ModuleType(addon), str(model_dir)
    )

    sequence = [
        "3001.dat",
        "nope.dat",
        "../x.dat",
        "nope.dat",
        "3001.dat",
        "../x.dat",
        "gone.dat",
        "..\\x.dat",
        "nope.dat",
    ]
    answers = [FileSystem.locate(name) for name in sequence]

    assert answers == [
        str(lib / "3001.dat"),
        None,
        None,
        None,
        str(lib / "3001.dat"),
        None,
        None,
        None,
        None,
    ]
    assert missing == ["nope.dat", "gone.dat"]
    # `../x.dat` and `..\x.dat` normalise to one name: one refusal.
    assert refused == [
        "reference '../x.dat' leaves the model's directory; refusing to follow it"
    ]
    # A refused name is never looked up, and never counted as missing.
    assert calls == [
        "3001.dat",
        "nope.dat",
        "nope.dat",
        "3001.dat",
        "gone.dat",
        "nope.dat",
    ]
