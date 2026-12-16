"""Leak audit, 2026-12-15: files, fds, temp dirs and child processes.

Every path that opens something is driven on its success path and on its
error paths, and checked three ways at once: the ResourceWarnings raised while
it ran and when its garbage was collected (an unclosed file says so when it is
freed), the process's open file descriptors before and after, and what is left
under a private temp root (`tempfile.tempdir` points into tmp_path).

Blender is a real executable run by the real `subprocess.run`: a Python
stand-in that writes the views a plan names and prints its report, or hangs
until it is killed. The network is never reached: `urllib.request.urlopen` is
replaced by a fake that serves fixed bodies and records whether each response
was closed. Nothing is installed into a real Blender; every addon and library
folder is under tmp_path.

Each strict xfail is a bug this audit found and left unfixed (source modules
are out of scope for this change); its reason names the bug. Inside those
tests the controls fail with `pytest.fail`, not `assert`, and the mark admits
only AssertionError, so a broken control fails the run instead of passing as
the expected failure.
"""

import asyncio
import errno
import gc
import io
import json
import os
import signal
import sys
import tempfile
import time
import warnings
import zipfile
from pathlib import Path

import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image, UnidentifiedImageError

from ldraw_mcp import bom, render, server, setup_cli

DATA = Path(__file__).resolve().parent / "data"
LIBRARY = DATA / "ldraw"
GOOD_VIEW = DATA / "good_render.png"  # 200 x 200
BLANK_VIEW = DATA / "blank_render_issue14.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
CLEAN_REPORT = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}'

STAND_IN = """\
import json, os, shutil, sys, time
from pathlib import Path

plan = json.loads(Path(os.environ["LEAK_AUDIT_PLAN"]).read_text())
if plan.get("pidfile"):
    Path(plan["pidfile"]).write_text(str(os.getpid()))
if plan.get("hang"):
    time.sleep(120)  # a render that outlives any timeout here
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
if plan.get("view"):
    for i in range(len(azimuths.split(","))):
        shutil.copyfile(plan["view"], f"{out}_{i}.png")
if plan.get("report"):
    print(plan["report"], flush=True)
sys.exit(plan.get("exit", 0))
"""


# ----------------------------------------------------------------- watching


def _fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


def _watched(call):
    """(outcome, ResourceWarnings, fd delta) for `call()`.

    The outcome keeps the exception's type and text only: a kept exception
    keeps its traceback, whose frames keep whatever the call left open, so the
    warning for it would only come after this returned.
    """
    gc.collect()
    before = _fd_count()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            outcome = ("returned", call())
        except Exception as exc:  # noqa: BLE001 - recorded whole, compared exactly
            outcome = ("raised", type(exc), str(exc))
        gc.collect()
    resource = sorted(
        str(w.message) for w in caught if issubclass(w.category, ResourceWarning)
    )
    return outcome, resource, _fd_count() - before


def _require(condition: bool, what: str) -> None:
    """A control inside a strict-xfail test: fails the run, never the xfail."""
    if not condition:
        pytest.fail(f"control failed: {what}")


def _tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


# ------------------------------------------------------------ the renderer


@pytest.fixture
def tmproot(tmp_path, monkeypatch):
    """Every TemporaryDirectory the code makes lands here."""
    root = tmp_path / "tmproot"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


@pytest.fixture
def blender(tmp_path, monkeypatch):
    """A real stand-in Blender; `plan(**fields)` sets what its next run does."""
    folder = tmp_path / "bin"
    folder.mkdir()
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan_file = tmp_path / "plan.json"
    monkeypatch.setenv("LEAK_AUDIT_PLAN", str(plan_file))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(program))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)

    def plan(**fields):
        plan_file.write_text(json.dumps(fields))

    plan.program = program
    return plan


@pytest.fixture
def model(tmp_path):
    path = tmp_path / "model.ldr"
    path.write_text(BRICK)
    return path


def _render(model: Path, out: Path, **kwargs):
    kwargs.setdefault("azimuths", (-60.0, 120.0))
    return render.render_ldraw_report(
        str(model), str(out), samples=1, resolution=32, **kwargs
    )


def _good_render_is_clean(blender, model, tmproot, tmp_path) -> None:
    """Positive control: a render that works returns its picture and leaves
    nothing open and nothing behind."""
    blender(view=str(GOOD_VIEW), report=CLEAN_REPORT)
    out = tmp_path / "good.png"
    outcome, warned, fds = _watched(lambda: _render(model, out))
    assert (outcome, warned, fds) == (
        ("returned", render.RenderResult(str(out), ())),
        [],
        0,
    )
    with Image.open(out) as im:
        assert (im.size, im.mode) == ((400, 200), "RGB")
    assert _tree(tmproot) == []


