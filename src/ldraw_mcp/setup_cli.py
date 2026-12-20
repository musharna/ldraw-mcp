"""
ldraw-mcp-setup — install the LDraw parts library and the ImportLDraw
Blender addon so the renderer can run.

What it does:
  1. Download the LDraw parts library (complete.zip) into ~/.ldraw if the
     library is not already present.
  2. Download the latest ImportLDraw addon release from GitHub and install
     it into every detected Blender addons directory under
     ~/.config/blender/<version>/scripts/addons/.

Blender itself is a prerequisite and is NOT installed by this script.
When automatic detection fails, clear manual instructions are printed.
"""

import argparse
import contextvars
import io
import json
import os
import secrets
import shutil
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from pathlib import Path
from typing import Any

LDRAW_LIBRARY_URL = "https://library.ldraw.org/library/updates/complete.zip"
IMPORTLDRAW_LATEST_API = (
    "https://api.github.com/repos/TobyLobster/ImportLDraw/releases/latest"
)
IMPORTLDRAW_RELEASES_PAGE = "https://github.com/TobyLobster/ImportLDraw/releases/latest"
NO_ADDON_ASSET = "[addon] no downloadable zip asset found in the latest release"


def _log(msg: str) -> None:
    # Lines carry paths and exception text the stream may not be able to
    # encode: a folder name that is not UTF-8 (a lone surrogate) under a strict
    # UTF-8 stdout, or the em dash on an ASCII one. Such a character is
    # written as a backslash escape rather than ending the setup in a traceback.
    stream = sys.stdout
    encoding = getattr(stream, "encoding", None) or "utf-8"
    errors = getattr(stream, "errors", None) or "strict"
    try:
        msg.encode(encoding, errors)
    except UnicodeEncodeError:
        msg = msg.encode(encoding, "backslashreplace").decode(encoding)
    print(msg, flush=True)


# Set while a request must stay on https. urlopen follows redirects itself,
# through whatever opener is installed, so checking the URL passed in covers
# the first hop alone: an https URL that redirects to http:// was fetched in
# the clear and its archive installed. urllib raises the `urllib.Request`
# audit event for every request it opens, each redirect included, before it
# connects; this hook refuses a non-https one there. Only the setup command
# imports this module, so the process-wide hook is the command's own.
_HTTPS_ONLY: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "ldraw_mcp_setup_https_only", default=False
)


def _refuse_plain_requests(event: str, args: tuple[object, ...]) -> None:
    if event == "urllib.Request" and _HTTPS_ONLY.get():
        url = args[0]
        if urllib.parse.urlsplit(str(url)).scheme != "https":
            raise urllib.error.URLError(f"refusing non-https URL {url!r}")


sys.addaudithook(_refuse_plain_requests)


def _urlopen_https(url: str | urllib.request.Request, timeout: float) -> Any:
    """urlopen, refusing every request it opens that is not https, each redirect included."""
    token = _HTTPS_ONLY.set(True)
    try:
        return urllib.request.urlopen(url, timeout=timeout)  # nosec B310 - _refuse_plain_requests refuses any scheme but https, on every hop
    finally:
        _HTTPS_ONLY.reset(token)


def _make_dirs(path: Path, created: list[Path]) -> None:
    """`path.mkdir(parents=True, exist_ok=True)`, appending each folder it makes to `created`."""
    missing = []
    level = path
    while not os.path.lexists(level) and level != level.parent:
        missing.append(level)
        level = level.parent
    for folder in reversed(missing):
        folder.mkdir()
        created.append(folder)
    # Raises as before when `path` is taken by a file or a broken link.
    path.mkdir(parents=True, exist_ok=True)


def _undo(created: list[Path]) -> None:
    """Remove what an extraction created, newest first; never a path it did not create.

    A folder it made holds only what it wrote, so emptied newest first it can
    be removed; one that something else wrote into since is left in place.
    """
    for path in reversed(created):
        try:
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        except OSError:
            pass


