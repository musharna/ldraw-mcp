"""Crashes found by the property fuzz in `test_fuzz_properties.py` (2026-12-14).

One section per crash. Each test was seen to fail on the code before its fix,
for the reason it names, and holds the valid path beside the refusal.
"""

import asyncio
import errno
import io
import os
import sys
import zipfile
from fractions import Fraction
from pathlib import Path

import pytest
from mcp.client import Client

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
MATRIX = "0 0 0 1 0 0 0 1 0 0 0 1"


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


# ------------------------------------------- a part name past NAME_MAX


TOO_LONG = "p" * 300 + ".dat"  # NAME_MAX is 255 on ext4, tmpfs, APFS, NTFS


def test_a_part_name_too_long_for_the_filesystem_is_not_in_the_library(
    monkeypatch,
):
    """`part_description` promises None for a part the library lacks; a name
    past NAME_MAX made `is_file()` raise ENAMETOOLONG, so the whole parts list
    was refused instead of listing that one part as not in the library."""
    assert bom.part_description(FIXTURE_LIBRARY, "3001.dat") == "Brick  2 x  4"
    assert bom.part_description(FIXTURE_LIBRARY, TOO_LONG) is None

    ldr = f"1 4 {MATRIX} 3001.dat\n1 4 {MATRIX} {TOO_LONG}\n"
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: FIXTURE_LIBRARY)
    result = _call("bill_of_materials", {"ldr": ldr})
    assert not result.is_error
    assert result.structured_content == {
        "model": "inline.ldr",
        "library": str(FIXTURE_LIBRARY),
        "rows": [
            {
                "part": "3001.dat",
                "description": "Brick  2 x  4",
                "in_library": True,
                "color_code": 4,
                "color_name": "Red",
                "color_rgb": "#B40000",
                "color_known": True,
                "quantity": 1,
            },
            {
                "part": TOO_LONG,
                "description": None,
                "in_library": False,
                "color_code": 4,
                "color_name": "Red",
                "color_rgb": "#B40000",
                "color_known": True,
                "quantity": 1,
            },
        ],
        "total_parts": 2,
        "unknown_color_codes": [],
        "parts_not_in_library": [TOO_LONG],
    }


def test_only_a_name_too_long_reads_as_absent_other_errors_still_raise(monkeypatch):
    """The library being unreadable is not the part being absent."""
    denied = OSError(errno.EACCES, "Permission denied")

    def is_file(self):
        raise denied

    monkeypatch.setattr(Path, "is_file", is_file)
    with pytest.raises(OSError) as caught:
        bom.part_description(FIXTURE_LIBRARY, "3001.dat")
    assert caught.value is denied


# ------------------------------------------- search_parts with a non-integer limit


@pytest.mark.parametrize("limit", [2.5, 1.0, True, "5", None])
def test_a_limit_that_is_not_an_integer_is_refused_by_name(limit):
    """`search_parts` refuses a limit by name, but checked only its range: 2.5
    passed `1 <= limit <= 200` and then crashed slicing the hits (TypeError)."""
    found = bom.search_parts("brick", FIXTURE_LIBRARY, 1)
    assert found == {
        "query": "brick",
        "total_matches": 3,
        "truncated": True,
        "parts": [{"part": "3001.dat", "description": "Brick  2 x  4"}],
    }
    with pytest.raises(ValueError) as caught:
        bom.search_parts("brick", FIXTURE_LIBRARY, limit)
    assert str(caught.value) == f"limit must be an integer, got {limit!r}"


# ------------------------------------------- LDConfig.ldr with a non-integer field


@pytest.mark.parametrize(
    ("line", "message"),
    [
        (
            "0 !COLOUR Red CODE x VALUE #B40000",
            "LDConfig.ldr:2: CODE 'x' is not an integer",
        ),
        (
            "0 !COLOUR Red CODE CODE VALUE #B40000",
            "LDConfig.ldr:2: CODE 'CODE' is not an integer",
        ),
        (
            "0 !COLOUR Red CODE 4 VALUE #B40000 ALPHA 0.5",
            "LDConfig.ldr:2: ALPHA '0.5' is not an integer",
        ),
    ],
)
def test_a_non_integer_code_or_alpha_is_refused_with_its_line(line, message):
    """Every other malformed `!COLOUR` line is refused as LDrawLibraryError
    naming LDConfig.ldr and the line; CODE and ALPHA went to int() unguarded
    and escaped as a bare `invalid literal for int()` naming neither."""
    good = "0 !COLOUR Black CODE 0 VALUE #1B2A34 EDGE #808080 ALPHA 128"
    assert bom.parse_ldconfig(good) == {
        0: {
            "code": 0,
            "name": "Black",
            "rgb": "#1B2A34",
            "edge": "#808080",
            "alpha": 128,
            "finish": None,
        }
    }
    with pytest.raises(bom.LDrawLibraryError) as caught:
        bom.parse_ldconfig(good + "\n" + line)
    assert str(caught.value) == message


# ------------------------------------------- an azimuth too large for a float


