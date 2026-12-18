"""Security audit: subprocess construction, path handling, untrusted text in
logs, file permissions, URL handling, and parsing of untrusted data.

Every network call goes to an in-process fake: either a fake `urlopen`, or a
real urllib opener whose http/https handlers answer from memory, so urllib's
own redirect logic runs but no socket is opened. Blender is never started:
where a test needs a real process at the Blender boundary it runs a stand-in
executable that loads the real blender_script.py (against a fake `bpy`) and
calls its real `parse_args` on the argv the real `subprocess.run` delivered.
Nothing is installed anywhere but `tmp_path`.

Each `xfail(strict=True)` test reproduces a bug that is still in the source;
its `raises=` names the exception the bug produces, and its positive controls
report through `pytest.fail` (not an AssertionError), so a broken control
fails the test instead of being counted as the expected failure.
"""

import email.message
import io
import json
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
import urllib.response
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server, setup_cli

VIEW = Path(__file__).parent / "data" / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
GOOD_REPORT = ldraw_render.REPORT_PREFIX + '{"missing": [], "refused": []}\n'

API = setup_cli.IMPORTLDRAW_LATEST_API
ASSET = (
    "https://github.com/TobyLobster/ImportLDraw/releases/download/v1/importldraw.zip"
)
ADDON_MEMBERS = {
    "importldraw-1/__init__.py": "# addon\n",
    "importldraw-1/loadldraw/loadldraw.py": "# loader\n",
}
LIBRARY_MEMBERS = {"ldraw/parts/3001.dat": "0 Brick  2 x  4\n"}
# 100k nested arrays: past json's nesting limit on 3.11-3.13, which counts
# frames against the recursion limit, so json.loads raises RecursionError. On
# 3.14 the limit is the C stack instead: under the usual 8 MB stack it raises
# ("Stack overflow (used N kB) ..."), and under `ulimit -s unlimited` it parses
# into lists. CI's 3.14 runner parsed it. So whether the input reaches json's
# limit, and what json then says, is asked of this interpreter in this
# process, not assumed. The probe asserts nothing: it runs at import, where a
# failed assumption would stop the whole file from being collected.
NESTED = "[" * 100_000 + "]" * 100_000


def _nested_error() -> str | None:
    """json's RecursionError message for NESTED here, or None if it parses."""
    try:
        json.loads(NESTED)
    except RecursionError as exc:
        return str(exc)
    return None


NESTED_ERROR = _nested_error()
NESTED_RAISES = NESTED_ERROR is not None


def _digits_as_n(text: str) -> str:
    """3.14's message carries the stack in use ("used 8144 kB"), which can
    differ by a few kB between two calls; every other character must match."""
    return re.sub(r"[0-9]+", "N", text)


INSTALLED = "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed."


def _control(ok, message):
    """A positive control: fails the test outright, never as the xfail."""
    if not ok:
        pytest.fail(f"positive control failed: {message}")


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, text in members.items():
            zf.writestr(name, text)
    return buf.getvalue()


# --------------------------------------------------------------- Blender stand-in

# Run by the real `subprocess.run` in Blender's place. It loads the real
# blender_script.py from the `-P` argument (with an empty fake `bpy`), parses
# the real argv with the script's own `parse_args` - argparse exits 2 there on
# a command line the script cannot read, as it would inside Blender - then
# reads the model the way the importer would, records what it parsed, writes
# one view per azimuth and prints the report.
STAND_IN = """\
import importlib.util, json, shutil, sys, types
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
sys.modules["bpy"] = types.ModuleType("bpy")
spec = importlib.util.spec_from_file_location(
    "blender_script", sys.argv[sys.argv.index("-P") + 1]
)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)
args = script.parse_args()
model_text = Path(args.ldr).read_text()
Path(plan["record"]).write_text(json.dumps({"ldr": args.ldr, "text": model_text}))
for i in range(len(args.azimuths)):
    shutil.copyfile(plan["view"], f"{args.out}_{i}.png")
print(script.REPORT_PREFIX + json.dumps({"missing": [], "refused": []}))
"""


@pytest.fixture
def stand_in(monkeypatch, tmp_path):
    """A real executable in Blender's place; returns the file it records to."""
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir()
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    record = tmp_path / "record.json"
    program.with_suffix(".json").write_text(
        json.dumps({"view": str(VIEW), "record": str(record)})
    )
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(program))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)
    return record


def _render(model, out):
    return ldraw_render.render_ldraw_report(
        str(model), str(out), azimuths=[-60.0], samples=1, resolution=32
    )


