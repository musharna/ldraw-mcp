"""Scale audit: large inputs (many items, long files, deep nesting).

Every bound here is a count of work done or bytes allocated, never a time: a
wall-clock budget cannot tell a slow host from a broken test. Work is counted
by spies on the functions doing it (`_Model._resolve`, `_header_description`,
`Counter.__setitem__`, a name's `__eq__`); memory by `tracemalloc`'s peak.

Each test holds a positive control: the exact answer the valid input gets,
beside the refusal or the bound. A bug found by this audit is a strict xfail
naming it, so the test turns red the day the bug is fixed and the mark is not
removed.

No network: every `urlopen` is a spy serving bytes from memory. No Blender:
`blender_script` is imported against `tests/blender_fake.py`, and every
install target is under `tmp_path`.
"""

import asyncio
import io
import json
import sys
import tracemalloc
import types
import zipfile
from collections import Counter
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

MATRIX = "0 0 0 1 0 0 0 1 0 0 0 1"
MIB = 1024 * 1024


def _line(colour, name: str) -> str:
    return f"1 {colour} {MATRIX} {name}"


def _rows(result: dict) -> list[tuple[str, int, int]]:
    return [(r["part"], r["color_code"], r["quantity"]) for r in result["rows"]]


def _error(tool: str, message: str) -> str:
    """The text an MCP client reads for a refusal `message` from `tool`."""
    return f"Error executing tool {tool}: {message}"


def _call(name: str, args: dict):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _count_resolves(monkeypatch, limit: int) -> list[str]:
    """Spy on `_Model._resolve`: the names resolved, in order. Past `limit`
    calls it raises, so an unmemoised walk fails at once instead of running
    for 2**63 steps."""
    calls: list[str] = []
    real = bom._Model._resolve

    def spy(self, name, scope):
        calls.append(name)
        if len(calls) > limit:
            raise AssertionError(f"more than {limit} references resolved")
        return real(self, name, scope)

    monkeypatch.setattr(bom._Model, "_resolve", spy)
    return calls


# ------------------------------------------------ deep nesting, wide fan-out


def _doubling(sections: int) -> str:
    """`top.ldr` places m0 once in colour 2; each m<i> places m<i+1> twice in
    colour 16; the last holds one colour-16 part and one colour-4 part."""
    last = sections - 2
    lines = ["0 FILE top.ldr", _line(2, "m0.ldr")]
    for i in range(last):
        lines += [
            f"0 FILE m{i}.ldr",
            _line(16, f"m{i + 1}.ldr"),
            _line(16, f"m{i + 1}.ldr"),
        ]
    lines += [f"0 FILE m{last}.ldr", _line(16, "3001.dat"), _line(4, "3002.dat")]
    return "\n".join(lines)


def test_64_sections_each_doubling_count_2_to_the_63_resolving_each_reference_once(
    monkeypatch,
):
    """Quantities are multiplied up, never expanded instance by instance: 64
    sections of doubling hold 2**63 parts and the walk resolves each of the
    127 references once. Colour 16 at the leaf inherits top's colour 2 through
    62 levels of colour 16; the leaf's colour 4 is its own. One level more is
    past the nesting cap, refused by the cap's message."""
    calls = _count_resolves(monkeypatch, limit=1000)

    result = bom.bill_of_materials(text=_doubling(64))
    assert result["model"] == "top.ldr"
    assert _rows(result) == [("3001.dat", 2, 2**62), ("3002.dat", 4, 2**62)]
    assert result["total_parts"] == 2**63
    # Down the first placement at each level, the leaf's two parts, then each
    # level's second placement, answered from the memo without descending.
    assert calls == (
        [f"m{i}.ldr" for i in range(63)]
        + ["3001.dat", "3002.dat"]
        + [f"m{i}.ldr" for i in range(62, 0, -1)]
    )

    with pytest.raises(bom.LDrawModelError) as refused:
        bom.bill_of_materials(text=_doubling(65))
    assert str(refused.value) == (
        "sub-models nest deeper than 64: top.ldr -> m0.ldr -> m1.ldr -> m2.ldr ..."
    )


