"""CLI audit: the two console scripts and the Blender-side argument parser.

What a person at a terminal sees: exit status, what lands on stdout and what on
stderr, whether `--help` tells the truth, and what a bad flag or a missing
value does.

Where the real command is cheap to run it is run (`python -m` the module, in a
subprocess with HOME in `tmp_path`): the argument parser, `sys.exit` and the
console are the system boundary here, and a monkeypatched `sys.argv` does not
drive them. Every such run is one that needs no network: the proxy variables
point at a closed port, so an attempt fails fast instead of reaching out, and
the exact output proves no attempt was made. Runs that do download are
in-process, with `urllib.request.urlopen` replaced and the archives built in
memory. No Blender is started or touched.

Tests marked `xfail(strict=True)` reproduce a bug that is still in the code;
each one's reason names it. Their positive control runs first, so a broken
legitimate path fails before the bug's assertion is reached, and the same
path is also checked by a passing test here.
"""

import io
import json
import os
import re
import shlex
import subprocess
import sys
import zipfile
from pathlib import Path

import blender_fake
import pytest

from ldraw_mcp import setup_cli

SETUP_USAGE = (
    "usage: ldraw-mcp-setup [-h] [--ldraw-dir LDRAW_DIR] [--skip-library] "
    "[--skip-addon] [--force]\n"
)
COMPLETE = (
    "\n"
    "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
    'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"\n'
)
WARNINGS = "\nSetup finished with warnings — see messages above for manual steps.\n"
NO_ADDON_DIRS = (
    "[addon] no Blender addons directory detected under "
    "~/.config/blender/<version>/scripts/addons/.\n"
    "[addon] manual step: launch Blender once (creates the config dir), "
    "then re-run ldraw-mcp-setup, OR install the addon by hand:\n"
    f"          download the latest release zip from {setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
    "          and use Blender > Edit > Preferences > Add-ons > Install.\n"
)
DEAD_PROXY = "http://127.0.0.1:9"  # discard port: nothing listens there


