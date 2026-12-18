"""Fuzz audit (2026-12-15): every parser and decoder of external input.

The inputs come from outside the process: model text and model bytes, a
library's LDConfig.ldr and part headers, the report line and the rest of what
Blender prints, a downloaded archive, the release API's body, and the
arguments an MCP client sends. Each property says what the reader may do with
ANY such input. It can return a value that is the same however the input is
spelled, and the same on every call. Or it can raise the refusal it documents.
Anything else is a bug. Where the property needs an answer, the answer comes
from a reference written here, independently of the code under test.

Bugs this fuzz reproduces stay below as strict xfails. Each one first runs a
positive control on the valid path. Then it asserts the behaviour the
contract promises, so the xfail flips to a failure on the day the bug is
fixed. Each mark names the exception the bug raises (`raises=`), and each
control runs through `xfail_controls`, so a broken control or an unrelated
error fails the run instead of passing for the bug.

Nothing here reaches the network or a real Blender. `urlopen` is replaced by a
double. Blender is a real executable stand-in that writes views and prints
what a test gives it. Every file is written under a fresh temporary folder.
Every hypothesis test is derandomized and bounded, so each run sees the same
examples.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import struct
import sys
import tempfile
import threading
import zipfile
import zlib
from collections import Counter
from pathlib import Path
from unittest import mock

import pytest
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from mcp.client import Client
from xfail_controls import control, require

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
VIEW = Path(__file__).resolve().parent / "data" / "good_render.png"
MATRIX = "0 0 0 1 0 0 0 1 0 0 0 1"


def fuzz(examples: int):
    """Same examples on every run; no deadline, since a slow host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )


def _rows(result: dict) -> list[tuple[str, int, int]]:
    return [(r["part"], r["color_code"], r["quantity"]) for r in result["rows"]]


def _line(colour, name: str) -> str:
    return f"1 {colour} {MATRIX} {name}"


# =========================================================== model structure
#
# A model is a DAG of sub-models. The same DAG can be written three ways:
# one MPD with a `0 FILE` section per sub-model, a main file beside one file
# per sub-model, or the MPD with CRLF line ends. All three are the same model,
# so the parts list must be the same. The expected list comes from
# `_expand`, a plain recursive expansion with the LDraw colour rules. It
# shares no code with `bom._Model`.

_PARTS = ["3001.dat", "3002.dat", "3001.DAT", "s\\3001s01.dat", "48/4-4cyli.dat"]
_COLOURS = [16, 24, 4, 14, "0x2FF8800"]


@st.composite
def _dags(draw):
    """{sub-model name: [(colour token, reference)]}, first entry is the main
    model; a sub-model only references sub-models after it, so it has no cycle."""
    count = draw(st.integers(1, 5))
    names = [f"sub{i}.ldr" for i in range(count)]
    dag = {}
    for i, name in enumerate(names):
        refs = []
        for _ in range(draw(st.integers(0, 4))):
            colour = draw(st.sampled_from(_COLOURS))
            later = names[i + 1 :]
            if later and draw(st.booleans()):
                target = draw(st.sampled_from(later))
                # LDraw names compare case-insensitively
                target = target.upper() if draw(st.booleans()) else target
            else:
                target = draw(st.sampled_from(_PARTS))
            refs.append((colour, target))
        dag[name] = refs
    return dag


def _code(token) -> int:
    return int(token, 16) if isinstance(token, str) else token


def _expand(dag: dict, name: str, colour: int) -> Counter:
    """{(part, colour): quantity} for sub-model `name` placed in `colour`."""
    total: Counter = Counter()
    for token, ref in dag[name]:
        code = _code(token)
        own = colour if code == 16 else code
        key = ref.lower()
        if key in dag:
            total += _expand(dag, key, own)
        else:
            total[(key.replace("\\", "/"), own)] += 1
    return total


def _expected_rows(dag: dict) -> list[tuple[str, int, int]]:
    main = next(iter(dag))
    # The main model has no parent, so its colour 16 stays 16.
    return sorted((p, c, q) for (p, c), q in _expand(dag, main, 16).items())


def _mpd(dag: dict) -> str:
    return "".join(
        f"0 FILE {name}\n" + "".join(_line(c, r) + "\n" for c, r in refs)
        for name, refs in dag.items()
    )


