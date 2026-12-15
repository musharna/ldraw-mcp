"""Property-based fuzz of every public entry point a user, the CLI or an MCP
client calls directly.

Each property says what the entry point may do with ANY input of the shape it
accepts: return a value that keeps its documented invariants, or raise the
refusal it documents. Anything else (a KeyError, a TypeError, an OverflowError,
an OSError where the docstring promises None) is a crash and fails here.

Nothing here reaches the network, a real Blender or the user's home folder:
`urlopen` is replaced by a double that serves generated payloads, Blender by a
`subprocess.run` double that writes views the way blender_script.py does, and
every filesystem target is a fresh temporary directory. Every test runs
derandomized with a bounded number of examples, so the run is the same on every
host and the whole file stays well under 30 s.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from collections import Counter
from fractions import Fraction
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from mcp.server.mcpserver.exceptions import ToolError

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

FIXTURE_LIBRARY = Path(__file__).resolve().parent / "data" / "ldraw"
VIEW = Path(__file__).resolve().parent / "data" / "good_render.png"


def fuzz(examples: int):
    """Same examples on every run; no deadline, since a slow CI host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )


# ---------------------------------------------------------------- strategies

# Text that looks like LDraw: tokens a parser branches on, mixed with noise.
_TOKENS = st.sampled_from(
    [
        "0",
        "1",
        "2",
        "16",
        "24",
        "0x2FF8800",
        "0x",
        "-1",
        "FILE",
        "NOFILE",
        "!DATA",
        "File",
        "!COLOUR",
        "CODE",
        "VALUE",
        "EDGE",
        "ALPHA",
        "LUMINANCE",
        "CHROME",
        "#FF0000",
        "3001.dat",
        "sub.ldr",
        "..",
        "../x.dat",
        "~",
        "c:",
        "s\\3001s01.dat",
        "\t",
        "﻿",
    ]
)
_NOISE = st.text(max_size=8)
_LINE = st.lists(st.one_of(_TOKENS, _NOISE), max_size=18).map(" ".join)
_LDRAW_TEXT = st.lists(_LINE, max_size=12).map("\n".join)

_MATRIX = "0 0 0 1 0 0 0 1 0 0 0 1"
# A part name the library might or might not hold: short and real, long, odd.
_PART_NAME = st.one_of(
    st.sampled_from(["3001.dat", "3002.DAT", "3004.dat", "s\\3001s01.dat"]),
    st.from_regex(r"[a-z0-9_-]{1,12}\.dat", fullmatch=True),
    st.integers(min_value=200, max_value=400).map(lambda n: "p" * n + ".dat"),
    st.text(
        alphabet=st.characters(blacklist_categories=["Cs", "Zs", "Cc"]),
        min_size=1,
        max_size=20,
    ),
)


def _type1(colour: int, name: str) -> str:
    return f"1 {colour} {_MATRIX} {name}"


# Every property below is given this (or another valid input) as an explicit
# @example and asserts it is NOT refused, so a check that refuses everything
# cannot pass as "every input was answered or refused".
BRICK = _type1(4, "3001.dat") + "\n"


# ---------------------------------------------------------------- bom: names


@fuzz(300)
@given(st.text(max_size=40))
@example("S\\3001s01.DAT")
def test_check_reference_returns_its_normal_form_or_refuses(name):
    try:
        normal = bom.check_reference(name)
    except bom.LDrawModelError as exc:
        assert name != "S\\3001s01.DAT"
        assert "refusing to follow it" in str(exc)
        return
    assert normal == bom.normalise_name(name)
    # idempotent, and no segment can step out of the folder it is joined onto
    assert bom.check_reference(normal) == normal
    assert not {"", ".", ".."} & set(normal.split("/"))
    assert not normal.startswith("~")


@fuzz(200)
@given(st.text(max_size=40))
def test_normalise_name_is_idempotent(name):
    once = bom.normalise_name(name)
    assert bom.normalise_name(once) == once
    assert "\\" not in once


