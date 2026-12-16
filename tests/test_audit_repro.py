"""Reproducibility audit, 2026-12-15: the same inputs give the same bytes.

The property under test: a model, a library and a request give byte-identical
answers across runs, processes, hash seeds (PYTHONHASHSEED), locales,
directory listing orders and cache histories. Each test that passes pins one
way the property holds; each strict xfail reproduces one way it does not.

How the controls are kept apart from the bug: in an xfail test every positive
control goes through `_control`, which calls `pytest.fail` (not an
AssertionError), and each xfail names `raises=AssertionError`. So a broken
control is reported as a failure, never counted as the expected one; only the
final plain `assert`, the bug itself, can make an xfail test XFAIL.

Nothing is installed and no network is reached: downloads are replaced with
in-memory zips, Blender is a Python stand-in on disk (a real executable run by
the real `subprocess.run`) or `blender_fake`, and every path is under tmp_path.
"""

import asyncio
import base64
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import zipfile
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from blender_fake import FakeBlender, Matrix, obj
from mcp.client import Client

from ldraw_mcp import bom, render, server, setup_cli

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
WELL_FORMED = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}'

# The locales a server can be started under. Python turns UTF-8 mode on by
# itself under the C locale, so the ASCII one has to say it is not wanted.
UTF8_LOCALE = {"PYTHONUTF8": "1"}
ASCII_LOCALE = {
    "LC_ALL": "C",
    "LANG": "C",
    "PYTHONUTF8": "0",
    "PYTHONCOERCECLOCALE": "0",
}
_CONTROLLED = (
    "PYTHONHASHSEED",
    "PYTHONUTF8",
    "PYTHONCOERCECLOCALE",
    "PYTHONIOENCODING",
    "LC_ALL",
    "LC_CTYPE",
    "LANG",
)


def _control(ok: bool, what: str) -> None:
    """A positive control in an xfail test: fails the test outright, so it is
    never mistaken for the bug the xfail expects."""
    if not ok:
        pytest.fail(f"positive control failed: {what}")


def _line(colour, name: str) -> str:
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}\n"


def _python(tmp_path: Path, script: str, *args: str, env: dict, name: str):
    """Run `script` in a fresh interpreter with only `env` changed from this
    one's environment (the hash seed and locale variables cleared first)."""
    path = tmp_path / f"{name}.py"
    path.write_text(script, encoding="utf-8")
    full = {k: v for k, v in os.environ.items() if k not in _CONTROLLED}
    full.update(env)
    return subprocess.run(
        [sys.executable, str(path), *args],
        cwd=tmp_path,
        env=full,
        capture_output=True,
        timeout=300,
        check=False,
    )


def _ok(proc) -> bytes:
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return proc.stdout


# --------------------------------------------------------------------------
# hash seeds: every query, in-process and through a real MCP client
# --------------------------------------------------------------------------

MAIN_MPD = (
    "0 FILE main.ldr\n"
    + _line(4, "sub.ldr")
    + _line(1, "sub.ldr")
    + _line(999, "3002.dat")
    + _line("0x2FF8800", "9999.dat")
    + _line(71, "wing.ldr")
    + "0 FILE sub.ldr\n"
    + _line(16, "3001.dat")
    + _line(15, "3004.dat")
)
WING = _line(16, "3001.dat") * 2
CYCLE = "0 FILE a.ldr\n" + _line(4, "b.ldr") + "0 FILE b.ldr\n" + _line(4, "a.ldr")

SEED_PROBE = """\
import asyncio, json, sys
from pathlib import Path
from mcp.client import Client
from ldraw_mcp import bom, server

lib, model, cycle = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
out = {
    "bom_path": bom.bill_of_materials(path=model, library=lib),
    "bom_text": bom.bill_of_materials(text=model.read_text(), library=lib),
    "colour_name": bom.lookup_colour("blue", lib),
    "colour_direct": bom.lookup_colour("0x2FF8800", lib),
    "search": bom.search_parts("brick", lib, limit=2),
}
try:
    bom.bill_of_materials(text=cycle)
except bom.LDrawModelError as exc:
    out["cycle"] = str(exc)

async def calls():
    async with Client(server.mcp) as client:
        answers = []
        for tool, args in [
            ("bill_of_materials", {"path": str(model)}),
            ("lookup_color", {"query": "red"}),
            ("search_parts", {"query": "brick"}),
            ("bill_of_materials", {"ldr": cycle}),
        ]:
            result = await client.call_tool(tool, args)
            answers.append([b.text for b in result.content])
        return answers

out["mcp"] = asyncio.run(calls())
print(hash("ldraw-mcp"))
sys.stdout.write(json.dumps(out))
"""


