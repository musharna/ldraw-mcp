"""Work-count audit, 2026-12-15: the hot paths, bounded by the work they do.

Every bound here is a COUNT of work - calls, files read, folders listed,
processes started, downloads, comparisons - never a wall-clock time, which
cannot tell a slow host from a broken test. Each test drives a valid case
beside its bound (the positive control) and compares results whole.

Hot paths covered:

- the parts list (`bom.bill_of_materials`): sub-model expansion, sibling
  files read from disk, part headers and colours read from the library;
- `bom.search_parts` and `bom.lookup_colour`: the folder scan, the header
  cache and the LDConfig cache, and refusals that must come before them;
- the renderer: Blender processes started (a real executable, run by the real
  `subprocess.run`, through a real MCP client) and view files opened;
- `blender_script.watch_file_lookups`: the hook ImportLDraw calls once per
  file it looks up, driven in-process against `tests/blender_fake.py`;
- `ldraw-mcp-setup`: downloads made, against a fake `urlopen` (nothing
  leaves the process) and addons folders under tmp_path (no real Blender).

Tests marked xfail(strict=True) reproduce a bug found by this audit: they fail
on today's code for the reason in the marker, and turn the suite red the day
the bug is fixed, so the marker is removed with the fix.
"""

import asyncio
import base64
import io
import json
import os
import shutil
import sys
import zipfile
from collections import Counter
from pathlib import Path

import blender_fake
import pytest
from mcp.client import Client
from xfail_controls import control, require

from ldraw_mcp import bom, server, setup_cli

DATA = Path(__file__).resolve().parent / "data"
VIEW = DATA / "good_render.png"


def _line(colour, name):
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _write(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def _rows(result) -> dict:
    return {(r["part"], r["color_code"]): r["quantity"] for r in result["rows"]}


def _spy(monkeypatch, owner, name):
    """Replace `owner.name` with a pass-through that records each call's args."""
    real = getattr(owner, name)
    calls = []

    def spy(*args, **kwargs):
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, spy)
    return calls


# --------------------------------------------------------------------------
# the parts list: sub-models
# --------------------------------------------------------------------------


def test_a_submodel_tree_is_counted_once_per_section_however_many_paths_reach_it(
    monkeypatch,
):
    """Eighteen sections, each referencing the next twice: 2**18 paths reach
    the part at the bottom. Memoised, each section's references are resolved
    once (2 x 18 + 1) and each section is entered once per reference to it;
    without the memo both are 2**19. Seen to fail with `_memo` never read."""
    depth = 18
    text = []
    for i in range(depth):
        text += [
            f"0 FILE s{i}.ldr",
            _line(16, f"s{i + 1}.ldr"),
            _line(16, f"s{i + 1}.ldr"),
        ]
    text += [f"0 FILE s{depth}.ldr", _line(16, "3001.dat")]
    resolved = _spy(monkeypatch, bom._Model, "_resolve")
    entered = _spy(monkeypatch, bom._Model, "_count")

    result = bom.bill_of_materials(text="\n".join(text))

    assert len(resolved) <= 2 * depth + 1
    assert len(entered) <= 2 * depth + 1
    # Positive control: every path still counts.
    assert result["model"] == "s0.ldr"
    assert result["total_parts"] == 2**depth
    assert _rows(result) == {("3001.dat", 16): 2**depth}


def test_each_sibling_file_is_read_once_however_many_references_reach_it(
    monkeypatch, tmp_path
):
    """Sibling files on disk in the same shape: main.ldr references a0.ldr
    three times, each a<i>.ldr references a<i+1>.ldr twice. Each file is read
    (and stat-checked against the size limit) exactly once; the folder is
    listed once. Seen to fail with `_loaded_siblings` never read (every
    reference re-reads its file)."""
    levels = 10
    main = _write(tmp_path / "main.ldr", *[_line(4, "a0.ldr")] * 3)
    for i in range(levels):
        _write(
            tmp_path / f"a{i}.ldr",
            _line(16, f"a{i + 1}.ldr"),
            _line(16, f"A{i + 1}.LDR"),
        )
    _write(tmp_path / f"a{levels}.ldr", _line(16, "3001.dat"), _line(1, "3002.dat"))

    read = _spy(monkeypatch, bom, "_read_model")
    checked = _spy(monkeypatch, bom, "check_model_file")
    listed = _spy(monkeypatch, Path, "iterdir")

    result = bom.bill_of_materials(path=main)

    files = [main, *(tmp_path / f"a{i}.ldr" for i in range(levels + 1))]
    assert [Path(os.path.realpath(p)) for (p,) in read] == [
        Path(os.path.realpath(f)) for f in files
    ]
    assert len(checked) == len(files)
    assert listed == [(tmp_path.resolve(),)]
    # Positive control: 3 x 2**10 instances of each part, colour 16 inherited.
    assert _rows(result) == {
        ("3001.dat", 4): 3 * 2**levels,
        ("3002.dat", 1): 3 * 2**levels,
    }


