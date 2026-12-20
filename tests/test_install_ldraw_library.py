"""`setup_cli.install_ldraw_library`: the request, every line it logs, every path it writes.

38 of its 90 mutants survived the nightly run (#40). Its tests checked what it
returned, whether it fetched anything, and one extracted file. No test that
expected an install saw an archive with directory entries (as `zip -r` writes
one), a member two directories deep, a member whose directory already exists,
`--force` over a library that is already there, or a library directory whose
parent does not exist yet. None saw the request's timeout, any line the
function logs, or an archive with no `parts/` in it.

Every network call goes to a spy that records it and serves the archive from
memory: nothing leaves the process. Every install target is under `tmp_path`.
"""

import io
import urllib.error
import zipfile

from ldraw_mcp import setup_cli

URL = "https://library.ldraw.org/library/updates/complete.zip"
MIB = 1024 * 1024
BRICK = b"0 Brick  2 x  4\n"


def _zip(members):
    """An archive of `members` (name -> bytes), written in the order given.

    A name ending in "/" is a directory entry. Members are stored, not
    compressed, so the archive's size is its members' sizes plus headers whose
    size does not depend on the content.
    """
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _serve(monkeypatch, outcome):
    """Answer every `urlopen` call with `outcome` and return the calls made.

    Bytes are served as the response body; an exception is raised instead.
    Each call is recorded as its (args, kwargs).
    """
    calls = []

    def fake_urlopen(*args, **kwargs):
        calls.append((args, kwargs))
        if isinstance(outcome, Exception):
            raise outcome
        return io.BytesIO(outcome)

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake_urlopen)
    return calls


def _tree(root):
    """Every path under `root`: a directory as "rel/" -> None, a file as "rel" -> bytes."""
    tree = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_dir():
            tree[rel + "/"] = None
        else:
            tree[rel] = path.read_bytes()
    return tree


def _lines(*lines):
    return "".join(line + "\n" for line in lines)


def _installed(lib, megabytes=0):
    """What a successful install prints."""
    return _lines(
        f"[ldraw] downloading {URL} ...",
        f"[ldraw] unzipping ({megabytes} MB) ...",
        f"[ldraw] installed at {lib}",
    )


def test_the_download_is_one_call_for_the_library_with_a_120s_timeout(
    monkeypatch, tmp_path
):
    calls = _serve(monkeypatch, _zip({"ldraw/parts/3001.dat": BRICK}))

    assert setup_cli.install_ldraw_library(tmp_path / "ldraw") is True

    # Compared whole: the URL, and a finite timeout. With timeout=None a server
    # that stops sending would hang the setup for good.
    assert calls == [((URL,), {"timeout": 120})]


def test_an_install_logs_each_step_and_writes_every_member_under_the_library(
    monkeypatch, capsys, tmp_path
):
    # No directory entries (zip tools may leave them out), so every directory
    # is made from a member's path. LDConfig.ldr goes in the library directory,
    # which exists by then; parts/ gets a second member once it exists; p/48/
    # is two directories that do not exist yet.
    _serve(
        monkeypatch,
        _zip(
            {
                "ldraw/LDConfig.ldr": b"0 LDraw.org Configuration File\n",
                "ldraw/parts/3001.dat": BRICK,
                "ldraw/parts/3003.dat": b"0 Brick  2 x  2\n",
                "ldraw/p/48/1-4cyli.dat": b"0 Hi-Res Cylinder 0.25\n",
            }
        ),
    )
    # A first install: the library's parent directory does not exist either.
    lib = tmp_path / "home" / ".ldraw"

    assert setup_cli.install_ldraw_library(lib) is True

    assert capsys.readouterr().out == _installed(lib)
    assert _tree(lib) == {
        "LDConfig.ldr": b"0 LDraw.org Configuration File\n",
        "p/": None,
        "p/48/": None,
        "p/48/1-4cyli.dat": b"0 Hi-Res Cylinder 0.25\n",
        "parts/": None,
        "parts/3001.dat": BRICK,
        "parts/3003.dat": b"0 Brick  2 x  2\n",
    }


