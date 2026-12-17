"""Retry audit: running an operation twice, resuming after a crash part-way, and
retrying after a failure.

Nothing in ldraw-mcp retries on its own: each download is one `urlopen` call
and each render one `subprocess.run`, and a failure is reported once and ends
the call. The retry is the user's: they run `ldraw-mcp-setup` again, or call
the tool again. So the question for every path here is what a failed, cut-off
or interrupted run leaves behind, and whether the next run does the right thing
with it:

- a failed or cut-off download writes nothing, so the next run installs;
- a failed `--force` reinstall leaves the old install as it was;
- an install interrupted part-way is finished by the next run, not reported as
  already present (it is reported as present: see the strict xfails);
- a render after another render does not see the first one's views, and a
  running server answers from a library reinstalled under it.

Every network call goes to an in-memory stand-in that records the request:
nothing leaves the process. Every install target is under `tmp_path`: no real
Blender configuration or LDraw library is touched. No real Blender runs.
"""

import builtins
import errno
import http.client
import io
import json
import os
import subprocess
import urllib.error
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from ldraw_mcp import bom, setup_cli
from ldraw_mcp import render as ldraw_render

LIBRARY_URL = "https://library.ldraw.org/library/updates/complete.zip"
API = "https://api.github.com/repos/TobyLobster/ImportLDraw/releases/latest"
PAGE = "https://github.com/TobyLobster/ImportLDraw/releases/latest"
ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/addon.zip"
RELEASE = {"assets": [{"name": "addon.zip", "browser_download_url": ASSET}]}

LIBRARY_MANUAL_STEP = (
    "[ldraw] manual step: download complete.zip from\n"
    f"          {LIBRARY_URL}\n"
    "        and unzip it so that {lib}/parts/ exists.\n"
)
QUERYING = f"[addon] querying {API} ...\n"
DOWNLOADING = f"[addon] downloading {ASSET} ...\n"
INSTALLED = (
    "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed.\n"
)
ADDON_MANUAL_STEP = (
    f"[addon] manual step: download the addon zip from {PAGE}\n"
    "          and install via Blender > Preferences > Add-ons > Install.\n"
)

# A library archive laid out as complete.zip is: everything under ldraw/.
LIBRARY_ZIP = [
    ("ldraw/LDConfig.ldr", b"0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"),
    ("ldraw/parts/3001.dat", b"0 Brick  2 x  4\n"),
    ("ldraw/parts/3003.dat", b"0 Brick  2 x  2\n"),
    ("ldraw/p/stud.dat", b"0 Stud\n"),
]
LIBRARY_TREE = {
    "LDConfig.ldr": b"0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n",
    "p/": None,
    "p/stud.dat": b"0 Stud\n",
    "parts/": None,
    "parts/3001.dat": b"0 Brick  2 x  4\n",
    "parts/3003.dat": b"0 Brick  2 x  2\n",
}

# An addon archive laid out as a GitHub release zip is: one top-level folder.
ROOT = "ImportLDraw-1/"
ADDON_ZIP = [
    (ROOT + "__init__.py", b"bl_info = {}\n"),
    (ROOT + "importldraw.py", b"# operator\n"),
    (ROOT + "loadldraw/loadldraw.py", b"# loader\n"),
]
ADDON_TREE = {
    "io_scene_importldraw/": None,
    "io_scene_importldraw/__init__.py": b"bl_info = {}\n",
    "io_scene_importldraw/importldraw.py": b"# operator\n",
    "io_scene_importldraw/loadldraw/": None,
    "io_scene_importldraw/loadldraw/loadldraw.py": b"# loader\n",
}

VIEW = Path(__file__).parent / "data" / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


def _zip(members) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def _tree(root: Path) -> dict:
    """Every path under `root`: a directory as "rel/" -> None, a file as "rel" -> bytes."""
    tree = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            tree[rel + "/"] = None
        else:
            tree[rel] = path.read_bytes()
    return tree


def _holds(root: Path, expected: dict) -> dict:
    """The part of `_tree(root)` that `expected` names, to compare with it.

    For the xfails: a fix may leave files of its own beside the install (a
    completion marker, say), and the test must still pass on that fix.
    """
    return {k: v for k, v in _tree(root).items() if k in expected}


class _Body:
    """A response whose body read raises `error` part-way, as a reset socket does."""

    def __init__(self, error):
        self.error = error

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        raise self.error


