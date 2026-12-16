"""Persistence and compatibility audit: files one run, version or process
writes and another reads back.

What is on disk here, and who writes and reads it:

- the LDraw library and the ImportLDraw add-on, written by `ldraw-mcp-setup`
  (`setup_cli`) and read by every later run of it, by `render`'s lookups and by
  the queries in `bom`;
- `LDConfig.ldr` and the part headers, read through two in-process caches in
  `bom` that outlive any one call;
- model files, written by LDraw editors (or by `render_ldraw_text`, for inline
  text) and read both by `bom` and by ImportLDraw inside Blender;
- the per-view PNGs Blender writes and `render` reads back.

Every test below that reproduces a bug is a strict xfail whose `raises` is
`StillBroken`: the bug is asserted through `_fixed`, which raises only that
type, so an ordinary `AssertionError` from a positive control (or anything
else) fails the test instead of passing as the expected failure. Each bug's
test holds a positive control: the valid path, beside it, asserted whole.

No test touches the network (every `urlopen` is a spy serving bytes from
memory) or a real Blender install (every library and add-on folder is under
`tmp_path`, and Blender, where one runs, is a stand-in executable).
"""

import codecs
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from ldraw_mcp import bom, setup_cli
from ldraw_mcp import render as ldraw_render


class StillBroken(AssertionError):
    """The bug a strict-xfail test reproduces is still there."""


def _fixed(actual, expected, what):
    """Assert the fixed behaviour; raise StillBroken (only) when it is absent."""
    if actual != expected:
        raise StillBroken(f"{what}\n  got:      {actual!r}\n  expected: {expected!r}")


def _outcome(fn, *args, **kwargs):
    """("returned", value) or ("raised", type name, message): a refusal and an
    answer compared in one equality."""
    try:
        return ("returned", fn(*args, **kwargs))
    except Exception as exc:  # noqa: BLE001 - the type is part of the result
        return ("raised", type(exc).__name__, str(exc))


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _row(part, colour, quantity, **library_fields):
    row = {
        "part": part,
        "description": None,
        "in_library": None,
        "color_code": colour,
        "color_name": None,
        "color_rgb": None,
        "color_known": None,
        "quantity": quantity,
    }
    row.update(library_fields)
    return row


def _tree(root):
    """Every path under `root`: a directory as "rel/" -> None, a file as "rel" -> bytes."""
    tree = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        tree[rel + "/" if path.is_dir() else rel] = (
            None if path.is_dir() else path.read_bytes()
        )
    return tree


def _holds(root, expected):
    """The part of `root`'s tree that `expected` names: a fix may add files of
    its own (a marker of a finished install), but every expected path must be
    there with exactly the expected content."""
    tree = _tree(root)
    return {rel: tree.get(rel, "<absent>") for rel in expected}


def _zip(members):
    """A stored (uncompressed) archive of `members`, name -> bytes, in order."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _corrupt(archive, data):
    """`archive` with one byte of the member holding `data` changed, so that
    member fails its CRC check when read. Members are stored, so their bytes
    appear in the archive as written."""
    assert archive.count(data) == 1, "the corrupted member's bytes must be unique"
    at = archive.index(data)
    return archive[:at] + bytes([data[0] ^ 0x01]) + archive[at + 1 :]


class _Net:
    """Stands in for `urllib.request.urlopen`: serves `responses[url]` (bytes)
    and records each URL asked for. Nothing leaves the process."""

    def __init__(self, monkeypatch, responses):
        self.responses = responses
        self.urls = []
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self._open)

    def _open(self, req, timeout=None):
        url = getattr(req, "full_url", req)
        self.urls.append(url)
        return io.BytesIO(self.responses[url])


@pytest.fixture(autouse=True)
def _cold_caches(monkeypatch):
    """Both of bom's process-wide caches start empty and are left empty."""
    bom._colours_cached.cache_clear()
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    yield
    bom._colours_cached.cache_clear()


# --------------------------------------------------------------------------
# the LDraw library, as one run of ldraw-mcp-setup leaves it for the next
# --------------------------------------------------------------------------

LIBRARY_URL = setup_cli.LDRAW_LIBRARY_URL
LDCONFIG = b"0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333\n"
LIB_V1 = {
    "ldraw/LDConfig.ldr": LDCONFIG,
    "ldraw/parts/3001.dat": b"0 Brick  2 x  4\n",
    "ldraw/parts/3002.dat": b"0 Brick  2 x  3\n",
}
LIB_V2 = {
    "ldraw/LDConfig.ldr": LDCONFIG,
    "ldraw/parts/3001.dat": b"0 Brick  2 x  4 (2026-02)\n",
    "ldraw/parts/3002.dat": b"0 Brick  2 x  3 (2026-02)\n",
}


