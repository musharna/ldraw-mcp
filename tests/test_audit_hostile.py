"""Hostile and malformed input at every public entry point (audit 2026-12-15).

Truncated, oversized, wrong-type, unicode, path-traversal and injection-shaped
input, driven through the MCP client where the entry point is an MCP tool and
through the function itself where it is the Python API or the setup CLI.

Every network call is a spy serving bytes from memory; every install target is
under `tmp_path`; no Blender is started (where the render path must reach the
Blender command, `subprocess.run` is a spy that records the command).

The tests marked `xfail(strict=True)` reproduce a bug that is still in the
code: each one fails today for the reason in its `reason`, and will turn into
an XPASS (a failure, under strict) the day the bug is fixed, so the marker has
to come off with the fix. Every test, xfail or not, holds a positive control:
the legitimate input beside the hostile one, asserted to work.
"""

import asyncio
import io
import re
import subprocess
import sys
import zipfile
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client

from ldraw_mcp import bom as ldraw_bom
from ldraw_mcp import render as ldraw_render
from ldraw_mcp import setup_cli
from ldraw_mcp.server import mcp

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
IDENTITY = "0 0 0 1 0 0 0 1 0 0 0 1"


def ref(colour, name):
    """A type-1 line placing `name` in `colour` at the origin."""
    return f"1 {colour} {IDENTITY} {name}"


async def _acall(name, args):
    async with Client(mcp) as client:
        return await client.call_tool(name, args)


def _call(name, args):
    return asyncio.run(_acall(name, args))


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _refusal(tool, message):
    """What a client reads when `tool` refuses with `message` (not masked)."""
    return f"Error executing tool {tool}: {message}"


def _rows(bom):
    return {(r["part"], r["color_code"]): r["quantity"] for r in bom["rows"]}


@pytest.fixture
def no_library(monkeypatch):
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)


@pytest.fixture
def fixture_library(monkeypatch):
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)


# ------------------------------------------------------------ model text: line breaks

BREAK_HOSTILE = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]


@pytest.mark.xfail(
    strict=True,
    reason="bom._split_sections splits model text with str.splitlines(), which also "
    "breaks at VT/FF/FS/GS/RS/NEL/U+2028/U+2029, so text inside a comment is "
    "counted as a part the renderer never draws",
)
def test_a_line_breaks_only_at_cr_and_lf(no_library):
    """LDraw lines end at CR, LF or CR LF, and ImportLDraw reads a model with
    `readlines()`, which breaks there and nowhere else. A comment holding a form
    feed (or NEL, or U+2028) is one comment line to the renderer; to the parts
    list it was two lines, the second a part.
    """
    # Positive control: every real line ending splits, and each part is counted.
    tail = (
        "\n"
        + ref(1, "3003.dat")
        + "\r\n"
        + ref(2, "3004.dat")
        + "\r"
        + ref(14, "3002.dat")
        + "\n"
    )
    expected = {("3003.dat", 1): 1, ("3004.dat", 2): 1, ("3002.dat", 14): 1}
    assert _rows(ldraw_bom.bill_of_materials(text="0 a note" + tail)) == expected

    counted = {}
    for brk in BREAK_HOSTILE:
        text = "0 a note" + brk + ref(4, "3001.dat") + tail
        counted[repr(brk)] = _rows(ldraw_bom.bill_of_materials(text=text))
    assert counted == {repr(brk): expected for brk in BREAK_HOSTILE}


# ------------------------------------------------- sub-model names: key injection


def _scoped_models(tmp_path):
    (tmp_path / "sub.ldr").write_text(ref(1, "3003.dat") + "\n")
    (tmp_path / "s2.ldr").write_text(ref(2, "x.ldr") + "\n")