class _Net:
    """Stands in for `urllib.request.urlopen`. Each call takes the next outcome
    from `outcomes` (bytes are the body, an exception is raised, a `_Body` is
    returned as is); the release API is always answered with RELEASE. Records
    the URL of every call."""

    def __init__(self, monkeypatch, *outcomes):
        self.outcomes = list(outcomes)
        self.urls = []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self)

    def serve(self, *outcomes):
        self.outcomes = list(outcomes)
        self.urls = []

    def __call__(self, req, *args, **kwargs):
        url = getattr(req, "full_url", req)
        self.urls.append(url)
        if url == API:
            return io.BytesIO(json.dumps(RELEASE).encode())
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, _Body):
            return outcome
        return io.BytesIO(outcome)


class _Killed(BaseException):
    """The process dying part-way (Ctrl-C, the OOM killer, a closed laptop
    lid): nothing in the installer catches it, as nothing catches SIGKILL."""


def _kill_when_writing(monkeypatch, name):
    """Make setup_cli's `open` die when it opens a file called `name` for
    writing; every other open is the real one."""

    def fake_open(file, mode="r", *args, **kwargs):
        if "w" in mode and Path(file).name == name:
            raise _Killed(name)
        return builtins.open(file, mode, *args, **kwargs)

    monkeypatch.setattr(setup_cli, "open", fake_open, raising=False)


# --------------------------------------------------------------------------
# the LDraw library
# --------------------------------------------------------------------------


def test_a_failed_library_download_leaves_nothing_that_stops_the_next_run(
    monkeypatch, tmp_path, capsys
):
    lib = tmp_path / "ldraw"
    net = _Net(
        monkeypatch, urllib.error.URLError("temporary failure in name resolution")
    )

    assert setup_cli.install_ldraw_library(lib) is False
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] download FAILED: <urlopen error temporary failure in name resolution>\n"
        + LIBRARY_MANUAL_STEP.format(lib=lib)
    )
    # One attempt, no retry of its own; the folder is made, empty.
    assert net.urls == [LIBRARY_URL]
    assert _tree(lib) == {}

    # Positive control: the user's retry finds no library and installs it whole.
    net.serve(_zip(LIBRARY_ZIP))
    assert setup_cli.install_ldraw_library(lib) is True
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        f"[ldraw] installed at {lib}\n"
    )
    assert net.urls == [LIBRARY_URL]
    assert _tree(lib) == LIBRARY_TREE


def test_a_library_download_cut_off_mid_body_writes_nothing_and_the_retry_installs(
    monkeypatch, tmp_path, capsys
):
    lib = tmp_path / "ldraw"
    whole = _zip(LIBRARY_ZIP)
    # Two ways a download is cut off: the socket resets while the body is read
    # (urllib raises), or the server closes early and the body is short.
    net = _Net(
        monkeypatch,
        _Body(http.client.IncompleteRead(whole[:100], len(whole) - 100)),
        whole[: len(whole) // 2],
    )

    assert setup_cli.install_ldraw_library(lib) is False
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        f"[ldraw] download FAILED: IncompleteRead(100 bytes read, "
        f"{len(whole) - 100} more expected)\n" + LIBRARY_MANUAL_STEP.format(lib=lib)
    )
    assert _tree(lib) == {}

    assert setup_cli.install_ldraw_library(lib) is False
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        "[ldraw] refusing the downloaded archive: File is not a zip file\n"
        + LIBRARY_MANUAL_STEP.format(lib=lib)
    )
    assert _tree(lib) == {}
    assert net.urls == [LIBRARY_URL, LIBRARY_URL]

    # Positive control: the third run gets the whole body and installs.
    net.serve(whole)
    assert setup_cli.install_ldraw_library(lib) is True
    assert _tree(lib) == LIBRARY_TREE


def test_a_forced_library_reinstall_that_fails_to_download_keeps_the_old_library(
    monkeypatch, tmp_path, capsys
):
    lib = tmp_path / "ldraw"
    net = _Net(monkeypatch, _zip(LIBRARY_ZIP))
    assert setup_cli.install_ldraw_library(lib) is True
    capsys.readouterr()

    net.serve(urllib.error.URLError("connection refused"))
    assert setup_cli.install_ldraw_library(lib, force=True) is False
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] download FAILED: <urlopen error connection refused>\n"
        + LIBRARY_MANUAL_STEP.format(lib=lib)
    )
    assert net.urls == [LIBRARY_URL]
    assert _tree(lib) == LIBRARY_TREE

    # Positive control: a forced reinstall that downloads replaces the files.
    newer = [(n, d.replace(b"Brick", b"Brick (2027)")) for n, d in LIBRARY_ZIP]
    net.serve(_zip(newer))
    assert setup_cli.install_ldraw_library(lib, force=True) is True
    assert (lib / "parts" / "3001.dat").read_bytes() == b"0 Brick (2027)  2 x  4\n"


