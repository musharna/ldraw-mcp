"""An override the filesystem refuses to look up is refused naming its variable.

Main CI fix, 2026-12-17. On Python 3.11-3.13 `Path.exists`/`Path.is_dir`
raise every OSError other than ENOENT, ENOTDIR, EBADF and ELOOP, so an
`LDRAW_MCP_BLENDER` or `LDRAW_LIBRARY_PATH` that cannot be looked up (a name
past NAME_MAX, a folder without search permission) leaked from the lookups as
a bare `[Errno 13] Permission denied: '...'`, naming neither the variable nor
what to do. #122 made check_renderer catch that OSError on its line, the error
audit (#129) asked for the line to name the variable; this is the lookup fix
both needed. Seen to fail on the code before the fix, on every Python.

A real EACCES needs a non-root user, so here os.stat raises a chosen EACCES
for the override's path alone; every other path, including the positive
controls', goes to the real filesystem.
`tests/test_audit_errors.py` drives a real ENAMETOOLONG on 3.11-3.13.
"""

import asyncio
import errno
import os
from pathlib import Path

import pytest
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


def _refused_lookup(variable: str, value: str) -> str:
    return (
        f"{variable} is set to {value!r}, which cannot be looked up "
        "(Permission denied); point it at a path this user can read, or unset it"
    )


@pytest.fixture
def locked(monkeypatch, tmp_path):
    """A path whose stat() raises EACCES, as a folder without search
    permission does for a non-root user.

    Injected at os.stat, which every lookup reaches on every Python: through
    Path.exists/is_dir on 3.11-3.13, through os.path.exists on 3.14 (which
    then answers False), and directly since #119. Patching Path.exists/is_dir
    instead would test pathlib's errno filter, not the lookup.
    """
    target = tmp_path / "locked"
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if isinstance(path, (str, os.PathLike)):
            p = Path(path)
            if p == target or p.parent == target:
                raise OSError(errno.EACCES, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat)
    return target


@pytest.fixture
def stack(monkeypatch, tmp_path):
    """A real blender file and library, and no other place to find either."""
    blender = tmp_path / "opt" / "blender"
    blender.parent.mkdir()
    blender.write_text("")
    # Executable: is_available() asks that of the Blender it finds.
    blender.chmod(0o755)
    library = tmp_path / "lib"
    (library / "parts").mkdir(parents=True)
    (library / "parts" / "3001.dat").write_text("0 Brick  2 x  4\n")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-path"))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    return blender, library


def test_each_lookup_refuses_an_override_it_cannot_look_up_naming_it(
    monkeypatch, tmp_path, locked, stack
):
    blender, library = stack
    # Positive controls: real overrides are found, and ones that name nothing
    # get the refusals they always had.
    assert ldraw_render.find_blender() == str(blender)
    assert ldraw_render.ldraw_library_dir() == library
    nowhere = str(tmp_path / "nowhere")
    monkeypatch.setenv("LDRAW_MCP_BLENDER", nowhere)
    with pytest.raises(ldraw_render.LDrawRenderError, match="which does not exist"):
        ldraw_render.find_blender()
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", nowhere)
    with pytest.raises(ldraw_render.LDrawRenderError, match="has no parts/ folder"):
        ldraw_render.ldraw_library_dir()

    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(locked))
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.find_blender()
    assert str(caught.value) == _refused_lookup("LDRAW_MCP_BLENDER", str(locked))
    assert isinstance(caught.value.__cause__, PermissionError)

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(locked))
    with pytest.raises(ldraw_render.LDrawRenderError) as caught:
        ldraw_render.ldraw_library_dir()
    assert str(caught.value) == _refused_lookup("LDRAW_LIBRARY_PATH", str(locked))
    assert isinstance(caught.value.__cause__, PermissionError)


def test_the_tools_name_the_override_they_cannot_look_up(monkeypatch, locked, stack):
    blender, library = stack
    # Positive control: both overrides valid, the stack is available and the
    # library answers.
    assert _text(_call("check_renderer", {})) == (
        f"blender: {blender}\nldraw library: {library}\n{ADDON_LINE}\navailable: True"
    )
    found = _call("search_parts", {"query": "brick"})
    assert not found.is_error, _text(found)
    assert '"3001.dat"' in _text(found)

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(locked))
    result = _call("check_renderer", {})
    assert not result.is_error, _text(result)
    assert _text(result) == (
        f"blender: {blender}\n"
        f"ldraw library: REFUSED: {_refused_lookup('LDRAW_LIBRARY_PATH', str(locked))}\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )
    result = _call("search_parts", {"query": "brick"})
    assert result.is_error
    assert _text(result) == (
        "Error executing tool search_parts: "
        + _refused_lookup("LDRAW_LIBRARY_PATH", str(locked))
    )

    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(library))
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(locked))
    result = _call(
        "render_ldraw_text", {"ldr": "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"}
    )
    assert result.is_error
    assert _text(result) == (
        "Error executing tool render_ldraw_text: "
        + _refused_lookup("LDRAW_MCP_BLENDER", str(locked))
    )
