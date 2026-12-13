"""`setup_cli._addon_root_in_zip`: the shallowest `__init__.py`'s directory.

Three mutants of its sort survived the nightly run (#40): no key (name
order), a key that is `None` for every name, and a key counting "XX/XX"
(0 for every name, so the archive's own order stands). Every archive a test
read held one `__init__.py`, or listed the shallowest one first in an order
that was also alphabetical, so none of the three could change the answer.

The archives here list a DEEPER `__init__.py` first, under a name that also
sorts first: only ordering by depth returns the shallow one.
"""

import io
import zipfile

from ldraw_mcp import setup_cli


def _zip(names):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name in names:
            zf.writestr(name, "")
    return zipfile.ZipFile(io.BytesIO(buf.getvalue()))


def test_the_shallowest_init_wins_over_a_deeper_one_listed_and_named_first():
    zf = _zip(
        [
            "ImportLDraw/loadldraw/__init__.py",
            "ImportLDraw/loadldraw/loadldraw.py",
            "ImportLDraw/__init__.py",
            "ImportLDraw/importldraw.py",
        ]
    )
    assert setup_cli._addon_root_in_zip(zf) == "ImportLDraw/"


def test_a_package_at_the_archive_root_is_the_empty_prefix():
    zf = _zip(["a/b/__init__.py", "__init__.py", "a/__init__.py"])
    assert setup_cli._addon_root_in_zip(zf) == ""


def test_of_two_inits_at_one_depth_the_first_listed_wins():
    # Ties keep the archive's order: the sort is by depth alone.
    zf = _zip(["zeta/__init__.py", "alpha/__init__.py"])
    assert setup_cli._addon_root_in_zip(zf) == "zeta/"


def test_an_archive_without_an_init_has_no_root_and_one_with_it_does():
    assert setup_cli._addon_root_in_zip(_zip(["ImportLDraw/README.md"])) is None
    assert (
        setup_cli._addon_root_in_zip(
            _zip(["ImportLDraw/README.md", "ImportLDraw/__init__.py"])
        )
        == "ImportLDraw/"
    )
