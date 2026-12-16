"""Audit 2026-12-15, category timelocale: time, locale, encodings and path forms.

No source module reads a clock or builds a datetime, so the time side of this
category is the one place a timestamp decides an answer: the caches keyed on a
file's mtime. The locale side is every place text crosses a process or file
boundary without naming its encoding, and the path side is Windows forms of a
model's references.

Locale behaviour is decided when an interpreter starts, so those tests run a
child Python (this one, `sys.executable`) with the environment that selects
the locale, and drive the real code there:

  - ASCII_LOCALE: the C locale with Python's UTF-8 mode off. The locale
    encoding is ASCII; it is the one non-UTF-8 locale every POSIX host has
    without installing anything (the containers here have only C, C.utf8 and
    POSIX). It stands in for any non-UTF-8 locale: ISO-8859-1 on Linux, and
    the ANSI code page (cp1252, cp1250, cp932) that Windows uses for files and
    pipes.
  - UTF8_MODE: the same interpreter with UTF-8 mode on, the positive control.

The fake Blender used by the render test is an executable script that prints
what Blender prints after a render (`Saved: '<path>'`, and blender_script.py's
`RENDERED <path>`) and writes real PNG views; nothing starts Blender and
nothing touches the network or a Blender install.

A test that reproduces a defect is a strict xfail with `raises=AssertionError`:
its positive controls fail through `pytest.fail` (not an AssertionError), so a
broken control is reported as a failure, never absorbed into the expected one.
"""

import json
import ntpath
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import ldraw_mcp
from ldraw_mcp import bom

posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="selects a locale through LC_ALL, which Windows does not read",
)

ASCII_LOCALE = {"LC_ALL": "C", "PYTHONUTF8": "0", "PYTHONCOERCECLOCALE": "0"}
UTF8_MODE = {"PYTHONUTF8": "1"}

# A Polish place name: U+0141 is C5 81 in UTF-8, and 0x81 is a byte that
# cp1252 and cp1250 leave undefined, so it is the realistic worst case.
NON_ASCII = "\u0141\u00f3d\u017a"  # Łódź
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
PACKAGE_ROOT = str(Path(ldraw_mcp.__file__).resolve().parent.parent)


def _control(ok: bool, message: str) -> None:
    """A positive control. pytest.fail, not assert: a strict xfail pinned to
    AssertionError must not swallow a broken control."""
    if not ok:
        pytest.fail(f"positive control failed: {message}")


def _env(tmp_path: Path, overrides: dict[str, str]) -> dict[str, str]:
    """The current environment without any locale, Python or ldraw-mcp
    setting, a private HOME, then `overrides`."""
    dropped = ("LC_", "PYTHON", "LDRAW_")
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(dropped) and k not in ("LANG", "LANGUAGE", "TMPDIR")
    }
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env.update(HOME=str(home), PYTHONPATH=PACKAGE_ROOT, **overrides)
    return env


def _run_python(tmp_path, overrides, code, *args):
    """Run `code` in a child interpreter; its last stdout line is JSON."""
    proc = subprocess.run(  # nosec B603 - fixed argv: this interpreter and test-owned code
        [sys.executable, "-c", textwrap.dedent(code), *map(str, args)],
        env=_env(tmp_path, overrides),
        capture_output=True,
        timeout=120,
        check=False,
    )
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    if proc.returncode != 0 or not lines:
        pytest.fail(
            f"child exited {proc.returncode}:\n"
            + proc.stderr.decode("utf-8", "replace")[-2000:]
        )
    return json.loads(lines[-1])


def _library(root: Path) -> Path:
    """A library with LDConfig.ldr and a parts/ folder holding 3001.dat."""
    (root / "parts").mkdir(parents=True)
    (root / "LDConfig.ldr").write_bytes(
        b"0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333\n"
    )
    (root / "parts" / "3001.dat").write_bytes(b"0 Brick  2 x  4\n")
    return root


# --------------------------------------------------------------------------
# render.py: Blender's output is decoded with the locale's codec
# --------------------------------------------------------------------------

