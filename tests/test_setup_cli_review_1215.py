"""`setup_cli`: defects found by the 2026-12-15 correctness review of the module.

Each test was run against the code before its fix and seen to fail for the
reason its docstring gives; each also drives the legitimate path in the same
test (the positive control).

Every network call goes to a spy that serves the release and the archive from
memory: nothing leaves the process. Every install target is under `tmp_path`:
no real Blender configuration or LDraw library is touched.
"""

import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

from ldraw_mcp import setup_cli

API = setup_cli.IMPORTLDRAW_LATEST_API
LIBRARY_URL = setup_cli.LDRAW_LIBRARY_URL
ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/a.zip"
RELEASE = {"assets": [{"name": "a.zip", "browser_download_url": ASSET}]}
# Past NAME_MAX (255 bytes) on every common Linux filesystem: the filesystem
# refuses the member, after the members listed before it were written.
TOO_LONG = "n" * 300
ADDON = [
    ("ImportLDraw/__init__.py", "bl_info = {}\n"),
    ("ImportLDraw/loadldraw/loadldraw.py", "# loader\n"),
]
LIBRARY = [("ldraw/parts/3001.dat", "0 Brick  2 x  4\n"), ("ldraw/p/stud.dat", "0\n")]


def _zip(members) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def _serve(monkeypatch, archive: bytes, release=RELEASE) -> list:
    """Answer the release query with `release`, any other URL with `archive`."""
    urls = []

    def fake_urlopen(req, *args, **kwargs):
        url = getattr(req, "full_url", req)
        urls.append(url)
        if url == API:
            return io.BytesIO(json.dumps(release).encode())
        return io.BytesIO(archive)

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake_urlopen)
    return urls


def _tree(root: Path) -> set[str]:
    return {p.relative_to(root).as_posix() for p in root.rglob("*")}


# -------------------------------------- a failed install must not read as installed


def test_a_library_install_refused_partway_leaves_no_parts_folder_to_skip_on(
    monkeypatch, tmp_path, capsys
):
    """`install_ldraw_library` skips when `parts/` exists. An archive the
    filesystem refused partway (here a name past NAME_MAX; in the field, a
    full disk during the 400 MB extraction) left the members written before
    the refusal, `parts/` among them, so the next run printed "library already
    present — skipping", returned True, and the setup reported success over a
    library missing most of its parts."""
    lib = tmp_path / "lib"
    _serve(monkeypatch, _zip([*LIBRARY, ("ldraw/parts/" + TOO_LONG + ".dat", "x")]))
    assert setup_cli.install_ldraw_library(lib) is False
    assert "refusing the downloaded archive" in capsys.readouterr().out
    # Nothing the refused run wrote is left; the folder it created stays (empty).
    assert _tree(lib) == set()

    # The next run downloads again instead of skipping.
    urls = _serve(monkeypatch, _zip(LIBRARY))
    assert setup_cli.install_ldraw_library(lib) is True
    assert urls == [LIBRARY_URL]
    assert capsys.readouterr().out.endswith(f"[ldraw] installed at {lib}\n")
    assert _tree(lib) == {"parts", "parts/3001.dat", "p", "p/stud.dat"}


def test_a_refused_library_install_keeps_what_was_there_before_it(
    monkeypatch, tmp_path
):
    """Undoing a refused run removes only what that run created: a file it
    overwrote, a folder that held the user's files, and the user's own files
    all stay."""
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    (lib / "parts" / "3001.dat").write_text("old\n")
    (lib / "parts" / "mine.dat").write_text("mine\n")
    (lib / "unofficial").mkdir()
    _serve(
        monkeypatch,
        _zip(
            [
                ("ldraw/parts/3001.dat", "new\n"),
                ("ldraw/parts/s/new.dat", "new\n"),
                ("ldraw/p/stud.dat", "new\n"),
                ("ldraw/parts/" + TOO_LONG + ".dat", "x"),
            ]
        ),
    )
    assert setup_cli.install_ldraw_library(lib, force=True) is False
    assert _tree(lib) == {"parts", "parts/3001.dat", "parts/mine.dat", "unofficial"}
    # Overwritten in place, as before: --force writes over the old library.
    assert (lib / "parts" / "3001.dat").read_text() == "new\n"
    assert (lib / "parts" / "mine.dat").read_text() == "mine\n"


