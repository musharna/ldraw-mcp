"""Logging and observability audit: what each failure tells its reader.

This package has two audiences for a failure. `ldraw-mcp-setup` prints one
line per step to stdout (`setup_cli._log`) for a person at a terminal. The MCP
server answers the calling model with a refusal's text (`_surfaces_refusals`),
and leaves a bug - any exception that is not a refusal - to the SDK, which
answers `Error executing tool <name>` and logs the traceback server-side.

The tests here read those outputs whole and ask four things of each:
- a failure is reported, with what failed and where, to the reader who can
  act on it;
- the report is true (a line does not claim what did not happen);
- data from outside (a release API, a model file) cannot write lines of its
  own or grow a message without bound;
- no credential from the environment reaches a request or a line.

Every network call goes to a spy that serves from memory; Blender is a spy or
a stand-in executable under `tmp_path`; no Blender install is touched.

Tests marked `xfail(strict=True)` reproduce a bug found by this audit. Each
puts its positive control FIRST, so it fails only at the assertion its reason
names. That assertion is the only plain `assert` in the test and the mark says
`raises=AssertionError`; every control goes through `xfail_controls`, so a
broken one fails the run instead of passing for the bug.
"""

import asyncio
import http.client
import io
import json
import logging
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

import pytest
from mcp.client import Client
from xfail_controls import control, require

from ldraw_mcp import bom, server, setup_cli
from ldraw_mcp import render as ldraw_render

API = setup_cli.IMPORTLDRAW_LATEST_API
PAGE = setup_cli.IMPORTLDRAW_RELEASES_PAGE
ASSET = "https://github.com/TobyLobster/ImportLDraw/releases/download/v1.2.1/importldraw1.2.1.zip"
MANUAL_STEP = (
    f"[addon] manual step: download the addon zip from {PAGE}\n"
    "          and install via Blender > Preferences > Add-ons > Install.\n"
)
QUERYING = f"[addon] querying {API} ...\n"
INSTALLED = (
    "[addon] installed. Enable it in Blender > Preferences > Add-ons if needed.\n"
)

VIEW = Path(__file__).parent / "data" / "good_render.png"
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
SDK_LOGGER = "mcp.server.mcpserver.server"


def _zip(members) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


ADDON_ZIP = _zip(
    [
        ("ImportLDraw-1.2.1/__init__.py", "bl_info = {}\n"),
        ("ImportLDraw-1.2.1/loadldraw/loadldraw.py", "# loader\n"),
    ]
)
LIBRARY_ZIP = _zip(
    [
        ("ldraw/LDConfig.ldr", "0 LDraw.org Configuration File\n"),
        ("ldraw/parts/3001.dat", "0 Brick  2 x  4\n"),
    ]
)


class _Net:
    """Stands in for `urllib.request.urlopen`. Records each call (the request
    object or URL string, and its keyword arguments), serves the release JSON
    for the API URL and `payload` for anything else.

    A request URL is put through the path check http.client applies before it
    sends anything (`_validate_path`), so a URL the real stack would refuse is
    refused here with the real stack's error, without a socket being opened.
    """

    def __init__(self, monkeypatch, release=None, payload=ADDON_ZIP):
        self.calls = []
        self.release = release if release is not None else _release(ASSET)
        self.payload = payload
        monkeypatch.setattr(setup_cli.urllib.request, "urlopen", self)

    def __call__(self, req, *args, **kwargs):
        self.calls.append((req, kwargs))
        request = (
            req
            if isinstance(req, urllib.request.Request)
            else urllib.request.Request(req)
        )
        http.client.HTTPConnection._validate_path(None, request.selector)
        if request.full_url == API:
            return io.BytesIO(json.dumps(self.release).encode())
        return io.BytesIO(self.payload)


def _release(url):
    return {"assets": [{"name": "importldraw1.2.1.zip", "browser_download_url": url}]}


# --------------------------------------------------------------------------
# server: a bug is logged server-side, a refusal reaches the caller
# --------------------------------------------------------------------------


async def _call(name, args):
    async with Client(server.mcp) as client:
        return await client.call_tool(name, args)


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _unexpected(caplog):
    return [
        r for r in caplog.records if r.name == SDK_LOGGER and r.levelno >= logging.ERROR
    ]


