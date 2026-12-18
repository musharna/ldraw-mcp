"""Properties of `blender_script`, the half of the renderer that runs in Blender.

Each test states one invariant of the script and checks it on generated input,
in-process against the fakes in `blender_fake` (no Blender is started):

- what `render.render_ldraw_report` writes on the command line for any azimuth
  list it accepts is read back by `parse_args` as the same angles;
- the camera `main` places shows every corner of the model's box inside the
  narrower half of the field of view, aimed at the box's centre, with the
  whole box between the clip planes, from any azimuth and elevation;
- `framing_distance` grows with the box and not with where the box sits;
- `scene_bounds` is the box around the mesh corners in world space, whatever
  else is in the scene and in whatever order;
- the lookup hook answers what the importer answers for an allowed name,
  None for a refused one, and lists each missing name and each refusal once,
  in the order first seen.

Every test runs derandomized with a bounded number of examples, as
`test_fuzz_properties.py` does.
"""

from __future__ import annotations

import math
import subprocess
import sys
import types
from fractions import Fraction
from unittest import mock

import blender_fake
import numpy as np
import pytest
from blender_fake import FakeBlender, Matrix, obj
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from ldraw_mcp import bom
from ldraw_mcp import render as ldraw_render


def fuzz(examples: int):
    # monkeypatch only installs the fake Blender modules; every example then
    # sets up its own scene, so sharing the fixture across examples is safe.
    return settings(
        derandomize=True,
        max_examples=examples,
        deadline=None,
        database=None,
        suppress_health_check=[
            HealthCheck.too_slow,
            HealthCheck.function_scoped_fixture,
        ],
    )


# ---------------------------------------------- the command line, both sides


_DEGREES = st.one_of(
    st.floats(-1e300, 1e300, allow_nan=False, allow_infinity=False),
    st.integers(-(10**300), 10**300),
    st.fractions(max_denominator=10**6),
    st.floats(-720, 720).map(np.float64),
    st.floats(-720, 720, width=32).map(np.float32),
    st.integers(-720, 720).map(np.int64),
)


@fuzz(300)
@given(st.lists(_DEGREES, min_size=1, max_size=ldraw_render.MAX_VIEWS))
def test_every_azimuth_list_the_renderer_accepts_is_read_back_as_the_same_angles(
    monkeypatch, tmp_path, azimuths
):
    """render.py writes `--azimuths=` + ",".join(str(a)); the script must read
    each entry back as float(a). `Fraction(1, 3)` was written as `1/3`, which
    the script's float() refused after the import and the earlier views."""
    model = tmp_path / "m.ldr"
    model.write_text("0 model\n")
    ldraw_render.check_render_request(azimuths, 1, 32)  # accepted, as generated
    commands = []

    def run(cmd, **kwargs):
        commands.append(cmd)
        return subprocess.CompletedProcess(cmd, 1, "", "")

    with (
        mock.patch.dict("os.environ", {"LDRAW_MCP_DISABLE": ""}),
        mock.patch.object(ldraw_render, "find_blender", lambda: "/fake/blender"),
        mock.patch.object(ldraw_render, "ldraw_library_dir", lambda: tmp_path),
        mock.patch.object(ldraw_render.subprocess, "run", run),
        pytest.raises(ldraw_render.LDrawRenderError),
    ):
        ldraw_render.render_ldraw_report(
            str(model), str(tmp_path / "o.png"), azimuths, 1, 32
        )
    (cmd,) = commands

    script = blender_fake.load(monkeypatch)
    with mock.patch.object(sys, "argv", cmd):
        args = script.parse_args()
    # Exactly float(a), except a float32: str() writes its shortest float32
    # form (128.546875 as `128.54688`), the same number at float32 precision.
    assert [
        np.float32(r) if isinstance(a, np.float32) else r
        for r, a in zip(args.azimuths, azimuths, strict=True)
    ] == [a if isinstance(a, np.float32) else float(a) for a in azimuths]
    assert all(type(r) is float for r in args.azimuths)
    assert [math.copysign(1, a) for a in args.azimuths] == [
        math.copysign(1, float(a)) for a in azimuths
    ]
    assert (args.ldr, args.ldraw_dir, args.samples, args.resolution) == (
        str(model),
        str(tmp_path),
        1,
        32,
    )


