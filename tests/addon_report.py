"""The add-on line of check_renderer's report, as conftest.py fixes it."""

from pathlib import Path

ADDON = Path("/blender/4.2/scripts/addons/io_scene_importldraw")
ADDON_LINE = f"importldraw addon: {ADDON}"
