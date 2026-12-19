"""`render.render_ldraw_report`: every refusal and failure message, compared
whole, and the edges its checks sit on.

42 of its 151 mutants survived the nightly run (#40). The tests that reach it
read fragments of what it says: the disable switch by `"LDRAW_MCP_DISABLE" in`,
a missing renderer by `match="unavailable"`, a missing report by `match="did
not report"`, a blank view by `"blank" in` and `"1 of 2" in`, an unexecutable
Blender by its path alone. So a message could gain `XX`, change case, or lose
any word the fragment does not cover. Beyond the messages:

- its own defaults were never seen: `render_ldraw` forwards all six arguments,
  and no test that calls it directly with a default in place reads that value
  where Blender receives it;
- the one missing-renderer test takes Blender away, and on a runner with no
  LDraw library finds no library either, so the `or` between them could become
  `and`;
- the one refusal test reported one refused reference, so the "(and N more)"
  count was never printed;
- no failed render had Blender exit non-zero with every view written, or exit
  0 with a view missing, and no test read a failure message past its first
  line: the last 15 lines of output and the names the library lacked went
  unread;
- the blank-view tests use a real blank (spread 6) and a real render (232),
  so no view sat on the threshold (24), where `<=` and `<` differ.

Each refusal and failure below is compared whole, by `==`, and sits beside a
valid call that renders, in the same test. Blender is a spy that starts
nothing, except in the two tests that run a real process in its place: a
directory the kernel refuses to execute, and a stand-in executable whose output
comes back through real pipes.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from ldraw_mcp import bom
from ldraw_mcp import render as ldraw_render

# A real 200x200 view from Blender (see test_blank_frame_guard.py), so the
# blank-frame check passes on its merits.
VIEW = Path(__file__).parent / "data" / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"

LEAVES = (
    "reference '../outside/secret.ldr' leaves the model's directory; "
    "refusing to follow it"
)
RESOLVES = (
    "reference 'link.ldr' resolves outside the model's directory; refusing to follow it"
)
HOME = "reference '~/x.dat' leaves the model's directory; refusing to follow it"


def _report(missing=(), refused=()):
    """The line blender_script.py prints after the import."""
    fields = {"missing": list(missing), "refused": list(refused)}
    return ldraw_render.REPORT_PREFIX + json.dumps(fields) + "\n"


def _paths(tmp_path):
    """A model on disk and where its picture goes."""
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    return str(model), tmp_path / "out.png"


class FakeBlender:
    """Stands in for `subprocess.run`. Records each call, writes `views` where
    blender_script.py writes them (`<--out>_<i>.png`; None leaves that view
    unwritten), and returns `returncode`, `stdout` and `stderr`. With
    `times_out` set it raises what `subprocess.run` raises past its timeout."""

    def __init__(self, tmp_path):
        self.path = str(tmp_path / "bin" / "blender")
        self.library = tmp_path / "ldraw"
        self.views = [VIEW, VIEW]
        self.returncode = 0
        self.stdout = _report()
        self.stderr = ""
        self.times_out = False
        self.calls = []

    def run(self, cmd, **kwargs):
        self.calls.append((cmd, kwargs))
        if self.times_out:
            raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
        prefix = cmd[cmd.index("--out") + 1]
        for i, source in enumerate(self.views):
            if source is not None:
                Path(f"{prefix}_{i}.png").write_bytes(Path(source).read_bytes())
        return subprocess.CompletedProcess(
            cmd, self.returncode, self.stdout, self.stderr
        )


@pytest.fixture
def blender(monkeypatch, tmp_path):
    fake = FakeBlender(tmp_path)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: fake.path)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: fake.library)
    monkeypatch.setattr(ldraw_render.subprocess, "run", fake.run)
    return fake


# Run by the real `subprocess.run`: on the command line it is given, it does
# what blender_script.py does (one view per azimuth at `<--out>_<i>.png`), then
# writes the planned output to each pipe and exits with the planned code.
STAND_IN = """\
import json, shutil, sys
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
sys.stdout.write(plan["stdout"])
sys.stderr.write(plan["stderr"])
sys.exit(plan["exit"])
"""


def _stand_in_blender(monkeypatch, tmp_path, *, exit_code, stdout, stderr=""):
    """Put a real executable running STAND_IN where Blender is looked up, and
    return its path."""
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan = {"view": str(VIEW), "stdout": stdout, "stderr": stderr, "exit": exit_code}
    program.with_suffix(".json").write_text(json.dumps(plan))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(program))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")
    return str(program)


def test_a_call_that_sets_nothing_renders_with_the_defaults(blender, tmp_path):
    """The other callers pass all six arguments or read nothing of the
    command, so this is the one call that sees the function's own defaults."""
    model, out = _paths(tmp_path)
    blender.stdout = "Blender 4.2.0\n" + _report(missing=["3001x_nope.dat"])

    result = ldraw_render.render_ldraw_report(model, str(out))

    assert result == ldraw_render.RenderResult(str(out), ("3001x_nope.dat",))
    ((cmd, kwargs),) = blender.calls
    # The one value no argument decides: the temp dir the views go to.
    tempdir = Path(cmd[cmd.index("--out") + 1]).parent
    assert cmd == [
        blender.path,
        "-b",
        "--factory-startup",
        "-P",
        str(ldraw_render.BLENDER_SCRIPT),
        "--",
        "--ldr",
        model,
        "--out",
        str(tempdir / "view"),
        "--azimuths=-60.0,120.0",
        "--samples",
        "32",
        "--resolution",
        "800",
        "--ldraw-dir",
        str(blender.library),
    ]
    # The render's own process group: a pid, so its type is what is pinned.
    assert isinstance(kwargs.pop("process_group"), int)
    assert kwargs == {
        "capture_output": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 600,
        "check": False,
    }
    assert not tempdir.exists(), "the views' temp dir outlived the call"
    # Both views, side by side, at the path the caller gave.
    with Image.open(out) as im:
        assert im.size == (400, 200)