# What zipfile raises when a member's bytes cannot be read back, besides
# BadZipFile (a bad CRC): an encrypted member, a compression method it has no
# decompressor for, a deflate stream that does not decode. Each is the
# archive being unusable, the same as a bad CRC, not a crash.
_UNREADABLE_MEMBER = (RuntimeError, NotImplementedError, zlib.error)


def _copy_member(zf: zipfile.ZipFile, member: str, dst) -> None:
    """Stream `member` into the open file `dst` in chunks; BadZipFile if it cannot be read.

    Chunked, so memory stays bounded however far the member decompresses.
    zipfile checks the CRC as the last chunk is read, so a return means the
    bytes written are the member's.
    """
    try:
        with zf.open(member) as src:
            shutil.copyfileobj(src, dst)
    except _UNREADABLE_MEMBER as exc:
        raise zipfile.BadZipFile(str(exc)) from exc


def _replace_member(zf: zipfile.ZipFile, member: str, target: Path) -> None:
    """Overwrite the existing `target` with `member` only once the member has read back whole.

    The new bytes go to a file beside `target` (a short name of its own, so a
    long member name is not pushed past NAME_MAX) that then replaces it, so a
    member that fails leaves `target` as it was.
    """
    part = target.parent / f".ldraw-mcp-{secrets.token_hex(8)}.part"
    try:
        with open(part, "xb") as dst:
            _copy_member(zf, member, dst)
        os.replace(part, target)
    finally:
        # Already gone once it has replaced `target`; else the unfinished copy
        # (a name only this function makes, so never anyone else's file).
        try:
            part.unlink()
        except OSError:
            pass


def _extract(zf: zipfile.ZipFile, plan: list[tuple[str, Path]]) -> list[Path]:
    """Write each (member, target) of `plan`; return the paths this call created.

    Both installers skip when a folder exists (`parts/`, the addon package),
    so a run that stops partway must not leave that folder behind for the next
    run to skip on. On any exit but success, including an interrupt, what this
    call created is removed before the exception goes on. A file it overwrote
    (`--force`) keeps the new content once its member has read back whole; the
    member that fails leaves the file it was to replace as it was.
    """
    created: list[Path] = []
    done = False
    try:
        for member, target in plan:
            if member.endswith("/"):
                _make_dirs(target, created)
            else:
                _make_dirs(target.parent, created)
                if os.path.lexists(target):
                    _replace_member(zf, member, target)
                    continue
                with open(target, "wb") as dst:
                    created.append(target)
                    _copy_member(zf, member, dst)
        done = True
    finally:
        if not done:
            _undo(created)
    return created


def _contained(root: Path, rel: str) -> Path:
    """Where a zip member named `rel` lands under `root`; ValueError if outside it.

    Member names come from a downloaded archive, so they are untrusted input: a
    `..` component or an absolute name would otherwise write anywhere the
    process can (zip-slip). Every member is checked before anything is written.
    """
    # realpath, not Path.resolve(): before Python 3.13 resolve() raises
    # RuntimeError when `root` holds a symlink loop, past the installers'
    # except. A loop is then refused by the write that meets it (an OSError).
    base = Path(os.path.realpath(root))
    target = Path(os.path.realpath(base / rel))
    if not target.is_relative_to(base):
        raise ValueError(f"zip member {rel!r} would extract outside {root}")
    return target


def ldraw_library_present(ldraw_dir: Path) -> bool:
    """Whether `ldraw_dir` holds a library the queries accept: parts/ and LDConfig.ldr.

    A folder with parts/ alone (an interrupted extraction, a copy without the
    root files) is refused by every colour query with "run ldraw-mcp-setup",
    so it is not present. os.path, not Path: a folder that cannot be looked at
    (before 3.14, a name past NAME_MAX raises from Path.is_dir) is not
    present either, and the install step reports why.
    """
    return os.path.isdir(ldraw_dir / "parts") and os.path.isfile(
        ldraw_dir / "LDConfig.ldr"
    )


