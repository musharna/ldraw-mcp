"""History audit, 2026-12-15: one regression test per past bug.

Each test below names the bug it guards (a LESSONS.md line, a CHANGELOG
entry or a fix commit), drives the code path that bug lived in, and asserts
exact values, with a positive control in the same test: the valid input
beside the one that once went wrong.

Real execution at the boundaries: the MCP tools are called through a real
in-memory client; Blender is a real executable stand-in (a Python script
named `blender` that writes views and prints a report) run by the real
`subprocess.run`; the Blender-side script runs in-process against
`tests/blender_fake.py`. Nothing touches the network (every `urlopen` is a
recording double) and nothing touches a real Blender or a real HOME: HOME,
PATH and every library or addons folder live under tmp_path.

The tests marked xfail(strict=True) reproduce bugs found during this audit
that are still in the code; the source is deliberately not edited here.
"""

import asyncio
import contextlib
import io
import json
import math
import os
import shutil
import sys
import threading
import zipfile
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from ldraw_mcp import __version__, bom, render, server, setup_cli

DATA = Path(__file__).resolve().parent / "data"
LIBRARY = DATA / "ldraw"
GOOD_VIEW = DATA / "good_render.png"
BLANK_VIEW = DATA / "blank_render_issue14.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
WELL_FORMED = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}'
TOO_LONG = "a" * 300  # one path segment past NAME_MAX (255) on every CI host


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}\n"


# ----------------------------------------------------------------- harness

STAND_IN = """\
import json, shutil, sys
from pathlib import Path

me = Path(sys.argv[0])
plan = json.loads(me.with_suffix(".json").read_text())
with open(me.with_suffix(".ran"), "a") as ran:
    ran.write(json.dumps(sys.argv[1:]) + "\\n")
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
views = plan["views"]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(views[min(i, len(views) - 1)], f"{out}_{i}.png")
print(plan["report"], flush=True)
"""


def _blender(folder: Path, report=WELL_FORMED, views=(GOOD_VIEW,)) -> Path:
    """A real executable named `blender` that writes one view per azimuth
    (the i-th from `views`, the last repeated) and prints `report`. Each run
    appends its argv to `<it>.ran`."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan = {"views": [str(v) for v in views], "report": report}
    program.with_suffix(".json").write_text(json.dumps(plan))
    return program


def _runs(program: Path) -> list[list[str]]:
    ran = program.with_suffix(".ran")
    if not ran.exists():
        return []
    return [json.loads(line) for line in ran.read_text().splitlines()]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """An empty HOME, a stand-in Blender named by LDRAW_MCP_BLENDER, the
    fixture library named by LDRAW_LIBRARY_PATH, rendering enabled."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    blender = _blender(tmp_path / "bin")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    return {"home": home, "blender": blender}


def _call(tool: str, args: dict):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def _texts(result) -> list[str]:
    return [b.text for b in result.content if b.type == "text"]


def _images(result) -> int:
    return sum(b.type == "image" for b in result.content)


def _refused(tool: str, text: str) -> list[str]:
    return [f"Error executing tool {tool}: {text}"]


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class _Net:
    """A recording `urlopen`: answers each URL from `pages`, records every
    request, raises for a URL it has no page for."""

    def __init__(self, monkeypatch, pages: dict[str, bytes]):
        self.pages, self.requests = pages, []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self)

    def __call__(self, req, timeout=None):
        url = getattr(req, "full_url", req)
        self.requests.append((url, timeout))
        if url not in self.pages:
            raise OSError(f"no route to {url}")
        return io.BytesIO(self.pages[url])


ADDON_URL = "https://example.invalid/importldraw.zip"
ADDON_ZIP = _zip(
    {
        "io_scene_importldraw/__init__.py": b"# addon\n",
        "io_scene_importldraw/loadldraw/loadldraw.py": b"# loader\n",
    }
)
RELEASE = json.dumps(
    {"assets": [{"name": "importldraw.zip", "browser_download_url": ADDON_URL}]}
).encode()
ADDON_PAGES = {setup_cli.IMPORTLDRAW_LATEST_API: RELEASE, ADDON_URL: ADDON_ZIP}


# ======================================================== render: the server


def test_mcp21_masking_a_refusal_reaches_the_caller_and_a_bug_stays_masked(world):
    """0.3.0, mcp 2.1: a refusal raised out of a tool reached the caller as the
    bare `Error executing tool <name>`; its text stayed in the server log."""
    result = _call("render_ldraw_file", {"path": "/no/such/model.ldr"})
    assert (result.is_error, _texts(result)) == (
        True,
        _refused("render_ldraw_file", "no such LDraw file: /no/such/model.ldr"),
    )

    # The family is converted at the wrapper; a bug type passes through
    # unconverted, for mcp to mask.
    def raises(exc):
        def tool():
            raise exc

        return server._surfaces_refusals(tool)

    for exc in (
        PermissionError(13, "Permission denied"),
        IsADirectoryError(21, "Is a directory"),
        ValueError("bad azimuth"),
        render.LDrawRenderError("render unavailable"),
        bom.LDrawModelError("cycle"),
    ):
        with pytest.raises(ToolError) as info:
            raises(exc)()
        assert (str(info.value), info.value.__cause__) == (str(exc), exc)
    with pytest.raises(TypeError, match="^a bug$"):
        raises(TypeError("a bug"))()

    # Positive control: a model that exists renders.
    model = world["home"] / "m.ldr"
    model.write_text(BRICK)
    ok = _call("render_ldraw_file", {"path": str(model), "azimuths": "0"})
    assert (ok.is_error, _images(ok), _texts(ok)) == (False, 1, [])


def test_the_render_tool_forwards_every_argument_to_blender(world, tmp_path):
    """LESSONS 2026-09-17 and 2026-12-09: the server's call into the renderer
    and the renderer's into Blender were never observed, so a dropped or
    changed argument passed every test."""
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)

    result = _call(
        "render_ldraw_file",
        {"path": str(model), "azimuths": "10, -20.5", "resolution": 48, "samples": 3},
    )

    assert (result.is_error, _images(result)) == (False, 1)
    ((argv),) = _runs(world["blender"])
    out = argv[argv.index("--out") + 1]
    assert argv == [
        "-b",
        "--factory-startup",
        "-P",
        str(render.BLENDER_SCRIPT),
        "--",
        "--ldr",
        str(model),
        "--out",
        out,
        "--azimuths=10.0,-20.5",
        "--samples",
        "3",
        "--resolution",
        "48",
        "--ldraw-dir",
        str(LIBRARY),
    ]
    assert Path(out).name == "view"

    # Positive control at the defaults: the tool's own, not the renderer's.
    _call("render_ldraw_file", {"path": str(model)})
    defaults = _runs(world["blender"])[1]
    assert defaults[defaults.index("--samples") + 1] == "24"
    assert defaults[defaults.index("--resolution") + 1] == "640"
    assert "--azimuths=-60.0,120.0" in defaults


