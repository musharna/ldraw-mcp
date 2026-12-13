"""`blender_script._load_reference_rule`: the package's bom.py, loaded by path inside Blender.

Two mutants survived the nightly run (#40): the name the copy is registered
under became `XXldraw_mcp_bomXX` and `LDRAW_MCP_BOM`. The Blender tests only
see that the rule is applied, which any name allows.

The name is what the copy is found by: its dataclasses look their module up in
`sys.modules` by it, and it must not be `ldraw_mcp.bom`, which would replace
the package's own module wherever both are loaded (as in this test process).
"""

import sys
from pathlib import Path

import blender_fake
import pytest

from ldraw_mcp import bom


def test_the_copy_is_bom_py_beside_the_script_under_its_own_module_name(monkeypatch):
    script = blender_fake.load(monkeypatch)
    copy = script.ldraw_bom

    assert copy.__name__ == "ldraw_mcp_bom"
    assert sys.modules["ldraw_mcp_bom"] is copy
    assert Path(copy.__file__) == Path(script.__file__).resolve().parent / "bom.py"
    # A separate copy: the package's module is still the package's.
    assert copy is not bom
    assert sys.modules["ldraw_mcp.bom"] is bom

    # It works as the rule: a refused reference is refused, a library name is not.
    assert copy.check_reference("parts\\3001.dat") == "parts/3001.dat"
    with pytest.raises(copy.LDrawModelError) as info:
        copy.check_reference("../secret.ldr")
    assert str(info.value) == (
        "reference '../secret.ldr' leaves the model's directory; refusing to follow it"
    )