def test_5000_sub_models_side_by_side_are_each_counted_once_with_their_colour(
    monkeypatch,
):
    n = 5000
    lines = ["0 FILE main.ldr"] + [_line(i % 7, f"s{i}.ldr") for i in range(n)]
    for i in range(n):
        lines += [f"0 FILE s{i}.ldr", _line(16, f"p{i}.dat")]
    calls = _count_resolves(monkeypatch, limit=2 * n + 4)

    result = bom.bill_of_materials(text="\n".join(lines))

    assert _rows(result) == sorted((f"p{i}.dat", i % 7, 1) for i in range(n))
    assert result["total_parts"] == n
    assert len(calls) == 2 * n  # each placement, then each sub-model's one part
    calls.clear()
    # Positive control on a model with the same shape and two sub-models.
    small = "\n".join(
        ["0 FILE main.ldr", _line(1, "a.ldr"), _line(2, "b.ldr")]
        + ["0 FILE a.ldr", _line(16, "x.dat"), "0 FILE b.ldr", _line(16, "x.dat")]
    )
    assert _rows(bom.bill_of_materials(text=small)) == [
        ("x.dat", 1, 1),
        ("x.dat", 2, 1),
    ]
    assert calls == ["a.ldr", "x.dat", "b.ldr", "x.dat"]


def test_200000_placements_of_one_part_are_one_row_and_a_bad_last_line_is_named_by_number():
    n = 200_000
    many = "\n".join([_line(4, "3001.dat")] * n)

    result = bom.bill_of_materials(text=many)
    assert _rows(result) == [("3001.dat", 4, n)]
    assert result["total_parts"] == n

    with pytest.raises(bom.LDrawModelError) as refused:
        bom.bill_of_materials(text=many + "\n1 4 0")
    assert str(refused.value) == (
        f"inline.ldr:{n + 1}: type-1 line has 3 fields, needs 15"
    )


class _CountingCounter(Counter):
    """`Counter` that counts every item it is given, across all instances."""

    writes = 0

    def __setitem__(self, key, value):
        type(self).writes += 1
        super().__setitem__(key, value)


@pytest.mark.xfail(
    strict=True,
    reason=(
        "bom._Model._count re-walks a sub-model's whole parts list for every "
        "placement of it, so work is placements x distinct parts, not linear"
    ),
)
def test_placing_a_sub_model_many_times_costs_its_parts_once_not_once_per_placement(
    monkeypatch,
):
    """300 placements of a 300-part sub-model, all in one colour, hold 300
    rows of 300 each. Grouping placements by (sub-model, colour) before
    multiplying writes each row once; the walk writes it once per placement:
    300 x 300 = 90,000 writes. A 1.5 MB model of 20,000 placements of a
    20,000-part sub-model takes ~4 x 10**8 writes, and `bill_of_materials` has
    no timeout above it."""
    k = 300
    lines = ["0 FILE main.ldr"] + [_line(4, "sub.ldr")] * k
    lines += ["0 FILE sub.ldr"] + [_line(16, f"p{i}.dat") for i in range(k)]
    monkeypatch.setattr(bom, "Counter", _CountingCounter)
    _CountingCounter.writes = 0

    result = bom.bill_of_materials(text="\n".join(lines))

    assert _rows(result) == sorted((f"p{i}.dat", 4, k) for i in range(k))
    assert result["total_parts"] == k * k
    # Linear in the model: a few writes per line of it (2 * k + 1 lines).
    assert _CountingCounter.writes <= 4 * (2 * k + 1)


# ---------------------------------------------------------- long files: memory


def _peak_bytes(fn) -> tuple[object, int]:
    tracemalloc.start()
    try:
        out = fn()
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    return out, peak


_FILLER = 2 * MIB // 3