def test_render_arguments_out_of_range_are_refused_before_blender(world):
    """LESSONS 2026-09-22: Blender CLAMPS instead of refusing, so a resolution
    of 3 came back as a 4x4 image, and nothing capped the top end."""
    cases = [
        ({"resolution": 31}, "resolution 31 is outside 32..2048"),
        ({"resolution": 2049}, "resolution 2049 is outside 32..2048"),
        ({"samples": 0}, "samples 0 is outside 1..1024"),
        ({"samples": 1025}, "samples 1025 is outside 1..1024"),
        ({"azimuths": "0,1,2,3,4,5,6,7,8"}, "9 azimuths given; between 1 and 8 views are rendered"),
        ({"azimuths": "inf"}, "azimuth inf is not a finite number of degrees"),
        ({"azimuths": "nan"}, "azimuth nan is not a finite number of degrees"),
        (
            {"resolution": 2048, "samples": 33, "azimuths": "0"},
            (
                "resolution^2 x samples x views = 138412032 is over the render "
                "budget of 134217728; lower one of them"
            ),
        ),
    ]  # fmt: skip
    for args, message in cases:
        result = _call("render_ldraw_text", {"ldr": BRICK, **args})
        assert (args, _texts(result)) == (args, _refused("render_ldraw_text", message))
    assert _runs(world["blender"]) == []

    # Positive control: each edge it accepts reaches Blender.
    for args in (
        {"resolution": 32, "samples": 1, "azimuths": "0"},
        {"resolution": 2048, "samples": 32, "azimuths": "0"},  # exactly 2**27
        {"resolution": 32, "samples": 1, "azimuths": "0,1,2,3,4,5,6,7"},
    ):
        ok = _call("render_ldraw_text", {"ldr": BRICK, **args})
        assert (args, ok.is_error, _images(ok)) == (args, False, 1)
    assert len(_runs(world["blender"])) == 3


def test_wrong_typed_render_arguments_are_a_named_value_error_95():
    """#95: a string resolution leaked a raw TypeError from the comparison,
    and 640.0 or True passed, to fail late inside Blender."""
    for args, message in [
        (([0.0], 24, "640"), "resolution '640' is not an integer"),
        (([0.0], 24, 640.0), "resolution 640.0 is not an integer"),
        (([0.0], True, 640), "samples True is not an integer"),
        ((["0"], 24, 640), "azimuth '0' is not a number of degrees"),
        (("0", 24, 640), "azimuths '0' is not a sequence of numbers of degrees"),
    ]:
        with pytest.raises(ValueError) as info:
            render.check_render_request(*args)
        assert (type(info.value), str(info.value)) == (ValueError, message)
    assert render.check_render_request([0.0, -60], 24, 640) is None


def test_an_integer_azimuth_past_float_range_is_a_value_error():
    """LESSONS 2026-12-14 (fuzz): math.isfinite converted 10**400 to float and
    raised OverflowError, which the server masks as a bug."""
    for azimuth in (10**400, -(10**400), Fraction(10**400, 3)):
        with pytest.raises(ValueError) as info:
            render.check_render_request([azimuth], 24, 640)
        assert str(info.value) == "azimuth too large to be a finite number of degrees"
    assert render.check_render_request([10**300, Fraction(-60)], 24, 640) is None


def test_the_disable_switch_stops_renders_not_only_the_report(world):
    """LESSONS 2026-11-10 (L-L): LDRAW_MCP_DISABLE=1 made check_renderer say
    unavailable while both render tools still started Blender."""
    os.environ["LDRAW_MCP_DISABLE"] = "1"  # world's monkeypatch undoes the env
    try:
        message = "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"
        model = world["home"] / "m.ldr"
        model.write_text(BRICK)
        for tool, args in (
            ("render_ldraw_text", {"ldr": BRICK}),
            ("render_ldraw_file", {"path": str(model)}),
        ):
            assert _texts(_call(tool, args)) == _refused(tool, message)
        assert render.is_available() is False
        assert _runs(world["blender"]) == []
    finally:
        del os.environ["LDRAW_MCP_DISABLE"]

    # Positive control: unset, the same call renders.
    ok = _call("render_ldraw_text", {"ldr": BRICK, "azimuths": "0"})
    assert (ok.is_error, _images(ok), len(_runs(world["blender"]))) == (False, 1, 1)


def test_a_blank_view_beside_a_good_one_is_refused_issue_14(
    world, tmp_path, monkeypatch
):
    """0.2.2, #14: a well-formed PNG of nothing came back as a success. The
    check is per view: one blank view stitched beside a good one is an image
    full of contrast."""
    half_blank = _blender(tmp_path / "half", views=(GOOD_VIEW, BLANK_VIEW))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(half_blank))
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert _texts(result) == _refused(
        "render_ldraw_text",
        "blender exited 0 but 1 of 2 view(s) rendered blank -- no visible "
        "geometry. The model may be empty, hidden, or outside the camera frustum.",
    )
    assert render._frame_spread(BLANK_VIEW) <= render.BLANK_FRAME_MAX_SPREAD

    # Positive control: two good views stitch into one picture.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(world["blender"]))
    ok = _call("render_ldraw_text", {"ldr": BRICK})
    assert (ok.is_error, _images(ok), _texts(ok)) == (False, 1, [])
    assert render._frame_spread(GOOD_VIEW) > render.BLANK_FRAME_MAX_SPREAD


def test_parts_missing_from_the_picture_are_named_beside_it(
    world, tmp_path, monkeypatch
):
    """LESSONS 2026-11-10 (L-M2): the importer skipped a misspelled part with a
    log line nobody read, and a partial picture came back as a whole one."""
    partial = _blender(
        tmp_path / "partial",
        report='LDRAW_MCP_REPORT {"missing": ["3001x_nope.dat", "9.dat"], "refused": []}',
    )
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(partial))
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert (result.is_error, _images(result), _texts(result)) == (
        False,
        1,
        [
            (
                "WARNING: 2 file(s) the model references could not be found in "
                "the LDraw library and are missing from this picture: "
                "3001x_nope.dat, 9.dat. Check the names; search_parts finds a "
                "part number by its description."
            )
        ],
    )

    # Positive control: a whole model is the picture alone.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(world["blender"]))
    ok = _call("render_ldraw_text", {"ldr": BRICK})
    assert (ok.is_error, _images(ok), _texts(ok)) == (False, 1, [])