@fuzz(200)
@given(st.integers(min_value=0, max_value=2**40))
def test_colour_codes_round_trip_in_decimal_and_hex(code):
    assert bom.parse_colour_code(str(code)) == code
    assert bom.parse_colour_code(hex(code)) == code
    assert bom.parse_colour_code(hex(code).upper().replace("0X", "0x")) == code
    rgb = bom.direct_colour_rgb(code)
    if 0x2000000 <= code <= 0x2FFFFFF:
        assert rgb == f"#{code - 0x2000000:06X}"
    else:
        assert rgb is None


@fuzz(200)
@given(st.text(max_size=20))
def test_parse_colour_code_is_an_int_or_a_value_error(token):
    try:
        assert isinstance(bom.parse_colour_code(token), int)
    except ValueError:
        pass


# ---------------------------------------------------------------- bom: models


def _check_bom_invariants(result: dict, library: Path | None) -> None:
    rows = result["rows"]
    assert result["total_parts"] == sum(r["quantity"] for r in rows)
    keys = [(r["part"], r["color_code"]) for r in rows]
    assert keys == sorted(keys)
    assert len(set(keys)) == len(keys)
    assert all(isinstance(r["quantity"], int) and r["quantity"] > 0 for r in rows)
    assert result["unknown_color_codes"] == sorted(
        {r["color_code"] for r in rows if r["color_known"] is False}
    )
    assert result["parts_not_in_library"] == sorted(
        {r["part"] for r in rows if r["in_library"] is False}
    )
    for r in rows:
        if library is None:
            assert r["description"] is None and r["in_library"] is None
        else:
            assert r["in_library"] is (r["description"] is not None)


@fuzz(300)
@given(_LDRAW_TEXT, st.booleans())
@example(BRICK, True)
def test_bill_of_materials_on_any_text_counts_or_refuses(text, with_library):
    library = FIXTURE_LIBRARY if with_library else None
    try:
        result = bom.bill_of_materials(text=text, library=library)
    except bom.LDrawModelError:
        assert text != BRICK
        return
    _check_bom_invariants(result, library)


@fuzz(150)
@given(
    st.lists(
        st.tuples(st.sampled_from([0, 1, 4, 16, 71, 0x2FF8800, 9999]), _PART_NAME),
        max_size=10,
    ),
    st.booleans(),
)
def test_bill_of_materials_of_a_flat_model_is_its_lines_counted(lines, with_library):
    """Without sub-models a BOM is the type-1 lines counted by (name, colour):
    a part the library lacks is a row with in_library False, never an error."""
    library = FIXTURE_LIBRARY if with_library else None
    text = "\n".join(_type1(c, n) for c, n in lines)
    try:
        result = bom.bill_of_materials(text=text, library=library)
    except bom.LDrawModelError as exc:
        # The only refusal a flat model can earn is a name that is not a name.
        assert "fields, needs 15" in str(exc) or "leaves the model" in str(exc)
        return
    expected = Counter((bom.normalise_name(n), c) for c, n in lines)
    got = {(r["part"], r["color_code"]): r["quantity"] for r in result["rows"]}
    assert got == dict(expected)
    _check_bom_invariants(result, library)


@fuzz(150)
@given(
    st.integers(min_value=1, max_value=5),
    st.sampled_from([1, 4, 14]),
    st.lists(st.sampled_from([16, 4, 0]), min_size=1, max_size=5),
)
def test_a_sub_model_is_multiplied_and_passes_its_colour_down(times, colour, inner):
    """An MPD round-trip against an oracle: `times` references in `colour` to a
    sub-model of `inner` bricks; colour 16 inside it becomes `colour`."""
    text = "\n".join(
        ["0 FILE main.ldr"]
        + [_type1(colour, "sub.ldr")] * times
        + ["0 FILE sub.ldr"]
        + [_type1(c, "3001.dat") for c in inner]
    )
    result = bom.bill_of_materials(text=text)
    expected = Counter()
    for c in inner:
        expected[("3001.dat", colour if c == 16 else c)] += times
    got = {(r["part"], r["color_code"]): r["quantity"] for r in result["rows"]}
    assert got == dict(expected)
    assert result["total_parts"] == times * len(inner)
    assert result["model"] == "main.ldr"


