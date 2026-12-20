"""`setup_cli.main`, the `ldraw-mcp-setup` command: its options, what it installs, what it prints and its exit status.

No test called it, so all 103 of its mutants had no test at all in the nightly
run (#40). It is the whole of the setup command a user runs.

The two installers and the addon-directory detection are replaced by spies that
record their arguments and return a chosen result: nothing is downloaded and
no Blender configuration is touched (each installer has its own tests). HOME
is `tmp_path`, so the default library directory is resolved by the real
`Path.home()` without reading the real one.
"""

import pytest

from ldraw_mcp import setup_cli

HELP = """\
usage: ldraw-mcp-setup [-h] [--ldraw-dir LDRAW_DIR] [--skip-library] [--skip-addon] [--force]

Install the LDraw parts library and ImportLDraw Blender addon.

options:
  -h, --help            show this help message and exit
  --ldraw-dir LDRAW_DIR
                        Where to install the LDraw parts library (default: $LDRAW_LIBRARY_PATH if set, else ~/.ldraw)
  --skip-library        Don't install the LDraw library
  --skip-addon          Don't install the ImportLDraw addon
  --force               Reinstall even if present
"""

COMPLETE = (
    "\n"
    "Setup complete. Verify with:  ldraw-mcp   (then call check_renderer)\n"
    'Or:  python -c "from ldraw_mcp.render import is_available; print(is_available())"\n'
)
WARNINGS = "\nSetup finished with warnings — see messages above for manual steps.\n"


@pytest.fixture
def home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    # The help text is compared whole: a fixed width, and no colour (3.14's
    # argparse colours help when it is forced to).
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    return tmp_path


class _Spies:
    def __init__(self, monkeypatch, library_ok=True, addon_ok=True):
        self.calls = []
        self.addon_dirs = [object()]  # a marker: main must pass on exactly this list

        def library(*args, **kwargs):
            self.calls.append(("library", args, kwargs))
            return library_ok

        def addon(*args, **kwargs):
            self.calls.append(("addon", args, kwargs))
            return addon_ok

        def detect(*args, **kwargs):
            self.calls.append(("detect", args, kwargs))
            return self.addon_dirs

        monkeypatch.setattr(setup_cli, "install_ldraw_library", library)
        monkeypatch.setattr(setup_cli, "install_importldraw_addon", addon)
        monkeypatch.setattr(setup_cli, "detect_blender_addon_dirs", detect)


def _main(monkeypatch, *argv):
    # argv[0] is not the program's name, so a parser that took its name from
    # it would print "setup_cli.py".
    monkeypatch.setattr("sys.argv", ["setup_cli.py", *argv])
    setup_cli.main()


def test_help_lists_every_option_under_the_commands_name(monkeypatch, home, capsys):
    spies = _Spies(monkeypatch)
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch, "--help")
    assert info.value.code == 0
    assert capsys.readouterr().out == HELP
    assert spies.calls == []


def test_by_default_both_are_installed_into_home_and_success_names_the_check(
    monkeypatch, home, capsys
):
    spies = _Spies(monkeypatch)
    _main(monkeypatch)  # returns: no SystemExit on success
    assert spies.calls == [
        ("library", (home / ".ldraw",), {"force": False}),
        ("detect", (), {}),
        ("addon", (spies.addon_dirs,), {"force": False}),
    ]
    assert capsys.readouterr().out == COMPLETE


def test_force_and_an_explicit_directory_reach_both_installers(
    monkeypatch, home, capsys
):
    spies = _Spies(monkeypatch)
    _main(monkeypatch, "--ldraw-dir", "~/lib/ldraw", "--force")
    assert spies.calls == [
        ("library", (home / "lib" / "ldraw",), {"force": True}),
        ("detect", (), {}),
        ("addon", (spies.addon_dirs,), {"force": True}),
    ]
    assert capsys.readouterr().out == COMPLETE


def test_the_library_directory_defaults_to_ldraw_library_path_when_it_is_set(
    monkeypatch, home, capsys
):
    spies = _Spies(monkeypatch)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(home / "from-env"))
    _main(monkeypatch, "--skip-addon")
    assert spies.calls == [("library", (home / "from-env",), {"force": False})]

    # Set but empty is not set: the home directory's .ldraw is the default.
    spies.calls.clear()
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "")
    _main(monkeypatch, "--skip-addon")
    assert spies.calls == [("library", (home / ".ldraw",), {"force": False})]
    assert capsys.readouterr().out == COMPLETE * 2


@pytest.mark.parametrize(
    ("flag", "kept"),
    [("--skip-library", ["detect", "addon"]), ("--skip-addon", ["library"])],
)
def test_a_skipped_step_is_not_run_and_the_other_still_is(
    monkeypatch, home, capsys, flag, kept
):
    spies = _Spies(monkeypatch)
    _main(monkeypatch, flag)
    assert [name for name, _, _ in spies.calls] == kept
    assert capsys.readouterr().out == COMPLETE


def test_skipping_both_steps_installs_nothing_and_succeeds(monkeypatch, home, capsys):
    spies = _Spies(monkeypatch)
    _main(monkeypatch, "--skip-library", "--skip-addon")
    assert spies.calls == []
    assert capsys.readouterr().out == COMPLETE


@pytest.mark.parametrize(
    ("library_ok", "addon_ok"), [(False, True), (True, False), (False, False)]
)
def test_any_failed_step_exits_1_after_both_have_run(
    monkeypatch, home, capsys, library_ok, addon_ok
):
    spies = _Spies(monkeypatch, library_ok=library_ok, addon_ok=addon_ok)
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch)
    assert info.value.code == 1
    # A failed library does not stop the addon from being tried.
    assert [name for name, _, _ in spies.calls] == ["library", "detect", "addon"]
    assert capsys.readouterr().out == WARNINGS

    # Positive control, same test: the same run with both steps working
    # returns normally and prints the success lines.
    _Spies(monkeypatch)
    _main(monkeypatch)
    assert capsys.readouterr().out == COMPLETE


def test_a_failed_step_that_was_skipped_cannot_fail_the_run(monkeypatch, home, capsys):
    # The failing installer is skipped, so only the working one counts.
    _Spies(monkeypatch, library_ok=False)
    _main(monkeypatch, "--skip-library")
    assert capsys.readouterr().out == COMPLETE

    _Spies(monkeypatch, addon_ok=False)
    _main(monkeypatch, "--skip-addon")
    assert capsys.readouterr().out == COMPLETE

    # Control: not skipped, the same failure fails the run.
    _Spies(monkeypatch, addon_ok=False)
    with pytest.raises(SystemExit) as info:
        _main(monkeypatch)
    assert info.value.code == 1
    assert capsys.readouterr().out == WARNINGS