def test_a_refused_reference_inside_blender_fails_the_render_with_its_count(
    world, tmp_path, monkeypatch
):
    """LESSONS 2026-11-10 (L-M3) and 2026-12-10: a reference the parts list
    refuses was followed by the renderer; the refusal names the first and
    counts the rest."""
    report = {
        "missing": [],
        "refused": ["reference '../a.ldr' leaves", "second", "third"],
    }
    refusing = _blender(
        tmp_path / "ref", report="LDRAW_MCP_REPORT " + json.dumps(report)
    )
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(refusing))
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert _texts(result) == _refused(
        "render_ldraw_text", "reference '../a.ldr' leaves (and 2 more)"
    )

    # Positive control: an empty refused list renders.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(world["blender"]))
    assert _images(_call("render_ldraw_text", {"ldr": BRICK})) == 1


def test_render_and_parts_list_refuse_a_dotdot_reference_with_one_message(
    monkeypatch, tmp_path
):
    """LESSONS 2026-11-10 (L-M3): the parts list refused `..\\outside` while the
    renderer followed it. Both now call bom's one rule; here the Blender-side
    hook is driven in-process against the fake importer."""
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (tmp_path / "outside").mkdir()
    secret = tmp_path / "outside" / "secret.ldr"
    secret.write_text(BRICK)
    part = tmp_path / "lib" / "parts" / "3001.dat"
    fake = blender_fake.FakeBlender(
        monkeypatch,
        library={"..\\outside\\secret.ldr": str(secret), "3001.dat": str(part)},
    )
    script = blender_fake.load(monkeypatch, bpy=fake.bpy, addon_utils=fake.addon_utils)
    missing, refused = script.watch_file_lookups(
        fake.addon, str(model_dir), str(tmp_path / "lib")
    )

    message = (
        "reference '../outside/secret.ldr' leaves the model's directory; "
        "refusing to follow it"
    )
    assert fake.FileSystem.locate("..\\outside\\secret.ldr") is None
    with pytest.raises(bom.LDrawModelError) as info:
        bom.bill_of_materials(text=_line(16, "..\\outside\\secret.ldr"))
    assert (refused, missing, str(info.value)) == ([message], [], message)

    # Positive control: a library part is found and nothing more is recorded.
    assert fake.FileSystem.locate("3001.dat") == str(part)
    assert fake.FileSystem.locate("9999.dat") is None
    assert (missing, refused) == (["9999.dat"], [message])


def test_a_model_that_is_not_a_regular_file_never_reaches_blender(world, tmp_path):
    """LESSONS 2026-12-14 (security): render_ldraw_file handed /dev/zero or a
    FIFO to Blender, whose importer reads a model whole and without bound."""
    fifo = tmp_path / "pipe.ldr"
    os.mkfifo(fifo)
    for path in (fifo, Path("/dev/zero")):
        result = _call("render_ldraw_file", {"path": str(path)})
        assert _texts(result) == _refused(
            "render_ldraw_file", f"{path} is not a regular file; refusing to read it"
        )
    assert _runs(world["blender"]) == []

    # Positive control: a regular file is rendered.
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    ok = _call("render_ldraw_file", {"path": str(model), "azimuths": "0"})
    assert (ok.is_error, len(_runs(world["blender"]))) == (False, 1)


def test_a_blender_that_cannot_be_executed_is_a_named_refusal_41(
    world, tmp_path, monkeypatch
):
    """#41 (0.3.1): LDRAW_MCP_BLENDER naming a directory or a file without +x
    raised a bare OSError out of subprocess.run, masked as a crash."""
    folder = tmp_path / "not-a-program"
    folder.mkdir()
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(folder))
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert _texts(result) == _refused(
        "render_ldraw_text",
        f"cannot execute blender at {str(folder)!r}: Permission denied "
        "(set LDRAW_MCP_BLENDER to the blender binary)",
    )

    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(world["blender"]))
    assert _images(_call("render_ldraw_text", {"ldr": BRICK})) == 1


def test_a_lone_surrogate_in_inline_text_leaves_no_temp_file(
    world, tmp_path, monkeypatch
):
    """0.3.1: render_ldraw_text created its temp model before writing it, so a
    write that failed (a lone surrogate) leaked the file."""
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    with pytest.raises(ToolError) as info:
        server.render_ldraw_text(ldr="\ud800" + BRICK)
    assert isinstance(info.value.__cause__, UnicodeEncodeError)
    assert "surrogates not allowed" in str(info.value)
    assert list(scratch.iterdir()) == []

    # Positive control: a valid model renders, and its temp folder goes too.
    content = server.render_ldraw_text(ldr=BRICK, azimuths="0")
    assert (len(content), list(scratch.iterdir())) == (1, [])


def test_a_malformed_report_from_blender_is_refused_by_name():
    """LESSONS 2026-12-14 (fail-loud): a report missing `refused` passed as
    nothing refused, and a string of missing names was spelled out letter by
    letter."""
    tail = "; blender_script.py and render.py are out of step"
    for line in (
        'LDRAW_MCP_REPORT {"missing": []}',
        'LDRAW_MCP_REPORT {"missing": "3001.dat", "refused": []}',
    ):
        with pytest.raises(render.LDrawRenderError) as info:
            render._read_report("Fra:1\n" + line + "\n")
        assert str(info.value) == (
            'blender\'s report is not {"missing": [names], "refused": [messages]}: '
            f"{line!r}{tail}"
        )
    with pytest.raises(render.LDrawRenderError) as info:
        render._read_report(WELL_FORMED + "\n" + WELL_FORMED)
    assert str(info.value) == "blender reported 2 times; expected once"

    # Positive control: the one shape blender_script.py prints.
    assert render._read_report(
        'x\nLDRAW_MCP_REPORT {"missing": ["9.dat"], "refused": []}\n'
    ) == {"missing": ["9.dat"], "refused": []}
    assert render._read_report("no report here") is None


# ================================================ render: discovery and env