def install_ldraw_library(ldraw_dir: Path, force: bool = False) -> bool:
    """Download + unzip the LDraw parts library. Returns True if installed."""
    if ldraw_library_present(ldraw_dir) and not force:
        _log(f"[ldraw] library already present at {ldraw_dir} — skipping")
        return True

    # Inside the failure handling, like every later step: a --ldraw-dir that
    # is a file, is under one, or is not writable escaped as a traceback.
    try:
        ldraw_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _log(
            f"[ldraw] cannot create the library folder {ldraw_dir}: "
            f"{exc.strerror or exc}"
        )
        _log(
            "[ldraw] manual step: re-run with --ldraw-dir (or LDRAW_LIBRARY_PATH) "
            "naming a folder that can be created"
        )
        return False
    _log(f"[ldraw] downloading {LDRAW_LIBRARY_URL} ...")
    try:
        with _urlopen_https(LDRAW_LIBRARY_URL, timeout=120) as resp:
            data = resp.read()
    except Exception as exc:  # noqa: BLE001
        _log(f"[ldraw] download FAILED: {exc}")
        _log(
            "[ldraw] manual step: download complete.zip from\n"
            f"          {LDRAW_LIBRARY_URL}\n"
            f"        and unzip it so that {ldraw_dir}/parts/ exists."
        )
        return False

    _log(f"[ldraw] unzipping ({len(data) // (1024 * 1024)} MB) ...")
    # complete.zip contains a top-level 'ldraw/' directory; extract its
    # contents directly into ldraw_dir.
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            plan = []
            for member in zf.namelist():
                parts = member.split("/", 1)
                if parts[0] == "ldraw" and len(parts) == 2:
                    if not parts[1]:
                        continue  # the ldraw/ directory entry itself
                    rel = parts[1]
                else:
                    rel = member
                plan.append((member, _contained(ldraw_dir, rel)))
            _extract(zf, plan)
    # OSError: the filesystem refusing a member (name too long, a component
    # that is an existing file, ENOSPC) is the archive being unusable here,
    # the same as a zip-slip member, not a crash (#41).
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        _log(f"[ldraw] refusing the downloaded archive: {exc}")
        _log(
            "[ldraw] manual step: download complete.zip from\n"
            f"          {LDRAW_LIBRARY_URL}\n"
            f"        and unzip it so that {ldraw_dir}/parts/ exists."
        )
        return False

    if os.path.isdir(ldraw_dir / "parts"):
        _log(f"[ldraw] installed at {ldraw_dir}")
        return True
    _log(f"[ldraw] extraction finished but {ldraw_dir}/parts/ not found — check layout")
    return False


def detect_blender_addon_dirs() -> list[Path]:
    """Find Blender addons dirs under ~/.config/blender/<version>/scripts/addons."""
    base = Path.home() / ".config" / "blender"
    dirs: list[Path] = []
    if base.is_dir():
        for version_dir in sorted(base.iterdir()):
            if version_dir.is_dir():
                dirs.append(version_dir / "scripts" / "addons")
    return dirs


def _find_addon_asset_url() -> str | None:
    """The latest release's zip URL, or None after logging why there is none.

    None stands for two outcomes, no zip in the release and a zip whose URL is
    refused, so the reason is logged here, where the two are still told apart.
    """
    req = urllib.request.Request(
        IMPORTLDRAW_LATEST_API, headers={"Accept": "application/vnd.github+json"}
    )
    with _urlopen_https(req, timeout=60) as resp:
        release = json.load(resp)
    # The release is data from the network: a value of the wrong type costs
    # only the record that holds it, never the whole listing.
    if not isinstance(release, dict):
        _log(NO_ADDON_ASSET)
        return None
    assets = release.get("assets")
    for asset in assets if isinstance(assets, list) else []:
        if not isinstance(asset, dict):
            continue
        name, href = asset.get("name"), asset.get("browser_download_url")
        if (
            isinstance(name, str)
            and name.endswith(".zip")
            and href
            and isinstance(href, str)
        ):
            url = href
            break
    else:
        # fall back to the auto-generated source zip
        # An empty URL is no URL, here as for an asset: the result is None
        # or an https URL, never "".
        zipball = release.get("zipball_url")
        url = zipball if zipball and isinstance(zipball, str) else None
    if not url:
        _log(NO_ADDON_ASSET)
        return None
    # the URL is data from the API response: enforce https rather than trust provenance
    if not url.startswith("https://"):
        _log(f"[addon] refusing non-https asset URL from the release API: {url!r}")
        return None
    return url