@fuzz(60)
@given(_LDRAW_TEXT, st.sampled_from(["model.ldr", "Model.MPD", "m.dat"]))
@example(BRICK, "model.ldr")
def test_bill_of_materials_of_a_file_counts_or_refuses(text, name):
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / name
        path.write_text(text, encoding="utf-8")
        try:
            result = bom.bill_of_materials(path=path, library=FIXTURE_LIBRARY)
        except bom.LDrawModelError:
            assert text != BRICK
            return
    _check_bom_invariants(result, FIXTURE_LIBRARY)


# ---------------------------------------------------------------- bom: library


# `0 !COLOUR <name>` followed by keywords and values in any order, any of them
# missing, any value malformed: the shapes a hand-edited LDConfig.ldr can take.
_LDCONFIG_LINE = st.lists(
    st.one_of(
        st.sampled_from(["CODE", "VALUE", "EDGE", "ALPHA", "LUMINANCE", "CHROME"]),
        st.sampled_from(["4", "0", "-1", "255", "#FF0000", "x", "1.5", "0x2", ""]),
    ),
    max_size=10,
).map(lambda tokens: " ".join(["0", "!COLOUR", "Red", *tokens]))
_LDCONFIG_TEXT = st.lists(st.one_of(_LDCONFIG_LINE, _LINE), max_size=6).map("\n".join)


@fuzz(300)
@given(_LDCONFIG_TEXT)
@example(RED := "0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333 ALPHA 128")
def test_parse_ldconfig_reads_colours_or_refuses_with_the_line(text):
    try:
        colours = bom.parse_ldconfig(text)
    except bom.LDrawLibraryError as exc:
        assert text != RED
        assert str(exc).startswith("LDConfig.ldr:")
        return
    for code, entry in colours.items():
        assert entry["code"] == code and isinstance(code, int)
        assert entry["alpha"] is None or isinstance(entry["alpha"], int)


_COLOUR_NAME = st.from_regex(r"[A-Za-z][A-Za-z_]{0,15}", fullmatch=True)
_RGB = st.integers(min_value=0, max_value=0xFFFFFF).map(lambda v: f"#{v:06X}")


@fuzz(150)
@given(
    st.dictionaries(
        st.integers(min_value=0, max_value=100_000),
        st.tuples(
            _COLOUR_NAME,
            _RGB,
            _RGB,
            st.none() | st.integers(min_value=0, max_value=255),
            st.sampled_from([None, "CHROME", "RUBBER", "METAL"]),
        ),
        max_size=8,
    )
)
def test_ldconfig_lines_round_trip(entries):
    lines = []
    for code, (name, rgb, edge, alpha, finish) in entries.items():
        line = f"0 !COLOUR {name} CODE {code} VALUE {rgb} EDGE {edge}"
        if alpha is not None:
            line += f" ALPHA {alpha}"
        if finish:
            line += f" {finish}"
        lines.append(line)
    colours = bom.parse_ldconfig("\n".join(lines))
    assert colours == {
        code: {
            "code": code,
            "name": name,
            "rgb": rgb,
            "edge": edge,
            "alpha": alpha,
            "finish": finish,
        }
        for code, (name, rgb, edge, alpha, finish) in entries.items()
    }


@fuzz(200)
@given(st.text(max_size=30))
@example("dark blue")
@example("0x2FF8800")
@example("_")
def test_lookup_colour_answers_any_query_or_refuses_a_blank_one(query):
    try:
        result = bom.lookup_colour(query, FIXTURE_LIBRARY)
    except ValueError as exc:
        if not query.strip():
            assert str(exc) == "empty colour query; give a code or part of a name"
        else:  # a name of only `_`, `-` and spaces would match every colour
            assert not bom._squash(query.strip())
            assert str(exc) == (
                f"colour query {query!r} has nothing but separators; "
                "give a code or part of a name"
            )
        return
    assert result["query"] == query
    assert result["by"] in ("code", "name")
    if query in ("dark blue", "0x2FF8800"):
        assert result["matches"]
    if result["by"] == "code":
        code = bom.parse_colour_code(query.strip())
        assert all(m["code"] == code for m in result["matches"])
    else:
        needle = bom._squash(query.strip())
        assert all(needle in bom._squash(m["name"]) for m in result["matches"])