@pytest.mark.xfail(
    strict=True,
    reason="install_ldraw_library: a run killed mid-extraction leaves parts/, "
    "and the next run reports the half library as present and skips",
)
def test_a_library_install_killed_mid_extraction_is_finished_by_the_next_run(
    monkeypatch, tmp_path, capsys
):
    lib = tmp_path / "ldraw"
    net = _Net(monkeypatch, _zip(LIBRARY_ZIP), _zip(LIBRARY_ZIP))
    _kill_when_writing(monkeypatch, "stud.dat")

    with pytest.raises(_Killed) as killed:
        setup_cli.install_ldraw_library(lib)
    # The kill happened where intended: opening the last member, after
    # parts/ and both bricks. What it left on disk is the fix's business (an
    # atomic install leaves nothing), so it is not pinned here.
    assert killed.value.args == ("stud.dat",)
    capsys.readouterr()

    # The user runs setup again, nothing in the way this time.
    monkeypatch.undo()
    net = _Net(monkeypatch, _zip(LIBRARY_ZIP))
    assert setup_cli.install_ldraw_library(lib) is True
    # Fails here: the rerun prints "library already present ... skipping",
    # fetches nothing and leaves p/stud.dat missing for good.
    assert net.urls == [LIBRARY_URL]
    assert _holds(lib, LIBRARY_TREE) == LIBRARY_TREE


@pytest.mark.xfail(
    strict=True,
    reason="install_ldraw_library: an archive refused part-way leaves parts/, "
    "and the next run returns True ('already present') without fetching",
)
def test_a_library_refused_part_way_is_not_reported_present_by_the_next_run(
    monkeypatch, tmp_path, capsys
):
    lib = tmp_path / "ldraw"
    # The filesystem refuses the third member (a name past NAME_MAX, as ENOSPC
    # would refuse it on a full disk) after parts/ and both bricks are written.
    long_name = "x" * 300 + ".dat"
    archive = _zip(LIBRARY_ZIP[:3] + [("ldraw/p/" + long_name, b"0 Stud\n")])
    net = _Net(monkeypatch, archive, archive)

    assert setup_cli.install_ldraw_library(lib) is False
    target = os.path.realpath(lib / "p" / long_name)
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        "[ldraw] refusing the downloaded archive: "
        f"[Errno {errno.ENAMETOOLONG}] File name too long: {target!r}\n"
        + LIBRARY_MANUAL_STEP.format(lib=lib)
    )

    # Same archive, same filesystem: the second run must fail the same way.
    # Fails here: it returns True and prints "library already present".
    assert setup_cli.install_ldraw_library(lib) is False
    assert net.urls == [LIBRARY_URL, LIBRARY_URL]


def test_a_running_server_answers_from_a_library_reinstalled_under_it(
    monkeypatch, tmp_path, capsys
):
    lib = tmp_path / "ldraw"
    net = _Net(monkeypatch, _zip(LIBRARY_ZIP))
    assert setup_cli.install_ldraw_library(lib) is True

    # Both caches are filled by the first queries.
    assert bom.lookup_colour("4", lib)["matches"][0]["name"] == "Red"
    assert bom.search_parts("brick 2 x 4", lib)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4"}
    ]

    newer = [
        ("ldraw/LDConfig.ldr", b"0 !COLOUR Bright_Red CODE 4 VALUE #B40000\n"),
        ("ldraw/parts/3001.dat", b"0 Brick  2 x  4 (2027)\n"),
        ("ldraw/parts/3003.dat", b"0 Brick  2 x  2\n"),
        ("ldraw/p/stud.dat", b"0 Stud\n"),
    ]
    net.serve(_zip(newer))
    assert setup_cli.install_ldraw_library(lib, force=True) is True
    # A real download takes seconds, so the rewritten files carry a later
    # mtime; set one so this does not depend on the timestamp granularity.
    for rel in ("LDConfig.ldr", "parts/3001.dat"):
        later = (lib / rel).stat().st_mtime_ns + 10**9
        os.utime(lib / rel, ns=(later, later))

    assert bom.lookup_colour("4", lib)["matches"][0]["name"] == "Bright_Red"
    assert bom.search_parts("brick 2 x 4", lib)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4 (2027)"}
    ]
    # Positive control: an untouched part still answers from the cache.
    assert bom.search_parts("2 x 2", lib)["parts"] == [
        {"part": "3003.dat", "description": "Brick  2 x  2"}
    ]


