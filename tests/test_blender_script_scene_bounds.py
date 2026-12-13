"""`blender_script.scene_bounds`: the world-space box around every imported mesh.

No in-process test called it, so all 41 of its mutants had no test in the
nightly run (#40): it runs only inside Blender.

The fake scene holds meshes moved and scaled by their `matrix_world`, and
objects that are not meshes (a light, an empty) with boxes far outside them,
placed BEFORE the meshes, so skipping them, stopping at them or measuring them
each changes the answer.

Equivalent mutants (not killable): `float("INF")` / `float("-INF")` for the
`"inf"` / `"-inf"` sentinels; `float()` reads them case-insensitively.
"""

import math
import types

import blender_fake
import pytest
from blender_fake import Matrix, obj


@pytest.fixture
def scene(monkeypatch):
    objects = []
    bpy = types.ModuleType("bpy")
    bpy.context = types.SimpleNamespace(scene=types.SimpleNamespace(objects=objects))
    script = blender_fake.load(
        monkeypatch, bpy=bpy, mathutils=blender_fake.mathutils_module()
    )
    return script, objects


def test_the_box_spans_every_mesh_in_world_space_and_nothing_else(scene):
    script, objects = scene
    objects += [
        obj("LIGHT", Matrix(100.0, (500.0, 500.0, 500.0)), name="Sun"),
        obj("EMPTY", Matrix(1.0, (-900.0, -900.0, -900.0)), name="Root"),
        # unit box moved to x 9..11, y -1..1, z 0..2
        obj("MESH", Matrix(1.0, (10.0, 0.0, 1.0)), name="3001.dat"),
        # unit box scaled 3x about the origin: -3..3 on every axis
        obj("MESH", Matrix(3.0), name="3003.dat"),
        obj("CAMERA", Matrix(1.0, (0.0, -700.0, 0.0)), name="Cam"),
    ]
    assert script.scene_bounds() == ([-3.0, -3.0, -3.0], [11.0, 3.0, 3.0])


def test_one_mesh_alone_is_its_own_box(scene):
    script, objects = scene
    box = [(x, y, z) for x in (0.0, 2.0) for y in (-4.0, 1.0) for z in (5.0, 6.0)]
    objects.append(obj("MESH", Matrix(1.0, (1.0, 1.0, 1.0)), box=box))
    assert script.scene_bounds() == ([1.0, -3.0, 6.0], [3.0, 2.0, 7.0])


def test_with_no_mesh_imported_it_refuses_and_with_one_it_does_not(scene):
    script, objects = scene
    objects += [obj("LIGHT"), obj("EMPTY")]
    with pytest.raises(RuntimeError) as info:
        script.scene_bounds()
    assert str(info.value) == "no mesh objects imported — empty or failed import"

    # Positive control, same scene plus one mesh.
    objects.append(obj("MESH", Matrix(2.0)))
    assert script.scene_bounds() == ([-2.0, -2.0, -2.0], [2.0, 2.0, 2.0])


def test_a_mesh_that_never_leaves_infinity_on_x_is_not_framed(scene):
    # The "nothing imported" check reads only x's sentinel. A mesh whose x
    # bounds stay at +inf stops here instead of placing the camera at
    # infinity. (The message names the wrong cause for this case; it is
    # reported in #40's PR, not changed, since it needs Blender to confirm
    # the importer can produce such a mesh.)
    script, objects = scene
    box = [(math.inf, y, z) for y in (-1.0, 1.0) for z in (-1.0, 1.0)] * 2
    objects.append(obj("MESH", box=box))
    with pytest.raises(RuntimeError) as info:
        script.scene_bounds()
    assert str(info.value) == "no mesh objects imported — empty or failed import"

    # Control: the same mesh with a finite x is framed.
    objects[0] = obj("MESH")
    assert script.scene_bounds() == ([-1.0, -1.0, -1.0], [1.0, 1.0, 1.0])
