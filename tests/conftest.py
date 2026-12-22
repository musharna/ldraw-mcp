"""No test reads this machine's Blender folders by accident.

`find_addon` looks where Blender keeps a user's add-ons, so check_renderer's
report would differ between a developer's machine and CI. It is fixed to one
found add-on here; a test of the lookup itself asks for `real_addon_lookup`.
"""

import pytest
from addon_report import ADDON

from ldraw_mcp import render as ldraw_render

_find_addon = ldraw_render.find_addon


@pytest.fixture(autouse=True)
def _addon_found(monkeypatch):
    monkeypatch.setattr(ldraw_render, "find_addon", lambda blender: ADDON)


@pytest.fixture
def real_addon_lookup(_addon_found, monkeypatch):
    monkeypatch.setattr(ldraw_render, "find_addon", _find_addon)