# --------------------------------------------------------------------------
# the ImportLDraw addon
# --------------------------------------------------------------------------


def test_a_failed_addon_query_or_download_writes_nothing_and_the_retry_installs(
    monkeypatch, tmp_path, capsys
):
    addons = tmp_path / "4.2" / "scripts" / "addons"
    addons.mkdir(parents=True)
    dest = addons / "io_scene_importldraw"
    net = _Net(monkeypatch, urllib.error.URLError("timed out"))

    assert setup_cli.install_importldraw_addon([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + "[addon] download FAILED: <urlopen error timed out>\n"
        + ADDON_MANUAL_STEP
    )
    assert net.urls == [API, ASSET]
    assert _tree(addons) == {}

    # Cut off mid-body: nothing written either.
    net.serve(_Body(ConnectionResetError(errno.ECONNRESET, "Connection reset by peer")))
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + "[addon] download FAILED: [Errno 104] Connection reset by peer\n"
        + ADDON_MANUAL_STEP
    )
    assert _tree(addons) == {}

    # Positive control: the retry is not mistaken for an installed addon.
    net.serve(_zip(ADDON_ZIP))
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert capsys.readouterr().out == (
        QUERYING + DOWNLOADING + f"[addon] installing into {dest}\n" + INSTALLED
    )
    assert net.urls == [API, ASSET]
    assert _tree(addons) == ADDON_TREE


def test_a_forced_addon_reinstall_that_fails_to_download_keeps_the_old_addon(
    monkeypatch, tmp_path, capsys
):
    addons = tmp_path / "addons"
    net = _Net(monkeypatch, _zip(ADDON_ZIP))
    assert setup_cli.install_importldraw_addon([addons]) is True
    capsys.readouterr()

    net.serve(urllib.error.URLError("connection refused"))
    assert setup_cli.install_importldraw_addon([addons], force=True) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + "[addon] download FAILED: <urlopen error connection refused>\n"
        + ADDON_MANUAL_STEP
    )
    assert _tree(addons) == ADDON_TREE

    # Positive control: installing twice without force fetches nothing the
    # second time and leaves the same tree.
    net.serve()
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert net.urls == []
    assert _tree(addons) == ADDON_TREE


@pytest.mark.xfail(
    strict=True,
    reason="install_importldraw_addon: a run killed mid-copy leaves "
    "io_scene_importldraw/, and the next run reports it installed and skips",
)
def test_an_addon_install_killed_mid_copy_is_finished_by_the_next_run(
    monkeypatch, tmp_path, capsys
):
    addons = tmp_path / "addons"
    _Net(monkeypatch, _zip(ADDON_ZIP))
    _kill_when_writing(monkeypatch, "importldraw.py")

    with pytest.raises(_Killed) as killed:
        setup_cli.install_importldraw_addon([addons])
    # Killed opening the second file, after __init__.py was written.
    assert killed.value.args == ("importldraw.py",)
    capsys.readouterr()

    monkeypatch.undo()
    net = _Net(monkeypatch, _zip(ADDON_ZIP))
    assert setup_cli.install_importldraw_addon([addons]) is True
    # Fails here: "io_scene_importldraw already installed ... skipping", no
    # fetch, and Blender is left with an addon missing its operator and loader.
    assert net.urls == [API, ASSET]
    assert _holds(addons, ADDON_TREE) == ADDON_TREE


