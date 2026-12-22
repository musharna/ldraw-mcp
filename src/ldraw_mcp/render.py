"""
High-quality LDraw rendering via headless Blender + ImportLDraw.

The 'see the actual model' protocol: point at an LDraw model, render it
with real part geometry (studs, slopes, window glass) in Blender, and
stitch the views into one PNG.

Availability requires: a blender binary, the io_scene_importldraw addon,
and an LDraw parts library (~/.ldraw). Everything degrades gracefully:
callers check is_available() or catch LDrawRenderError. is_available() does
not look for the addon; check_renderer does, through find_addon().

Environment variables:
  LDRAW_MCP_BLENDER   path to the blender binary (overrides PATH lookup),
                      a leading ~ expanded; set to a path that does not
                      exist or cannot be looked up, every lookup raises
                      LDrawRenderError naming it, and set to one this user
                      cannot execute, is_available() is False
  LDRAW_MCP_DISABLE   set to "1" to turn rendering off: is_available() is
                      False and render_ldraw() refuses
  LDRAW_LIBRARY_PATH   path to the LDraw parts library, a leading ~ expanded
                      as ldraw-mcp-setup expands it; set to a folder
                      without parts/, or one that cannot be looked up, every
                      lookup raises LDrawRenderError
"""

import contextlib
import json
import math
import numbers
import operator
import os
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from collections.abc import Iterable, Sequence, Sized
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from . import bom as ldraw_bom

BLENDER_SCRIPT = Path(__file__).parent / "blender_script.py"

# These two are exactly 180 degrees apart, which LOOKS like a mistake: on a
# symmetric model the two panels are near-mirror images and read as redundant.
# They are not. The silhouettes mirror; the visible FACES are opposite ones, and
# opposing views are what maximises how much of the model you actually see.
#
# MEASURED by ray-casting each camera against the mesh and taking the union of
# faces hit (tools/measure_azimuth_coverage.py), as a fraction of the faces
# reachable from any azimuth at this elevation:
#
#   second view held against -60      symmetric   asymmetric
#     +90 degrees apart .............   47.5%       35.9%
#     +120 degrees apart ............   50.7%       38.4%
#     +180 degrees apart (this) .....   53.2%       42.2%
#
# Coverage rises with separation and peaks at 180. Re-spacing these to "reduce
# redundancy" costs about 6 points of coverage — verify with the tool before
# changing them.
#
# The real gain is a THIRD view, not a different pair: (-60, 60, 180) measures
# 61.8% / 53.5%. That is a deliberate open choice, not an oversight — it widens
# the output image and costs ~50% more render time.
#
# Ceiling worth knowing: even three views see only ~53-63%, because elevation is
# fixed at 22 degrees and nothing ever looks down on or up at the model.
DEFAULT_AZIMUTHS = (-60.0, 120.0)
# The names blender_script.enable_addon asks Blender for.
_ADDON_MODULES = ("io_scene_importldraw", "importldraw")

# A render that produces a well-formed PNG of nothing is the failure mode that
# shipped as issue #14: blender exits 0, the file exists, and every layer above
# reports success. Fixing the clip planes removed one *cause* of an empty scene;
# it did nothing to make an empty scene *detectable*. Hidden objects, a misaimed
# camera, an import that yields no geometry, or dead lights all still render a
# valid blank PNG. This is the output postcondition the render path never had.
#
# The predicate is the largest per-channel extrema spread, not a count of
# differing pixels, because spread does not depend on how much of the frame the
# model fills -- a single dark pixel swings it. That keeps a small part rendered
# at high resolution from reading as blank. MEASURED on real renders
# (200x200, cycles, 16 samples, white world):
#
#   blank frame, model inside the near clip plane ...   6   <- sampling noise
#   model covering ~1% of the frame .................. 207
#   model covering ~33% of the frame ................. 232
#   published 0.2.1 render, 1200x600 ................. 245
#
# 24 sits ~4x above the observed noise floor and ~8x below the sparsest real
# render. It is deliberately not the midpoint: a false positive breaks a working
# render, while a false negative merely restores the pre-guard behaviour.
BLANK_FRAME_MAX_SPREAD = 24