@pytest.mark.xfail(
    strict=True,
    reason=(
        "bom._split_sections materialises every line (splitlines) and every "
        "token of every line (split), so parsing peaks at ~18x the model's size"
    ),
)
@pytest.mark.parametrize(
    "filler",
    [
        pytest.param("0 " + "ab " * _FILLER + "\n", id="one-long-comment-line"),
        pytest.param("ab\n" * _FILLER, id="many-short-comment-lines"),
    ],
)
def test_parsing_a_model_allocates_a_small_multiple_of_its_size(filler):
    """2 MiB of comment holds nothing to keep; the one part after it is the
    whole parts list. The model's size limit (32 MiB) exists to bound what a
    read costs, but `_split_sections` keeps every line, and every token of
    the line it is on, alive at once: each 2-byte token costs a ~51-byte
    string and an 8-byte pointer, so a 32 MiB model peaks near 580 MB."""
    text = filler + _line(4, "3001.dat") + "\n"
    size = len(text.encode())
    assert size > 2 * MIB - 64

    result, peak = _peak_bytes(lambda: bom.bill_of_materials(text=text))

    assert _rows(result) == [("3001.dat", 4, 1)]
    assert peak <= 4 * size


# ------------------------------------------- long tokens: what a refusal echoes


LONG = 1_000_000


@pytest.mark.xfail(
    strict=True,
    reason=(
        "bom refusals echo the offending token whole: a 1 MB colour or "
        "reference comes back inside a 1 MB error message"
    ),
)
@pytest.mark.parametrize(
    ("line", "short_line", "short_message"),
    [
        pytest.param(
            _line("x" * LONG, "3001.dat"),
            _line("x", "3001.dat"),
            "inline.ldr:1: colour 'x' is neither a code nor 0x2RRGGBB",
            id="colour-token",  # bom.py:202-204
        ),
        pytest.param(
            _line(4, "../" + "a" * LONG),
            _line(4, "../a"),
            "reference '../a' leaves the model's directory; refusing to follow it",
            id="reference-name",  # bom.py:92-94
        ),
    ],
)
def test_a_refusal_of_a_megabyte_token_is_not_a_megabyte_long(
    line, short_line, short_message
):
    """`render._read_report` cuts the model data it echoes to 300 characters
    ("a megabyte of it is no help") and `server._existing_path` to 200; the
    parts list's refusals echo the token whole, and the MCP tool hands that
    to the calling model as its error text."""
    with pytest.raises(bom.LDrawModelError) as short:
        bom.bill_of_materials(text=short_line)
    assert str(short.value) == short_message

    with pytest.raises(bom.LDrawModelError) as long_:
        bom.bill_of_materials(text=line)
    assert len(str(long_.value)) <= 1000


@pytest.mark.xfail(
    strict=True,
    reason=(
        "server._render passes each azimuth to float(), whose ValueError "
        "echoes the whole string: a 1 MB azimuth is a 1 MB tool error"
    ),
)
def test_a_megabyte_azimuth_is_refused_with_a_bounded_message():
    short = _call("render_ldraw_text", {"ldr": "0 empty\n", "azimuths": "x"})
    assert short.is_error
    assert short.content[0].text == _error(
        "render_ldraw_text", "could not convert string to float: 'x'"
    )

    long_ = _call("render_ldraw_text", {"ldr": "0 empty\n", "azimuths": "x" * LONG})
    assert long_.is_error
    assert len(long_.content[0].text) <= 1000


def test_a_megabyte_path_is_refused_with_its_first_200_characters(
    monkeypatch, tmp_path
):
    """The bound the two xfails above ask for, where it already holds: the
    caller's path is cut to 200 characters in its refusal."""
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    model = tmp_path / "m.ldr"
    model.write_text(_line(4, "3001.dat") + "\n")
    ok = _call("bill_of_materials", {"path": str(model)})
    assert not ok.is_error
    assert _rows(ok.structured_content) == [("3001.dat", 4, 1)]

    path = "~nosuchuser" + "x" * LONG
    try:
        Path(path).expanduser()
    except RuntimeError as exc:
        reason = str(exc)
    else:  # pragma: no cover - only if such a user exists on the host
        pytest.fail("expected expanduser to refuse an unknown user")
    refused = _call("bill_of_materials", {"path": path})
    assert refused.is_error
    assert refused.content[0].text == _error(
        "bill_of_materials", f"unusable LDraw path {path[:200]!r}: {reason}"
    )