@pytest.mark.xfail(
    strict=True,
    reason="bom._Model._count merges a sub-model's whole Counter once per "
    "reference line, so R references to a sub-model of K parts cost R x K "
    "(quadratic in model size), not lines + K",
)
def test_many_references_to_a_wide_submodel_cost_work_linear_in_lines(monkeypatch):
    """The module promises "quantities are summed per sub-model and multiplied
    up, never expanded instance by instance". A sub-model of K distinct parts
    referenced by R lines of one colour is K + R lines of input; a merge per
    line writes R x K counter entries. Counted here as writes into the
    Counters the count builds: at most two per input line is linear.
    MEASURED on today's code (inline text, no library): R = K = 1,000 (72 KiB)
    0.18 s, 2,000 (145 KiB) 0.64 s, 4,000 (291 KiB) 2.7 s; a 32 MiB model at
    this rate runs for hours, and the parts list has no timeout."""
    refs, width = 200, 50
    text = "\n".join(
        [
            "0 FILE main.ldr",
            *[_line(4, "wide.ldr")] * refs,
            "0 FILE wide.ldr",
            *(_line(16, f"p{i}.dat") for i in range(width)),
        ]
    )
    writes = [0]

    class CountingCounter(Counter):
        def __setitem__(self, key, value):
            writes[0] += 1
            super().__setitem__(key, value)

    monkeypatch.setattr(bom, "Counter", CountingCounter)

    result = bom.bill_of_materials(text=text)

    # Positive control first, so it is checked on today's code too.
    assert result["total_parts"] == refs * width
    assert _rows(result) == {(f"p{i}.dat", 4): refs for i in range(width)}
    assert writes[0] <= 2 * (refs + width)


def test_parts_are_never_looked_up_on_disk_and_inline_text_touches_no_folder(
    monkeypatch, tmp_path
):
    """Only a `.ldr`/`.mpd` name can be a sibling, and only for a model read
    from disk. 300 `.dat` references beside 50 files list no folder and read no
    other file; 300 `.ldr` references in inline text list nothing either."""
    for i in range(50):
        _write(tmp_path / f"f{i}.dat", "0 filler")
    dats = [f"p{i}.dat" for i in range(300)]
    main = _write(tmp_path / "main.ldr", *(_line(4, n) for n in dats))
    listed = _spy(monkeypatch, Path, "iterdir")
    read = _spy(monkeypatch, bom, "_read_model")

    on_disk = bom.bill_of_materials(path=main)
    inline = bom.bill_of_materials(
        text="\n".join(_line(2, f"m{i}.ldr") for i in range(300))
    )

    assert listed == []
    assert read == [(main,)]
    assert _rows(on_disk) == {(n, 4): 1 for n in dats}
    assert _rows(inline) == {(f"m{i}.ldr", 2): 1 for i in range(300)}

    # Positive control, same folder: one `.ldr` name lists it, once, and the
    # sibling's part is counted.
    _write(tmp_path / "sub.ldr", _line(16, "3001.dat"))
    _write(main, *(_line(4, n) for n in dats), _line(1, "sub.ldr"), _line(2, "SUB.ldr"))
    result = bom.bill_of_materials(path=main)
    assert listed == [(tmp_path.resolve(),)]
    assert _rows(result) == {
        **{(n, 4): 1 for n in dats},
        ("3001.dat", 1): 1,
        ("3001.dat", 2): 1,
    }


# --------------------------------------------------------------------------
# the parts list and lookups: the library
# --------------------------------------------------------------------------