FAKE_BLENDER = """\
#!{python}
# Stands in for `blender -b -P blender_script.py -- ...`: writes the views,
# prints the report line, and prints each saved path the way Blender and
# blender_script.py do.
import json
import sys

from PIL import Image

argv = sys.argv[sys.argv.index("--") + 1 :]
out = argv[argv.index("--out") + 1]
views = next(a for a in argv if a.startswith("--azimuths=")).split("=", 1)[1]
print("LDRAW_MCP_REPORT " + json.dumps({{"missing": [], "refused": []}}), flush=True)
for i in range(len(views.split(","))):
    path = f"{{out}}_{{i}}.png"
    image = Image.new("RGB", (32, 32), (255, 255, 255))
    image.paste((0, 0, 0), (8, 8, 24, 24))
    image.save(path)
    print(f"Saved: '{{path}}'")
    print(f"RENDERED {{path}}")
"""

RENDER_CHILD = """
import json, sys
from ldraw_mcp import render
try:
    result = render.render_ldraw_report(
        sys.argv[1], sys.argv[2], azimuths=[-60.0, 120.0], samples=1, resolution=32
    )
    print(json.dumps({"png": result.png, "missing": list(result.missing_files)}))
except Exception as exc:
    print(json.dumps({"error": type(exc).__name__, "message": str(exc)}))
"""


@posix_only
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.py decodes Blender's stdout with the locale codec (text=True, "
    "strict): a non-ASCII temp path in it fails a finished render with UnicodeDecodeError",
)
def test_a_render_whose_output_names_a_non_ascii_path_succeeds_in_any_locale(
    tmp_path,
):
    from PIL import Image

    blender = tmp_path / "blender"
    blender.write_text(FAKE_BLENDER.format(python=sys.executable), encoding="utf-8")
    blender.chmod(0o755)
    library = _library(tmp_path / "ldraw")
    model = tmp_path / "model.ldr"
    model.write_text(BRICK, encoding="utf-8")
    plain_tmp = tmp_path / "tmp"
    # A Windows user named Łukasz has C:\Users\Łukasz\AppData\Local\Temp.
    accented_tmp = tmp_path / NON_ASCII
    plain_tmp.mkdir()
    accented_tmp.mkdir()
    out = tmp_path / "out.png"

    def render(locale, tmpdir):
        overrides = {
            **locale,
            "LDRAW_MCP_BLENDER": str(blender),
            "LDRAW_LIBRARY_PATH": str(library),
            "TMPDIR": str(tmpdir),
        }
        out.unlink(missing_ok=True)
        return _run_python(tmp_path, overrides, RENDER_CHILD, model, out)

    finished = {"png": str(out), "missing": []}
    # Controls: the fake renders in UTF-8 mode with the accented temp folder,
    # and in the ASCII locale with a plain one, and the views are stitched.
    for locale, tmpdir in ((UTF8_MODE, accented_tmp), (ASCII_LOCALE, plain_tmp)):
        got = render(locale, tmpdir)
        _control(got == finished, f"{locale} {tmpdir.name}: {got}")
        with Image.open(out) as stitched:
            _control(stitched.size == (64, 32), f"stitched {stitched.size}")

    # The defect: the same render, only the locale changed, fails after
    # Blender has written both views.
    assert render(ASCII_LOCALE, accented_tmp) == finished


# --------------------------------------------------------------------------
# server.py: render_ldraw_text writes the model in the locale's encoding
# --------------------------------------------------------------------------

TEXT_CHILD = """
import json, sys
from pathlib import Path
from ldraw_mcp import render, server

model = json.loads(sys.argv[1])
written = []

def renderer(ldr_path, out, **kwargs):
    written.append(Path(ldr_path).read_bytes().hex())
    Path(out).write_bytes(b"\\x89PNG\\r\\n\\x1a\\nstub")
    return render.RenderResult(out, ())

render.render_ldraw_report = renderer
result = {}
try:
    content = server.render_ldraw_text(model, "0", 64, 1)
    result["render"] = {"blocks": len(content), "written": written[0]}
except Exception as exc:
    result["render"] = {"error": type(exc).__name__, "message": str(exc)}
rows = server.bill_of_materials(ldr=model)["rows"]
result["bom"] = [(r["part"], r["color_code"], r["quantity"]) for r in rows]
print(json.dumps(result))
"""