def _row(part, description, code, name, rgb, known, qty):
    return {
        "part": part,
        "description": description,
        "in_library": description is not None,
        "color_code": code,
        "color_name": name,
        "color_rgb": rgb,
        "color_known": known,
        "quantity": qty,
    }


def test_every_query_answers_the_same_bytes_under_every_hash_seed(tmp_path):
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    (model_dir / "main.ldr").write_text(MAIN_MPD)
    (model_dir / "wing.ldr").write_text(WING)
    (model_dir / "notes.txt").write_text("not a model\n")

    env = {"LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY), "HOME": str(tmp_path)}
    args = (str(FIXTURE_LIBRARY), str(model_dir / "main.ldr"), CYCLE)
    runs = {
        seed: _ok(
            _python(
                tmp_path,
                SEED_PROBE,
                *args,
                env=env | {"PYTHONHASHSEED": seed},
                name="seed_probe",
            )
        )
        for seed in ("0", "1", "2", "4242")
    }
    hashes = {seed: out.split(b"\n", 1)[0] for seed, out in runs.items()}
    answers = {seed: out.split(b"\n", 1)[1] for seed, out in runs.items()}

    # Control: the seed reached each process (str hashes differ), so equal
    # answers below are not four runs of one seed.
    assert len(set(hashes.values())) == 4
    # The property: byte-identical, dict order included.
    assert len(set(answers.values())) == 1, answers

    # Exact value, so the four agree on the right answer and not on an error.
    got = json.loads(answers["0"])
    direct = 0x2FF8800
    assert got["bom_path"] == {
        "model": "main.ldr",
        "library": str(FIXTURE_LIBRARY),
        "rows": [
            _row("3001.dat", "Brick  2 x  4", 1, "Blue", "#1E5AA8", True, 1),
            _row("3001.dat", "Brick  2 x  4", 4, "Red", "#B40000", True, 1),
            _row(
                "3001.dat", "Brick  2 x  4", 71, "Light_Bluish_Grey", "#969696", True, 2
            ),
            _row("3002.dat", "Brick  2 x  3", 999, None, None, False, 1),
            _row("3004.dat", "Brick  1 x  2", 15, "White", "#F4F4F4", True, 2),
            _row("9999.dat", None, direct, None, "#FF8800", True, 1),
        ],
        "total_parts": 8,
        "unknown_color_codes": [999],
        "parts_not_in_library": ["9999.dat"],
    }
    assert got["cycle"] == "sub-model reference cycle: a.ldr -> b.ldr -> a.ldr"
    assert got["search"] == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3002.dat", "description": "Brick  2 x  3"},
        ],
    }
    assert got["colour_direct"]["matches"] == [
        {
            "code": direct,
            "name": None,
            "rgb": "#FF8800",
            "edge": None,
            "alpha": None,
            "finish": None,
            "direct": True,
        }
    ]
    # Cross-process: what each child answered is what this process answers.
    assert got["bom_path"] == bom.bill_of_materials(
        path=model_dir / "main.ldr", library=FIXTURE_LIBRARY
    )
    assert got["colour_name"] == bom.lookup_colour("blue", FIXTURE_LIBRARY)
    # And the MCP answers carry the same rows the library call gave.
    assert json.loads(got["mcp"][0][0]) == got["bom_path"]
    assert got["mcp"][3] == [
        "Error executing tool bill_of_materials: " + got["cycle"],
    ]


# --------------------------------------------------------------------------
# directory listing order
# --------------------------------------------------------------------------