@fuzz(150)
@given(_dags())
@example(
    {"sub0.ldr": [(4, "SUB1.LDR"), (14, "sub1.ldr")], "sub1.ldr": [(16, "3001.dat")]}
)
def test_a_model_counts_the_same_as_one_mpd_as_sibling_files_and_with_crlf(dag):
    expected = _expected_rows(dag)
    inline = bom.bill_of_materials(text=_mpd(dag))
    assert _rows(inline) == expected
    assert inline["total_parts"] == sum(q for _, _, q in expected)
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        for name, refs in dag.items():
            (folder / name).write_text("".join(_line(c, r) + "\n" for c, r in refs))
        (folder / "crlf.mpd").write_bytes(_mpd(dag).replace("\n", "\r\n").encode())
        main = next(iter(dag))
        assert _rows(bom.bill_of_materials(path=folder / main)) == expected
        assert _rows(bom.bill_of_materials(path=folder / "crlf.mpd")) == expected


# ================================================================ model bytes
#
# The same model read by path and passed inline must count the same. The file
# is read as UTF-8 with an optional byte order mark (`utf-8-sig`). Any byte
# string that does not decode is refused with the path and the decoder's own
# words. Undecodable bytes are not a crash.

_TOKENS = st.sampled_from(
    [
        "0",
        "1",
        "16",
        "4",
        "0x2FF8800",
        "FILE",
        "NOFILE",
        "!DATA",
        "3001.dat",
        "a b.dat",
        "sub.ldr",
        "..",
        "s\\x.dat",
        MATRIX,
        "\t",
        "\u00e9",
    ]
)
_LDRAW_TEXT = st.lists(st.lists(_TOKENS, max_size=17).map(" ".join), max_size=8).map(
    "\n".join
)
_MODEL_BYTES = st.one_of(
    _LDRAW_TEXT.map(lambda t: t.encode()),
    _LDRAW_TEXT.map(lambda t: b"\xef\xbb\xbf" + t.encode()),
    _LDRAW_TEXT.map(lambda t: t.replace("\n", "\r\n").encode()),
    st.binary(max_size=80),
)
# The model's own file name and the inline origin both name the main model, so
# a reference to either one counts differently (a cycle in one form, a part in
# the other). Neither is a name the strategy generates.
MODEL_NAME = "model-under-test.ldr"


def _outcome(call):
    try:
        return ("rows", _rows(result := call()), result["total_parts"])
    except bom.LDrawModelError as exc:
        return ("refused", str(exc).split(": ", 1)[-1])


@fuzz(200)
@given(_MODEL_BYTES)
@example(_line(4, "3001.dat").encode())
@example(b"0 FILE a.ldr\n" + _line(4, "3001.dat").encode() + b"\n\xff")
def test_model_bytes_on_disk_count_like_the_same_text_inline_or_are_refused(data):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / MODEL_NAME
        path.write_bytes(data)
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            with pytest.raises(bom.LDrawModelError) as refused:
                bom.bill_of_materials(path=path)
            assert str(refused.value) == f"{path} is not UTF-8 text: {exc}"
            return
        on_disk = _outcome(lambda: bom.bill_of_materials(path=path))
        again = _outcome(lambda: bom.bill_of_materials(path=path))
    inline = _outcome(lambda: bom.bill_of_materials(text=text))
    assert on_disk == again
    if on_disk[0] == "refused":
        # A refusal names the origin first; past it the reason is the same.
        assert inline[0] == "refused"
    else:
        assert on_disk == inline
        rows, total = on_disk[1], on_disk[2]
        assert total == sum(q for _, _, q in rows) and all(q > 0 for _, _, q in rows)
        assert rows == sorted(rows)
    if data == _line(4, "3001.dat").encode():
        assert on_disk == ("rows", [("3001.dat", 4, 1)], 1)


# A model read as a text file (universal newlines, as `readlines()` reads it)
# breaks lines at CR, LF and CR LF only. Python's str.splitlines() ALSO breaks
# at these, so a part line written after one of them inside a comment is
# counted by the parts list, while a text-mode reader sees one comment line.
_NOT_LDRAW_LINE_BREAKS = [
    "\v",
    "\f",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
]