def test_directory_entries_are_made_as_directories_even_when_nothing_is_in_them(
    monkeypatch, capsys, tmp_path
):
    # Directory entries, with `ldraw/` itself first, as `zip -r` writes them.
    # models/ has no members. p/48/ has an entry and p/ has none: the format
    # does not require one, so p/ is made on the way.
    _serve(
        monkeypatch,
        _zip(
            {
                "ldraw/": b"",
                "ldraw/models/": b"",
                "ldraw/p/48/": b"",
                "ldraw/parts/": b"",
                "ldraw/parts/3001.dat": BRICK,
            }
        ),
    )
    lib = tmp_path / "ldraw"

    assert setup_cli.install_ldraw_library(lib) is True

    assert capsys.readouterr().out == _installed(lib)
    assert _tree(lib) == {
        "models/": None,
        "p/": None,
        "p/48/": None,
        "parts/": None,
        "parts/3001.dat": BRICK,
    }


def test_a_library_already_there_is_skipped_unless_forced_and_force_installs_over_it(
    monkeypatch, capsys, tmp_path
):
    def release(month):
        return _zip(
            {
                "ldraw/": b"",
                "ldraw/LDConfig.ldr": f"0 LDConfig {month}\n".encode(),
                "ldraw/parts/": b"",
                "ldraw/parts/3001.dat": f"0 Brick {month}\n".encode(),
            }
        )

    lib = tmp_path / "ldraw"
    calls = _serve(monkeypatch, release("2026-01"))
    assert setup_cli.install_ldraw_library(lib) is True
    assert capsys.readouterr().out == _installed(lib)
    assert calls == [((URL,), {"timeout": 120})]
    january = {
        "LDConfig.ldr": b"0 LDConfig 2026-01\n",
        "parts/": None,
        "parts/3001.dat": b"0 Brick 2026-01\n",
    }
    assert _tree(lib) == january

    # Run again: the library is there, so nothing is fetched or written.
    calls = _serve(monkeypatch, release("2026-02"))
    assert setup_cli.install_ldraw_library(lib) is True
    assert capsys.readouterr().out == (
        f"[ldraw] library already present at {lib} — skipping\n"
    )
    assert calls == []
    assert _tree(lib) == january

    # --force: the new archive goes over the old library, where every
    # directory and file it names already exists.
    assert setup_cli.install_ldraw_library(lib, force=True) is True
    assert capsys.readouterr().out == _installed(lib)
    assert calls == [((URL,), {"timeout": 120})]
    assert _tree(lib) == {
        "LDConfig.ldr": b"0 LDConfig 2026-02\n",
        "parts/": None,
        "parts/3001.dat": b"0 Brick 2026-02\n",
    }


def test_a_failed_download_is_logged_with_the_manual_step(
    monkeypatch, capsys, tmp_path
):
    # The valid path, in the same test: a download that works installs.
    ok = tmp_path / "ok"
    _serve(monkeypatch, _zip({"ldraw/parts/3001.dat": BRICK}))
    assert setup_cli.install_ldraw_library(ok) is True
    assert capsys.readouterr().out == _installed(ok)
    assert _tree(ok) == {"parts/": None, "parts/3001.dat": BRICK}

    lib = tmp_path / "ldraw"
    offline = urllib.error.URLError("[Errno -3] Temporary failure in name resolution")
    _serve(monkeypatch, offline)

    assert setup_cli.install_ldraw_library(lib) is False

    assert capsys.readouterr().out == _lines(
        f"[ldraw] downloading {URL} ...",
        "[ldraw] download FAILED: "
        "<urlopen error [Errno -3] Temporary failure in name resolution>",
        "[ldraw] manual step: download complete.zip from",
        f"          {URL}",
        f"        and unzip it so that {lib}/parts/ exists.",
    )
    assert _tree(lib) == {}


def test_a_download_that_is_not_a_zip_is_refused_with_the_manual_step(
    monkeypatch, capsys, tmp_path
):
    # The valid path, in the same test: a zip that holds the library installs.
    ok = tmp_path / "ok"
    _serve(monkeypatch, _zip({"ldraw/parts/3001.dat": BRICK}))
    assert setup_cli.install_ldraw_library(ok) is True
    assert capsys.readouterr().out == _installed(ok)
    assert _tree(ok) == {"parts/": None, "parts/3001.dat": BRICK}

    lib = tmp_path / "ldraw"
    _serve(monkeypatch, b"<html>502 Bad Gateway</html>")

    assert setup_cli.install_ldraw_library(lib) is False

    assert capsys.readouterr().out == _lines(
        f"[ldraw] downloading {URL} ...",
        "[ldraw] unzipping (0 MB) ...",
        "[ldraw] refusing the downloaded archive: File is not a zip file",
        "[ldraw] manual step: download complete.zip from",
        f"          {URL}",
        f"        and unzip it so that {lib}/parts/ exists.",
    )
    assert _tree(lib) == {}