def test_the_disable_switch_refuses_with_its_whole_message(
    blender, monkeypatch, tmp_path
):
    model, out = _paths(tmp_path)
    monkeypatch.setenv("LDRAW_MCP_DISABLE", "1")

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out))
    assert str(caught.value) == (
        "rendering is disabled (LDRAW_MCP_DISABLE=1); unset it to render"
    )
    assert blender.calls == [], "disabled, so Blender must never have been started"
    assert not out.exists()

    # Positive control: unset, the same call renders.
    monkeypatch.delenv("LDRAW_MCP_DISABLE")
    result = ldraw_render.render_ldraw_report(model, str(out))
    assert result == ldraw_render.RenderResult(str(out), ())
    assert len(blender.calls) == 1


@pytest.mark.parametrize(
    "has_blender, has_library",
    [(False, True), (True, False), (False, False)],
    ids=["no-blender", "no-library", "neither"],
)
def test_a_missing_blender_or_library_refuses_with_the_whole_message(
    blender, monkeypatch, tmp_path, has_blender, has_library
):
    """Either one missing is enough. The older test had neither, which `and`
    in place of `or` refuses too."""
    model, out = _paths(tmp_path)
    monkeypatch.setattr(
        ldraw_render, "find_blender", lambda: blender.path if has_blender else None
    )
    monkeypatch.setattr(
        ldraw_render,
        "ldraw_library_dir",
        lambda: blender.library if has_library else None,
    )

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out))
    assert str(caught.value) == (
        "render unavailable (need blender + ImportLDraw addon + LDraw library "
        "in ~/.ldraw; run `ldraw-mcp-setup`)"
    )
    assert blender.calls == [], "unavailable, so Blender must never have been started"
    assert not out.exists()

    # Positive control: with both found, the same call renders.
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: blender.path)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: blender.library)
    result = ldraw_render.render_ldraw_report(model, str(out))
    assert result == ldraw_render.RenderResult(str(out), ())


def test_a_render_past_its_timeout_is_named_with_the_timeout(blender, tmp_path):
    model, out = _paths(tmp_path)
    blender.times_out = True

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out), timeout=42)
    assert str(caught.value) == "blender render timed out after 42s"
    assert [kwargs["timeout"] for _, kwargs in blender.calls] == [42]
    assert not out.exists()

    # Positive control: a Blender that finishes in time renders.
    blender.times_out = False
    result = ldraw_render.render_ldraw_report(model, str(out), timeout=42)
    assert result == ldraw_render.RenderResult(str(out), ())


