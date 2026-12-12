"""`blender_script.parse_args`: the script's own options, after Blender's `--`.

No in-process test called it, so all 75 of its mutants had no test in the
nightly run (#40): the script runs inside a Blender subprocess, where mutmut
cannot see a call. `render.render_ldraw_report` builds this command line (its
tests compare that command whole); these read it back the way the script does.

`sys.argv` is set the way Blender leaves it: Blender's own options first, then
`--`, then the script's.

The parser does not name its program, so argparse does: from `sys.argv[0]`,
or on Python 3.14 from `__main__` when run as `python -m` (`python -m pytest`
here). `_prog()` asks argparse the same question rather than assume either.
"""

import argparse

import blender_fake
import pytest

BLENDER = ["blender", "-b", "--factory-startup", "-P", "/x/blender_script.py", "--"]

USAGE = (
    "usage: {prog} [-h] --ldr LDR --out OUT [--azimuths AZIMUTHS] "
    "[--elevation ELEVATION] [--samples SAMPLES] [--resolution RESOLUTION] "
    "[--ldraw-dir LDRAW_DIR]\n"
)
HELP = (
    USAGE
    + """
options:
  -h, --help            show this help message and exit
  --ldr LDR
  --out OUT             Output path prefix (no extension)
  --azimuths AZIMUTHS
  --elevation ELEVATION
  --samples SAMPLES
  --resolution RESOLUTION
  --ldraw-dir LDRAW_DIR
"""
)


@pytest.fixture
def script(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    return blender_fake.load(monkeypatch)


def _prog():
    return argparse.ArgumentParser().prog


def _parse(monkeypatch, script, argv):
    monkeypatch.setattr("sys.argv", argv)
    return vars(script.parse_args())


def test_every_option_the_renderer_passes_is_read_with_its_type(monkeypatch, script):
    args = _parse(
        monkeypatch,
        script,
        BLENDER
        + [
            "--ldr", "/m/model.ldr",
            "--out", "/t/view",
            "--azimuths=-60,120",
            "--elevation", "30",
            "--samples", "8",
            "--resolution", "64",
            "--ldraw-dir", "/lib/ldraw",
        ],
    )  # fmt: skip
    assert args == {
        "ldr": "/m/model.ldr",
        "out": "/t/view",
        "azimuths": "-60,120",
        "elevation": 30.0,
        "samples": 8,
        "resolution": 64,
        "ldraw_dir": "/lib/ldraw",
    }
    assert [type(args[k]) for k in ("elevation", "samples", "resolution")] == [
        float,
        int,
        int,
    ]


def test_with_only_the_required_options_every_other_takes_its_default(
    monkeypatch, script, tmp_path
):
    args = _parse(monkeypatch, script, BLENDER + ["--ldr", "m.ldr", "--out", "v"])
    assert args == {
        "ldr": "m.ldr",
        "out": "v",
        "azimuths": "-60,120",
        "elevation": 22.0,
        "samples": 32,
        "resolution": 800,
        "ldraw_dir": str(tmp_path / ".ldraw"),
    }
    assert type(args["elevation"]) is float


@pytest.mark.parametrize(
    ("given", "named"),
    [
        (["--out", "v"], "--ldr"),
        (["--ldr", "m.ldr"], "--out"),
        ([], "--ldr, --out"),
    ],
)
def test_a_missing_required_option_is_refused_by_name_and_both_given_is_not(
    monkeypatch, script, capsys, given, named
):
    with pytest.raises(SystemExit) as info:
        _parse(monkeypatch, script, BLENDER + given)
    assert info.value.code == 2
    assert capsys.readouterr().err == (
        USAGE.format(prog=_prog())
        + f"{_prog()}: error: the following arguments are required: {named}\n"
    )
    # Positive control, same test.
    assert (
        _parse(monkeypatch, script, BLENDER + ["--ldr", "m", "--out", "v"])["ldr"]
        == "m"
    )


def test_without_the_separator_blenders_own_options_are_not_read_as_the_scripts(
    monkeypatch, script, capsys
):
    # Blender's arguments alone, even ones that look like the script's, are
    # not the script's: with no `--` it has none, and the required two are missing.
    with pytest.raises(SystemExit) as info:
        _parse(monkeypatch, script, ["blender", "--ldr", "m.ldr", "--out", "v"])
    assert info.value.code == 2
    assert capsys.readouterr().err == (
        USAGE.format(prog=_prog())
        + f"{_prog()}: error: the following arguments are required: --ldr, --out\n"
    )


def test_help_names_every_option(monkeypatch, script, capsys):
    with pytest.raises(SystemExit) as info:
        _parse(monkeypatch, script, BLENDER + ["--help"])
    assert info.value.code == 0
    assert capsys.readouterr().out == HELP.format(prog=_prog())