def _addon_root_in_zip(zf: zipfile.ZipFile) -> str | None:
    """Return the path prefix inside the zip that contains the addon package.

    The addon package is the directory containing __init__.py that also
    holds loadldraw/ (or is named importldraw/io_scene_importldraw).
    """
    names = zf.namelist()
    # Look for an __init__.py at depth 1 or 2 whose sibling tree looks like
    # the addon.
    # A file named exactly __init__.py: `docs/my__init__.py` would otherwise
    # make "docs/my" the package and install none of it.
    inits = [n for n in names if n.rsplit("/", 1)[-1] == "__init__.py"]
    # Prefer the shallowest __init__.py.
    inits.sort(key=lambda n: n.count("/"))
    for init in inits:
        prefix = init[: -len("__init__.py")]
        return prefix
    return None


def _printable(text: str) -> str:
    """`text` with each non-printable character (newline, ESC, BEL...) escaped.

    For a value from the network, logged inside a line of the setup's own: a
    newline in it would print a line the setup never wrote, and an escape
    sequence would reach the terminal. Printable text is left as it is.
    """
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


def install_importldraw_addon(addon_dirs: list[Path], force: bool = False) -> bool:
    """Download the latest ImportLDraw addon and install into each addon dir."""
    # Read once: the folders are walked twice (which have it, then the
    # install), and an iterator would be empty by the second walk.
    addon_dirs = list(addon_dirs)
    if not addon_dirs:
        _log(
            "[addon] no Blender addons directory detected under "
            "~/.config/blender/<version>/scripts/addons/.\n"
            "[addon] manual step: launch Blender once (creates the config dir), "
            "then re-run ldraw-mcp-setup, OR install the addon by hand:\n"
            f"          download the latest release zip from {IMPORTLDRAW_RELEASES_PAGE}\n"
            "          and use Blender > Edit > Preferences > Add-ons > Install."
        )
        return False

    target_name = "io_scene_importldraw"
    # Each folder is decided on its own: one that has the addon is skipped,
    # and one that lacks it (a Blender installed since, or one an earlier run
    # failed on or never reached) is still installed into.
    if not force:
        already = [d for d in addon_dirs if (d / target_name).is_dir()]
        if already:
            _log(
                f"[addon] {target_name} already installed in: "
                + ", ".join(str(d) for d in already)
                + " — skipping (use --force to reinstall)"
            )
        addon_dirs = [d for d in addon_dirs if d not in already]
        if not addon_dirs:
            return True

    # Every failure from here on prints this: a failed setup ends with "see
    # messages above for manual steps".
    manual_step = (
        f"[addon] manual step: download the addon zip from {IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install."
    )
    _log(f"[addon] querying {IMPORTLDRAW_LATEST_API} ...")
    try:
        asset_url = _find_addon_asset_url()
    except Exception as exc:  # noqa: BLE001
        _log(f"[addon] could not query GitHub release: {exc}")
        _log(manual_step)
        return False

    if not asset_url:
        # _find_addon_asset_url has logged why.
        _log(manual_step)
        return False

    _log(f"[addon] downloading {_printable(asset_url)} ...")
    try:
        req = urllib.request.Request(asset_url, headers={"User-Agent": "ldraw-mcp"})
        with _urlopen_https(req, timeout=120) as resp:
            data = resp.read()
    except Exception as exc:  # noqa: BLE001
        _log(f"[addon] download FAILED: {exc}")
        _log(manual_step)
        return False

    ok = True
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            prefix = _addon_root_in_zip(zf)
            if prefix is None:
                _log("[addon] could not locate the addon package inside the zip")
                _log(manual_step)
                return False
            rels = [
                (n, n[len(prefix) :])
                for n in zf.namelist()
                if n.startswith(prefix) and not n.endswith("/") and n[len(prefix) :]
            ]
            for addon_dir in addon_dirs:
                dest = addon_dir / target_name
                plan = [(member, _contained(dest, rel)) for member, rel in rels]
                # A folder the filesystem refuses (not writable, a component
                # that is a file, a symlink loop) fails on its own: the
                # folders after it still get the addon. Whatever the run made
                # for this folder, the addons folder itself included, is
                # removed unless the package ends up in place.
                made: list[Path] = []
                installed = False
                try:
                    _make_dirs(addon_dir, made)
                    _log(f"[addon] installing into {dest}")
                    made += _extract(zf, plan)
                    installed = (dest / "__init__.py").exists()
                    if not installed:
                        _log(
                            f"[addon] WARNING: {dest}/__init__.py missing after install"
                        )
                        ok = False
                except OSError as exc:
                    _log(f"[addon] could not install into {dest}: {exc}")
                    ok = False
                finally:
                    if not installed:
                        _undo(made)
    # The filesystem refusing a member (#41) is caught per folder above; an
    # OSError that reaches here came from reading the archive itself.
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        _log(f"[addon] refusing the downloaded archive: {exc}")
        _log(manual_step)
        return False
    if ok:
        _log(
            "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed."
        )
    else:
        _log(manual_step)
    return ok


