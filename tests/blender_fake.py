"""Import `ldraw_mcp.blender_script` in the test process against fake Blender modules.

blender_script.py runs inside Blender, as a subprocess the renderer starts, so
mutmut (which only sees calls made in the pytest process) recorded no test for
any function in it that the Blender tests reach. Its functions are driven here
in-process instead, with `bpy`, `addon_utils` and `mathutils` replaced by fakes
in `sys.modules`. Nothing here starts Blender or touches a Blender install.

`load` undoes itself through `monkeypatch`: the script module, the copy of
bom.py it loads by path (`ldraw_mcp_bom`) and the package attribute are all
removed again after the test, so no fake-built module is left cached.
"""

import importlib
import sys
import types

import ldraw_mcp

SCRIPT = "ldraw_mcp.blender_script"
BOM_COPY = "ldraw_mcp_bom"


def _forget(monkeypatch, mapping_or_obj, key, *, attr=False):
    # set-then-delete records the key as absent beforehand (or its old value),
    # so the undo removes whatever the import below puts there
    if attr:
        monkeypatch.setattr(mapping_or_obj, key, None, raising=False)
        monkeypatch.delattr(mapping_or_obj, key)
    else:
        monkeypatch.setitem(mapping_or_obj, key, None)
        monkeypatch.delitem(mapping_or_obj, key)


def load(monkeypatch, *, bpy=None, addon_utils=None, mathutils=None):
    """The script module, imported fresh against the given fake modules."""
    monkeypatch.setitem(sys.modules, "bpy", bpy or types.ModuleType("bpy"))
    for name, fake in (("addon_utils", addon_utils), ("mathutils", mathutils)):
        if fake is not None:
            monkeypatch.setitem(sys.modules, name, fake)
    _forget(monkeypatch, sys.modules, SCRIPT)
    _forget(monkeypatch, sys.modules, BOM_COPY)
    _forget(monkeypatch, ldraw_mcp, "blender_script", attr=True)
    return importlib.import_module(SCRIPT)