def test_discovery_searches_path_then_local_bin_then_home_library(
    tmp_path, monkeypatch
):
    """LESSONS 2026-09-17: the kill switch that keeps CI off Blender kept every
    discovery branch unobserved."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))
    monkeypatch.delenv("LDRAW_MCP_BLENDER", raising=False)
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(render, "Path", _no_distro_path(render.Path, tmp_path))

    assert (render.find_blender(), render.ldraw_library_dir()) == (None, None)

    local = _blender(home / ".local" / "bin")
    (home / ".ldraw" / "parts").mkdir(parents=True)
    assert render.find_blender() == str(local)
    assert render.ldraw_library_dir() == home / ".ldraw"

    on_path = _blender(tmp_path / "path-bin")
    monkeypatch.setenv("PATH", str(on_path.parent))
    assert render.find_blender() == str(on_path)


def _no_distro_path(real, tmp_path):
    """render.Path, with /usr/share/ldraw redirected into tmp_path so the
    host's own library cannot answer."""

    def path(*args):
        if args == ("/usr/share/ldraw",):
            return real(tmp_path / "usr-share-ldraw")
        return real(*args)

    path.home = real.home
    return path


def test_an_override_that_names_nothing_is_refused_not_skipped(
    world, tmp_path, monkeypatch
):
    """LESSONS 2026-12-14 (fail-loud): a mistyped LDRAW_MCP_BLENDER or
    LDRAW_LIBRARY_PATH was skipped, and the search went on to another Blender
    or answered every query from ~/.ldraw."""
    (world["home"] / ".ldraw" / "parts").mkdir(parents=True)
    path_blender = _blender(tmp_path / "path-bin")
    monkeypatch.setenv("PATH", str(path_blender.parent))
    nothing = str(tmp_path / "nowhere")

    monkeypatch.setenv("LDRAW_MCP_BLENDER", nothing)
    with pytest.raises(render.LDrawRenderError) as info:
        render.find_blender()
    assert str(info.value) == (
        f"LDRAW_MCP_BLENDER is set to {nothing!r}, which does not exist; "
        "point it at the blender binary, or unset it to search PATH"
    )
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", nothing)
    with pytest.raises(render.LDrawRenderError) as info:
        render.ldraw_library_dir()
    assert str(info.value) == (
        f"LDRAW_LIBRARY_PATH is set to {nothing!r}, which has no parts/ folder; "
        "run `ldraw-mcp-setup` to install the library there, or point it at an "
        "LDraw library"
    )
    assert _runs(path_blender) == []

    # Positive control: overrides that name something are used; unset (or
    # empty, which means unset) falls back to PATH and ~/.ldraw.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(world["blender"]))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    assert (render.find_blender(), render.ldraw_library_dir()) == (
        str(world["blender"]),
        LIBRARY,
    )
    monkeypatch.setenv("LDRAW_MCP_BLENDER", "")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "")
    assert (render.find_blender(), render.ldraw_library_dir()) == (
        str(path_blender),
        world["home"] / ".ldraw",
    )


def test_check_renderer_reports_a_wrong_override_on_its_own_line(
    world, tmp_path, monkeypatch
):
    """LESSONS 2026-12-14 (fail-loud): check_renderer raised the first refused
    override and hid whether the other piece was found."""
    nothing = str(tmp_path / "nowhere")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", nothing)
    result = _call("check_renderer", {})
    assert (result.is_error, _texts(result)) == (
        False,
        [
            (
                f"blender: REFUSED: LDRAW_MCP_BLENDER is set to {nothing!r}, which "
                "does not exist; point it at the blender binary, or unset it to "
                f"search PATH\nldraw library: {LIBRARY}\navailable: False"
            )
        ],
    )

    # Positive control: both found, available.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(world["blender"]))
    assert _texts(_call("check_renderer", {})) == [
        f"blender: {world['blender']}\nldraw library: {LIBRARY}\navailable: True"
    ]


def _what_the_lookup_raises(lookup) -> str:
    """The refusal `lookup` raises here. Python decides its type: on 3.11-3.13
    pathlib's exists()/is_dir() raise OSError ENAMETOOLONG for a segment past
    NAME_MAX; from 3.14 they answer False and the lookup's own LDrawRenderError
    is raised. Either way it must be raised, and it is what check_renderer
    prints."""
    try:
        lookup()
    except (render.LDrawRenderError, OSError) as exc:
        return str(exc)
    raise AssertionError(f"{lookup.__name__} accepted an override that names nothing")


@pytest.mark.parametrize("variable", ["LDRAW_MCP_BLENDER", "LDRAW_LIBRARY_PATH"])
def test_an_override_too_long_for_the_filesystem_is_reported_not_raised(
    world, tmp_path, monkeypatch, variable
):
    """Found by this audit, fixed on main since (server.check_renderer now
    catches OSError from its lookups). On Python 3.11-3.13, find_blender's
    `Path(env).exists()` and ldraw_library_dir's `(Path(env) / "parts").is_dir()`
    raise OSError ENAMETOOLONG for a segment past NAME_MAX, which check_renderer
    caught only as LDrawRenderError: the whole tool failed with `[Errno 36]
    File name too long` and the other piece was never shown. Seen to fail on
    the code before the fix on 3.11-3.13; 3.14's pathlib never raised it."""
    lookup = {
        "LDRAW_MCP_BLENDER": render.find_blender,
        "LDRAW_LIBRARY_PATH": render.ldraw_library_dir,
    }[variable]

    def report(blender, library):
        return [f"blender: {blender}\nldraw library: {library}\navailable: False"]

    # Positive control: a short override that names nothing is a line, with
    # the other piece still found.
    monkeypatch.setenv(variable, str(tmp_path / "nowhere"))
    refusal = "REFUSED: " + _what_the_lookup_raises(lookup)
    short = _call("check_renderer", {})
    assert (short.is_error, _texts(short)) == (
        False,
        report(refusal, LIBRARY)
        if variable == "LDRAW_MCP_BLENDER"
        else report(world["blender"], refusal),
    )

    too_long = str(tmp_path / TOO_LONG)
    monkeypatch.setenv(variable, too_long)
    refusal = "REFUSED: " + _what_the_lookup_raises(lookup)
    assert too_long in refusal  # the line names the override it refuses
    result = _call("check_renderer", {})
    assert (result.is_error, _texts(result)) == (
        False,
        report(refusal, LIBRARY)
        if variable == "LDRAW_MCP_BLENDER"
        else report(world["blender"], refusal),
    )


# ========================================================== the parts list