def _failures(tmp_path):
    """(plan, output name, expected outcome) for each way a render refuses."""
    malformed = "LDRAW_MCP_REPORT nope"
    refused = "reference '../x.dat' leaves the model's directory; refusing to follow it"
    return {
        "blender-exits-nonzero-without-views": (
            {"report": CLEAN_REPORT, "exit": 1},
            "out.png",
            (
                "raised",
                render.LDrawRenderError,
                f"blender render failed (exit 1, missing 2 view(s)):\n{CLEAN_REPORT}",
            ),
        ),
        "the-model-is-refused-inside-blender": (
            {
                "report": "LDRAW_MCP_REPORT "
                + json.dumps({"missing": [], "refused": [refused]}),
                "exit": 3,
            },
            "out.png",
            ("raised", bom.LDrawModelError, refused),
        ),
        "the-views-are-blank": (
            {"view": str(BLANK_VIEW), "report": CLEAN_REPORT},
            "out.png",
            (
                "raised",
                render.LDrawRenderError,
                (
                    "blender exited 0 but 2 of 2 view(s) rendered blank -- no visible "
                    "geometry. The model may be empty, hidden, or outside the camera "
                    "frustum."
                ),
            ),
        ),
        "views-without-a-report": (
            {"view": str(GOOD_VIEW)},
            "out.png",
            (
                "raised",
                render.LDrawRenderError,
                (
                    "blender rendered but the render script did not report which "
                    "referenced files it could not find; blender_script.py and "
                    "render.py are out of step"
                ),
            ),
        ),
        "a-report-that-is-not-json": (
            {"view": str(GOOD_VIEW), "report": malformed},
            "out.png",
            (
                "raised",
                render.LDrawRenderError,
                (
                    "blender's report is not JSON (Expecting value: line 1 column 1 "
                    f"(char 0)): {malformed!r}; blender_script.py and render.py are "
                    "out of step"
                ),
            ),
        ),
        "the-output-folder-does-not-exist": (
            {"view": str(GOOD_VIEW), "report": CLEAN_REPORT},
            "no/such/folder/out.png",
            (
                "raised",
                FileNotFoundError,
                (
                    "[Errno 2] No such file or directory: "
                    f"{str(tmp_path / 'no/such/folder/out.png')!r}"
                ),
            ),
        ),
    }


FAILURES = [
    "blender-exits-nonzero-without-views",
    "the-model-is-refused-inside-blender",
    "the-views-are-blank",
    "views-without-a-report",
    "a-report-that-is-not-json",
    "the-output-folder-does-not-exist",
]


@pytest.mark.parametrize("case", FAILURES)
def test_a_refused_render_leaves_no_temp_dir_open_file_or_fd(
    case, blender, model, tmproot, tmp_path
):
    _good_render_is_clean(blender, model, tmproot, tmp_path)

    plan, out_name, expected = _failures(tmp_path)[case]
    blender(**plan)
    out = tmp_path / out_name
    outcome, warned, fds = _watched(lambda: _render(model, out))

    assert (outcome, warned, fds) == (expected, [], 0)
    assert _tree(tmproot) == []
    assert not out.exists()


def test_a_view_pillow_cannot_read_is_refused_with_every_view_file_closed(
    blender, model, tmproot, tmp_path
):
    # The per-view blank check opens each view before the stitch does; a view
    # that is not an image is refused there, inside its `with`.
    _good_render_is_clean(blender, model, tmproot, tmp_path)
    not_png = tmp_path / "not.png"
    not_png.write_bytes(b"\x89PNG but not really")
    blender(view=str(not_png), report=CLEAN_REPORT)
    out = tmp_path / "out.png"

    outcome, warned, fds = _watched(lambda: _render(model, out))

    kind, error_type, text = outcome
    assert (kind, error_type, warned, fds) == ("raised", UnidentifiedImageError, [], 0)
    # The name is inside the render's own temp dir, which is random.
    assert text.startswith(f"cannot identify image file '{tmproot}{os.sep}")
    assert text.endswith(f"{os.sep}view_0.png'")
    assert _tree(tmproot) == []
    assert not out.exists()


