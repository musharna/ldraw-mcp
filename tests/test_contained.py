"""`setup_cli._contained`: where a zip member lands, or a refusal naming it.

One mutant survived the nightly run (#40): the refusal's message became
`None`. The zip-slip tests asserted that the archive was refused and nothing
escaped, never what the refusal said, and the installers print that message
as the only explanation the user gets.
"""

from pathlib import Path

import pytest

from ldraw_mcp import setup_cli


def test_a_member_outside_the_root_is_refused_by_name_and_one_inside_lands(tmp_path):
    root = tmp_path / "addon"

    # Positive control: a nested member resolves under the root, unwritten.
    assert setup_cli._contained(root, "loadldraw/loadldraw.py") == (
        tmp_path / "addon" / "loadldraw" / "loadldraw.py"
    )
    assert not root.exists()

    for rel in ("../outside.txt", "a/../../outside.txt", "/etc/passwd"):
        with pytest.raises(ValueError) as info:
            setup_cli._contained(root, rel)
        assert str(info.value) == (
            f"zip member {rel!r} would extract outside {root}"
        ), rel


def test_a_root_given_relative_is_resolved_before_the_member_is_joined(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    assert setup_cli._contained(Path("lib"), "parts/3001.dat") == (
        tmp_path / "lib" / "parts" / "3001.dat"
    )