def _installed_tree(members):
    """The library folder's tree after `members` is extracted into it."""
    tree = {"parts/": None}
    for name, data in members.items():
        tree[name.removeprefix("ldraw/")] = data
    return dict(sorted(tree.items()))


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="setup_cli.install_ldraw_library: an extraction that failed part-way "
    "leaves parts/, so the next run skips it as 'already present' and the "
    "truncated library is used from then on",
)
def test_a_library_install_that_failed_part_way_is_not_taken_as_installed(
    monkeypatch, tmp_path, capsys
):
    good = _zip(LIB_V1)
    net = _Net(monkeypatch, {LIBRARY_URL: good})

    # Positive control: a whole install, then a second run that rightly skips
    # it without a download.
    whole = tmp_path / "whole"
    assert setup_cli.install_ldraw_library(whole) is True
    assert setup_cli.install_ldraw_library(whole) is True
    assert net.urls == [LIBRARY_URL]
    assert _tree(whole) == _installed_tree(LIB_V1)
    capsys.readouterr()

    # The download is damaged in its last member (a bad CRC; a full disk or a
    # killed process stops extraction at the same point). The run fails, and
    # says so.
    lib = tmp_path / "lib"
    net.responses[LIBRARY_URL] = _corrupt(good, LIB_V1["ldraw/parts/3002.dat"])
    assert setup_cli.install_ldraw_library(lib) is False
    assert (
        "[ldraw] refusing the downloaded archive: Bad CRC-32 for file "
        "'ldraw/parts/3002.dat'"
    ) in capsys.readouterr().out.splitlines()

    # The user re-runs the setup, with a good download available this time.
    net.responses[LIBRARY_URL] = good
    asked = len(net.urls)
    rerun = setup_cli.install_ldraw_library(lib)
    _fixed(
        (rerun, net.urls[asked:], _holds(lib, _installed_tree(LIB_V1))),
        (True, [LIBRARY_URL], _installed_tree(LIB_V1)),
        "a second run after a failed install must fetch and complete the library",
    )


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="setup_cli.install_ldraw_library: --force opens each existing file "
    "for writing before its new bytes pass the CRC check, so a damaged download "
    "truncates a working library's part to 0 bytes",
)
def test_a_forced_reinstall_that_fails_leaves_the_existing_files_intact(
    monkeypatch, tmp_path, capsys
):
    net = _Net(monkeypatch, {LIBRARY_URL: _zip(LIB_V1)})

    # Positive control: v1, then a good v2 forced over it, replaces every file.
    control = tmp_path / "control"
    assert setup_cli.install_ldraw_library(control) is True
    net.responses[LIBRARY_URL] = _zip(LIB_V2)
    assert setup_cli.install_ldraw_library(control, force=True) is True
    assert _tree(control) == _installed_tree(LIB_V2)

    lib = tmp_path / "lib"
    net.responses[LIBRARY_URL] = _zip(LIB_V1)
    assert setup_cli.install_ldraw_library(lib) is True
    net.responses[LIBRARY_URL] = _corrupt(_zip(LIB_V2), LIB_V2["ldraw/parts/3002.dat"])
    assert setup_cli.install_ldraw_library(lib, force=True) is False
    capsys.readouterr()

    # The member that failed its check must not have destroyed the file it
    # was about to replace: the library worked before this run.
    _fixed(
        (lib / "parts" / "3002.dat").read_bytes(),
        LIB_V1["ldraw/parts/3002.dat"],
        "parts/3002.dat after a forced reinstall whose 3002.dat failed its CRC",
    )


# --------------------------------------------------------------------------
# the ImportLDraw add-on, as one run (or one Blender version) leaves it
# --------------------------------------------------------------------------

