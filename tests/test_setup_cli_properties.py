"""Property-based tests of `setup_cli`'s main invariants.

`tests/test_fuzz_properties.py` checks that each installer returns a bool and
writes nothing outside its folder. These properties are stronger, and each one
names the invariant a user relies on:

- an install either succeeds with exactly the archive's files in place, or
  fails leaving nothing it created, so the next run's "already present" check
  cannot skip on a partial install;
- `_contained` returns a path inside the root, or refuses;
- `_addon_root_in_zip` names the shallowest folder holding a file called
  exactly `__init__.py`, or None when there is none;
- `_find_addon_asset_url` never raises on any JSON the API could send, and
  returns None or an https URL taken from the release;
- `_log` writes any text to a stream of any common encoding without raising.

Nothing here reaches the network: `urlopen` is a double serving generated
payloads. Every filesystem target is a fresh temporary directory. Runs are
derandomized and bounded, so every host sees the same examples.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest import mock

from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from ldraw_mcp import setup_cli

API = setup_cli.IMPORTLDRAW_LATEST_API


def fuzz(examples: int):
    """Same examples on every run; no deadline, since a slow CI host is not a bug."""
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[HealthCheck.too_slow],
    )


def _zip(members: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _serve(payload_for):
    def urlopen(req, *args, **kwargs):
        return io.BytesIO(payload_for(str(getattr(req, "full_url", req))))

    return mock.patch.object(setup_cli.urllib.request, "urlopen", urlopen)


def _snapshot(root: Path) -> dict[str, bytes | None]:
    """Every path under `root`: a file -> its bytes, anything else -> None."""
    return {
        p.relative_to(root).as_posix(): (
            p.read_bytes() if p.is_file() and not p.is_symlink() else None
        )
        for p in sorted(root.rglob("*"))
    }


# Member names: well-formed library and addon paths, names the filesystem
# refuses (past NAME_MAX, a file where a folder must go), and escapes.
_SEGMENT = st.one_of(
    st.just("__init__.py"),
    st.from_regex(r"[a-z0-9_]{1,5}(\.dat|\.py)?", fullmatch=True),
)
_GOOD = st.lists(_SEGMENT, min_size=1, max_size=3).map("/".join)
_BAD = st.sampled_from(["n" * 300, "../escape", "/abs", "a/../../escape"])
_NAME = st.one_of(_GOOD, _GOOD.map(lambda s: s + "/"), _BAD)


# ---------------------------------------------------------- install: all or nothing


@fuzz(150)
@given(
    st.lists(st.tuples(_NAME, st.binary(max_size=8)), max_size=8),
    st.booleans(),
)
@example([("parts/a.dat", b"x"), ("parts/" + "n" * 300, b"y")], False)
@example([("parts/a.dat", b"x"), ("parts/a.dat/b", b"y")], True)
def test_a_library_install_is_all_or_nothing(members, preexisting):
    """True: every file member is in place with its bytes and `parts/`
    exists. False: no `parts/` is left to skip on; and when the archive had a
    `parts/` (so the install failed partway, not on its layout) every path
    that existed before is still there and nothing else is."""
    with tempfile.TemporaryDirectory() as td:
        lib = Path(td) / "lib"
        lib.mkdir()
        if preexisting:
            (lib / "mine").mkdir()
            (lib / "mine" / "keep.txt").write_bytes(b"keep")
        before = _snapshot(lib)
        archive = {"ldraw/" + name: data for name, data in members}
        payload = _zip({k: v.decode("latin-1") for k, v in archive.items()})
        with _serve(lambda url: payload), contextlib.redirect_stdout(io.StringIO()):
            ok = setup_cli.install_ldraw_library(lib)
        after = _snapshot(lib)
        if ok:
            assert (lib / "parts").is_dir()
            with zipfile.ZipFile(io.BytesIO(payload)) as zf:
                for info in zf.infolist():
                    rel = info.filename[len("ldraw/") :]
                    if rel and not info.is_dir():
                        assert after[rel.rstrip("/")] == zf.read(info)
        else:
            assert not (lib / "parts").is_dir()
            if any(name.startswith("ldraw/parts/") for name in archive):
                assert set(after) == set(before)
        assert not (Path(td) / "escape").exists()
        assert (not preexisting) or after["mine/keep.txt"] == b"keep"


@fuzz(100)
@given(st.lists(st.tuples(_NAME, st.binary(max_size=8)), max_size=6))
@example([("__init__.py", b"x"), ("n" * 300 + ".py", b"y")])
@example([("__init__.py", b"x"), ("__init__.py/x", b"y")])
def test_an_addon_install_is_all_or_nothing_in_each_folder(members):
    """The package folder exists after the run only if the run returned True
    and it holds `__init__.py`; a failed run leaves nothing it created, not
    even the addons folder (here two levels that did not exist), so the next
    run does not skip."""
    with tempfile.TemporaryDirectory() as td:
        addons = Path(td) / "scripts" / "addons"
        archive = {"pkg/" + name: data.decode("latin-1") for name, data in members}
        release = {
            "assets": [{"name": "a.zip", "browser_download_url": "https://x/a.zip"}]
        }

        def payload(url):
            return json.dumps(release).encode() if url == API else _zip(archive)

        with _serve(payload), contextlib.redirect_stdout(io.StringIO()):
            ok = setup_cli.install_importldraw_addon([addons])
        package = addons / "io_scene_importldraw"
        if ok:
            assert (package / "__init__.py").is_file()
        else:
            assert _snapshot(Path(td)) == {}
        assert not (Path(td) / "escape").exists()


# ------------------------------------------------------------------- _contained


@fuzz(200)
@given(st.text(alphabet="ab./\\~\x00 ", max_size=12))
@example("../x")
@example("/etc/passwd")
@example("")
def test_contained_is_inside_the_root_or_a_value_error(rel):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "root"
        root.mkdir()
        try:
            target = setup_cli._contained(root, rel)
        except ValueError:
            # A refusal is only right for a name that leaves the root or that
            # the OS cannot take (NUL).
            assert "\x00" in rel or ".." in rel or rel.startswith("/")
            return
        assert target == Path(os.path.realpath(root)) or target.is_relative_to(
            os.path.realpath(root)
        )


# ----------------------------------------------------------- _addon_root_in_zip

_ZIP_NAME = st.one_of(
    st.lists(st.sampled_from(["a", "b", "pkg", "x__init__.py"]), max_size=3).map(
        lambda parts: "/".join([*parts, "__init__.py"])
    ),
    st.from_regex(r"[a-z_]{1,6}(/[a-z_]{1,12}){0,2}(\.py)?/?", fullmatch=True),
)


@fuzz(200)
@given(st.lists(_ZIP_NAME, max_size=6, unique=True))
@example(["docs/my__init__.py", "pkg/__init__.py"])
def test_the_addon_root_is_the_shallowest_real_init_py(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, "")
    with zipfile.ZipFile(buf) as zf:
        listed = zf.namelist()
        root = setup_cli._addon_root_in_zip(zf)
    inits = [n for n in listed if n.split("/")[-1] == "__init__.py"]
    if not inits:
        assert root is None
        return
    assert root is not None and root + "__init__.py" in inits
    assert root.count("/") == min(n.count("/") for n in inits)


# --------------------------------------------------------- _find_addon_asset_url

_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(max_size=12),
    lambda inner: (
        st.lists(inner, max_size=4)
        | st.dictionaries(
            st.sampled_from(
                ["assets", "name", "browser_download_url", "zipball_url", "other"]
            ),
            inner,
            max_size=4,
        )
    ),
    max_leaves=10,
)
_ASSET = st.fixed_dictionaries(
    {
        "name": st.sampled_from(["a.zip", "b.ZIP", "notes.txt", "", "zip"]),
        "browser_download_url": st.sampled_from(
            ["https://x/a.zip", "http://x/a.zip", "", "https://x/b.zip"]
        ),
    }
)
_RELEASE = st.one_of(
    _JSON,
    st.fixed_dictionaries(
        {"assets": st.lists(st.one_of(_ASSET, _JSON), max_size=4)},
        optional={"zipball_url": st.one_of(_JSON, st.just("https://x/src.zip"))},
    ),
)


@fuzz(300)
@given(_RELEASE)
@example({"assets": [], "zipball_url": ""})
@example({"assets": [{"name": "a.zip", "browser_download_url": ""}]})
def test_the_asset_url_is_none_or_https_and_never_a_crash(release):
    body = json.dumps(release).encode()
    with _serve(lambda url: body), contextlib.redirect_stdout(io.StringIO()):
        url = setup_cli._find_addon_asset_url()
    assert url is None or (isinstance(url, str) and url.startswith("https://"))
    if url is None:
        return
    # The URL came from the release, from the first well-formed zip asset
    # if there is one, else from the zipball.
    assert isinstance(release, dict)
    assets = release.get("assets")
    zips = [
        a["browser_download_url"]
        for a in (assets if isinstance(assets, list) else [])
        if isinstance(a, dict)
        and isinstance(a.get("name"), str)
        and a["name"].endswith(".zip")
        and isinstance(a.get("browser_download_url"), str)
        and a["browser_download_url"]
    ]
    assert url == (zips[0] if zips else release.get("zipball_url"))


# -------------------------------------------------------------------------- _log


class _Stream(io.TextIOWrapper):
    def __init__(self, encoding, errors):
        self.sink = io.BytesIO()
        super().__init__(self.sink, encoding=encoding, errors=errors)


@fuzz(300)
@given(
    st.text(max_size=20),
    st.sampled_from(["utf-8", "ascii", "latin-1", "cp1252", "cp437"]),
    st.sampled_from(["strict", "surrogateescape", "replace"]),
)
@example("\udcff — ü", "utf-8", "strict")
def test_log_writes_any_text_to_any_stream_without_raising(msg, encoding, errors):
    stream = _Stream(encoding, errors)
    with mock.patch.object(sys, "stdout", stream):
        setup_cli._log(msg)
    stream.flush()
    written = stream.sink.getvalue().decode(encoding, errors="surrogateescape")
    assert written.endswith("\n")
    # A line the stream could take as it is reaches it unchanged.
    try:
        msg.encode(encoding, errors)
    except UnicodeEncodeError:
        return
    assert stream.sink.getvalue() == (msg + "\n").encode(encoding, errors)