def _iterdir_sorted(*, reverse: bool):
    """Path.iterdir in a fixed order, so a test chooses the order the
    filesystem would otherwise choose (ext4: hash order, per filesystem)."""
    real = Path.iterdir

    def iterdir(self):
        return iter(sorted(real(self), key=lambda p: p.name, reverse=reverse))

    return iterdir


def _bom_both_orders(monkeypatch, model: Path) -> tuple[dict, dict]:
    answers = []
    for reverse in (False, True):
        with monkeypatch.context() as m:
            m.setattr(Path, "iterdir", _iterdir_sorted(reverse=reverse))
            answers.append(bom.bill_of_materials(path=model))
    return answers[0], answers[1]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom._Model._listing keeps whichever of two case-variant sibling "
    "files the directory lists first, so the parts list follows readdir order",
)
def test_a_sibling_model_is_found_the_same_whatever_order_its_folder_lists_in(
    tmp_path, monkeypatch
):
    # Control: siblings whose names differ by more than case give the same
    # parts list in both orders, and the right one.
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "main.ldr").write_text(_line(4, "Sub.ldr") + _line(1, "other.ldr"))
    (plain / "sub.ldr").write_text(_line(16, "3001.dat"))
    (plain / "other.ldr").write_text(_line(16, "3002.dat"))
    forward, backward = _bom_both_orders(monkeypatch, plain / "main.ldr")
    _control(forward == backward, f"{forward} != {backward}")
    _control(
        [(r["part"], r["color_code"]) for r in forward["rows"]]
        == [("3001.dat", 4), ("3002.dat", 1)],
        f"plain folder rows {forward['rows']}",
    )

    # The bug: `Sub.ldr` and `sub.ldr` side by side (a case-sensitive
    # filesystem, e.g. a model unpacked from an archive made on one). The
    # model names `sub.ldr`; which file is counted depends on listing order.
    clash = tmp_path / "clash"
    clash.mkdir()
    (clash / "main.ldr").write_text(_line(4, "sub.ldr"))
    (clash / "Sub.ldr").write_text(_line(16, "3001.dat"))
    (clash / "sub.ldr").write_text(_line(16, "3002.dat"))
    if len(list(clash.iterdir())) != 3:
        pytest.skip("case-insensitive filesystem: Sub.ldr and sub.ldr are one file")
    forward, backward = _bom_both_orders(monkeypatch, clash / "main.ldr")
    assert forward == backward


class _ScanDir:
    """os.scandir's context manager over a fixed list of real entries."""

    def __init__(self, entries):
        self.entries = entries

    def __enter__(self):
        return iter(self.entries)

    def __exit__(self, *exc):
        return False


def test_search_answers_the_same_whatever_order_the_parts_folder_lists_in(
    tmp_path, monkeypatch
):
    lib = tmp_path / "lib"
    parts = lib / "parts"
    parts.mkdir(parents=True)
    (parts / "3001.dat").write_text("0 Brick  2 x  4\n")
    (parts / "3002.dat").write_text("0 Brick  2 x  3\n")
    (parts / "3001.DAT").write_text("0 Brick 2 x 4 upper-case name\n")
    (parts / "3003.dat").write_text("0 Plate  2 x  2\n")
    (parts / "readme.txt").write_text("0 Brick notes\n")
    if len(list(parts.iterdir())) != 5:
        pytest.skip("case-insensitive filesystem: 3001.dat and 3001.DAT are one file")

    real = os.scandir
    answers = []
    for reverse in (False, True):

        def scandir(path, reverse=reverse):
            with real(path) as listing:
                entries = sorted(listing, key=lambda e: e.name, reverse=reverse)
            return _ScanDir(entries)

        with monkeypatch.context() as m:
            m.setattr(os, "scandir", scandir)
            answers.append(bom.search_parts("brick", lib, limit=200))

    assert answers[0] == answers[1] == bom.search_parts("brick", lib, limit=200)
    assert answers[0] == {
        "query": "brick",
        "total_matches": 3,
        "truncated": False,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3001.dat", "description": "Brick 2 x 4 upper-case name"},
            {"part": "3002.dat", "description": "Brick  2 x  3"},
        ],
    }