API = setup_cli.IMPORTLDRAW_LATEST_API
ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1.2.1/importldraw1.2.1.zip"
RELEASE = json.dumps(
    {"assets": [{"name": "importldraw1.2.1.zip", "browser_download_url": ASSET}]}
).encode()
ADDON = {
    "ImportLDraw-1.2.1/__init__.py": b"bl_info = {}\n",
    "ImportLDraw-1.2.1/loadldraw/__init__.py": b"",
    "ImportLDraw-1.2.1/loadldraw/loadldraw.py": b"class FileSystem:  # 1.2.1\n",
}
PACKAGE = {
    "io_scene_importldraw/": None,
    "io_scene_importldraw/__init__.py": b"bl_info = {}\n",
    "io_scene_importldraw/loadldraw/": None,
    "io_scene_importldraw/loadldraw/__init__.py": b"",
    "io_scene_importldraw/loadldraw/loadldraw.py": b"class FileSystem:  # 1.2.1\n",
}


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="setup_cli.install_importldraw_addon: skips when ANY detected Blender "
    "has the add-on, so a Blender version added later never gets it and setup "
    "reports success",
)
def test_a_blender_version_added_after_the_first_setup_gets_the_addon(
    monkeypatch, tmp_path, capsys
):
    net = _Net(monkeypatch, {API: RELEASE, ASSET: _zip(ADDON)})

    # Positive control: every detected Blender has it, so nothing is fetched.
    both = [tmp_path / "both" / v / "addons" for v in ("4.1", "4.2")]
    for d in both:
        (d / "io_scene_importldraw").mkdir(parents=True)
        (d / "io_scene_importldraw" / "__init__.py").write_bytes(b"old\n")
    assert setup_cli.install_importldraw_addon(both) is True
    assert net.urls == []

    # Blender 4.1 was set up by an earlier run; 4.2 was installed since and
    # its addons folder has never held the add-on.
    old, new = (tmp_path / "later" / v / "addons" for v in ("4.1", "4.2"))
    (old / "io_scene_importldraw").mkdir(parents=True)
    (old / "io_scene_importldraw" / "__init__.py").write_bytes(b"old\n")
    new.mkdir(parents=True)
    ok = setup_cli.install_importldraw_addon([old, new])
    capsys.readouterr()
    _fixed(
        (ok, _holds(new, PACKAGE)),
        (True, PACKAGE),
        "the addons folder of a Blender that lacks the add-on, after setup succeeds",
    )


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="setup_cli.install_importldraw_addon: an extraction that failed "
    "part-way leaves io_scene_importldraw/, so the next run skips it as "
    "'already installed' and Blender keeps a broken add-on",
)
def test_an_addon_install_that_failed_part_way_is_not_taken_as_installed(
    monkeypatch, tmp_path, capsys
):
    good = _zip(ADDON)
    net = _Net(monkeypatch, {API: RELEASE, ASSET: good})

    # Positive control: a whole install, then a second run that skips it offline.
    whole = tmp_path / "whole" / "addons"
    assert setup_cli.install_importldraw_addon([whole]) is True
    assert setup_cli.install_importldraw_addon([whole]) is True
    assert net.urls == [API, ASSET]
    assert _tree(whole) == PACKAGE
    capsys.readouterr()

    addons = tmp_path / "addons"
    net.responses[ASSET] = _corrupt(
        good, ADDON["ImportLDraw-1.2.1/loadldraw/loadldraw.py"]
    )
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert (
        "[addon] refusing the downloaded archive: Bad CRC-32 for file "
        "'ImportLDraw-1.2.1/loadldraw/loadldraw.py'"
    ) in capsys.readouterr().out.splitlines()

    net.responses[ASSET] = good
    rerun = setup_cli.install_importldraw_addon([addons])
    capsys.readouterr()
    _fixed(
        (rerun, _holds(addons, PACKAGE)),
        (True, PACKAGE),
        "a second run after a failed add-on install must complete the add-on",
    )


# --------------------------------------------------------------------------
# model files: what an editor wrote, read by bom and by ImportLDraw alike
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="bom._split_sections: inline text that keeps a file's byte order mark "
    "(U+FEFF) reads its first line as '\\ufeff1', so that part is dropped from the "
    "count with no error; the same bytes read from disk count it",
)
def test_inline_text_with_a_byte_order_mark_counts_like_the_file_it_came_from(
    tmp_path,
):
    lines = [_line(4, "3001.dat"), _line(1, "3002.dat")]
    model = tmp_path / "car.ldr"
    model.write_bytes(codecs.BOM_UTF8 + "\r\n".join([*lines, ""]).encode("utf-8"))
    counted = {
        "library": None,
        "rows": [_row("3001.dat", 4, 1), _row("3002.dat", 1, 1)],
        "total_parts": 2,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }

    # Positive control: the file itself, read by path.
    assert bom.bill_of_materials(path=model) == {"model": "car.ldr", **counted}

    # The file's text as a client hands it over when it decodes as plain UTF-8
    # (Node's readFileSync(p, "utf8"), Python's encoding="utf-8"): U+FEFF kept.
    text = model.read_text(encoding="utf-8")
    assert text.startswith("﻿1 4 ")
    _fixed(
        bom.bill_of_materials(text=text),
        {"model": "inline.ldr", **counted},
        "the bill of materials of the file's text given inline",
    )