@fuzz(200)
@given(
    st.lists(
        st.one_of(st.floats(), st.text(max_size=6)),
        min_size=1,
        max_size=5,
    )
)
def test_an_azimuth_list_is_read_whole_or_refused_whole(monkeypatch, capsys, entries):
    """Read: every entry is a finite number of degrees. Refused (exit 2,
    before anything is imported): any entry is not."""
    script = blender_fake.load(monkeypatch)
    text = ",".join(e if isinstance(e, str) else repr(e) for e in entries)

    def as_degrees(entry):
        if not isinstance(entry, str):
            return entry if math.isfinite(entry) else None
        try:
            value = float(entry)
        except ValueError:
            try:
                value = float(Fraction(entry))
            except (ValueError, ZeroDivisionError, OverflowError):
                return None
        return value if math.isfinite(value) else None

    # A text entry with a comma in it is two entries on the command line.
    pieces = text.split(",")
    expected = [as_degrees(p) for p in pieces]
    argv = ["blender", "--", "--ldr", "m", "--out", "v", "--azimuths=" + text]
    with mock.patch.object(sys, "argv", argv):
        if None in expected:
            with pytest.raises(SystemExit) as info:
                script.parse_args()
            assert info.value.code == 2
            assert capsys.readouterr().err.endswith(
                f"error: argument --azimuths: {text!r} is not a comma-separated "
                "list of finite numbers of degrees\n"
            )
        else:
            assert script.parse_args().azimuths == expected


# ---------------------------------------------- framing, from every side


_EXTENT = st.floats(0.01, 1000)
_OFFSET = st.floats(-1000, 1000)


def _box(origin, size):
    return [
        (origin[0] + x, origin[1] + y, origin[2] + z)
        for x in (0.0, size[0])
        for y in (0.0, size[1])
        for z in (0.0, size[2])
    ]


def _angle(u, v):
    dot = sum(a * b for a, b in zip(u, v, strict=True))
    cos = dot / (math.hypot(*u) * math.hypot(*v))
    return math.acos(max(-1.0, min(1.0, cos)))


@fuzz(150)
@given(
    st.tuples(_OFFSET, _OFFSET, _OFFSET),
    st.tuples(_EXTENT, _EXTENT, _EXTENT),
    st.lists(st.floats(-720, 720), min_size=1, max_size=4),
    st.floats(-85, 85),
)
def test_every_view_main_renders_holds_the_whole_box_in_frame_and_between_the_clip_planes(
    monkeypatch, tmp_path, origin, size, azimuths, elevation
):
    box = _box(origin, size)
    fake = FakeBlender(monkeypatch, meshes=[obj("MESH", Matrix(), box=box)])
    script = blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    argv = [
        "blender", "--",
        "--ldr", str(tmp_path / "m.ldr"),
        "--out", str(tmp_path / "v"),
        "--azimuths=" + ",".join(repr(a) for a in azimuths),
        f"--elevation={elevation!r}",
        "--resolution", "64",
        "--ldraw-dir", str(tmp_path / "ldraw"),
    ]  # fmt: skip
    with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdout"):
        script.main()

    center = [o + s / 2 for o, s in zip(origin, size, strict=True)]
    radius = math.hypot(*size) / 2
    (cam,) = fake.cameras
    half = cam.angle / 2  # a square frame: the narrower half is the half
    views = [j[2] for j in fake.journal if j[0] == "render"]
    assert [v["filepath"] for v in views] == [
        f"{tmp_path / 'v'}_{i}.png" for i in range(len(azimuths))
    ]
    for view in views:
        location = view["location"]
        _, aimed, track, up = view["rotation_euler"]
        to_center = [c - p for c, p in zip(center, location, strict=True)]
        assert (track, up) == ("-Z", "Y")
        assert aimed == pytest.approx(to_center, rel=1e-9, abs=1e-9)
        distance = math.hypot(*to_center)
        assert distance == pytest.approx(
            script.FRAME_MARGIN * radius / math.sin(half), rel=1e-9
        )
        for corner in box:
            to_corner = [c - p for c, p in zip(corner, location, strict=True)]
            assert _angle(to_corner, to_center) <= half + 1e-9
            # The near plane is in front of every corner and the far plane
            # behind it: the bug of #14 was a model inside the near plane.
            assert cam.clip_start < math.hypot(*to_corner) < cam.clip_end


