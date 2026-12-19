"""`render.render_ldraw` hands every argument, and every default, to Blender.

9 of its 15 mutants survived the nightly run (#40). It forwards its six
arguments to `render_ldraw_report`, whose defaults are the same as its own, so a
keyword dropped from that call is filled in by an identical default: only a call
that passes a value off the default can see it go. A changed default shows only
to a call that passes nothing. No test made either call and then read what
Blender was given: the tests with a fake Blender take every default and read
only `--out`, one stops before Blender is found, and the rest need a real
Blender and are skipped without one. So `None` in place of the model path or
the timeout went unseen too.

Each test makes one call and compares, whole, the command line and the keyword
arguments `subprocess.run` received. The subprocess is a spy that does what
`blender_script.py` does on success (one view per azimuth at `<--out>_<i>.png`,
then the report line); nothing is started.
"""

import json
import subprocess
from pathlib import Path

from PIL import Image

from ldraw_mcp import render as ldraw_render

# A real 200x200 view from Blender (see test_blank_frame_guard.py), so the
# blank-frame check passes on its merits.
VIEW = Path(__file__).parent / "data" / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


def _spy_blender(monkeypatch, tmp_path):
    """Stand in for Blender; return its path, the library and the calls made."""
    blender = str(tmp_path / "bin" / "blender")
    library = tmp_path / "ldraw"
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: blender)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        prefix = cmd[cmd.index("--out") + 1]
        (azimuths,) = [a for a in cmd if a.startswith("--azimuths=")]
        for i in range(len(azimuths.removeprefix("--azimuths=").split(","))):
            Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
        report = json.dumps({"missing": [], "refused": []})
        return subprocess.CompletedProcess(
            cmd, 0, ldraw_render.REPORT_PREFIX + report + "\n", ""
        )

    monkeypatch.setattr(ldraw_render.subprocess, "run", fake_run)
    return blender, library, calls


def test_a_call_that_sets_nothing_renders_with_the_defaults(monkeypatch, tmp_path):
    blender, library, calls = _spy_blender(monkeypatch, tmp_path)
    model, out = tmp_path / "brick.ldr", tmp_path / "out.png"
    model.write_text(BRICK)

    assert ldraw_render.render_ldraw(str(model), str(out)) == str(out)

    assert len(calls) == 1
    cmd, kwargs = calls[0]
    # The one value no argument decides: the temp dir the views go to.
    tempdir = Path(cmd[cmd.index("--out") + 1]).parent
    assert cmd == [
        blender,
        "-b",
        "--factory-startup",
        "-P",
        str(ldraw_render.BLENDER_SCRIPT),
        "--",
        "--ldr",
        str(model),
        "--out",
        str(tempdir / "view"),
        "--azimuths=-60.0,120.0",
        "--samples",
        "32",
        "--resolution",
        "800",
        "--ldraw-dir",
        str(library),
    ]
    # The render's own process group: a pid, so its type is what is pinned.
    assert isinstance(kwargs.pop("process_group"), int)
    assert kwargs == {
        "capture_output": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 600,
        "check": False,
    }
    # Both views, side by side, at the path the caller gave.
    with Image.open(out) as im:
        assert im.size == (400, 200)


def test_every_argument_off_its_default_reaches_blender_unchanged(
    monkeypatch, tmp_path
):
    """Each value differs from its default (2 views, 32 samples, 800 px,
    600 s), so a keyword dropped from the forwarding call shows up as the
    default in its place."""
    blender, library, calls = _spy_blender(monkeypatch, tmp_path)
    model, out = tmp_path / "brick.ldr", tmp_path / "out.png"
    model.write_text(BRICK)

    result = ldraw_render.render_ldraw(
        str(model),
        str(out),
        azimuths=(-45.0, 30.0, 175.5),
        samples=8,
        resolution=320,
        timeout=42,
    )
    assert result == str(out)

    assert len(calls) == 1
    cmd, kwargs = calls[0]
    tempdir = Path(cmd[cmd.index("--out") + 1]).parent
    assert cmd == [
        blender,
        "-b",
        "--factory-startup",
        "-P",
        str(ldraw_render.BLENDER_SCRIPT),
        "--",
        "--ldr",
        str(model),
        "--out",
        str(tempdir / "view"),
        "--azimuths=-45.0,30.0,175.5",
        "--samples",
        "8",
        "--resolution",
        "320",
        "--ldraw-dir",
        str(library),
    ]
    # The render's own process group: a pid, so its type is what is pinned.
    assert isinstance(kwargs.pop("process_group"), int)
    assert kwargs == {
        "capture_output": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 42,
        "check": False,
    }
    # Three views this time, one per azimuth.
    with Image.open(out) as im:
        assert im.size == (600, 200)