@pytest.mark.xfail(
    strict=True,
    raises=ldraw_render.LDrawRenderError,
    reason=(
        "render.py passes the model as `--ldr <path>`; a relative path starting "
        "with '-' is read by blender_script's argparse as an option, so Blender "
        "exits 2 and the render fails"
    ),
)
def test_a_model_path_starting_with_a_dash_reaches_blender_script_intact(
    stand_in, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    for name in ("brick.ldr", "-brick.ldr"):
        (tmp_path / name).write_text(BRICK)
    dashed_dir = tmp_path / "-dir"
    dashed_dir.mkdir()
    (dashed_dir / "--out=x.ldr").write_text(BRICK)

    # Positive controls: a plain relative path, and an absolute one whose
    # components start with dashes and hold an `=`, are read back exactly.
    for model in ("brick.ldr", str(dashed_dir / "--out=x.ldr")):
        try:
            result = _render(model, tmp_path / "out.png")
        except Exception as exc:  # noqa: BLE001 - reported as a control failure
            pytest.fail(f"positive control {model!r} raised {exc!r}")
        _control(result.missing_files == (), f"{model!r}: {result}")
        recorded = json.loads(stand_in.read_text())
        _control(recorded == {"ldr": model, "text": BRICK}, f"{recorded}")
        stand_in.unlink()

    # The bug: `--ldr -brick.ldr` is "expected one argument", exit 2.
    result = _render("-brick.ldr", tmp_path / "out.png")
    assert result == ldraw_render.RenderResult(str(tmp_path / "out.png"), ())
    assert json.loads(stand_in.read_text()) == {"ldr": "-brick.ldr", "text": BRICK}


def test_shell_metacharacters_in_a_model_path_reach_blender_verbatim(
    stand_in, tmp_path, monkeypatch
):
    """The command is an argv list run without a shell: a path holding `$()`,
    backticks, `;` and quotes is one argument, and nothing in it executes."""
    monkeypatch.chdir(tmp_path)
    name = "m $(touch PWNED1) `touch PWNED2`; touch PWNED3 'q\" & x.ldr"
    model = tmp_path / name
    model.write_text(BRICK)
    plain = tmp_path / "plain.ldr"
    plain.write_text(BRICK)

    # Positive control: an ordinary model renders through the same process.
    out = tmp_path / "plain.png"
    assert _render(plain, out) == ldraw_render.RenderResult(str(out), ())
    assert json.loads(stand_in.read_text()) == {"ldr": str(plain), "text": BRICK}

    out = tmp_path / "out.png"
    assert _render(model, out) == ldraw_render.RenderResult(str(out), ())
    assert json.loads(stand_in.read_text()) == {"ldr": str(model), "text": BRICK}
    assert sorted(p.name for p in tmp_path.glob("PWNED*")) == []


# --------------------------------------------------------- Blender spy (no process)


class SpyBlender:
    """Stands in for `subprocess.run`: records the command, the mode of the
    folders it names and the model text it was handed, writes the views and
    prints `stdout`."""

    def __init__(self, stdout=GOOD_REPORT):
        self.stdout = stdout
        self.seen = []

    def run(self, cmd, **kwargs):
        ldr = Path(cmd[cmd.index("--ldr") + 1])
        prefix = cmd[cmd.index("--out") + 1]
        self.seen.append(
            {
                "shell": kwargs.get("shell", False),
                "model_dir_mode": stat.S_IMODE(ldr.parent.stat().st_mode),
                "out_dir_mode": stat.S_IMODE(Path(prefix).parent.stat().st_mode),
                "model_dir": ldr.parent,
                "text": ldr.read_text(),
            }
        )
        n = len(next(a for a in cmd if a.startswith("--azimuths=")).split(","))
        for i in range(n):
            Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
        return subprocess.CompletedProcess(cmd, 0, self.stdout, "")


@pytest.fixture
def spy(monkeypatch, tmp_path):
    fake = SpyBlender()
    library = tmp_path / "ldraw"
    (library / "parts").mkdir(parents=True)
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)
    monkeypatch.setattr(ldraw_render.subprocess, "run", fake.run)
    return fake


def test_inline_model_text_is_written_only_to_a_private_folder_that_is_removed(
    spy,
):
    """render_ldraw_text writes the caller's model to disk for Blender: the
    folder it is in, and the folder the views go to, are 0700, and both are
    gone when the tool returns."""
    text = "0 private model\n" + BRICK
    content = server.render_ldraw_text(text, azimuths="-60", resolution=32, samples=1)

    # Positive control: the tool rendered and returned the picture.
    assert [type(c) for c in content] == [server.Image]
    with Image.open(io.BytesIO(content[0].data)) as got, Image.open(VIEW) as view:
        assert (got.format, got.size) == ("PNG", view.size)
    ((seen,),) = [spy.seen]
    assert seen["text"] == text
    assert seen["shell"] is False
    assert (seen["model_dir_mode"], seen["out_dir_mode"]) == (0o700, 0o700)
    assert not seen["model_dir"].exists()