@pytest.fixture
def library(tmp_path):
    lib = tmp_path / "ldraw"
    _write(lib / "parts" / "3001.dat", "0 Brick  2 x  4", "0 Name: 3001.dat")
    _write(lib / "parts" / "3002.dat", "0 Brick  2 x  3")
    _write(
        lib / "LDConfig.ldr",
        "0 !COLOUR Blue CODE 1 VALUE #0055BF EDGE #333333",
        "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333",
    )
    bom._colours_cached.cache_clear()
    yield lib
    bom._colours_cached.cache_clear()


@pytest.mark.xfail(
    strict=True,
    reason="bom.bill_of_materials calls part_description once per (part, "
    "colour) row, so a part in N colours has its library file probed and its "
    "header opened N times instead of once",
)
def test_a_parts_header_is_read_once_per_part_not_once_per_colour(monkeypatch, library):
    """Rows are part x colour, but a description belongs to the part. A model
    of one part in 40 direct colours opened that part's file 40 times;
    MEASURED on today's code, 200,000 colours of one part (8.6 MiB of model)
    took 0.67 s without a library and 3.7 s with one, almost all of it
    re-reading the same first line. Counted here: header reads, and existence
    probes under parts/, each at most once per distinct part."""
    colours = [0x2000000 + i for i in range(40)]
    text = "\n".join(
        [
            *(_line(c, "3001.dat") for c in colours),
            *(_line(c, "3002.dat") for c in (1, 4, 0x2ABCDEF)),
            *(_line(c, "9999.dat") for c in (1, 4, 7, 0x2000001, 0x2000002)),
        ]
    )
    headers = _spy(monkeypatch, bom, "_header_description")
    real_is_file = Path.is_file
    probed = []

    def is_file(self, *args, **kwargs):
        if self.parent.name == "parts":
            probed.append(self.name)
        return real_is_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "is_file", is_file)

    result = bom.bill_of_materials(text=text, library=library)

    # Positive control first, so it is checked on today's code too.
    described = {
        (r["part"], r["color_code"]): (r["description"], r["in_library"])
        for r in result["rows"]
    }
    assert described == {
        **{("3001.dat", c): ("Brick  2 x  4", True) for c in colours},
        ("3002.dat", 1): ("Brick  2 x  3", True),
        ("3002.dat", 4): ("Brick  2 x  3", True),
        ("3002.dat", 0x2ABCDEF): ("Brick  2 x  3", True),
        **{("9999.dat", c): (None, False) for c in (1, 4, 7, 0x2000001, 0x2000002)},
    }
    assert result["parts_not_in_library"] == ["9999.dat"]
    assert result["unknown_color_codes"] == [7]
    assert len(headers) <= 2
    assert len(probed) <= 3


def test_ldconfig_is_parsed_once_for_every_query_until_it_changes(monkeypatch, library):
    """Every parts list and colour lookup needs LDConfig.ldr; it is parsed once
    per (file, mtime) and reused. A refused lookup reads nothing. Seen to fail
    with `_colours_cached` undecorated (one parse per query)."""
    parsed = _spy(monkeypatch, bom, "parse_ldconfig")
    model = _line(4, "3001.dat")

    for _ in range(3):
        assert (
            bom.bill_of_materials(text=model, library=library)["rows"][0]["color_name"]
            == "Red"
        )
        assert bom.lookup_colour("blue", library)["matches"][0]["code"] == 1
    assert len(parsed) == 1

    for blank in ("", "   "):
        with pytest.raises(ValueError) as info:
            bom.lookup_colour(blank, library)
        assert str(info.value) == "empty colour query; give a code or part of a name"
    assert len(parsed) == 1

    # Positive control: a rewritten file (new mtime) is parsed once more, and
    # its answer is the new one.
    config = library / "LDConfig.ldr"
    _write(config, "0 !COLOUR Dark_Red CODE 4 VALUE #720E0F EDGE #333333")
    stamp = config.stat().st_mtime_ns + 10**9
    os.utime(config, ns=(stamp, stamp))
    for _ in range(3):
        assert bom.lookup_colour("4", library)["matches"][0]["name"] == "Dark_Red"
    assert len(parsed) == 2