def _counted_as_a_text_file_reads_it(text: str) -> list[tuple[str, int, int]]:
    """The reference: lines as a text-mode reader returns them (universal
    newlines: CR, LF, CR LF only), type-1 lines counted."""
    rows = Counter()
    for line in io.StringIO(text, newline=None).readlines():
        tokens = line.split()
        if tokens[:1] == ["1"] and len(tokens) >= 15:
            rows[(tokens[14], int(tokens[1]))] += 1
    return sorted((p, c, q) for (p, c), q in rows.items())


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom._split_sections splits with str.splitlines(), which also breaks at "
    "VT/FF/FS/GS/RS/NEL/U+2028/U+2029, so a part hidden in a comment is counted",
)
def test_a_line_break_that_ldraw_does_not_have_hides_nothing_in_a_comment():
    def model(sep):
        return f"0 a note{sep}{_line(4, '3002.dat')}\n{_line(4, '3001.dat')}\n"

    # Positive control: after a real line break the part IS a part.
    both = [("3001.dat", 4, 1), ("3002.dat", 4, 1)]
    with control("both parts are counted after a real line break"):
        require(
            _rows(bom.bill_of_materials(text=model("\n"))) == both,
            "bill_of_materials counts both parts",
        )
        require(
            _counted_as_a_text_file_reads_it(model("\n")) == both,
            "the reference counts both parts",
        )
    disagree = [
        sep
        for sep in _NOT_LDRAW_LINE_BREAKS
        if _rows(bom.bill_of_materials(text=model(sep)))
        != _counted_as_a_text_file_reads_it(model(sep))
    ]
    assert disagree == []


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bill_of_materials(text=...) keeps a leading U+FEFF, so the first line "
    "reads as '\\ufeff1' and its part is dropped; the same bytes by path count it",
)
def test_inline_text_with_a_byte_order_mark_counts_like_the_file_it_came_from(tmp_path):
    data = (
        "\ufeff" + _line(4, "3001.dat") + "\n" + _line(4, "3002.dat") + "\n"
    ).encode()
    path = tmp_path / "m.ldr"
    path.write_bytes(data)
    # Positive control: the file is read as utf-8-sig and counts both parts.
    with control("the file with a BOM counts both parts by path"):
        by_path = bom.bill_of_materials(path=path)
        require(
            _rows(by_path) == [("3001.dat", 4, 1), ("3002.dat", 4, 1)],
            "both parts are counted",
        )
    # The text a client gets from reading that file as plain UTF-8.
    inline = bom.bill_of_materials(text=data.decode("utf-8"))
    assert _rows(inline) == _rows(by_path)


# ================================================================ LDConfig.ldr


_COLOUR_ENTRIES = st.dictionaries(
    st.integers(0, 0x1FFFFFF),
    st.tuples(
        st.from_regex(r"[A-Za-z][A-Za-z0-9_]{0,12}", fullmatch=True),
        st.from_regex(r"#[0-9A-Fa-f]{6}", fullmatch=True),
        st.none() | st.from_regex(r"#[0-9A-Fa-f]{6}", fullmatch=True),
        st.none() | st.integers(0, 255),
    ),
    max_size=6,
)


@fuzz(120)
@given(_COLOUR_ENTRIES, st.randoms(use_true_random=False), st.booleans())
def test_ldconfig_fields_in_any_order_with_a_material_clause_read_the_main_ones(
    entries, rnd, bom_mark
):
    """A `!COLOUR` line's keywords can come in any order. A MATERIAL clause
    after them carries a VALUE of its own. The main one is the first."""
    lines = []
    for code, (name, value, edge, alpha) in entries.items():
        fields = [("CODE", str(code)), ("VALUE", value)]
        if edge is not None:
            fields.append(("EDGE", edge))
        if alpha is not None:
            fields.append(("ALPHA", str(alpha)))
        rnd.shuffle(fields)
        spaced = rnd.choice([" ", "  ", "\t"]).join(f"{k} {v}" for k, v in fields)
        lines.append(
            f"0 !COLOUR {name} {spaced} MATERIAL GLITTER VALUE #000000 FRACTION 0.1 SIZE 1"
        )
    text = ("\ufeff" if bom_mark else "") + "0 LDraw colours\n" + "\n".join(lines)
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / "LDConfig.ldr").write_text(text, encoding="utf-8")
        bom._colours_cached.cache_clear()
        colours = bom.load_colours(Path(td))
    assert colours == {
        code: {
            "code": code,
            "name": name,
            "rgb": value.upper(),
            "edge": edge.upper() if edge else None,
            "alpha": alpha,
            "finish": "MATERIAL",
        }
        for code, (name, value, edge, alpha) in entries.items()
    }