def _folder_argument(value: str) -> str:
    # Path("") is Path("."): `--ldraw-dir "$UNSET"` would unpack the whole
    # library into the working directory.
    if not value:
        raise argparse.ArgumentTypeError("an empty value names no folder")
    return value


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ldraw-mcp-setup",
        description="Install the LDraw parts library and ImportLDraw Blender addon.",
    )
    # The default is worked out after parsing, from the same `~` as a typed
    # value: computed here, Path.home() ran even when --ldraw-dir named the
    # folder, and with no home folder the command died in a traceback.
    parser.add_argument(
        "--ldraw-dir",
        type=_folder_argument,
        help="Where to install the LDraw parts library "
        "(default: $LDRAW_LIBRARY_PATH if set, else ~/.ldraw)",
    )
    parser.add_argument(
        "--skip-library", action="store_true", help="Don't install the LDraw library"
    )
    parser.add_argument(
        "--skip-addon", action="store_true", help="Don't install the ImportLDraw addon"
    )
    parser.add_argument(
        "--force", action="store_true", help="Reinstall even if present"
    )
    args = parser.parse_args()
    if args.ldraw_dir is None:
        args.ldraw_dir = os.environ.get("LDRAW_LIBRARY_PATH") or "~/.ldraw"

    try:
        ldraw_dir = Path(args.ldraw_dir).expanduser()
    except RuntimeError:
        # `~name` for a user that does not exist (a shell leaves it as typed),
        # or `~` with no HOME: expanduser has no folder to give.
        parser.error(
            f"library folder {args.ldraw_dir!r} starts with a ~ that names no home folder"
        )
    ok = True

    if not args.skip_library:
        ok = install_ldraw_library(ldraw_dir, force=args.force) and ok

    if not args.skip_addon:
        ok = (
            install_importldraw_addon(detect_blender_addon_dirs(), force=args.force)
            and ok
        )

    _log("")
    if ok:
        _log("Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)")
        _log(
            'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"'
        )
    else:
        _log("Setup finished with warnings — see messages above for manual steps.")
        sys.exit(1)


if __name__ == "__main__":
    main()
