"""Cancellation audit, 2026-12-15: what is left running, or left on disk, when
an operation is stopped part-way.

Paths covered: a render cancelled by the MCP client, timed out, interrupted by
KeyboardInterrupt, or ended by Blender being killed; a setup download that
times out or is interrupted; an extraction interrupted by KeyboardInterrupt or
a full disk, and the next run of the same installer; a part index interrupted
while its header cache fills.

Every Blender here is a real executable run by the real `subprocess.run` (a
Python stand-in, sometimes behind a shell wrapper); the MCP test drives the
real server over the real stdio transport. Every network call goes to a spy
that serves from memory. Every install target, HOME and temp folder is under
`tmp_path`: no real Blender configuration or library is touched.

Each stand-in that blocks waits for a release file and exits by itself after
`STAND_IN_LIFETIME` seconds, so a test that fails cannot leak a process for
longer than that.
"""

import asyncio
import errno
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path

import pytest

from ldraw_mcp import bom, render, setup_cli

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
WELL_FORMED = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}'
STAND_IN_LIFETIME = 120
# How long a process that should already be dead is given to be reaped. Only
# the failing (buggy) side of a check ever waits this long.
GRACE = 5.0

# Writes its pid to plan["started"], waits for plan["release"] to exist, then
# renders like blender_script.py: one view per azimuth and one report line.
STAND_IN = """\
import json, os, shutil, sys, time
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
Path(plan["started"]).write_text(str(os.getpid()))
deadline = time.monotonic() + plan["lifetime"]
while not Path(plan["release"]).exists():
    if time.monotonic() > deadline:
        sys.exit(3)
    time.sleep(0.02)
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
print(plan["report"], flush=True)
"""


class StandIn:
    """A real `blender` executable in `folder` that blocks until released."""

    def __init__(self, folder: Path, *, wrapper: bool = False):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.started = folder / "started.pid"
        self.release = folder / "release"
        script = folder / ("real-blender.py" if wrapper else "blender")
        script.write_text(f"#!{sys.executable}\n" + STAND_IN)
        script.chmod(0o755)
        script.with_suffix(".json").write_text(
            json.dumps(
                {
                    "started": str(self.started),
                    "release": str(self.release),
                    "lifetime": STAND_IN_LIFETIME,
                    "view": str(VIEW),
                    "report": WELL_FORMED,
                }
            )
        )
        self.wrapper_pid = folder / "wrapper.pid"
        if wrapper:
            # A launcher that forks Blender rather than exec'ing it, as a
            # shell wrapper without `exec` does.
            self.path = folder / "blender"
            self.path.write_text(
                "#!/bin/sh\n"
                f'echo $$ > "{self.wrapper_pid}"\n'
                f'"{script}" "$@" &\n'
                "wait $!\n"
            )
            self.path.chmod(0o755)
        else:
            self.path = script

    def fresh_run(self, released: bool) -> None:
        self.started.unlink(missing_ok=True)
        self.release.unlink(missing_ok=True)
        if released:
            self.release.touch()

    def wait_started(self) -> int:
        deadline = time.monotonic() + STAND_IN_LIFETIME
        while not (self.started.exists() and self.started.read_text()):
            assert time.monotonic() < deadline, "the stand-in Blender never started"
            time.sleep(0.02)
        return int(self.started.read_text())