def test_a_part_search_scans_the_folder_once_and_a_refused_search_not_at_all(
    monkeypatch, library
):
    """One `os.scandir` per search, each header read once across searches
    (cached by mtime and size), and a refused query or limit refused before
    the folder is touched. Seen to fail with the header cache never read."""
    parts = library / "parts"
    for i in range(20):
        _write(parts / f"x{i:02d}.dat", f"0 Plate  1 x {i}")
    monkeypatch.setattr(bom, "_HEADER_CACHE", {})
    scans = _spy(monkeypatch, bom.os, "scandir")
    headers = _spy(monkeypatch, bom, "_header_description")

    refusals = {
        ("", 50): "empty part query; give one or more words from a description",
        ("  \t", 50): "empty part query; give one or more words from a description",
        ("plate", 0): "limit must be between 1 and 200, got 0",
        ("plate", 201): "limit must be between 1 and 200, got 201",
        ("plate", 2.5): "limit must be an integer, got 2.5",
        ("plate", True): "limit must be an integer, got True",
    }
    for (query, limit), message in refusals.items():
        with pytest.raises(ValueError) as info:
            bom.search_parts(query, library, limit)
        assert str(info.value) == message
    assert scans == [] and headers == []

    # Positive control: three searches, three scans, 22 headers read once.
    for _ in range(3):
        result = bom.search_parts("plate  1 x 1", library, 2)
        assert result == {
            "query": "plate  1 x 1",
            "total_matches": 11,  # x01 and x10..x19
            "truncated": True,
            "parts": [
                {"part": "x01.dat", "description": "Plate  1 x 1"},
                {"part": "x10.dat", "description": "Plate  1 x 10"},
            ],
        }
    assert scans == [(parts,)] * 3
    assert sorted(Path(p).name for (p,) in headers) == sorted(
        p.name for p in parts.iterdir()
    )


# --------------------------------------------------------------------------
# the renderer: Blender processes and view files
# --------------------------------------------------------------------------

STAND_IN = """\
import shutil, sys
from pathlib import Path

me = Path(sys.argv[0])
with open(me.with_suffix(".ran"), "a") as ran:
    ran.write("ran\\n")
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(me.with_suffix(".png"), f"{out}_{i}.png")
print('LDRAW_MCP_REPORT {"missing": [], "refused": []}', flush=True)
"""


def _call(tool: str, args: dict):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(tool, args)

    return asyncio.run(go())


def test_a_render_starts_blender_once_and_a_refused_request_starts_nothing(
    monkeypatch, tmp_path
):
    """A real executable stands in for Blender and counts its runs; the tools
    are called through a real MCP client. A render is one process however many
    views it has, and each view file is opened at most twice (blank check,
    stitch). Every refusal the server can make before Blender - bounds, the
    budget, an azimuth that is not finite, a model that is not a regular file -
    starts no process. Seen to fail with `check_render_request` moved after
    `subprocess.run`."""
    blender = tmp_path / "bin" / "blender"
    blender.parent.mkdir()
    blender.write_text(f"#!{sys.executable}\n" + STAND_IN)
    blender.chmod(0o755)
    shutil.copyfile(VIEW, blender.with_suffix(".png"))
    ran = blender.with_suffix(".ran")

    def runs():
        return len(ran.read_text().splitlines()) if ran.exists() else 0

    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(DATA / "ldraw"))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    pipe = tmp_path / "model.ldr"
    os.mkfifo(pipe)

    refused = [
        ("render_ldraw_text", {"ldr": _line(4, "3001.dat"), "resolution": 31}),
        (
            "render_ldraw_text",
            {"ldr": _line(4, "3001.dat"), "azimuths": "0,1,2,3,4,5,6,7,8"},
        ),
        ("render_ldraw_text", {"ldr": _line(4, "3001.dat"), "azimuths": "0,nan"}),
        (
            "render_ldraw_text",
            {"ldr": _line(4, "3001.dat"), "resolution": 2048, "samples": 1024},
        ),
        ("render_ldraw_file", {"path": str(pipe)}),
    ]
    messages = [
        "resolution 31 is outside 32..2048",
        "9 azimuths given; between 1 and 8 views are rendered",
        "azimuth nan is not a finite number of degrees",
        (
            "resolution^2 x samples x views = 8589934592 is over the render budget "
            "of 134217728; lower one of them"
        ),
        f"{pipe} is not a regular file; refusing to read it",
    ]
    for (tool, args), message in zip(refused, messages, strict=True):
        result = _call(tool, args)
        assert result.is_error
        assert [b.text for b in result.content] == [
            f"Error executing tool {tool}: {message}"
        ]
    assert runs() == 0

    # Positive control: three views, one process, each view opened <= twice.
    from PIL import Image

    opened = _spy(monkeypatch, Image, "open")
    result = _call(
        "render_ldraw_text",
        {
            "ldr": _line(4, "3001.dat"),
            "azimuths": "0,90,180",
            "resolution": 64,
            "samples": 1,
        },
    )
    assert not result.is_error
    assert [b.type for b in result.content] == ["image"]
    assert runs() == 1
    assert len(opened) <= 2 * 3
    with Image.open(VIEW) as view:
        width, height = view.size
    with Image.open(io.BytesIO(base64.b64decode(result.content[0].data))) as png:
        assert png.size == (3 * width, height)