class LDrawRenderError(Exception):
    """Blender render failed or is unavailable."""


# blender_script.py prints one line starting with this after the import: a JSON
# object whose "missing" list names every file the importer looked for and did
# not find. The same string is in that script (a test checks).
REPORT_PREFIX = "LDRAW_MCP_REPORT "


@dataclass(frozen=True)
class RenderResult:
    """A finished render: the stitched PNG and what is missing from it.

    `missing_files` are the referenced files ImportLDraw could not find and
    therefore left out of the picture, in the order it looked for them. Empty
    means every referenced file was found.
    """

    png: str
    missing_files: tuple[str, ...]


def _read_report(output: str) -> dict | None:
    """The report blender_script.py printed, or None when it printed none.

    The report is exactly {"missing": [names], "refused": [messages]}; any
    other line after the prefix means this file and blender_script.py are out
    of step, and is refused with the line itself. Read loosely, a report
    without "refused" passed as "nothing refused", a string of missing names
    was listed one character at a time, and the rest reached the caller as a
    bare `Expecting value` or a masked KeyError.
    """
    lines = [ln for ln in output.splitlines() if ln.startswith(REPORT_PREFIX)]
    if not lines:
        return None
    if len(lines) > 1:
        raise LDrawRenderError(f"blender reported {len(lines)} times; expected once")
    line = lines[0]
    shown = line[:300]  # the line is model data; a megabyte of it is no help
    try:
        report = json.loads(line[len(REPORT_PREFIX) :])
    except (ValueError, RecursionError) as exc:
        # RecursionError is how json.loads refuses nesting deeper than the
        # stack: it is not a ValueError, and escaped as a crash.
        raise LDrawRenderError(
            f"blender's report is not JSON ({exc}): {shown!r}; "
            "blender_script.py and render.py are out of step"
        ) from exc
    well_formed = (
        isinstance(report, dict)
        and sorted(report) == ["missing", "refused"]
        and all(
            isinstance(report[key], list)
            and all(isinstance(item, str) for item in report[key])
            for key in report
        )
    )
    if not well_formed:
        raise LDrawRenderError(
            'blender\'s report is not {"missing": [names], "refused": [messages]}: '
            f"{shown!r}; blender_script.py and render.py are out of step"
        )
    return report


# Bounds on what a caller may ask Blender for. Below them Blender does not
# refuse, it CLAMPS: a resolution of 3 rendered a 4x4 image and the tool
# reported success. Above them nothing refused either, and a resolution of 10**6
# ran into the timeout. Both have to be decided here, before Blender starts.
#
# MIN_RESOLUTION: well under anything legible, well above Blender's clamp at 4.
# The per-view caps bound each argument alone; MAX_PIXEL_SAMPLES bounds the
# work they multiply into (resolution^2 x samples x views). MEASURED, Cycles CPU
# on 16 cores, one view of one brick: 640^2 x 24 (9.8M) in 19 s, 1024^2 x 128
# (134M) in 76 s. The budget is that second point: about 4x under the 600 s
# timeout here, so a slower host still finishes. The tools' default
# (640^2 x 24 x 2 views = 19.7M) is about 7x inside it.
MIN_RESOLUTION = 32
MAX_RESOLUTION = 2048
MAX_SAMPLES = 1024
MAX_VIEWS = 8
MAX_PIXEL_SAMPLES = 2**27

# The longest `timeout` a render may be given, in seconds. A day is far past the
# budget above (about 76 s on 16 cores) and far inside what subprocess can wait
# for: 1e10 s, like inf, left subprocess as OverflowError once Blender had run.
MAX_TIMEOUT = 24 * 60 * 60


def _is_int(value: object) -> bool:
    return isinstance(value, numbers.Integral) and not isinstance(value, bool)