def test_meta_keywords_are_case_sensitive_mlcad_comment():
    """0.3.1: `0 File created by MLCad` opened a new MPD section, and every part
    after it dropped out of the count."""
    text = "0 FILE main.ldr\n0 File created by MLCad\n" + _line(4, "3001.dat")
    result = bom.bill_of_materials(text=text)
    assert (result["model"], result["total_parts"]) == ("main.ldr", 1)
    assert [(r["part"], r["color_code"], r["quantity"]) for r in result["rows"]] == [
        ("3001.dat", 4, 1)
    ]

    # Positive control: an upper-case FILE does open a section.
    mpd = (
        "0 FILE main.ldr\n" + _line(4, "sub.ldr") + _line(1, "sub.ldr")
        + "0 FILE sub.ldr\n" + _line(16, "3001.dat") + _line(2, "3004.dat")
    )  # fmt: skip
    rows = bom.bill_of_materials(text=mpd)["rows"]
    assert [(r["part"], r["color_code"], r["quantity"]) for r in rows] == [
        ("3001.dat", 1, 1),
        ("3001.dat", 4, 1),
        ("3004.dat", 2, 2),
    ]


def test_bill_of_materials_refusal_names_its_own_keywords():
    """96372a8 (#40): the Python function told callers to pass `ldr`, a keyword
    it rejects with TypeError."""
    for kwargs in ({}, {"path": Path("m.ldr"), "text": BRICK}):
        with pytest.raises(ValueError) as info:
            bom.bill_of_materials(**kwargs)
        assert str(info.value) == "give exactly one of `path` and `text`"
    with pytest.raises(TypeError):
        bom.bill_of_materials(ldr=BRICK)
    assert bom.bill_of_materials(text=BRICK)["total_parts"] == 1


def test_a_byte_order_mark_in_a_model_file_keeps_its_first_part(tmp_path):
    """LESSONS 2026-12-10: a BOM read as `\\ufeff1` dropped the first line's part
    with no error."""
    with_mark = tmp_path / "bom.ldr"
    with_mark.write_bytes(b"\xef\xbb\xbf" + (BRICK + _line(2, "3004.dat")).encode())
    plain = tmp_path / "plain.ldr"
    plain.write_text(BRICK + _line(2, "3004.dat"))
    want = [("3001.dat", 4, 1), ("3004.dat", 2, 1)]
    for path in (with_mark, plain):
        rows = bom.bill_of_materials(path=path)["rows"]
        assert [(r["part"], r["color_code"], r["quantity"]) for r in rows] == want


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bill_of_materials drops the first line of inline text that starts "
    "with a byte order mark, with no error",
)
def test_a_byte_order_mark_in_inline_text_keeps_its_first_part(world, tmp_path):
    """Found in this audit: the 2026-12-10 fix read model FILES as utf-8-sig,
    but inline text (`bill_of_materials(text=...)`, the MCP tool's `ldr`) goes
    straight to `_split_sections`, where the first token is `\\ufeff1`, not
    `1`, so that line's part is silently left out of the count. The same bytes
    as a file are counted."""
    marked = "﻿" + BRICK

    # Positive controls: the same model without the mark, and as a file.
    plain = json.loads(_texts(_call("bill_of_materials", {"ldr": BRICK}))[0])
    path = tmp_path / "bom.ldr"
    path.write_text(marked, encoding="utf-8")
    from_file = json.loads(_texts(_call("bill_of_materials", {"path": str(path)}))[0])
    assert (plain["total_parts"], from_file["total_parts"]) == (1, 1)
    assert from_file["rows"] == plain["rows"]

    inline = json.loads(_texts(_call("bill_of_materials", {"ldr": marked}))[0])
    assert (inline["total_parts"], inline["rows"]) == (1, plain["rows"])


def test_a_model_at_the_size_limit_is_read_and_one_byte_past_is_refused(tmp_path):
    """LESSONS 2026-12-10: a model of exactly the 32 MiB limit was refused under
    a mutant no test could see."""
    at = tmp_path / "at.ldr"
    with open(at, "wb") as fh:
        fh.write(BRICK.encode())
        fh.truncate(bom.MAX_MODEL_BYTES)  # sparse: NULs on no line of their own
    past = tmp_path / "past.ldr"
    shutil.copyfile(at, past)
    with open(past, "ab") as fh:
        fh.write(b" ")
    with pytest.raises(bom.LDrawModelError) as info:
        bom.bill_of_materials(path=past)
    assert str(info.value) == (
        f"{past} is {bom.MAX_MODEL_BYTES + 1} bytes; the limit for a model is "
        f"{bom.MAX_MODEL_BYTES}"
    )
    assert bom.bill_of_materials(path=at)["total_parts"] == 1


@contextlib.contextmanager
def _released(fifo: Path):
    """While the block runs, a writer opens `fifo` whenever a reader holds it
    and closes it at once, so a reader the old code left blocked in open()
    reads an empty file and the test FAILS on its assertion instead of hanging.
    No wall-clock budget: the writer stops when the block ends."""
    done = threading.Event()

    def writer():
        while not done.is_set():
            try:
                os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:  # ENXIO: no reader yet
                done.wait(0.01)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def test_a_sibling_that_is_a_fifo_is_refused_unread(tmp_path):
    """LESSONS 2026-12-14 (security): the parts list read a sibling .ldr that
    is a named pipe and blocked forever."""
    os.mkfifo(tmp_path / "pipe.ldr")
    (tmp_path / "sub.ldr").write_text(_line(2, "3004.dat"))
    model = tmp_path / "m.ldr"
    model.write_text(_line(4, "pipe.ldr"))
    with _released(tmp_path / "pipe.ldr"), pytest.raises(bom.LDrawModelError) as info:
        bom.bill_of_materials(path=model)
    assert str(info.value) == (
        f"{tmp_path.resolve() / 'pipe.ldr'} is not a regular file; refusing to read it"
    )

    model.write_text(_line(4, "sub.ldr"))
    rows = bom.bill_of_materials(path=model)["rows"]
    assert [(r["part"], r["color_code"], r["quantity"]) for r in rows] == [
        ("3004.dat", 2, 1)
    ]


def test_the_model_folder_is_listed_once_however_many_sibling_names(
    tmp_path, monkeypatch
):
    """LESSONS 2026-12-14 (security): every distinct sibling name listed the
    model's folder again, so cost grew as names x folder size."""
    for i in range(30):
        (tmp_path / f"other{i}.txt").write_text("")
    (tmp_path / "sub.ldr").write_text(_line(2, "3004.dat"))
    model = tmp_path / "m.ldr"
    names = [f"gone{i}.ldr" for i in range(40)]
    model.write_text("".join(_line(4, n) for n in names) + _line(4, "sub.ldr"))

    listed = []
    real = Path.iterdir

    def counting(self):
        listed.append(self)
        return real(self)

    monkeypatch.setattr(Path, "iterdir", counting)
    result = bom.bill_of_materials(path=model)

    assert listed == [tmp_path.resolve()]
    assert result["total_parts"] == 41
    assert [(r["part"], r["quantity"]) for r in result["rows"][:2]] == [
        ("3004.dat", 1),
        ("gone0.ldr", 1),
    ]