def test_an_archive_with_no_parts_directory_fails_and_names_where_it_looked(
    monkeypatch, capsys, tmp_path
):
    # The valid paths, in the same test. Only a top-level ldraw/ is stripped,
    # so parts/ may sit under it or at the top of the archive.
    for top, ok in (("ldraw/", tmp_path / "ok"), ("", tmp_path / "ok-bare")):
        _serve(monkeypatch, _zip({f"{top}parts/3001.dat": BRICK}))
        assert setup_cli.install_ldraw_library(ok) is True, top
        assert capsys.readouterr().out == _installed(ok), top
        assert _tree(ok) == {"parts/": None, "parts/3001.dat": BRICK}, top

    # The library one level too deep, as a zip of the folder above ldraw/ holds it.
    lib = tmp_path / "ldraw"
    _serve(monkeypatch, _zip({"complete/ldraw/parts/3001.dat": BRICK}))

    assert setup_cli.install_ldraw_library(lib) is False

    assert capsys.readouterr().out == _lines(
        f"[ldraw] downloading {URL} ...",
        "[ldraw] unzipping (0 MB) ...",
        f"[ldraw] extraction finished but {lib}/parts/ not found — check layout",
    )
    # Extracted as named: the layout the message asks the user to check.
    assert _tree(lib) == {
        "complete/": None,
        "complete/ldraw/": None,
        "complete/ldraw/parts/": None,
        "complete/ldraw/parts/3001.dat": BRICK,
    }


def test_the_archive_size_is_logged_in_whole_mebibytes_rounded_down(
    monkeypatch, capsys, tmp_path
):
    name = "ldraw/parts/3001.dat"
    headers = len(_zip({name: b""}))
    for size, megabytes in ((MIB - 1, 0), (MIB, 1)):
        archive = _zip({name: b"0" * (size - headers)})
        assert len(archive) == size
        _serve(monkeypatch, archive)
        lib = tmp_path / str(size)

        assert setup_cli.install_ldraw_library(lib) is True, size

        # Only short strings are compared, never a 1 MiB value: under CI=true,
        # pytest explaining a failed comparison of one can outlast mutmut's
        # per-mutant timeout, and the kill is then recorded as a timeout.
        assert capsys.readouterr().out == _installed(lib, megabytes), size


def test_a_forced_reinstall_whose_member_fails_its_crc_keeps_the_old_file_and_no_copy(
    monkeypatch, capsys, tmp_path
):
    """--force writes a member that replaces a file beside it first and moves
    it over only once it has read back whole. A member that fails its CRC
    leaves the old file as it was and the unfinished copy is removed."""

    def release(month):
        return _zip(
            {
                "ldraw/LDConfig.ldr": f"0 LDConfig {month}\n".encode(),
                "ldraw/parts/3001.dat": f"0 Brick {month}\n".encode(),
            }
        )

    lib = tmp_path / "ldraw"
    _serve(monkeypatch, release("2026-01"))
    assert setup_cli.install_ldraw_library(lib) is True
    capsys.readouterr()

    # Positive control: an intact archive forced over it replaces both files,
    # and leaves nothing else in the folder.
    _serve(monkeypatch, release("2026-02"))
    assert setup_cli.install_ldraw_library(lib, force=True) is True
    assert capsys.readouterr().out == _installed(lib)
    assert _tree(lib) == {
        "LDConfig.ldr": b"0 LDConfig 2026-02\n",
        "parts/": None,
        "parts/3001.dat": b"0 Brick 2026-02\n",
    }

    # The same release with one stored byte of 3001.dat changed: the bytes
    # read back, the CRC does not match.
    damaged = bytearray(release("2026-03"))
    at = damaged.index(b"0 Brick 2026-03\n")
    damaged[at] ^= 0x01
    _serve(monkeypatch, bytes(damaged))
    assert setup_cli.install_ldraw_library(lib, force=True) is False
    assert capsys.readouterr().out.splitlines()[2] == (
        "[ldraw] refusing the downloaded archive: "
        "Bad CRC-32 for file 'ldraw/parts/3001.dat'"
    )
    assert _tree(lib) == {
        "LDConfig.ldr": b"0 LDConfig 2026-03\n",
        "parts/": None,
        "parts/3001.dat": b"0 Brick 2026-02\n",
    }