def _wrong_type(azimuths: object, samples: object, resolution: object) -> str | None:
    """What is not the type check_render_request compares and multiplies, or
    None. Blender parses --resolution/--samples with int(), so 640.0 or True
    would be rejected there, late. A numpy array of azimuths has always worked,
    so the container is checked as Sized + Iterable, not Sequence."""
    for name, value in (("resolution", resolution), ("samples", samples)):
        if not _is_int(value):
            return f"{name} {value!r} is not an integer"
    if isinstance(azimuths, (str, bytes)) or not (
        isinstance(azimuths, Sized) and isinstance(azimuths, Iterable)
    ):
        return f"azimuths {azimuths!r} is not a sequence of numbers of degrees"
    for a in azimuths:
        if not isinstance(a, numbers.Real) or isinstance(a, bool):
            return f"azimuth {a!r} is not a number of degrees"
    return None


def check_render_request(
    azimuths: Sequence[float], samples: int, resolution: int
) -> None:
    """Raise ValueError, naming the argument and its bound, for a request
    Blender would clamp, reject late, or not finish."""
    # Types first: the bounds below compared a string and leaked TypeError (#95).
    problem = _wrong_type(azimuths, samples, resolution)
    if problem:
        raise ValueError(problem)
    # As Python ints from here: a numpy int32 or int16 is Integral, and
    # multiplied in its own width the work below wrapped to 0 and an
    # over-budget render started Blender.
    resolution, samples = operator.index(resolution), operator.index(samples)
    if not MIN_RESOLUTION <= resolution <= MAX_RESOLUTION:
        raise ValueError(
            f"resolution {ldraw_bom.shown_int(resolution)} is outside "
            f"{MIN_RESOLUTION}..{MAX_RESOLUTION}"
        )
    if not 1 <= samples <= MAX_SAMPLES:
        raise ValueError(
            f"samples {ldraw_bom.shown_int(samples)} is outside 1..{MAX_SAMPLES}"
        )
    if not 1 <= len(azimuths) <= MAX_VIEWS:
        raise ValueError(
            f"{len(azimuths)} azimuths given; between 1 and {MAX_VIEWS} views are rendered"
        )
    for a in azimuths:
        try:
            finite = math.isfinite(a)
        except OverflowError:
            # isfinite converts to float, and an int or Fraction past 1.8e308
            # has none. Blender parses each azimuth with float(), so there it
            # would be inf. Not formatted into the message: str() of an int
            # past 4300 digits raises too.
            raise ValueError(
                "azimuth too large to be a finite number of degrees"
            ) from None
        if not finite:
            raise ValueError(f"azimuth {a} is not a finite number of degrees")
    work = resolution * resolution * samples * len(azimuths)
    if work > MAX_PIXEL_SAMPLES:
        raise ValueError(
            f"resolution^2 x samples x views = {work} is over the render budget of "
            f"{MAX_PIXEL_SAMPLES}; lower one of them"
        )


def _check_timeout(timeout: object) -> None:
    """Raise ValueError, naming timeout, for one that cannot bound a render.

    subprocess.run took it unchecked: a str started Blender and then leaked a
    TypeError, 0 and -1 started Blender only to kill it, and nan, inf or a
    huge number escaped from subprocess as ValueError or OverflowError."""
    if not isinstance(timeout, numbers.Real) or isinstance(timeout, bool):
        # ValueError, like every refusal of a render argument here (#95): it is
        # the type the server surfaces to the caller.
        raise ValueError(f"timeout {timeout!r} is not a number of seconds")  # noqa: TRY004
    # Chained, so nan (every comparison False) is refused with the rest.
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(
            f"timeout {timeout} is outside 0 < timeout <= {MAX_TIMEOUT} seconds"
        )