@posix_only
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="server.render_ldraw_text writes the model with Path.write_text() and "
    "no encoding: a non-ASCII comment is refused, or written as non-UTF-8, in a non-UTF-8 locale",
)
def test_inline_model_text_reaches_the_renderer_as_utf8_in_any_locale(tmp_path):
    library = _library(tmp_path / "ldraw")
    accented = f"0 Author: {NON_ASCII} Jos\u00e9\n{BRICK}"
    plain = f"0 Author: Lodz Jose\n{BRICK}"

    def call(locale, model):
        overrides = {**locale, "LDRAW_LIBRARY_PATH": str(library)}
        return _run_python(tmp_path, overrides, TEXT_CHILD, json.dumps(model))

    def rendered(model):
        return {"blocks": 1, "written": model.encode("utf-8").hex()}

    # Controls: UTF-8 mode writes the accented model as UTF-8; the ASCII
    # locale writes a plain one; and the parts list, which takes the same
    # text, counts the accented one in the ASCII locale.
    good = call(UTF8_MODE, accented)
    _control(good["render"] == rendered(accented), f"UTF-8 mode: {good}")
    plain_run = call(ASCII_LOCALE, plain)
    _control(plain_run["render"] == rendered(plain), f"ASCII plain: {plain_run}")
    bad = call(ASCII_LOCALE, accented)
    _control(bad["bom"] == [["3001.dat", 4, 1]], f"parts list: {bad['bom']}")

    # The defect: the caller sees "'ascii' codec can't encode character ..."
    # for a model the parts list accepts.
    assert bad["render"] == rendered(accented)


# --------------------------------------------------------------------------
# bom.py: model files are UTF-8 whatever the locale; sibling names are not
# --------------------------------------------------------------------------

BOM_CHILD = """
import json, sys
from pathlib import Path
from ldraw_mcp import bom

def rows(path):
    try:
        found = bom.bill_of_materials(path=Path(path), library=Path(sys.argv[1]))
    except bom.LDrawModelError as exc:
        return {"error": type(exc).__name__, "message": str(exc)}
    return [
        (r["part"], r["description"], r["color_code"], r["color_name"], r["quantity"])
        for r in found["rows"]
    ]

result = {"rows": {p: rows(p) for p in sys.argv[2:]}}
result["search"] = bom.search_parts("brick", Path(sys.argv[1]))["parts"]
print(json.dumps(result))
"""


@posix_only
def test_model_and_part_files_are_read_as_utf8_whatever_the_locale(tmp_path):
    library = _library(tmp_path / "ldraw")
    # A UTF-8 header with an em dash, and an old Latin-1 header (ü is FC).
    (library / "parts" / "3001.dat").write_bytes(
        "0 Brick  2 x  4 \u2014 \u00d1and\u00fa\n".encode()
    )
    (library / "parts" / "3002.dat").write_bytes(b"0 Brick  2 x  3 J\xfcrgen\n")
    utf8 = tmp_path / "utf8.ldr"
    utf8.write_bytes(b"\xef\xbb\xbf" + f"0 Author: {NON_ASCII}\n{BRICK}".encode())
    latin1 = tmp_path / "latin1.ldr"
    latin1_bytes = f"0 Author: Jos\u00e9\n{BRICK}".encode("latin-1")
    latin1.write_bytes(latin1_bytes)

    expected_rows = {
        # positive: a byte order mark and a non-ASCII comment
        str(utf8): [["3001.dat", "Brick  2 x  4 \u2014 \u00d1and\u00fa", 4, "Red", 1]],
        # negative: a Latin-1 model is refused by name, not read as mojibake
        str(latin1): {
            "error": "LDrawModelError",
            "message": f"{latin1} is not UTF-8 text: 'utf-8' codec can't decode "
            f"byte 0xe9 in position {latin1_bytes.index(0xE9)}: "
            "invalid continuation byte",
        },
    }
    expected_search = [
        {"part": "3001.dat", "description": "Brick  2 x  4 \u2014 \u00d1and\u00fa"},
        {"part": "3002.dat", "description": "Brick  2 x  3 J\ufffdrgen"},
    ]
    for locale in (ASCII_LOCALE, UTF8_MODE):
        got = _run_python(tmp_path, locale, BOM_CHILD, library, utf8, latin1)
        assert got == {"rows": expected_rows, "search": expected_search}, locale