# Every character str.splitlines() ends a line at, beyond \n and \r. A file read
# as LDraw readers read it (ImportLDraw: open(...).readlines(), universal
# newlines) ends lines at \n, \r and \r\n only. U+0085 is what a cp1252 "..."
# (0x85) becomes when a file is converted as if it were Latin-1; U+2028 comes
# with text pasted from the web.
UNICODE_ONLY_BREAKS = ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", " ", " "]


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="bom._split_sections: str.splitlines() also breaks at \\x0b, \\x0c, "
    "\\x1c-\\x1e, U+0085, U+2028 and U+2029, so a comment holding one is split; "
    "a model the renderer reads is refused, and every later line number is off",
)
def test_only_ldraw_line_endings_split_a_model_into_lines(tmp_path):
    brick = _line(4, "3001.dat")
    counted = {
        "model": "m.ldr",
        "library": None,
        "rows": [_row("3001.dat", 4, 1)],
        "total_parts": 1,
        "unknown_color_codes": [],
        "parts_not_in_library": [],
    }
    model = tmp_path / "m.ldr"

    # Positive control: an ordinary comment, then the brick; and a malformed
    # line named by the line number an editor shows.
    model.write_text(f"0 // wheels: 1 per axle\n{brick}\n", encoding="utf-8")
    assert bom.bill_of_materials(path=model) == counted
    model.write_text("0 // page\n1 4 bad\n", encoding="utf-8")
    assert _outcome(bom.bill_of_materials, path=model) == (
        "raised",
        "LDrawModelError",
        "m.ldr:2: type-1 line has 3 fields, needs 15",
    )

    for sep in UNICODE_ONLY_BREAKS:
        model.write_text(f"0 // wheels:{sep}1 per axle\n{brick}\n", encoding="utf-8")
        # What the renderer's importer reads: two lines, the first a comment.
        with model.open(encoding="utf-8") as fh:
            assert [ln.split()[0] for ln in fh.readlines()] == ["0", "1"], repr(sep)
        _fixed(
            _outcome(bom.bill_of_materials, path=model),
            ("returned", counted),
            f"bill of materials of a model whose comment holds {sep!r}",
        )

        model.write_text(f"0 // page{sep}\n1 4 bad\n", encoding="utf-8")
        _fixed(
            _outcome(bom.bill_of_materials, path=model),
            (
                "raised",
                "LDrawModelError",
                "m.ldr:2: type-1 line has 3 fields, needs 15",
            ),
            f"the line number of a malformed line after a comment holding {sep!r}",
        )


# --------------------------------------------------------------------------
# the library as installed on disk, read by bom's lookups and caches
# --------------------------------------------------------------------------