@fuzz(200)
@given(
    st.text(max_size=20),
    st.one_of(
        st.integers(min_value=-5, max_value=250),
        st.floats(allow_nan=True, allow_infinity=True),
        st.booleans(),
    ),
)
@example("brick", 2)
def test_search_parts_returns_at_most_limit_sorted_parts_or_refuses(query, limit):
    try:
        result = bom.search_parts(query, FIXTURE_LIBRARY, limit)
    except ValueError as exc:
        assert (query, limit) != ("brick", 2)
        assert str(exc).startswith(("empty part query", "limit must be"))
        return
    parts = result["parts"]
    assert len(parts) <= limit
    assert result["truncated"] is (result["total_matches"] > limit)
    assert [p["part"] for p in parts] == sorted(p["part"] for p in parts)
    assert result["query"] == query


# ---------------------------------------------------------------- render


# 2**1024 is the first integer past float's range (max is 1.8e308).
_PAST_FLOAT = st.one_of(
    st.integers(min_value=2**1024, max_value=10**400),
    st.integers(min_value=-(10**400), max_value=-(2**1024)),
    st.integers(min_value=2**1024, max_value=10**400).map(lambda n: Fraction(n, 7)),
)


def _numbers(valid):
    """Mostly values that pass the other checks, so each argument's own check
    is the one reached; then every wrong type and size."""
    return st.one_of(
        valid,
        _PAST_FLOAT,
        st.integers(),
        st.floats(),
        st.booleans(),
        st.text(max_size=4),
        st.none(),
    )


@fuzz(300)
@given(
    st.one_of(
        st.lists(_numbers(st.floats(-360, 360)), min_size=1, max_size=3),
        st.lists(st.one_of(st.floats(-360, 360), _PAST_FLOAT), min_size=1, max_size=3),
        st.lists(_numbers(st.integers(-360, 360)), max_size=10),
        _numbers(st.none()),
    ),
    _numbers(st.integers(min_value=1, max_value=16)),
    _numbers(st.integers(min_value=32, max_value=256)),
)
@example([-60.0, 120.0], 24, 640)
def test_check_render_request_accepts_or_refuses_with_value_error(
    azimuths, samples, resolution
):
    try:
        ldraw_render.check_render_request(azimuths, samples, resolution)
    except ValueError:
        assert (azimuths, samples, resolution) != ([-60.0, 120.0], 24, 640)
        return
    # accepted: every bound the docstring states holds
    assert ldraw_render.MIN_RESOLUTION <= resolution <= ldraw_render.MAX_RESOLUTION
    assert 1 <= samples <= ldraw_render.MAX_SAMPLES
    assert 1 <= len(azimuths) <= ldraw_render.MAX_VIEWS
    work = resolution * resolution * samples * len(azimuths)
    assert work <= ldraw_render.MAX_PIXEL_SAMPLES


class _FakeBlender:
    """`subprocess.run` for the Blender command: one view per azimuth where
    blender_script.py writes them, then the report line it prints."""

    def __init__(self):
        self.calls = 0

    def run(self, cmd, **kwargs):
        self.calls += 1
        prefix = cmd[cmd.index("--out") + 1]
        (azimuths,) = [a for a in cmd if a.startswith("--azimuths=")]
        for i in range(len(azimuths.split(","))):
            Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
        report = {"missing": ["nope.dat"], "refused": []}
        stdout = ldraw_render.REPORT_PREFIX + json.dumps(report) + "\n"
        return subprocess.CompletedProcess(cmd, 0, stdout, "")