def test_a_bug_in_a_tool_is_logged_with_its_traceback_and_a_refusal_is_not(
    monkeypatch, caplog
):
    """The split `_surfaces_refusals` makes, read from both sides.

    A bug (here a TypeError) is masked from the caller - its text is internal
    and may hold anything - so the server log is the ONLY place it can be
    diagnosed: it must be there at ERROR, with the original exception attached
    (the traceback a maintainer needs). A refusal is the opposite: its whole
    text goes to the caller, and it is not logged as a crash - otherwise
    every mistyped colour query would page someone as an unexpected exception.
    """
    caplog.set_level(logging.DEBUG, logger=SDK_LOGGER)

    # Positive control: a query that works answers, and nothing is logged as a failure.
    def answers(query, library):
        return {"query": query, "matches": []}

    monkeypatch.setattr(server.ldraw_bom, "lookup_colour", answers)
    ok = asyncio.run(_call("lookup_color", {"query": "red"}))
    assert not ok.is_error
    assert json.loads(_text(ok)) == {"query": "red", "matches": []}
    assert _unexpected(caplog) == []

    # A refusal: its whole text to the caller, nothing at ERROR in the log.
    def refuses(query, library):
        raise ValueError("empty colour query; give a code or part of a name")

    monkeypatch.setattr(server.ldraw_bom, "lookup_colour", refuses)
    refused = asyncio.run(_call("lookup_color", {"query": " "}))
    assert refused.is_error
    assert _text(refused) == (
        "Error executing tool lookup_color: "
        "empty colour query; give a code or part of a name"
    )
    assert _unexpected(caplog) == []

    # A bug: masked from the caller, logged once with the exception itself.
    bug = TypeError("internal detail: dict has no key 'rgb'")

    def breaks(query, library):
        raise bug

    monkeypatch.setattr(server.ldraw_bom, "lookup_colour", breaks)
    crashed = asyncio.run(_call("lookup_color", {"query": "red"}))
    assert crashed.is_error
    assert _text(crashed) == "Error executing tool lookup_color"
    (record,) = _unexpected(caplog)
    assert record.levelno == logging.ERROR
    assert record.getMessage() == "Tool 'lookup_color' raised an unexpected exception"
    assert record.exc_info is not None
    chain, exc = [], record.exc_info[1]
    while exc is not None:
        chain.append(exc)
        exc = exc.__cause__
    assert bug in chain, "the log lost the exception the tool raised"


def test_a_failed_render_reaches_the_caller_with_its_output_tail_and_the_missing_files(
    monkeypatch, tmp_path
):
    """The render failure is the one message built from another process's
    output: the exit code, the last lines Blender printed, and the files the
    library lacked. Through the protocol, all of it must arrive as the tool's
    text, unmasked - it is the only diagnosis the caller gets."""
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    report = ldraw_render.REPORT_PREFIX + json.dumps(
        {"missing": ["3001x_nope.dat"], "refused": []}
    )
    plan = {"code": 0, "views": 2, "stderr": ""}

    def run(cmd, **kwargs):
        prefix = cmd[cmd.index("--out") + 1]
        for i in range(plan["views"]):
            Path(f"{prefix}_{i}.png").write_bytes(VIEW.read_bytes())
        return subprocess.CompletedProcess(
            cmd, plan["code"], "Blender 4.2.0\n" + report + "\n", plan["stderr"]
        )

    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(tmp_path / "blender"))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")
    monkeypatch.setattr(ldraw_render.subprocess, "run", run)

    # Positive control: a render that works returns the picture, and names the
    # dropped file in a text block after it.
    ok = asyncio.run(_call("render_ldraw_file", {"path": str(model)}))
    assert not ok.is_error
    assert [b.type for b in ok.content] == ["image", "text"]
    assert _text(ok) == server._missing_files_warning(("3001x_nope.dat",))

    plan.update(code=1, views=0, stderr="Error: Cycles device lost\n")
    failed = asyncio.run(_call("render_ldraw_file", {"path": str(model)}))
    assert failed.is_error
    assert _text(failed) == (
        "Error executing tool render_ldraw_file: "
        "blender render failed (exit 1, missing 2 view(s)):\n"
        "Blender 4.2.0\n" + report + "\nError: Cycles device lost\n"
        "not found in the LDraw library: 3001x_nope.dat"
    )


# --------------------------------------------------------------------------
# setup: no credential reaches a request or a line
# --------------------------------------------------------------------------

TOKEN = "ghp_auditSentinel0123456789abcdefABCDEF"


