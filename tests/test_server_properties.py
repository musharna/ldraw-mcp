"""Property tests of ``ldraw_mcp.server``'s own invariants (review 2026-12-15).

``test_fuzz_properties.py`` fuzzes each tool for "answers or refuses". These
pin what an answer and a refusal must be, for any input:

- ``_parse_azimuths`` returns every azimuth float() reads, in order, or names
  the first one it cannot read;
- ``_surfaces_refusals`` turns exactly the anticipated refusals into a
  ToolError with the same text and the original as its cause, and lets
  anything else (a bug) out untouched;
- ``render_ldraw_text`` hands the renderer the caller's text as UTF-8 bytes,
  and leaves no file behind whether it renders or refuses;
- ``check_renderer`` answers in four lines for any outcome of its lookups,
  each piece on its own line, and asks ``is_available`` only when neither
  lookup refused;
- ``bill_of_materials`` takes exactly one of ``path`` and ``ldr`` and passes
  the one given to the counter, with the library it found;
- ``main`` serves the server over stdio, driven here by a real client
  against a real ``python -m ldraw_mcp.server`` process.

Each property has a valid input as an explicit example that must succeed, so
a function that refused everything could not pass.
"""

import asyncio
import errno
import os
import sys
import tempfile
from pathlib import Path

import pytest
from addon_report import ADDON_LINE
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server.mcpserver.exceptions import ToolError

from ldraw_mcp import bom as ldraw_bom
from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server