@contextlib.contextmanager
def _fake_blender():
    fake = _FakeBlender()
    with (
        mock.patch.dict(os.environ, {}, clear=False),
        mock.patch.object(ldraw_render, "find_blender", lambda: "/fake/blender"),
        mock.patch.object(ldraw_render, "ldraw_library_dir", lambda: FIXTURE_LIBRARY),
        mock.patch.object(ldraw_render.subprocess, "run", fake.run),
    ):
        os.environ.pop("LDRAW_MCP_DISABLE", None)
        yield fake


_AZIMUTHS = st.one_of(
    st.lists(
        st.one_of(st.integers(-720, 720).map(str), st.floats().map(str)),
        min_size=1,
        max_size=9,
    ).map(",".join),
    st.text(max_size=12),
)


@fuzz(80)
@given(
    st.text(max_size=200),
    _AZIMUTHS,
    st.integers(min_value=-10, max_value=3000),
    st.integers(min_value=-10, max_value=2000),
)
@example(BRICK, "-60,120", 64, 4)
def test_render_ldraw_text_returns_a_picture_or_a_tool_error(
    ldr, azimuths, resolution, samples
):
    """The MCP tool function with Blender faked: an image (plus the missing-file
    warning the fake reports), or a ToolError whose text reaches the caller,
    raised before Blender was started."""
    with _fake_blender() as fake:
        try:
            content = server.render_ldraw_text(ldr, azimuths, resolution, samples)
        except ToolError as exc:
            assert (ldr, azimuths, resolution, samples) != (BRICK, "-60,120", 64, 4)
            assert str(exc) and fake.calls == 0
            return
    assert fake.calls == 1
    assert content[0].data.startswith(b"\x89PNG")
    assert content[1:] == [server._missing_files_warning(("nope.dat",))]


# "@model" stands for a model file that exists; anything else is a path as a
# caller might type it, which almost never names a file.
@fuzz(60)
@given(st.one_of(st.just("@model"), st.text(max_size=300)))
@example("@model")
def test_render_ldraw_file_renders_an_existing_path_or_names_the_problem(path):
    with tempfile.TemporaryDirectory() as td, _fake_blender() as fake:
        model = Path(td) / "model.ldr"
        model.write_text(BRICK)
        target = str(model) if path == "@model" else path
        try:
            content = server.render_ldraw_file(target)
        except ToolError as exc:
            assert path != "@model"
            assert str(exc) and fake.calls == 0
            return
    assert fake.calls == 1
    assert content[0].data.startswith(b"\x89PNG")


@fuzz(100)
@given(st.text(max_size=300), _LDRAW_TEXT)
@example("", BRICK)
def test_server_bill_of_materials_answers_or_names_the_problem(path, ldr):
    with mock.patch.object(ldraw_render, "ldraw_library_dir", lambda: FIXTURE_LIBRARY):
        for kwargs in ({"path": path}, {"ldr": ldr}, {"path": path, "ldr": ldr}):
            try:
                result = server.bill_of_materials(**kwargs)
            except ToolError as exc:
                assert kwargs != {"ldr": BRICK}
                assert str(exc)
                continue
            _check_bom_invariants(result, FIXTURE_LIBRARY)


@fuzz(100)
@given(st.text(max_size=30), st.integers(min_value=-3, max_value=203))
@example("red", 5)
def test_server_query_tools_answer_or_name_the_problem(query, limit):
    with mock.patch.object(ldraw_render, "ldraw_library_dir", lambda: FIXTURE_LIBRARY):
        for call in (
            lambda: server.lookup_color(query),
            lambda: server.search_parts(query, limit),
        ):
            try:
                assert isinstance(call(), dict)
            except ToolError as exc:
                assert (query, limit) != ("red", 5)
                assert str(exc)


# ---------------------------------------------------------------- setup_cli