def test_setup_sends_and_prints_no_credential_from_the_environment(
    monkeypatch, tmp_path, capsys
):
    """The setup talks to GitHub and library.ldraw.org unauthenticated. A
    token in the environment (as on any CI runner or developer shell) must
    not be put into the requests setup_cli builds - the download URL comes
    from the API response, so a header would go wherever that points - nor
    be printed.

    Scope: the headers setup_cli.py itself constructs, compared whole, and
    its whole output. Proxy credentials are out of scope: setup_cli never
    reads HTTPS_PROXY, and the `Proxy-authorization` header is added by the
    stdlib's ProxyHandler inside the real opener, which `_Net` replaces, so
    nothing here could observe it."""
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "LDRAW_MCP_TOKEN"):
        monkeypatch.setenv(name, TOKEN)
    net = _Net(monkeypatch)
    addons = tmp_path / "blender" / "4.2" / "scripts" / "addons"
    library = tmp_path / "ldraw"

    # Positive control: both installs complete through the spy.
    assert setup_cli.install_importldraw_addon([addons]) is True
    net.payload = LIBRARY_ZIP
    assert setup_cli.install_ldraw_library(library) is True
    assert (addons / "io_scene_importldraw" / "__init__.py").is_file()
    assert (library / "parts" / "3001.dat").is_file()

    # Compared whole, so a printed token (or anything else added) fails it.
    out = capsys.readouterr().out
    assert out == (
        QUERYING
        + f"[addon] downloading {ASSET} ...\n"
        + f"[addon] installing into {addons / 'io_scene_importldraw'}\n"
        + INSTALLED
        + f"[ldraw] downloading {setup_cli.LDRAW_LIBRARY_URL} ...\n"
        + "[ldraw] unzipping (0 MB) ...\n"
        + f"[ldraw] installed at {library}\n"
    )

    (api, api_kw), (asset, asset_kw), (lib, lib_kw) = net.calls
    assert (api.full_url, api.header_items()) == (
        API,
        [("Accept", "application/vnd.github+json")],
    )
    assert (asset.full_url, asset.header_items()) == (
        ASSET,
        [("User-agent", "ldraw-mcp")],
    )
    assert lib == setup_cli.LDRAW_LIBRARY_URL  # a bare URL: no headers at all
    assert (api_kw, asset_kw, lib_kw) == (
        {"timeout": 60},
        {"timeout": 120},
        {"timeout": 120},
    )


# --------------------------------------------------------------------------
# bugs found by this audit
# --------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli.py:222 logs the release API's asset URL unescaped, so a "
    "newline in it forges a log line",
)
def test_a_url_from_the_release_api_cannot_write_a_line_of_its_own(
    monkeypatch, tmp_path, capsys
):
    """`_find_addon_asset_url` treats the URL as untrusted data from the
    response - it refuses one that is not https, and logs that refusal with
    `!r` so the value cannot break the line. The URL it accepts is then
    logged as `downloading {asset_url}` with no escaping: an https URL
    holding a newline prints a line the setup never wrote. urllib refuses the
    URL right after (http.client rejects control characters), but the forged
    line is already on the terminal above the real failure."""
    addons = tmp_path / "addons"

    # Positive control: a clean URL is logged as one line and installs.
    _Net(monkeypatch)
    with control("a clean URL is logged as one line and installs"):
        require(setup_cli.install_importldraw_addon([addons]) is True, "installed")
        require(
            capsys.readouterr().out
            == (
                QUERYING
                + f"[addon] downloading {ASSET} ...\n"
                + f"[addon] installing into {addons / 'io_scene_importldraw'}\n"
                + INSTALLED
            ),
            "the clean run's log, line for line",
        )

    forged = "[ldraw] installed at /home/you/.ldraw"
    _Net(monkeypatch, release=_release(ASSET + "\n" + forged))
    with control("urllib refuses the URL with the newline"):
        ok = setup_cli.install_importldraw_addon([tmp_path / "other"])
    lines = capsys.readouterr().out.splitlines()
    require(ok is False, "the URL with a newline is not installed")
    require(
        lines[-3].startswith(
            "[addon] download FAILED: URL can't contain control characters."
        ),
        f"urllib's refusal is logged: {lines[-3:]}",
    )
    assert [ln for ln in lines if ln.startswith(forged)] == [], (
        "a line from the release API was printed as the setup's own"
    )


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="setup_cli.py:218 says 'no downloadable zip asset found' after "
    "_find_addon_asset_url found one and refused it as non-https",
)
def test_a_refused_asset_url_is_not_reported_as_no_asset_found(
    monkeypatch, tmp_path, capsys
):
    """`_find_addon_asset_url` returns None for two different things: the
    release has no zip, and the release has one whose URL was refused. The
    caller logs the first reason for both, so a refused URL is followed by a
    line saying no asset exists - the reader is told the release is empty
    when it is not, and is pointed at the wrong problem."""
    addons = tmp_path / "addons"

    # Positive control: a release with no zip at all says exactly that.
    _Net(monkeypatch, release={"assets": []})
    with control("a release with no zip says exactly that"):
        require(setup_cli.install_importldraw_addon([addons]) is False, "refused")
        require(
            capsys.readouterr().out
            == (
                QUERYING
                + "[addon] no downloadable zip asset found in the latest release\n"
                + MANUAL_STEP
            ),
            "the no-asset run's log, line for line",
        )

    _Net(monkeypatch, release=_release("http://github.com/a.zip"))
    with control("the non-https asset is refused"):
        ok = setup_cli.install_importldraw_addon([addons])
    out = capsys.readouterr().out
    require(ok is False, "the non-https asset is not installed")
    require(
        out.startswith(
            QUERYING
            + "[addon] refusing non-https asset URL from the release API: "
            + "'http://github.com/a.zip'\n"
        ),
        f"the refusal is logged first: {out!r}",
    )
    require(out.endswith(MANUAL_STEP), f"the manual step ends the log: {out!r}")
    assert "no downloadable zip asset found" not in out, (
        "a refused asset was also reported as no asset"
    )
    require(not addons.exists(), "nothing was installed")