#: The event that stops a render running in this context, or None. The MCP
#: server sets it for each render tool call and sets the event when the client
#: cancels the call; anyio's worker thread runs the tool in a copy of the
#: context, so the render sees it without an argument through every layer.
STOP: ContextVar[threading.Event | None] = ContextVar(
    "ldraw_mcp_render_stop", default=None
)

# How often a render with a STOP event looks at it.
STOP_POLL_SECONDS = 0.05


class _ProcessGroup:
    """A process group for everything one render starts, killed as a whole.

    Killing the process subprocess.run started reached only that process: a
    Blender run by a launcher (a shell wrapper, a version switcher) kept
    rendering after the timeout, orphaned. Blender joins this group, and so
    does everything it starts, so one killpg reaches all of it.

    The group is led by a placeholder that this object starts and reaps only
    after the last kill, so the group's id cannot be reused by another process
    while it can still be signalled. The placeholder waits on a pipe from this
    process, so it exits by itself if this process dies.
    """

    def __init__(self, stop: threading.Event | None):
        self._leader = subprocess.Popen(
            ["/bin/sh", "-c", "read _"],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            process_group=0,
        )
        self.id = self._leader.pid
        self.stop = stop
        self._done = threading.Event()
        self._watch = None
        if stop is not None:
            self._watch = threading.Thread(target=self._kill_once_stopped, daemon=True)
            self._watch.start()

    def _kill_once_stopped(self) -> None:
        # Kills on every poll after the stop, not once: a Blender that was
        # starting when the stop came joins the group after the first kill.
        while not self._done.wait(STOP_POLL_SECONDS):
            if self.stop.is_set():
                self.kill()

    def stopped(self) -> bool:
        return self.stop is not None and self.stop.is_set()

    def kill(self) -> None:
        os.killpg(self.id, signal.SIGKILL)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self._done.set()
        if self._watch is not None:
            self._watch.join()
        self.kill()
        self._leader.stdin.close()
        self._leader.wait()


def _look_up(var: str, env: str, path: Path) -> os.stat_result | None:
    """os.stat of the path an override names; None when nothing is there.

    The contract of both overrides, the same on every supported Python, is
    decided here and in the two lookups below, and nowhere else:

      unset or ""           the default search (PATH, ~/.local/bin/blender;
                            ~/.ldraw, /usr/share/ldraw)
      stat() succeeds       used (a leading ~ expanded): LDRAW_MCP_BLENDER
                            as given; LDRAW_LIBRARY_PATH only when parts/
                            under it is a directory
      ENOENT or ENOTDIR     "<VAR> is set to '<v>', which does not exist; ..."
                            (library: "which has no parts/ folder; ...")
      any other OSError     "<VAR> is set to '<v>', which cannot be looked up
                            (<strerror>); point it at a path this user can
                            read, or unset it"
      ~user, no such user   "... which cannot be looked up (its ~ names no
                            home folder); ..."

    A test of the three filesystem rows injects its fault at os.stat, the one
    call each of them reaches, not at pathlib.

    os.stat, not Path.exists()/is_dir(): those answer False for ENOENT,
    ENOTDIR, EBADF and ELOOP and raise the rest on Python 3.11-3.13, and
    answer False for every OSError on 3.14, so the same override was refused
    with "cannot be looked up" on one Python and "does not exist" on another.
    """
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise LDrawRenderError(
            f"{var} is set to {env!r}, which cannot be looked up "
            f"({exc.strerror or exc}); point it at a path this user can read, "
            "or unset it"
        ) from exc


def _home() -> Path | None:
    """The home folder; None when there is none (no HOME and no passwd entry
    for this uid), where Path.home() raises RuntimeError. The default searches
    then skip their place under it rather than fail the whole lookup."""
    try:
        return Path.home()
    except RuntimeError:
        return None