@pytest.mark.xfail(
    strict=True,
    reason="bom._Model stores a sibling file's sections under 'file:<name>#<section>' "
    "in the same dict as the model's own MPD sections, so a section named that way "
    "is overwritten by, or shadows, the sibling's",
)
def test_an_mpd_section_name_cannot_reach_a_sibling_files_scope(tmp_path, no_library):
    """`_sibling` promises its sections "cannot shadow (or be shadowed by) the
    referencing model's". A model whose own `0 FILE` name is
    `file:sub.ldr#sub.ldr` is overwritten by the sibling `sub.ldr` when that is
    loaded (or, memoised first, answers for it), and a section named
    `file:s2.ldr#x.ldr` answers a reference made inside `s2.ldr`.
    """
    _scoped_models(tmp_path)
    # Positive control: the same models with an ordinary section name.
    plain = tmp_path / "plain.ldr"
    plain.write_text(
        "\n".join(
            [
                "0 FILE main.ldr",
                ref(16, "sub.ldr"),
                ref(16, "inner.ldr"),
                ref(16, "s2.ldr"),
                "0 FILE inner.ldr",
                ref(4, "3001.dat"),
            ]
        )
        + "\n"
    )
    assert _rows(ldraw_bom.bill_of_materials(path=plain)) == {
        ("3003.dat", 1): 1,
        ("3001.dat", 4): 1,
        ("x.ldr", 2): 1,
    }

    got = {}
    for order in ("sibling first", "section first"):
        lines = [ref(16, "sub.ldr"), ref(16, "file:sub.ldr#sub.ldr")]
        if order == "section first":
            lines.reverse()
        model = tmp_path / "injected.ldr"
        model.write_text(
            "\n".join(
                [
                    "0 FILE main.ldr",
                    *lines,
                    "0 FILE file:sub.ldr#sub.ldr",
                    ref(4, "3001.dat"),
                ]
            )
            + "\n"
        )
        got[order] = _rows(ldraw_bom.bill_of_materials(path=model))
    shadow = tmp_path / "shadow.ldr"
    shadow.write_text(
        "\n".join(
            [
                "0 FILE main.ldr",
                ref(16, "s2.ldr"),
                "0 FILE file:s2.ldr#x.ldr",
                ref(4, "3001.dat"),
            ]
        )
        + "\n"
    )
    got["shadow"] = _rows(ldraw_bom.bill_of_materials(path=shadow))

    two = {("3003.dat", 1): 1, ("3001.dat", 4): 1}
    assert got == {
        "sibling first": two,
        "section first": two,
        "shadow": {("x.ldr", 2): 1},
    }


# --------------------------------------------- LDRAW_LIBRARY_PATH with a leading ~


def _complete_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ldraw/", "")
        zf.writestr(
            "ldraw/LDConfig.ldr", (FIXTURE_LIBRARY / "LDConfig.ldr").read_text()
        )
        zf.writestr(
            "ldraw/parts/3001.dat", (FIXTURE_LIBRARY / "parts" / "3001.dat").read_text()
        )
    return buf.getvalue()


@pytest.mark.xfail(
    strict=True,
    reason="render.ldraw_library_dir does not expand ~ in LDRAW_LIBRARY_PATH while "
    "ldraw-mcp-setup does, so the server refuses the library setup just installed "
    "and tells the caller to run setup again",
)
def test_a_tilde_library_path_names_the_folder_setup_installed(tmp_path, monkeypatch):
    """`LDRAW_LIBRARY_PATH=~/lego/ldraw` in an MCP client's config is passed
    without a shell, so the `~` arrives as typed. `ldraw-mcp-setup` takes the
    variable as its default `--ldraw-dir` and expands it; the server reads the
    same variable and does not, then refuses with "run `ldraw-mcp-setup` to
    install the library there".
    """
    home = tmp_path / "home"
    home.mkdir()
    cwd = tmp_path / "cwd"  # where an unexpanded `~/...` would be looked for
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lego/ldraw")
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--skip-addon"])
    served = []

    def urlopen(url, timeout=None):
        served.append(url)
        return io.BytesIO(_complete_zip())

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)

    setup_cli.main()  # exits 1 on failure; returning is success

    # Positive control: setup expanded the ~ and installed under the real home.
    assert served == [setup_cli.LDRAW_LIBRARY_URL]
    assert (home / "lego" / "ldraw" / "parts" / "3001.dat").is_file()
    assert not (cwd / "~").exists()

    assert ldraw_render.ldraw_library_dir() == home / "lego" / "ldraw"


# ------------------------------------------------------- azimuths: a Fraction


def _blender_command(monkeypatch, tmp_path, azimuths):
    """The Blender command render_ldraw_report builds, captured by a spy."""
    blender = tmp_path / "blender"
    blender.write_text("#!/bin/sh\nexit 1\n")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    model = tmp_path / "m.ldr"
    model.write_text(ref(4, "3001.dat") + "\n")
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="spy")

    monkeypatch.setattr(ldraw_render.subprocess, "run", run)
    with pytest.raises(
        ldraw_render.LDrawRenderError, match=r"blender render failed \(exit 1"
    ):
        ldraw_render.render_ldraw_report(
            str(model),
            str(tmp_path / "out.png"),
            azimuths=azimuths,
            samples=4,
            resolution=64,
        )
    assert len(commands) == 1
    return commands[0]


