"""Correctness review of render.py, 2026-12-15.

Each test drives a defect that was reproduced on the code before its fix:

- an `LDRAW_MCP_BLENDER` or `LDRAW_LIBRARY_PATH` the filesystem cannot even
  look up (a name past NAME_MAX) leaked a bare `OSError` from the lookup on
  3.11-3.13, so `check_renderer` lost its per-piece report, and on 3.14 was
  called "does not exist"; a symlink loop was "does not exist" everywhere;
- `LDRAW_LIBRARY_PATH=~/lib` was refused as having no `parts/` folder, while
  `ldraw-mcp-setup` expands the same value and installs into `$HOME/lib`;
- an azimuth `check_render_request` accepts (a `Fraction`) was formatted with
  `str()` as `1/3`, which the render script's `float()` cannot parse, so the
  render failed inside Blender after the request had been accepted (fixed on
  the reading side by #123: the script's `parse_args` reads a fraction);
- a model or library path starting with `-` was passed as its own argv item,
  which the render script's argparse reads as an option and exits 2 on;
- one byte of Blender's output that is not in the locale's encoding made
  `subprocess.run` raise `UnicodeDecodeError` and threw away a finished render.

Every Blender here is a real executable run by the real `subprocess.run`: a
Python stand-in that writes one view per azimuth, records its argv and prints
what its plan says. The argv it received is then replayed through the real
`blender_script.main` against `blender_fake`, so what render.py sends is read
by the parser that reads it in Blender. Nothing is installed or downloaded;
HOME, PATH and every folder are under tmp_path.
"""

import json
import math
import shutil
import sys
from fractions import Fraction
from pathlib import Path

import blender_fake
import pytest
from addon_report import ADDON_LINE
from blender_fake import FakeBlender, Matrix, obj

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server, setup_cli

DATA = Path(__file__).resolve().parent / "data"
FIXTURE_LIBRARY = DATA / "ldraw"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
WELL_FORMED = 'LDRAW_MCP_REPORT {"missing": [], "refused": []}'

# Reads both `--opt value` and `--opt=value`, so the stand-in records what it
# was given whichever form render.py uses; the replay below decides if Blender
# would have read it.
STAND_IN = """\
import json, shutil, sys
from pathlib import Path

me = Path(sys.argv[0])
plan = json.loads(me.with_suffix(".json").read_text())
with open(me.with_suffix(".argv"), "a") as rec:
    rec.write(json.dumps(sys.argv) + "\\n")
args = sys.argv[sys.argv.index("--") + 1 :]

def value(name):
    for i, a in enumerate(args):
        if a == name:
            return args[i + 1]
        if a.startswith(name + "="):
            return a[len(name) + 1 :]

for i in range(len(value("--azimuths").split(","))):
    shutil.copyfile(plan["view"], f"{value('--out')}_{i}.png")
sys.stdout.buffer.write(bytes.fromhex(plan["log"]))
sys.stdout.buffer.flush()
print(plan["report"], flush=True)
sys.exit(plan["exit"])
"""


def _blender(folder: Path, *, log: bytes = b"", exit: int = 0) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan = {"view": str(VIEW), "report": WELL_FORMED, "log": log.hex(), "exit": exit}
    program.with_suffix(".json").write_text(json.dumps(plan))
    return program


def _argvs(program: Path) -> list[list[str]]:
    rec = program.with_suffix(".argv")
    lines = rec.read_text().splitlines() if rec.exists() else []
    return [json.loads(line) for line in lines]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A stand-in Blender and the fixture library as the two overrides."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    blender = _blender(tmp_path / "bin")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(FIXTURE_LIBRARY))
    model = tmp_path / "model.ldr"
    model.write_text(BRICK)
    return {"blender": blender, "model": model, "out": tmp_path / "out.png"}