@pytest.mark.xfail(
    strict=True,
    reason="install_importldraw_addon: once any addons dir has the addon, a rerun "
    "skips every dir, so one that failed before is never installed",
)
def test_an_addons_dir_that_failed_is_installed_by_the_next_run(
    monkeypatch, tmp_path, capsys
):
    good = tmp_path / "4.1" / "scripts" / "addons"
    # 4.2's addons dir is, for now, a stray file: install's one mkdir of it
    # (exist_ok, parents already there) is a single os.mkdir that fails with
    # EEXIST on this exact path, on every POSIX system and on Windows alike.
    later = tmp_path / "4.2" / "scripts" / "addons"
    later.parent.mkdir(parents=True)
    later.write_text("not a folder\n")
    net = _Net(monkeypatch, _zip(ADDON_ZIP), _zip(ADDON_ZIP))

    assert setup_cli.install_importldraw_addon([good, later]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + f"[addon] installing into {good / 'io_scene_importldraw'}\n"
        + "[addon] refusing the downloaded archive: "
        + f"[Errno {errno.EEXIST}] File exists: {str(later)!r}\n"
        + ADDON_MANUAL_STEP
    )
    assert _holds(good, ADDON_TREE) == ADDON_TREE

    # The user clears the way and runs setup again, as the message said to.
    later.unlink()
    assert setup_cli.install_importldraw_addon([good, later]) is True
    # Fails here: "already installed in: <4.1> — skipping", and 4.2 is never
    # given the addon while setup prints "Setup complete".
    assert net.urls == [API, ASSET, API, ASSET]
    assert _holds(later, ADDON_TREE) == ADDON_TREE
    assert _holds(good, ADDON_TREE) == ADDON_TREE


# --------------------------------------------------------------------------
# rendering twice
# --------------------------------------------------------------------------


def _report(missing=()):
    fields = {"missing": list(missing), "refused": []}
    return ldraw_render.REPORT_PREFIX + json.dumps(fields) + "\n"


class _Blender:
    """Stands in for `subprocess.run`: writes `views` at `<--out>_<i>.png`
    (None writes nothing), returns `returncode` with `stdout`, records each
    command."""

    def __init__(self):
        self.views = [VIEW, VIEW]
        self.returncode = 0
        self.stdout = _report()
        self.calls = []

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        prefix = cmd[cmd.index("--out") + 1]
        for i, source in enumerate(self.views):
            if source is not None:
                Path(f"{prefix}_{i}.png").write_bytes(Path(source).read_bytes())
        return subprocess.CompletedProcess(cmd, self.returncode, self.stdout, "")


@pytest.fixture
def blender(monkeypatch, tmp_path):
    fake = _Blender()
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/stand-in/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")
    monkeypatch.setattr(ldraw_render.subprocess, "run", fake.run)
    return fake


def test_a_failed_render_after_a_good_one_does_not_reuse_the_first_views(
    blender, tmp_path
):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"

    # Positive control: the first render succeeds and stitches two views.
    first = ldraw_render.render_ldraw_report(str(model), str(out))
    assert first == ldraw_render.RenderResult(str(out), ())
    with Image.open(VIEW) as view, Image.open(out) as stitched:
        assert stitched.size == (view.width * 2, view.height)

    # The same call again, but this Blender writes nothing and fails: the
    # first render's views must not stand in for it.
    blender.views = [None, None]
    blender.returncode = 1
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(out))
    assert str(caught.value) == (
        "blender render failed (exit 1, missing 2 view(s)):\n" + _report().rstrip("\n")
    )

    # Each call had its own scratch folder, and neither is left behind.
    prefixes = [Path(cmd[cmd.index("--out") + 1]) for cmd in blender.calls]
    assert len(prefixes) == 2
    assert prefixes[0].parent != prefixes[1].parent
    assert [p.parent.exists() for p in prefixes] == [False, False]


def test_rendering_the_same_model_twice_writes_the_second_picture(blender, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"
    ldraw_render.render_ldraw(str(model), str(out), azimuths=[0.0, 90.0])
    with Image.open(out) as im:
        first = im.convert("RGB").tobytes()

    # A view half black and half white: not blank, and unlike VIEW.
    other = tmp_path / "other.png"
    split = Image.new("RGB", (200, 200), (255, 255, 255))
    split.paste((0, 0, 0), (0, 0, 100, 200))
    split.save(other)
    blender.views = [other, other]
    ldraw_render.render_ldraw(str(model), str(out), azimuths=[0.0, 90.0])

    with Image.open(out) as im:
        second = im.convert("RGB")
        assert second.size == (400, 200)
        assert second.getpixel((0, 0)) == (0, 0, 0)
        assert second.getpixel((150, 0)) == (255, 255, 255)
        assert second.getpixel((200, 0)) == (0, 0, 0)
        assert second.tobytes() != first
    assert len(blender.calls) == 2