def fuzz(examples: int):
    """Same examples on every run; no deadline, since a slow CI host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )


def _floats_or_error(items: list[str]) -> list[float] | str:
    """The oracle: float() of each item, or the first item it rejects."""
    out = []
    for item in items:
        try:
            out.append(float(item))
        except ValueError:
            return item
    return out


# ------------------------------------------------------------ _parse_azimuths

_NUMBER = st.one_of(
    st.integers(-(10**6), 10**6).map(str),
    st.floats(allow_nan=False).map(repr),
    st.floats(allow_nan=False).map(lambda f: f" {f!r}\t"),
)
_ITEM = st.one_of(_NUMBER, st.text(max_size=6))


@fuzz(300)
@given(st.lists(_ITEM, min_size=1, max_size=10))
@example(["-60", "120"])
@example(["-60", "", "120"])
def test_parse_azimuths_reads_every_number_or_names_the_first_that_is_not(items):
    # An item holding a comma would split into two; the oracle sees the split.
    items = ",".join(items).split(",")
    expected = _floats_or_error(items)
    try:
        parsed = server._parse_azimuths(",".join(items))
    except ValueError as exc:
        assert isinstance(expected, str), (items, exc)
        assert items != ["-60", "120"]
        assert str(exc) == (
            f"azimuth {expected[:200]!r} is not a number of degrees; give "
            "azimuths as comma-separated degrees, e.g. '-60,120'"
        )
        assert exc.__cause__ is None and exc.__suppress_context__
        return
    assert not isinstance(expected, str), (items, parsed)
    assert len(parsed) == len(items)
    # nan != nan, so compare by repr; float("nan") from text is still nan.
    assert [repr(a) for a in parsed] == [repr(e) for e in expected]


@pytest.mark.parametrize(
    ("azimuths", "parsed"),
    [
        ("-60,120", [-60.0, 120.0]),
        ("0", [0.0]),
        (" 45 ,\t90\n", [45.0, 90.0]),
        ("1e2,-1.5e-3", [100.0, -0.0015]),
        ("inf,-inf", [float("inf"), float("-inf")]),  # check_render_request refuses
    ],
)
def test_parse_azimuths_table_of_accepted_spellings(azimuths, parsed):
    assert server._parse_azimuths(azimuths) == parsed


@pytest.mark.parametrize(
    ("azimuths", "named"),
    [
        ("", ""),
        (",", ""),
        ("60,,", ""),
        ("ten", "ten"),
        ("6O", "6O"),
        ("1,2,x", "x"),
    ],
)
def test_parse_azimuths_table_of_refusals(azimuths, named):
    with pytest.raises(ValueError) as refused:
        server._parse_azimuths(azimuths)
    assert str(refused.value) == (
        f"azimuth {named!r} is not a number of degrees; give azimuths as "
        "comma-separated degrees, e.g. '-60,120'"
    )
    assert server._parse_azimuths("-60,120") == [-60.0, 120.0]


def test_parse_azimuths_cuts_a_long_item_to_200_characters():
    with pytest.raises(ValueError) as refused:
        server._parse_azimuths("1," + "y" * 5000)
    assert str(refused.value).startswith(f"azimuth {'y' * 200!r} is not")
    assert repr("y" * 200) != repr("y" * 201)


# --------------------------------------------------------- _surfaces_refusals

_REFUSAL_TYPES = [
    ldraw_render.LDrawRenderError,
    ldraw_bom.LDrawModelError,
    OSError,
    FileNotFoundError,
    PermissionError,
    IsADirectoryError,
    ValueError,
    UnicodeError,
]
_BUG_TYPES = [TypeError, AttributeError, KeyError, RuntimeError, ZeroDivisionError]


@fuzz(150)
@given(
    st.sampled_from(_REFUSAL_TYPES + _BUG_TYPES),
    st.text(min_size=1, max_size=40),
    st.integers(),
)
@example(None, "unused", 7)
def test_surfaces_refusals_converts_exactly_the_refusals(kind, message, value):
    raised = None if kind is None else kind(message)

    @server._surfaces_refusals
    def tool(x):
        """doc"""
        if raised is not None:
            raise raised
        return x

    assert tool.__name__ == "tool" and tool.__doc__ == "doc"
    if raised is None:
        assert tool(value) == value
        return
    if kind in _REFUSAL_TYPES:
        with pytest.raises(ToolError) as caught:
            tool(value)
        assert str(caught.value) == str(raised)
        assert caught.value.__cause__ is raised
    else:
        with pytest.raises(kind) as caught:
            tool(value)
        assert caught.value is raised


# ---------------------------------------------------- render_ldraw_text bytes

_SURROGATE_FREE = st.text(
    alphabet=st.characters(blacklist_categories=["Cs"]), max_size=200
)


@fuzz(150)
@given(st.one_of(_SURROGATE_FREE, st.text(max_size=40)))
@example("0 Name: café 日本\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
def test_render_ldraw_text_hands_over_utf8_and_leaves_nothing_behind(ldr):
    seen = []

    def fake_render(ldr_path, azimuths, resolution, samples):
        path = Path(ldr_path)
        seen.append((path, path.read_bytes()))
        return ["rendered"]

    original = server._render
    server._render = fake_render
    try:
        try:
            encoded, why = ldr.encode("utf-8"), None
        except UnicodeEncodeError as exc:
            encoded, why = None, str(exc)
        try:
            assert server.render_ldraw_text(ldr) == ["rendered"]
        except ToolError as exc:
            assert encoded is None, exc
            assert str(exc) == why
            assert seen == []
            return
    finally:
        server._render = original
    assert encoded is not None
    ((path, raw),) = seen
    assert path.name == "model.ldr"
    # Text mode writes os.linesep for "\n"; on POSIX that is "\n" itself.
    assert raw == ldr.replace("\n", os.linesep).encode("utf-8")
    assert not path.parent.exists()


def test_render_ldraw_text_removes_its_folder_when_the_render_refuses(monkeypatch):
    folders = []

    def refusing(ldr_path, azimuths, resolution, samples):
        folders.append(Path(ldr_path).parent)
        raise ldraw_render.LDrawRenderError("blender render timed out after 600s")

    monkeypatch.setattr(server, "_render", refusing)
    with pytest.raises(ToolError) as refused:
        server.render_ldraw_text("0 x\n")
    assert str(refused.value) == "blender render timed out after 600s"
    (folder,) = folders
    assert not folder.exists()

    monkeypatch.setattr(server, "_render", lambda *a: ["ok"])
    assert server.render_ldraw_text("0 x\n") == ["ok"]


def test_render_returns_the_picture_and_removes_its_output_folder(monkeypatch):
    """_render's own temporary folder (the PNG's) is gone afterwards too, on
    success and on refusal."""
    outs = []
    missing = [(), ("a.dat",), ("a.dat", "b.dat")]

    def fake_report(ldr_path, out, azimuths, resolution, samples):
        outs.append(Path(out))
        if azimuths == [13.0]:
            raise ldraw_render.LDrawRenderError("refused")
        Path(out).write_bytes(b"\x89PNG one")
        return ldraw_render.RenderResult(out, missing[int(azimuths[0])])

    monkeypatch.setattr(ldraw_render, "render_ldraw_report", fake_report)
    # Nothing missing: the picture alone. One or more: the picture and a
    # warning naming each.
    (image,) = server._render("/m.ldr", "0", 64, 1)
    assert image.data == b"\x89PNG one"
    for count in (1, 2):
        image, warning = server._render("/m.ldr", str(count), 64, 1)
        assert image.data == b"\x89PNG one"
        assert warning == server._missing_files_warning(missing[count])
    with pytest.raises(ldraw_render.LDrawRenderError):
        server._render("/m.ldr", "13", 64, 1)
    assert len(outs) == 4
    assert {o.name for o in outs} == {"render.png"}
    assert not any(o.parent.exists() for o in outs)


@fuzz(60)
@given(st.lists(st.text(min_size=1, max_size=12), max_size=6))
@example(["3001.dat"])
def test_missing_files_warning_counts_and_names_every_file(missing):
    text = server._missing_files_warning(tuple(missing))
    assert text == (
        f"WARNING: {len(missing)} file(s) the model references could not be found "
        "in the LDraw library and are missing from this picture: "
        f"{', '.join(missing)}. Check the names; search_parts finds a part "
        "number by its description."
    )


# ------------------------------------------------------------- check_renderer

_OUTCOME = st.one_of(
    st.just(None),
    st.sampled_from(["/opt/blender", "/usr/share/ldraw", "C:\\x y\\b"]),
    # Without line breaks: the real lookups quote the override with !r and an
    # OSError quotes its filename, so a refusal never holds one.
    st.text(
        alphabet=st.characters(blacklist_categories=["Cc", "Cs", "Zl", "Zp"]),
        min_size=1,
        max_size=20,
    ).map(lambda m: ldraw_render.LDrawRenderError(m)),
    st.sampled_from([errno.EACCES, errno.ENAMETOOLONG, errno.ELOOP]).map(
        lambda e: OSError(e, os.strerror(e), "/some/path")
    ),
)


def _line(outcome, missing: str) -> str:
    if isinstance(outcome, Exception):
        return f"REFUSED: {outcome}"
    return str(outcome) if outcome is not None else missing


@fuzz(200)
@given(_OUTCOME, _OUTCOME, st.booleans())
@example("/opt/blender", "/usr/share/ldraw", True)
def test_check_renderer_reports_each_lookup_on_its_own_line(blender, library, avail):
    asked = []

    def lookup(outcome):
        def go():
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        return go

    def is_available():
        asked.append(True)
        return avail

    patches = {
        "find_blender": lookup(blender),
        "ldraw_library_dir": lookup(library),
        "is_available": is_available,
    }
    saved = {name: getattr(ldraw_render, name) for name in patches}
    for name, fn in patches.items():
        setattr(ldraw_render, name, fn)
    try:
        report = server.check_renderer()
    finally:
        for name, fn in saved.items():
            setattr(ldraw_render, name, fn)

    refused = isinstance(blender, Exception) or isinstance(library, Exception)
    assert report.split("\n") == [
        "blender: "
        + _line(blender, "NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)"),
        "ldraw library: "
        + _line(library, "NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)"),
        ADDON_LINE,
        f"available: {False if refused else avail}",
    ]
    assert asked == ([] if refused else [True])


# ---------------------------------------------------------- bill_of_materials

_SOURCE = st.sampled_from(["", "@file", "@dir", "@missing"])
_TEXT = st.sampled_from(["", "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n", " "])


@fuzz(60)
@given(_SOURCE, _TEXT)
@example("@file", "")
@example("", "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n")
def test_bill_of_materials_takes_exactly_one_source(source, ldr):
    calls = []

    def counter(**kwargs):
        calls.append(kwargs)
        return {"rows": []}

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        (root / "model.ldr").write_text("0 m\n")
        (root / "folder").mkdir()
        path = {
            "": "",
            "@file": str(root / "model.ldr"),
            "@dir": str(root / "folder"),
            "@missing": str(root / "gone.ldr"),
        }[source]
        library = root / "lib"
        originals = (ldraw_bom.bill_of_materials, ldraw_render.ldraw_library_dir)
        ldraw_bom.bill_of_materials = counter
        ldraw_render.ldraw_library_dir = lambda: library
        try:
            try:
                result = server.bill_of_materials(path=path, ldr=ldr)
            except ToolError as exc:
                result, message = None, str(exc)
        finally:
            ldraw_bom.bill_of_materials, ldraw_render.ldraw_library_dir = originals

        if bool(path) == bool(ldr):
            assert message == "give exactly one of `path` and `ldr`"
            assert calls == []
        elif source == "@missing":
            assert message == f"no such LDraw file: {root / 'gone.ldr'}"
            assert calls == []
        elif source == "@dir":
            assert message == f"not a file: {root / 'folder'}"
            assert calls == []
        elif path:
            assert result == {"rows": []}
            assert calls == [{"path": root / "model.ldr", "library": library}]
        else:
            assert result == {"rows": []}
            assert calls == [{"text": ldr, "library": library}]


# ---------------------------------------------------------------------- main


def test_main_runs_the_server(monkeypatch):
    # main() reads its arguments; pytest's own would be refused.
    monkeypatch.setattr("sys.argv", ["ldraw-mcp"])
    runs = []
    monkeypatch.setattr(server.mcp, "run", lambda *a, **k: runs.append((a, k)))
    assert server.main() is None
    assert runs == [((), {})]


def test_the_module_serves_every_tool_over_stdio(tmp_path):
    """Real execution at the process boundary: `python -m ldraw_mcp.server`
    started by a real stdio client, which lists the tools and calls one that
    needs no Blender. Beside it, a refusal crosses the pipe as a tool error."""
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True)
    (library / "LDConfig.ldr").write_text(
        "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n", encoding="utf-8"
    )
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "LDRAW_LIBRARY_PATH": str(library),
        "LDRAW_MCP_DISABLE": "1",
    }
    params = StdioServerParameters(
        command=sys.executable, args=["-m", "ldraw_mcp.server"], env=env, cwd=tmp_path
    )

    async def go():
        async with Client(params) as client:
            tools = sorted(t.name for t in (await client.list_tools()).tools)
            found = await client.call_tool("lookup_color", {"query": "4"})
            refused = await client.call_tool(
                "render_ldraw_file", {"path": str(tmp_path / "gone.ldr")}
            )
            return tools, found, refused

    tools, found, refused = asyncio.run(go())
    assert tools == [
        "bill_of_materials",
        "check_renderer",
        "lookup_color",
        "render_ldraw_file",
        "render_ldraw_text",
        "search_parts",
    ]
    assert not found.is_error
    assert found.structured_content["matches"][0]["name"] == "Red"
    assert refused.is_error
    assert "".join(b.text for b in refused.content) == (
        "Error executing tool render_ldraw_file: no such LDraw file: "
        f"{tmp_path / 'gone.ldr'}"
    )