def _alive(pid: int) -> bool:
    """True while `pid` runs; a zombie waiting to be reaped is dead."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state != "Z"


def _dead_within_grace(pid: int) -> bool:
    deadline = time.monotonic() + GRACE
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


@pytest.fixture
def renderer(tmp_path, monkeypatch):
    """The fixture library, an isolated temp folder (so a leaked temporary
    directory is visible) and no inherited render switches."""
    temp = tmp_path / "tmp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    model = tmp_path / "model.ldr"
    model.write_text(BRICK)
    return {"temp": temp, "model": model}


# --------------------------------------------------------------------------
# render: timeout, KeyboardInterrupt, a killed Blender
# --------------------------------------------------------------------------


def test_a_timed_out_render_kills_blender_and_removes_its_temp_folder(
    renderer, tmp_path, monkeypatch
):
    blender = StandIn(tmp_path / "bin")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender.path))
    out = tmp_path / "out.png"

    # Positive control: released, the same Blender renders.
    blender.fresh_run(released=True)
    result = render.render_ldraw_report(str(renderer["model"]), str(out), azimuths=[0])
    assert result == render.RenderResult(str(out), ())
    assert out.is_file()
    out.unlink()

    blender.fresh_run(released=False)
    try:
        with pytest.raises(render.LDrawRenderError) as caught:
            render.render_ldraw_report(
                str(renderer["model"]), str(out), azimuths=[0], timeout=2
            )
        # Judged before the release: released, a Blender nobody killed would
        # exit by itself and pass.
        killed = _dead_within_grace(blender.wait_started())
    finally:
        blender.release.touch()
    assert str(caught.value) == "blender render timed out after 2s"
    assert killed is True
    assert os.listdir(renderer["temp"]) == []
    assert out.exists() is False


@pytest.mark.xfail(
    strict=True,
    reason="render timeout kills only the direct child; a Blender launched by a "
    "wrapper keeps rendering after LDrawRenderError",
)
def test_a_timed_out_render_stops_a_blender_that_its_launcher_forked(
    renderer, tmp_path, monkeypatch
):
    blender = StandIn(tmp_path / "bin", wrapper=True)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender.path))
    out = tmp_path / "out.png"

    # Positive control: through the same wrapper, a released Blender renders.
    blender.fresh_run(released=True)
    result = render.render_ldraw_report(str(renderer["model"]), str(out), azimuths=[0])
    assert result == render.RenderResult(str(out), ())

    blender.fresh_run(released=False)
    try:
        with pytest.raises(render.LDrawRenderError) as caught:
            render.render_ldraw_report(
                str(renderer["model"]), str(out), azimuths=[0], timeout=2
            )
        forked = blender.wait_started()
        assert str(caught.value) == "blender render timed out after 2s"
        assert _alive(int(blender.wrapper_pid.read_text())) is False
        # The bug: the Blender the wrapper forked is still rendering.
        assert _dead_within_grace(forked) is True
    finally:
        blender.release.touch()


def test_keyboard_interrupt_mid_render_propagates_and_leaves_nothing_running(
    renderer, tmp_path, monkeypatch
):
    blender = StandIn(tmp_path / "bin")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender.path))
    out = tmp_path / "out.png"

    def interrupt(signum, frame):
        raise KeyboardInterrupt

    # SIGUSR1 stands in for Ctrl-C: it reaches only this process (a terminal's
    # SIGINT would also reach Blender, hiding whether the render killed it).
    previous = signal.signal(signal.SIGUSR1, interrupt)
    try:
        blender.fresh_run(released=False)
        pids = []

        def press_ctrl_c_once_blender_runs():
            pids.append(blender.wait_started())
            os.kill(os.getpid(), signal.SIGUSR1)

        presser = threading.Thread(target=press_ctrl_c_once_blender_runs)
        presser.start()
        try:
            # KeyboardInterrupt itself, not wrapped as LDrawRenderError: the
            # caller asked to stop, the render did not fail.
            with pytest.raises(KeyboardInterrupt):
                render.render_ldraw_report(
                    str(renderer["model"]), str(out), azimuths=[0]
                )
            presser.join()
            # subprocess.run sends SIGKILL on KeyboardInterrupt but, by
            # design, does not wait for it; the child may take a moment to
            # die. Judged before the release, for the reason given above.
            (pid,) = pids
            killed = _dead_within_grace(pid)
        finally:
            presser.join()
            blender.release.touch()
    finally:
        signal.signal(signal.SIGUSR1, previous)
    assert killed is True
    assert os.listdir(renderer["temp"]) == []
    assert out.exists() is False

    # Positive control: the next render in the same process works.
    blender.fresh_run(released=True)
    result = render.render_ldraw_report(str(renderer["model"]), str(out), azimuths=[0])
    assert result == render.RenderResult(str(out), ())
    assert os.listdir(renderer["temp"]) == []


KILLED_AFTER_ONE_VIEW = """\
import os, shutil, signal, sys
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
shutil.copyfile({view!r}, out + "_0.png")
print("Fra:1 rendering view 1", flush=True)
print({report!r}, flush=True)
if len([a for a in args if a.startswith("--azimuths=")][0].split(",")) > 1:
    os.kill(os.getpid(), signal.SIGKILL)