# A colour's own fields come before its MATERIAL clause. The clause has
# parameters of its own, which describe the glitter or speckle, not the
# colour: `MATERIAL GLITTER VALUE v [ALPHA a] ... FRACTION f ...`.
OWN = "0 !COLOUR Glitter_Red CODE 500 VALUE #C91A09 EDGE #333333 ALPHA 255"
GLITTER = "MATERIAL GLITTER VALUE #FFFFFF ALPHA 128 FRACTION 0.1 VFRACTION 0.2 SIZE 1"


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="bom.parse_ldconfig looks for VALUE/ALPHA anywhere on the line, so a "
    "MATERIAL clause's own VALUE/ALPHA stands in for a colour's missing one",
)
def test_a_material_clause_does_not_lend_its_value_or_alpha_to_the_colour():
    opaque = OWN.replace(" ALPHA 255", "")
    no_value = opaque.replace(" VALUE #C91A09", "")
    with control("a colour's own ALPHA is read; no VALUE is refused"):
        # Positive control: with its own ALPHA first, the colour's own is read.
        require(
            bom.parse_ldconfig(f"{OWN} {GLITTER}")[500]["alpha"] == 255,
            "a colour's own ALPHA wins over its MATERIAL clause's",
        )
        # No VALUE of its own is refused without the clause.
        with pytest.raises(bom.LDrawLibraryError, match="without CODE and VALUE"):
            bom.parse_ldconfig(no_value)
    # An opaque colour (no ALPHA of its own) with translucent glitter.
    assert bom.parse_ldconfig(f"{opaque} {GLITTER}")[500]["alpha"] is None
    # No VALUE of its own is refused with the clause too, not lent its VALUE.
    try:
        lent = bom.parse_ldconfig(f"{no_value} {GLITTER}")
    except bom.LDrawLibraryError as exc:
        require("without CODE and VALUE" in str(exc), f"the refusal says why: {exc}")
    else:
        raise AssertionError(f"the MATERIAL clause lent its VALUE: {lent}")


@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="bom._colours_cached reads LDConfig.ldr with no decode handling, so a "
    "non-UTF-8 byte escapes load_colours as a bare UnicodeDecodeError naming no file",
)
def test_a_non_utf8_ldconfig_is_refused_as_a_library_error_naming_the_file(tmp_path):
    line = "0 !COLOUR Caf\u00e9_Red CODE 4 VALUE #C91A09 EDGE #333333\n"
    (tmp_path / "LDConfig.ldr").write_text(line, encoding="utf-8")
    bom._colours_cached.cache_clear()
    # Positive control: the same colour in UTF-8 is read.
    with control("the colour in UTF-8 is read"):
        require(
            bom.load_colours(tmp_path)[4]["name"] == "Caf\u00e9_Red",
            "the UTF-8 name is read whole",
        )
    (tmp_path / "LDConfig.ldr").write_bytes(line.encode("latin-1"))
    os.utime(tmp_path / "LDConfig.ldr", ns=(1, 1))  # a new cache key
    with pytest.raises(bom.LDrawLibraryError, match="LDConfig.ldr"):
        bom.load_colours(tmp_path)


# ================================================================ part headers


def _first_line_description(data: bytes) -> str:
    """The reference: the first line (ended by CR, LF or CR LF), BOM dropped,
    undecodable bytes replaced, without its leading `0`."""
    text = data.decode("utf-8-sig", errors="replace")
    end = min(
        (i for i in (text.find("\r"), text.find("\n")) if i >= 0), default=len(text)
    )
    first = text[:end].strip()
    return first[1:].strip() if first.startswith("0") else first


@fuzz(150)
@given(
    st.one_of(
        st.binary(max_size=60),
        st.text(max_size=40).map(lambda t: ("0 " + t).encode("utf-8", "surrogatepass")),
    )
)
@example(b"0 Brick  2 x  4\r\n0 Name: 3001.dat\n")
@example(b"\xef\xbb\xbf0 Caf\xe9 \xff Plate\n")
def test_a_part_header_of_any_bytes_is_described_the_same_way_every_time(data):
    with tempfile.TemporaryDirectory() as td:
        library = Path(td)
        (library / "parts").mkdir()
        (library / "parts" / "9999.dat").write_bytes(data)
        want = _first_line_description(data)
        assert bom.part_description(library, "9999.dat") == want
        for _ in range(2):  # the second search reads the header cache
            found = bom.search_parts("9999.dat", library)
            assert found["parts"] == [{"part": "9999.dat", "description": want}]
    if data == b"0 Brick  2 x  4\r\n0 Name: 3001.dat\n":
        assert want == "Brick  2 x  4"