def _azimuths_blender_reads(monkeypatch, cmd):
    """The azimuths blender_script.py's main() computes from `cmd`, using the
    script's own parse_args and the same `float()` its view loop applies."""
    script = blender_fake.load(monkeypatch)
    monkeypatch.setattr(sys, "argv", cmd)
    args = script.parse_args()
    return [float(a) for a in args.azimuths.split(",")]


@pytest.mark.xfail(
    strict=True,
    reason="render.check_render_request accepts a Fraction azimuth (numbers.Real) but "
    "render_ldraw_report sends str(Fraction(1, 2)) == '1/2', which float() in "
    "blender_script.py cannot parse, so the render fails late inside Blender",
)
def test_a_fraction_azimuth_is_refused_or_sent_as_a_number(tmp_path, monkeypatch):
    # Positive control: a float azimuth reaches Blender as a float it parses.
    cmd = _blender_command(monkeypatch, tmp_path, [0.5, -60])
    assert "--azimuths=0.5,-60" in cmd
    assert _azimuths_blender_reads(monkeypatch, cmd) == [0.5, -60.0]

    try:
        cmd = _blender_command(monkeypatch, tmp_path, [Fraction(1, 2), -60])
    except ValueError:
        return  # refused up front, before Blender: also a fix
    assert _azimuths_blender_reads(monkeypatch, cmd) == [0.5, -60.0]


# --------------------------------------------------- addon zip: package root


def _addon_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in members:
            zf.writestr(name, text)
    return buf.getvalue()


def _install_addon(tmp_path, monkeypatch, archive):
    asset = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/importldraw.zip"
    release = (
        b'{"assets": [{"name": "importldraw.zip", "browser_download_url": "'
        + asset.encode()
        + b'"}]}'
    )

    def urlopen(req, timeout=None):
        url = req.full_url
        return io.BytesIO(
            release if url == setup_cli.IMPORTLDRAW_LATEST_API else archive
        )

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    addons = tmp_path / "blender" / "4.2" / "scripts" / "addons"
    ok = setup_cli.install_importldraw_addon([addons], force=True)
    dest = addons / "io_scene_importldraw"
    tree = {
        p.relative_to(dest).as_posix(): p.read_text()
        for p in sorted(dest.rglob("*"))
        if p.is_file()
    }
    return ok, tree


PACKAGE = [
    ("ImportLDraw/__init__.py", "bl_info = {}\n"),
    ("ImportLDraw/loadldraw/loadldraw.py", "# loader\n"),
]
INSTALLED = {"__init__.py": "bl_info = {}\n", "loadldraw/loadldraw.py": "# loader\n"}


@pytest.mark.xfail(
    strict=True,
    reason="setup_cli._addon_root_in_zip matches names with endswith('__init__.py'), so "
    "a member such as 'x__init__.py' is taken as the package root and its bytes are "
    "installed as the addon's __init__.py, reported as a successful install",
)
def test_only_a_real_init_py_marks_the_addon_package(tmp_path, monkeypatch):
    # Positive control: the release layout installs the package and only it.
    assert _install_addon(tmp_path / "good", monkeypatch, _addon_zip(PACKAGE)) == (
        True,
        INSTALLED,
    )

    decoy = _addon_zip([("x__init__.py", "decoy\n"), *PACKAGE])
    assert _install_addon(tmp_path / "decoy", monkeypatch, decoy) == (True, INSTALLED)