SIBLING_CHILD = """
import json, sys
from pathlib import Path
from ldraw_mcp import bom

rows = bom.bill_of_materials(path=Path(sys.argv[1]))["rows"]
print(json.dumps([(r["part"], r["color_code"], r["quantity"]) for r in rows]))
"""


@posix_only
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom._Model._listing matches locale-decoded file names against UTF-8 "
    "reference text: in a non-UTF-8 locale a non-ASCII sub-model file is counted as a part",
)
def test_a_sub_model_file_with_a_non_ascii_name_is_expanded_in_any_locale(tmp_path):
    def model(folder, sub_name):
        folder.mkdir()
        (folder / sub_name).write_text(
            "1 16 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n", encoding="utf-8"
        )
        main = folder / "main.ldr"
        main.write_text(f"1 4 0 0 0 1 0 0 0 1 0 0 0 1 {sub_name}\n", encoding="utf-8")
        return main

    accented = model(tmp_path / "accented", f"{NON_ASCII}.ldr")
    plain = model(tmp_path / "plain", "Lodz.ldr")
    expanded = [["3001.dat", 4, 1]]  # colour 16 takes the referencing line's 4

    good = _run_python(tmp_path, UTF8_MODE, SIBLING_CHILD, accented)
    _control(good == expanded, f"UTF-8 mode: {good}")
    plain_run = _run_python(tmp_path, ASCII_LOCALE, SIBLING_CHILD, plain)
    _control(plain_run == expanded, f"ASCII locale, ASCII name: {plain_run}")

    # The defect: [["łódź.ldr", 4, 1]], the sub-model listed as one part.
    assert _run_python(tmp_path, ASCII_LOCALE, SIBLING_CHILD, accented) == expanded


# --------------------------------------------------------------------------
# setup_cli.py: its messages are not encodable in every console code page
# --------------------------------------------------------------------------


@posix_only
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli._log prints U+2014 (em dash); on a cp932 or ASCII stdout "
    "ldraw-mcp-setup dies with UnicodeEncodeError before the addon step",
)
def test_setup_reports_an_installed_library_on_a_non_utf8_stdout(tmp_path):
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True)

    def setup(overrides, *flags):
        proc = subprocess.run(  # nosec B603 - fixed argv: this interpreter and the package's own CLI
            [sys.executable, "-m", "ldraw_mcp.setup_cli", *flags],
            env=_env(tmp_path, overrides),
            capture_output=True,
            timeout=120,
            check=False,
        )
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr

    complete = (
        "\nSetup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
        'Or:  python -c "from ldraw_mcp.render import is_available; '
        'print(is_available())"\n'
    )
    present = ["--skip-addon", "--ldraw-dir", str(library)]
    # Control: on a UTF-8 stdout the run succeeds and says the library is there.
    # The separator before "skipping" is left open: a fix may change the dash.
    status, out, err = setup(UTF8_MODE, *present)
    first, rest = out.split("\n", 1) if "\n" in out else (out, "")
    _control(
        (status, err, rest) == (0, b"", complete)
        and first.startswith(f"[ldraw] library already present at {library} ")
        and first.endswith(" skipping"),
        f"UTF-8: {status} {out!r} {err[-300:]!r}",
    )
    # Control: on a cp932 stdout (Japanese Windows, output redirected) a run
    # that prints only ASCII succeeds too.
    cp932 = {**UTF8_MODE, "PYTHONIOENCODING": "cp932"}
    status, out, err = setup(cp932, "--skip-library", "--skip-addon")
    _control(
        (status, out, err) == (0, complete, b""), f"cp932: {status} {err[-300:]!r}"
    )

    # The defect: the same successful run as the first control, on a cp932
    # or ASCII stdout, ends in a traceback and exit 1.
    for overrides in (cp932, ASCII_LOCALE):
        status, _, err = setup(overrides, *present)
        last = err.decode("utf-8", "replace").splitlines()[-1:]
        assert (status, last) == (0, []), overrides


