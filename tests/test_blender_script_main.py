"""`blender_script.main`: the whole render script, run in-process against a fake Blender.

No in-process test called it, so all 203 of its mutants had no test in the
nightly run (#40): it runs only as the Blender subprocess, where mutmut cannot
see a call, and the Blender tests read only the PNGs it leaves behind.

`blender_fake.FakeBlender` journals every operator, `enable` and `link` call
and leaves every property it is never given as UNSET, so the scene, the light,
the camera and each rendered view are compared whole here. The expected
camera positions are computed independently below, from the stated geometry:
a box from (0, 2, 4) to (2, 6, 5), a 60 degree field of view, elevation 30.
"""

import json
import math
import sys

import blender_fake
import pytest
from blender_fake import UNSET, FakeBlender, Matrix, obj

LO, HI = (0.0, 2.0, 4.0), (2.0, 6.0, 5.0)
BOX = [(x, y, z) for x in (0.0, 2.0) for y in (2.0, 6.0) for z in (4.0, 5.0)]
CENTER = (1.0, 4.0, 4.5)
# Half the box's diagonal, over sin(30 deg) = 1/2, times the 1.1 margin.
DISTANCE = 1.1 * (math.sqrt(2**2 + 4**2 + 1**2) / 2) / 0.5
AZIMUTHS = (-60.0, 120.0, 45.0)
ELEVATION = 30.0

IMPORT_ARGS = {
    "addEnvironment": False,
    "positionCamera": False,
    "importCameras": False,
    "positionOnGround": True,
    "useLogoStuds": False,
    "smoothParts": True,
    "addGaps": True,
    "bevelEdges": True,
    "look": "normal",
}


class _Stdout:
    """Records each write and flush, in order."""

    def __init__(self):
        self.events = []

    def write(self, s):
        self.events.append(("write", s))
        return len(s)

    def flush(self):
        self.events.append(("flush",))

    def text(self):
        return "".join(e[1] for e in self.events if e[0] == "write")


def _expected_view(azimuth):
    e, a = math.radians(ELEVATION), math.radians(azimuth)
    loc = (
        CENTER[0] + DISTANCE * math.cos(e) * math.cos(a),
        CENTER[1] + DISTANCE * math.cos(e) * math.sin(a),
        CENTER[2] + DISTANCE * math.sin(e),
    )
    return loc, tuple(c - p for c, p in zip(CENTER, loc, strict=True))


@pytest.fixture
def run(monkeypatch, tmp_path):
    model = tmp_path / "model"
    model.mkdir()
    lib = tmp_path / "ldraw"

    def run(
        references, library=None, meshes=None, *, model=model, lib=lib, azimuths=None
    ):
        azimuths = ",".join(str(a) for a in AZIMUTHS) if azimuths is None else azimuths
        fake = FakeBlender(
            monkeypatch,
            references=references,
            library=library or {},
            meshes=[obj("MESH", Matrix(), box=BOX)] if meshes is None else meshes,
        )
        script = blender_fake.load(
            monkeypatch,
            bpy=fake.bpy,
            addon_utils=fake.addon_utils,
            mathutils=blender_fake.mathutils_module(),
        )
        argv = [
            "blender", "-b", "-P", "blender_script.py", "--",
            "--ldr", str(model / "m.ldr"),
            "--out", str(tmp_path / "view"),
            "--azimuths=" + azimuths,
            "--elevation", str(ELEVATION),
            "--samples", "8",
            "--resolution", "64",
            "--ldraw-dir", str(lib),
        ]  # fmt: skip
        monkeypatch.setattr(sys, "argv", argv)
        out = _Stdout()
        monkeypatch.setattr(sys, "stdout", out)
        # How the run ended: "returned", the exit code, or the error raised.
        ended = "returned"
        try:
            script.main()
        except SystemExit as exc:
            ended = exc.code
        except RuntimeError as exc:
            ended = exc
        return fake, out, ended

    run.model, run.lib, run.out = model, lib, tmp_path / "view"
    return run


def _report(missing, refused):
    return "LDRAW_MCP_REPORT " + json.dumps({"missing": missing, "refused": refused})


