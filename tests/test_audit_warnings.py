"""Warnings audit, 2026-12-15: every public path, with warnings as errors.

Each test records every warning raised while a public path runs (filter
"always", then a garbage collection so a leaked file reports before the check)
and compares the list with the exact one expected, beside the exact answer of
the path. Every Blender here is a real executable started by the real
`subprocess.run`: a Python stand-in that writes one view per azimuth from
tests/data/good_render.png. Downloads go to a fake `urlopen`; every folder is
under tmp_path, and no real Blender or its config folder is touched.

Paths that only warn under an interpreter flag (EncodingWarning needs
`-X warn_default_encoding`) or in another locale run in a child Python with
that flag or locale.

The strict xfails are bugs found by this audit, left unfixed here because
other open pull requests touch every source module:

- `render.check_render_request` multiplies the caller's integers as given, so
  numpy fixed-width ints (which `numbers.Integral` admits) overflow: a
  RuntimeWarning, and a request far over the render budget accepted.
- `server.render_ldraw_text` writes the model with the locale's encoding.
- `render.render_ldraw_report` decodes Blender's output with the locale's
  encoding.
"""

import asyncio
import base64
import gc
import io
import json
import os
import subprocess
import sys
import urllib.error
import warnings
import zipfile
from pathlib import Path

import pytest
from mcp.client import Client
from PIL import Image

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server, setup_cli

pytestmark = pytest.mark.filterwarnings("error")

DATA = Path(__file__).resolve().parent / "data"
LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"  # 200 x 200 RGBA
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
DISABLED = "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"
BUDGET = (
    "resolution^2 x samples x views = {} is over the render budget of "
    "134217728; lower one of them"
)
REPORT = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}\n'

STAND_IN = """\
import json, shutil, sys, time
from pathlib import Path

me = Path(sys.argv[0])
plan = json.loads(me.with_suffix(".json").read_text(encoding="utf-8"))
with open(me.with_suffix(".ran"), "a", encoding="utf-8") as ran:
    ran.write("ran\\n")
time.sleep(plan["sleep"])
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
if plan["views"]:
    for i in range(len(azimuths.split(","))):
        shutil.copyfile(plan["view"], f"{out}_{i}.png")
sys.stdout.buffer.write(plan["stdout"].encode("utf-8"))
sys.stderr.buffer.write(plan["stderr"].encode("utf-8"))
sys.exit(plan["exit"])
"""


def _blender(folder, *, stdout=REPORT, stderr="", exit=0, views=True, sleep=0):
    """A real executable named `blender` in `folder`; `<it>.ran` counts runs."""
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN, encoding="utf-8")
    program.chmod(0o755)
    plan = {
        "view": str(VIEW),
        "stdout": stdout,
        "stderr": stderr,
        "exit": exit,
        "views": views,
        "sleep": sleep,
    }
    program.with_suffix(".json").write_text(json.dumps(plan), encoding="utf-8")
    return program


def _runs(program):
    ran = program.with_suffix(".ran")
    return len(ran.read_text(encoding="utf-8").splitlines()) if ran.exists() else 0


