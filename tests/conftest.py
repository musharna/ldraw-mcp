"""No test reads this machine's Blender folders by accident.

`find_addon` looks where Blender keeps a user's add-ons, so check_renderer's
report would differ between a developer's machine and CI. It is fixed to one
found add-on here; a test of the lookup itself asks for `real_addon_lookup`.
"""

import contextlib
import os
import sys

import pytest
from addon_report import ADDON

from ldraw_mcp import render as ldraw_render

_find_addon = ldraw_render.find_addon


def pytest_configure():
    """Keep mutmut's statistics mode out of the processes the tests start.

    In that mode every mutated function asks mutmut for its settings, and a
    process started outside mutants/ has none and dies. Without the variable
    mutmut uses its own copy of the mode here, and a child runs the plain code.
    """
    if os.environ.get("MUTANT_UNDER_TEST") == "stats":
        del os.environ["MUTANT_UNDER_TEST"]
    # Under forkserver mutmut leaves its workers untitled, and the nightly finds
    # the mutants its time limit cut off by this title.
    name = os.environ.get("MUTANT_UNDER_TEST", "")
    if "__mutmut_" in name:
        from setproctitle import setproctitle  # installed with mutmut

        setproctitle(f"mutmut: {name}")
    # The MCP client keeps the sys.stderr it was first imported under. In a test
    # that is pytest's own, closed when the session ends, and mutmut runs several
    # sessions in one process.
    with contextlib.redirect_stderr(sys.__stderr__):
        import mcp.client.stdio  # noqa: F401


@pytest.fixture(autouse=True)
def _addon_found(monkeypatch):
    monkeypatch.setattr(ldraw_render, "find_addon", lambda blender: ADDON)


@pytest.fixture
def real_addon_lookup(_addon_found, monkeypatch):
    monkeypatch.setattr(ldraw_render, "find_addon", _find_addon)