@pytest.mark.xfail(
    NESTED_RAISES,
    strict=True,
    raises=RecursionError,
    reason=(
        "render._read_report json.loads Blender's report line unguarded: a "
        "deeply nested line raises RecursionError, not LDrawRenderError, and "
        "the server masks it as a crash"
    ),
)
def test_a_deeply_nested_report_line_is_refused_as_a_render_error(spy, tmp_path):
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"

    # Positive controls: a well-formed report renders, and a line that is not
    # JSON is refused with the message that names the two files out of step.
    try:
        result = ldraw_render.render_ldraw_report(str(model), str(out), azimuths=[0])
        _control(result == ldraw_render.RenderResult(str(out), ()), f"{result}")
        spy.stdout = ldraw_render.REPORT_PREFIX + "{\n"
        with pytest.raises(ldraw_render.LDrawRenderError) as refused:
            ldraw_render.render_ldraw_report(str(model), str(out), azimuths=[0])
    except Exception as exc:  # noqa: BLE001 - reported as a control failure
        pytest.fail(f"positive control raised {exc!r}")
    _control(
        str(refused.value)
        == "blender's report is not JSON (Expecting property name enclosed in "
        "double quotes: line 1 column 2 (char 1)): 'LDRAW_MCP_REPORT {'; "
        "blender_script.py and render.py are out of step",
        str(refused.value),
    )

    # The bug, where json.loads cannot parse NESTED: RecursionError escapes.
    # Where it can (NESTED_RAISES is False), the lists it parses to are
    # refused as not a report, and this test passes.
    spy.stdout = ldraw_render.REPORT_PREFIX + NESTED + "\n"
    with pytest.raises(ldraw_render.LDrawRenderError) as refused:
        ldraw_render.render_ldraw_report(str(model), str(out), azimuths=[0])
    assert str(refused.value).startswith(
        "blender's report is not JSON ("
        if NESTED_RAISES
        else 'blender\'s report is not {"missing": [names], "refused": [messages]}: '
    )
    assert str(refused.value).endswith(
        "; blender_script.py and render.py are out of step"
    )


# ------------------------------------------------------------------- setup_cli


def _fake_urlopen(monkeypatch, release):
    """API answers `release`; every asset download fails before any byte."""
    calls = []

    def fake(req, *args, **kwargs):
        url = req if isinstance(req, str) else req.full_url
        calls.append(url)
        if url == API:
            return io.BytesIO(json.dumps(release).encode())
        raise urllib.error.URLError("unreachable in tests")

    monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake)
    return calls


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "setup_cli logs the https asset URL from the release API raw "
        "('[addon] downloading {url}'), so a newline forges log lines and "
        "ANSI escapes reach the terminal"
    ),
)
def test_an_asset_url_from_the_api_cannot_write_raw_lines_to_the_terminal(
    monkeypatch, capsys, tmp_path
):
    addons = [tmp_path / "addons"]

    # Positive control: an ordinary URL is printed readably on its own line.
    _fake_urlopen(
        monkeypatch, {"assets": [{"name": "a.zip", "browser_download_url": ASSET}]}
    )
    ok = setup_cli.install_importldraw_addon(addons)
    lines = capsys.readouterr().out.splitlines()
    _control(ok is False, f"returned {ok!r}")
    _control(f"[addon] downloading {ASSET} ..." in lines, f"{lines}")

    forged = ASSET + "\n" + INSTALLED + "\n\x1b[2K\x1b]0;owned\x07"
    calls = _fake_urlopen(
        monkeypatch, {"assets": [{"name": "a.zip", "browser_download_url": forged}]}
    )
    ok = setup_cli.install_importldraw_addon(addons)
    out = capsys.readouterr().out
    _control(ok is False, f"returned {ok!r}")
    _control(not (tmp_path / "addons").exists(), "something was installed")
    _control(calls[0] == API, f"{calls}")
    # The bug: the forged "installed" line and the escapes are printed as-is.
    assert INSTALLED not in out.splitlines()
    assert "\x1b" not in out
    assert "\x07" not in out


