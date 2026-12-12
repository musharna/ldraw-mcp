"""`setup_cli.detect_blender_addon_dirs`: one addons path per Blender version directory.

No test called it, so all 16 of its mutants had no test at all in the nightly
run (#40). The setup CLI installs the addon into exactly the list this returns.

HOME points at `tmp_path`, so `Path.home()` resolves there through the real
`os.path.expanduser`: no real Blender configuration is read or written.
"""

from ldraw_mcp import setup_cli


def test_each_version_directory_gives_its_addons_path_in_name_order(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / ".config" / "blender"
    for version in ("4.2", "3.6"):
        (base / version / "config").mkdir(parents=True)
    # A file beside the version directories is not a Blender version.
    (base / "userpref.blend").write_text("")

    assert setup_cli.detect_blender_addon_dirs() == [
        base / "3.6" / "scripts" / "addons",
        base / "4.2" / "scripts" / "addons",
    ]
    # Detection creates nothing: the addons directories are made on install.
    assert not (base / "3.6" / "scripts").exists()


def test_without_a_blender_config_directory_nothing_is_detected(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert setup_cli.detect_blender_addon_dirs() == []

    # A path named like the directory but holding a file is not one either.
    (tmp_path / ".config").mkdir()
    (tmp_path / ".config" / "blender").write_text("")
    assert setup_cli.detect_blender_addon_dirs() == []

    # Positive control in the same test: once it is a directory with a
    # version in it, that version is found.
    (tmp_path / ".config" / "blender").unlink()
    (tmp_path / ".config" / "blender" / "4.2").mkdir(parents=True)
    assert setup_cli.detect_blender_addon_dirs() == [
        tmp_path / ".config" / "blender" / "4.2" / "scripts" / "addons"
    ]
