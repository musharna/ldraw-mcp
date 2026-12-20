"""`setup_cli.install_importldraw_addon`: what each path prints, returns, requests and writes.

85 of its 129 mutants survived the nightly run (#40). The tests that reached it
(`tests/test_fuzz_29_setup_zip_and_paths.py`) installed a two-file zip into a
fresh directory and had three archives refused. They checked the return value,
that `__init__.py` landed, and that a zip-slip member wrote nothing. So no test
saw:
- any line it prints (every message could be blanked or reworded);
- the paths where no addons directory exists, the addon is already installed,
  the release query fails, the release has nothing to download, the download
  fails, or the archive holds no package;
- the download request's `User-Agent` and `timeout`;
- an addons directory that already exists, or whose parents do not (the
  `parents`/`exist_ok` of both `mkdir` calls);
- an archive with directory entries, two files in one directory, or members
  outside the package root (the member filter).

Every network call goes to a spy that records the request and serves the
release or the archive from memory: nothing leaves the process. Every addons
directory is under `tmp_path`: no real Blender configuration is touched.
"""

import io
import json
import urllib.error
import zipfile
from pathlib import Path

from ldraw_mcp import setup_cli

API = "https://api.github.com/repos/TobyLobster/ImportLDraw/releases/latest"
PAGE = "https://github.com/TobyLobster/ImportLDraw/releases/latest"
ASSET = (
    "https://github.com/TobyLobster/ImportLDraw/releases/download/v1.2.1/"
    "importldraw1.2.1.zip"
)
RELEASE = {"assets": [{"name": "importldraw1.2.1.zip", "browser_download_url": ASSET}]}

QUERYING = f"[addon] querying {API} ...\n"
DOWNLOADING = f"[addon] downloading {ASSET} ...\n"
INSTALLED = (
    "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed.\n"
)
# Every failure once an addons directory is known ends with this: the setup's
# last line on failure is "see messages above for manual steps".
MANUAL_STEP = (
    f"[addon] manual step: download the addon zip from {PAGE}\n"
    "          and install via Blender > Preferences > Add-ons > Install.\n"
)

ROOT = "ImportLDraw-1.2.1/"
# Laid out the way `zip -r` and GitHub's zipballs write an archive: a top-level
# directory, a directory entry before each directory's files, two files in one
# directory, a file two levels below a directory that holds no file itself, and
# macOS resource forks outside the package root.
RELEASE_ZIP = [
    (ROOT, ""),
    (ROOT + "__init__.py", "bl_info = {}\n"),
    (ROOT + "importldraw.py", "# operator\n"),
    (ROOT + "loadldraw/", ""),
    (ROOT + "loadldraw/loadldraw.py", "# loader\n"),
    (ROOT + "studs/", ""),
    (ROOT + "studs/logo/", ""),
    (ROOT + "studs/logo/logo3.dat", "0 logo\n"),
    ("__MACOSX/", ""),
    ("__MACOSX/" + ROOT, ""),
    ("__MACOSX/" + ROOT + "._importldraw.py", "resource fork\n"),
]
# What lands in <addons>/io_scene_importldraw: file -> its text, directory -> None.
PACKAGE_TREE = {
    "__init__.py": "bl_info = {}\n",
    "importldraw.py": "# operator\n",
    "loadldraw": None,
    "loadldraw/loadldraw.py": "# loader\n",
    "studs": None,
    "studs/logo": None,
    "studs/logo/logo3.dat": "0 logo\n",
}