def test_an_addons_folder_that_cannot_be_made_is_not_blamed_on_the_archive(
    monkeypatch, tmp_path, capsys
):
    """`install_ldraw_library` reports a library folder it cannot create as
    `cannot create the library folder ...` (it was a traceback once). The
    addon installer's `addon_dir.mkdir` sits inside the archive's `except`,
    so the same failure there reads `refusing the downloaded archive`, and
    the manual step that follows says to download the zip again - which
    fails the same way, because the archive was never the problem."""
    good = tmp_path / "good" / "addons"
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a folder of the Blender config should be\n")
    bad = blocker / "addons"
    _Net(monkeypatch)

    # Positive control: the same archive installs into a folder that can be made.
    with control("the same archive installs into a folder that can be made"):
        require(setup_cli.install_importldraw_addon([good]) is True, "installed")
        require(
            (good / "io_scene_importldraw" / "__init__.py").is_file(),
            "the addon is on disk",
        )
    capsys.readouterr()

    with control("a folder that cannot be made is a logged failure"):
        ok = setup_cli.install_importldraw_addon([bad])
    out = capsys.readouterr().out
    require(ok is False, "nothing is installed where no folder can be made")
    require(str(bad) in out, "the folder that could not be made is named")
    assert "refusing the downloaded archive" not in out, (
        "a local folder problem was reported as a bad archive"
    )


# Run by the real subprocess.run in place of Blender: writes each view where
# blender_script.py would, then each pipe exactly as planned, then exits.
STAND_IN = """\
import json, shutil, sys
from pathlib import Path

plan = json.loads(Path(sys.argv[0]).with_suffix(".json").read_text())
args = sys.argv[sys.argv.index("--") + 1 :]
out = args[args.index("--out") + 1]
for i in range(plan["views"]):
    shutil.copyfile(plan["view"], f"{out}_{i}.png")
sys.stdout.write(plan["stdout"])
sys.stdout.flush()
sys.stderr.write(plan["stderr"])
sys.exit(plan["exit"])
"""