def find_blender() -> str | None:
    """LDRAW_MCP_BLENDER when it is set, else `blender` on PATH, else
    ~/.local/bin/blender; None when nothing is found.

    A set LDRAW_MCP_BLENDER that names nothing is refused, not skipped:
    skipping it ran whichever Blender was on PATH instead of the one asked for,
    or reported NOT FOUND and told the caller to set the variable they had set.
    """
    env = os.environ.get("LDRAW_MCP_BLENDER")
    if env:
        advice = "point it at the blender binary, or unset it to search PATH"
        blender = env
        if env.startswith("~"):
            # Expanded as LDRAW_LIBRARY_PATH is: an MCP client's env of
            # `~/blender/blender` is not run through a shell, and read
            # literally it named a folder `~` under the server's cwd.
            try:
                blender = str(Path(env).expanduser())
            except RuntimeError as exc:
                raise LDrawRenderError(
                    f"LDRAW_MCP_BLENDER is set to {env!r}, which cannot be looked "
                    f"up (its ~ names no home folder); {advice}"
                ) from exc
        info = _look_up("LDRAW_MCP_BLENDER", env, Path(blender))
        if info is None:
            raise LDrawRenderError(
                f"LDRAW_MCP_BLENDER is set to {env!r}, which does not exist; {advice}"
            )
        return blender
    found = shutil.which("blender")
    if found:
        return found
    home = _home()
    if home is None:
        return None
    local = home / ".local" / "bin" / "blender"
    return str(local) if local.exists() else None


def ldraw_library_dir() -> Path | None:
    """LDRAW_LIBRARY_PATH when it is set, else ~/.ldraw, else
    /usr/share/ldraw: the first with a parts/ folder; None when none has one.

    A set LDRAW_LIBRARY_PATH without parts/ is refused, not skipped, for the
    reason find_blender gives: skipping it rendered with, and answered every
    query from, a different library than the one asked for.
    """
    env = os.environ.get("LDRAW_LIBRARY_PATH")
    if env:
        advice = (
            "run `ldraw-mcp-setup` to install the library there, or point it "
            "at an LDraw library"
        )
        try:
            # `~` is expanded because ldraw-mcp-setup expands this same value
            # and installs there; read literally, `~/lib` named a folder the
            # setup never wrote to.
            folder = Path(env).expanduser()
        except RuntimeError as exc:
            # `~name` for no such user, or `~` with no home folder to give.
            raise LDrawRenderError(
                f"LDRAW_LIBRARY_PATH is set to {env!r}, which cannot be looked up "
                f"(its ~ names no home folder); {advice}"
            ) from exc
        parts = _look_up("LDRAW_LIBRARY_PATH", env, folder / "parts")
        if parts is None or not stat.S_ISDIR(parts.st_mode):
            raise LDrawRenderError(
                f"LDRAW_LIBRARY_PATH is set to {env!r}, which has no parts/ folder; "
                f"{advice}"
            )
        return folder
    home = _home()
    candidates = [home / ".ldraw"] if home is not None else []
    for c in (*candidates, Path("/usr/share/ldraw")):
        if (c / "parts").is_dir():
            return c
    return None


def find_addon(blender: str | None) -> Path | None:
    """The ImportLDraw add-on in Blender's usual add-on folders: this user's,
    then the ones unpacked beside `blender`. None when it is in none of them.

    Blender is not asked, since starting it takes seconds, so an add-on in a
    script folder set in its preferences is not seen. None is therefore a
    diagnosis for check_renderer, never a reason to refuse a render: the render
    script asks Blender itself.
    """
    home = _home()
    roots = []
    if home is not None:
        roots += [
            home / ".config" / "blender",
            home / "Library" / "Application Support" / "Blender",
        ]
    if blender is not None:
        # Not Path.resolve(): before 3.13 a symlink loop is a RuntimeError there.
        roots.append(Path(os.path.realpath(blender)).parent)
    for root in roots:
        for folder in sorted(root.glob("*/scripts/addons"), reverse=True):
            for name in _ADDON_MODULES:
                if (folder / name / "__init__.py").is_file():
                    return folder / name
    return None


def _disabled() -> bool:
    return os.environ.get("LDRAW_MCP_DISABLE") == "1"