def _recorded(fn, *args, **kwargs):
    """(what `fn` returned or raised, [(category, message)] it warned)."""
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        try:
            outcome = ("returned", fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - the outcome is compared whole
            outcome = (type(exc).__name__, str(exc))
        gc.collect()
    return outcome, [(w.category.__name__, str(w.message)) for w in caught]


def _call(tool, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def _texts(result):
    return [b.text for b in result.content if b.type == "text"]


def _image_sizes(result):
    sizes = []
    for block in result.content:
        if block.type == "image":
            with Image.open(io.BytesIO(base64.b64decode(block.data))) as im:
                sizes.append((block.mime_type, im.size, im.mode))
    return sizes


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """A stand-in Blender and the fixture library, named by the overrides."""
    blender = _blender(tmp_path / "bin")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    model = tmp_path / "model.ldr"
    model.write_text(BRICK, encoding="utf-8")
    return {"blender": blender, "model": model}


# ------------------------------------------------------------------ imports


def test_every_module_imports_with_every_warning_an_error(tmp_path):
    code = (
        "import ldraw_mcp.bom, ldraw_mcp.render, ldraw_mcp.server, "
        "ldraw_mcp.setup_cli; print(ldraw_mcp.server.mcp.name)"
    )
    clean = subprocess.run(
        [sys.executable, "-X", "dev", "-W", "error", "-c", code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        check=False,
    )
    assert (clean.returncode, clean.stdout, clean.stderr) == (0, "ldraw\n", "")
    # Control: the same interpreter flags turn a warning at import into a failure.
    warned = subprocess.run(
        [
            sys.executable,
            "-X",
            "dev",
            "-W",
            "error",
            "-c",
            "import warnings; warnings.warn('old', DeprecationWarning)",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=tmp_path,
        check=False,
    )
    assert warned.returncode == 1
    assert warned.stderr.splitlines()[-1] == "DeprecationWarning: old"


# ------------------------------------------------------------------ render


def test_a_render_through_the_mcp_client_warns_nothing(stack, monkeypatch):
    outcome, warned = _recorded(
        _call,
        "render_ldraw_file",
        {"path": str(stack["model"]), "resolution": 64, "samples": 1},
    )
    assert warned == []
    assert outcome[0] == "returned"
    result = outcome[1]
    assert (result.is_error, _texts(result)) == (False, [])
    assert _image_sizes(result) == [("image/png", (400, 200), "RGB")]
    assert _runs(stack["blender"]) == 1

    # Control: a view left open is seen, through the worker thread the MCP
    # server runs tools on.
    spread = ldraw_render._frame_spread

    def leaky(png_path):
        open(png_path, "rb")  # noqa: SIM115 - the leak is the point
        return spread(png_path)

    monkeypatch.setattr(ldraw_render, "_frame_spread", leaky)
    outcome, warned = _recorded(
        _call, "render_ldraw_text", {"ldr": BRICK, "resolution": 64, "samples": 1}
    )
    assert _image_sizes(outcome[1]) == [("image/png", (400, 200), "RGB")]
    assert [category for category, _ in warned] == ["ResourceWarning"] * 2
    assert all(m.startswith("unclosed file <_io.BufferedReader") for _, m in warned)


def test_a_render_with_a_missing_part_warns_nothing_and_names_it(stack, tmp_path):
    _blender(
        stack["blender"].parent,
        stdout='LDRAW_MCP_REPORT {"missing": ["9999.dat"], "refused": []}\n',
    )
    outcome, warned = _recorded(
        _call,
        "render_ldraw_file",
        {"path": str(stack["model"]), "azimuths": "0,90,180", "resolution": 64},
    )
    assert warned == []
    result = outcome[1]
    assert _image_sizes(result) == [("image/png", (600, 200), "RGB")]
    assert _texts(result) == [server._missing_files_warning(("9999.dat",))]


def test_each_way_a_render_fails_warns_nothing(stack, tmp_path, monkeypatch):
    model, out = str(stack["model"]), str(tmp_path / "out.png")
    folder = stack["blender"].parent

    _blender(folder, sleep=30)
    assert _recorded(
        ldraw_render.render_ldraw_report, model, out, resolution=64, timeout=1
    ) == (("LDrawRenderError", "blender render timed out after 1s"), [])

    _blender(folder, stdout="", stderr="Error: no add-on\n", exit=1, views=False)
    assert _recorded(ldraw_render.render_ldraw_report, model, out, resolution=64) == (
        (
            "LDrawRenderError",
            "blender render failed (exit 1, missing 2 view(s)):\nError: no add-on",
        ),
        [],
    )

    _blender(folder, stdout="")
    assert _recorded(ldraw_render.render_ldraw_report, model, out, resolution=64) == (
        (
            "LDrawRenderError",
            (
                "blender rendered but the render script did not report which "
                "referenced files it could not find; blender_script.py and "
                "render.py are out of step"
            ),
        ),
        [],
    )
    assert not Path(out).exists()

    not_executable = folder / "plain"
    not_executable.write_text("", encoding="utf-8")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(not_executable))
    assert _recorded(ldraw_render.render_ldraw_report, model, out, resolution=64) == (
        (
            "LDrawRenderError",
            (
                f"cannot execute blender at {str(not_executable)!r}: Permission "
                "denied (set LDRAW_MCP_BLENDER to the blender binary)"
            ),
        ),
        [],
    )

    # Control: the same stack renders when Blender behaves.
    _blender(folder)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(folder / "blender"))
    outcome, warned = _recorded(
        ldraw_render.render_ldraw_report, model, out, resolution=64
    )
    assert (outcome, warned) == (
        ("returned", ldraw_render.RenderResult(out, ())),
        [],
    )
    with Image.open(out) as im:
        assert (im.size, im.mode) == ((400, 200), "RGB")


def test_a_numpy_request_within_the_budget_renders_without_a_warning(stack):
    np = pytest.importorskip("numpy")
    out = str(stack["model"].with_suffix(".png"))
    outcome, warned = _recorded(
        ldraw_render.render_ldraw_report,
        str(stack["model"]),
        out,
        azimuths=np.array([-60.0, 120.0]),
        samples=np.int64(24),
        resolution=np.int64(640),
    )
    assert (outcome, warned) == (("returned", ldraw_render.RenderResult(out, ())), [])
    # Control: int64 over the budget is refused like a Python int.
    assert _recorded(
        ldraw_render.check_render_request,
        [0.0] * 8,
        np.int64(1024),
        np.int64(2048),
    ) == (("ValueError", BUDGET.format(2048 * 2048 * 1024 * 8)), [])


@pytest.mark.xfail(
    strict=True,
    raises=RuntimeWarning,
    reason="render.py:224 multiplies numpy int32 resolution/samples in int32: "
    "overflow RuntimeWarning instead of the budget refusal",
)
def test_an_int32_request_over_the_budget_is_refused_not_overflowed():
    np = pytest.importorskip("numpy")
    # Controls: the same request in Python ints is refused, and an int32
    # request inside the budget passes.
    with pytest.raises(ValueError) as python_ints:
        ldraw_render.check_render_request([0.0], 1024, 2048)
    assert str(python_ints.value) == BUDGET.format(2048 * 2048 * 1024)
    assert ldraw_render.check_render_request([0.0], np.int32(24), np.int32(640)) is None

    with pytest.raises(ValueError) as int32s:
        ldraw_render.check_render_request([0.0], 1024, np.int32(2048))
    assert str(int32s.value) == BUDGET.format(2048 * 2048 * 1024)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.py:224 int32 overflow wraps the work to 0, so Blender is "
    "started for a request 32x over the render budget",
)
def test_an_int32_request_over_the_budget_never_starts_blender(stack, tmp_path):
    np = pytest.importorskip("numpy")
    model, out = str(stack["model"]), str(tmp_path / "out.png")

    def attempt(samples, resolution):
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                result = ldraw_render.render_ldraw_report(
                    model, out, azimuths=[0.0], samples=samples, resolution=resolution
                )
            except ValueError as exc:
                return ("refused", str(exc))
            return ("rendered", result.missing_files)

    # Control: inside the budget, int32 renders once.
    assert attempt(np.int32(1), np.int32(64)) == ("rendered", ())
    assert _runs(stack["blender"]) == 1

    assert attempt(np.int32(1024), np.int32(2048)) == (
        "refused",
        BUDGET.format(2048 * 2048 * 1024),
    )
    assert _runs(stack["blender"]) == 1


# ------------------------------------------------------------------ queries


def test_the_queries_warn_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(LIBRARY))
    model = tmp_path / "house.mpd"
    model.write_text(
        "0 FILE house.mpd\n1 1 0 0 0 1 0 0 0 1 0 0 0 1 wall.ldr\n"
        "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3004.dat\n"
        "0 FILE wall.ldr\n1 16 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
        "1 0x2FF8800 0 0 0 1 0 0 0 1 0 0 0 1 nope.dat\n",
        encoding="utf-8",
    )
    outcome, warned = _recorded(_call, "bill_of_materials", {"path": str(model)})
    assert warned == []
    rows = outcome[1].structured_content["rows"]
    assert [
        (r["part"], r["color_code"], r["color_name"], r["quantity"]) for r in rows
    ] == [
        ("3001.dat", 1, "Blue", 1),
        ("3004.dat", 4, "Red", 1),
        ("nope.dat", 0x2FF8800, None, 1),
    ]
    assert outcome[1].structured_content["parts_not_in_library"] == ["nope.dat"]

    outcome, warned = _recorded(
        _call, "search_parts", {"query": "brick 2 x", "limit": 1}
    )
    assert warned == []
    assert outcome[1].structured_content == {
        "query": "brick 2 x",
        "total_matches": 2,
        "truncated": True,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }

    outcome, warned = _recorded(_call, "lookup_color", {"query": "0x2FF8800"})
    assert warned == []
    assert outcome[1].structured_content["matches"] == [
        {
            "code": 0x2FF8800,
            "name": None,
            "rgb": "#FF8800",
            "edge": None,
            "alpha": None,
            "finish": None,
            "direct": True,
        }
    ]

    # Control: a refused model reaches the caller, still without a warning.
    model.write_text(
        "0 FILE a.ldr\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 a.ldr\n", encoding="utf-8"
    )
    outcome, warned = _recorded(_call, "bill_of_materials", {"path": str(model)})
    assert warned == []
    assert _texts(outcome[1]) == [
        "Error executing tool bill_of_materials: sub-model reference cycle: a.ldr -> a.ldr"
    ]

    outcome, warned = _recorded(_call, "check_renderer", {})
    assert warned == []
    assert _texts(outcome[1])[0].splitlines()[1] == f"ldraw library: {LIBRARY}"