shutil.copyfile({view!r}, out + "_1.png")
"""


def test_a_blender_killed_mid_render_is_reported_with_its_signal(
    renderer, tmp_path, monkeypatch
):
    # The OOM killer's SIGKILL after the first of two views: the report line
    # was printed, so only the exit status and the missing view tell.
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir()
    program.write_text(
        f"#!{sys.executable}\n"
        + KILLED_AFTER_ONE_VIEW.format(view=str(VIEW), report=WELL_FORMED)
    )
    program.chmod(0o755)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(program))
    out = tmp_path / "out.png"

    with pytest.raises(render.LDrawRenderError) as caught:
        render.render_ldraw_report(str(renderer["model"]), str(out), azimuths=[0, 90])
    assert str(caught.value) == (
        f"blender render failed (exit {-signal.SIGKILL}, missing 1 view(s)):\n"
        f"Fra:1 rendering view 1\n{WELL_FORMED}"
    )
    assert out.exists() is False
    assert os.listdir(renderer["temp"]) == []

    # Positive control: the same program, not killed, renders.
    result = render.render_ldraw_report(str(renderer["model"]), str(out), azimuths=[0])
    assert result == render.RenderResult(str(out), ())


# --------------------------------------------------------------------------
# MCP: a request the client cancels
# --------------------------------------------------------------------------


def _stdio_server(tmp_path: Path, blender: Path):
    from mcp.client.stdio import StdioServerParameters

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "ldraw_mcp.server"],
        env={
            "HOME": str(home),
            "LDRAW_MCP_BLENDER": str(blender),
            "LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY),
        },
    )


@pytest.mark.xfail(
    strict=True,
    reason="a render the MCP client cancels keeps Blender running until it "
    "finishes (up to 600 s): the sync tool runs in an uncancellable thread",
)
def test_a_render_the_client_cancels_stops_blender(tmp_path):
    import anyio
    from mcp.client import Client

    blender = StandIn(tmp_path / "bin")
    params = _stdio_server(tmp_path, blender.path)
    args = {"ldr": BRICK, "azimuths": "0"}

    async def go():
        async with Client(params) as client:
            # Positive control: over the same connection, a call that is not
            # cancelled returns the picture.
            blender.fresh_run(released=True)
            done = await client.call_tool("render_ldraw_text", args)
            assert (done.is_error, [b.type for b in done.content]) == (False, ["image"])

            blender.fresh_run(released=False)
            try:
                with anyio.CancelScope() as scope:
                    async with anyio.create_task_group() as tg:

                        async def cancel_once_blender_runs():
                            while not blender.started.exists():
                                await anyio.sleep(0.02)
                            scope.cancel()

                        tg.start_soon(cancel_once_blender_runs)
                        await client.call_tool("render_ldraw_text", args)
                assert scope.cancelled_caught
                pid = blender.wait_started()
                # The bug: the cancelled render's Blender keeps running.
                return await anyio.to_thread.run_sync(_dead_within_grace, pid)
            finally:
                blender.release.touch()

    assert asyncio.run(go()) is True


# --------------------------------------------------------------------------
# setup: timeouts, interrupted downloads, interrupted extraction
# --------------------------------------------------------------------------

LIBRARY_URL = setup_cli.LDRAW_LIBRARY_URL
API = setup_cli.IMPORTLDRAW_LATEST_API
ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/il.zip"
RELEASE = json.dumps(
    {"assets": [{"name": "il.zip", "browser_download_url": ASSET}]}
).encode()
LIBRARY_MANUAL_STEP = (
    "[ldraw] manual step: download complete.zip from\n"
    f"          {LIBRARY_URL}\n"
    "        and unzip it so that {dir}/parts/ exists.\n"
)
ADDON_MANUAL_STEP = (
    f"[addon] manual step: download the addon zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
    "          and install via Blender > Preferences > Add-ons > Install.\n"
)

# name -> content, in archive order. parts/ comes before p/ and a second part,
# as in complete.zip, so an interruption after the first part leaves parts/.
LIBRARY_MEMBERS = {
    "ldraw/LDConfig.ldr": b"0 LDraw.org Configuration File\n",
    "ldraw/parts/3001.dat": b"0 Brick  2 x  4\n",
    "ldraw/parts/3002.dat": b"0 Brick  2 x  3\n",
    "ldraw/p/stud.dat": b"0 Stud\n",
}
LIBRARY_TREE = {
    name.removeprefix("ldraw/"): data for name, data in LIBRARY_MEMBERS.items()
}
ADDON_MEMBERS = {
    "ImportLDraw-1/__init__.py": b"bl_info = {}\n",
    "ImportLDraw-1/importldraw.py": b"# operator\n",
    "ImportLDraw-1/loadldraw/loadldraw.py": b"# loader\n",
}
ADDON_TREE = {
    name.removeprefix("ImportLDraw-1/"): data for name, data in ADDON_MEMBERS.items()
}


def _zip(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _files(root: Path) -> dict:
    """{relative name: bytes} of every file under `root`."""
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class Network:
    """Every urlopen answered from memory: the release JSON for the API, an
    archive for anything else, or `fail` raised. Records each URL asked for."""

    def __init__(self, monkeypatch, archive: bytes):
        self.archive = archive
        self.fail: BaseException | None = None
        self.urls: list[str] = []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, request, timeout=None):
        url = getattr(request, "full_url", request)
        self.urls.append(url)
        if self.fail is not None:
            raise self.fail
        return io.BytesIO(RELEASE if url == API else self.archive)


def _interrupt_the_nth_member_read(monkeypatch, n: int, error: BaseException):
    """Make the `n`th ZipFile.open (1-based) raise `error`, once."""
    real_open = zipfile.ZipFile.open
    count = [0]

    def open_(self, *args, **kwargs):
        count[0] += 1
        if count[0] == n:
            raise error
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", open_)
    return lambda: monkeypatch.setattr(zipfile.ZipFile, "open", real_open)


def test_a_library_download_that_times_out_is_a_manual_step_and_a_rerun_installs(
    tmp_path, monkeypatch, capsys
):
    ldraw = tmp_path / "ldraw"
    net = Network(monkeypatch, _zip(LIBRARY_MEMBERS))
    net.fail = TimeoutError("The read operation timed out")

    assert setup_cli.install_ldraw_library(ldraw) is False
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] download FAILED: The read operation timed out\n"
        + LIBRARY_MANUAL_STEP.format(dir=ldraw)
    )
    assert _files(ldraw) == {}

    # Positive control: nothing the timeout left makes the rerun skip.
    net.fail = None
    assert setup_cli.install_ldraw_library(ldraw) is True
    assert _files(ldraw) == LIBRARY_TREE
    assert net.urls == [LIBRARY_URL, LIBRARY_URL]


def test_keyboard_interrupt_during_the_library_download_is_not_swallowed(
    tmp_path, monkeypatch, capsys
):
    ldraw = tmp_path / "ldraw"
    net = Network(monkeypatch, _zip(LIBRARY_MEMBERS))
    net.fail = KeyboardInterrupt()

    # `except Exception` around the download must not turn Ctrl-C into
    # "download FAILED" and carry on to the addon step.
    with pytest.raises(KeyboardInterrupt):
        setup_cli.install_ldraw_library(ldraw)
    assert capsys.readouterr().out == f"[ldraw] downloading {LIBRARY_URL} ...\n"
    assert _files(ldraw) == {}
    assert setup_cli.ldraw_library_present(ldraw) is False

    # Positive control: the rerun downloads and installs the whole library.
    net.fail = None
    assert setup_cli.install_ldraw_library(ldraw) is True
    assert _files(ldraw) == LIBRARY_TREE


def test_an_addon_query_that_times_out_is_a_manual_step_and_writes_nothing(
    tmp_path, monkeypatch, capsys
):
    addons = tmp_path / "blender" / "4.2" / "scripts" / "addons"
    net = Network(monkeypatch, _zip(ADDON_MEMBERS))
    net.fail = TimeoutError("timed out")

    assert setup_cli.install_importldraw_addon([addons]) is False
    assert capsys.readouterr().out == (
        f"[addon] querying {API} ...\n"
        "[addon] could not query GitHub release: timed out\n" + ADDON_MANUAL_STEP
    )
    assert addons.exists() is False

    # Positive control: the rerun installs the whole package.
    net.fail = None
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert _files(addons / "io_scene_importldraw") == ADDON_TREE
    assert net.urls == [API, API, ASSET]


INTERRUPTIONS = [
    pytest.param(KeyboardInterrupt(), id="ctrl-c"),
    pytest.param(OSError(errno.ENOSPC, "No space left on device"), id="disk-full"),
]


def _run_interrupted(call, error):
    """Run `call`, which the injected `error` stops part-way. Ctrl-C leaves
    the call; a full disk is caught by the installer, which returns False."""
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            call()
    else:
        assert call() is False


@pytest.mark.xfail(
    strict=True,
    reason="install_ldraw_library interrupted after parts/ exists: the rerun "
    "reports 'already present' and never completes the library",
)
@pytest.mark.parametrize("error", INTERRUPTIONS)
def test_a_library_install_interrupted_mid_extraction_is_completed_by_the_rerun(
    tmp_path, monkeypatch, capsys, error
):
    net = Network(monkeypatch, _zip(LIBRARY_MEMBERS))

    # Positive control: uninterrupted, the whole library lands, and a rerun
    # over a complete library skips the download.
    whole = tmp_path / "whole"
    assert setup_cli.install_ldraw_library(whole) is True
    assert _files(whole) == LIBRARY_TREE
    assert setup_cli.install_ldraw_library(whole) is True
    assert net.urls == [LIBRARY_URL]

    ldraw = tmp_path / "ldraw"
    restore = _interrupt_the_nth_member_read(monkeypatch, 3, error)
    _run_interrupted(lambda: setup_cli.install_ldraw_library(ldraw), error)
    restore()
    # Interrupted after LDConfig.ldr and the first part: parts/ exists.
    assert _files(ldraw) == {
        "LDConfig.ldr": LIBRARY_MEMBERS["ldraw/LDConfig.ldr"],
        "parts/3001.dat": LIBRARY_MEMBERS["ldraw/parts/3001.dat"],
    }
    capsys.readouterr()

    rerun = setup_cli.install_ldraw_library(ldraw)
    # The bug: "[ldraw] library already present at ... — skipping", True, and
    # parts/3002.dat and p/stud.dat are never installed.
    assert (rerun, _files(ldraw)) == (True, LIBRARY_TREE)


@pytest.mark.xfail(
    strict=True,
    reason="install_importldraw_addon interrupted mid-copy: the rerun sees the "
    "io_scene_importldraw folder, reports 'already installed' and never completes it",
)
@pytest.mark.parametrize("error", INTERRUPTIONS)
def test_an_addon_install_interrupted_mid_copy_is_completed_by_the_rerun(
    tmp_path, monkeypatch, capsys, error
):
    net = Network(monkeypatch, _zip(ADDON_MEMBERS))

    # Positive control: uninterrupted, the whole package lands, and a rerun
    # over it skips the download.
    whole = tmp_path / "whole" / "addons"
    assert setup_cli.install_importldraw_addon([whole]) is True
    assert _files(whole / "io_scene_importldraw") == ADDON_TREE
    assert setup_cli.install_importldraw_addon([whole]) is True
    assert net.urls == [API, ASSET]

    addons = tmp_path / "blender" / "4.2" / "scripts" / "addons"
    restore = _interrupt_the_nth_member_read(monkeypatch, 2, error)
    _run_interrupted(lambda: setup_cli.install_importldraw_addon([addons]), error)
    restore()
    dest = addons / "io_scene_importldraw"
    assert _files(dest) == {"__init__.py": ADDON_MEMBERS["ImportLDraw-1/__init__.py"]}
    capsys.readouterr()

    rerun = setup_cli.install_importldraw_addon([addons])
    # The bug: "[addon] io_scene_importldraw already installed in: ... —
    # skipping", True, with importldraw.py and loadldraw/ never installed.
    assert (rerun, _files(dest)) == (True, ADDON_TREE)


@pytest.mark.xfail(
    strict=True,
    reason="install_importldraw_addon interrupted between two Blender versions: "
    "the rerun skips because ANY folder has the addon, so the second never gets it",
)
@pytest.mark.parametrize("error", INTERRUPTIONS)
def test_an_addon_install_interrupted_before_the_second_blender_reaches_it_on_rerun(
    tmp_path, monkeypatch, capsys, error
):
    Network(monkeypatch, _zip(ADDON_MEMBERS))
    first = tmp_path / "blender" / "4.1" / "scripts" / "addons"
    second = tmp_path / "blender" / "4.2" / "scripts" / "addons"

    # Interrupted on the first file written into the second folder.
    restore = _interrupt_the_nth_member_read(monkeypatch, len(ADDON_MEMBERS) + 1, error)
    _run_interrupted(
        lambda: setup_cli.install_importldraw_addon([first, second]), error
    )
    restore()
    # Positive control: the first folder was installed whole.
    assert _files(first / "io_scene_importldraw") == ADDON_TREE
    assert _files(second) == {}
    capsys.readouterr()

    rerun = setup_cli.install_importldraw_addon([first, second])
    # The bug: True, "already installed in: <first> — skipping", and <second>
    # stays empty.
    assert (rerun, _files(second / "io_scene_importldraw")) == (True, ADDON_TREE)


def test_main_exits_1_after_a_timed_out_library_download_and_still_installs_the_addon(
    tmp_path, monkeypatch, capsys
):
    home = tmp_path / "home"
    addons = home / ".config" / "blender" / "4.2" / "scripts" / "addons"
    addons.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    archives = {LIBRARY_URL: _zip(LIBRARY_MEMBERS), ASSET: _zip(ADDON_MEMBERS)}
    urls = []
    library_times_out = [True]

    def urlopen(request, timeout=None):
        url = getattr(request, "full_url", request)
        urls.append(url)
        if url == LIBRARY_URL and library_times_out[0]:
            raise TimeoutError("The read operation timed out")
        return io.BytesIO(RELEASE if url == API else archives[url])

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup"])

    with pytest.raises(SystemExit) as caught:
        setup_cli.main()
    assert caught.value.code == 1
    out = capsys.readouterr().out
    assert out.endswith(
        "Setup finished with warnings — see messages above for manual steps.\n"
    )
    assert urls == [LIBRARY_URL, API, ASSET]
    assert _files(addons / "io_scene_importldraw") == ADDON_TREE
    assert (home / ".ldraw" / "parts").exists() is False

    # Positive control: with the library reachable, the same run succeeds and
    # downloads only the library (the addon is already there).
    library_times_out[0] = False
    urls.clear()
    setup_cli.main()
    assert capsys.readouterr().out.startswith(
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
    )
    assert urls == [LIBRARY_URL]
    assert _files(home / ".ldraw") == LIBRARY_TREE


# --------------------------------------------------------------------------
# bom: the part index's header cache under interruption
# --------------------------------------------------------------------------


def test_a_part_search_interrupted_while_reading_headers_leaves_no_wrong_cache(
    tmp_path, monkeypatch
):
    library = tmp_path / "library"
    shutil.copytree(FIXTURE_LIBRARY, library)
    parts = library / "parts"
    (parts / "9001.dat").write_text("0 Plate  1 x  1\n")
    (parts / "9002.dat").write_text("0 Plate  1 x  2\n")
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    expected = sorted(
        (p.name.lower(), bom._header_description(p)) for p in parts.glob("*.dat")
    )
    assert len(expected) >= 3

    real = bom._header_description
    reads = []

    def interrupted_on_the_second_header(path):
        reads.append(path)
        if len(reads) == 2:
            raise KeyboardInterrupt
        return real(path)

    monkeypatch.setattr(bom, "_header_description", interrupted_on_the_second_header)
    with pytest.raises(KeyboardInterrupt):
        bom.search_parts("plate", library)
    # Only the header read whole before the interrupt was cached.
    assert len(bom._HEADER_CACHE) == 1

    # Positive control: the next search reads every header the interrupt
    # skipped, no more, and answers as a search with a cold cache does.
    reads.clear()
    monkeypatch.setattr(
        bom, "_header_description", lambda p: (reads.append(p), real(p))[1]
    )
    assert bom._part_index(parts) == expected
    assert len(reads) == len(expected) - 1
    assert bom.search_parts("plate", library) == {
        "query": "plate",
        "total_matches": 2,
        "truncated": False,
        "parts": [
            {"part": "9001.dat", "description": "Plate  1 x  1"},
            {"part": "9002.dat", "description": "Plate  1 x  2"},
        ],
    }