def _executable(path: str) -> bool:
    """Whether the OS would run `path`: a regular file this user may execute.

    find_blender answers where Blender is (an override is used as given, so a
    stand-in for it can be any file); this answers whether a render could
    start it. Left to "found", a directory or a file without +x was reported
    available and every render then failed with "cannot execute blender".
    """
    return os.path.isfile(path) and os.access(path, os.X_OK)


def is_available() -> bool:
    if _disabled():
        return False
    blender = find_blender()
    return (
        blender is not None and ldraw_library_dir() is not None and _executable(blender)
    )


def render_ldraw(
    ldr_path: str,
    output_png: str,
    azimuths: Sequence[float] = DEFAULT_AZIMUTHS,
    samples: int = 32,
    resolution: int = 800,
    timeout: int = 600,
) -> str:
    """Render an .ldr file to a single side-by-side PNG of `azimuths` views.

    Returns the PNG path only. Use `render_ldraw_report` to also learn which
    referenced files were missing from the library and so from the picture.
    """
    return render_ldraw_report(
        ldr_path,
        output_png,
        azimuths=azimuths,
        samples=samples,
        resolution=resolution,
        timeout=timeout,
    ).png


def render_ldraw_report(
    ldr_path: str,
    output_png: str,
    azimuths: Sequence[float] = DEFAULT_AZIMUTHS,
    samples: int = 32,
    resolution: int = 800,
    timeout: int = 600,
) -> RenderResult:
    """`render_ldraw`, plus the files ImportLDraw could not find."""
    # The switch has to stop the render itself: it once only changed what
    # is_available() reported, and the tools rendered anyway.
    if _disabled():
        raise LDrawRenderError(
            "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"
        )
    check_render_request(azimuths, samples, resolution)
    _check_timeout(timeout)
    blender = find_blender()
    library = ldraw_library_dir()
    if blender is None or library is None:
        raise LDrawRenderError(
            "render unavailable (need blender + ImportLDraw addon "
            "+ LDraw library in ~/.ldraw; run `ldraw-mcp-setup`)"
        )
    # The importer reads the model whole with readlines(): a device such as
    # /dev/zero grew Blender's memory until the timeout, and a FIFO held it
    # there. Same rule, same message as bill_of_materials.
    ldraw_bom.check_model_file(Path(ldr_path))
    with tempfile.TemporaryDirectory() as td:
        prefix = str(Path(td) / "view")
        cmd = [
            blender,
            "-b",
            "--factory-startup",
            "-P",
            str(BLENDER_SCRIPT),
            "--",
            # Absolute, so a relative name starting with `-` is not read as an
            # option by the script's argparse. absolute(), not abspath(): it
            # keeps `..`, which the OS resolves through symlinks.
            "--ldr",
            str(Path(ldr_path).absolute()),
            "--out",
            prefix,
            "--azimuths=" + ",".join(str(a) for a in azimuths),
            "--samples",
            str(samples),
            "--resolution",
            str(resolution),
            "--ldraw-dir",
            str(Path(library).absolute()),
        ]
        # Nothing Blender starts outlives the render: the group is killed when
        # it ends, whether it finished, timed out, was stopped or interrupted.
        with _ProcessGroup(STOP.get()) as group:
            if group.stopped():
                raise LDrawRenderError("blender render stopped before it started")
            try:
                # encoding="utf-8": Blender writes UTF-8, and the locale's
                # codec (ASCII under LANG=C) garbled a non-ASCII path in a
                # traceback. errors="replace": the output is read for the
                # report line (JSON, ASCII) and a tail for the error message,
                # and one undecodable byte must not throw away a render that
                # had finished.
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout,
                    check=False,
                    process_group=group.id,
                )
            except subprocess.TimeoutExpired:
                raise LDrawRenderError(f"blender render timed out after {timeout}s")
            except OSError as exc:
                # find_blender() checks that the path exists, not that it can be
                # executed: a directory or a file without +x gets this far (#41).
                raise LDrawRenderError(
                    f"cannot execute blender at {blender!r}: "
                    f"{exc.strerror or exc} (set LDRAW_MCP_BLENDER to the blender binary)"
                ) from exc
            if group.stopped():
                raise LDrawRenderError("blender render stopped before it finished")
        report = _read_report(proc.stdout)
        # No report at all is decided below, by whether the render failed.
        refused = report["refused"] if report is not None else []
        if refused:
            # The reference rule refused the model inside Blender. Same check,
            # same error as bill_of_materials gives for this model.
            more = f" (and {len(refused) - 1} more)" if len(refused) > 1 else ""
            raise ldraw_bom.LDrawModelError(refused[0] + more)
        views = [Path(f"{prefix}_{i}.png") for i in range(len(azimuths))]
        missing = [v for v in views if not v.exists()]
        if proc.returncode != 0 or missing:
            # Each pipe split on its own: stdout cut off mid-line (a crash
            # during a status line) fused with the first line of stderr.
            lines = proc.stdout.splitlines() + proc.stderr.splitlines()
            tail = "\n".join(lines[-15:])
            not_found = report["missing"] if report is not None else []
            hint = (
                f"\nnot found in the LDraw library: {', '.join(not_found)}"
                if not_found
                else ""
            )
            raise LDrawRenderError(
                f"blender render failed (exit {proc.returncode}, "
                f"missing {len(missing)} view(s)):\n{tail}{hint}"
            )
        if report is None:
            # The views exist, but the script never said what it dropped, so a
            # missing part would read as a complete picture. Fail loud.
            raise LDrawRenderError(
                "blender rendered but the render script did not report which "
                "referenced files it could not find; blender_script.py and "
                "render.py are out of step"
            )
        # Checked per view rather than on the stitched result: one blank view
        # beside one good one still stitches into an image full of contrast, so
        # a check after _stitch would miss exactly half the failure.
        blank = [v for v in views if _frame_spread(v) <= BLANK_FRAME_MAX_SPREAD]
        if blank:
            raise LDrawRenderError(
                f"blender exited 0 but {len(blank)} of {len(views)} view(s) "
                "rendered blank -- no visible geometry. The model may be "
                "empty, hidden, or outside the camera frustum."
            )
        _stitch(views, output_png)
    return RenderResult(output_png, tuple(report["missing"]))


