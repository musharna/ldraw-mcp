"""Error-reporting audit: what a caller sees when each public entry point fails.

Every raise and error path reachable from the MCP tools (`server.py`), the
renderer's Python API (`render.py`), the query module (`bom.py`) and the setup
command (`setup_cli.main`) was read for three things: the exception type is the
one the caller can act on, the message names the bad input, and nothing is
swallowed or leaks past the handler that was written for it.

What follows is the paths where that does not hold, each kept as a strict
xfail that reproduces the bug, plus passing controls for neighbouring paths
that do hold. Each xfail names the exception that leaks today in `raises=`, so
an assertion in its positive control that stops holding fails the test instead
of hiding inside the expected failure.

No network: every `urlopen` is a function that serves bytes from memory. No
real Blender: the render tests run a stand-in executable (a real process, so
the bytes really cross a pipe) and every filesystem target is under
`tmp_path`, with HOME pointed there too.
"""

import asyncio
import io
import json
import locale
import struct
import sys
import zipfile
import zlib
from pathlib import Path

import pytest
from mcp.client import Client
from mcp.server.mcpserver.exceptions import ToolError

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

VIEW = Path(__file__).parent / "data" / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
WARNINGS = "\nSetup finished with warnings — see messages above for manual steps.\n"
COMPLETE = (
    "\n"
    "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
    'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"\n'
)


# ------------------------------------------------------------ setup archives
#
# Both installers extract a downloaded zip inside
# `except (zipfile.BadZipFile, ValueError, OSError)` so that an unusable
# archive is refused with a manual step and `ldraw-mcp-setup` exits 1. Reading
# a member can raise three other things that zipfile documents: RuntimeError
# for an encrypted member, NotImplementedError for a compression method it
# lacks, and zlib.error for a deflate stream that does not decode. None is
# caught, so each escapes `main()` as a traceback, with no manual step.

MEMBER_BODY = b"0 Brick  2 x  4\n" * 64
_LOCAL = b"PK\x03\x04"
_CENTRAL = b"PK\x01\x02"