def test_a_deeply_nested_release_body_is_a_logged_failure_not_a_crash(
    monkeypatch, capsys, tmp_path
):
    """The release API's JSON is untrusted: one nested 100k deep ends the
    addon step with the manual instructions, not a traceback, whether json
    refuses it (RecursionError) or parses it into lists (a release that is
    not an object, which has no asset). See NESTED for which one runs here;
    the shallow body parses into lists on every interpreter and stack size,
    so the lists outcome is checked on every host, not only where NESTED
    parses (CI's 3.14 runner, under `ulimit -s unlimited`)."""
    addons = [tmp_path / "addons"]
    manual = (
        "[addon] manual step: download the addon zip from "
        f"{setup_cli.IMPORTLDRAW_RELEASES_PAGE}\n"
        "          and install via Blender > Preferences > Add-ons > Install.\n"
    )

    def serve(body):
        def fake(req, *args, **kwargs):
            url = req if isinstance(req, str) else req.full_url
            return io.BytesIO(body if url == API else _zip(ADDON_MEMBERS))

        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", fake)

    # Positive control: a well-formed release installs.
    serve(
        json.dumps(
            {"assets": [{"name": "a.zip", "browser_download_url": ASSET}]}
        ).encode()
    )
    assert setup_cli.install_importldraw_addon(addons) is True
    assert (
        addons[0] / "io_scene_importldraw" / "__init__.py"
    ).read_text() == "# addon\n"
    capsys.readouterr()

    no_asset = "[addon] no downloadable zip asset found in the latest release\n"

    def refusal(body):
        serve(body.encode())
        assert setup_cli.install_importldraw_addon(addons, force=True) is False
        first, reason, *rest = capsys.readouterr().out.splitlines(keepends=True)
        assert first == f"[addon] querying {API} ...\n"
        assert "".join(rest) == manual
        return reason

    # Lists json parses on every host: not a release, so no asset.
    assert refusal("[" * 50 + "]" * 50) == no_asset

    reason = refusal(NESTED)
    if NESTED_RAISES:
        # json's own message, whatever this interpreter words it as.
        prefix = "[addon] could not query GitHub release: "
        assert _digits_as_n(reason) == _digits_as_n(f"{prefix}{NESTED_ERROR}\n")
    else:
        assert reason == no_asset


class _Net:
    """A real urllib opener whose http/https handlers answer from `routes`
    ({url: (status, headers, body)}) and record every URL requested. urllib's
    own redirect handling runs; no socket is opened."""

    def __init__(self, routes):
        self.routes = routes
        self.seen = []

    def _answer(self, req):
        self.seen.append(req.full_url)
        if req.full_url not in self.routes:
            raise urllib.error.URLError(f"no route for {req.full_url}")
        status, headers, body = self.routes[req.full_url]
        msg = email.message.Message()
        for key, value in headers.items():
            msg[key] = value
        resp = urllib.response.addinfourl(io.BytesIO(body), msg, req.full_url, status)
        resp.msg = "Found" if status == 302 else "OK"
        return resp

    def opener(self):
        net = self

        class Https(urllib.request.HTTPSHandler):
            def https_open(self, req):
                return net._answer(req)

        class Http(urllib.request.HTTPHandler):
            def http_open(self, req):
                return net._answer(req)

        return urllib.request.build_opener(urllib.request.ProxyHandler({}), Https, Http)


def _install(monkeypatch, which, routes, dest):
    net = _Net(routes)
    monkeypatch.setattr(urllib.request, "_opener", net.opener())
    if which == "addon":
        ok = setup_cli.install_importldraw_addon([dest])
        installed = (dest / "io_scene_importldraw" / "__init__.py").is_file()
    else:
        ok = setup_cli.install_ldraw_library(dest)
        installed = (dest / "parts" / "3001.dat").is_file()
    return ok, installed, net.seen


def _routes(which, redirect):
    url = ASSET if which == "addon" else setup_cli.LDRAW_LIBRARY_URL
    body = _zip(ADDON_MEMBERS if which == "addon" else LIBRARY_MEMBERS)
    plain = "http://" + url[len("https://") :]
    routes = {
        API: (
            200,
            {},
            json.dumps(
                {"assets": [{"name": "a.zip", "browser_download_url": ASSET}]}
            ).encode(),
        ),
        url: (302, {"Location": plain}, b"") if redirect else (200, {}, body),
        plain: (200, {}, body),
    }
    return routes, plain


@pytest.mark.parametrize("which", ["addon", "library"])
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "setup_cli downloads with urllib's default redirect handler, which "
        "follows an https URL's redirect to plain http://, so the https-only "
        "rule holds for the first hop alone"
    ),
)
def test_a_download_redirected_from_https_to_http_is_not_installed(
    monkeypatch, capsys, tmp_path, which
):
    # Positive control: served over https without a redirect, it installs and
    # nothing is fetched over http.
    routes, plain = _routes(which, redirect=False)
    ok, installed, seen = _install(monkeypatch, which, routes, tmp_path / "control")
    _control(ok is True and installed, f"ok={ok} installed={installed} {seen}")
    _control(all(u.startswith("https://") for u in seen), f"{seen}")

    routes, plain = _routes(which, redirect=True)
    ok, installed, seen = _install(monkeypatch, which, routes, tmp_path / "case")
    url = ASSET if which == "addon" else setup_cli.LDRAW_LIBRARY_URL
    _control(url in seen, f"the https URL was never requested: {seen}")
    # The bug: the http:// hop is fetched and its archive installed.
    assert plain not in seen
    assert (ok, installed) == (False, False)
