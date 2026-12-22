"""render_ldraw_report: the timeout it accepts, and the event that stops it.

Fix wave 2026-12-19. The audits pin str, 0, -1, nan and inf timeouts, and a
render the MCP client cancels; these pin what they leave open: a finite
timeout too long for subprocess to wait (1e10 s started Blender, then escaped
as OverflowError), a bool, and the `render.STOP` event the server sets, used
without MCP, including an event that is already set when the render begins.

Every Blender here is a real executable run by the real subprocess.run.
"""

import contextvars
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from ldraw_mcp import render

DATA = Path(__file__).resolve().parent / "data"
VIEW = DATA / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
REPORT = render.REPORT_PREFIX + json.dumps({"missing": [], "refused": []})
# The stand-in exits by itself after this long, so a failing test leaks
# nothing for longer.
LIFETIME = 60
GRACE = 5.0

# Records its pid, waits for the release file, then renders one view per
# azimuth and prints the report, as blender_script.py does.
STAND_IN = """\
import json, os, shutil, sys, time
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
Path(plan["started"]).write_text(str(os.getpid()))
deadline = time.monotonic() + plan["lifetime"]
while not Path(plan["release"]).exists():
    if time.monotonic() > deadline:
        sys.exit(3)
    time.sleep(0.02)
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
(azimuths,) = [a for a in args if a.startswith("--azimuths=")]
for i in range(len(azimuths.split(","))):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
print(plan["report"], flush=True)
"""


@pytest.fixture
def blender(tmp_path, monkeypatch):
    folder = tmp_path / "bin"
    folder.mkdir()
    program = folder / "blender"
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    started, release = folder / "started.pid", folder / "release"
    program.with_suffix(".json").write_text(
        json.dumps(
            {
                "started": str(started),
                "release": str(release),
                "lifetime": LIFETIME,
                "view": str(VIEW),
                "report": REPORT,
            }
        )
    )
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(program))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(DATA / "ldraw"))
    model = tmp_path / "model.ldr"
    model.write_text(BRICK)
    yield {
        "model": str(model),
        "out": tmp_path / "out.png",
        "started": started,
        "release": release,
    }
    release.touch()


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state not in ("Z", "X")


def _dead_within_grace(pid: int) -> bool:
    deadline = time.monotonic() + GRACE
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


def _render(blender, **kwargs):
    return render.render_ldraw_report(
        blender["model"], str(blender["out"]), azimuths=[0], **kwargs
    )


def test_a_timeout_too_long_to_wait_for_is_refused_before_blender(blender):
    # Positive control: the longest timeout, and a float, reach Blender.
    blender["release"].touch()
    for timeout in (render.MAX_TIMEOUT, 30.5):
        assert _render(blender, timeout=timeout).png == str(blender["out"])
        assert blender["started"].exists()
        blender["started"].unlink()

    for timeout, message in (
        (1e10, f"timeout 10000000000.0 is outside 0 < timeout <= {render.MAX_TIMEOUT} seconds"),
        (render.MAX_TIMEOUT + 1, f"timeout {render.MAX_TIMEOUT + 1} is outside 0 < timeout <= {render.MAX_TIMEOUT} seconds"),
        (True, "timeout True is not a number of seconds"),
    ):  # fmt: skip
        with pytest.raises(ValueError) as caught:
            _render(blender, timeout=timeout)
        assert str(caught.value) == message
        assert not blender["started"].exists(), f"{timeout!r} started Blender"


def _stopped_render(blender, stop):
    """Run a render with render.STOP set to `stop` in a thread of its own, as
    the server's worker thread runs it; return (thread, outcome list)."""
    outcome = []

    def run():
        render.STOP.set(stop)
        try:
            outcome.append(("returned", _render(blender)))
        except render.LDrawRenderError as exc:
            outcome.append(("raised", str(exc)))

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, outcome


def test_setting_the_stop_event_stops_blender_and_the_render_says_so(blender):
    # Positive control: an event nobody sets lets the render finish.
    blender["release"].touch()
    thread, outcome = _stopped_render(blender, threading.Event())
    thread.join(LIFETIME)
    assert outcome == [("returned", render.RenderResult(str(blender["out"]), ()))]
    blender["out"].unlink()
    blender["release"].unlink()
    blender["started"].unlink()

    stop = threading.Event()
    thread, outcome = _stopped_render(blender, stop)
    while not (blender["started"].exists() and blender["started"].read_text()):
        assert thread.is_alive(), f"the render ended before Blender ran: {outcome}"
        time.sleep(0.02)
    pid = int(blender["started"].read_text())
    stop.set()
    thread.join(GRACE)
    # Judged before the release: released, a Blender nobody stopped would
    # finish by itself.
    killed = _dead_within_grace(pid)
    assert outcome == [("raised", "blender render stopped before it finished")]
    assert killed is True
    assert not blender["out"].exists()


def test_a_render_whose_stop_event_is_already_set_never_starts_blender(blender):
    blender["release"].touch()
    stop = threading.Event()
    stop.set()
    context = contextvars.copy_context()
    context.run(render.STOP.set, stop)
    with pytest.raises(render.LDrawRenderError) as caught:
        context.run(_render, blender)
    assert str(caught.value) == "blender render stopped before it started"
    assert not blender["started"].exists()
    # Positive control: the same call outside that context renders.
    assert render.STOP.get() is None
    assert _render(blender).png == str(blender["out"])
    assert blender["started"].exists()