@pytest.mark.parametrize(
    "release",
    [
        b"[]",  # not an object
        b'{"assets": "importldraw.zip"}',  # assets not a list of objects
        b'{"assets": [{"name": "a.zip", "browser_download_url": 7}]}',  # url not a string
        b'{"assets": [{"name": "a.zip", "browser_download_url": "http://x/a.zip"}]}',
        b'{"assets": [{"name": "a.zip", "browser_download_url": "file:///etc/passwd"}]}',
        b'{"assets": [], "zipball_url": "ftp://x/a.zip"}',
        b'{"assets": [{"name": "a.zip", "browser_down',  # truncated JSON
        b"\xff\xfe\x00garbage",  # not UTF-8
    ],
)
def test_a_hostile_release_answer_installs_nothing(tmp_path, monkeypatch, release):
    """Whatever the release API answers, setup reports failure with the manual
    step and writes nothing, and never fetches a non-https URL."""
    fetched = []

    def urlopen(req, timeout=None):
        url = req.full_url
        fetched.append(url)
        if url == setup_cli.IMPORTLDRAW_LATEST_API:
            return io.BytesIO(release)
        return io.BytesIO(_addon_zip(PACKAGE))

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    addons = tmp_path / "addons"
    assert setup_cli.install_importldraw_addon([addons], force=True) is False
    assert fetched == [setup_cli.IMPORTLDRAW_LATEST_API]
    assert not addons.exists()

    # Positive control: a well-formed answer, same spy, installs the package.
    assert _install_addon(tmp_path / "ok", monkeypatch, _addon_zip(PACKAGE)) == (
        True,
        INSTALLED,
    )


# ------------------------------------------------- MCP tools: hostile paths


@pytest.mark.parametrize("tool", ["bill_of_materials", "render_ldraw_file"])
def test_a_path_with_a_nul_byte_or_past_name_max_is_refused_by_name(
    tool, tmp_path, fixture_library
):
    nul = str(tmp_path / "a\x00b.ldr")
    refused = _call(tool, {"path": nul})
    assert refused.is_error
    assert _text(refused) == _refusal(tool, f"no such LDraw file: {nul}")

    # Python 3.11-3.13's Path.exists() raises ENAMETOOLONG, which the server
    # words as an unusable path; 3.14's returns False for any OSError, so the
    # same name is "no such LDraw file". Either is a refusal naming the path;
    # the masked `Error executing tool <name>` is what neither may become.
    long = "x" * 5000
    refused = _call(tool, {"path": long})
    assert refused.is_error
    if sys.version_info >= (3, 14):
        expected = f"no such LDraw file: {long}"
    else:
        expected = f"unusable LDraw path {long[:200]!r}: File name too long"
    assert _text(refused) == _refusal(tool, expected)

    # Positive control: a real model is read (the BOM), or gets as far as the
    # render budget check (the render, which then refuses only the budget).
    model = tmp_path / "ok.ldr"
    model.write_text(ref(4, "3001.dat") + "\n")
    if tool == "bill_of_materials":
        ok = _call(tool, {"path": str(model)})
        assert not ok.is_error, _text(ok)
        assert _rows(ok.structured_content) == {("3001.dat", 4): 1}
    else:
        budget = _call(tool, {"path": str(model), "resolution": 2048, "samples": 1024})
        assert _text(budget).startswith(
            _refusal(tool, "resolution^2 x samples x views = 8589934592 is over")
        )


@pytest.mark.parametrize(
    "name",
    [
        "../secret.ldr",
        "..\\..\\secret.ldr",
        "/etc/passwd",
        "~/secret.ldr",
        "~root/secret.ldr",
        "c:secret.ldr",
        "sub//secret.ldr",
        "./secret.ldr",
        "sub/./secret.ldr",
    ],
)
def test_a_reference_that_leaves_the_model_folder_is_refused(
    name, tmp_path, no_library
):
    """A file next to the model's folder, reachable by every refused name,
    is never read; the same model with an inside reference is followed."""
    (tmp_path / "secret.ldr").write_text(ref(4, "LEAKED.dat") + "\n")
    folder = tmp_path / "model"
    (folder / "sub").mkdir(parents=True)
    (folder / "sub" / "inside.ldr").write_text(ref(16, "3001.dat") + "\n")
    model = folder / "m.ldr"

    model.write_text(ref(2, name) + "\n")
    refused = _call("bill_of_materials", {"path": str(model)})
    normal = ldraw_bom.normalise_name(name)
    assert _text(refused) == _refusal(
        "bill_of_materials",
        f"reference {normal!r} leaves the model's directory; refusing to follow it",
    )
    assert "LEAKED" not in _text(refused)

    model.write_text(ref(2, "sub/inside.ldr") + "\n")
    followed = _call("bill_of_materials", {"path": str(model)})
    assert _rows(followed.structured_content) == {("3001.dat", 2): 1}