def test_an_interrupted_library_install_is_undone_and_the_interrupt_still_raised(
    monkeypatch, tmp_path
):
    """Ctrl-C during the minutes-long extraction left `parts/` behind the same
    way. The undo runs for any exit, and the interrupt is not swallowed."""
    lib = tmp_path / "lib"
    _serve(monkeypatch, _zip(LIBRARY))
    real_open = zipfile.ZipFile.open

    def interrupted(self, name, *args, **kwargs):
        if name == "ldraw/p/stud.dat":
            raise KeyboardInterrupt
        return real_open(self, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", interrupted)
    with pytest.raises(KeyboardInterrupt):
        setup_cli.install_ldraw_library(lib)
    assert _tree(lib) == set()

    monkeypatch.setattr(zipfile.ZipFile, "open", real_open)
    assert setup_cli.install_ldraw_library(lib) is True
    assert _tree(lib) == {"parts", "parts/3001.dat", "p", "p/stud.dat"}


def test_an_addon_install_refused_partway_leaves_no_package_to_skip_on(
    monkeypatch, tmp_path, capsys
):
    """`install_importldraw_addon` skips when `io_scene_importldraw/` exists.
    A refused archive left the package folder with the members written before
    the refusal, so the next run printed "already installed — skipping",
    returned True, and the setup reported success with no working addon."""
    addons = tmp_path / "4.2" / "scripts" / "addons"
    _serve(monkeypatch, _zip([*ADDON, ("ImportLDraw/" + TOO_LONG + ".py", "x")]))
    assert setup_cli.install_importldraw_addon([addons]) is False
    capsys.readouterr()
    assert not (addons / "io_scene_importldraw").exists()

    urls = _serve(monkeypatch, _zip(ADDON))
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert urls == [API, ASSET]
    assert _tree(addons / "io_scene_importldraw") == {
        "__init__.py",
        "loadldraw",
        "loadldraw/loadldraw.py",
    }


def test_an_addon_install_without_init_py_is_undone(monkeypatch, tmp_path, capsys):
    """An install that ends without `__init__.py` is reported as a failure, but
    the package folder it made stayed, and the next run skipped on it."""
    _serve(monkeypatch, _zip(ADDON))
    monkeypatch.setattr(
        setup_cli, "_addon_root_in_zip", lambda zf: "ImportLDraw/loadldraw/"
    )
    addons = tmp_path / "addons"
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert "__init__.py missing after install" in capsys.readouterr().out
    assert not (addons / "io_scene_importldraw").exists()

    monkeypatch.undo()
    _serve(monkeypatch, _zip(ADDON))
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert (addons / "io_scene_importldraw" / "__init__.py").is_file()


# ------------------------------------- one addons folder cannot stop the others


def test_an_addons_folder_that_cannot_be_written_does_not_stop_the_others(
    monkeypatch, tmp_path, capsys
):
    """The module installs into every detected addons folder, but a folder the
    filesystem refused (here: its `scripts` is a file) ended the loop, so the
    folders after it never got the addon. Each folder now fails on its own:
    the run still returns False and prints the manual step."""
    broken = tmp_path / "2.79"
    broken.mkdir()
    (broken / "scripts").write_text("not a folder\n")
    bad = broken / "scripts" / "addons"
    good = tmp_path / "4.2" / "scripts" / "addons"
    _serve(monkeypatch, _zip(ADDON))

    assert setup_cli.install_importldraw_addon([bad, good]) is False
    out = capsys.readouterr().out
    assert (good / "io_scene_importldraw" / "__init__.py").is_file()
    assert f"[addon] could not install into {bad / 'io_scene_importldraw'}: " in out
    assert f"[addon] installing into {good / 'io_scene_importldraw'}\n" in out
    assert out.endswith(
        f"[addon] manual step: download the addon zip from "
        f"{setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
    )

    # Positive control: with the broken folder gone, the same call succeeds.
    capsys.readouterr()
    assert setup_cli.install_importldraw_addon([good], force=True) is True


# ------------------------------------------- one bad release asset cannot break the list


@pytest.mark.parametrize(
    "bad_asset",
    [
        {"name": None, "browser_download_url": ASSET},
        {"name": 7, "browser_download_url": ASSET},
        "a.zip",
        None,
        {"name": "broken.zip", "browser_download_url": None},
        {"name": "broken.zip"},
        {"name": "broken.zip", "browser_download_url": 5},
    ],
    ids=[
        "null-name",
        "int-name",
        "string",
        "null",
        "null-url",
        "no-url",
        "int-url",
    ],
)
def test_a_malformed_asset_is_passed_over_for_the_next_zip(monkeypatch, bad_asset):
    """An asset whose `name` was not a string, or an asset that was not an
    object, raised AttributeError and failed the whole query ("could not query
    GitHub release"); a zip asset with no usable URL stopped the search and
    returned None, though a later asset or the zipball could be downloaded.
    One bad record now costs only itself."""
    good = {"name": "importldraw.zip", "browser_download_url": ASSET}
    _serve(monkeypatch, b"", {"assets": [bad_asset, good]})
    assert setup_cli._find_addon_asset_url() == ASSET

    zipball = "https://api.github.com/repos/TobyLobster/ImportLDraw/zipball/v1"
    _serve(monkeypatch, b"", {"assets": [bad_asset], "zipball_url": zipball})
    assert setup_cli._find_addon_asset_url() == zipball


@pytest.mark.parametrize(
    "release",
    [
        [],
        "release",
        None,
        {"assets": None},
        {"assets": "a.zip"},
        {"assets": [], "zipball_url": 5},
        {"assets": [], "zipball_url": ""},
    ],
    ids=[
        "list",
        "string",
        "null",
        "null-assets",
        "string-assets",
        "int-zipball",
        "empty-zipball",
    ],
)
def test_a_release_of_the_wrong_shape_has_nothing_to_download(
    monkeypatch, tmp_path, capsys, release
):
    """A release that is not an object, or whose `assets` is not a list, or
    whose `zipball_url` is not a string, escaped as AttributeError or
    TypeError (masked as "could not query GitHub release: 'list' object has no
    attribute 'get'"). It now reads as a release with nothing to download."""
    _serve(monkeypatch, b"", release)
    assert setup_cli._find_addon_asset_url() is None

    _serve(monkeypatch, _zip(ADDON), release)
    assert setup_cli.install_importldraw_addon([tmp_path / "a"]) is False
    assert (
        "[addon] no downloadable zip asset found in the latest release\n"
        in capsys.readouterr().out
    )

    # Positive control: a well-formed release installs.
    _serve(monkeypatch, _zip(ADDON))
    assert setup_cli.install_importldraw_addon([tmp_path / "a"]) is True


# ----------------------------------------------------- the package root is a real __init__.py


def test_a_file_whose_name_only_ends_in_init_py_is_not_the_package(
    monkeypatch, tmp_path
):
    """`_addon_root_in_zip` matched any name ending in "__init__.py", so a
    shallower `docs/my__init__.py` made "docs/my" the package prefix: the
    install copied nothing of the addon and reported a missing `__init__.py`."""
    names = ["docs/my__init__.py", "ImportLDraw/__init__.py", "x__init__.py"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, "")
    assert setup_cli._addon_root_in_zip(zipfile.ZipFile(buf)) == "ImportLDraw/"

    _serve(monkeypatch, _zip([("docs/my__init__.py", ""), *ADDON]))
    addons = tmp_path / "addons"
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert _tree(addons / "io_scene_importldraw") == {
        "__init__.py",
        "loadldraw",
        "loadldraw/loadldraw.py",
    }


# ------------------------------------------ a line the terminal cannot show is not a crash


class _StrictStdout(io.TextIOWrapper):
    def __init__(self, encoding):
        self.raw_buffer = io.BytesIO()
        super().__init__(self.raw_buffer, encoding=encoding, errors="strict")

    def text(self) -> str:
        self.flush()
        return self.raw_buffer.getvalue().decode(self.encoding)


@pytest.mark.parametrize(
    ("encoding", "path", "shown"),
    [
        # A folder name that is not UTF-8 reaches Python as a lone surrogate.
        ("utf-8", "/srv/lib-\udcff", "/srv/lib-\\udcff"),
        # The messages' own em dash on a stream that has no such character.
        ("ascii", "/srv/lib", "/srv/lib"),
    ],
    ids=["undecodable-path", "ascii-stream"],
)
def test_a_line_the_stream_cannot_encode_is_escaped_not_raised(
    monkeypatch, tmp_path, encoding, path, shown
):
    """`_log` printed straight to stdout, so a character the stream could not
    encode raised UnicodeEncodeError and ended `ldraw-mcp-setup` with a
    traceback: a library folder whose name is not UTF-8 under a UTF-8 locale,
    or any message's em dash on an ASCII stream. The character is now
    written as a backslash escape."""
    out = _StrictStdout(encoding)
    monkeypatch.setattr(sys, "stdout", out)
    setup_cli._log(f"[ldraw] library already present at {path} — skipping")
    dash = "—" if encoding == "utf-8" else "\\u2014"
    assert out.text() == f"[ldraw] library already present at {shown} {dash} skipping\n"

    # Positive control: what the stream can encode is written as given, and
    # the real installer reaches its message through `_log`.
    out = _StrictStdout(encoding)
    monkeypatch.setattr(sys, "stdout", out)
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    (lib / "LDConfig.ldr").write_text("0 LDraw.org Configuration File\n")
    assert setup_cli.install_ldraw_library(lib) is True
    assert out.text() == f"[ldraw] library already present at {lib} {dash} skipping\n"


# ------------------------------------------------------- the undo removes only its own


def test_the_undo_keeps_a_folder_something_else_wrote_into(tmp_path):
    """`_undo` removes each path an extraction created, newest first. A folder
    it made that now also holds another writer's file cannot be emptied; it is
    left, with that file, and the undo goes on with the rest instead of
    raising."""
    shared, own = tmp_path / "shared", tmp_path / "own"
    shared.mkdir()
    own.mkdir()
    (shared / "theirs.dat").write_text("theirs\n")
    (shared / "ours.dat").write_text("ours\n")
    setup_cli._undo([own, shared, shared / "ours.dat"])
    assert _tree(tmp_path) == {"shared", "shared/theirs.dat"}


# ------------------------------------------------------------- run as a module


def test_running_the_module_runs_main(monkeypatch, capsys):
    """`python -m ldraw_mcp.setup_cli` is the same command as `ldraw-mcp-setup`.
    With both steps skipped it touches nothing, fetches nothing and exits 0."""
    import runpy

    def no_network(*args, **kwargs):
        raise AssertionError("no step ran, so nothing may be fetched")

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", no_network)
    monkeypatch.setattr(sys, "argv", ["setup_cli", "--skip-library", "--skip-addon"])
    monkeypatch.delitem(sys.modules, "ldraw_mcp.setup_cli", raising=False)
    runpy.run_module("ldraw_mcp.setup_cli", run_name="__main__")
    assert capsys.readouterr().out.startswith("\nSetup complete.")

    # Negative control: an unknown option exits 2 through argparse.
    monkeypatch.setattr(sys, "argv", ["setup_cli", "--no-such-option"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_module("ldraw_mcp.setup_cli", run_name="__main__")
    assert exc.value.code == 2


def test_a_failed_addon_install_removes_the_addons_folders_it_made(
    monkeypatch, tmp_path, capsys
):
    """Review #120 (Nit): the addons folder (`scripts/addons` of a Blender that
    was launched once) was made outside the undo, so a refused install left
    those empty folders behind. Now the run removes every folder it made, and
    keeps one that was there before it."""
    version = tmp_path / "4.2"
    version.mkdir()
    addons = version / "scripts" / "addons"
    _serve(monkeypatch, _zip([*ADDON, ("ImportLDraw/" + TOO_LONG + ".py", "x")]))
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert _tree(tmp_path) == {"4.2"}

    # An addons folder that existed before the run is kept, with its contents.
    addons.mkdir(parents=True)
    (addons / "node_wrangler.py").write_text("# another addon\n")
    assert setup_cli.install_importldraw_addon([addons]) is False
    assert _tree(addons) == {"node_wrangler.py"}

    # Positive control: the same folders, a good archive, a full install.
    capsys.readouterr()
    _serve(monkeypatch, _zip(ADDON))
    assert setup_cli.install_importldraw_addon([addons]) is True
    assert (addons / "io_scene_importldraw" / "__init__.py").is_file()