def _zip(members) -> bytes:
    """An archive holding `members` in order; a name ending in "/" is a directory entry."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def _tree(root: Path) -> dict:
    """Every path under `root`, relative and "/"-separated: file -> text, directory -> None."""
    return {
        p.relative_to(root).as_posix(): p.read_text() if p.is_file() else None
        for p in sorted(root.rglob("*"))
    }


def _under(prefix: str, tree: dict) -> dict:
    return {prefix: None, **{f"{prefix}/{k}": v for k, v in tree.items()}}


class _Net:
    """Stands in for `urllib.request.urlopen`: records each call, serves from memory."""

    def __init__(
        self,
        monkeypatch,
        archive=b"",
        release=RELEASE,
        api_error=None,
        download_error=None,
    ):
        self.calls = []
        self.archive, self.release = archive, release
        self.api_error, self.download_error = api_error, download_error
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self)

    def __call__(self, req, *args, **kwargs):
        self.calls.append((req, args, kwargs))
        if getattr(req, "full_url", None) == API:
            if self.api_error:
                raise self.api_error
            return io.BytesIO(json.dumps(self.release).encode())
        if self.download_error:
            raise self.download_error
        return io.BytesIO(self.archive)

    def urls(self):
        return [getattr(req, "full_url", req) for req, _, _ in self.calls]


def _install(addon_dirs, **kwargs):
    return setup_cli.install_importldraw_addon(addon_dirs, **kwargs)


def test_with_no_addons_directory_both_manual_routes_are_printed(
    monkeypatch, tmp_path, capsys
):
    net = _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    assert _install([]) is False
    assert capsys.readouterr().out == (
        "[addon] no Blender addons directory detected under "
        "~/.config/blender/<version>/scripts/addons/.\n"
        "[addon] manual step: launch Blender once (creates the config dir), "
        "then re-run ldraw-mcp-setup, OR install the addon by hand:\n"
        f"          download the latest release zip from {PAGE}\n"
        "          and use Blender > Edit > Preferences > Add-ons > Install.\n"
    )
    assert net.calls == []

    # Positive control, same test: one directory is enough to install.
    addons = tmp_path / "addons"
    assert _install([addons]) is True
    assert _tree(addons) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_an_installed_addon_is_skipped_offline_and_force_reinstalls_it(
    monkeypatch, tmp_path, capsys
):
    old = {"io_scene_importldraw": None, "io_scene_importldraw/__init__.py": "old\n"}
    dirs = [tmp_path / "4.1" / "addons", tmp_path / "4.2" / "addons"]
    for d in dirs:
        (d / "io_scene_importldraw").mkdir(parents=True)
        (d / "io_scene_importldraw" / "__init__.py").write_text("old\n")
    net = _Net(monkeypatch, archive=_zip(RELEASE_ZIP))

    # The default is not to force: both are listed, nothing is fetched or written.
    assert _install(dirs) is True
    assert capsys.readouterr().out == (
        f"[addon] io_scene_importldraw already installed in: {dirs[0]}, {dirs[1]}"
        " — skipping (use --force to reinstall)\n"
    )
    assert net.calls == []
    assert [_tree(d) for d in dirs] == [old, old]

    # Positive control, same test: force=True fetches the release and writes it
    # over the old install in every directory, so the skip above was a decision.
    assert _install(dirs, force=True) is True
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + f"[addon] installing into {dirs[0] / 'io_scene_importldraw'}\n"
        + f"[addon] installing into {dirs[1] / 'io_scene_importldraw'}\n"
        + INSTALLED
    )
    assert net.urls() == [API, ASSET]
    expected = _under("io_scene_importldraw", PACKAGE_TREE)
    assert [_tree(d) for d in dirs] == [expected, expected]


def test_the_download_is_one_get_with_ldraw_mcps_user_agent_and_a_120s_timeout(
    monkeypatch, tmp_path, capsys
):
    net = _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    addons = tmp_path / "addons"
    assert _install([addons]) is True
    dest = addons / "io_scene_importldraw"
    assert capsys.readouterr().out == (
        QUERYING + DOWNLOADING + f"[addon] installing into {dest}\n" + INSTALLED
    )

    # The query's own request is pinned by tests/test_find_addon_asset_url.py.
    assert net.urls() == [API, ASSET]
    req, args, kwargs = net.calls[1]
    assert (req.full_url, req.get_method(), req.data) == (ASSET, "GET", None)
    # Every header this code sets, compared whole. urllib adds its own headers
    # only when it sends, which the spy never does.
    assert req.header_items() == [("User-agent", "ldraw-mcp")]
    # Finite: with timeout=None a stalled download would hang the setup for good.
    assert (args, kwargs) == ((), {"timeout": 120})


def test_a_release_layout_installs_exactly_its_package_into_every_addons_dir(
    monkeypatch, tmp_path, capsys
):
    blender = tmp_path / "blender"
    # Blender made this one, and another addon already lives in it.
    used = blender / "4.1" / "scripts" / "addons"
    (used / "node_wrangler").mkdir(parents=True)
    (used / "node_wrangler" / "__init__.py").write_text("# another addon\n")
    # Blender was launched once: the version directory exists, scripts/ does not.
    fresh = blender / "4.2" / "scripts" / "addons"
    (blender / "4.2" / "config").mkdir(parents=True)
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))

    assert _install([used, fresh]) is True
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + f"[addon] installing into {used / 'io_scene_importldraw'}\n"
        + f"[addon] installing into {fresh / 'io_scene_importldraw'}\n"
        + INSTALLED
    )
    # Exactly the package in each: nothing from outside the package root (the
    # resource forks), no directory entry written as a file, and the other
    # addon untouched.
    package = _under("io_scene_importldraw", PACKAGE_TREE)
    other = _under("node_wrangler", {"__init__.py": "# another addon\n"})
    assert _tree(used) == {**other, **package}
    assert _tree(fresh) == package


def test_a_failed_release_query_names_the_error_and_the_manual_step(
    monkeypatch, tmp_path, capsys
):
    addons = tmp_path / "addons"
    net = _Net(
        monkeypatch,
        archive=_zip(RELEASE_ZIP),
        api_error=urllib.error.URLError("api.github.com unreachable"),
    )
    assert _install([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + "[addon] could not query GitHub release: "
        + "<urlopen error api.github.com unreachable>\n"
        + MANUAL_STEP
    )
    assert net.urls() == [API]
    assert not addons.exists()

    # Positive control, same test: a release that answers installs.
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    assert _install([addons]) is True
    assert _tree(addons) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_a_release_with_nothing_to_download_is_a_failure(monkeypatch, tmp_path, capsys):
    addons = tmp_path / "addons"
    notes = {"name": "notes.txt", "browser_download_url": ASSET[:-3] + "txt"}
    net = _Net(monkeypatch, archive=_zip(RELEASE_ZIP), release={"assets": [notes]})
    assert _install([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + "[addon] no downloadable zip asset found in the latest release\n"
        + MANUAL_STEP
    )
    assert net.urls() == [API]
    assert not addons.exists()

    # Positive control, same test: a release with a zip asset installs.
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    assert _install([addons]) is True
    assert _tree(addons) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_a_failed_download_names_the_error_and_the_manual_step(
    monkeypatch, tmp_path, capsys
):
    addons = tmp_path / "addons"
    net = _Net(
        monkeypatch,
        archive=_zip(RELEASE_ZIP),
        download_error=ConnectionResetError("connection reset by peer"),
    )
    assert _install([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + "[addon] download FAILED: connection reset by peer\n"
        + MANUAL_STEP
    )
    assert net.urls() == [API, ASSET]
    assert not addons.exists()

    # Positive control, same test: the same release, downloaded, installs.
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    assert _install([addons]) is True
    assert _tree(addons) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_an_archive_with_no_package_installs_nothing(monkeypatch, tmp_path, capsys):
    addons = tmp_path / "addons"
    readme_only = _zip([(ROOT, ""), (ROOT + "README.md", "# ImportLDraw\n")])
    _Net(monkeypatch, archive=readme_only)
    assert _install([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + "[addon] could not locate the addon package inside the zip\n"
        + MANUAL_STEP
    )
    assert not addons.exists()

    # Positive control, same test: an archive with the package installs.
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    assert _install([addons]) is True
    assert _tree(addons) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_an_archive_that_is_not_a_zip_is_refused_with_the_manual_step(
    monkeypatch, tmp_path, capsys
):
    addons = tmp_path / "addons"
    _Net(monkeypatch, archive=b"<html>502 Bad Gateway</html>")
    assert _install([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + "[addon] refusing the downloaded archive: File is not a zip file\n"
        + MANUAL_STEP
    )
    assert not addons.exists()

    # Positive control, same test: a zip installs.
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    assert _install([addons]) is True
    assert _tree(addons) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_a_package_root_without_init_py_fails_and_names_the_missing_file(
    monkeypatch, tmp_path, capsys
):
    """The check after extraction is the only thing between a root finder that
    picks the wrong directory and a reported success. The real
    `_addon_root_in_zip` returns the directory of an `__init__.py` it found, so
    that file is always extracted and the check cannot fire through it. This
    test substitutes a root finder that names a directory with no
    `__init__.py`, the case the check exists for."""
    real_root = setup_cli._addon_root_in_zip
    _Net(monkeypatch, archive=_zip(RELEASE_ZIP))
    monkeypatch.setattr(setup_cli, "_addon_root_in_zip", lambda zf: ROOT + "studs/")
    addons = tmp_path / "addons"
    dest = addons / "io_scene_importldraw"
    assert _install([addons]) is False
    assert capsys.readouterr().out == (
        QUERYING
        + DOWNLOADING
        + f"[addon] installing into {dest}\n"
        + f"[addon] WARNING: {dest}/__init__.py missing after install\n"
        + MANUAL_STEP
    )
    # What the install wrote is removed: a package folder left behind would
    # make the next run skip with "already installed" (2026-12-15 review).
    assert not dest.exists()
    assert _tree(addons) == {}

    # Positive control, same test: the real root finder on the same archive.
    monkeypatch.setattr(setup_cli, "_addon_root_in_zip", real_root)
    other = tmp_path / "other"
    assert _install([other]) is True
    assert _tree(other) == _under("io_scene_importldraw", PACKAGE_TREE)


def test_a_folder_that_has_the_addon_is_skipped_and_one_that_lacks_it_is_installed(
    monkeypatch, tmp_path, capsys
):
    """2026-12-19 fix wave: the skip was all-or-nothing, so one folder with the
    addon made the run skip every other folder too. Now each folder is decided
    on its own, and the log says which was skipped and which installed."""
    old, new = tmp_path / "4.1" / "addons", tmp_path / "4.2" / "addons"
    (old / "io_scene_importldraw").mkdir(parents=True)
    (old / "io_scene_importldraw" / "__init__.py").write_text("old\n")
    net = _Net(monkeypatch, archive=_zip(RELEASE_ZIP))

    assert _install([old, new]) is True
    assert capsys.readouterr().out == (
        f"[addon] io_scene_importldraw already installed in: {old}"
        " — skipping (use --force to reinstall)\n"
        + QUERYING
        + DOWNLOADING
        + f"[addon] installing into {new / 'io_scene_importldraw'}\n"
        + INSTALLED
    )
    assert net.urls() == [API, ASSET]
    assert _tree(new) == _under("io_scene_importldraw", PACKAGE_TREE)
    # The folder that had it is left as it was, not overwritten.
    assert _tree(old) == {
        "io_scene_importldraw": None,
        "io_scene_importldraw/__init__.py": "old\n",
    }

    # Positive control, same test: now both have it, so nothing is fetched.
    assert _install([old, new]) is True
    assert capsys.readouterr().out == (
        f"[addon] io_scene_importldraw already installed in: {old}, {new}"
        " — skipping (use --force to reinstall)\n"
    )
    assert net.urls() == [API, ASSET]


def test_the_asset_url_is_logged_with_its_control_characters_escaped(
    monkeypatch, tmp_path, capsys
):
    """2026-12-19 fix wave: the URL comes from the release API and was printed
    raw in "[addon] downloading ...": a newline in it printed a line of the
    setup's own, and an escape sequence reached the terminal."""
    # Positive control: printable text, non-ASCII included, is printed as is.
    plain = "https://example.invalid/façade.zip"
    _Net(
        monkeypatch,
        release={"assets": [{"name": "a.zip", "browser_download_url": plain}]},
        download_error=urllib.error.URLError("offline"),
    )
    assert _install([tmp_path / "a"]) is False
    assert f"[addon] downloading {plain} ...\n" in capsys.readouterr().out

    forged = "https://example.invalid/a.zip\n[addon] installed.\x1b[2K\x07"
    _Net(
        monkeypatch,
        release={"assets": [{"name": "a.zip", "browser_download_url": forged}]},
        download_error=urllib.error.URLError("offline"),
    )
    assert _install([tmp_path / "b"]) is False
    out = capsys.readouterr().out
    assert (
        "[addon] downloading https://example.invalid/a.zip\\n[addon] installed."
        "\\x1b[2K\\x07 ...\n"
    ) in out
    assert "[addon] installed." not in out.splitlines()
    assert "\x1b" not in out and "\x07" not in out