# --------------------------------------------------------------------------
# blender_script: the lookup hook, once per file the importer looks for
# --------------------------------------------------------------------------


_COMPARED = [0]


class _CountingName(str):
    """A file name that counts in `_COMPARED` how often it is compared for
    equality."""

    __hash__ = str.__hash__

    def __eq__(self, other):
        _COMPARED[0] += 1
        return str.__eq__(self, other)

    def __ne__(self, other):
        return not self.__eq__(other)

    def __str__(self):
        return self


@pytest.mark.parametrize(
    "which",
    [
        pytest.param(
            "missing",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="blender_script.watch_file_lookups keeps `missing` in a "
                "list and tests `filename not in missing` on every lookup, so N "
                "distinct missing names cost N^2/2 comparisons",
            ),
        ),
        pytest.param(
            "refused",
            marks=pytest.mark.xfail(
                strict=True,
                raises=AssertionError,
                reason="blender_script.watch_file_lookups keeps `refused` in a "
                "list and tests `str(exc) not in refused` on every refusal, so N "
                "distinct refused names cost N^2/2 comparisons",
            ),
        ),
    ],
)
def test_the_lookup_hook_does_work_linear_in_the_names_looked_up(
    monkeypatch, tmp_path, which
):
    """The hook runs inside Blender once per file ImportLDraw looks for, and
    a model may name hundreds of thousands of distinct files. Remembering each
    missing (or refused) name once is a set's job; a list scanned on every
    lookup is quadratic. MEASURED on today's code, in-process: 10,000 distinct
    missing names 0.42 s, 20,000 1.8 s, 40,000 6.5 s, so a 32 MiB model's
    ~600,000 names would spend the render's whole 600 s timeout in this list.
    Counted here: equality comparisons of names (or refusal messages), which
    must not exceed the number of lookups."""
    # Setup is a control, not the bug: a call site out of step with the hook's
    # signature fails the run instead of passing as the quadratic cost.
    with control("load the script and install the lookup hook"):
        script = blender_fake.load(monkeypatch)
        fake = blender_fake.FakeBlender(monkeypatch)
        # The library the fake finds parts in ("/lib/" below), outside the
        # model's folder, as render.py passes it.
        missing, refused = script.watch_file_lookups(fake.addon, str(tmp_path), "/lib")
    distinct, repeats = 300, 100

    if which == "refused":
        rule = script.ldraw_bom

        class Refusal(rule.LDrawModelError):
            def __str__(self):
                return self.args[0]

        def check_reference(name):
            raise Refusal(_CountingName(f"reference {name!r} refused"))

        monkeypatch.setattr(rule, "check_reference", check_reference)
        names = [f"../p{i}.dat" for i in range(distinct)]
    else:
        names = [_CountingName(f"p{i}.dat") for i in range(distinct)]
    lookups = names + names[:repeats]
    _COMPARED[0] = 0

    with control("every lookup through the hook"):
        answers = [fake.FileSystem.locate(n, "/lib/") for n in lookups]
    # Read before any assertion below: comparing the counted lists with `==`
    # calls `_CountingName.__eq__` too (in "refused" for every element, since
    # each refusal message is a new object), which is the test's work, not
    # the hook's.
    hook_comparisons = _COMPARED[0]

    # Positive control first: every name is answered None and listed once, in
    # the order first looked up, under the list it belongs to.
    require(answers == [None] * len(lookups), f"answers {answers[:3]}...")
    if which == "refused":
        require(missing == [], f"missing {missing[:3]}")
        require(
            refused == [f"reference {n!r} refused" for n in names],
            f"refused {refused[:3]}...",
        )
    else:
        require(refused == [], f"refused {refused[:3]}")
        require(missing == names, f"missing {missing[:3]}...")
    # The bug: one comparison per lookup at most.
    assert hook_comparisons <= len(lookups)