def _still_running(pid: int, grace: float = 5.0) -> bool:
    """Whether `pid` is a live (not zombie) process once `grace` seconds have
    passed without it stopping; a process being killed is given time to go."""
    deadline = time.monotonic() + grace
    while True:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
        except FileNotFoundError:
            return False
        state = stat.rsplit(")", 1)[1].split()[0]
        if state in ("Z", "X"):
            return False
        if time.monotonic() >= deadline:
            return True
        time.sleep(0.05)


def _kill_if_running(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _timed_out_render(blender, model, tmp_path, timeout: int):
    """Run a render whose Blender hangs; (outcome, warned, fds, blender's pid)."""
    pidfile = tmp_path / "blender.pid"
    blender(hang=True, pidfile=str(pidfile))
    outcome, warned, fds = _watched(
        lambda: _render(model, tmp_path / "out.png", azimuths=(0.0,), timeout=timeout)
    )
    if not pidfile.exists():
        pytest.fail("the stand-in Blender never started; the timeout tested nothing")
    return outcome, warned, fds, int(pidfile.read_text())


def test_a_render_past_its_timeout_kills_blender_and_removes_its_temp_dir(
    blender, model, tmproot, tmp_path
):
    _good_render_is_clean(blender, model, tmproot, tmp_path)

    outcome, warned, fds, pid = _timed_out_render(blender, model, tmp_path, 3)
    try:
        assert (outcome, warned, fds) == (
            ("raised", render.LDrawRenderError, "blender render timed out after 3s"),
            [],
            0,
        )
        assert _still_running(pid) is False
        assert _tree(tmproot) == []
        assert not (tmp_path / "out.png").exists()
    finally:
        _kill_if_running(pid)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "render.render_ldraw_report kills only the process it started on timeout: "
        "a Blender launched by a wrapper script keeps rendering, orphaned"
    ),
)
def test_a_render_past_its_timeout_stops_a_blender_run_through_a_launcher(
    blender, model, tmproot, tmp_path, monkeypatch
):
    # Control: Blender run directly is killed on timeout.
    # The test's own kill runs only after the check, so the check sees what
    # the timeout path did, not what the cleanup did.
    outcome, _, _, pid = _timed_out_render(blender, model, tmp_path, 3)
    try:
        _require(
            outcome
            == ("raised", render.LDrawRenderError, "blender render timed out after 3s"),
            f"a hanging render times out, got {outcome}",
        )
        _require(not _still_running(pid), "a Blender run directly is killed on timeout")
    finally:
        _kill_if_running(pid)

    # The same Blender behind a launcher that runs it as a child, the way a
    # shell wrapper, a version switcher or a sandbox launcher does. The line
    # after the call keeps the shell from exec'ing it in place.
    launcher = tmp_path / "launcher" / "blender"
    launcher.parent.mkdir()
    launcher.write_text(
        f'#!/bin/sh\n"{blender.program}" "$@"\nstatus=$?\nexit "$status"\n'
    )
    launcher.chmod(0o755)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(launcher))

    outcome, warned, fds, pid = _timed_out_render(blender, model, tmp_path, 3)
    try:
        _require(
            (outcome, warned, fds)
            == (
                (
                    "raised",
                    render.LDrawRenderError,
                    "blender render timed out after 3s",
                ),
                [],
                0,
            ),
            f"the launcher's render times out cleanly, got {(outcome, warned, fds)}",
        )
        _require(_tree(tmproot) == [], "the render's temp dir is removed")
        # The caller was told the render stopped; Blender is still rendering.
        assert _still_running(pid) is False
    finally:
        _kill_if_running(pid)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "render._stitch opens every view before using any and closes none when a "
        "later view cannot be opened"
    ),
)
def test_stitch_closes_the_views_it_opened_when_a_later_one_cannot_be_read(tmp_path):
    good_out = tmp_path / "stitched.png"
    outcome, warned, fds = _watched(
        lambda: render._stitch([str(GOOD_VIEW), str(GOOD_VIEW)], str(good_out))
    )
    _require((outcome, warned, fds) == (("returned", None), [], 0), "a good stitch")
    with Image.open(good_out) as im:
        _require(im.size == (400, 200), "two 200 px views stitch to 400 x 200")

    bad = tmp_path / "view_1.png"
    bad.write_bytes(b"not a png")
    never = tmp_path / "never.png"
    outcome, warned, fds = _watched(
        lambda: render._stitch([str(GOOD_VIEW), str(bad)], str(never))
    )
    _require(
        outcome
        == (
            "raised",
            UnidentifiedImageError,
            f"cannot identify image file {str(bad)!r}",
        ),
        f"the unreadable view is refused, got {outcome}",
    )
    _require(not never.exists(), "nothing is written for a refused stitch")
    # Today: ["unclosed file <_io.BufferedReader name='.../good_render.png'>"]
    assert (warned, fds) == ([], 0)