def test_a_symlink_loop_beside_the_model_is_refused_by_the_filesystem(tmp_path):
    """LESSONS 2026-12-14: check_inside used Path.resolve(), which raises
    RuntimeError on a loop before Python 3.13 and was masked as a bug."""
    os.symlink("loop.ldr", tmp_path / "loop.ldr")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.ldr").write_text(BRICK)
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    os.symlink(tmp_path / "outside" / "x.ldr", model_dir / "out.ldr")
    os.symlink("loop.ldr", model_dir / "loop.ldr")
    (model_dir / "sub.ldr").write_text(BRICK)
    model = model_dir / "m.ldr"

    model.write_text(_line(1, "loop.ldr"))
    with pytest.raises(OSError) as info:
        bom.bill_of_materials(path=model)
    assert (type(info.value), info.value.errno) == (OSError, 40)  # ELOOP

    model.write_text(_line(1, "out.ldr"))
    with pytest.raises(bom.LDrawModelError) as refused:
        bom.bill_of_materials(path=model)
    assert str(refused.value) == (
        "reference 'out.ldr' resolves outside the model's directory; refusing to follow it"
    )

    model.write_text(_line(1, "sub.ldr"))
    rows = bom.bill_of_materials(path=model)["rows"]
    assert [(r["part"], r["color_code"]) for r in rows] == [("3001.dat", 4)]


def test_a_part_name_past_name_max_is_not_in_the_library():
    """LESSONS 2026-12-14 (fuzz): is_file() raised ENAMETOOLONG, so a library
    refused the whole model instead of listing that part."""
    long_name = TOO_LONG + ".dat"
    result = bom.bill_of_materials(text=_line(4, long_name) + BRICK, library=LIBRARY)
    assert [(r["part"], r["description"], r["in_library"]) for r in result["rows"]] == [
        ("3001.dat", "Brick  2 x  4", True),
        (long_name, None, False),
    ]
    assert result["parts_not_in_library"] == [long_name]


def test_a_part_rewritten_in_place_is_searched_by_its_new_description(tmp_path):
    """LESSONS 2026-09-18: the search index was cached on the parts FOLDER's
    mtime, which an in-place rewrite does not change."""
    parts = tmp_path / "lib" / "parts"
    parts.mkdir(parents=True)
    part = parts / "9001.dat"
    part.write_text("0 Widget Old\n")
    folder = parts.stat()
    assert bom.search_parts("widget", tmp_path / "lib")["parts"] == [
        {"part": "9001.dat", "description": "Widget Old"}
    ]

    part.write_text("0 Widget Brand New\n")
    old = part.stat().st_mtime_ns
    os.utime(part, ns=(old, old + 10**9))
    os.utime(parts, ns=(folder.st_atime_ns, folder.st_mtime_ns))
    assert bom.search_parts("widget", tmp_path / "lib") == {
        "query": "widget",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "9001.dat", "description": "Widget Brand New"}],
    }
    assert bom.search_parts("old", tmp_path / "lib")["total_matches"] == 0


def test_a_search_limit_that_is_not_an_integer_is_refused_by_name():
    """LESSONS 2026-12-14 (fuzz): a limit of 2.5 passed the range check and
    crashed slicing the hits."""
    for limit in (2.5, True, "3", None):
        with pytest.raises(ValueError) as info:
            bom.search_parts("brick", LIBRARY, limit)
        assert str(info.value) == f"limit must be an integer, got {limit!r}"
    for limit in (0, 201):
        with pytest.raises(ValueError) as info:
            bom.search_parts("brick", LIBRARY, limit)
        assert str(info.value) == f"limit must be between 1 and 200, got {limit}"
    assert bom.search_parts("brick", LIBRARY, 1) == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }


def test_a_non_integer_colour_code_is_named_with_its_line():
    """LESSONS 2026-12-14 (fuzz): `CODE x` escaped parse_ldconfig as a bare
    `invalid literal for int()`, naming neither file nor line."""
    header = "0 LDConfig\n"
    for line, message in (
        ("0 !COLOUR Foo CODE x VALUE #000000", "LDConfig.ldr:2: CODE 'x' is not an integer"),
        ("0 !COLOUR Foo CODE 7 VALUE #000000 ALPHA 0.5", "LDConfig.ldr:2: ALPHA '0.5' is not an integer"),
        ("0 !COLOUR Foo CODE 7 VALUE", "LDConfig.ldr:2: VALUE has no value"),
    ):  # fmt: skip
        with pytest.raises(bom.LDrawLibraryError) as info:
            bom.parse_ldconfig(header + line)
        assert str(info.value) == message
    assert bom.parse_ldconfig(
        header + "0 !COLOUR Foo CODE 7 VALUE #0a0b0c EDGE #333333 ALPHA 128 RUBBER"
    ) == {
        7: {
            "code": 7,
            "name": "Foo",
            "rgb": "#0A0B0C",
            "edge": "#333333",
            "alpha": 128,
            "finish": "RUBBER",
        }
    }


# ========================================================= Blender side


def test_the_camera_frames_the_bounding_sphere_not_the_longest_side(monkeypatch):
    """LESSONS 2026-11-10 (L-M1) / 0.4.0: 2.2 x the longest side does not bound
    a box's diagonal, so a near-cube came back cropped at two edges."""
    script = blender_fake.load(monkeypatch)
    cam = type("Cam", (), {"angle": math.radians(50)})()
    lo, hi = (0.0, 0.0, 0.0), (80.0, 80.0, 76.0)
    radius = 0.5 * math.sqrt(80**2 + 80**2 + 76**2)
    square = script.framing_distance(lo, hi, cam, 64, 64)
    assert square == pytest.approx(1.1 * radius / math.sin(math.radians(25)), rel=1e-12)
    assert square * math.sin(math.radians(25)) > radius  # the sphere is inside
    assert square > 2.2 * 80  # the old distance cropped this cube

    # Positive control: a wide frame is limited by its NARROWER half-angle.
    half_narrow = math.atan(math.tan(math.radians(25)) * 32 / 64)
    assert script.framing_distance(lo, hi, cam, 64, 32) == pytest.approx(
        1.1 * radius / math.sin(half_narrow), rel=1e-12
    )