def test_a_blender_that_cannot_be_executed_is_named_with_the_os_reason(
    monkeypatch, tmp_path
):
    """Real execution, no spy: the kernel refuses to execute a directory
    (EACCES). The message gives the reason once; the errno and the path that
    str(exc) would repeat are left out, since the path is already named."""
    model, out = _paths(tmp_path)
    directory = tmp_path / "blender-dir"
    directory.mkdir()
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(directory))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out), azimuths=(0.0,))
    assert str(caught.value) == (
        f"cannot execute blender at {str(directory)!r}: Permission denied "
        "(set LDRAW_MCP_BLENDER to the blender binary)"
    )
    assert type(caught.value.__cause__) is PermissionError
    assert not out.exists()

    # Positive control: an executable in the same place is run by the same
    # real subprocess call, and its view comes back as the picture.
    program = _stand_in_blender(monkeypatch, tmp_path, exit_code=0, stdout=_report())
    result = ldraw_render.render_ldraw_report(model, str(out), azimuths=(0.0,))
    assert result == ldraw_render.RenderResult(str(out), ())
    with Image.open(out) as im:
        assert im.size == (200, 200)

    # An OSError that carries no strerror is named by its own text.
    def refuse(cmd, **kwargs):
        raise OSError("exec refused by policy")

    monkeypatch.setattr(ldraw_render.subprocess, "run", refuse)
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out), azimuths=(0.0,))
    assert str(caught.value) == (
        f"cannot execute blender at {program!r}: exec refused by policy "
        "(set LDRAW_MCP_BLENDER to the blender binary)"
    )


@pytest.mark.parametrize(
    "refused, message",
    [
        ([LEAVES], LEAVES),
        ([LEAVES, RESOLVES], LEAVES + " (and 1 more)"),
        ([LEAVES, RESOLVES, HOME], LEAVES + " (and 2 more)"),
    ],
    ids=["one", "two", "three"],
)
def test_a_refusal_inside_blender_names_the_first_and_counts_the_rest(
    blender, tmp_path, refused, message
):
    """What blender_script.py does with a refused reference: report it, exit
    3, and render no view. The parts list's error, not a render failure."""
    model, out = _paths(tmp_path)
    blender.views = []
    blender.returncode = 3
    blender.stdout = "Blender 4.2.0\n" + _report(refused=refused)

    with pytest.raises(bom.LDrawModelError) as caught:
        ldraw_render.render_ldraw_report(model, str(out))
    assert type(caught.value) is bom.LDrawModelError
    assert str(caught.value) == message
    assert not out.exists()

    # Positive control: the same model with nothing refused renders.
    blender.views = [VIEW, VIEW]
    blender.returncode = 0
    blender.stdout = "Blender 4.2.0\n" + _report()
    result = ldraw_render.render_ldraw_report(model, str(out))
    assert result == ldraw_render.RenderResult(str(out), ())


TWO_MISSING = _report(missing=["3001x_nope.dat", "s\\x.dat"])

FAILURES = {
    # 20 lines: 12 on stdout, the report, 7 on stderr. The message keeps the
    # last 15 (stdout 6 on) and then names what the library lacked.
    "exit-3-after-every-view": (
        3,
        [VIEW, VIEW],
        "".join(f"stdout {n}\n" for n in range(1, 13)) + TWO_MISSING,
        "".join(f"stderr {n}\n" for n in range(1, 8)),
        "blender render failed (exit 3, missing 0 view(s)):\n"
        "stdout 6\nstdout 7\nstdout 8\nstdout 9\nstdout 10\nstdout 11\nstdout 12\n"
        + TWO_MISSING
        + "stderr 1\nstderr 2\nstderr 3\nstderr 4\nstderr 5\nstderr 6\nstderr 7\n"
        "not found in the LDraw library: 3001x_nope.dat, s\\x.dat",
    ),
    # Exit 0, but the second view was never written. Nothing was missing from
    # the library, so nothing follows the output.
    "exit-0-with-a-view-missing": (
        0,
        [VIEW, None],
        "stdout 1\n" + _report(),
        "stderr 1\n",
        "blender render failed (exit 0, missing 1 view(s)):\n"
        "stdout 1\n" + _report() + "stderr 1",
    ),
    # Killed by a signal before the import finished: no report, no views.
    "killed-before-it-reported": (
        -11,
        [],
        "stdout 1\nstdout 2\n",
        "",
        "blender render failed (exit -11, missing 2 view(s)):\nstdout 1\nstdout 2",
    ),
}