def _frame_spread(png_path) -> int:
    """Largest per-channel value range in a frame. Near zero means nothing drawn."""
    from PIL import Image

    # From each band's histogram rather than getextrema(), which returns a
    # (lo, hi) pair for one band but a tuple of pairs for several -- a union
    # that has to be narrowed at every call site to mean anything.
    # This is the first read of each view Blender wrote. A view it left
    # truncated or corrupt (a full disk, a crash after exit 0) raises PIL's
    # OSError, which escaped render_ldraw_report as a crash.
    try:
        with Image.open(png_path) as im:
            bands = im.convert("RGB").split()
    except OSError as exc:
        raise LDrawRenderError(
            f"blender exited 0 but left view {Path(png_path).name} unreadable ({exc})"
        ) from exc
    spread = 0
    for band in bands:
        used = [value for value, count in enumerate(band.histogram()) if count]
        spread = max(spread, used[-1] - used[0])
    return spread


def _stitch(view_paths, output_png: str) -> None:
    """Combine view PNGs horizontally into one image."""
    from PIL import Image

    # Each view is closed by the stack, including the ones already open when a
    # later one cannot be: a bare list of Image.open() closed none of them.
    with contextlib.ExitStack() as stack:
        images = [stack.enter_context(Image.open(p)) for p in view_paths]
        height = max(im.height for im in images)
        width = sum(im.width for im in images)
        combined = Image.new("RGB", (width, height), (255, 255, 255))
        x = 0
        for im in images:
            combined.paste(im, (x, (height - im.height) // 2))
            x += im.width
    combined.save(output_png)