# ------------------------------------------------------------------ setup


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_setup_installs_with_no_warning_and_fails_with_none(
    tmp_path, monkeypatch, capsys
):
    library_zip = _zip(
        {"ldraw/LDConfig.ldr": "0 LDConfig\n", "ldraw/parts/3001.dat": "0 Brick\n"}
    )
    addon_zip = _zip(
        {
            "ImportLDraw-1.2/__init__.py": "bl_info = {}\n",
            "ImportLDraw-1.2/loadldraw/loadldraw.py": "# loader\n",
        }
    )
    asset = "https://example.invalid/importldraw-1.2.zip"
    release = json.dumps({"assets": [{"name": "i.zip", "browser_download_url": asset}]})
    served = {
        setup_cli.LDRAW_LIBRARY_URL: library_zip,
        setup_cli.IMPORTLDRAW_LATEST_API: release.encode(),
        asset: addon_zip,
    }
    fetched = []

    def urlopen(req, timeout):
        url = getattr(req, "full_url", req)
        fetched.append(url)
        if url not in served:
            raise urllib.error.URLError("offline")
        return io.BytesIO(served[url])

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    home = tmp_path / "home"
    (home / ".config" / "blender" / "4.2").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    library = tmp_path / "lib"
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--ldraw-dir", str(library)])

    outcome, warned = _recorded(setup_cli.main)
    assert (outcome, warned) == (("returned", None), [])
    addon = home / ".config" / "blender" / "4.2" / "scripts" / "addons"
    dest = addon / "io_scene_importldraw"
    assert capsys.readouterr().out.splitlines() == [
        f"[ldraw] downloading {setup_cli.LDRAW_LIBRARY_URL} ...",
        "[ldraw] unzipping (0 MB) ...",
        f"[ldraw] installed at {library}",
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...",
        f"[addon] downloading {asset} ...",
        f"[addon] installing into {dest}",
        "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed.",
        "",
        "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)",
        'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"',
    ]
    assert (library / "parts" / "3001.dat").read_text(encoding="utf-8") == "0 Brick\n"
    assert (dest / "loadldraw" / "loadldraw.py").read_text(
        encoding="utf-8"
    ) == "# loader\n"
    assert fetched == [
        setup_cli.LDRAW_LIBRARY_URL,
        setup_cli.IMPORTLDRAW_LATEST_API,
        asset,
    ]

    # Control: an archive that is not a zip and a failed download both end
    # setup with exit 1, still without a warning.
    served[setup_cli.LDRAW_LIBRARY_URL] = b"not a zip"
    del served[setup_cli.IMPORTLDRAW_LATEST_API]
    monkeypatch.setattr(
        sys,
        "argv",
        ["ldraw-mcp-setup", "--ldraw-dir", str(tmp_path / "lib2"), "--force"],
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(SystemExit) as exited:
            setup_cli.main()
        gc.collect()
    assert (exited.value.code, caught) == (1, [])
    out = capsys.readouterr().out.splitlines()
    assert "[ldraw] refusing the downloaded archive: File is not a zip file" in out
    assert "[addon] could not query GitHub release: <urlopen error offline>" in out
    assert (
        out[-1] == "Setup finished with warnings — see messages above for manual steps."
    )


# ------------------------------------------------- locale and default encoding
#
# A child Python, so the flag or locale applies to the whole interpreter. Its
# answers are printed as ASCII JSON so they survive any locale.

CHILD_TOOLS = """\
import asyncio, json, sys
from mcp.client import Client
from ldraw_mcp import server

async def go(tool, args):
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, args)
    return [b.text for b in result.content if b.type == "text"]

calls = json.loads(sys.argv[1])
print(json.dumps([asyncio.run(go(tool, args)) for tool, args in calls]))
"""

CHILD_RENDER = """\
import json, locale, sys
from ldraw_mcp import render
answers = [locale.getencoding()]
for model in sys.argv[1:]:
    try:
        r = render.render_ldraw_report(model, model + ".png", samples=1, resolution=64)
        answers.append(["rendered", list(r.missing_files)])
    except Exception as exc:
        answers.append([type(exc).__name__, str(exc)])
print(json.dumps(answers))
"""

ENCODING_WARNING = ["-X", "warn_default_encoding", "-W", "error::EncodingWarning"]
ASCII_LOCALE = {
    "LC_ALL": "C",
    "LANG": "C",
    "PYTHONCOERCECLOCALE": "0",
    "PYTHONUTF8": "0",
}
WURFEL = "0 Würfel\n" + BRICK

ascii_locale_only = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="LC_ALL=C is ASCII on glibc"
)