@pytest.mark.parametrize(
    "huge",
    [10**400, -(10**400), Fraction(10**400, 3), 10**5000],
    # 10**5000 is past the 4300 digits str() of an int allows
    ids=["int", "negative-int", "fraction", "past-str-limit"],
)
def test_an_azimuth_too_large_for_a_float_is_refused_by_name(huge):
    """`check_render_request` promises a ValueError naming the argument, but
    `math.isfinite` converts to float and raised OverflowError for an integer
    past 1.8e308: an exception the server masks as a bug. Blender reads every
    azimuth as a float, so such a number would be inf there."""
    assert ldraw_render.check_render_request([10**3, Fraction(1, 3)], 24, 640) is None
    with pytest.raises(ValueError) as caught:
        ldraw_render.check_render_request([0.0, huge], 24, 640)
    assert str(caught.value) == "azimuth too large to be a finite number of degrees"
    with pytest.raises(ValueError) as caught:
        ldraw_render.check_render_request([float("inf")], 24, 640)
    assert str(caught.value) == "azimuth inf is not a finite number of degrees"


# ------------------------------------------- a library folder that cannot be made


LIBRARY_URL = "https://library.ldraw.org/library/updates/complete.zip"


def _serve_library(monkeypatch):
    """Serve a one-part library for every `urlopen` and return the calls made."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("ldraw/parts/3001.dat", "0 Brick  2 x  4\n")
    calls = []

    def urlopen(*args, **kwargs):
        calls.append((args, kwargs))
        return io.BytesIO(buf.getvalue())

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    return calls


@pytest.mark.parametrize(
    ("where", "reason"),
    [("taken", "File exists"), ("taken/lib", "Not a directory")],
)
def test_a_library_folder_that_cannot_be_made_is_a_logged_failure(
    monkeypatch, capsys, tmp_path, where, reason
):
    """`install_ldraw_library` logs every failure with a manual step and returns
    False, but made the folder outside that handling: a path that is a file,
    or under one, escaped as a FileExistsError / NotADirectoryError traceback."""
    calls = _serve_library(monkeypatch)
    good = tmp_path / "ldraw"
    assert setup_cli.install_ldraw_library(good) is True
    assert (good / "parts" / "3001.dat").read_text() == "0 Brick  2 x  4\n"
    assert len(calls) == 1
    capsys.readouterr()

    (tmp_path / "taken").write_text("not a folder")
    dest = tmp_path / where
    assert setup_cli.install_ldraw_library(dest) is False
    assert capsys.readouterr().out == (
        f"[ldraw] cannot create the library folder {dest}: {reason}\n"
        "[ldraw] manual step: re-run with --ldraw-dir (or LDRAW_LIBRARY_PATH) "
        "naming a folder that can be created\n"
    )
    assert len(calls) == 1  # refused before downloading
    assert (tmp_path / "taken").read_text() == "not a folder"


def test_setup_with_a_library_folder_that_is_a_file_exits_1(
    monkeypatch, capsys, tmp_path
):
    _serve_library(monkeypatch)
    taken = tmp_path / "taken"
    taken.write_text("not a folder")
    monkeypatch.setattr(
        sys, "argv", ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", str(taken)]
    )
    with pytest.raises(SystemExit) as caught:
        setup_cli.main()
    assert caught.value.code == 1
    assert capsys.readouterr().out.endswith(
        "\nSetup finished with warnings — see messages above for manual steps.\n"
    )


# ------------------------------------------- a library folder under ~nosuchuser


NO_USER = "~nosuchuser_ldraw_mcp_fuzz/lib"


@pytest.mark.parametrize("via_env", [False, True], ids=["--ldraw-dir", "env"])
def test_a_library_folder_under_an_unknown_user_is_an_argument_error(
    monkeypatch, capsys, tmp_path, via_env
):
    """`Path.expanduser` raises RuntimeError for `~name` when there is no user
    `name` (a shell leaves such a word unexpanded), and setup let it escape as
    a traceback. It is now refused the way argparse refuses a bad argument."""
    calls = _serve_library(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setattr(
        sys, "argv", ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", "~/lib"]
    )
    setup_cli.main()  # ~ alone is HOME: installs and returns
    assert (tmp_path / "lib" / "parts" / "3001.dat").is_file()
    assert len(calls) == 1
    capsys.readouterr()

    argv = ["ldraw-mcp-setup", "--skip-addon"]
    if via_env:
        monkeypatch.setenv("LDRAW_LIBRARY_PATH", NO_USER)
    else:
        argv += ["--ldraw-dir", NO_USER]
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(SystemExit) as caught:
        setup_cli.main()
    assert caught.value.code == 2
    out, err = capsys.readouterr()
    assert out == ""
    assert err.endswith(
        f"ldraw-mcp-setup: error: library folder {NO_USER!r} starts with a ~ "
        "that names no home folder\n"
    )
    assert len(calls) == 1  # refused before downloading


# ------------------------------------------- a sibling model that is a symlink loop


PREFIX = "Error executing tool bill_of_materials: "


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def test_a_sibling_that_is_a_symlink_loop_is_refused_on_every_python(tmp_path):
    """Before 3.13, `Path.resolve()` raises RuntimeError on a symlink loop, so a
    model referencing a looping `loop.ldr` beside it crashed `check_inside`
    and the server masked it as a bug (3.13 returns the path, and the read
    that follows refuses it with ELOOP). `os.path.realpath` does not raise on
    any version, so every supported Python now gives that refusal."""
    (tmp_path / "sub.ldr").write_text(f"1 16 {MATRIX} 3001.dat\n")
    os.symlink("loop.ldr", tmp_path / "loop.ldr")
    outside = tmp_path.parent / f"{tmp_path.name}-outside.ldr"
    outside.write_text(f"1 16 {MATRIX} 3001.dat\n")
    os.symlink(outside, tmp_path / "away.ldr")

    good = tmp_path / "good.ldr"
    good.write_text(f"1 4 {MATRIX} sub.ldr\n")
    result = _call("bill_of_materials", {"path": str(good)})
    assert not result.is_error
    assert [
        (r["part"], r["color_code"]) for r in result.structured_content["rows"]
    ] == [("3001.dat", 4)]

    away = tmp_path / "away-model.ldr"
    away.write_text(f"1 4 {MATRIX} away.ldr\n")
    result = _call("bill_of_materials", {"path": str(away)})
    assert result.is_error
    assert _text(result) == PREFIX + (
        "reference 'away.ldr' resolves outside the model's directory; "
        "refusing to follow it"
    )

    looped = tmp_path / "looped.ldr"
    looped.write_text(f"1 4 {MATRIX} loop.ldr\n")
    result = _call("bill_of_materials", {"path": str(looped)})
    assert result.is_error
    assert _text(result) == PREFIX + (
        f"[Errno {errno.ELOOP}] {os.strerror(errno.ELOOP)}: "
        f"'{tmp_path.resolve() / 'loop.ldr'}'"
    )


# ------------------------------------------- an install folder holding a symlink loop


def test_an_install_folder_holding_a_symlink_loop_is_a_logged_failure(
    monkeypatch, capsys, tmp_path
):
    """`_contained` checks each zip member with `Path.resolve()`, which before
    Python 3.13 raises RuntimeError when the destination holds a symlink loop;
    both installers catch OSError and ValueError there, so it escaped as a
    traceback. Now every Python reaches the write, which the filesystem
    refuses (EEXIST: the loop's name is taken) and the installer logs."""
    _serve_library(monkeypatch)
    assert setup_cli.install_ldraw_library(tmp_path / "fresh") is True
    capsys.readouterr()

    lib = tmp_path / "lib"
    lib.mkdir()
    os.symlink("parts", lib / "parts")
    assert setup_cli.install_ldraw_library(lib) is False
    assert capsys.readouterr().out == (
        f"[ldraw] downloading {LIBRARY_URL} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        f"[ldraw] refusing the downloaded archive: [Errno {errno.EEXIST}] "
        f"{os.strerror(errno.EEXIST)}: '{lib / 'parts'}'\n"
        "[ldraw] manual step: download complete.zip from\n"
        f"          {LIBRARY_URL}\n"
        f"        and unzip it so that {lib}/parts/ exists.\n"
    )

    addon = io.BytesIO()
    with zipfile.ZipFile(addon, "w") as zf:
        zf.writestr("addon-1.0/__init__.py", "x = 1\n")
        zf.writestr("addon-1.0/loadldraw/loadldraw.py", "")
    release = (
        b'{"assets": [{"name": "a.zip", "browser_download_url": "https://x/a.zip"}]}'
    )

    def urlopen(req, *args, **kwargs):
        url = getattr(req, "full_url", req)
        return io.BytesIO(
            release if url == setup_cli.IMPORTLDRAW_LATEST_API else addon.getvalue()
        )

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", urlopen)
    fresh = tmp_path / "addons-fresh"
    assert setup_cli.install_importldraw_addon([fresh]) is True
    assert (fresh / "io_scene_importldraw" / "loadldraw" / "loadldraw.py").is_file()
    capsys.readouterr()

    addons = tmp_path / "addons"
    addons.mkdir()
    os.symlink("io_scene_importldraw", addons / "io_scene_importldraw")
    assert setup_cli.install_importldraw_addon([addons]) is False
    out = capsys.readouterr().out
    assert out.startswith(
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...\n"
        "[addon] downloading https://x/a.zip ...\n"
        f"[addon] installing into {addons / 'io_scene_importldraw'}\n"
        # The loop is in this addons folder, not in the archive: since the
        # 2026-12-15 review the failure names the folder, and the folders
        # after it would still be installed.
        f"[addon] could not install into {addons / 'io_scene_importldraw'}: "
        f"[Errno {errno.EEXIST}] "
    ), out
    assert out.endswith(
        "[addon] manual step: download the addon zip from "
        f"{setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
    )
