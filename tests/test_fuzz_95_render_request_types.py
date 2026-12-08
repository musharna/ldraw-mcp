"""Fuzz issue #95: a non-numeric render argument escaped as a raw TypeError.

`check_render_request` promises a ValueError naming the argument. A string
resolution, samples or azimuth reached `<=` / `math.isfinite` and raised
TypeError instead. Each refusal below sits beside the valid request in the same
test, so a check that refuses everything cannot pass.
"""

import sys
from pathlib import Path

import pytest

from ldraw_mcp import render as ldraw_render

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
VALID = {"azimuths": [-60.0, 120.0], "samples": 24, "resolution": 640}


@pytest.mark.parametrize(
    "args, named",
    [
        # the three crashes as reported
        ({"resolution": "bad"}, "resolution"),
        ({"samples": "bad"}, "samples"),
        ({"azimuths": ["bad", 120.0]}, "azimuth"),
        # same class: types Blender's int() would reject late, or len() rejects now
        ({"resolution": 640.0}, "resolution"),
        ({"samples": True}, "samples"),
        ({"samples": None}, "samples"),
        ({"azimuths": None}, "azimuths"),
        ({"azimuths": "-60,120"}, "azimuths"),
        ({"azimuths": [0.0, None]}, "azimuth"),
    ],
)
def test_wrong_typed_render_arguments_are_refused_by_name(args, named):
    with pytest.raises(ValueError, match=rf"^{named} "):
        ldraw_render.check_render_request(**{**VALID, **args})

    # positive control: the valid request, and ints as azimuths, pass
    ldraw_render.check_render_request(**VALID)
    ldraw_render.check_render_request(**{**VALID, "azimuths": (0, -60)})


@pytest.fixture
def spied_blender(monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", sys.executable)
    commands = []

    def spy(cmd, **kwargs):
        commands.append(cmd)
        raise ldraw_render.subprocess.TimeoutExpired(cmd, 1)

    monkeypatch.setattr(ldraw_render.subprocess, "run", spy)
    return commands


def test_render_report_refuses_a_string_resolution_before_blender(
    spied_blender, tmp_path
):
    ldr = tmp_path / "m.ldr"
    ldr.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 3005.dat\n")
    out = str(tmp_path / "out.png")

    with pytest.raises(ValueError, match="^resolution 'bad' is not an integer"):
        ldraw_render.render_ldraw_report(
            str(ldr), out, azimuths=[0.0], samples=1, resolution="bad"
        )
    assert spied_blender == [], "refused, so Blender must never have been started"

    # positive control: the same call with a valid resolution reaches Blender
    with pytest.raises(ldraw_render.LDrawRenderError, match="timed out"):
        ldraw_render.render_ldraw_report(
            str(ldr), out, azimuths=[0.0], samples=1, resolution=64
        )
    cmd = spied_blender[-1]
    assert cmd[cmd.index("--resolution") + 1] == "64"