def _child(tmp_path, script, argv, *, flags=(), env=None):
    environ = {
        k: v for k, v in os.environ.items() if not k.startswith(("LC_", "PYTHONIO"))
    }
    environ.update(env or {})
    proc = subprocess.run(
        [sys.executable, *flags, "-c", script, *argv],
        capture_output=True,
        cwd=tmp_path,
        env=environ,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(proc.stdout)


def _tools(tmp_path, calls, **kwargs):
    env = {"LDRAW_MCP_DISABLE": "1", **kwargs.pop("env", {})}
    return _child(tmp_path, CHILD_TOOLS, [json.dumps(calls)], env=env, **kwargs)


def _refused(tool, text):
    return [f"Error executing tool {tool}: {text}"]


def test_the_children_reach_the_tools_under_each_flag_and_locale(tmp_path):
    model = tmp_path / "model.ldr"
    model.write_text(WURFEL, encoding="utf-8")
    calls = [
        ["render_ldraw_file", {"path": str(model)}],
        ["render_ldraw_text", {"ldr": BRICK}],
        ["bill_of_materials", {"ldr": WURFEL}],
    ]
    bom = _tools(tmp_path, [calls[2]])[0]
    assert len(bom) == 1 and json.loads(bom[0])["total_parts"] == 1
    expected = [_refused(c[0], DISABLED) for c in calls[:2]] + [bom]
    assert _tools(tmp_path, calls) == expected
    assert _tools(tmp_path, calls[:1] + calls[2:], flags=ENCODING_WARNING) == [
        expected[0],
        bom,
    ]
    if sys.platform.startswith("linux"):
        assert _tools(tmp_path, calls, env=ASCII_LOCALE) == expected
        # The child the locale tests run in really is ASCII.
        assert _child(tmp_path, CHILD_RENDER, [], env=ASCII_LOCALE) == [
            "ANSI_X3.4-1968"
        ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server.py:207 write_text(ldr) has no encoding: EncodingWarning, "
    "masked as 'Error executing tool render_ldraw_text'",
)
def test_render_ldraw_text_names_its_encoding(tmp_path):
    model = tmp_path / "model.ldr"
    model.write_text(BRICK, encoding="utf-8")
    answers = _tools(
        tmp_path,
        [
            ["render_ldraw_file", {"path": str(model)}],
            ["render_ldraw_text", {"ldr": BRICK}],
        ],
        flags=ENCODING_WARNING,
    )
    assert answers[0] == _refused("render_ldraw_file", DISABLED)  # control
    assert answers[1] == _refused("render_ldraw_text", DISABLED)


@ascii_locale_only
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server.py:207 writes the model in the locale's codec: non-ASCII "
    "text is refused with 'ascii' codec can't encode",
)
def test_render_ldraw_text_takes_non_ascii_text_in_any_locale(tmp_path):
    answers = _tools(
        tmp_path,
        [
            ["render_ldraw_text", {"ldr": BRICK}],
            ["bill_of_materials", {"ldr": WURFEL}],
            ["render_ldraw_text", {"ldr": WURFEL}],
        ],
        env=ASCII_LOCALE,
    )
    assert answers[0] == _refused("render_ldraw_text", DISABLED)  # control
    assert json.loads(answers[1][0])["total_parts"] == 1  # the text is a model
    assert answers[2] == _refused("render_ldraw_text", DISABLED)