def _replay(monkeypatch, argv):
    """Run the real blender_script.main on `argv` against a fake Blender whose
    scene is a unit box at the origin. Returns the fake and how main ended."""
    fake = FakeBlender(monkeypatch, meshes=[obj("MESH", Matrix())])
    script = blender_fake.load(
        monkeypatch,
        bpy=fake.bpy,
        addon_utils=fake.addon_utils,
        mathutils=blender_fake.mathutils_module(),
    )
    monkeypatch.setattr(sys, "argv", argv)
    try:
        script.main()
    except SystemExit as exc:  # argparse's refusal is exit 2
        return fake, exc.code
    except ValueError as exc:  # float() of an azimuth it cannot read
        return fake, exc
    return fake, "returned"


def _imported(fake) -> dict:
    (call,) = [j[1] for j in fake.journal if j[0] == "importldraw"]
    return {"filepath": call["filepath"], "ldrawPath": call["ldrawPath"]}


def _azimuths_rendered(fake) -> list[float]:
    """Each view's azimuth in degrees, read back from where the camera stood
    around the box's centre (the origin), in (-180, 180]."""
    locs = [j[2]["location"] for j in fake.journal if j[0] == "render"]
    return [math.degrees(math.atan2(y, x)) for x, y, _ in locs]


# ---------------------------------------------------------- unusable override

LONG = "x" * 300  # past NAME_MAX (255) on every filesystem CI runs on
# main's wording (9473eff) for an override the filesystem refuses to look up
UNREADABLE = "point it at a path this user can read, or unset it"

_BLENDER = (
    "LDRAW_MCP_BLENDER",
    ldraw_render.find_blender,
    "point it at the blender binary, or unset it to search PATH",
)
_LIBRARY = (
    "LDRAW_LIBRARY_PATH",
    ldraw_render.ldraw_library_dir,
    (
        "run `ldraw-mcp-setup` to install the library there, or point it at an "
        "LDraw library"
    ),
)


def _unusable(tmp_path: Path, kind: str) -> tuple[str, str]:
    """A path the filesystem refuses to look up, and its strerror."""
    if kind == "too long":
        return str(tmp_path / LONG), "File name too long"
    loop = tmp_path / "loop"
    loop.symlink_to(loop)  # stat() of it, or of anything under it, is ELOOP
    return str(loop), "Too many levels of symbolic links"


# The answer is the same on every Python: Path.exists()/is_dir() returned
# False for ELOOP on 3.11-3.13 and for every OSError on 3.14, so these were
# "does not exist" on some versions and a bare OSError on others.
@pytest.mark.parametrize("kind", ["too long", "symlink loop"])
@pytest.mark.parametrize(
    "var, lookup, advice", [_BLENDER, _LIBRARY], ids=["blender", "library"]
)
def test_an_override_the_filesystem_cannot_look_up_is_refused_by_name(
    env, tmp_path, monkeypatch, var, lookup, advice, kind
):
    bad, reason = _unusable(tmp_path, kind)
    monkeypatch.setenv(var, bad)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        lookup()
    assert str(caught.value) == (
        f"{var} is set to {bad!r}, which cannot be looked up ({reason}); {UNREADABLE}"
    )
    with pytest.raises(ldraw_render.LDrawRenderError) as again:
        ldraw_render.is_available()
    assert str(again.value) == str(caught.value)

    # Positive control, same test: the variable naming the real thing is used.
    good = env["blender"] if var == "LDRAW_MCP_BLENDER" else FIXTURE_LIBRARY
    monkeypatch.setenv(var, str(good))
    assert str(lookup()) == str(good)
    assert ldraw_render.is_available() is True


@pytest.mark.parametrize(
    "var, lookup, advice", [_BLENDER, _LIBRARY], ids=["blender", "library"]
)
def test_an_override_under_a_file_names_nothing_as_before(
    env, tmp_path, monkeypatch, var, lookup, advice
):
    """ENOTDIR is "not there", not "cannot be looked up": a path through a
    file names nothing, on every Python, as it did before."""
    bad = str(env["model"] / "x")  # model.ldr is a file
    monkeypatch.setenv(var, bad)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        lookup()
    nothing = "does not exist" if var == "LDRAW_MCP_BLENDER" else "has no parts/ folder"
    assert str(caught.value) == f"{var} is set to {bad!r}, which {nothing}; {advice}"


