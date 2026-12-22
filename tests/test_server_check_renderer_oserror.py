"""server.check_renderer reports an OSError from a lookup on that lookup's line.

Correctness review 2026-12-15. check_renderer caught only LDrawRenderError
from its two lookups, but on Python 3.11-3.13 ``Path.exists``/``Path.is_dir``
raise OSError for an override the filesystem rejects (a name past NAME_MAX, a
folder it may not look in). The report then failed whole, naming one piece
and hiding the other: the case the fail-loud audit (2026-12-14) fixed for the
lookups' own refusal. Seen to fail on the code before the fix.
"""

import asyncio
import errno

from addon_report import ADDON_LINE
from mcp.client import Client

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result) -> str:
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _lookup_refusal(lookup) -> str:
    """What `lookup` raises in this environment, as check_renderer reports it."""
    try:
        lookup()
    except (ldraw_render.LDrawRenderError, OSError) as exc:
        return f"REFUSED: {exc}"
    raise AssertionError("the lookup was expected to refuse")


def test_an_override_the_filesystem_rejects_is_reported_on_its_line(
    monkeypatch, tmp_path
):
    """Real lookups, from the environment. A name of 300 bytes is past every
    Linux filesystem's NAME_MAX: Python 3.11-3.13 raise ENAMETOOLONG from the
    lookup's exists()/is_dir(), 3.14 answers False and the lookup refuses it
    as naming nothing. Either way the report names it on its own line."""
    home = tmp_path / "home"
    (home / ".ldraw" / "parts").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.delenv("LDRAW_LIBRARY_PATH", raising=False)
    too_long = str(tmp_path / ("b" * 300))
    blender = tmp_path / "opt" / "blender"
    blender.parent.mkdir()
    blender.write_text("")
    # Executable: is_available() asks that of the Blender it finds.
    blender.chmod(0o755)
    library = tmp_path / "lib"
    (library / "parts").mkdir(parents=True)

    # The blender override is rejected: the library is still looked up.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", too_long)
    blender_refused = _lookup_refusal(ldraw_render.find_blender)
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    assert _text(result) == (
        f"blender: {blender_refused}\nldraw library: {home / '.ldraw'}\n{ADDON_LINE}\navailable: False"
    )

    # The library override is rejected: blender is still looked up.
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", too_long)
    library_refused = _lookup_refusal(ldraw_render.ldraw_library_dir)
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    assert _text(result) == (
        f"blender: {blender}\nldraw library: {library_refused}\n{ADDON_LINE}\navailable: False"
    )

    # Positive control, same test: both overrides valid, the stack is available.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    assert _text(_call("check_renderer", {})) == (
        f"blender: {blender}\nldraw library: {library}\n{ADDON_LINE}\navailable: True"
    )


def test_an_oserror_from_either_lookup_is_that_lookups_answer_on_every_python(
    monkeypatch, tmp_path
):
    """The same rule with a chosen OSError, so it holds where the real
    filesystem would not raise (Python 3.14, or a root user who may look
    anywhere). is_available() repeats both lookups, so it is not asked once
    a lookup has refused."""
    denied = OSError(errno.EACCES, "Permission denied", "/srv/locked/parts")

    def refuse():
        raise denied

    def is_available():
        raise AssertionError("is_available must not run after a refusal")

    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", refuse)
    monkeypatch.setattr(ldraw_render, "is_available", is_available)
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    assert _text(result) == (
        "blender: /opt/blender\n"
        "ldraw library: REFUSED: [Errno 13] Permission denied: '/srv/locked/parts'\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )

    monkeypatch.setattr(ldraw_render, "find_blender", refuse)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: tmp_path)
    assert _text(_call("check_renderer", {})) == (
        "blender: REFUSED: [Errno 13] Permission denied: '/srv/locked/parts'\n"
        f"ldraw library: {tmp_path}\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )

    # A bug in a lookup is still a bug: it is not dressed up as a refusal.
    def broken():
        raise KeyError("HOME")

    monkeypatch.setattr(ldraw_render, "find_blender", broken)
    result = _call("check_renderer", {})
    assert result.is_error
    assert _text(result) == "Error executing tool check_renderer"

    # Positive control: both found, availability is asked and reported.
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    monkeypatch.setattr(ldraw_render, "is_available", lambda: True)
    assert _text(_call("check_renderer", {})) == (
        f"blender: /opt/blender\nldraw library: {tmp_path}\n{ADDON_LINE}\navailable: True"
    )
