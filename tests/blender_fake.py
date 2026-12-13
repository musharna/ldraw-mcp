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
import math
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


# ---------------------------------------------------------------- bpy, for main()

UNSET = "<unset>"  # a property main() never assigned reads as this
LOADER = "io_scene_importldraw.loadldraw.loadldraw"


class _Ops:
    def __init__(self, journal, name, effect=None):
        self.journal, self.name, self.effect = journal, name, effect

    def __call__(self, **kwargs):
        self.journal.append((self.name, kwargs))
        if self.effect:
            self.effect(kwargs)


class FakeBlender:
    """`bpy` and `addon_utils` as far as `blender_script.main` uses them.

    Every operator call, `enable` and `link` goes into `journal` in order.
    Properties start as UNSET, so one main() never sets is seen as unset.
    The import operator looks up each name in `references` through the
    importer's `FileSystem.locate` (the call main()'s hook replaces), answering
    from `library`, then adds `meshes` to the scene. `render` records the
    camera and output path at the moment each view is rendered.
    """

    def __init__(self, monkeypatch, *, references=(), library=None, meshes=()):
        self.journal = []
        self.references, self.library = list(references), dict(library or {})
        self.meshes = list(meshes)

        scene = types.SimpleNamespace(
            objects=[],
            world=UNSET,
            camera=UNSET,
            render=types.SimpleNamespace(
                engine=UNSET,
                resolution_x=UNSET,
                resolution_y=UNSET,
                film_transparent=UNSET,
                filepath=UNSET,
            ),
            cycles=types.SimpleNamespace(samples=UNSET, device=UNSET),
            collection=types.SimpleNamespace(
                objects=types.SimpleNamespace(link=self._link)
            ),
        )
        self.scene = scene
        self.worlds, self.lights, self.cameras, self.objects = [], [], [], []

        bpy = types.ModuleType("bpy")
        bpy.context = types.SimpleNamespace(scene=scene)
        bpy.ops = types.SimpleNamespace(
            wm=types.SimpleNamespace(
                read_factory_settings=_Ops(self.journal, "read_factory_settings")
            ),
            import_scene=types.SimpleNamespace(
                importldraw=_Ops(self.journal, "importldraw", self._import)
            ),
            render=types.SimpleNamespace(
                render=_Ops(self.journal, "render", self._render)
            ),
        )
        bpy.data = types.SimpleNamespace(
            worlds=types.SimpleNamespace(new=self._new_world),
            lights=types.SimpleNamespace(new=self._new_light),
            cameras=types.SimpleNamespace(new=self._new_camera),
            objects=types.SimpleNamespace(new=self._new_object),
        )
        self.bpy = bpy

        self.addon = types.ModuleType("io_scene_importldraw")
        self.addon_utils = types.SimpleNamespace(enable=self._enable)

        fake = self

        class FileSystem:
            @staticmethod
            def locate(filename, rootPath=None):
                return fake.library.get(filename)

        loader = types.ModuleType(LOADER)
        loader.FileSystem = FileSystem
        self.FileSystem = FileSystem
        monkeypatch.setitem(sys.modules, LOADER, loader)

    # addon_utils
    def _enable(self, name, **kwargs):
        self.journal.append(("enable", name, kwargs))
        return self.addon if name == "io_scene_importldraw" else None

    # bpy.data
    def _new_world(self, name):
        inputs = [types.SimpleNamespace(default_value=UNSET) for _ in range(2)]
        world = types.SimpleNamespace(
            name=name,
            use_nodes=UNSET,
            node_tree=types.SimpleNamespace(
                nodes={"Background": types.SimpleNamespace(inputs=inputs)}
            ),
        )
        self.worlds.append(world)
        return world

    def _new_light(self, name, *, type):
        light = types.SimpleNamespace(name=name, type=type, energy=UNSET)
        self.lights.append(light)
        return light

    def _new_camera(self, name):
        # sin(60 deg / 2) = 1/2: framing_distance is then 2.2 x the radius
        # on a square frame.
        cam = types.SimpleNamespace(
            name=name, angle=math.pi / 3, clip_start=UNSET, clip_end=UNSET
        )
        self.cameras.append(cam)
        return cam

    def _new_object(self, name, data):
        ob = types.SimpleNamespace(
            name=name, data=data, location=UNSET, rotation_euler=UNSET
        )
        self.objects.append(ob)
        return ob

    def _link(self, ob):
        self.journal.append(("link", ob))

    # operators
    def _import(self, kwargs):
        for name in self.references:
            self.FileSystem.locate(name, "/lib/")
        self.scene.objects.extend(self.meshes)

    def _render(self, kwargs):
        cam = self.scene.camera
        self.journal[-1] = (
            "render",
            kwargs,
            {
                "location": cam.location,
                "rotation_euler": cam.rotation_euler,
                "filepath": self.scene.render.filepath,
            },
        )