# ======================================================= Blender's report line


_NAMES = st.lists(st.text(max_size=12), max_size=4)
# Noise Blender prints around the report: any text, one line per item, never a
# line that starts with the prefix.
_NOISE = st.lists(
    st.text(
        alphabet=st.characters(codec="utf-8", exclude_characters="\n\r"), max_size=30
    ).filter(
        lambda s: (
            not any(ln.startswith(ldraw_render.REPORT_PREFIX) for ln in s.splitlines())
        )
    ),
    max_size=4,
)


def _report_line(missing, refused) -> str:
    # exactly what blender_script.py prints
    return ldraw_render.REPORT_PREFIX + json.dumps(
        {"missing": missing, "refused": refused}
    )


@fuzz(200)
@given(_NAMES, _NAMES, _NOISE, _NOISE)
@example(["3001.dat", "caf\u00e9\u2028.dat"], [], ["Read prefs"], ["Blender quit"])
def test_a_report_round_trips_through_any_output_around_it(
    missing, refused, before, after
):
    out = "\n".join([*before, _report_line(missing, refused), *after])
    assert ldraw_render._read_report(out) == {"missing": missing, "refused": refused}
    assert ldraw_render._read_report("\n".join([*before, *after])) is None


@fuzz(200)
@given(st.text(max_size=60))
@example('{"missing": [], "refused": []}')
@example('{"missing": "ab", "refused": []}')
@example('{"missing": []}')
def test_any_text_after_the_prefix_is_a_report_or_a_render_error(rest):
    line = ldraw_render.REPORT_PREFIX + rest
    try:
        report = ldraw_render._read_report(line)
    except ldraw_render.LDrawRenderError as exc:
        assert "blender_script.py and render.py are out of step" in str(exc) or (
            "reported" in str(exc) and "times; expected once" in str(exc)
        )
        assert rest != '{"missing": [], "refused": []}'
        return
    if len(line.splitlines()) == 1:
        assert report is not None
        assert sorted(report) == ["missing", "refused"]
    if rest == '{"missing": [], "refused": []}':
        assert report == {"missing": [], "refused": []}


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render._read_report catches only ValueError around json.loads, so a "
    "deeply nested report line escapes as RecursionError, not LDrawRenderError",
)
def test_a_deeply_nested_report_line_is_refused_as_a_render_error():
    # Positive control: a shallow wrong shape is refused by name.
    with (
        control("a shallow wrong shape is refused by name"),
        pytest.raises(ldraw_render.LDrawRenderError, match="out of step"),
    ):
        ldraw_render._read_report(ldraw_render.REPORT_PREFIX + "[[[]]]")
    deep = ldraw_render.REPORT_PREFIX + "[" * 100_000 + "]" * 100_000
    raised = _on_a_thread_with_a_small_stack(lambda: ldraw_render._read_report(deep))
    assert isinstance(raised, ldraw_render.LDrawRenderError), repr(raised)
    require("out of step" in str(raised), f"the refusal says why: {raised}")


def _on_a_thread_with_a_small_stack(call) -> BaseException | None:
    """What `call` raises on a thread with a 2 MiB stack.

    Python 3.11-3.13 refuse deep JSON at the recursion limit, whatever the
    stack. 3.14 refuses it only when the C stack runs out, so on a host with a
    large stack 100k levels parse, and the bug's outcome depended on the host
    (it passed on CI's 3.14 and failed here). A fixed stack makes the nesting
    deeper than the stack on every host and version."""
    raised: list[BaseException | None] = [None]

    def run():
        try:
            call()
        except BaseException as exc:  # noqa: BLE001 - handed back to the test
            raised[0] = exc

    old = threading.stack_size(2 * 1024 * 1024)
    try:
        worker = threading.Thread(target=run)
        worker.start()
    finally:
        threading.stack_size(old)
    worker.join()
    return raised[0]


# ===================================== what a real Blender process prints back
#
# render_ldraw_report decodes the output of a real child process. A stand-in
# executable plays Blender: it writes each view and then the bytes the test
# gives it.

STAND_IN = """
import json, shutil, sys
plan = json.loads(open(__file__ + ".json").read())
args = sys.argv
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
sys.stdout.buffer.write(bytes.fromhex(plan["stdout"]))
"""


def _stand_in(folder: Path) -> Path:
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    return program


