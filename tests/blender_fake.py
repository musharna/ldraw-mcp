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


# ---------------------------------------------------------------- mathutils


class Vector(tuple):
    """`mathutils.Vector`: a tuple of floats; `to_track_quat` records its arguments."""

    def __new__(cls, values):
        return super().__new__(cls, (float(v) for v in values))

    def to_track_quat(self, track, up):
        return _TrackQuat(self, track, up)


class _TrackQuat:
    def __init__(self, direction, track, up):
        self.direction, self.track, self.up = direction, track, up

    def to_euler(self):
        # What the camera's rotation_euler is set to, made comparable: the
        # direction it was aimed along and the two axes named.
        return ("euler", tuple(self.direction), self.track, self.up)


class Matrix:
    """`obj.matrix_world`: a uniform scale, then a translation."""

    def __init__(self, scale=1.0, offset=(0.0, 0.0, 0.0)):
        self.scale, self.offset = scale, offset

    def __matmul__(self, v):
        return Vector(self.scale * c + o for c, o in zip(v, self.offset, strict=True))


def mathutils_module():
    return types.SimpleNamespace(Vector=Vector, Matrix=Matrix)


UNIT_BOX = [(x, y, z) for x in (-1.0, 1.0) for y in (-1.0, 1.0) for z in (-1.0, 1.0)]


def obj(type_, matrix=None, box=UNIT_BOX, name="obj"):
    """A scene object with Blender's 8-corner local `bound_box`."""
    return types.SimpleNamespace(
        name=name, type=type_, bound_box=list(box), matrix_world=matrix or Matrix()
    )