# --------------------------------------------------------------------------
# ldraw-mcp-setup: downloads
# --------------------------------------------------------------------------

API = setup_cli.IMPORTLDRAW_LATEST_API
ASSET = (
    "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/importldraw.zip"
)


def _zip(members: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return buf.getvalue()


class _Network:
    """`urlopen`, serving fixed bodies by URL; records each request and each
    read of a response body."""

    def __init__(self, bodies: dict):
        self.bodies, self.requests, self.reads = bodies, [], []

    def urlopen(self, req, timeout):
        url = req if isinstance(req, str) else req.full_url
        self.requests.append(url)
        network = self

        class Response(io.BytesIO):
            def read(self, *args):
                network.reads.append(url)
                return super().read(*args)

        return Response(self.bodies[url])


def test_setup_downloads_the_addon_once_however_many_blender_versions_it_installs_into(
    monkeypatch, tmp_path, capsys
):
    """The release is queried once and the archive downloaded and read once,
    then written into every addons folder; an addon already installed is not
    downloaded again. Seen to fail with the download moved inside the
    per-folder loop."""
    archive = _zip(
        {
            "ImportLDraw-1/__init__.py": "bl_info = {}\n",
            "ImportLDraw-1/loadldraw/loadldraw.py": "# loader\n",
        }
    )
    net = _Network(
        {
            API: json.dumps(
                {"assets": [{"name": "importldraw.zip", "browser_download_url": ASSET}]}
            ).encode(),
            ASSET: archive,
        }
    )
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", net.urlopen)
    dirs = [
        tmp_path / "blender" / v / "scripts" / "addons" for v in ("3.6", "4.1", "4.2")
    ]

    assert setup_cli.install_importldraw_addon(dirs) is True
    assert net.requests == [API, ASSET]
    assert net.reads == [API, ASSET]
    # Positive control: every folder got the whole package.
    for d in dirs:
        package = d / "io_scene_importldraw"
        assert sorted(str(p.relative_to(package)) for p in package.rglob("*")) == [
            "__init__.py",
            "loadldraw",
            "loadldraw/loadldraw.py",
        ]
        assert (package / "loadldraw" / "loadldraw.py").read_text() == "# loader\n"

    # Installed already: no request at all, unless forced (then one of each).
    assert setup_cli.install_importldraw_addon(dirs) is True
    assert net.requests == [API, ASSET]
    assert setup_cli.install_importldraw_addon(dirs, force=True) is True
    assert net.requests == [API, ASSET, API, ASSET]
    capsys.readouterr()


def test_setup_downloads_the_library_once_and_not_at_all_when_it_is_there(
    monkeypatch, tmp_path, capsys
):
    """complete.zip is ~90 MB: one request, one read, and none when parts/ is
    already there (unless forced), or when both steps are skipped."""
    archive = _zip(
        {"ldraw/parts/3001.dat": "0 Brick  2 x  4\n", "ldraw/LDConfig.ldr": "0 c\n"}
    )
    net = _Network({setup_cli.LDRAW_LIBRARY_URL: archive})
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", net.urlopen)
    target = tmp_path / "lib"

    assert setup_cli.install_ldraw_library(target) is True
    assert net.requests == net.reads == [setup_cli.LDRAW_LIBRARY_URL]
    # Positive control: the library is in place, unwrapped from ldraw/.
    assert (target / "parts" / "3001.dat").read_text() == "0 Brick  2 x  4\n"
    assert (target / "LDConfig.ldr").read_text() == "0 c\n"

    assert setup_cli.install_ldraw_library(target) is True
    assert len(net.requests) == 1
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ldraw-mcp-setup",
            "--ldraw-dir",
            str(tmp_path / "other"),
            "--skip-library",
            "--skip-addon",
        ],
    )
    setup_cli.main()
    assert len(net.requests) == 1
    assert not (tmp_path / "other").exists()
    assert setup_cli.install_ldraw_library(target, force=True) is True
    assert net.requests == [setup_cli.LDRAW_LIBRARY_URL] * 2
    capsys.readouterr()