# --------------------------------------------------------------------------
# bom.py: caches keyed on a file's modification time
# --------------------------------------------------------------------------


@pytest.fixture
def _cold_caches(monkeypatch):
    bom._colours_cached.cache_clear()
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    yield
    bom._colours_cached.cache_clear()


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom.load_colours caches on mtime_ns alone: an LDConfig.ldr rewritten "
    "within one mtime tick (FAT 2 s, HFS+/ext3 1 s) keeps serving the old colours",
)
def test_a_rewrite_that_keeps_the_mtime_is_seen_by_both_library_caches(
    tmp_path, _cold_caches
):
    library = _library(tmp_path / "ldraw")
    config = library / "LDConfig.ldr"
    part = library / "parts" / "3001.dat"
    stamp = 1_700_000_000_000_000_000
    for path in (config, part):
        os.utime(path, ns=(stamp, stamp))
    _control(list(bom.load_colours(library)) == [4], "first LDConfig read")
    _control(
        bom.search_parts("brick", library)["parts"]
        == [{"part": "3001.dat", "description": "Brick  2 x  4"}],
        "first part index",
    )

    # Both files rewritten in place, longer, and given back the same mtime: a
    # filesystem whose clock ticks every second or two records exactly this.
    config.write_bytes(
        b"0 !COLOUR Blue CODE 1 VALUE #1E5AA8 EDGE #333333\n"
        b"0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333\n"
    )
    part.write_bytes(b"0 Brick  2 x  4 with Bottom Tube\n")
    for path in (config, part):
        os.utime(path, ns=(stamp, stamp))

    # Control: the part-header cache, keyed on (mtime, size), sees the change.
    _control(
        bom.search_parts("brick", library)["parts"]
        == [{"part": "3001.dat", "description": "Brick  2 x  4 with Bottom Tube"}],
        "part index after a same-mtime rewrite",
    )
    # The defect: the colour cache, keyed on mtime alone, answers [4].
    assert sorted(bom.load_colours(library)) == [1, 4]


# --------------------------------------------------------------------------
# bom.py: the reference rule, against Windows path joining
# --------------------------------------------------------------------------


def test_the_reference_rule_matches_what_windows_joining_would_reach():
    """ntpath is what os.path is on Windows, so this is the importer's own
    join there, run on any host. Every accepted name stays in the model's
    folder; every refused one is a real way out of it."""
    folder = "C:\\Users\\builder\\models"

    def reaches(name):
        return ntpath.normpath(ntpath.join(folder, name))

    def inside(path):
        return path.lower().startswith(folder.lower() + "\\")

    accepted = {
        "s\\3001s01.dat": "s/3001s01.dat",
        "48\\4-4cyli.dat": "48/4-4cyli.dat",
        "Sub\\Wheel.LDR": "sub/wheel.ldr",
        "a b\\c d.ldr": "a b/c d.ldr",
    }
    for name, normal in accepted.items():
        assert bom.check_reference(name) == normal
        assert inside(reaches(name)), (name, reaches(name))

    escapes = [
        "D:x.ldr",  # drive-relative: the current folder of drive D:
        "C:\\Windows\\win.ini",
        "\\\\?\\C:\\secret.ldr",  # extended-length path
        "\\\\server\\share\\x.ldr",  # UNC
        "\\x.ldr",  # root of the current drive
        "/x.ldr",
        "sub\\..\\..\\x.ldr",
        "s/..\\..\\x.dat",  # mixed separators
    ]
    for name in escapes:
        assert not inside(reaches(name)), (name, reaches(name))
        with pytest.raises(bom.LDrawModelError) as caught:
            bom.check_reference(name)
        assert str(caught.value) == (
            f"reference {bom.normalise_name(name)!r} leaves the model's "
            "directory; refusing to follow it"
        )