def _library(root, parts):
    (root / "parts").mkdir(parents=True)
    (root / "LDConfig.ldr").write_bytes(LDCONFIG)
    for name, header in parts.items():
        (root / "parts" / name).write_bytes(header)
    return root


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="bom.part_description: looks up parts/<lower-case name> exactly, so a "
    "library whose files are upper case (3001.DAT, as older and Windows-made "
    "libraries are) is 'not in library' though search_parts lists the part and "
    "ImportLDraw renders it",
)
def test_a_part_file_stored_in_upper_case_is_in_the_library(tmp_path):
    library = _library(
        tmp_path / "ldraw",
        {"3001.DAT": b"0 Brick  2 x  4\n", "3002.dat": b"0 Brick  2 x  3\n"},
    )
    red = {"color_known": True, "color_name": "Red", "color_rgb": "#B40000"}

    # Positive control: the same library's index names both parts, and a part
    # stored in lower case is described.
    assert bom.search_parts("brick", library) == {
        "query": "brick",
        "total_matches": 2,
        "truncated": False,
        "parts": [
            {"part": "3001.dat", "description": "Brick  2 x  4"},
            {"part": "3002.dat", "description": "Brick  2 x  3"},
        ],
    }
    assert bom.part_description(library, "3002.dat") == "Brick  2 x  3"

    text = "\n".join([_line(4, "3001.dat"), _line(4, "3002.dat")])
    _fixed(
        bom.bill_of_materials(text=text, library=library),
        {
            "model": "inline.ldr",
            "library": str(library),
            "rows": [
                _row(
                    "3001.dat",
                    4,
                    1,
                    description="Brick  2 x  4",
                    in_library=True,
                    **red,
                ),
                _row(
                    "3002.dat",
                    4,
                    1,
                    description="Brick  2 x  3",
                    in_library=True,
                    **red,
                ),
            ],
            "total_parts": 2,
            "unknown_color_codes": [],
            "parts_not_in_library": [],
        },
        "bill of materials against a library holding parts/3001.DAT",
    )


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="bom._colours_cached: keyed on LDConfig.ldr's mtime alone, so a "
    "rewrite that keeps the mtime (coarse-mtime filesystems, cp -p, unzip, "
    "rsync -t) is served stale for the life of the server; the part-header "
    "cache beside it keys on size as well",
)
def test_an_ldconfig_rewritten_under_the_same_mtime_is_read_again(tmp_path):
    library = _library(tmp_path / "ldraw", {"3001.dat": b"0 Brick  2 x  4\n"})
    config, part = library / "LDConfig.ldr", library / "parts" / "3001.dat"
    stamp = (1_700_000_000_000_000_000, 1_700_000_000_000_000_000)
    os.utime(config, ns=stamp)
    os.utime(part, ns=stamp)
    red = {
        "code": 4,
        "name": "Red",
        "rgb": "#B40000",
        "edge": "#333333",
        "alpha": None,
        "finish": None,
    }
    blue = {**red, "code": 1, "name": "Blue", "rgb": "#1E5AA8"}

    assert bom.load_colours(library) == {4: red}
    assert bom.search_parts("brick", library)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4"}
    ]

    # Both files are rewritten in place, longer, and keep their mtime.
    config.write_bytes(b"0 !COLOUR Blue CODE 1 VALUE #1E5AA8 EDGE #333333\n" + LDCONFIG)
    part.write_bytes(b"0 Brick  2 x  4 with Bottom Tubes\n")
    os.utime(config, ns=stamp)
    os.utime(part, ns=stamp)

    # Positive control: the header cache sees the new size and reads it again.
    assert bom.search_parts("brick", library)["parts"] == [
        {"part": "3001.dat", "description": "Brick  2 x  4 with Bottom Tubes"}
    ]
    _fixed(
        bom.load_colours(library),
        {1: blue, 4: red},
        "colours of an LDConfig.ldr rewritten under the same mtime",
    )


# --------------------------------------------------------------------------
# files that cross the process boundary: Blender's views, the temporary model
# --------------------------------------------------------------------------

VIEW = Path(__file__).parent / "data" / "good_render.png"

# Run as Blender by the real subprocess.run: writes each view where
# blender_script.py writes it (`<--out>_<i>.png`), whole or cut off half-way,
# prints the report blender_script.py prints, and exits 0.
STAND_IN = """\
import json, sys
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
data = Path(plan["source"]).read_bytes()
for i, view in enumerate(plan["views"]):
    Path(f"{out}_{i}.png").write_bytes(data if view == "whole" else data[: len(data) // 2])
sys.stdout.write(plan["stdout"])
"""