# --------------------------------------------------------------------------
# cache history
# --------------------------------------------------------------------------


def _colour(code, name, rgb):
    return {
        "code": code,
        "name": name,
        "rgb": rgb,
        "edge": "#333333",
        "alpha": None,
        "finish": None,
    }


def _ldconfig(name: str, rgb: str) -> str:
    return f"0 !COLOUR {name} CODE 4 VALUE {rgb} EDGE #333333\n"


def _keep_mtime(path: Path, text: str, mtime_ns: int) -> None:
    """Rewrite `path` and give it `mtime_ns`: what a filesystem with a coarse
    clock (FAT's 2 s, HFS+'s 1 s, a network mount) records for two writes
    in one tick, and what `cp -p`, `rsync -t` or `unzip` leave behind."""
    path.write_text(text)
    os.utime(path, ns=(mtime_ns, mtime_ns))


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom._colours_cached is keyed on LDConfig.ldr's mtime alone, so a "
    "rewrite at the same mtime (any size) is answered from the old file",
)
def test_a_rewritten_ldconfig_is_read_again_like_a_rewritten_part(tmp_path):
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    config = lib / "LDConfig.ldr"
    _keep_mtime(config, _ldconfig("Red", "#B40000"), 1_700_000_000_000_000_000)
    _control(
        bom.lookup_colour("4", lib)["matches"] == [_colour(4, "Red", "#B40000")],
        "first read of LDConfig.ldr",
    )

    # Control: a rewrite with a new mtime is read again.
    _keep_mtime(config, _ldconfig("Green", "#00852B"), 1_700_000_001_000_000_000)
    _control(
        bom.lookup_colour("4", lib)["matches"] == [_colour(4, "Green", "#00852B")],
        "a rewrite with a later mtime",
    )

    # Control: the part-header cache, beside it, does notice a rewrite at the
    # same mtime when the size changed (it keys on both).
    part = lib / "parts" / "3001.dat"
    _keep_mtime(part, "0 Brick\n", 1_700_000_000_000_000_000)
    first = bom.search_parts("brick", lib)["parts"]
    _keep_mtime(part, "0 Brick  2 x  4\n", 1_700_000_000_000_000_000)
    second = bom.search_parts("brick", lib)["parts"]
    _control(
        (first, second)
        == (
            [{"part": "3001.dat", "description": "Brick"}],
            [{"part": "3001.dat", "description": "Brick  2 x  4"}],
        ),
        f"header cache: {first} then {second}",
    )

    # The bug: LDConfig.ldr rewritten at the same mtime, a different size.
    before = config.stat()
    _keep_mtime(config, _ldconfig("Bright_Blue", "#0A3463"), before.st_mtime_ns)
    after = config.stat()
    _control(
        (after.st_mtime_ns, after.st_size != before.st_size)
        == (before.st_mtime_ns, True),
        "the rewrite kept the mtime and changed the size",
    )
    # What a fresh process answers for this file, and what this one should.
    assert bom.lookup_colour("4", lib)["matches"] == [
        _colour(4, "Bright_Blue", "#0A3463")
    ]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom.lookup_colour and bom.load_colours return the lru_cache's own "
    "dicts, so a caller's edit to one answer changes every later answer",
)
def test_editing_an_answer_does_not_change_the_next_answer(tmp_path):
    # Its own LDConfig.ldr, so the cache entry this test may spoil is keyed
    # on a path no other test reads.
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    (lib / "LDConfig.ldr").write_text(
        _ldconfig("Red", "#B40000")
        + "0 !COLOUR Blue CODE 1 VALUE #1E5AA8 EDGE #333333\n"
    )
    red = [_colour(4, "Red", "#B40000")]
    blue = [_colour(1, "Blue", "#1E5AA8")]

    # Control: asked twice, the same answer, and the right one.
    first = bom.lookup_colour("4", lib)
    _control(first["matches"] == red, f"first answer {first}")
    _control(bom.lookup_colour("4", lib)["matches"] == red, "second answer")
    _control(bom.lookup_colour("blue", lib)["matches"] == blue, "by name")

    # A Python caller edits what it was given, as callers do.
    first["matches"][0]["name"] = "Edited"
    bom.lookup_colour("blue", lib)["matches"][0]["rgb"] = "#000000"
    bom.load_colours(lib)[4]["alpha"] = 128

    assert (
        bom.lookup_colour("4", lib)["matches"],
        bom.lookup_colour("1", lib)["matches"],
    ) == (red, blue)