@fuzz(200)
@given(
    st.tuples(_OFFSET, _OFFSET, _OFFSET),
    st.tuples(_EXTENT, _EXTENT, _EXTENT),
    st.tuples(_OFFSET, _OFFSET, _OFFSET),
    st.floats(0.01, 100),
    st.floats(math.radians(5), math.radians(170)),
    st.integers(32, 2048),
    st.integers(32, 2048),
)
def test_the_framing_distance_scales_with_the_box_and_ignores_where_it_sits(
    monkeypatch, origin, size, shift, scale, angle, res_x, res_y
):
    script = blender_fake.load(monkeypatch)
    cam = types.SimpleNamespace(angle=angle)
    lo = origin
    hi = tuple(o + s for o, s in zip(origin, size, strict=True))
    d = script.framing_distance(lo, hi, cam, res_x, res_y)

    moved = script.framing_distance(
        tuple(a + b for a, b in zip(lo, shift, strict=True)),
        tuple(a + b for a, b in zip(hi, shift, strict=True)),
        cam,
        res_x,
        res_y,
    )
    scaled = script.framing_distance(
        tuple(a * scale for a in lo), tuple(a * scale for a in hi), cam, res_x, res_y
    )
    assert moved == pytest.approx(d, rel=1e-9)
    assert scaled == pytest.approx(d * scale, rel=1e-9)
    # A frame turned on its side is the same frame.
    assert script.framing_distance(lo, hi, cam, res_y, res_x) == d
    # The sphere's half-angle seen from there is inside the narrower half.
    narrow = math.atan(math.tan(angle / 2) * min(res_x, res_y) / max(res_x, res_y))
    radius = math.dist(lo, hi) / 2
    assert math.asin(radius / d) < narrow


# ---------------------------------------------- the box around the meshes


_OBJECTS = st.lists(
    st.tuples(
        st.sampled_from(["MESH", "MESH", "LIGHT", "EMPTY", "CAMERA", "CURVE"]),
        st.floats(0.01, 100),
        st.tuples(_OFFSET, _OFFSET, _OFFSET),
    ),
    max_size=6,
)


@fuzz(200)
@given(_OBJECTS, st.randoms(use_true_random=False))
def test_the_scene_bounds_are_the_box_around_the_mesh_corners_in_any_order(
    monkeypatch, objects, rnd
):
    scene = types.SimpleNamespace(objects=[])
    bpy = types.ModuleType("bpy")
    bpy.context = types.SimpleNamespace(scene=scene)
    script = blender_fake.load(
        monkeypatch, bpy=bpy, mathutils=blender_fake.mathutils_module()
    )
    scene.objects += [obj(t, Matrix(s, off)) for t, s, off in objects]
    corners = [
        [s * c + o for c, o in zip(corner, off, strict=True)]
        for t, s, off in objects
        if t == "MESH"
        for corner in blender_fake.UNIT_BOX
    ]
    if not corners:
        with pytest.raises(RuntimeError) as info:
            script.scene_bounds()
        assert str(info.value) == "no mesh objects imported — empty or failed import"
        return
    expected = (
        [min(c[i] for c in corners) for i in range(3)],
        [max(c[i] for c in corners) for i in range(3)],
    )
    assert script.scene_bounds() == expected
    rnd.shuffle(scene.objects)
    assert script.scene_bounds() == expected