def _archive(name, method):
    """A one-member archive. Its member starts at offset 0."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", method) as zf:
        zf.writestr(name, MEMBER_BODY)
    data = buf.getvalue()
    assert data.startswith(_LOCAL) and data.count(_CENTRAL) == 1
    return data


def _patch(data, *edits):
    out = bytearray(data)
    for offset, value in edits:
        out[offset : offset + len(value)] = value
    return bytes(out)


def _encrypted(name):
    """Flag bit 0 ("encrypted") set in the local and the central header."""
    data = _archive(name, zipfile.ZIP_STORED)
    central = data.index(_CENTRAL)
    return _patch(
        data, (6, bytes([data[6] | 1])), (central + 8, bytes([data[central + 8] | 1]))
    )


def _unsupported_method(name):
    """Compression method 99 (AE-x), which zipfile has no decompressor for."""
    data = _archive(name, zipfile.ZIP_STORED)
    central = data.index(_CENTRAL)
    method = struct.pack("<H", 99)
    return _patch(data, (8, method), (central + 10, method))


def _member_data_offset(data):
    name_len, extra_len = struct.unpack_from("<HH", data, 26)
    return 30 + name_len + extra_len


def _corrupt_deflate(name):
    """The first bytes of the deflate stream inverted: the directory is intact."""
    data = _archive(name, zipfile.ZIP_DEFLATED)
    start = _member_data_offset(data)
    return _patch(data, (start, bytes(b ^ 0xFF for b in data[start : start + 8])))


def _bad_crc(name):
    """One stored byte changed: the bytes read back, the CRC does not match.
    This one IS handled (BadZipFile); it is the control for the three above."""
    data = _archive(name, zipfile.ZIP_STORED)
    start = _member_data_offset(data)
    return _patch(data, (start, bytes([data[start] ^ 0x01])))


def _decoder_words(data, name, expected_type):
    """What zipfile itself says reading `name` from `data`. Asserts the fixture
    is broken for the stated reason, so the test below cannot pass or fail on
    an archive that is broken some other way."""
    # One statement, in this order: an exception from opening the member (an
    # encrypted one, an unknown method) is still inside pytest.raises.
    with (
        zipfile.ZipFile(io.BytesIO(data)) as zf,
        pytest.raises(expected_type) as caught,
        zf.open(name) as member,
    ):
        member.read()
    assert type(caught.value) is expected_type
    return str(caught.value)


def _leak(kind, raised):
    return pytest.mark.xfail(
        strict=True,
        raises=raised,
        reason=f"setup_cli: a {kind} zip member escapes the archive handler as "
        f"{raised.__module__}.{raised.__name__}, a traceback instead of a refusal",
    )


def _cases(installer):
    """(break, the type zipfile raises) per broken archive, xfail where it leaks."""
    return [
        pytest.param(_bad_crc, zipfile.BadZipFile, id=f"{installer}-bad-crc"),
        pytest.param(
            _encrypted,
            RuntimeError,
            id=f"{installer}-encrypted",
            marks=_leak("encrypted", RuntimeError),
        ),
        pytest.param(
            _unsupported_method,
            NotImplementedError,
            id=f"{installer}-unsupported-method",
            marks=_leak("compression-method-99", NotImplementedError),
        ),
        pytest.param(
            _corrupt_deflate,
            zlib.error,
            id=f"{installer}-corrupt-deflate",
            marks=_leak("corrupt-deflate", zlib.error),
        ),
    ]


def _serve(monkeypatch, answers):
    """Every urlopen answered from `answers` (URL -> bytes); returns the URLs asked."""
    asked = []

    def fake_urlopen(req, timeout):
        url = req if isinstance(req, str) else req.full_url
        asked.append(url)
        return io.BytesIO(answers[url])

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake_urlopen)
    return asked


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    return tmp_path


def _main(monkeypatch, *argv):
    monkeypatch.setattr("sys.argv", ["ldraw-mcp-setup", *argv])
    setup_cli.main()


@pytest.mark.parametrize(("break_it", "raised"), _cases("library"))
def test_setup_refuses_a_library_archive_whose_member_cannot_be_read(
    break_it, raised, monkeypatch, home, capsys
):
    url = setup_cli.LDRAW_LIBRARY_URL
    member = "ldraw/parts/3001.dat"
    broken = break_it(member)
    words = _decoder_words(broken, member, raised)

    # Positive control: the same member, intact, installs and setup succeeds.
    intact = home / "intact"
    _serve(monkeypatch, {url: _archive(member, zipfile.ZIP_DEFLATED)})
    _main(monkeypatch, "--skip-addon", "--ldraw-dir", str(intact))
    assert (intact / "parts" / "3001.dat").read_bytes() == MEMBER_BODY
    assert capsys.readouterr().out.endswith(COMPLETE)

    library = home / "broken"
    asked = _serve(monkeypatch, {url: broken})
    with pytest.raises(SystemExit) as exited:
        _main(monkeypatch, "--skip-addon", "--ldraw-dir", str(library))
    assert exited.value.code == 1
    assert asked == [url]
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {url} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        f"[ldraw] refusing the downloaded archive: {words}\n"
        "[ldraw] manual step: download complete.zip from\n"
        f"          {url}\n"
        f"        and unzip it so that {library}/parts/ exists.\n" + WARNINGS
    )


@pytest.mark.parametrize(("break_it", "raised"), _cases("addon"))
def test_setup_refuses_an_addon_archive_whose_member_cannot_be_read(
    break_it, raised, monkeypatch, home, capsys
):
    api = setup_cli.IMPORTLDRAW_LATEST_API
    asset = "https://example.invalid/importldraw-1.2.3.zip"
    release = json.dumps(
        {"assets": [{"name": "importldraw-1.2.3.zip", "browser_download_url": asset}]}
    ).encode()
    member = "io_scene_importldraw/__init__.py"
    broken = break_it(member)
    words = _decoder_words(broken, member, raised)
    addons = home / ".config" / "blender" / "4.2" / "scripts" / "addons"
    (home / ".config" / "blender" / "4.2").mkdir(parents=True)
    dest = addons / "io_scene_importldraw"

    # Positive control: the same member, intact, installs and setup succeeds.
    _serve(monkeypatch, {api: release, asset: _archive(member, zipfile.ZIP_DEFLATED)})
    _main(monkeypatch, "--skip-library")
    assert (dest / "__init__.py").read_bytes() == MEMBER_BODY
    assert capsys.readouterr().out.endswith(COMPLETE)

    asked = _serve(monkeypatch, {api: release, asset: broken})
    with pytest.raises(SystemExit) as exited:
        _main(monkeypatch, "--skip-library", "--force")
    assert exited.value.code == 1
    assert asked == [api, asset]
    assert capsys.readouterr().out == (
        f"[addon] querying {api} ...\n"
        f"[addon] downloading {asset} ...\n"
        f"[addon] installing into {dest}\n"
        f"[addon] refusing the downloaded archive: {words}\n"
        f"[addon] manual step: download the addon zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
        + WARNINGS
    )


# ------------------------------------------------------- LDConfig.ldr decoding
#
# A model that is not UTF-8 is refused as "<path> is not UTF-8 text: <codec
# words>" (bom._read_model). The library's LDConfig.ldr is read by
# bom._colours_cached with no such handler, so the bare UnicodeDecodeError
# reaches the caller: through the tools, "'utf-8' codec can't decode byte 0xe9
# in position 20: invalid continuation byte", which names no file at all.

RED = b"0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"
LATIN1 = b"0 !COLOUR Rouge_fonc\xe9 CODE 4 VALUE #C91A09 EDGE #333333\n"


def _library(root, ldconfig):
    (root / "parts").mkdir(parents=True)
    (root / "parts" / "3001.dat").write_text("0 Brick  2 x  4\n")
    (root / "LDConfig.ldr").write_bytes(ldconfig)
    return root


def _lookup(library):
    return bom.lookup_colour("4", library)


def _bill(library):
    return bom.bill_of_materials(text=BRICK, library=library)


def _expected(entry, library):
    if entry is _lookup:
        red = {"code": 4, "name": "Red", "rgb": "#C91A09", "edge": "#333333"}
        return {
            "query": "4",
            "by": "code",
            "matches": [{**red, "alpha": None, "finish": None}],
        }
    return {
        "model": "inline.ldr",
        "library": str(library),
        "rows": [
            {
                "part": "3001.dat",
                "description": "Brick  2 x  4",
                "in_library": True,
                "color_code": 4,
                "color_name": "Red",
                "color_rgb": "#C91A09",
                "color_known": True,
                "quantity": 1,
            }
        ],
        "total_parts": 1,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }


@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="bom._colours_cached: a non-UTF-8 LDConfig.ldr leaks a bare "
    "UnicodeDecodeError that does not name the file",
)
@pytest.mark.parametrize(
    "entry", [_lookup, _bill], ids=["lookup_colour", "bill_of_materials"]
)
def test_an_ldconfig_that_is_not_utf8_is_refused_naming_the_file(entry, tmp_path):
    # Positive control: the same declaration in UTF-8 answers in full.
    good = _library(tmp_path / "good", RED)
    assert entry(good) == _expected(entry, good)

    # A separate library, so the colour cache (keyed on path and mtime) cannot
    # answer from the good one.
    bad = _library(tmp_path / "bad", LATIN1)
    with pytest.raises(bom.LDrawModelError) as caught:
        entry(bad)
    message = str(caught.value)
    assert str(bad / "LDConfig.ldr") in message
    assert "'utf-8' codec can't decode byte 0xe9 in position 20" in message


# -------------------------------------------- overrides that name a bad path
#
# The module docstring of render.py: "LDRAW_LIBRARY_PATH ... set to a folder
# without parts/, every lookup raises LDrawRenderError", and LDRAW_MCP_BLENDER
# "set to a path that does not exist, every lookup raises LDrawRenderError
# naming it". Both lookups ask pathlib (`is_dir()`, `exists()`), which on
# 3.11-3.13 answers False only for ENOENT, ENOTDIR, EBADF and ELOOP and raises
# every other OSError. So a path the filesystem refuses to look up at all
# (ENAMETOOLONG here; EACCES under a folder without search permission) leaks
# as a bare OSError that does not name the variable. check_renderer catches
# only LDrawRenderError, so it then fails whole, instead of reporting each
# piece on its own line - which its comment says it exists to do.

NAME_MAX_PLUS = (
    "a" * 300
)  # one component past NAME_MAX (255 on every common filesystem)

before_314 = pytest.mark.skipif(
    sys.version_info >= (3, 14),
    reason="3.14's pathlib answers False for every OSError, so the lookup refuses correctly",
)


@before_314
@pytest.mark.xfail(
    strict=True,
    raises=OSError,
    reason="render.ldraw_library_dir: an LDRAW_LIBRARY_PATH the filesystem cannot "
    "look up raises a bare OSError, not LDrawRenderError naming the variable",
)
def test_a_library_override_that_cannot_be_looked_up_is_refused_naming_it(
    monkeypatch, tmp_path
):
    # Positive controls: a library is found, and an override naming a folder
    # without parts/ is refused in the documented words.
    (tmp_path / "lib" / "parts").mkdir(parents=True)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / "lib"))
    assert ldraw_render.ldraw_library_dir() == tmp_path / "lib"
    nowhere = str(tmp_path / "nowhere")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", nowhere)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.ldraw_library_dir()
    assert str(caught.value) == (
        f"LDRAW_LIBRARY_PATH is set to {nowhere!r}, which has no parts/ folder; "
        "run `ldraw-mcp-setup` to install the library there, or point it at an "
        "LDraw library"
    )

    too_long = str(tmp_path / NAME_MAX_PLUS)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", too_long)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.ldraw_library_dir()
    assert str(caught.value).startswith(f"LDRAW_LIBRARY_PATH is set to {too_long!r}")


@before_314
@pytest.mark.xfail(
    strict=True,
    raises=OSError,
    reason="render.find_blender: an LDRAW_MCP_BLENDER the filesystem cannot look "
    "up raises a bare OSError, not LDrawRenderError naming the variable",
)
def test_a_blender_override_that_cannot_be_looked_up_is_refused_naming_it(
    monkeypatch, tmp_path
):
    # Positive controls: a binary that exists is returned, and one that does
    # not is refused in the documented words.
    binary = tmp_path / "blender"
    binary.write_text("")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(binary))
    assert ldraw_render.find_blender() == str(binary)
    nowhere = str(tmp_path / "nowhere")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", nowhere)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.find_blender()
    assert str(caught.value) == (
        f"LDRAW_MCP_BLENDER is set to {nowhere!r}, which does not exist; "
        "point it at the blender binary, or unset it to search PATH"
    )

    too_long = str(tmp_path / NAME_MAX_PLUS)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", too_long)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.find_blender()
    assert str(caught.value).startswith(f"LDRAW_MCP_BLENDER is set to {too_long!r}")


@before_314
@pytest.mark.xfail(
    strict=True,
    raises=ToolError,
    reason="server.check_renderer: a lookup's OSError escapes its per-piece "
    "handler, so the tool fails whole and hides the piece that was found",
)
def test_check_renderer_reports_each_piece_when_a_lookup_cannot_be_made(
    monkeypatch, tmp_path
):
    binary = tmp_path / "blender"
    binary.write_text("")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(binary))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)

    # Positive control: an override naming a folder without parts/ is reported
    # on the library's line, and blender's line still says what was found.
    nowhere = str(tmp_path / "nowhere")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", nowhere)
    assert server.check_renderer() == (
        f"blender: {binary}\n"
        f"ldraw library: REFUSED: LDRAW_LIBRARY_PATH is set to {nowhere!r}, which "
        "has no parts/ folder; run `ldraw-mcp-setup` to install the library "
        "there, or point it at an LDraw library\n"
        "available: False"
    )

    too_long = str(tmp_path / NAME_MAX_PLUS)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", too_long)
    lines = server.check_renderer().split("\n")
    assert len(lines) == 3
    assert lines[0] == f"blender: {binary}"
    assert lines[1].startswith(
        f"ldraw library: REFUSED: LDRAW_LIBRARY_PATH is set to {too_long!r}"
    )
    assert lines[2] == "available: False"


# ------------------------------------------------ Blender's output, decoded
#
# render_ldraw_report runs Blender with `text=True`, so subprocess decodes both
# pipes strictly in the locale's encoding (UTF-8). One byte that is not UTF-8,
# anywhere in either pipe - a warning naming a Latin-1 file, a font name -
# raises UnicodeDecodeError out of subprocess.run. The render that produced
# every view is thrown away, and a failed render loses its exit code and output
# tail; either way the caller reads "'utf-8' codec can't decode byte 0xe9 in
# position 13: invalid continuation byte", which names neither Blender nor the
# model.

STAND_IN = """\
import json, shutil, sys
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
sys.stdout.buffer.write(bytes.fromhex(plan["stdout"]))
sys.stderr.buffer.write(bytes.fromhex(plan["stderr"]))
sys.exit(plan["exit"])
"""

REPORT = (ldraw_render.REPORT_PREFIX + '{"missing": [], "refused": []}\n').encode()

utf8_locale = pytest.mark.skipif(
    locale.getpreferredencoding(False).lower().replace("-", "") != "utf8",
    reason="subprocess decodes in the locale's encoding; byte 0xe9 is only invalid in UTF-8",
)


def _stand_in(monkeypatch, tmp_path, *, exit_code, stderr):
    """A real executable where Blender is looked up: it writes one view per
    azimuth, the report on stdout, `stderr` (bytes) on stderr, and exits."""
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan = {
        "view": str(VIEW),
        "stdout": REPORT.hex(),
        "stderr": stderr.hex(),
        "exit": exit_code,
    }
    program.with_suffix(".json").write_text(json.dumps(plan))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(program))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")


@utf8_locale
@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="render.render_ldraw_report: one non-UTF-8 byte on Blender's stderr "
    "discards a finished render with a bare UnicodeDecodeError",
)
def test_a_finished_render_survives_a_non_utf8_byte_in_blenders_output(
    monkeypatch, tmp_path
):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)

    # Positive control: the same run with an ASCII warning is a render.
    _stand_in(monkeypatch, tmp_path, exit_code=0, stderr=b"Warning: cafe font\n")
    out = tmp_path / "ascii.png"
    result = ldraw_render.render_ldraw_report(str(model), str(out), azimuths=(0.0,))
    assert result == ldraw_render.RenderResult(str(out), ())
    assert out.is_file()

    _stand_in(monkeypatch, tmp_path, exit_code=0, stderr=b"Warning: caf\xe9 font\n")
    out = tmp_path / "latin1.png"
    result = ldraw_render.render_ldraw_report(str(model), str(out), azimuths=(0.0,))
    assert result == ldraw_render.RenderResult(str(out), ())
    assert out.is_file()


@utf8_locale
@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="render.render_ldraw_report: a failed render whose output holds a "
    "non-UTF-8 byte loses its exit code and output to a bare UnicodeDecodeError",
)
def test_a_failed_render_with_a_non_utf8_byte_still_names_blender_and_its_exit(
    monkeypatch, tmp_path
):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"

    # Positive control: an ASCII failure gives its exit code and output tail.
    _stand_in(monkeypatch, tmp_path, exit_code=3, stderr=b"Error: device lost\n")
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(out), azimuths=(0.0,))
    assert str(caught.value) == (
        "blender render failed (exit 3, missing 0 view(s)):\n"
        + REPORT.decode()
        + "Error: device lost"
    )

    _stand_in(monkeypatch, tmp_path, exit_code=3, stderr=b"Error: caf\xe9 lost\n")
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(out), azimuths=(0.0,))
    assert str(caught.value).startswith(
        "blender render failed (exit 3, missing 0 view(s)):\n" + REPORT.decode()
    )
    assert not out.exists()


# ------------------------------------------ a refusal that does reach the caller


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def test_a_colour_that_is_not_a_code_is_named_with_its_line_through_the_tool(
    monkeypatch,
):
    """`_split_sections` refuses a type-1 colour that is neither a decimal code
    nor 0x2RRGGBB. No test read that message: the refusal names the origin, the
    line number and the token, and reaches the caller through the protocol."""
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)

    # Positive control: the same model with a real colour is counted.
    result = _call("bill_of_materials", {"ldr": "0 tower\n" + BRICK})
    assert not result.is_error
    assert result.structured_content == {
        "model": "inline.ldr",
        "library": None,
        "rows": [
            {
                "part": "3001.dat",
                "description": None,
                "in_library": None,
                "color_code": 4,
                "color_name": None,
                "color_rgb": None,
                "color_known": None,
                "quantity": 1,
            }
        ],
        "total_parts": 1,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }

    result = _call(
        "bill_of_materials", {"ldr": "0 tower\n" + BRICK.replace("1 4 ", "1 red ", 1)}
    )
    assert result.is_error
    assert _text(result) == (
        "Error executing tool bill_of_materials: "
        "inline.ldr:2: colour 'red' is neither a code nor 0x2RRGGBB"
    )