def test_a_model_is_imported_reported_lit_framed_and_rendered_once_per_azimuth(run):
    fake, out, code = run(
        ["3001.dat", "9999.dat"], library={"3001.dat": str(run.lib / "parts/3001.dat")}
    )
    assert code == "returned"
    scene = fake.scene

    # The add-on enabled, the factory reset, the add-on enabled again (the
    # reset drops it), the import, the light and camera linked, three views.
    sun, cam = fake.objects
    journal = [j[:2] if j[0] == "render" else j for j in fake.journal]
    assert journal == [
        ("enable", "io_scene_importldraw", {"default_set": True}),
        ("read_factory_settings", {"use_empty": True}),
        ("enable", "io_scene_importldraw", {"default_set": True}),
        (
            "importldraw",
            {
                "filepath": str(run.model / "m.ldr"),
                "ldrawPath": str(run.lib),
                **IMPORT_ARGS,
            },
        ),
        ("link", sun),
        ("link", cam),
        ("render", {"write_still": True}),
        ("render", {"write_still": True}),
        ("render", {"write_still": True}),
    ]

    # A white world, as the background every frame is drawn on.
    (world,) = fake.worlds
    assert scene.world is world
    assert (world.name, world.use_nodes) == ("World", True)
    inputs = world.node_tree.nodes["Background"].inputs
    assert [i.default_value for i in inputs] == [(1, 1, 1, 1), 1.0]

    # Cycles on the CPU, the asked samples and a square frame, not transparent.
    assert vars(scene.render) | {"filepath": None} == {
        "engine": "CYCLES",
        "resolution_x": 64,
        "resolution_y": 64,
        "film_transparent": False,
        "filepath": None,
    }
    assert vars(scene.cycles) == {"samples": 8, "device": "CPU"}

    # One sun, angled.
    (light,) = fake.lights
    assert (light.name, light.type, light.energy) == ("Sun", "SUN", 4.0)
    assert (sun.name, sun.data) == ("Sun", light)
    assert sun.rotation_euler == (math.radians(50), 0, math.radians(-40))

    # The camera, its clip planes scaled from the framing distance.
    (cam_data,) = fake.cameras
    assert (cam.name, cam.data, scene.camera) == ("Cam", cam_data, cam)
    assert cam_data.name == "Cam"
    assert cam_data.clip_start == pytest.approx(DISTANCE / 100, rel=1e-12)
    assert cam_data.clip_end == pytest.approx(DISTANCE * 100, rel=1e-12)

    # Each view: where the camera stood, where it looked, where the PNG went.
    views = [j[2] for j in fake.journal if j[0] == "render"]
    assert [v["filepath"] for v in views] == [f"{run.out}_{i}.png" for i in range(3)]
    for azimuth, view in zip(AZIMUTHS, views, strict=True):
        loc, direction = _expected_view(azimuth)
        assert view["location"] == pytest.approx(loc, rel=1e-12), azimuth
        euler, aimed, track, up = view["rotation_euler"]
        assert (euler, track, up) == ("euler", "-Z", "Y"), azimuth
        assert aimed == pytest.approx(direction, rel=1e-12), azimuth

    # The report line, flushed before anything renders, then one line per view.
    report = _report(["9999.dat"], [])
    assert out.text() == report + "\n" + "".join(
        f"RENDERED {run.out}_{i}.png\n" for i in range(3)
    )
    assert out.events[:3] == [("write", report), ("write", "\n"), ("flush",)]


def test_a_refused_reference_is_reported_and_nothing_is_rendered(run):
    fake, out, code = run(["3001.dat", "..\\secret.ldr", "9999.dat"])
    assert code == 3
    refusal = (
        "reference '../secret.ldr' leaves the model's directory; refusing to follow it"
    )
    assert out.text() == _report(["3001.dat", "9999.dat"], [refusal]) + "\n"
    assert out.events[-1] == ("flush",)
    # Stopped after the import: no camera, no light, no render.
    assert [j[0] for j in fake.journal] == [
        "enable",
        "read_factory_settings",
        "enable",
        "importldraw",
    ]
    assert (fake.lights, fake.cameras, fake.scene.camera) == ([], [], UNSET)

    # Positive control, same test: without the refused name the same model renders.
    fake, out, code = run(["3001.dat", "9999.dat"])
    assert code == "returned"
    assert [j[0] for j in fake.journal].count("render") == 3


def test_a_model_whose_every_part_is_missing_still_reports_them_before_failing(run):
    # Nothing imported: the report names what was missing, then the run stops.
    fake, out, ended = run(["9999.dat", "8888.dat"], meshes=[])
    assert isinstance(ended, RuntimeError)
    assert str(ended) == "no mesh objects imported — empty or failed import"
    assert out.text() == _report(["9999.dat", "8888.dat"], []) + "\n"
    assert "render" not in [j[0] for j in fake.journal]


# ------------------------------------------- a library inside the model's folder