def _env(home):
    """A child environment with HOME in tmp_path and no way to reach a network."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("LDRAW_LIBRARY_PATH", "FORCE_COLOR", "PYTHONSTARTUP")
    }
    env.update(
        HOME=str(home),
        COLUMNS="200",
        NO_COLOR="1",
        PYTHONIOENCODING="utf-8",
        http_proxy=DEAD_PROXY,
        https_proxy=DEAD_PROXY,
        HTTP_PROXY=DEAD_PROXY,
        HTTPS_PROXY=DEAD_PROXY,
        no_proxy="",
        NO_PROXY="",
    )
    return env


def _run(module, *argv, home, stdin=None, timeout=60):
    """Run `python -m <module> argv...` for real; (exit status, stdout, stderr)."""
    proc = subprocess.run(
        [sys.executable, "-m", module, *argv],
        input=stdin,
        stdin=None if stdin is not None else subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=_env(home),
        cwd=home,  # nothing in the working directory can shadow the package
        timeout=timeout,
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


@pytest.fixture
def home(monkeypatch, tmp_path):
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    return h


# ------------------------------------------------------------ ldraw-mcp-setup


def test_setup_unknown_flag_exits_2_on_stderr_and_installs_nothing(home):
    status, out, err = _run("ldraw_mcp.setup_cli", "--bogus", home=home)
    assert (status, out) == (2, "")
    assert err == (
        SETUP_USAGE + "ldraw-mcp-setup: error: unrecognized arguments: --bogus\n"
    )
    assert sorted(p.name for p in home.iterdir()) == []

    # Positive control, same test: both steps skipped is a clean success on
    # stdout alone, exit 0.
    status, out, err = _run(
        "ldraw_mcp.setup_cli", "--skip-library", "--skip-addon", home=home
    )
    assert (status, out, err) == (0, COMPLETE, "")


def test_setup_ldraw_dir_without_a_value_exits_2_naming_the_option(home):
    status, out, err = _run(
        "ldraw_mcp.setup_cli", "--skip-addon", "--ldraw-dir", home=home
    )
    assert (status, out) == (2, "")
    assert err == (
        SETUP_USAGE
        + "ldraw-mcp-setup: error: argument --ldraw-dir: expected one argument\n"
    )

    # Positive control: given a value (an installed library, so nothing is
    # downloaded) the same command succeeds and says it skipped.
    lib = home / "lib"
    (lib / "parts").mkdir(parents=True)
    status, out, err = _run(
        "ldraw_mcp.setup_cli", "--skip-addon", "--ldraw-dir", str(lib), home=home
    )
    assert (status, err) == (0, "")
    assert out == f"[ldraw] library already present at {lib} — skipping\n" + COMPLETE


def test_setup_ambiguous_abbreviation_is_refused_and_a_unique_one_is_accepted(home):
    status, out, err = _run(
        "ldraw_mcp.setup_cli", "--skip", "--skip-library", home=home
    )
    assert (status, out) == (2, "")
    assert err == (
        SETUP_USAGE + "ldraw-mcp-setup: error: ambiguous option: --skip could "
        "match --skip-library, --skip-addon\n"
    )

    # Positive control: a prefix that names one option is that option.
    status, out, err = _run("ldraw_mcp.setup_cli", "--skip-l", "--skip-a", home=home)
    assert (status, out, err) == (0, COMPLETE, "")


def test_setup_failed_step_exits_1_with_manual_steps_and_no_network(home):
    # No ~/.config/blender: the addon step fails before any download, prints
    # its manual step, and the run exits 1. The proxy is dead, so had it tried
    # a download the output would carry a "could not query" line instead.
    status, out, err = _run("ldraw_mcp.setup_cli", "--skip-library", home=home)
    assert (status, err) == (1, "")
    assert out == NO_ADDON_DIRS + WARNINGS

    # Positive control: the same home with the addon already installed under a
    # Blender version directory is detected, skipped, and exits 0.
    addons = home / ".config" / "blender" / "4.2" / "scripts" / "addons"
    (addons / "io_scene_importldraw").mkdir(parents=True)
    status, out, err = _run("ldraw_mcp.setup_cli", "--skip-library", home=home)
    assert (status, err) == (0, "")
    assert out == (
        f"[addon] io_scene_importldraw already installed in: {addons}"
        " — skipping (use --force to reinstall)\n" + COMPLETE
    )


def _zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


ADDON_URL = "https://downloads.invalid/importldraw-1.2.zip"


class _Network:
    """`urllib.request.urlopen` serving the three downloads setup makes."""

    def __init__(self):
        self.urls = []
        self.bodies = {
            setup_cli.LDRAW_LIBRARY_URL: _zip(
                {
                    "ldraw/": b"",
                    "ldraw/LDConfig.ldr": b"0 LDraw.org Configuration File\n",
                    "ldraw/parts/3001.dat": b"0 Brick  2 x  4\n",
                }
            ),
            setup_cli.IMPORTLDRAW_LATEST_API: json.dumps(
                {
                    "assets": [
                        {"name": "notes.txt", "browser_download_url": "https://x/n"},
                        {
                            "name": "importldraw-1.2.zip",
                            "browser_download_url": ADDON_URL,
                        },
                    ],
                    "zipball_url": "https://api.github.invalid/zipball",
                }
            ).encode(),
            ADDON_URL: _zip(
                {
                    "io_scene_importldraw/__init__.py": b"bl_info = {}\n",
                    "io_scene_importldraw/loadldraw/__init__.py": b"",
                    "io_scene_importldraw/loadldraw/loadldraw.py": b"# loader\n",
                }
            ),
        }

    def urlopen(self, req, *args, **kwargs):
        url = req if isinstance(req, str) else req.full_url
        self.urls.append(url)
        return io.BytesIO(self.bodies[url])


def test_setup_end_to_end_installs_both_into_tmp_and_a_rerun_downloads_nothing(
    monkeypatch, home, capsys
):
    net = _Network()
    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", net.urlopen)
    addons = home / ".config" / "blender" / "4.2" / "scripts" / "addons"
    addons.mkdir(parents=True)
    lib = home / "lib"
    monkeypatch.setattr("sys.argv", ["ldraw-mcp-setup", "--ldraw-dir", str(lib)])

    setup_cli.main()  # success returns; failure is sys.exit(1)

    assert net.urls == [
        setup_cli.LDRAW_LIBRARY_URL,
        setup_cli.IMPORTLDRAW_LATEST_API,
        ADDON_URL,
    ]
    dest = addons / "io_scene_importldraw"
    assert capsys.readouterr() == (
        f"[ldraw] downloading {setup_cli.LDRAW_LIBRARY_URL} ...\n"
        "[ldraw] unzipping (0 MB) ...\n"
        f"[ldraw] installed at {lib}\n"
        f"[addon] querying {setup_cli.IMPORTLDRAW_LATEST_API} ...\n"
        f"[addon] downloading {ADDON_URL} ...\n"
        f"[addon] installing into {dest}\n"
        "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed.\n"
        + COMPLETE,
        "",
    )
    assert (lib / "parts" / "3001.dat").read_bytes() == b"0 Brick  2 x  4\n"
    assert not (lib / "ldraw").exists()  # the archive's top folder is stripped
    assert sorted(p.relative_to(dest).as_posix() for p in dest.rglob("*")) == [
        "__init__.py",
        "loadldraw",
        "loadldraw/__init__.py",
        "loadldraw/loadldraw.py",
    ]

    # Negative half, same test: run again without --force and nothing is
    # fetched; both steps say they skipped.
    net.urls.clear()
    setup_cli.main()
    assert net.urls == []
    assert capsys.readouterr().out == (
        f"[ldraw] library already present at {lib} — skipping\n"
        f"[addon] io_scene_importldraw already installed in: {addons}"
        " — skipping (use --force to reinstall)\n" + COMPLETE
    )


@pytest.mark.xfail(
    sys.version_info < (3, 14),
    strict=True,
    reason="setup_cli.py:54 ldraw_library_present calls is_dir() outside any "
    "handler; before 3.14 it raises ENAMETOOLONG for a too-long --ldraw-dir, "
    "so setup dies with a traceback and the addon step never runs",
)
def test_setup_too_long_library_dir_is_refused_cleanly_and_the_addon_step_still_runs(
    home,
):
    # Positive control first: a library that is present is skipped, exit 0.
    ok = home / "ok"
    (ok / "parts").mkdir(parents=True)
    status, out, err = _run(
        "ldraw_mcp.setup_cli", "--skip-addon", "--ldraw-dir", str(ok), home=home
    )
    assert (status, out, err) == (
        0,
        f"[ldraw] library already present at {ok} — skipping\n" + COMPLETE,
        "",
    )

    # One path component past NAME_MAX (255 on Linux). The library step must
    # refuse it the way it refuses any folder it cannot create (the mkdir
    # handler's message), and the run go on to the addon step.
    too_long = home / ("a" * 300)
    status, out, err = _run(
        "ldraw_mcp.setup_cli", "--ldraw-dir", str(too_long), home=home
    )
    assert "Traceback" not in err
    assert (status, err) == (1, "")
    assert out == (
        f"[ldraw] cannot create the library folder {too_long}: File name too long\n"
        "[ldraw] manual step: re-run with --ldraw-dir (or LDRAW_LIBRARY_PATH) "
        "naming a folder that can be created\n" + NO_ADDON_DIRS + WARNINGS
    )


class _LibrarySpy:
    def __init__(self, monkeypatch):
        self.dirs = []
        monkeypatch.setattr(setup_cli, "install_ldraw_library", self._install)

    def _install(self, ldraw_dir, force=False):
        self.dirs.append(ldraw_dir)
        return True


@pytest.mark.xfail(
    strict=True,
    reason="setup_cli.py:280/295 --ldraw-dir '' becomes Path('.'): the library "
    "is installed into the current directory, while an empty "
    "LDRAW_LIBRARY_PATH is treated as unset",
)
def test_setup_empty_ldraw_dir_is_not_the_current_directory(monkeypatch, home):
    spy = _LibrarySpy(monkeypatch)

    # Positive control first: a non-empty value reaches the installer as given,
    # and an empty LDRAW_LIBRARY_PATH falls back to ~/.ldraw.
    monkeypatch.setattr(
        "sys.argv", ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", "sub"]
    )
    setup_cli.main()
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "")
    monkeypatch.setattr("sys.argv", ["ldraw-mcp-setup", "--skip-addon"])
    setup_cli.main()
    assert spy.dirs == [Path("sub"), home / ".ldraw"]

    # `--ldraw-dir "$UNSET_VAR"`: refused (exit 2) or the default, but never
    # the working directory, which is where complete.zip would be unpacked.
    spy.dirs.clear()
    monkeypatch.setattr(
        "sys.argv", ["ldraw-mcp-setup", "--skip-addon", "--ldraw-dir", ""]
    )
    try:
        setup_cli.main()
    except SystemExit as exc:
        assert exc.code == 2
    assert Path(".") not in spy.dirs
    assert spy.dirs in ([], [home / ".ldraw"])


@pytest.mark.xfail(
    strict=True,
    reason="setup_cli.py:281 --help says '(default: ~/.ldraw)' even when "
    "LDRAW_LIBRARY_PATH is set and is the real default",
)
def test_setup_help_states_the_default_library_dir_that_is_used(
    monkeypatch, home, capsys
):
    env_lib = str(home / "from-env")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", env_lib)

    # Positive control first: with the variable set, it IS the default.
    spy = _LibrarySpy(monkeypatch)
    monkeypatch.setattr("sys.argv", ["ldraw-mcp-setup", "--skip-addon"])
    setup_cli.main()
    assert spy.dirs == [Path(env_lib)]
    capsys.readouterr()

    monkeypatch.setattr("sys.argv", ["ldraw-mcp-setup", "--help"])
    with pytest.raises(SystemExit) as info:
        setup_cli.main()
    assert info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    # The help must not name a default that is not the one used, and must
    # tell the reader where the real one comes from.
    assert "(default: ~/.ldraw)" not in help_text
    assert "LDRAW_LIBRARY_PATH" in help_text or env_lib in help_text


# ------------------------------------------------------------------ ldraw-mcp

INITIALIZE = (
    json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "cli-audit", "version": "0"},
            },
        }
    )
    + "\n"
)


def _initialize_reply(home):
    status, out, err = _run("ldraw_mcp.server", home=home, stdin=INITIALIZE)
    assert status == 0, err
    reply = json.loads(out.splitlines()[0])
    return reply


def test_server_answers_initialize_over_stdio_with_its_name_and_version(home):
    from ldraw_mcp import __version__

    reply = _initialize_reply(home)
    assert (reply["id"], reply["result"]["serverInfo"]) == (
        1,
        {"name": "ldraw", "version": __version__},
    )
    assert reply["result"]["protocolVersion"] == "2025-06-18"

    # Negative control, same test: a line that is not JSON-RPC gets no result
    # with id 1 (the server does not invent an answer).
    status, out, err = _run("ldraw_mcp.server", home=home, stdin="not json\n")
    assert status == 0, err
    assert '"result"' not in out


@pytest.mark.xfail(
    strict=True,
    reason="server.py:259 main() never parses argv: `ldraw-mcp --help` prints "
    "nothing and starts the stdio server (blocks on a terminal), and an unknown "
    "flag exits 0",
)
def test_server_help_prints_usage_and_an_unknown_flag_exits_2(home):
    # Positive control first: with no arguments it is the stdio server.
    assert _initialize_reply(home)["result"]["serverInfo"]["name"] == "ldraw"

    status, out, err = _run("ldraw_mcp.server", "--help", home=home)
    assert (status, out.startswith("usage: ")) == (0, True)

    status, out, err = _run("ldraw_mcp.server", "--bogus", home=home)
    assert status == 2
    assert "unrecognized arguments: --bogus" in err


# ------------------------------------------------- blender_script.parse_args

BLENDER = ["blender", "-b", "--factory-startup", "-P", "/x/blender_script.py", "--"]


@pytest.fixture
def script(monkeypatch, home):
    return blender_fake.load(monkeypatch)


def _parse(monkeypatch, script, argv):
    monkeypatch.setattr("sys.argv", argv)
    return vars(script.parse_args())


def test_blender_script_non_integer_samples_exits_2_naming_option_and_value(
    monkeypatch, script, capsys
):
    with pytest.raises(SystemExit) as info:
        _parse(
            monkeypatch,
            script,
            BLENDER + ["--ldr", "m", "--out", "v", "--samples", "8.5"],
        )
    assert info.value.code == 2
    err = capsys.readouterr().err
    assert err.splitlines()[-1].endswith(
        "error: argument --samples: invalid int value: '8.5'"
    )

    # Positive control: an integer is read as one.
    assert (
        _parse(
            monkeypatch,
            script,
            BLENDER + ["--ldr", "m", "--out", "v", "--samples", "8"],
        )["samples"]
        == 8
    )


def _documented_script_args(script):
    """The script's own arguments from the usage line in its docstring."""
    match = re.search(r"blender -b -P blender_script\.py --\s+(.+)", script.__doc__)
    assert match, script.__doc__
    without_optional = re.sub(r"\[[^\]]*\]", "", match.group(1))
    return shlex.split(without_optional)