def _stand_in(monkeypatch, tmp_path, views):
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    report = json.dumps({"missing": [], "refused": []})
    plan = {
        "source": str(VIEW),
        "views": views,
        "stdout": f"{ldraw_render.REPORT_PREFIX}{report}\n",
    }
    program.with_suffix(".json").write_text(json.dumps(plan))
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True, exist_ok=True)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(program))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="render.render_ldraw_report: a view PNG Blender left truncated (exit 0, "
    "e.g. a full disk) escapes from _frame_spread as PIL's OSError 'image file is "
    "truncated', not the LDrawRenderError its callers are told to catch",
)
def test_a_truncated_view_from_blender_is_a_render_error(monkeypatch, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(_line(4, "3001.dat") + "\n", encoding="utf-8")
    with Image.open(VIEW) as im:
        size = im.size

    # Positive control: two whole views, read back and stitched side by side.
    _stand_in(monkeypatch, tmp_path, ["whole", "whole"])
    out = tmp_path / "whole.png"
    assert ldraw_render.render_ldraw_report(
        str(model), str(out), samples=1, resolution=32
    ) == ldraw_render.RenderResult(str(out), ())
    with Image.open(out) as stitched:
        assert stitched.size == (2 * size[0], size[1])

    _stand_in(monkeypatch, tmp_path, ["whole", "truncated"])
    out = tmp_path / "cut.png"
    try:
        ldraw_render.render_ldraw_report(str(model), str(out), samples=1, resolution=32)
        raised = None
    except Exception as exc:  # noqa: BLE001 - which type escapes is the finding
        raised = exc
    _fixed(
        (type(raised).__name__, isinstance(raised, ldraw_render.LDrawRenderError)),
        ("LDrawRenderError", True),
        f"what a truncated view raises ({raised!r})",
    )
    assert not out.exists()


# Run in a child Python: hands two models to the render_ldraw_text tool, with
# the render itself replaced by a stub that reads back the temporary model
# file the tool wrote, then refuses. Prints, as ASCII JSON, the interpreter's
# encoding and, per model, the bytes on disk and the refusal that came back.
LOCALE_PROBE = """\
import codecs, json, locale, sys
from pathlib import Path

from ldraw_mcp import bom, render, server

seen = []


def stub(ldr_path, output_png, **kwargs):
    seen.append(Path(ldr_path).read_bytes().hex())
    raise render.LDrawRenderError("stub: not rendered")


render.render_ldraw_report = stub
models = json.loads(Path(sys.argv[1]).read_text(encoding="ascii"))
result = {
    "encoding": codecs.lookup(locale.getencoding()).name,
    "utf8_mode": sys.flags.utf8_mode,
}
for key, text in models.items():
    before = len(seen)
    try:
        server.render_ldraw_text(text)
        error = None
    except Exception as exc:
        error = str(exc)
    result[key] = {
        "on_disk": seen[-1] if len(seen) > before else None,
        "error": error,
        "parts": bom.bill_of_materials(text=text)["total_parts"],
    }
print(json.dumps(result))
"""


def _probe(tmp_path, models, **env_overrides):
    script = tmp_path / "probe.py"
    script.write_text(LOCALE_PROBE, encoding="ascii")
    data = tmp_path / "models.json"
    data.write_text(json.dumps(models), encoding="ascii")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("LC_", "LANG", "PYTHONUTF8", "PYTHONIOENCODING"))
        and k not in ("PYTHONCOERCECLOCALE", "LDRAW_LIBRARY_PATH", "LDRAW_MCP_BLENDER")
    }
    env.update(env_overrides, HOME=str(tmp_path))
    proc = subprocess.run(
        [sys.executable, str(script), str(data)],
        capture_output=True,
        env=env,
        cwd=tmp_path,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return json.loads(proc.stdout.decode("ascii"))


@pytest.mark.xfail(
    strict=True,
    raises=StillBroken,
    reason="server.render_ldraw_text: writes the model with Path.write_text() and "
    "no encoding, i.e. in the locale's encoding (cp1252 on Windows, ASCII under a "
    "C locale without UTF-8 mode), so non-ASCII text is refused or saved as "
    "non-UTF-8 though LDraw files are UTF-8",
)
def test_the_inline_model_is_written_as_utf8_whatever_the_locale(tmp_path):
    ascii_model = "0 Car\n" + _line(4, "3001.dat") + "\n"
    accented = "0 Author: Jörg → 2026\n" + _line(4, "3001.dat") + "\n"
    models = {"ascii": ascii_model, "accented": accented}

    def written(text):
        return {
            "on_disk": text.encode("utf-8").hex(),
            "error": "stub: not rendered",
            "parts": 1,
        }

    # Positive control: in UTF-8 mode both models reach the renderer as UTF-8.
    utf8 = _probe(tmp_path, models, PYTHONUTF8="1")
    assert utf8 == {
        "encoding": "utf-8",
        "utf8_mode": 1,
        "ascii": written(ascii_model),
        "accented": written(accented),
    }

    # A C locale without UTF-8 mode: what Python 3.11-3.14 uses on Windows (in
    # its ANSI code page) and on Linux when the interpreter is started with
    # PYTHONUTF8=0 under a non-UTF-8 locale.
    legacy = _probe(
        tmp_path, models, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0"
    )
    assert legacy["utf8_mode"] == 0
    assert legacy["encoding"] != "utf-8"
    # Positive control under that locale: the ASCII model is written as is,
    # and the parts list counts the accented one.
    assert legacy["ascii"] == written(ascii_model)
    assert legacy["accented"]["parts"] == 1
    _fixed(
        legacy["accented"],
        written(accented),
        "the temporary model render_ldraw_text wrote for non-ASCII text",
    )