def _render_env(tmp_path, **plan):
    blender = _blender(tmp_path / "bin", **plan)
    return {
        "LDRAW_MCP_BLENDER": str(blender),
        "LDRAW_LIBRARY_PATH": str(LIBRARY),
        "LDRAW_MCP_DISABLE": "0",
    }


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.py:360 subprocess.run(text=True) has no encoding: "
    "EncodingWarning on every render",
)
def test_render_ldraw_report_names_the_encoding_of_blenders_output(tmp_path):
    model = tmp_path / "model.ldr"
    model.write_text(BRICK, encoding="utf-8")
    env = _render_env(tmp_path)
    # Control: unflagged, the same child renders.
    assert _child(tmp_path, CHILD_RENDER, [str(model)], env=env)[1:] == [
        ["rendered", []]
    ]
    answers = _child(
        tmp_path, CHILD_RENDER, [str(model)], flags=ENCODING_WARNING, env=env
    )
    assert answers[1:] == [["rendered", []]]


@ascii_locale_only
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.py:360 decodes Blender's output in the locale's codec: a "
    "non-ASCII byte replaces the failure report with 'ascii' codec can't decode",
)
def test_a_blender_failure_is_reported_whatever_bytes_it_printed(tmp_path):
    ascii_model = tmp_path / "a" / "model.ldr"
    other_model = tmp_path / "b" / "model.ldr"
    for model, where in ((ascii_model, "/home/user"), (other_model, "/home/jürgen")):
        model.parent.mkdir()
        model.write_text(BRICK, encoding="utf-8")
        stderr = f'  File "{where}/blender_script.py", line 1\nRuntimeError: boom\n'
        _blender(model.parent / "bin", stdout="", stderr=stderr, exit=1, views=False)
    answers = []
    for model in (ascii_model, other_model):
        env = {
            **ASCII_LOCALE,
            "LDRAW_MCP_BLENDER": str(model.parent / "bin" / "blender"),
            "LDRAW_LIBRARY_PATH": str(LIBRARY),
            "LDRAW_MCP_DISABLE": "0",
        }
        answers += _child(tmp_path, CHILD_RENDER, [str(model)], env=env)[1:]

    def failed(where):
        return [
            "LDrawRenderError",
            (
                "blender render failed (exit 1, missing 2 view(s)):\n"
                f'  File "{where}/blender_script.py", line 1\nRuntimeError: boom'
            ),
        ]

    assert answers[0] == failed("/home/user")  # control
    assert answers[1] == failed("/home/jürgen")