def test_a_megabyte_report_line_is_refused_with_300_characters_and_a_large_report_is_read_whole():
    garbage = ldraw_render.REPORT_PREFIX + "x" * LONG
    with pytest.raises(ldraw_render.LDrawRenderError) as refused:
        ldraw_render._read_report("blender says hi\n" + garbage + "\n")
    assert str(refused.value) == (
        "blender's report is not JSON (Expecting value: line 1 column 1 (char 0)): "
        f"{garbage[:300]!r}; blender_script.py and render.py are out of step"
    )

    missing = [f"part{i}.dat" for i in range(20_000)]
    report = {"missing": missing, "refused": []}
    line = ldraw_render.REPORT_PREFIX + json.dumps(report)
    assert ldraw_render._read_report("Fra:1\n" + line + "\nRENDERED x\n") == report


# ------------------------------------------------------------- many parts


def test_searching_2500_parts_reads_each_header_once_and_caches_one_entry_each(
    monkeypatch, tmp_path
):
    n = 2500
    parts = tmp_path / "lib" / "parts"
    parts.mkdir(parents=True)
    for i in range(n):
        (parts / f"p{i:04d}.dat").write_text(f"0 Brick  variant {i}\n")
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    reads = []
    real = bom._header_description

    def spy(path):
        reads.append(path.name)
        return real(path)

    monkeypatch.setattr(bom, "_header_description", spy)
    library = tmp_path / "lib"

    first = bom.search_parts("brick", library, limit=200)
    assert (first["total_matches"], first["truncated"], len(first["parts"])) == (
        n,
        True,
        200,
    )
    assert first["parts"][0] == {"part": "p0000.dat", "description": "Brick  variant 0"}
    assert first["parts"][-1] == {
        "part": "p0199.dat",
        "description": "Brick  variant 199",
    }
    assert sorted(reads) == [f"p{i:04d}.dat" for i in range(n)]

    reads.clear()
    second = bom.search_parts("variant 1234", library, limit=1)
    assert second == {
        "query": "variant 1234",
        "total_matches": 1,
        "truncated": False,
        "parts": [{"part": "p1234.dat", "description": "Brick  variant 1234"}],
    }
    assert reads == []  # nothing changed, so no header is read again
    assert len(bom._HEADER_CACHE) == n  # one entry per part, not per search

    with pytest.raises(ValueError) as refused:
        bom.search_parts("brick", library, limit=201)
    assert str(refused.value) == "limit must be between 1 and 200, got 201"


def test_an_ldconfig_of_5000_colours_parses_whole_and_a_bad_5001st_line_is_named():
    n = 5000
    lines = [f"0 !COLOUR C{i} CODE {i} VALUE #{i:06x} EDGE #000000" for i in range(n)]
    colours = bom.parse_ldconfig("\n".join(lines))
    assert len(colours) == n
    assert colours[4999] == {
        "code": 4999,
        "name": "C4999",
        "rgb": "#001387",
        "edge": "#000000",
        "alpha": None,
        "finish": None,
    }

    with pytest.raises(bom.LDrawLibraryError) as refused:
        bom.parse_ldconfig("\n".join([*lines, "0 !COLOUR Bad CODE x VALUE #000000"]))
    assert str(refused.value) == "LDConfig.ldr:5001: CODE 'x' is not an integer"