@pytest.mark.xfail(
    # 3.14's argparse takes "-60,120" as the option's value; the Python that
    # Blender bundles is older, and there the documented line is refused.
    sys.version_info < (3, 14),
    strict=True,
    reason="blender_script.py:6 documents `--azimuths -60,120`, which argparse "
    "before Python 3.14 reads as an unknown option: the documented command "
    "exits 2 with '--azimuths: expected one argument'",
)
def test_blender_script_documented_usage_line_parses(monkeypatch, script, capsys):
    documented = _documented_script_args(script)
    # The extraction found the usage line, not some other text.
    assert documented[:4] == ["--ldr", "model.ldr", "--out", "/dir/prefix"]

    # Positive control first: the `=` form render.py passes reads the same
    # value.
    args = _parse(
        monkeypatch,
        script,
        BLENDER + ["--ldr", "model.ldr", "--out", "/dir/prefix", "--azimuths=-60,120"],
    )
    assert (args["ldr"], args["out"], args["azimuths"]) == (
        "model.ldr",
        "/dir/prefix",
        [-60.0, 120.0],
    )

    args = _parse(monkeypatch, script, BLENDER + documented)
    assert (args["ldr"], args["out"], args["azimuths"]) == (
        "model.ldr",
        "/dir/prefix",
        [-60.0, 120.0],
    )