# --------------------------------------------------------------------------
# locale
# --------------------------------------------------------------------------

LOCALE_PROBE = """\
import json, locale, sys
from pathlib import Path
from ldraw_mcp import server

ldr = Path(sys.argv[1]).read_text(encoding="utf-8")
written = {}

def capture(path, azimuths, resolution, samples):
    written["bytes"] = Path(path).read_bytes().hex()
    return []

server._render = capture
out = {"encoding": locale.getpreferredencoding(False)}
try:
    server.render_ldraw_text(ldr=ldr)
    out["render_input"] = written["bytes"]
except Exception as exc:
    out["render_input"] = f"{type(exc).__name__}: {exc}"
out["bom"] = server.bill_of_materials(ldr=ldr)
sys.stdout.write(json.dumps(out))
"""


def _under_both_locales(tmp_path, script, *args, env=None, name):
    answers = {}
    for label, locale_env in (("utf8", UTF8_LOCALE), ("ascii", ASCII_LOCALE)):
        out = _ok(
            _python(tmp_path, script, *args, env=(env or {}) | locale_env, name=name)
        )
        answers[label] = json.loads(out)
    return answers


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server.render_ldraw_text writes the model with Path.write_text() "
    "in the locale's encoding, so Blender's input bytes (or a refusal) depend "
    "on the server's locale",
)
def test_inline_model_reaches_blender_as_the_same_bytes_under_every_locale(
    tmp_path, monkeypatch
):
    env = {"HOME": str(tmp_path), "LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY)}
    plain = tmp_path / "plain.ldr"
    plain.write_text("0 Brick\n" + BRICK, encoding="utf-8")
    accented = tmp_path / "accented.ldr"
    accented.write_text("0 Brique café → mur\n" + BRICK, encoding="utf-8")

    control = _under_both_locales(tmp_path, LOCALE_PROBE, str(plain), env=env, name="p")
    # Control: the two servers really run under different locales.
    if control["ascii"]["encoding"].lower().replace("-", "_") not in (
        "ansi_x3.4_1968",
        "ascii",
        "us_ascii",
    ):
        pytest.skip(f"no ASCII locale here: got {control['ascii']['encoding']!r}")
    _control(control["utf8"]["encoding"] == "utf-8", "UTF-8 mode child")
    # Control: an ASCII model reaches Blender as its own bytes under both.
    plain_hex = plain.read_bytes().hex()
    _control(
        (control["utf8"]["render_input"], control["ascii"]["render_input"])
        == (plain_hex, plain_hex),
        f"ASCII model: {control}",
    )

    got = _under_both_locales(tmp_path, LOCALE_PROBE, str(accented), env=env, name="a")
    # Control: the parts list reads model text as UTF-8 whatever the locale,
    # so its answer for this model is the same under both.
    _control(
        got["utf8"]["bom"] == got["ascii"]["bom"]
        and got["utf8"]["bom"]["total_parts"] == 1,
        f"bill_of_materials: {got['utf8']['bom']} / {got['ascii']['bom']}",
    )
    _control(
        got["utf8"]["render_input"] == accented.read_bytes().hex(),
        f"UTF-8 locale render input {got['utf8']['render_input']}",
    )
    # The bug: under the ASCII locale the same text is refused (and under a
    # Latin-1 locale it would reach Blender as different bytes).
    assert got["ascii"]["render_input"] == got["utf8"]["render_input"]


STAND_IN = """\
import json, os, shutil, sys, time
from pathlib import Path
from PIL import Image, PngImagePlugin

me = Path(sys.argv[0])
plan = json.loads(me.with_suffix(".json").read_text(encoding="utf-8"))
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    info = PngImagePlugin.PngInfo()
    if plan["stamp"]:
        # What Blender embeds in every PNG it writes by default: the date and
        # time of the render and how long it took.
        info.add_text("Date", str(time.time_ns()))
        info.add_text("RenderTime", str(os.getpid()))
    with Image.open(plan["view"]) as im:
        im.save(f"{out}_{i}.png", pnginfo=info)
    if plan["keep"]:
        shutil.copyfile(f"{out}_{i}.png", Path(plan["keep"]) / f"{os.getpid()}_{i}.png")
sys.stdout.buffer.write(plan["stdout"].encode("utf-8"))
sys.stdout.buffer.flush()
"""


def _stand_in(folder: Path, *, stdout: str, stamp=False, keep=None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN, encoding="utf-8")
    program.chmod(0o755)
    plan = {"view": str(VIEW), "stdout": stdout, "stamp": stamp, "keep": keep}
    program.with_suffix(".json").write_text(json.dumps(plan), encoding="utf-8")
    return program


RENDER_PROBE = """\
import json, sys
from ldraw_mcp import render

try:
    result = render.render_ldraw_report(
        sys.argv[1], sys.argv[2], azimuths=[0.0], samples=1, resolution=32
    )
    out = {"png": result.png, "missing": list(result.missing_files)}
except Exception as exc:
    out = {"error": f"{type(exc).__name__}: {exc}"}
sys.stdout.write(json.dumps(out))
"""


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.render_ldraw_report decodes Blender's output with "
    "subprocess.run(text=True), i.e. in the server's locale, so a non-ASCII "
    "line from the importer crashes the render under an ASCII locale only",
)
def test_a_render_reports_the_same_result_under_every_locale(tmp_path):
    model = tmp_path / "m.ldr"
    model.write_text(BRICK + _line(4, "café.dat"), encoding="utf-8")
    out_png = str(tmp_path / "out.png")
    env = {"HOME": str(tmp_path), "LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY)}

    # Control: Blender printing only ASCII renders the same under both.
    ascii_blender = _stand_in(tmp_path / "ascii", stdout=WELL_FORMED + "\n")
    control = _under_both_locales(
        tmp_path,
        RENDER_PROBE,
        str(model),
        out_png,
        env=env | {"LDRAW_MCP_BLENDER": str(ascii_blender)},
        name="r1",
    )
    _control(
        control["utf8"] == control["ascii"] == {"png": out_png, "missing": []},
        f"ASCII output: {control}",
    )

    # The importer names the file it could not find, as Blender prints it:
    # UTF-8. The report line itself is JSON, so ASCII either way.
    report = "LDRAW_MCP_REPORT " + json.dumps({"missing": ["café.dat"], "refused": []})
    utf8_blender = _stand_in(
        tmp_path / "utf8",
        stdout="Missing file café.dat\n" + report + "\n",
    )
    got = _under_both_locales(
        tmp_path,
        RENDER_PROBE,
        str(model),
        out_png,
        env=env | {"LDRAW_MCP_BLENDER": str(utf8_blender)},
        name="r2",
    )
    _control(
        got["utf8"] == {"png": out_png, "missing": ["café.dat"]},
        f"UTF-8 locale: {got['utf8']}",
    )
    assert got["ascii"] == got["utf8"]


# --------------------------------------------------------------------------
# the picture: timestamps Blender embeds do not reach the caller
# --------------------------------------------------------------------------


def _png_chunks(data: bytes) -> list[bytes]:
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    chunks, at = [], 8
    while at < len(data):
        (length,) = struct.unpack(">I", data[at : at + 4])
        chunks.append(data[at + 4 : at + 8])
        at += 12 + length
    return chunks


MCP_RENDER_PROBE = """\
import asyncio, json, sys
from mcp.client import Client
from ldraw_mcp import server

async def go():
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "render_ldraw_text",
            {"ldr": sys.argv[1], "azimuths": "-60,120", "resolution": 32, "samples": 1},
        )
        return [
            {"type": b.type, "data": getattr(b, "data", None), "text": getattr(b, "text", None)}
            for b in result.content
        ]

sys.stdout.write(json.dumps(asyncio.run(go())))
"""


def test_the_same_model_renders_to_the_same_png_bytes_in_every_process(tmp_path):
    kept = tmp_path / "views"
    kept.mkdir()
    blender = _stand_in(
        tmp_path / "bin", stdout=WELL_FORMED + "\n", stamp=True, keep=str(kept)
    )
    env = {
        "HOME": str(tmp_path),
        "LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY),
        "LDRAW_MCP_BLENDER": str(blender),
    }
    runs = [
        _ok(
            _python(
                tmp_path,
                MCP_RENDER_PROBE,
                BRICK,
                env=env | {"PYTHONHASHSEED": seed},
                name="mcp_render",
            )
        )
        for seed in ("0", "1")
    ]

    # Control: Blender's views differ between the runs (each carries its own
    # render time), so equal pictures below mean the time was dropped.
    views = sorted(kept.iterdir())
    assert len(views) == 4
    first_run = {v.read_bytes() for v in views[:2]}
    second_run = {v.read_bytes() for v in views[2:]}
    assert first_run.isdisjoint(second_run)
    assert b"tEXt" in _png_chunks(views[0].read_bytes())

    # The property: the caller gets the same bytes from both processes.
    assert runs[0] == runs[1]
    (block,) = json.loads(runs[0])
    assert (block["type"], block["text"]) == ("image", None)
    png = base64.b64decode(block["data"])
    assert _png_chunks(png) == [b"IHDR", b"IDAT", b"IEND"]

    # Exact value: the two views side by side, pixel for pixel.
    from PIL import Image, ImageChops

    with Image.open(VIEW) as view, Image.open(io.BytesIO(png)) as got:
        view = view.convert("RGB")
        expected = Image.new("RGB", (view.width * 2, view.height), (255, 255, 255))
        expected.paste(view, (0, 0))
        expected.paste(view, (view.width, 0))
        assert got.size == expected.size
        assert ImageChops.difference(got.convert("RGB"), expected).getbbox() is None


# --------------------------------------------------------------------------
# the azimuth Blender is given is the one asked for
# --------------------------------------------------------------------------


def _blender_views(monkeypatch, argv: list[str]):
    """blender_script.main run on `argv` against a fake Blender: where the
    camera stood for each view, or the error main() raised."""
    fake = FakeBlender(monkeypatch, meshes=[obj("MESH", Matrix())])
    script = blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    try:
        script.main()
    except ValueError as exc:
        return f"ValueError: {exc}"
    return [j[2]["location"] for j in fake.journal if j[0] == "render"]


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.render_ldraw_report accepts a Fraction azimuth but passes "
    "str() of it ('1/2') to Blender, whose float() parse rejects it",
)
def test_an_accepted_azimuth_reaches_blender_as_the_same_angle(tmp_path, monkeypatch):
    model = tmp_path / "m.ldr"
    model.write_text(BRICK)
    stand_in = tmp_path / "blender"
    stand_in.write_text("")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(stand_in))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)

    argvs = []

    def run(cmd, **kwargs):
        argvs.append(list(cmd))
        out = cmd[cmd.index("--out") + 1]
        shutil.copyfile(VIEW, f"{out}_0.png")
        return subprocess.CompletedProcess(cmd, 0, WELL_FORMED + "\n", "")

    monkeypatch.setattr(render.subprocess, "run", run)
    for azimuth in (0.5, Fraction(1, 2)):
        render.render_ldraw_report(
            str(model), str(tmp_path / "o.png"), [azimuth], samples=1, resolution=32
        )
    with_float, with_fraction = argvs
    # Fraction is a numbers.Real; check_render_request accepts it.
    _control("--azimuths=0.5" in with_float, f"argv {with_float}")

    views_float = _blender_views(monkeypatch, with_float)
    _control(
        isinstance(views_float, list) and len(views_float) == 1,
        f"0.5 renders one view: {views_float}",
    )
    views_fraction = _blender_views(monkeypatch, with_fraction)
    assert views_fraction == views_float


