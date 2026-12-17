"""Concurrency and re-entrancy audit: parallel tool calls, shared caches,
interrupted runs and the retry that follows them.

The MCP server runs every tool (they are all plain `def`) on a worker thread
(`anyio.to_thread.run_sync` in mcp 2.x), so two calls from one client really
do run at once and share every module-level cache in `bom`. `ldraw-mcp-setup`
writes the library and the add-on in place, file by file, and decides on its
next run whether to skip by looking at what is on disk.

Nothing here leaves the process: `urlopen` is replaced by a spy that serves
archives from memory, Blender is replaced at `subprocess.run`, and every path
written is under `tmp_path`. No Blender install is touched.

The tests marked xfail(strict=True) reproduce bugs in the current code; each
also holds a positive control that passes today, so a strict xfail can only
flip to XPASS when the bug itself is fixed.
"""

import asyncio
import base64
import errno
import io
import json
import os
import subprocess
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from mcp.client import Client
from PIL import Image

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

# A barrier is how a test knows the calls overlap: it only opens once every
# party is inside the code under test at the same time. The timeout is a
# deadlock guard (the calls were serialised), not a wait for anything.
OVERLAP_TIMEOUT_S = 30

LIBRARY_URL = setup_cli.LDRAW_LIBRARY_URL
API_URL = setup_cli.IMPORTLDRAW_LATEST_API
ASSET_URL = "https://example.invalid/ImportLDraw-1.2.zip"