# ------------------------------------------------------------- the server


def _call(tool: str, args: dict):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def test_render_ldraw_text_through_mcp_leaves_nothing_behind_either_way(
    blender, tmproot
):
    blender(view=str(GOOD_VIEW), report=CLEAN_REPORT)
    outcome, warned, fds = _watched(
        lambda: _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    )
    assert (warned, fds) == ([], 0)
    result = outcome[1]
    assert (result.is_error, [b.type for b in result.content]) == (False, ["image"])
    assert _tree(tmproot) == []

    blender(view=str(BLANK_VIEW), report=CLEAN_REPORT)
    outcome, warned, fds = _watched(
        lambda: _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    )
    assert (warned, fds) == ([], 0)
    result = outcome[1]
    assert (result.is_error, [b.text for b in result.content]) == (
        True,
        [
            (
                "Error executing tool render_ldraw_text: blender exited 0 but 1 of 1 "
                "view(s) rendered blank -- no visible geometry. The model may be empty, "
                "hidden, or outside the camera frustum."
            )
        ],
    )
    assert _tree(tmproot) == []


def test_render_ldraw_text_that_cannot_be_written_removes_its_temp_dir(
    blender, tmproot
):
    blender(view=str(GOOD_VIEW), report=CLEAN_REPORT)
    outcome, warned, fds = _watched(lambda: server.render_ldraw_text(BRICK, "0"))
    assert (outcome[0], [type(b).__name__ for b in outcome[1]], warned, fds) == (
        "returned",
        ["Image"],
        [],
        0,
    )
    assert _tree(tmproot) == []

    lone = "\ud800" + BRICK  # a lone surrogate encodes in no codec
    try:
        lone.encode("utf-8")  # what render_ldraw_text writes the model as
    except UnicodeEncodeError as exc:
        reason = str(exc)
    outcome, warned, fds = _watched(lambda: server.render_ldraw_text(lone, "0"))
    assert (outcome, warned, fds) == (("raised", ToolError, reason), [], 0)
    assert _tree(tmproot) == []


# ----------------------------------------------------------- the installer


class _Response:
    """What urlopen returns: a body, or a read that fails; records closing."""

    def __init__(self, body: bytes = b"", fail: Exception | None = None):
        self.body, self.fail, self.closed = body, fail, False

    def read(self, *args):
        if self.fail is not None:
            raise self.fail
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.closed = True
        return False


class _Network:
    """urlopen against fixed responses per URL; every response it handed out."""

    def __init__(self, monkeypatch, routes: dict):
        self.routes, self.served = routes, []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, req, timeout=None):
        url = getattr(req, "full_url", req)
        response = self.routes[url]()
        self.served.append((url, response))
        return response

    def closed(self) -> list[tuple[str, bool]]:
        return [(url, r.closed) for url, r in self.served]