@pytest.mark.parametrize(
    "returncode, views, stdout, stderr, message",
    list(FAILURES.values()),
    ids=list(FAILURES),
)
def test_a_failed_render_gives_the_exit_the_output_tail_and_what_was_not_found(
    blender, tmp_path, returncode, views, stdout, stderr, message
):
    model, out = _paths(tmp_path)
    blender.returncode = returncode
    blender.views = views
    blender.stdout = stdout
    blender.stderr = stderr

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out))
    assert str(caught.value) == message
    assert not out.exists()

    # Positive control: exit 0 with every view written renders, and the parts
    # the library lacked come back beside the picture instead.
    blender.returncode = 0
    blender.views = [VIEW, VIEW]
    blender.stdout = "stdout 1\n" + TWO_MISSING
    blender.stderr = "stderr 1\n"
    result = ldraw_render.render_ldraw_report(model, str(out))
    assert result == ldraw_render.RenderResult(str(out), ("3001x_nope.dat", "s\\x.dat"))


def test_a_failed_render_reads_both_pipes_of_a_real_process(monkeypatch, tmp_path):
    """Real execution: what a process writes comes back as text, stdout
    first, then stderr, then the names the library lacked."""
    model, out = _paths(tmp_path)
    _stand_in_blender(
        monkeypatch,
        tmp_path,
        exit_code=3,
        stdout="Blender 4.2.0\n" + TWO_MISSING,
        stderr="Error: render device lost\n",
    )

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out), azimuths=(0.0,))
    assert str(caught.value) == (
        "blender render failed (exit 3, missing 0 view(s)):\n"
        "Blender 4.2.0\n" + TWO_MISSING + "Error: render device lost\n"
        "not found in the LDraw library: 3001x_nope.dat, s\\x.dat"
    )
    assert not out.exists()

    # Positive control: the same process exiting 0 is a render.
    _stand_in_blender(
        monkeypatch, tmp_path, exit_code=0, stdout="Blender 4.2.0\n" + TWO_MISSING
    )
    result = ldraw_render.render_ldraw_report(model, str(out), azimuths=(0.0,))
    assert result == ldraw_render.RenderResult(str(out), ("3001x_nope.dat", "s\\x.dat"))


def test_views_without_a_report_refuse_with_the_whole_message(blender, tmp_path):
    """Exit 0 and every view written, but the script never said what it
    dropped, so a missing part would read as a whole picture."""
    model, out = _paths(tmp_path)
    blender.stdout = "Blender 4.2.0\nRENDERED view_0.png\nRENDERED view_1.png\n"

    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out))
    assert str(caught.value) == (
        "blender rendered but the render script did not report which referenced "
        "files it could not find; blender_script.py and render.py are out of step"
    )
    assert not out.exists()

    # Positive control: the same output with the report in it renders.
    blender.stdout = "Blender 4.2.0\n" + _report() + "RENDERED view_0.png\n"
    result = ldraw_render.render_ldraw_report(model, str(out))
    assert result == ldraw_render.RenderResult(str(out), ())


def _frame(path, spread):
    """A 200x200 white frame with one pixel `spread` levels darker in red."""
    im = Image.new("RGB", (200, 200), (255, 255, 255))
    im.putpixel((100, 100), (255 - spread, 255, 255))
    im.save(path)
    return path


def test_a_view_at_the_blank_threshold_is_blank_and_one_above_it_is_not(
    blender, tmp_path
):
    """The threshold is the most a blank frame may spread, so a view at it is
    blank. Synthetic on purpose: test_blank_frame_guard.py holds the real
    frames that decide where the threshold goes; only a made frame lands
    exactly on it."""
    model, out = _paths(tmp_path)
    limit = ldraw_render.BLANK_FRAME_MAX_SPREAD
    at = _frame(tmp_path / "at.png", limit)
    above = _frame(tmp_path / "above.png", limit + 1)
    # Measured by the guard's own predicate: the frames are what they claim.
    assert ldraw_render._frame_spread(at) == limit
    assert ldraw_render._frame_spread(above) == limit + 1

    blender.views = [VIEW, at]
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(model, str(out))
    assert str(caught.value) == (
        "blender exited 0 but 1 of 2 view(s) rendered blank -- no visible "
        "geometry. The model may be empty, hidden, or outside the camera frustum."
    )
    assert not out.exists()

    # Positive control: one level more and the same pair renders.
    blender.views = [VIEW, above]
    result = ldraw_render.render_ldraw_report(model, str(out))
    assert result == ldraw_render.RenderResult(str(out), ())
    with Image.open(out) as im:
        assert im.size == (400, 200)