def _home(tmp_path, linked):
    """A model in a home folder whose LDraw library is `~/.ldraw`: a folder, or
    a link to where the library really is (a package's folder, another disk)."""
    home = tmp_path / "home"
    home.mkdir()
    store = tmp_path / "store" / "ldraw" if linked else home / ".ldraw"
    (store / "parts").mkdir(parents=True)
    (store / "parts" / "3001.dat").write_text("0 brick\n")
    # ImportLDraw reads unofficial parts straight out of `ldrawunf.zip` when
    # the library has no `unofficial/` folder, and names each one by a path
    # through the zip file, as if the zip were a folder.
    (store / "ldrawunf.zip").write_bytes(b"PK\x05\x06" + bytes(18))
    if linked:
        (home / ".ldraw").symlink_to(store)
    (tmp_path / "secret.ldr").write_text("0 secret\n")
    (home / "link.ldr").symlink_to(tmp_path / "secret.ldr")
    (home / "sub.ldr").write_text("0 sub\n")
    return home


@pytest.mark.parametrize(
    ("linked", "part", "found"),
    [
        (True, "3001.dat", ".ldraw/parts/3001.dat"),
        (False, "u.dat", ".ldraw/ldrawunf.zip/parts/u.dat"),
    ],
    ids=["linked-library", "zipped-unofficial-parts"],
)
def test_a_library_inside_the_models_folder_is_followed_as_the_library(
    run, tmp_path, linked, part, found
):
    """A model in `~` with the library at `~/.ldraw`: every part the importer
    found in the library is also under the model's folder, and was checked as
    a file beside the model. Through a linked library each part "resolved
    outside the model's directory" and the model was refused; a part in a
    zipped unofficial library crashed the import with NotADirectoryError
    (stat through the zip file) before the report was printed. Library files
    are not checked (CHANGELOG); `bill_of_materials` lists this model."""
    home = _home(tmp_path, linked)
    library = {
        part: str(home / found),
        "sub.ldr": str(home / "sub.ldr"),
        "link.ldr": str(home / "link.ldr"),
    }
    fake, out, code = run(
        [part, "sub.ldr", "9999.dat"], library, model=home, lib=home / ".ldraw"
    )
    assert code == "returned"
    assert out.text().splitlines()[0] == _report(["9999.dat"], [])
    assert [j[0] for j in fake.journal].count("render") == 3

    # Control, same library: a file beside the model that links out of the
    # model's folder is still refused, and nothing is rendered.
    fake, out, code = run([part, "link.ldr"], library, model=home, lib=home / ".ldraw")
    assert code == 3
    refusal = (
        "reference 'link.ldr' resolves outside the model's directory; "
        "refusing to follow it"
    )
    assert out.text() == _report([], [refusal]) + "\n"
    assert "render" not in [j[0] for j in fake.journal]


# ------------------------------------------- azimuths as the renderer sends them


def test_an_azimuth_the_renderer_accepts_as_a_fraction_is_rendered(run):
    """`render.check_render_request` accepts any real number of degrees and
    sends each as `str(a)`: `Fraction(1, 3)` arrives as `1/3`. `float()`
    refused that inside the render loop, after the import and after every
    earlier view had rendered, so the call failed as a Blender traceback."""
    fake, out, code = run(["3001.dat"], azimuths="-60,1/3,-7/2")
    assert code == "returned"
    assert out.text().splitlines()[1:] == [
        f"RENDERED {run.out}_{i}.png" for i in range(3)
    ]
    views = [j[2] for j in fake.journal if j[0] == "render"]
    e = math.radians(ELEVATION)
    for degrees, view in zip((-60.0, 1 / 3, -3.5), views, strict=True):
        a = math.radians(degrees)
        assert view["location"] == pytest.approx(
            (
                CENTER[0] + DISTANCE * math.cos(e) * math.cos(a),
                CENTER[1] + DISTANCE * math.cos(e) * math.sin(a),
                CENTER[2] + DISTANCE * math.sin(e),
            ),
            rel=1e-12,
        )


@pytest.mark.parametrize("azimuths", ["0,x", "0,", "", "0,inf", "0,nan", "1/0"])
def test_an_azimuth_list_with_a_bad_entry_stops_before_the_import(
    run, capsys, azimuths
):
    """A bad entry was found only in the render loop: the model had been
    imported, the report printed and each view before it rendered, and the
    run then ended in a ValueError traceback (or, for `inf`, a math domain
    error; `nan` rendered a camera at NaN)."""
    fake, out, code = run(["3001.dat"], azimuths=azimuths)
    assert code == 2
    assert fake.journal == []
    assert out.text() == ""
    assert capsys.readouterr().err.endswith(
        f"error: argument --azimuths: {azimuths!r} is not a comma-separated "
        "list of finite numbers of degrees\n"
    )

    # Positive control, same test: the default pair renders.
    fake, out, code = run(["3001.dat"], azimuths="-60,120")
    assert code == "returned"
    assert [j[0] for j in fake.journal].count("render") == 2