def test_a_symlinked_sibling_that_leaves_the_folder_is_refused(tmp_path, no_library):
    outside = tmp_path / "outside.ldr"
    outside.write_text(ref(4, "LEAKED.dat") + "\n")
    folder = tmp_path / "model"
    folder.mkdir()
    (folder / "link.ldr").symlink_to(outside)
    (folder / "real.ldr").write_text(ref(16, "3001.dat") + "\n")
    model = folder / "m.ldr"

    model.write_text(ref(2, "link.ldr") + "\n")
    refused = _call("bill_of_materials", {"path": str(model)})
    assert _text(refused) == _refusal(
        "bill_of_materials",
        "reference 'link.ldr' resolves outside the model's directory; refusing to follow it",
    )

    model.write_text(ref(2, "REAL.LDR") + "\n")  # case-insensitive, like LDraw
    assert _rows(
        _call("bill_of_materials", {"path": str(model)}).structured_content
    ) == {("3001.dat", 2): 1}


# ------------------------------------------- MCP tools: hostile inline text


@pytest.mark.parametrize("tool", ["bill_of_materials", "render_ldraw_text"])
def test_a_lone_surrogate_in_inline_text_is_refused_not_masked(tool, no_library):
    hostile = ref(4, "3001\ud800.dat") + "\n"
    refused = _call(tool, {"ldr": hostile})
    assert refused.is_error
    assert _text(refused) == _refusal(
        tool,
        "'utf-8' codec can't encode character '\\ud800' in position 32: surrogates not allowed",
    )

    # Positive control: the same text without the surrogate is accepted. The
    # render then refuses only because no library is installed here.
    ok = _call(tool, {"ldr": ref(4, "3001.dat") + "\n"})
    if tool == "bill_of_materials":
        assert _rows(ok.structured_content) == {("3001.dat", 4): 1}
    else:
        assert _text(ok).startswith(_refusal(tool, "render unavailable"))


def test_inline_text_past_the_size_limit_is_refused(no_library):
    line = ref(4, "3001.dat") + "\n"
    fits = line * ((ldraw_bom.MAX_MODEL_BYTES - 1) // len(line))
    assert len(fits) <= ldraw_bom.MAX_MODEL_BYTES
    assert ldraw_bom.bill_of_materials(text=fits)["total_parts"] == len(fits) // len(
        line
    )

    # Multi-byte characters: the limit is bytes, not characters.
    over = fits + "0 " + "é" * (ldraw_bom.MAX_MODEL_BYTES - len(fits))
    assert len(over) < 2 * ldraw_bom.MAX_MODEL_BYTES
    with pytest.raises(
        ldraw_bom.LDrawModelError,
        match=re.escape(
            f"model text exceeds the {ldraw_bom.MAX_MODEL_BYTES}-byte limit for a model"
        ),
    ):
        ldraw_bom.bill_of_materials(text=over)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (
            "1 4 0 0 0 1 0 0 0 1 0 0 0",
            "inline.ldr:1: type-1 line has 13 fields, needs 15",
        ),
        ("1", "inline.ldr:1: type-1 line has 1 fields, needs 15"),
        (
            ref("0x", "3001.dat"),
            "inline.ldr:1: colour '0x' is neither a code nor 0x2RRGGBB",
        ),
        (
            ref("red", "3001.dat"),
            "inline.ldr:1: colour 'red' is neither a code nor 0x2RRGGBB",
        ),
        ("0 FILE", "inline.ldr:1: `0 FILE` without a file name"),
        ("0 !DATA", "inline.ldr:1: `0 !DATA` without a file name"),
        (
            "0 FILE a.ldr\n0 FILE A.LDR",
            "inline.ldr:2: sub-model 'a.ldr' is defined twice",
        ),
        (
            "0 FILE a.ldr\n0 NOFILE\n" + ref(4, "3001.dat"),
            "inline.ldr:3: part reference outside any `0 FILE` section",
        ),
        (
            "0 FILE a.ldr\n" + ref(16, "b.ldr") + "\n0 FILE b.ldr\n" + ref(16, "A.LDR"),
            "sub-model reference cycle: a.ldr -> b.ldr -> a.ldr",
        ),
    ],
)
def test_truncated_and_malformed_lines_are_refused_with_the_line(
    text, message, no_library
):
    refused = _call("bill_of_materials", {"ldr": text + "\n"})
    assert refused.is_error
    assert _text(refused) == _refusal("bill_of_materials", message)

    # Positive control: the valid shape of the same line.
    ok = _call("bill_of_materials", {"ldr": ref(4, "3001.dat") + "\n"})
    assert _rows(ok.structured_content) == {("3001.dat", 4): 1}