def _stand_in(monkeypatch, tmp_path, *, exit_code, views, stdout, stderr):
    program = tmp_path / "bin" / "blender"
    program.parent.mkdir(exist_ok=True)
    program.write_text(f"#!{sys.executable}\n" + STAND_IN)
    program.chmod(0o755)
    plan = {
        "view": str(VIEW),
        "views": views,
        "stdout": stdout,
        "stderr": stderr,
        "exit": exit_code,
    }
    program.with_suffix(".json").write_text(json.dumps(plan))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: str(program))
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path / "ldraw")


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="render.py:383 joins stdout and stderr with no separator, so a last "
    "stdout line without a newline fuses with stderr's first line",
)
def test_the_failure_tail_keeps_a_line_from_each_pipe_apart(monkeypatch, tmp_path):
    """Real execution: a process killed mid-line (a crash during a render
    status line) leaves stdout without a trailing newline, and its stderr
    then starts with the crash itself. `(proc.stdout + proc.stderr)` makes
    one line of the two, so the first line of the crash - the line the
    caller most needs - is glued to the end of a progress message."""
    model = tmp_path / "brick.ldr"
    model.write_text(BRICK)
    out = tmp_path / "out.png"
    report = ldraw_render.REPORT_PREFIX + json.dumps({"missing": [], "refused": []})

    # Positive control: stdout that ends its last line keeps both pipes apart.
    _stand_in(
        monkeypatch,
        tmp_path,
        exit_code=3,
        views=0,
        stdout=f"{report}\nFra:1 | Sample 3/24\n",
        stderr="Segmentation fault\n",
    )
    with (
        control("stdout that ends its last line keeps both pipes apart"),
        pytest.raises(ldraw_render.LDrawRenderError) as caught,
    ):
        ldraw_render.render_ldraw_report(str(model), str(out), azimuths=(0.0,))
    require(
        str(caught.value)
        == (
            "blender render failed (exit 3, missing 1 view(s)):\n"
            f"{report}\nFra:1 | Sample 3/24\nSegmentation fault"
        ),
        f"the failure tail keeps both pipes apart: {str(caught.value)!r}",
    )

    # The same crash, cut off before the status line's newline was written.
    _stand_in(
        monkeypatch,
        tmp_path,
        exit_code=3,
        views=0,
        stdout=f"{report}\nFra:1 | Sample 3/24",
        stderr="Segmentation fault\n",
    )
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.render_ldraw_report(str(model), str(out), azimuths=(0.0,))
    assert str(caught.value).splitlines()[-1] == "Segmentation fault", (
        "stderr's first line was fused onto stdout's last"
    )


LONG = 100_000  # well inside MAX_MODEL_BYTES: one long token on one line
# How much of a refused name a message may echo. render.py already holds the
# line it quotes from Blender to 300 characters ("the line is model data; a
# megabyte of it is no help") and server._existing_path a path to 200; 1000
# leaves room for those and the sentence around them.
ECHO_LIMIT = 1000

ECHOES = {
    # bom.py:92-94, check_reference: the whole normalised name.
    "reference": (
        "1 16 0 0 0 1 0 0 0 1 0 0 0 1 ../{}.dat\n",
        "reference '../{}.dat' leaves the model's directory; refusing to follow it",
    ),
    # bom.py:202-204, _split_sections: the whole colour token.
    "colour": (
        "1 {} 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n",
        "inline.ldr:1: colour '{}' is neither a code nor 0x2RRGGBB",
    ),
    # bom.py:183-185, _split_sections: the whole sub-model name.
    "sub-model": (
        "0 FILE {0}.ldr\n0 FILE {0}.ldr\n",
        "inline.ldr:2: sub-model '{}.ldr' is defined twice",
    ),
}


@pytest.mark.parametrize("model, message", list(ECHOES.values()), ids=list(ECHOES))
def test_a_refusal_quotes_a_bounded_part_of_the_model(model, message):
    """These refusals go verbatim to the calling model as the tool's text.
    Each quotes model data without a bound: a 100 000-character name gives
    a 100 000-character error. render.py and server.py both cut what they
    quote from outside for exactly this reason; these three do not."""
    # Positive control: a short token is refused, and named whole.
    with (
        control("a short token is refused"),
        pytest.raises(bom.LDrawModelError) as caught,
    ):
        bom.bill_of_materials(text=model.format("x"))
    require(
        str(caught.value) == message.format("x"),
        f"a short token is named whole: {str(caught.value)!r}",
    )

    with (
        control("a long token is refused"),
        pytest.raises(bom.LDrawModelError) as caught,
    ):
        bom.bill_of_materials(text=model.format("x" * LONG))
    text = str(caught.value)
    require(
        text.startswith(message.split("{}")[0] + "x"), "the refusal keeps its shape"
    )
    assert len(text) <= ECHO_LIMIT, f"the refusal is {len(text)} characters"


def test_a_cycle_names_each_sub_model_by_a_bounded_part_of_its_name():
    """A cycle names the sub-models it goes through, and a sub-model's name is
    model data: each is cut to its first 200 characters."""

    def cycle(name: str) -> str:
        m = "0 0 0 1 0 0 0 1 0 0 0 1"
        text = f"0 FILE main.ldr\n1 4 {m} {name}\n0 FILE {name}\n1 16 {m} {name}\n"
        with pytest.raises(bom.LDrawReferenceCycleError) as caught:
            bom.bill_of_materials(text=text)
        return str(caught.value)

    # Positive control: a short name is named whole.
    assert cycle("s.ldr") == "sub-model reference cycle: s.ldr -> s.ldr"
    long = "s" * LONG + ".ldr"
    cut = long[:200] + "..."
    assert cycle(long) == f"sub-model reference cycle: {cut} -> {cut}"
