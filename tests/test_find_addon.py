"""render.find_addon: where the ImportLDraw add-on is looked for."""

import ast
from pathlib import Path

import pytest

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import setup_cli

pytestmark = pytest.mark.usefixtures("real_addon_lookup")


@pytest.fixture
def home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


def _install(scripts: Path, name: str = "io_scene_importldraw") -> Path:
    package = scripts / "addons" / name
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("bl_info = {}\n")
    return package


def test_the_users_folders_come_before_the_ones_beside_blender(home, tmp_path):
    release = tmp_path / "blender-4.2-linux"
    release.mkdir()
    blender = release / "blender"
    blender.write_text("")
    link = tmp_path / "bin" / "blender"
    link.parent.mkdir()
    link.symlink_to(blender)
    assert ldraw_render.find_addon(str(link)) is None

    beside = _install(release / "4.2" / "scripts")
    assert ldraw_render.find_addon(str(link)) == beside  # through the symlink
    assert ldraw_render.find_addon(None) is None
    mac = _install(home / "Library/Application Support/Blender/4.1/scripts")
    assert ldraw_render.find_addon(str(link)) == mac
    older = _install(home / ".config/blender/4.1/scripts")
    assert ldraw_render.find_addon(str(link)) == older
    newer = _install(home / ".config/blender/4.2/scripts", "importldraw")
    assert ldraw_render.find_addon(str(link)) == newer


def test_a_blender_path_that_is_a_symlink_loop_does_not_stop_the_search(home, tmp_path):
    loop = tmp_path / "blender"
    loop.symlink_to(loop)
    assert ldraw_render.find_addon(str(loop)) is None
    package = _install(home / ".config/blender/4.2/scripts")
    assert ldraw_render.find_addon(str(loop)) == package


def test_a_folder_without_the_package_file_is_not_an_addon(home):
    package = _install(home / ".config/blender/4.2/scripts")
    assert ldraw_render.find_addon(None) == package  # positive control
    (package / "__init__.py").unlink()
    assert ldraw_render.find_addon(None) is None


def test_it_is_found_where_ldraw_mcp_setup_installs_it(home):
    (home / ".config/blender/4.2").mkdir(parents=True)
    (addons,) = setup_cli.detect_blender_addon_dirs()
    package = _install(addons.parent)
    assert ldraw_render.find_addon(None) == package


def test_without_a_home_folder_only_blenders_own_folder_is_searched(
    monkeypatch, tmp_path
):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", no_home)
    beside = _install(tmp_path / "4.2" / "scripts")
    assert ldraw_render.find_addon(None) is None
    assert ldraw_render.find_addon(str(tmp_path / "blender")) == beside


def test_the_names_looked_for_are_the_ones_the_render_script_enables():
    """blender_script.py runs inside Blender and cannot import the package, so
    it holds its own copy of the names."""
    tree = ast.parse(ldraw_render.BLENDER_SCRIPT.read_text(encoding="utf-8"))
    (enable,) = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "enable_addon"
    ]
    (loop,) = [n for n in ast.walk(enable) if isinstance(n, ast.For)]
    assert ast.literal_eval(loop.iter) == ldraw_render._ADDON_MODULES