def _zip(members: dict[str, bytes], corrupt: bytes | None = None) -> bytes:
    """A stored (uncompressed) zip; `corrupt` is overwritten in place so the
    member holding it fails its CRC when read, as a damaged download does."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    data = buf.getvalue()
    if corrupt is not None:
        # _require, not assert: the strict xfails that call this admit
        # AssertionError, and a marker that is not unique is a broken fixture.
        _require(data.count(corrupt) == 1, f"{corrupt!r} occurs once in the zip")
        data = data.replace(corrupt, b"X" * len(corrupt))
    return data


LIBRARY_ZIP = {
    "ldraw/LDConfig.ldr": b"0 cfg\n",
    "ldraw/parts/3001.dat": b"0 Brick  2 x  4\n",
    "ldraw/parts/3002.dat": b"0 Brick  2 x  3 DAMAGED-IN-TRANSIT\n",
}
LIBRARY_TREE = ["LDConfig.ldr", "parts", "parts/3001.dat", "parts/3002.dat"]

API = setup_cli.IMPORTLDRAW_LATEST_API
ASSET = "https://downloads.invalid/importldraw-1.2.zip"
RELEASE = json.dumps(
    {"assets": [{"name": "importldraw-1.2.zip", "browser_download_url": ASSET}]}
).encode()
ADDON_ZIP = {
    "importldraw/__init__.py": b"bl_info = {}\n",
    "importldraw/loadldraw/loadldraw.py": b"# DAMAGED-IN-TRANSIT\n",
}
ADDON_TREE = [
    "io_scene_importldraw",
    "io_scene_importldraw/__init__.py",
    "io_scene_importldraw/loadldraw",
    "io_scene_importldraw/loadldraw/loadldraw.py",
]


def test_every_library_download_is_closed_whether_it_reads_or_fails(
    monkeypatch, tmp_path
):
    url = setup_cli.LDRAW_LIBRARY_URL
    net = _Network(monkeypatch, {url: lambda: _Response(_zip(LIBRARY_ZIP))})
    good = tmp_path / "good"
    outcome, warned, fds = _watched(lambda: setup_cli.install_ldraw_library(good))
    assert (outcome, warned, fds, net.closed()) == (
        ("returned", True),
        [],
        0,
        [(url, True)],
    )
    assert _tree(good) == LIBRARY_TREE

    net = _Network(
        monkeypatch,
        {url: lambda: _Response(fail=ConnectionResetError(errno.ECONNRESET, "reset"))},
    )
    bad = tmp_path / "bad"
    outcome, warned, fds = _watched(lambda: setup_cli.install_ldraw_library(bad))
    assert (outcome, warned, fds, net.closed()) == (
        ("returned", False),
        [],
        0,
        [(url, True)],
    )
    assert _tree(bad) == []


def test_every_addon_download_is_closed_whether_it_reads_or_fails(
    monkeypatch, tmp_path
):
    routes = {
        API: lambda: _Response(RELEASE),
        ASSET: lambda: _Response(_zip(ADDON_ZIP)),
    }
    net = _Network(monkeypatch, routes)
    addons = tmp_path / "good" / "scripts" / "addons"
    outcome, warned, fds = _watched(
        lambda: setup_cli.install_importldraw_addon([addons])
    )
    assert (outcome, warned, fds, net.closed()) == (
        ("returned", True),
        [],
        0,
        [(API, True), (ASSET, True)],
    )
    assert _tree(addons) == ADDON_TREE

    for failing, expected in (
        (API, [(API, True)]),
        (ASSET, [(API, True), (ASSET, True)]),
    ):
        broken = dict(routes)
        broken[failing] = lambda: _Response(fail=TimeoutError("timed out"))
        net = _Network(monkeypatch, broken)
        addons = tmp_path / failing.rsplit("/", 1)[1] / "scripts" / "addons"
        outcome, warned, fds = _watched(
            lambda addons=addons: setup_cli.install_importldraw_addon([addons])
        )
        assert (outcome, warned, fds, net.closed()) == (
            ("returned", False),
            [],
            0,
            expected,
        )
        assert not addons.exists()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "setup_cli.install_ldraw_library leaves a half-extracted library when "
        "extraction fails, and the next run skips it as already present"
    ),
)
def test_a_library_extraction_that_fails_midway_is_not_taken_for_a_library(
    monkeypatch, tmp_path, capsys
):
    url = setup_cli.LDRAW_LIBRARY_URL
    _Network(monkeypatch, {url: lambda: _Response(_zip(LIBRARY_ZIP))})
    good = tmp_path / "good"
    _require(setup_cli.install_ldraw_library(good) is True, "a whole archive installs")
    _require(_tree(good) == LIBRARY_TREE, f"the whole library, got {_tree(good)}")

    damaged = _zip(LIBRARY_ZIP, corrupt=b"DAMAGED-IN-TRANSIT")
    net = _Network(monkeypatch, {url: lambda: _Response(damaged)})
    lib = tmp_path / "lib"
    capsys.readouterr()
    first = setup_cli.install_ldraw_library(lib)
    _require(first is False, "a damaged archive is refused")
    _require(
        "refusing the downloaded archive: Bad CRC-32 for file 'ldraw/parts/3002.dat'"
        in capsys.readouterr().out,
        "the refusal names the damaged member",
    )

    second = setup_cli.install_ldraw_library(lib)
    # Today: (True, True, 1) - parts/ holds 3001.dat and an EMPTY 3002.dat,
    # and the re-run logs "library already present ... skipping" and succeeds.
    assert (setup_cli.ldraw_library_present(lib), second, len(net.served)) == (
        False,
        False,
        2,
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "setup_cli.install_importldraw_addon leaves a half-written addon when "
        "extraction fails, and the next run skips it as already installed"
    ),
)
def test_an_addon_extraction_that_fails_midway_is_not_taken_for_an_addon(
    monkeypatch, tmp_path, capsys
):
    routes = {
        API: lambda: _Response(RELEASE),
        ASSET: lambda: _Response(_zip(ADDON_ZIP)),
    }
    _Network(monkeypatch, routes)
    good = tmp_path / "good" / "scripts" / "addons"
    _require(setup_cli.install_importldraw_addon([good]) is True, "a whole addon")
    _require(_tree(good) == ADDON_TREE, f"the whole addon, got {_tree(good)}")

    damaged = _zip(ADDON_ZIP, corrupt=b"DAMAGED-IN-TRANSIT")
    net = _Network(monkeypatch, {API: routes[API], ASSET: lambda: _Response(damaged)})
    addons = tmp_path / "addons"
    capsys.readouterr()
    first = setup_cli.install_importldraw_addon([addons])
    _require(first is False, "a damaged addon archive is refused")
    _require(
        "refusing the downloaded archive: Bad CRC-32 for file "
        "'importldraw/loadldraw/loadldraw.py'" in capsys.readouterr().out,
        "the refusal names the damaged member",
    )

    second = setup_cli.install_importldraw_addon([addons])
    # Today: (True, True, 2) - __init__.py and an EMPTY loadldraw.py are left,
    # and the re-run logs "already installed ... skipping" and succeeds.
    assert (
        (addons / "io_scene_importldraw").is_dir(),
        second,
        len(net.served),
    ) == (False, False, 4)


# ----------------------------------------------------- the query tools


def test_search_parts_closes_its_listing_and_part_files_even_when_a_read_fails(
    monkeypatch,
):
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    expected = {
        "query": "brick",
        "total_matches": 3,
        "truncated": False,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3002.dat", "description": "Brick  2 x  3"},
            {"part": "3004.dat", "description": "Brick  1 x  2"},
        ],
    }
    for _ in range(3):  # a repeat search re-reads nothing and grows nothing
        outcome, warned, fds = _watched(lambda: bom.search_parts("brick", LIBRARY))
        assert (outcome, warned, fds) == (("returned", expected), [], 0)
        assert sorted(Path(p).name for p in bom._HEADER_CACHE) == [
            "3001.dat",
            "3002.dat",
            "3004.dat",
        ]

    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    real = bom._header_description
    reads = []

    def second_read_fails(part_file):
        reads.append(part_file.name)
        if len(reads) == 2:
            raise OSError(errno.EIO, "Input/output error")
        return real(part_file)

    monkeypatch.setattr(bom, "_header_description", second_read_fails)
    outcome, warned, fds = _watched(lambda: bom.search_parts("brick", LIBRARY))
    assert (outcome, warned, fds, len(reads)) == (
        ("raised", OSError, "[Errno 5] Input/output error"),
        [],
        0,
        2,
    )


def test_bill_of_materials_closes_every_model_and_part_file_it_reads(tmp_path):
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "sub.ldr").write_text("1 16 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    main = folder / "main.ldr"
    main.write_text(
        "1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n"
    )
    row = {
        "part": "3001.dat",
        "description": "Brick  2 x  4",
        "in_library": True,
        "color_code": 4,
        "color_name": "Red",
        "color_rgb": "#B40000",
        "color_known": True,
        "quantity": 2,
    }
    outcome, warned, fds = _watched(
        lambda: bom.bill_of_materials(path=main, library=LIBRARY)
    )
    assert (outcome, warned, fds) == (
        (
            "returned",
            {
                "model": "main.ldr",
                "library": str(LIBRARY),
                "rows": [row],
                "total_parts": 2,
                "unknown_color_codes": [],
                "parts_not_in_library": [],
            },
        ),
        [],
        0,
    )

    (folder / "sub.ldr").write_bytes(b"1 16 0 0 0 1 0 0 0 1 0 0 0 1 \xff.dat\n")
    outcome, warned, fds = _watched(
        lambda: bom.bill_of_materials(path=main, library=LIBRARY)
    )
    kind, error_type, text = outcome
    assert (kind, error_type, warned, fds) == ("raised", bom.LDrawModelError, [], 0)
    assert text == (
        f"{folder.resolve() / 'sub.ldr'} is not UTF-8 text: 'utf-8' codec can't "
        "decode byte 0xff in position 29: invalid start byte"
    )