def test_a_colour_code_of_thousands_of_digits_survives_serialisation(no_library):
    """A hex colour past Python's 4300-digit int<->str limit, in a row the
    client must receive as JSON: it arrives whole and is flagged unknown."""
    big = "0x" + "f" * 4000  # 16000 bits, about 4817 decimal digits
    ldr = ref(big, "3001.dat") + "\n" + ref(4, "3001.dat") + "\n"
    result = _call("bill_of_materials", {"ldr": ldr})
    assert not result.is_error, _text(result)[:300]
    assert _rows(result.structured_content) == {
        ("3001.dat", 4): 1,
        ("3001.dat", int(big, 16)): 1,
    }
    assert result.structured_content["total_parts"] == 2


def test_unicode_names_match_case_insensitively(tmp_path, no_library):
    (tmp_path / "BRÜCKE.ldr").write_text(ref(16, "3001.dat") + "\n")
    model = tmp_path / "m.ldr"
    model.write_text(ref(2, "brücke.ldr") + "\n" + ref(4, "teilé.dat") + "\n")
    result = _call("bill_of_materials", {"path": str(model)})
    assert _rows(result.structured_content) == {("3001.dat", 2): 1, ("teilé.dat", 4): 1}


# ---------------------------------------------- MCP tools: render arguments

_NOT_A_NUMBER = (
    "azimuth {} is not a number of degrees; give azimuths as comma-separated "
    "degrees, e.g. '-60,120'"
)


@pytest.mark.parametrize(
    ("azimuths", "message"),
    [
        ("", _NOT_A_NUMBER.format("''")),
        ("1,,2", _NOT_A_NUMBER.format("''")),
        ("0x10", _NOT_A_NUMBER.format("'0x10'")),
        ("-60;120", _NOT_A_NUMBER.format("'-60;120'")),
        ("nan", "azimuth nan is not a finite number of degrees"),
        ("1e999", "azimuth inf is not a finite number of degrees"),
        ("-inf", "azimuth -inf is not a finite number of degrees"),
        (",".join(["1"] * 9), "9 azimuths given; between 1 and 8 views are rendered"),
    ],
)
def test_hostile_azimuths_never_reach_blender(azimuths, message, tmp_path, monkeypatch):
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="spy")

    blender = tmp_path / "blender"
    blender.write_text("#!/bin/sh\nexit 1\n")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render.subprocess, "run", run)
    ldr = ref(4, "3001.dat") + "\n"

    refused = _call("render_ldraw_text", {"ldr": ldr, "azimuths": azimuths})
    assert _text(refused) == _refusal("render_ldraw_text", message)
    assert commands == []

    # Positive control: spaces around valid azimuths reach Blender as floats.
    _call(
        "render_ldraw_text", {"ldr": ldr, "azimuths": " -60 , 120 ", "resolution": 64}
    )
    assert len(commands) == 1
    assert "--azimuths=-60.0,120.0" in commands[0]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"limit": 10**30}, f"limit must be between 1 and 200, got {10**30}"),
        ({"limit": 0}, "limit must be between 1 and 200, got 0"),
        ({"limit": -1}, "limit must be between 1 and 200, got -1"),
        (
            {"query": " \t　\n"},
            "empty part query; give one or more words from a description",
        ),
    ],
)
def test_search_parts_refuses_hostile_arguments(args, message, fixture_library):
    refused = _call("search_parts", {"query": "brick", **args})
    assert _text(refused) == _refusal("search_parts", message)

    ok = _call("search_parts", {"query": "BRICK   2 x 4", "limit": 1})
    assert ok.structured_content == {
        "query": "BRICK   2 x 4",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }


@pytest.mark.parametrize(
    "query",
    [
        "0x" + "f" * 5000,
        "9" * 5000,
        "-4",
        "0x2FF88001",
        "\x00",
        "../LDConfig.ldr",
        "%s%n{0}",
    ],
)
def test_lookup_color_answers_hostile_queries_with_no_match(query, fixture_library):
    result = _call("lookup_color", {"query": query})
    assert not result.is_error, _text(result)[:300]
    assert result.structured_content["matches"] == []
    assert result.structured_content["query"] == query

    ok = _call("lookup_color", {"query": " 4 "})
    assert [m["name"] for m in ok.structured_content["matches"]] == ["Red"]