BRICK = b"0 Brick  2 x  4\n"
CONFIG = b"0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333\n"


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def _zip(members):
    """An archive of `members` (name -> bytes), written in the order given."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _tree(root):
    """Every path under `root`: a directory as "rel/" -> None, a file as "rel" -> bytes."""
    tree = {}
    for path in sorted(Path(root).rglob("*")):
        rel = path.relative_to(root).as_posix()
        tree[rel + "/" if path.is_dir() else rel] = (
            None if path.is_dir() else path.read_bytes()
        )
    return tree


class _Net:
    """`urlopen` for setup_cli: serves `routes` (url -> bytes) and records each URL."""

    def __init__(self, monkeypatch, routes):
        self.routes = routes
        self.urls = []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self.urlopen)

    def urlopen(self, req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        self.urls.append(url)
        return io.BytesIO(self.routes[url])


class _FailingWrite:
    """`open` for setup_cli: the `fail_at`-th file opened for writing raises
    `exc` (ENOSPC, Ctrl-C); every other open is the real one."""

    def __init__(self, monkeypatch, fail_at, exc):
        self.fail_at, self.exc, self.writes = fail_at, exc, []
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(setup_cli, "open", self, raising=False)

    def __call__(self, file, mode="r", *args, **kwargs):
        if "w" in mode:
            self.writes.append(Path(file))
            if len(self.writes) == self.fail_at:
                raise self.exc
        return open(file, mode, *args, **kwargs)

    def stop(self):
        """The disk is freed / the user runs the command again: real `open`."""
        self.monkeypatch.delattr(setup_cli, "open")


def _disk_full():
    return OSError(errno.ENOSPC, "No space left on device")


def _png(colour, size=(40, 40)):
    """A view with contrast (a white left half), so the blank-frame check passes."""
    im = Image.new("RGB", size, colour)
    im.paste((255, 255, 255), (0, 0, size[0] // 2, size[1]))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _pixel(png_bytes, xy):
    with Image.open(io.BytesIO(png_bytes)) as im:
        return im.convert("RGB").getpixel(xy)


# --------------------------------------------------------------------------
# ldraw-mcp-setup: an interrupted run, then the retry
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="install_ldraw_library treats parts/ existing as a finished install: "
    "a run interrupted mid-extraction is skipped as 'already present' on retry",
)
def test_a_library_install_interrupted_mid_extraction_is_completed_by_the_retry(
    monkeypatch, tmp_path, capsys
):
    archive = _zip({"ldraw/parts/3001.dat": BRICK, "ldraw/LDConfig.ldr": CONFIG})
    full = {"LDConfig.ldr": CONFIG, "parts/": None, "parts/3001.dat": BRICK}
    net = _Net(monkeypatch, {LIBRARY_URL: archive})

    # Positive control: the same archive, uninterrupted, installs both files.
    whole = tmp_path / "whole"
    assert setup_cli.install_ldraw_library(whole) is True
    assert _tree(whole) == full
    capsys.readouterr()

    # The disk fills on the second file: parts/ is written, LDConfig.ldr is not.
    lib = tmp_path / "lib"
    disk = _FailingWrite(monkeypatch, 2, _disk_full())
    assert setup_cli.install_ldraw_library(lib) is False
    assert disk.writes == [lib / "parts" / "3001.dat", lib / "LDConfig.ldr"]
    assert capsys.readouterr().out.splitlines()[2] == (
        "[ldraw] refusing the downloaded archive: [Errno 28] No space left on device"
    )

    # Space freed; the user runs `ldraw-mcp-setup` again, as told to.
    disk.stop()
    retried = setup_cli.install_ldraw_library(lib)
    # Today: "[ldraw] library already present at <lib> — skipping", True, and
    # no LDConfig.ldr, so lookup_color answers "no LDConfig.ldr ... run
    # `ldraw-mcp-setup`" - the command that just skipped.
    assert (retried, _tree(lib)) == (True, full)
    assert net.urls == [LIBRARY_URL, LIBRARY_URL, LIBRARY_URL]


def _addon_routes(archive):
    release = {
        "assets": [{"name": "ImportLDraw-1.2.zip", "browser_download_url": ASSET_URL}]
    }
    return {API_URL: json.dumps(release).encode(), ASSET_URL: archive}


# The real release puts the package one folder down; the loader is written
# before the package's own __init__.py, as zip -r orders them.
ADDON_ZIP = {
    "ImportLDraw-1.2/io_scene_importldraw/loadldraw/loadldraw.py": b"# loader\n",
    "ImportLDraw-1.2/io_scene_importldraw/__init__.py": b"# addon\n",
}
ADDON_TREE = {
    "io_scene_importldraw/": None,
    "io_scene_importldraw/__init__.py": b"# addon\n",
    "io_scene_importldraw/loadldraw/": None,
    "io_scene_importldraw/loadldraw/loadldraw.py": b"# loader\n",
}


@pytest.mark.xfail(
    strict=True,
    reason="install_importldraw_addon treats io_scene_importldraw/ existing as "
    "installed: a run interrupted before __init__.py is skipped on retry",
)
def test_an_addon_install_interrupted_before_init_py_is_completed_by_the_retry(
    monkeypatch, tmp_path, capsys
):
    _Net(monkeypatch, _addon_routes(_zip(ADDON_ZIP)))

    # Positive control: uninterrupted, the whole package lands.
    whole = tmp_path / "4.1" / "addons"
    assert setup_cli.install_importldraw_addon([whole]) is True
    assert _tree(whole) == ADDON_TREE
    capsys.readouterr()

    addons = tmp_path / "4.2" / "addons"
    disk = _FailingWrite(monkeypatch, 2, _disk_full())
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert disk.writes[-1] == addons / "io_scene_importldraw" / "__init__.py"

    disk.stop()
    capsys.readouterr()
    retried = setup_cli.install_importldraw_addon([addons])
    # Today: "already installed ... skipping", True, and a package without
    # __init__.py, which Blender's addon_utils.enable cannot load: every render
    # then fails with "ImportLDraw addon not found".
    assert (retried, _tree(addons)) == (True, ADDON_TREE)


@pytest.mark.xfail(
    strict=True,
    reason="install_importldraw_addon skips EVERY addon dir when any one has the "
    "addon: a run stopped after the first dir never reaches the others",
)
def test_an_addon_install_stopped_between_two_blender_versions_finishes_on_retry(
    monkeypatch, tmp_path, capsys
):
    net = _Net(monkeypatch, _addon_routes(_zip(ADDON_ZIP)))
    first, second = tmp_path / "4.1" / "addons", tmp_path / "4.2" / "addons"
    real_log = setup_cli._log

    def ctrl_c_before_the_second(msg):
        if msg == f"[addon] installing into {second / 'io_scene_importldraw'}":
            raise KeyboardInterrupt
        real_log(msg)

    monkeypatch.setattr(setup_cli, "_log", ctrl_c_before_the_second)
    with pytest.raises(KeyboardInterrupt):
        setup_cli.install_importldraw_addon([first, second])
    monkeypatch.setattr(setup_cli, "_log", real_log)
    # Positive control: the first directory was finished before the stop.
    assert _tree(first) == ADDON_TREE
    assert _tree(second) == {}
    capsys.readouterr()

    retried = setup_cli.install_importldraw_addon([first, second])
    # Today: "already installed in: <4.1> — skipping", True, no download, and
    # Blender 4.2 has no ImportLDraw.
    assert (retried, _tree(second)) == (True, ADDON_TREE)
    assert net.urls == [API_URL, ASSET_URL, API_URL, ASSET_URL]


# --------------------------------------------------------------------------
# bom's caches under a rewrite and under parallel calls
# --------------------------------------------------------------------------


@pytest.fixture
def cold_caches(monkeypatch):
    bom._colours_cached.cache_clear()
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    yield
    bom._colours_cached.cache_clear()


@pytest.mark.xfail(
    strict=True,
    reason="load_colours keys its cache on mtime alone: an LDConfig.ldr rewritten "
    "within one timestamp tick is served stale (size differs, cache ignores it)",
)
def test_an_ldconfig_rewritten_within_one_mtime_tick_is_read_again(
    tmp_path, cold_caches
):
    library = tmp_path / "lib"
    library.mkdir()
    config = library / "LDConfig.ldr"
    tick = 1_700_000_000_000_000_000

    # Positive control: a rewrite that moves the mtime is read again.
    config.write_bytes(b"")
    os.utime(config, ns=(tick - 1, tick - 1))
    assert bom.load_colours(library) == {}
    config.write_bytes(CONFIG)
    os.utime(config, ns=(tick, tick))
    assert bom.load_colours(library)[4]["name"] == "Red"

    # A reader that lands between `ldraw-mcp-setup --force`'s truncate and its
    # write sees an empty file; the write completes in the same timestamp tick
    # (1-2 s on FAT/HFS+/ext3, a jiffy on ext4 without multigrain timestamps).
    other = tmp_path / "other"
    other.mkdir()
    cfg = other / "LDConfig.ldr"
    cfg.write_bytes(b"")
    os.utime(cfg, ns=(tick, tick))
    assert bom.load_colours(other) == {}
    cfg.write_bytes(CONFIG)
    os.utime(cfg, ns=(tick, tick))
    assert cfg.stat().st_size == len(CONFIG)
    # Today: {} until the file next changes - every lookup_color has no
    # matches and every BOM row says color_known: false.
    assert bom.load_colours(other) == {
        4: {
            "code": 4,
            "name": "Red",
            "rgb": "#B40000",
            "edge": "#333333",
            "alpha": None,
            "finish": None,
        }
    }


def _parts_library(root, headers):
    (root / "parts").mkdir(parents=True)
    for name, header in headers.items():
        (root / "parts" / name).write_text(
            f"0 {header}\n1 16 0 0 0 1 0 0 0 1 0 0 0 1 s/x.dat\n"
        )
    return root


def test_parallel_searches_on_a_cold_header_cache_all_get_the_exact_answer(
    tmp_path, cold_caches
):
    headers = {f"{3000 + i}.dat": f"Brick  1 x {i + 1}" for i in range(40)}
    headers["9999.dat"] = "Plate  2 x  2"
    library = _parts_library(tmp_path / "lib", headers)
    gate = threading.Barrier(8, timeout=OVERLAP_TIMEOUT_S)

    def search(query):
        gate.wait()
        return bom.search_parts(query, library, limit=200)

    def bricks(n_matches):
        return [
            {"part": f"{3000 + i}.dat", "description": f"Brick  1 x {i + 1}"}
            for i in range(n_matches)
        ]

    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(search, ["brick 1 x"] * 7 + ["plate 2 x 2"]))
    want_bricks = {
        "query": "brick 1 x",
        "total_matches": 40,
        "truncated": False,
        "parts": bricks(40),
    }
    assert got[:7] == [want_bricks] * 7
    assert got[7] == {
        "query": "plate 2 x 2",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "9999.dat", "description": "Plate  2 x  2"}],
    }
    assert len(bom._HEADER_CACHE) == 41

    # A part rewritten in place between two parallel rounds is seen by every
    # thread of the second round, and the refusal still refuses in parallel.
    renamed = library / "parts" / "9999.dat"
    renamed.write_text("0 Tile  2 x  2 Renamed\n")
    gate = threading.Barrier(4, timeout=OVERLAP_TIMEOUT_S)

    def search_or_refusal(query):
        gate.wait()
        try:
            return bom.search_parts(query, library)
        except ValueError as exc:
            return str(exc)

    with ThreadPoolExecutor(4) as pool:
        again = list(
            pool.map(search_or_refusal, ["renamed", "renamed", "plate 2 x 2", "   "])
        )
    hit = {"part": "9999.dat", "description": "Tile  2 x  2 Renamed"}
    assert again == [
        {"query": "renamed", "total_matches": 1, "truncated": False, "parts": [hit]},
        {"query": "renamed", "total_matches": 1, "truncated": False, "parts": [hit]},
        {"query": "plate 2 x 2", "total_matches": 0, "truncated": False, "parts": []},
        "empty part query; give one or more words from a description",
    ]


# --------------------------------------------------------------------------
# parallel calls through a real MCP client
# --------------------------------------------------------------------------


def _models(n):
    """n inline models, model i: i+1 red 3001 bricks via a sub-model used twice."""
    return [
        "0 FILE main.ldr\n"
        "1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n"
        "1 1 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n"
        "0 FILE sub.ldr\n" + "1 16 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n" * (i + 1)
        for i in range(n)
    ]


CYCLE = (
    "0 FILE a.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 b.ldr\n"
    "0 FILE b.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 a.ldr\n"
)


def test_parallel_bill_of_materials_calls_keep_their_own_models(monkeypatch, tmp_path):
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    models = _models(6)
    entered = threading.Barrier(len(models) + 1, timeout=OVERLAP_TIMEOUT_S)
    real_count = bom._Model.count

    def count_together(self):
        entered.wait()  # every call is inside a model at once, the cycle too
        return real_count(self)

    monkeypatch.setattr(bom._Model, "count", count_together)

    async def go():
        async with Client(server.mcp) as client:
            calls = [client.call_tool("bill_of_materials", {"ldr": m}) for m in models]
            calls.append(client.call_tool("bill_of_materials", {"ldr": CYCLE}))
            return await asyncio.gather(*calls)

    *results, cycle = asyncio.run(go())

    for i, result in enumerate(results):
        assert not result.is_error, result.content
        rows = result.structured_content["rows"]
        assert [(r["part"], r["color_code"], r["quantity"]) for r in rows] == [
            ("3001.dat", 1, i + 1),
            ("3001.dat", 4, i + 1),
        ]
        assert result.structured_content["total_parts"] == 2 * (i + 1)
    # Negative control in the same batch: the cycle is refused with its chain,
    # and did not leak into the six calls beside it.
    assert cycle.is_error
    assert "".join(b.text for b in cycle.content) == (
        "Error executing tool bill_of_materials: "
        "sub-model reference cycle: a.ldr -> b.ldr -> a.ldr"
    )


def test_parallel_render_ldraw_text_calls_each_get_their_own_picture(
    monkeypatch, tmp_path
):
    colours = [(200, 0, 0), (0, 150, 0), (0, 0, 220), (240, 200, 0)]
    texts = [f"0 model {i}\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n" for i in range(4)]
    entered = threading.Barrier(len(texts), timeout=OVERLAP_TIMEOUT_S)
    seen = []

    def fake_report(ldr_path, out, azimuths, resolution, samples):
        model = Path(ldr_path).read_text()
        seen.append((Path(ldr_path).parent, Path(out).parent))
        entered.wait()  # every model file is on disk at once
        # Read again after the others wrote theirs: a shared temp name would
        # show here as another call's model.
        assert Path(ldr_path).read_text() == model
        Path(out).write_bytes(_png(colours[texts.index(model)]))
        missing = ("x.dat",) if model == texts[3] else ()
        return ldraw_render.RenderResult(out, missing)

    monkeypatch.setattr(ldraw_render, "render_ldraw_report", fake_report)

    async def go():
        async with Client(server.mcp) as client:
            calls = [client.call_tool("render_ldraw_text", {"ldr": t}) for t in texts]
            # Refused before any render: not one of the barrier's parties.
            calls.append(
                client.call_tool(
                    "render_ldraw_text", {"ldr": texts[0], "azimuths": "x"}
                )
            )
            return await asyncio.gather(*calls)

    *results, refused = asyncio.run(go())

    for i, result in enumerate(results):
        assert not result.is_error, result.content
        image = result.content[0]
        assert image.mime_type == "image/png"
        assert _pixel(base64.b64decode(image.data), (30, 20)) == colours[i]
    assert [len(r.content) for r in results] == [1, 1, 1, 2]
    assert (
        results[3]
        .content[1]
        .text.startswith("WARNING: 1 file(s) the model references could not be found")
    )
    assert refused.is_error
    assert "".join(b.text for b in refused.content) == (
        "Error executing tool render_ldraw_text: azimuth 'x' is not a number of "
        "degrees; give azimuths as comma-separated degrees, e.g. '-60,120'"
    )
    # Each call had its own model folder and its own output folder, and every
    # one of them is gone once its call returned.
    folders = [p for pair in seen for p in pair]
    assert len(set(folders)) == 8
    assert [p.exists() for p in folders] == [False] * 8


# --------------------------------------------------------------------------
# render_ldraw_report: parallel renders and an interrupted one
# --------------------------------------------------------------------------


def test_parallel_renders_stitch_their_own_views_and_a_timed_out_one_leaves_nothing(
    monkeypatch, tmp_path
):
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/fake/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)

    colours = {"red": (200, 0, 0), "green": (0, 150, 0), "blue": (0, 0, 220)}
    models = {}
    for name in [*colours, "slow"]:
        models[name] = tmp_path / f"{name}.ldr"
        models[name].write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
    entered = threading.Barrier(len(models), timeout=OVERLAP_TIMEOUT_S)
    prefixes = {}

    def fake_run(cmd, **kwargs):
        name = Path(cmd[cmd.index("--ldr") + 1]).stem
        prefix = cmd[cmd.index("--out") + 1]
        prefixes[name] = Path(prefix)
        entered.wait()  # all four Blenders are running at once
        if name == "slow":
            Path(f"{prefix}_0.png").write_bytes(_png((9, 9, 9)))  # a partial view
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        for i in range(2):
            Path(f"{prefix}_{i}.png").write_bytes(_png(colours[name]))
        report = ldraw_render.REPORT_PREFIX + json.dumps({"missing": [], "refused": []})
        return subprocess.CompletedProcess(cmd, 0, report + "\n", "")

    monkeypatch.setattr(ldraw_render.subprocess, "run", fake_run)

    def render(name):
        out = tmp_path / f"{name}.png"
        try:
            return ldraw_render.render_ldraw_report(
                str(models[name]),
                str(out),
                azimuths=(0, 90),
                samples=1,
                resolution=32,
                timeout=5,
            )
        except ldraw_render.LDrawRenderError as exc:
            return str(exc)

    with ThreadPoolExecutor(len(models)) as pool:
        got = dict(zip(models, pool.map(render, models)))

    for name, colour in colours.items():
        out = tmp_path / f"{name}.png"
        assert got[name] == ldraw_render.RenderResult(str(out), ())
        data = out.read_bytes()
        # Two 40px views side by side: each half's coloured side is this model's.
        assert [_pixel(data, (30, 20)), _pixel(data, (70, 20))] == [colour, colour]
    # Negative control in the same batch: the timeout is reported, its partial
    # view is not stitched into an output, and its temp dir is gone.
    assert got["slow"] == "blender render timed out after 5s"
    assert not (tmp_path / "slow.png").exists()
    assert len({p.parent for p in prefixes.values()}) == 4
    assert [p.parent.exists() for p in prefixes.values()] == [False] * 4