def test_a_library_whose_parts_is_a_file_has_no_parts_folder(
    env, tmp_path, monkeypatch
):
    """The contract's "stat() succeeds" row for the library: parts/ must be a
    folder. stat() of a file named `parts` succeeds, so only the S_ISDIR check
    tells it from a library."""
    fake = tmp_path / "fake-lib"
    fake.mkdir()
    (fake / "parts").write_text("not a folder\n")
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(fake))
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.ldraw_library_dir()
    assert str(caught.value) == (
        f"LDRAW_LIBRARY_PATH is set to {str(fake)!r}, which has no parts/ folder; "
        f"{_LIBRARY[2]}"
    )
    # Positive control: the same shape with parts/ a folder is the library.
    real = tmp_path / "real-lib"
    (real / "parts").mkdir(parents=True)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(real))
    assert ldraw_render.ldraw_library_dir() == real


def test_check_renderer_reports_an_unusable_override_on_its_own_line(
    env, tmp_path, monkeypatch
):
    bad = str(tmp_path / LONG)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", bad)
    assert server.check_renderer() == "\n".join(
        [
            (
                f"blender: REFUSED: LDRAW_MCP_BLENDER is set to {bad!r}, which "
                f"cannot be looked up (File name too long); {UNREADABLE}"
            ),
            f"ldraw library: {FIXTURE_LIBRARY}",
            ADDON_LINE,
            "available: False",
        ]
    )
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(env["blender"]))
    assert server.check_renderer() == "\n".join(
        [
            f"blender: {env['blender']}",
            f"ldraw library: {FIXTURE_LIBRARY}",
            ADDON_LINE,
            "available: True",
        ]
    )


# ------------------------------------------------------------- ~ in the library