# Zip member names: plain, nested, directory entries, and every escape a
# downloaded archive could try (`..`, absolute, past NAME_MAX).
_MEMBER = st.one_of(
    st.sampled_from(
        [
            "ldraw/",
            "ldraw/parts/",
            "ldraw/parts/3001.dat",
            "ldraw/p/stud.dat",
            "ldraw/../escape.txt",
            "../escape.txt",
            "/abs.txt",
            "ldraw/parts",
            "addon-1.0/__init__.py",
            "addon-1.0/loadldraw/loadldraw.py",
            "x__init__.py",
            "addon-1.0/../../escape.txt",
            "ldraw/" + "n" * 300,
            ".",
            "ldraw/./parts/a.dat",
        ]
    ),
    st.from_regex(r"[a-z.]{1,6}(/[a-z._]{1,6}){0,3}/?", fullmatch=True),
)


def _zip(names: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, "" if name.endswith("/") else "0 data")
    return buf.getvalue()


def _serve(payload_for):
    def urlopen(req, *args, **kwargs):
        return io.BytesIO(payload_for(str(getattr(req, "full_url", req))))

    return mock.patch.object(setup_cli.urllib.request, "urlopen", urlopen)


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


# Where the installer is pointed: a new folder, one that exists, one that is a
# file, one under a file, and one holding a symlink loop where each installer
# writes (before Python 3.13, Path.resolve() raised RuntimeError on it).
_DEST = st.sampled_from(["new", "exists", "is-a-file", "is-a-file/under", "loops"])


def _make_dest(sandbox: Path, kind: str) -> Path:
    (sandbox / "exists").mkdir()
    (sandbox / "is-a-file").write_text("x")
    (sandbox / "loops").mkdir()
    for name in ("parts", "io_scene_importldraw"):
        os.symlink(name, sandbox / "loops" / name)
    return sandbox / kind


@fuzz(120)
@given(st.lists(_MEMBER, max_size=6, unique=True), _DEST, st.booleans())
@example(["ldraw/", "ldraw/parts/", "ldraw/parts/3001.dat"], "new", False)
@example(["ldraw/", "ldraw/parts/", "ldraw/parts/3001.dat"], "loops", False)
def test_install_ldraw_library_installs_or_returns_false_inside_its_folder(
    members, dest_kind, force
):
    with tempfile.TemporaryDirectory() as td:
        sandbox = Path(td) / "sandbox"
        sandbox.mkdir()
        dest = _make_dest(sandbox, dest_kind)
        before = _tree(sandbox)
        with (
            _serve(lambda url: _zip(members)),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            ok = setup_cli.install_ldraw_library(dest, force=force)
        assert isinstance(ok, bool)
        if ok:
            assert (dest / "parts").is_dir()
        if (members, dest_kind) == (
            ["ldraw/", "ldraw/parts/", "ldraw/parts/3001.dat"],
            "new",
        ):
            assert ok and (dest / "parts" / "3001.dat").read_text() == "0 data"
        # Nothing new outside the destination. (An archive refused partway
        # can leave what it wrote before the refusal; that is inside `dest`.)
        assert not (Path(td) / "escape.txt").exists()
        new = {sandbox / p for p in _tree(sandbox) - before}
        assert all(p == dest or p.is_relative_to(dest) for p in new)
        assert (sandbox / "is-a-file").read_text() == "x"


_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=10),
    lambda inner: (
        st.lists(inner, max_size=3)
        | st.dictionaries(
            st.sampled_from(["assets", "name", "browser_download_url", "zipball_url"]),
            inner,
            max_size=3,
        )
    ),
    max_leaves=8,
)
GOOD_RELEASE = {
    "assets": [{"name": "a.zip", "browser_download_url": "https://x/a.zip"}]
}
GOOD_ADDON = ["addon-1.0/__init__.py", "addon-1.0/loadldraw/loadldraw.py"]
_RELEASE = st.one_of(
    _JSON,
    st.builds(
        lambda name, url: {"assets": [{"name": name, "browser_download_url": url}]},
        st.sampled_from(["a.zip", "a.tar", "", "zip"]),
        st.sampled_from(["https://x/a.zip", "http://x/a.zip", "ftp://x", ""]),
    ),
)