def test_a_million_azimuths_are_refused_by_count_and_eight_at_the_budget_edge_pass():
    ldraw_render.check_render_request([0.0] * 8, samples=16, resolution=1024)

    with pytest.raises(ValueError) as too_many:
        ldraw_render.check_render_request([0.0] * 1_000_000, samples=1, resolution=32)
    assert str(too_many.value) == (
        "1000000 azimuths given; between 1 and 8 views are rendered"
    )
    with pytest.raises(ValueError) as over_budget:
        ldraw_render.check_render_request([0.0] * 8, samples=17, resolution=1024)
    assert str(over_budget.value) == (
        "resolution^2 x samples x views = 142606336 is over the render budget of "
        "134217728; lower one of them"
    )


# ------------------------------------- Blender's lookup hook, many lookups


ADDON = "io_scene_importldraw"


class _Name(str):
    """A file name that counts how often it is compared for equality."""

    compared = 0

    def __eq__(self, other):
        type(self).compared += 1
        return str.__eq__(self, other)

    __hash__ = str.__hash__


def _hooked(monkeypatch, tmp_path):
    """blender_script.watch_file_lookups over a fake importer that finds
    nothing: (locate as the importer calls it, missing, refused, its calls)."""
    script = blender_fake.load(monkeypatch)
    calls = []

    class FileSystem:
        @staticmethod
        def locate(filename, rootPath=None):
            calls.append(filename)

    loader = types.ModuleType(ADDON + ".loadldraw.loadldraw")
    loader.FileSystem = FileSystem
    monkeypatch.setitem(sys.modules, loader.__name__, loader)
    missing, refused = script.watch_file_lookups(
        types.ModuleType(ADDON), str(tmp_path), str(tmp_path.parent / "ldraw")
    )
    return (lambda name: FileSystem.locate(name)), missing, refused, calls


def test_one_missing_part_looked_up_10000_times_is_listed_once(monkeypatch, tmp_path):
    locate, missing, refused, calls = _hooked(monkeypatch, tmp_path)
    for _ in range(10_000):
        assert locate("9999.dat") is None
    assert locate("..\\x.dat") is None

    assert missing == ["9999.dat"]
    assert refused == [
        "reference '../x.dat' leaves the model's directory; refusing to follow it"
    ]
    assert len(calls) == 10_000  # the refused name never reached the importer


@pytest.mark.xfail(
    strict=True,
    reason=(
        "blender_script.watch_file_lookups checks `filename not in missing` on "
        "a list, so n distinct missing names cost n**2/2 comparisons"
    ),
)
def test_distinct_missing_names_are_recorded_without_comparing_each_to_all_before(
    monkeypatch, tmp_path
):
    """1000 distinct missing names: a list scan compares each new name with
    every name before it, 499,500 comparisons; a set compares on a hash hit
    only. A 32 MiB model holds ~600,000 names, ~1.8 x 10**11 comparisons,
    which runs the render into its 600 s timeout instead of reporting."""
    locate, missing, refused, calls = _hooked(monkeypatch, tmp_path)
    names = [_Name(f"m{i}.dat") for i in range(1000)]
    _Name.compared = 0

    for name in names:
        assert locate(name) is None
    compared = _Name.compared  # before the asserts below, which compare too

    assert missing == [f"m{i}.dat" for i in range(1000)]
    assert (refused, len(calls)) == ([], 1000)
    assert compared <= len(names)


# ------------------------------------------- setup: large archives, no network


LIBRARY_URL = setup_cli.LDRAW_LIBRARY_URL
ADDON_API = setup_cli.IMPORTLDRAW_LATEST_API
ADDON_ASSET = (
    "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/importldraw.zip"
)


def _zip(members, compression=zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def _serve(monkeypatch, by_url: dict[str, bytes]) -> list[str]:
    """Answer `urlopen` from `by_url`; record each URL asked for."""
    asked = []

    def fake_urlopen(req, *args, **kwargs):
        url = getattr(req, "full_url", req)
        asked.append(url)
        return io.BytesIO(by_url[url])

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake_urlopen)
    return asked