def test_a_library_under_tilde_is_the_one_ldraw_mcp_setup_installed(
    tmp_path, monkeypatch
):
    """`ldraw-mcp-setup` with LDRAW_LIBRARY_PATH=~/lib installs into
    $HOME/lib; the renderer has to find the library there."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/lib")
    installed = []

    def install(folder, force=False):  # stands in for the download, no network
        shutil.copytree(FIXTURE_LIBRARY, folder)
        installed.append(folder)
        return True

    monkeypatch.setattr(setup_cli, "install_ldraw_library", install)
    monkeypatch.setattr(sys, "argv", ["ldraw-mcp-setup", "--skip-addon"])
    setup_cli.main()

    assert installed == [home / "lib"]
    assert ldraw_render.ldraw_library_dir() == home / "lib"


def test_a_tilde_that_names_no_home_folder_is_refused_by_name(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~no-such-user-ldraw-mcp/lib")
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.ldraw_library_dir()
    assert str(caught.value) == (
        "LDRAW_LIBRARY_PATH is set to '~no-such-user-ldraw-mcp/lib', which "
        "cannot be looked up (its ~ names no home folder); run `ldraw-mcp-setup` "
        "to install the library there, or point it at an LDraw library"
    )
    # Without parts/ under the expanded folder, the refusal names the value
    # as it was given.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", "~/empty")
    (tmp_path / "empty").mkdir()
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.ldraw_library_dir()
    assert str(caught.value) == (
        "LDRAW_LIBRARY_PATH is set to '~/empty', which has no parts/ folder; "
        "run `ldraw-mcp-setup` to install the library there, or point it at "
        "an LDraw library"
    )
    # Positive control: the same folder with parts/ is found.
    (tmp_path / "empty" / "parts").mkdir()
    assert ldraw_render.ldraw_library_dir() == tmp_path / "empty"


# --------------------------------------------- what render.py tells the script


@pytest.mark.parametrize(
    "azimuths, degrees",
    [
        ([Fraction(1, 3), Fraction(-721, 2)], [1 / 3, -0.5]),
        # Positive control: plain floats and ints, as the MCP tools send.
        ([-60.0, 120], [-60.0, 120.0]),
    ],
)
def test_every_accepted_azimuth_is_one_the_render_script_can_read(
    env, monkeypatch, azimuths, degrees
):
    ldraw_render.check_render_request(azimuths, 24, 64)
    result = ldraw_render.render_ldraw_report(
        str(env["model"]), str(env["out"]), azimuths=azimuths, samples=24,
        resolution=64,
    )  # fmt: skip
    assert result == ldraw_render.RenderResult(str(env["out"]), ())
    (argv,) = _argvs(env["blender"])

    fake, ended = _replay(monkeypatch, argv)

    assert ended == "returned"
    assert _azimuths_rendered(fake) == pytest.approx(degrees, abs=1e-9)


@pytest.mark.parametrize("name", ["-model.ldr", "--model.ldr", "model.ldr"])
def test_a_model_and_library_whose_paths_start_with_a_dash_reach_the_importer(
    env, tmp_path, monkeypatch, name
):
    """Relative paths, as `render_ldraw_file` passes a relative path on."""
    monkeypatch.chdir(tmp_path)
    Path(name).write_text(BRICK)
    library = name.removesuffix(".ldr") + "-lib"  # "-model-lib" for "-model.ldr"
    shutil.copytree(FIXTURE_LIBRARY, library)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", library)

    ldraw_render.render_ldraw_report(name, str(env["out"]), azimuths=[0.0])
    (argv,) = _argvs(env["blender"])
    fake, ended = _replay(monkeypatch, argv)

    assert ended == "returned"
    # The same files, named from the folder Blender is started in.
    assert _imported(fake) == {
        "filepath": str(Path.cwd() / name),
        "ldrawPath": str(Path.cwd() / library),
    }


def test_a_relative_path_through_a_symlink_names_the_file_the_os_opens(
    env, tmp_path, monkeypatch
):
    """`link/../m.ldr` is the model beside the link's TARGET; a lexical
    normalisation (os.path.abspath) would name the one beside the link."""
    real = tmp_path / "real" / "sub"
    real.mkdir(parents=True)
    (real.parent / "m.ldr").write_text(BRICK)
    (tmp_path / "link").symlink_to(real)
    monkeypatch.chdir(tmp_path)

    ldraw_render.render_ldraw_report("link/../m.ldr", str(env["out"]), azimuths=[0.0])
    (argv,) = _argvs(env["blender"])
    fake, ended = _replay(monkeypatch, argv)

    assert ended == "returned"
    imported = Path(_imported(fake)["filepath"])
    assert imported.read_text() == BRICK  # the OS opens the model, not nothing
    assert imported.resolve() == (real.parent / "m.ldr").resolve()


# ------------------------------------------------------- Blender's own output


def test_a_byte_blender_prints_outside_the_encoding_does_not_lose_the_render(
    env, monkeypatch
):
    blender = _blender(env["blender"].parent / "latin1", log=b"Loading caf\xe9.ldr\n")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    result = ldraw_render.render_ldraw_report(
        str(env["model"]), str(env["out"]), azimuths=[0.0]
    )
    assert result == ldraw_render.RenderResult(str(env["out"]), ())
    assert env["out"].read_bytes().startswith(b"\x89PNG")

    # A failing render still shows the line, with the byte replaced.
    failing = _blender(
        env["blender"].parent / "failing", log=b"Loading caf\xe9.ldr\n", exit=1
    )
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(failing))
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(
            str(env["model"]), str(env["out"]), azimuths=[0.0]
        )
    assert str(caught.value) == (
        "blender render failed (exit 1, missing 0 view(s)):\n"
        f"Loading caf�.ldr\n{WELL_FORMED}"
    )

    # Positive control: a clean log renders as before.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(env["blender"]))
    result = ldraw_render.render_ldraw_report(
        str(env["model"]), str(env["out"]), azimuths=[0.0]
    )
    assert result == ldraw_render.RenderResult(str(env["out"]), ())