# ---------------------------------------------- the lookup hook's bookkeeping


_NAMES = st.sampled_from(
    [
        "3001.dat",
        "3001.DAT",
        "s\\3001s01.dat",
        "48/4-4cyli.dat",
        "9999.dat",
        "8888.dat",
        "..\\secret.ldr",
        "../secret.ldr",
        "/etc/passwd",
        "~/x.dat",
        "c:x.dat",
        "a//b.dat",
        "./a.dat",
        "",
        "ü.dat",
    ]
)


@fuzz(200)
@given(
    st.lists(_NAMES, max_size=25),
    st.sets(_NAMES),
)
def test_the_hook_answers_like_the_importer_and_lists_each_miss_and_refusal_once(
    monkeypatch, tmp_path, lookups, known
):
    """Every name is found (or not) in a library outside the model's folder,
    so only the reference rule and the bookkeeping are under test."""
    script = blender_fake.load(monkeypatch)
    model = tmp_path / "model"
    model.mkdir(exist_ok=True)
    library = {name: f"/library/parts/{name}" for name in known}
    calls = []

    class FileSystem:
        @staticmethod
        def locate(filename, rootPath=None):
            calls.append(filename)
            return library.get(filename)

    loader = types.ModuleType("io_scene_importldraw.loadldraw.loadldraw")
    loader.FileSystem = FileSystem
    monkeypatch.setitem(sys.modules, loader.__name__, loader)
    missing, refused = script.watch_file_lookups(
        types.ModuleType("io_scene_importldraw"), str(model), "/library"
    )

    def refusal(name):
        try:
            bom.check_reference(name)
        except bom.LDrawModelError as exc:
            return str(exc)
        return None

    answers = [FileSystem.locate(name, None) for name in lookups]

    allowed = [n for n in lookups if refusal(n) is None]
    assert calls == allowed
    assert answers == [None if refusal(n) else library.get(n) for n in lookups]
    assert missing == list(dict.fromkeys(n for n in allowed if n not in library))
    assert refused == list(
        dict.fromkeys(refusal(n) for n in lookups if refusal(n) is not None)
    )
    # Every refused name names a way out of the folder; no allowed name does.
    for name in lookups:
        segments = bom.normalise_name(name).split("/")
        leaves = (
            any(s in ("", ".", "..") for s in segments)
            or segments[0].startswith("~")
            or ":" in segments[0]
        )
        assert (refusal(name) is not None) is leaves, name


def test_the_script_renders_when_blender_runs_it_and_not_when_it_is_imported(
    monkeypatch, tmp_path
):
    """Blender runs the file as `__main__` (`blender -b -P blender_script.py`);
    importing it, as these tests do, must not start a render."""
    import runpy

    fake = FakeBlender(monkeypatch, meshes=[obj("MESH")])
    blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    assert fake.journal == []  # imported: nothing ran

    argv = [
        "blender", "--",
        "--ldr", str(tmp_path / "m.ldr"),
        "--out", str(tmp_path / "v"),
        "--azimuths=0",
        "--ldraw-dir", str(tmp_path / "ldraw"),
    ]  # fmt: skip
    monkeypatch.setitem(sys.modules, "ldraw_mcp_bom", None)
    monkeypatch.delitem(sys.modules, "ldraw_mcp_bom")
    with mock.patch.object(sys, "argv", argv), mock.patch.object(sys, "stdout"):
        runpy.run_path(str(ldraw_render.BLENDER_SCRIPT), run_name="__main__")
    assert [j[0] for j in fake.journal if j[0] == "render"] == ["render"]
    views = [j[2]["filepath"] for j in fake.journal if j[0] == "render"]
    assert views == [f"{tmp_path / 'v'}_0.png"]