def test_a_2000_member_library_installs_whole_and_one_bad_member_last_writes_nothing(
    monkeypatch, tmp_path, capsys
):
    members = [(f"ldraw/parts/s/p{i}.dat", f"0 part {i}\n") for i in range(2000)]

    lib = tmp_path / "lib"
    _serve(monkeypatch, {LIBRARY_URL: _zip(members)})
    assert setup_cli.install_ldraw_library(lib) is True
    files = sorted(p.relative_to(lib).as_posix() for p in lib.rglob("*") if p.is_file())
    assert files == sorted(f"parts/s/p{i}.dat" for i in range(2000))
    assert (lib / "parts/s/p1999.dat").read_text() == "0 part 1999\n"
    capsys.readouterr()

    bad = tmp_path / "bad"
    _serve(monkeypatch, {LIBRARY_URL: _zip([*members, ("ldraw/../escape.dat", "x")])})
    assert setup_cli.install_ldraw_library(bad) is False
    # Every member is checked before the first is written.
    assert list(bad.iterdir()) == []
    assert not (tmp_path / "escape.dat").exists()
    assert capsys.readouterr().out.splitlines()[2] == (
        f"[ldraw] refusing the downloaded archive: zip member '../escape.dat' "
        f"would extract outside {bad}"
    )


BIG = 32 * MIB


@pytest.mark.xfail(
    strict=True,
    reason=(
        "setup_cli.install_ldraw_library writes each zip member with "
        "dst.write(src.read()), holding the whole decompressed member in memory"
    ),
)
def test_the_library_installer_streams_a_large_member_instead_of_holding_it(
    monkeypatch, tmp_path, capsys
):
    """A 32 KiB download holding one 32 MiB member peaks at ~77 MiB: the
    member is decompressed whole, then written. Deflate reaches ~1000:1, so a
    library archive's largest member, not its download size, sets the
    installer's memory."""
    archive = _zip(
        [("ldraw/parts/3001.dat", "0 Brick\n"), ("ldraw/parts/big.dat", b"0" * BIG)],
        zipfile.ZIP_DEFLATED,
    )
    assert len(archive) < 64 * 1024
    _serve(monkeypatch, {LIBRARY_URL: archive})
    lib = tmp_path / "lib"

    ok, peak = _peak_bytes(lambda: setup_cli.install_ldraw_library(lib))

    assert ok is True
    assert (lib / "parts/3001.dat").read_text() == "0 Brick\n"
    assert (lib / "parts/big.dat").stat().st_size == BIG
    assert capsys.readouterr().out.endswith(f"[ldraw] installed at {lib}\n")
    assert peak <= 8 * MIB


@pytest.mark.xfail(
    strict=True,
    reason=(
        "setup_cli.install_importldraw_addon writes each zip member with "
        "out.write(src.read()), holding the whole decompressed member in memory"
    ),
)
def test_the_addon_installer_streams_a_large_member_instead_of_holding_it(
    monkeypatch, tmp_path, capsys
):
    archive = _zip(
        [
            ("ImportLDraw/__init__.py", "bl_info = {}\n"),
            ("ImportLDraw/studs/big.dat", b"0" * BIG),
        ],
        zipfile.ZIP_DEFLATED,
    )
    release = {
        "assets": [{"name": "importldraw.zip", "browser_download_url": ADDON_ASSET}]
    }
    asked = _serve(
        monkeypatch,
        {ADDON_API: json.dumps(release).encode(), ADDON_ASSET: archive},
    )
    addons = tmp_path / "blender" / "4.2" / "scripts" / "addons"

    ok, peak = _peak_bytes(lambda: setup_cli.install_importldraw_addon([addons]))

    assert ok is True
    assert asked == [ADDON_API, ADDON_ASSET]
    dest = addons / "io_scene_importldraw"
    assert (dest / "__init__.py").read_text() == "bl_info = {}\n"
    assert (dest / "studs/big.dat").stat().st_size == BIG
    assert "[addon] installed." in capsys.readouterr().out
    assert peak <= 8 * MIB