# --------------------------------------------------------------------------
# setup: the same archive installs the same tree
# --------------------------------------------------------------------------


class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _zip(members: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


LIBRARY_MEMBERS = [
    ("ldraw/", b""),
    ("ldraw/LDConfig.ldr", _ldconfig("Red", "#B40000").encode()),
    ("ldraw/parts/3001.dat", b"0 Brick  2 x  4\n"),
    ("ldraw/parts/s/3001s01.dat", b"0 ~Brick  2 x  4 without Front Face\n"),
    ("ldraw/p/stud.dat", b"0 Stud\n"),
]


def test_the_same_library_archive_installs_the_same_tree(tmp_path, monkeypatch, capsys):
    trees, logs = [], []
    for i, members in enumerate((LIBRARY_MEMBERS, LIBRARY_MEMBERS[::-1])):
        data = _zip(members)
        urls = []

        def urlopen(url, timeout=None, data=data, urls=urls):
            urls.append(url)
            return _Response(data)

        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
        dest = tmp_path / f"lib{i}"
        assert setup_cli.install_ldraw_library(dest) is True
        assert urls == [setup_cli.LDRAW_LIBRARY_URL]
        trees.append(_tree(dest))
        logs.append(capsys.readouterr().out.replace(str(dest), "<dest>"))

    # Same archive, members in either order: the same files, the same bytes,
    # the same log.
    assert (
        trees[0]
        == trees[1]
        == {
            "LDConfig.ldr": LIBRARY_MEMBERS[1][1],
            "p/stud.dat": b"0 Stud\n",
            "parts/3001.dat": b"0 Brick  2 x  4\n",
            "parts/s/3001s01.dat": b"0 ~Brick  2 x  4 without Front Face\n",
        }
    )
    assert (
        logs[0]
        == logs[1]
        == (
            f"[ldraw] downloading {setup_cli.LDRAW_LIBRARY_URL} ...\n"
            "[ldraw] unzipping (0 MB) ...\n"
            "[ldraw] installed at <dest>\n"
        )
    )
    # Control: a different archive gives a different tree.
    other = _zip([*LIBRARY_MEMBERS[:2], ("ldraw/parts/3001.dat", b"0 Other\n")])
    monkeypatch.setattr(
        setup_cli.urllib.request, "urlopen", lambda url, timeout=None: _Response(other)
    )
    assert setup_cli.install_ldraw_library(tmp_path / "lib2") is True
    assert _tree(tmp_path / "lib2") == {
        "LDConfig.ldr": LIBRARY_MEMBERS[1][1],
        "parts/3001.dat": b"0 Other\n",
    }


def test_addon_folders_are_found_in_the_same_order_whatever_the_listing_order(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / ".config" / "blender"
    for version in ("4.2", "3.6", "4.10"):
        (base / version).mkdir(parents=True)
    (base / "notes.txt").write_text("not a version\n")

    found = []
    for reverse in (False, True):
        monkeypatch.setattr(Path, "iterdir", _iterdir_sorted(reverse=reverse))
        found.append(setup_cli.detect_blender_addon_dirs())
    assert (
        found[0]
        == found[1]
        == [base / v / "scripts" / "addons" for v in ("3.6", "4.10", "4.2")]
    )


# --------------------------------------------------------------------------
# an in-process MCP call answers the same on a second call (no state leaks)
# --------------------------------------------------------------------------


def test_a_repeated_mcp_call_answers_the_same_bytes(monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))

    async def go():
        async with Client(server.mcp) as client:
            answers = []
            for _ in range(2):
                for tool, args in [
                    ("bill_of_materials", {"ldr": MAIN_MPD}),
                    ("lookup_color", {"query": "blue"}),
                    ("search_parts", {"query": "2 x", "limit": 2}),
                ]:
                    result = await client.call_tool(tool, args)
                    answers.append([b.text for b in result.content])
            return answers

    answers = asyncio.run(go())
    assert answers[:3] == answers[3:]
    assert json.loads(answers[2][0]) == {
        "query": "2 x",
        "total_matches": 2,
        "truncated": False,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3002.dat", "description": "Brick  2 x  3"},
        ],
    }