def test_clip_planes_scale_with_the_camera_distance_issue_14(monkeypatch, tmp_path):
    """0.2.1, #14: the clip planes were left at Blender's defaults, so a model
    under ~4.5 cm sat inside the 0.1 m near plane and rendered blank."""
    tiny = [
        (x, y, z) for x in (0.0, 0.032) for y in (0.0, 0.016) for z in (0.0, 0.0096)
    ]
    fake = blender_fake.FakeBlender(
        monkeypatch, meshes=[blender_fake.obj("MESH", box=tiny)]
    )
    script = blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["blender", "--", "--ldr", str(tmp_path / "m.ldr"), "--out",
         str(tmp_path / "v"), "--azimuths=0", "--resolution", "64"],
    )  # fmt: skip
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    script.main()

    (cam,) = fake.cameras
    distance = 2.2 * 0.5 * math.dist((0, 0, 0), (0.032, 0.016, 0.0096))
    assert (cam.clip_start, cam.clip_end) == (
        pytest.approx(distance / 100, rel=1e-12),
        pytest.approx(distance * 100, rel=1e-12),
    )
    # The model is in front of the near plane: the bug was distance < 0.1 m.
    assert distance < 0.1 and cam.clip_start < distance


def test_an_addon_that_enable_returns_none_for_is_a_failure(monkeypatch):
    """addon_utils.enable signals a missing add-on by returning None (it prints
    and does not raise), so absence of an error was read as success."""
    calls = []

    def enable(name, **kwargs):
        calls.append(name)

    script = blender_fake.load(
        monkeypatch, addon_utils=type("A", (), {"enable": staticmethod(enable)})
    )
    with pytest.raises(RuntimeError) as info:
        script.enable_addon()
    assert (str(info.value), calls) == (
        "ImportLDraw addon not found in Blender addons",
        ["io_scene_importldraw", "importldraw"],
    )

    found = object()
    script.sys.modules["addon_utils"].enable = staticmethod(
        lambda name, **kw: found if name == "importldraw" else None
    )
    assert script.enable_addon() is found


def test_every_azimuth_check_render_request_accepts_parses_in_blender(
    monkeypatch, tmp_path
):
    """Found in this audit. check_render_request accepts any numbers.Real,
    Fraction included (a test pins `Fraction(1, 3)` as accepted), but
    render_ldraw_report builds `--azimuths=` with str(a), and str(Fraction(1, 2))
    is '1/2'. blender_script.main parses each azimuth with float() only after
    the whole import, so the render fails late with `could not convert string
    to float`, the class check_render_request's docstring says it exists to
    stop ("a request Blender would ... reject late"). Fixed: the script reads
    a fraction, and refuses what it cannot read before the import."""
    commands = []

    class Stop(Exception):
        pass

    def spy(cmd, **kwargs):
        commands.append(cmd)
        raise Stop

    monkeypatch.setattr(render.subprocess, "run", spy)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", sys.executable)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)

    def blender_side(azimuth):
        """Run the real render script on the command render built."""
        commands.clear()
        render.check_render_request([azimuth], 8, 64)
        with pytest.raises(Stop):
            render.render_ldraw_report(
                str(model), str(tmp_path / "o.png"), [azimuth], 8, 64
            )
        (cmd,) = commands
        fake = blender_fake.FakeBlender(monkeypatch, meshes=[blender_fake.obj("MESH")])
        script = blender_fake.load(
            monkeypatch,
            bpy=fake.bpy,
            addon_utils=fake.addon_utils,
            mathutils=blender_fake.mathutils_module(),
        )
        monkeypatch.setattr(sys, "argv", cmd)
        monkeypatch.setattr(sys, "stdout", io.StringIO())
        try:
            script.main()
        except ValueError as exc:
            return f"failed: {exc}"
        except SystemExit as exc:
            return f"exit {exc.code}"
        return [j[0] for j in fake.journal].count("render")

    # Positive control: a float half a degree renders one view.
    assert blender_side(0.5) == 1
    assert blender_side(Fraction(1, 2)) == 1


# ============================================================ ldraw-mcp-setup


def test_an_installed_library_is_skipped_without_a_download(
    monkeypatch, tmp_path, capsys
):
    """LESSONS 2026-09-17: the library-already-present early return had no test."""
    net = _Net(
        monkeypatch,
        {setup_cli.LDRAW_LIBRARY_URL: _zip({"ldraw/parts/1.dat": b"0 One\n"})},
    )
    present = tmp_path / "present"
    (present / "parts").mkdir(parents=True)
    (present / "LDConfig.ldr").write_text("0 LDraw.org Configuration File\n")
    assert setup_cli.install_ldraw_library(present) is True
    assert (
        capsys.readouterr().out
        == f"[ldraw] library already present at {present} — skipping\n"
    )
    assert net.requests == []

    # Positive control: a folder without parts/ downloads and installs.
    fresh = tmp_path / "fresh"
    assert setup_cli.install_ldraw_library(fresh) is True
    assert (fresh / "parts" / "1.dat").read_bytes() == b"0 One\n"
    assert net.requests == [(setup_cli.LDRAW_LIBRARY_URL, 120)]


def test_a_library_folder_that_cannot_be_created_is_a_logged_failure(
    monkeypatch, tmp_path, capsys
):
    """LESSONS 2026-12-14 (fuzz): the folder was created before the try, so a
    --ldraw-dir that is a file crashed ldraw-mcp-setup with a traceback."""
    net = _Net(
        monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: _zip({"ldraw/parts/1.dat": b"0\n"})}
    )
    a_file = tmp_path / "file"
    a_file.write_text("")
    under = a_file / "lib"
    for target, reason in ((a_file, "File exists"), (under, "Not a directory")):
        assert setup_cli.install_ldraw_library(target) is False
        assert capsys.readouterr().out == (
            f"[ldraw] cannot create the library folder {target}: {reason}\n"
            "[ldraw] manual step: re-run with --ldraw-dir (or LDRAW_LIBRARY_PATH) "
            "naming a folder that can be created\n"
        )
    assert net.requests == []
    assert setup_cli.install_ldraw_library(tmp_path / "ok") is True