def _render_with(program: Path, model: Path, stdout: bytes):
    Path(str(program) + ".json").write_text(
        json.dumps({"view": str(VIEW), "stdout": stdout.hex()})
    )
    with (
        mock.patch.dict(os.environ, {"LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY)}),
        mock.patch.object(ldraw_render, "_disabled", lambda: False),
        mock.patch.object(ldraw_render, "find_blender", lambda: str(program)),
    ):
        return ldraw_render.render_ldraw_report(
            str(model), str(model.parent / "out.png"), samples=1, resolution=64
        )


_PRINTABLE_NAMES = st.lists(
    st.text(alphabet=st.characters(codec="utf-8"), max_size=10), max_size=3
)


@fuzz(15)
@given(_PRINTABLE_NAMES, _NOISE)
@example(["3001.dat", "caf\u00e9.dat"], ["Missing file 3001.dat"])
def test_a_real_child_process_report_reaches_the_caller_exactly(missing, noise):
    with tempfile.TemporaryDirectory() as td:
        folder = Path(td)
        model = folder / "m.ldr"
        model.write_text(_line(4, "3001.dat") + "\n")
        out = "\n".join([*noise, _report_line(missing, []), "Blender quit", ""])
        result = _render_with(_stand_in(folder), model, out.encode("utf-8"))
        assert result.missing_files == tuple(missing)
        assert Path(result.png).is_file()


@pytest.mark.xfail(
    strict=True,
    raises=UnicodeDecodeError,
    reason="render_ldraw_report runs Blender with text=True (strict locale decode), "
    "so one non-UTF-8 byte in Blender's output discards a finished render with "
    "UnicodeDecodeError",
)
def test_one_byte_blender_cannot_decode_does_not_discard_a_finished_render(tmp_path):
    model = tmp_path / "m.ldr"
    model.write_text(_line(4, "3001.dat") + "\n")
    program = _stand_in(tmp_path)
    report = _report_line([], []).encode() + b"\n"
    # Positive control: the same output with the name in UTF-8 renders.
    with control("the same output with the name in UTF-8 renders"):
        ok = _render_with(program, model, b"Missing file caf\xc3\xa9.dat\n" + report)
        require(
            ok.missing_files == () and Path(ok.png).is_file(),
            "the UTF-8 run renders with nothing missing",
        )
    # A name from an old Latin-1 model, echoed by the importer.
    again = _render_with(program, model, b"Missing file caf\xe9.dat\n" + report)
    assert again.missing_files == ()


# =========================================================== setup: archives


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _patch_first_member(
    data: bytes, *, flag: int = 0, method: int | None = None
) -> bytes:
    """Set a general-purpose flag bit and/or the compression method of the
    archive's first member, in its local header and its central entry."""
    out = bytearray(data)
    central = out.find(b"PK\x01\x02")
    for flag_at, method_at in ((6, 8), (central + 8, central + 10)):
        (old,) = struct.unpack_from("<H", out, flag_at)
        struct.pack_into("<H", out, flag_at, old | flag)
        if method is not None:
            struct.pack_into("<H", out, method_at, method)
    return bytes(out)


def _break_first_deflate_stream(data: bytes) -> bytes:
    """Overwrite the start of the first member's compressed data with 0xFF: a
    deflate block of type 3, which does not exist. The directory is intact."""
    out = bytearray(data)
    name_len, extra_len = struct.unpack_from("<HH", out, 26)
    start = 30 + name_len + extra_len
    out[start : start + 4] = b"\xff" * 4
    return bytes(out)


def _flip_crc(data: bytes) -> bytes:
    out = bytearray(data)
    central = out.find(b"PK\x01\x02")
    for at in (14, central + 16):
        out[at] ^= 0xFF
    return bytes(out)


DAMAGE_THAT_IS_REFUSED = {
    "not a zip": lambda good: b"<html>rate limited</html>",
    "truncated": lambda good: good[: len(good) // 2],
    "crc mismatch": _flip_crc,
}
DAMAGE_THAT_ESCAPES = {
    "encrypted member": lambda good: _patch_first_member(good, flag=0x1),
    "compression method 99": lambda good: _patch_first_member(good, method=99),
    "deflate stream that does not decode": _break_first_deflate_stream,
}
LIBRARY_ZIP = {"ldraw/parts/3001.dat": b"0 Brick  2 x  4\n" * 40}
ADDON_ZIP = {
    "addon-1.0/__init__.py": b"# addon\n" * 40,
    "addon-1.0/loadldraw/loadldraw.py": b"# loader\n",
}
MANUAL_STEP = "[addon] manual step: download the addon zip from"


@contextlib.contextmanager
def _serving(payload_for):
    def urlopen(req, *args, **kwargs):
        return io.BytesIO(payload_for(str(getattr(req, "full_url", req))))

    with mock.patch.object(setup_cli.urllib.request, "urlopen", urlopen):
        yield


def _install_library(folder: Path, archive: bytes) -> tuple[bool, str]:
    log = io.StringIO()
    with _serving(lambda url: archive), contextlib.redirect_stdout(log):
        ok = setup_cli.install_ldraw_library(folder)
    return ok, log.getvalue()


def _install_addon(folder: Path, archive: bytes) -> tuple[bool, str]:
    release = {"assets": [{"name": "a.zip", "browser_download_url": "https://x/a.zip"}]}

    def payload(url):
        if url == setup_cli.IMPORTLDRAW_LATEST_API:
            return json.dumps(release).encode()
        return archive

    log = io.StringIO()
    with _serving(payload), contextlib.redirect_stdout(log):
        ok = setup_cli.install_importldraw_addon([folder])
    return ok, log.getvalue()


@pytest.mark.parametrize("damage", DAMAGE_THAT_IS_REFUSED)
def test_a_damaged_archive_the_installers_recognise_is_refused_with_the_manual_step(
    damage, tmp_path
):
    library_zip, addon_zip = _zip(LIBRARY_ZIP), _zip(ADDON_ZIP)
    # Positive control: the intact archives install.
    ok, _ = _install_library(tmp_path / "good-lib", library_zip)
    assert ok
    assert (tmp_path / "good-lib/parts/3001.dat").read_bytes() == LIBRARY_ZIP[
        "ldraw/parts/3001.dat"
    ]
    ok, _ = _install_addon(tmp_path / "good-addons", addon_zip)
    assert ok
    assert (tmp_path / "good-addons/io_scene_importldraw/__init__.py").is_file()

    ok, log = _install_library(
        tmp_path / "lib", DAMAGE_THAT_IS_REFUSED[damage](library_zip)
    )
    assert ok is False
    assert "[ldraw] refusing the downloaded archive: " in log
    assert "[ldraw] manual step: download complete.zip from" in log
    ok, log = _install_addon(
        tmp_path / "addons", DAMAGE_THAT_IS_REFUSED[damage](addon_zip)
    )
    assert ok is False
    assert "[addon] refusing the downloaded archive: " in log
    assert log.rstrip().endswith(
        "          and install via Blender > Preferences > Add-ons > Install."
    )
    assert MANUAL_STEP in log


# What zipfile raises for each member, which setup_cli does not catch.
ESCAPES_AS = {
    "encrypted member": RuntimeError,
    "compression method 99": NotImplementedError,
    "deflate stream that does not decode": zlib.error,
}
_ESCAPES = [
    pytest.param(
        damage,
        id=damage,
        marks=pytest.mark.xfail(
            strict=True,
            raises=ESCAPES_AS[damage],
            reason="setup_cli catches only (BadZipFile, ValueError, OSError) around "
            f"extraction; zipfile raises {ESCAPES_AS[damage].__name__} for this "
            "member, which escapes as a traceback",
        ),
    )
    for damage in DAMAGE_THAT_ESCAPES
]


@pytest.mark.parametrize("damage", _ESCAPES)
def test_a_library_archive_whose_member_cannot_be_read_is_a_logged_failure(
    damage, tmp_path
):
    good = _zip(LIBRARY_ZIP)
    with control("the intact library archive installs"):
        require(_install_library(tmp_path / "good", good)[0] is True, "installed")
    ok, log = _install_library(tmp_path / "lib", DAMAGE_THAT_ESCAPES[damage](good))
    assert ok is False
    assert "[ldraw] refusing the downloaded archive: " in log


@pytest.mark.parametrize("damage", _ESCAPES)
def test_an_addon_archive_whose_member_cannot_be_read_is_a_logged_failure(
    damage, tmp_path
):
    good = _zip(ADDON_ZIP)
    with control("the intact addon archive installs"):
        require(_install_addon(tmp_path / "good", good)[0] is True, "installed")
    ok, log = _install_addon(tmp_path / "addons", DAMAGE_THAT_ESCAPES[damage](good))
    assert ok is False
    assert "[addon] refusing the downloaded archive: " in log
    assert MANUAL_STEP in log


@pytest.mark.xfail(
    strict=True,
    raises=zlib.error,
    reason="ldraw-mcp-setup ends in a zlib.error traceback, not exit 1 with "
    "'see messages above', when complete.zip holds a deflate stream that does not decode",
)
def test_setup_with_an_undecodable_library_archive_exits_1_with_its_message(tmp_path):
    def run(archive, folder):
        # A folder per run: a refused archive can leave `parts/` behind, and
        # setup skips a folder that has one.
        argv = [
            "ldraw-mcp-setup",
            "--skip-addon",
            "--ldraw-dir",
            str(tmp_path / folder),
        ]
        log = io.StringIO()
        with (
            mock.patch.object(sys, "argv", argv),
            _serving(lambda url: archive),
            contextlib.redirect_stdout(log),
            pytest.raises(SystemExit) as exited,
        ):
            setup_cli.main()
        return exited.value.code, log.getvalue()

    good = _zip(LIBRARY_ZIP)
    # Positive control: a damage it recognises exits 1 with the summary line.
    with control("a damage setup recognises exits 1 with the summary line"):
        code, log = run(_flip_crc(good), "crc")
        require(code == 1, f"exit 1, not {code}")
        require(
            log.endswith(
                "Setup finished with warnings — see messages above for manual steps.\n"
            ),
            "the summary line ends the log",
        )
    code, log = run(_break_first_deflate_stream(good), "deflate")
    assert code == 1
    assert log.endswith(
        "Setup finished with warnings — see messages above for manual steps.\n"
    )


@fuzz(120)
@given(st.one_of(st.binary(max_size=60), st.just(b"[" * 5000 + b"]" * 5000)))
@example(b'{"assets": [{"name": "a.zip", "browser_download_url": "https://x/a.zip"}]}')
def test_any_release_api_body_installs_or_ends_with_the_manual_step(body):
    """The release body is network data: whatever it is, the addon step ends
    with True or with the manual step, never a traceback."""
    archive = _zip(ADDON_ZIP)

    def payload(url):
        return body if url == setup_cli.IMPORTLDRAW_LATEST_API else archive

    with tempfile.TemporaryDirectory() as td:
        log = io.StringIO()
        with _serving(payload), contextlib.redirect_stdout(log):
            ok = setup_cli.install_importldraw_addon([Path(td)])
        if ok:
            assert (Path(td) / "io_scene_importldraw" / "__init__.py").is_file()
        else:
            assert MANUAL_STEP in log.getvalue()
    if body.startswith(b'{"assets": [{"name": "a.zip"'):
        assert ok is True


# ============================================================ the MCP boundary
#
# Through a real MCP client, a refusal arrives as "Error executing tool <name>:
# <reason>". A crash is masked as the bare "Error executing tool <name>". No
# input a client can send may be masked. A model that is answered must get
# the same rows as the library call.


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result) -> str:
    return "".join(b.text for b in result.content if hasattr(b, "text"))


_CLIENT_TEXT = st.one_of(
    _LDRAW_TEXT,
    st.text(max_size=40),
    st.sampled_from(["_", "0x", "0x" + "f" * 5000, "9" * 5000, "\udcff", "  ", "-1"]),
)


@fuzz(60)
@given(
    st.sampled_from(["bill_of_materials", "lookup_color", "search_parts"]),
    _CLIENT_TEXT,
    st.one_of(st.integers(-5, 300), st.just(2**70)),
)
@example("bill_of_materials", _line(4, "3001.dat"), 0)
@example("lookup_color", "4", 0)
def test_no_input_a_client_sends_is_masked_as_a_crash(tool, text, limit):
    args = {
        "bill_of_materials": {"ldr": text},
        "lookup_color": {"query": text},
        "search_parts": {"query": text, "limit": limit},
    }[tool]
    with mock.patch.dict(os.environ, {"LDRAW_LIBRARY_PATH": str(FIXTURE_LIBRARY)}):
        result = _call(tool, args)
        if tool == "bill_of_materials" and not result.is_error:
            direct = bom.bill_of_materials(text=text, library=FIXTURE_LIBRARY)
            assert result.structured_content == json.loads(json.dumps(direct))
    assert _text(result) != f"Error executing tool {tool}"
    if result.is_error:
        assert _text(result).startswith(f"Error executing tool {tool}: ")
    if (tool, text) == ("bill_of_materials", _line(4, "3001.dat")):
        assert not result.is_error
        assert result.structured_content["total_parts"] == 1
    if (tool, text) == ("lookup_color", "4"):
        assert result.structured_content["matches"][0]["code"] == 4