@fuzz(120)
@given(_RELEASE, st.lists(_MEMBER, max_size=6, unique=True), _DEST, st.booleans())
@example(GOOD_RELEASE, GOOD_ADDON, "exists", False)
@example(GOOD_RELEASE, GOOD_ADDON, "loops", False)
def test_install_importldraw_addon_installs_or_returns_false_inside_its_folder(
    release, members, dest_kind, force
):
    def payload(url):
        if url == setup_cli.IMPORTLDRAW_LATEST_API:
            return json.dumps(release).encode()
        return _zip(members)

    with tempfile.TemporaryDirectory() as td:
        sandbox = Path(td) / "sandbox"
        sandbox.mkdir()
        dest = _make_dest(sandbox, dest_kind)
        with _serve(payload), contextlib.redirect_stdout(io.StringIO()):
            ok = setup_cli.install_importldraw_addon([dest], force=force)
        assert isinstance(ok, bool)
        if ok:
            assert (dest / "io_scene_importldraw").is_dir()
        if (release, members, dest_kind) == (GOOD_RELEASE, GOOD_ADDON, "exists"):
            assert ok
            assert (
                dest / "io_scene_importldraw" / "loadldraw" / "loadldraw.py"
            ).is_file()
        assert not (Path(td) / "escape.txt").exists()
        assert not (sandbox / "escape.txt").exists()


# `~` alone and `~/...` expand to HOME, which is pointed at the sandbox; a
# `~name` is always a user that does not exist, so nothing outside the
# sandbox is ever named.
_SETUP_DIR = st.one_of(
    st.from_regex(r"[a-z]{1,8}(/[a-z]{1,8}){0,2}", fullmatch=True).map(
        lambda s: "@/" + s
    ),
    st.from_regex(r"[a-z]{0,8}", fullmatch=True).map(lambda s: "~/" + s),
    st.from_regex(r"[a-z]{1,8}", fullmatch=True).map(lambda s: f"~nosuchuser{s}/lib"),
    st.just("@/is-a-file"),
)


@fuzz(60)
@given(_SETUP_DIR, st.booleans(), st.booleans())
@example("@/lib", False, True)
def test_setup_main_installs_or_exits_with_a_message_for_any_folder(
    where, via_env, online
):
    """Online, a folder that can be made gets the library and setup returns;
    offline it exits 1 with the manual steps; a folder that cannot be made
    exits 1 either way; an unknown `~user` is an argument error (exit 2)."""
    with tempfile.TemporaryDirectory() as td:
        sandbox = Path(td)
        (sandbox / "is-a-file").write_text("x")
        target = where.replace("@", str(sandbox), 1)
        argv = ["ldraw-mcp-setup", "--skip-addon"]
        env = {"HOME": str(sandbox)}
        if via_env:
            env["LDRAW_LIBRARY_PATH"] = target
        else:
            argv += ["--ldraw-dir", target]
        library = _zip(["ldraw/parts/3001.dat"])
        network = (
            _serve(lambda url: library)
            if online
            else mock.patch.object(
                setup_cli.urllib.request, "urlopen", side_effect=OSError("offline")
            )
        )
        out, err = io.StringIO(), io.StringIO()
        with (
            mock.patch.dict(os.environ, env),
            mock.patch.object(sys, "argv", argv),
            network,
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                setup_cli.main()
            except SystemExit as exc:
                code = exc.code
            else:
                code = 0
        if where.startswith("~nosuchuser"):
            # an argument error, from argparse, before anything is attempted
            assert code == 2 and out.getvalue() == ""
            assert "names no home folder" in err.getvalue()
        elif online and where != "@/is-a-file":
            assert code == 0, out.getvalue()
            installed = Path(os.path.expanduser(target.replace("~", str(sandbox), 1)))
            assert (installed / "parts" / "3001.dat").is_file()
            assert out.getvalue().startswith("[ldraw] downloading")
        else:
            assert code == 1
            assert out.getvalue().endswith(
                "Setup finished with warnings — see messages above for manual steps.\n"
            )