def test_a_tilde_user_that_does_not_exist_is_an_argument_error(
    monkeypatch, tmp_path, capsys
):
    """LESSONS 2026-12-14 (fuzz): setup_cli.main expanded `~nosuchuser` with no
    guard and crashed with RuntimeError."""
    net = _Net(
        monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: _zip({"ldraw/parts/1.dat": b"0\n"})}
    )
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    bad = "~no_such_user_ldraw_mcp_audit/lib"
    monkeypatch.setattr(
        sys, "argv", ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", bad]
    )
    with pytest.raises(SystemExit) as info:
        setup_cli.main()
    assert info.value.code == 2
    assert capsys.readouterr().err.splitlines()[-1] == (
        f"ldraw-mcp-setup: error: library folder {bad!r} starts with a ~ that "
        "names no home folder"
    )
    assert net.requests == []

    # Positive control: `~/lib` under this HOME installs.
    monkeypatch.setattr(
        sys, "argv", ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", "~/lib"]
    )
    setup_cli.main()
    assert (tmp_path / "home" / "lib" / "parts" / "1.dat").is_file()


def test_a_zip_slip_member_is_refused_and_nothing_escapes_29(
    monkeypatch, tmp_path, capsys
):
    """#29: archive member names are untrusted; `..` would write anywhere."""
    lib = tmp_path / "lib"
    evil = _zip({"ldraw/parts/1.dat": b"0\n", "ldraw/../../escaped.txt": b"x"})
    _Net(monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: evil})
    assert setup_cli.install_ldraw_library(lib) is False
    out = capsys.readouterr().out.splitlines()
    assert out[2] == (
        "[ldraw] refusing the downloaded archive: zip member '../../escaped.txt' "
        f"would extract outside {lib}"
    )
    assert not (tmp_path / "escaped.txt").exists()
    assert not (lib / "parts").exists()  # every member is checked before any write

    _Net(
        monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: _zip({"ldraw/parts/1.dat": b"0\n"})}
    )
    assert setup_cli.install_ldraw_library(lib) is True


def test_a_symlink_loop_in_the_install_folder_is_a_logged_failure(
    monkeypatch, tmp_path, capsys
):
    """LESSONS 2026-12-14: _contained used Path.resolve(), so on Python
    3.11/3.12 a looping symlink in the folder raised RuntimeError past the
    installers' except."""
    lib = tmp_path / "lib"
    lib.mkdir()
    os.symlink("loop", lib / "loop")
    _Net(monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: _zip({"ldraw/loop/x.dat": b"0\n"})})
    assert setup_cli.install_ldraw_library(lib) is False
    out = capsys.readouterr().out.splitlines()
    assert out[2].startswith("[ldraw] refusing the downloaded archive: [Errno ")
    assert out[3] == "[ldraw] manual step: download complete.zip from"

    _Net(
        monkeypatch, {setup_cli.LDRAW_LIBRARY_URL: _zip({"ldraw/parts/x.dat": b"0\n"})}
    )
    assert setup_cli.install_ldraw_library(lib) is True


def test_a_failed_addon_download_prints_the_manual_step(monkeypatch, tmp_path, capsys):
    """0c495b2: three addon failures printed no manual step, under a setup
    whose last line says to follow the steps above."""
    addons = tmp_path / "blender" / "4.2" / "scripts" / "addons"
    _Net(monkeypatch, {setup_cli.IMPORTLDRAW_LATEST_API: RELEASE})  # no zip served
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert capsys.readouterr().out.splitlines() == [
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...",
        f"[addon] downloading {ADDON_URL} ...",
        f"[addon] download FAILED: no route to {ADDON_URL}",
        f"[addon] manual step: download the addon zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}",
        "          and install via Blender > Preferences > Add-ons > Install.",
    ]

    _Net(monkeypatch, ADDON_PAGES)
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert (
        addons / "io_scene_importldraw" / "__init__.py"
    ).read_bytes() == b"# addon\n"


def test_a_non_https_asset_url_from_the_release_api_is_refused(monkeypatch, capsys):
    """The asset URL is data from the API response: an http:// or ftp:// one
    must not be fetched."""
    for url in ("http://example.invalid/a.zip", "ftp://example.invalid/a.zip"):
        release = json.dumps(
            {"assets": [{"name": "a.zip", "browser_download_url": url}]}
        )
        _Net(monkeypatch, {setup_cli.IMPORTLDRAW_LATEST_API: release.encode()})
        assert setup_cli._find_addon_asset_url() is None
        assert capsys.readouterr().out == (
            f"[addon] refusing non-https asset URL from the release API: {url!r}\n"
        )
    zipball = json.dumps({"assets": [], "zipball_url": "https://example.invalid/z"})
    _Net(monkeypatch, {setup_cli.IMPORTLDRAW_LATEST_API: zipball.encode()})
    assert setup_cli._find_addon_asset_url() == "https://example.invalid/z"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="install_importldraw_addon skips EVERY addons dir when any one "
    "already has the addon, so a newly installed Blender never gets it",
)
def test_the_addon_is_installed_into_each_blender_that_lacks_it(
    monkeypatch, tmp_path, capsys
):
    """Found in this audit. setup_cli.py's docstring promises the addon goes
    into "every detected Blender addons directory", but
    `if already and not force: return True` skips all of them when ANY one has
    it. After a Blender upgrade (4.1 with the addon, 4.2 without), setup prints
    "already installed in: .../4.1 — skipping", exits 0 with "Setup complete",
    and 4.2 - the one on PATH - fails every render with "ImportLDraw addon not
    found in Blender addons"."""
    base = tmp_path / "home" / ".config" / "blender"
    old, new = base / "4.1" / "scripts" / "addons", base / "4.2" / "scripts" / "addons"

    # Positive control: every dir has it, so nothing is downloaded.
    for d in (old, new):
        (d / "io_scene_importldraw").mkdir(parents=True)
    net = _Net(monkeypatch, ADDON_PAGES)
    assert setup_cli.install_importldraw_addon([old, new]) is True
    assert net.requests == []
    shutil.rmtree(new)
    capsys.readouterr()

    assert setup_cli.install_importldraw_addon([old, new]) is True
    assert (new / "io_scene_importldraw" / "__init__.py").is_file()


# ======================================================= packaging/version


def test_server_info_reports_the_installed_version():
    """0.3.1: serverInfo.version was "" because the server was built without
    one, and 0.1.1 shipped a __version__ of 0.1.0."""

    async def info():
        async with Client(server.mcp) as client:
            return client.server_info

    got = asyncio.run(info())
    assert (got.name, got.version) == ("ldraw", __version__)
    assert __version__ not in ("", "0.0.0")
