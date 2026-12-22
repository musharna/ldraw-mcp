"""server.check_renderer: the availability report, compared whole.

Mutation sweep of ``ldraw_mcp.server`` (issue #40). mutmut generates no
mutants for a decorated function, so ``check_renderer`` (under ``@mcp.tool()``)
never appeared in the nightly; mutmut's own operators applied to it by hand
left 11 of 13 alive. Its tests read ``"blender:" in``/``"available: True" in``,
so neither the found path nor the instruction printed when a piece is missing
was observed: either could be dropped (``None``, ``or`` -> ``and``), the
instruction rewritten, or the line separator changed. The report is compared
whole, through a real MCP client, once with everything found and once with
nothing found.
"""

import asyncio

from addon_report import ADDON_LINE
from mcp.client import Client

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server


def _report() -> str:
    async def go():
        async with Client(server.mcp) as client:
            result = await client.call_tool("check_renderer", {})
        assert not result.is_error
        return "".join(b.text for b in result.content)

    return asyncio.run(go())


def test_the_report_names_what_was_found_and_what_to_do_about_what_was_not(
    monkeypatch, tmp_path
):
    blender = str(tmp_path / "bin" / "blender")
    library = tmp_path / "ldraw"
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: blender)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)
    monkeypatch.setattr(ldraw_render, "is_available", lambda: True)

    assert _report() == (
        f"blender: {blender}\nldraw library: {library}\n{ADDON_LINE}\navailable: True"
    )
    assert server.check_renderer() == _report()

    monkeypatch.setattr(ldraw_render, "find_blender", lambda: None)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    monkeypatch.setattr(ldraw_render, "is_available", lambda: False)

    assert _report() == (
        "blender: NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)\n"
        "ldraw library: NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )


def test_each_piece_is_reported_on_its_own(monkeypatch, tmp_path):
    library = tmp_path / "ldraw"
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: None)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: library)
    monkeypatch.setattr(ldraw_render, "is_available", lambda: False)
    assert _report() == (
        "blender: NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)\n"
        f"ldraw library: {library}\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )

    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    assert _report() == (
        "blender: /opt/blender\n"
        "ldraw library: NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)\n"
        f"{ADDON_LINE}\n"
        "available: False"
    )


def test_an_override_that_names_nothing_is_reported_on_its_line(monkeypatch, tmp_path):
    """Fail-loud audit 2026-12-14. The lookups now refuse such an override,
    and the report raised the first refusal, so it named one broken piece and
    hid the other; before that fix it showed the fallback as found. The real
    lookups run here, from the environment: HOME holds a library and PATH a
    Blender, which a skipped override would have reported."""
    home = tmp_path / "home"
    (home / ".ldraw" / "parts").mkdir(parents=True)
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    (path_bin / "blender").write_text("")
    (path_bin / "blender").chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(path_bin))
    monkeypatch.delenv("LDRAW_MCP_DISABLE", raising=False)
    no_blender = str(tmp_path / "typo" / "blender")
    no_library = tmp_path / "my-library"
    no_library.mkdir()
    monkeypatch.setenv("LDRAW_MCP_BLENDER", no_blender)
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(no_library))
    blender_refused = (
        f"blender: REFUSED: LDRAW_MCP_BLENDER is set to {no_blender!r}, which "
        "does not exist; point it at the blender binary, or unset it to search PATH"
    )
    library_refused = (
        f"ldraw library: REFUSED: LDRAW_LIBRARY_PATH is set to {str(no_library)!r}, "
        "which has no parts/ folder; run `ldraw-mcp-setup` to install the library "
        "there, or point it at an LDraw library"
    )

    # Both wrong: both named, neither replaced by what PATH and HOME hold.
    assert (
        _report()
        == f"{blender_refused}\n{library_refused}\n{ADDON_LINE}\navailable: False"
    )

    # Each wrong alone: the other piece is still found and shown.
    (no_library / "parts").mkdir()
    assert _report() == (
        f"{blender_refused}\nldraw library: {no_library}\n{ADDON_LINE}\navailable: False"
    )
    blender = tmp_path / "opt" / "blender"
    blender.parent.mkdir()
    blender.write_text("")
    # Executable: is_available() asks that of the Blender it finds.
    blender.chmod(0o755)
    monkeypatch.setenv("LDRAW_MCP_BLENDER", str(blender))
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(tmp_path / "gone"))
    library_gone = (
        f"ldraw library: REFUSED: LDRAW_LIBRARY_PATH is set to "
        f"{str(tmp_path / 'gone')!r}, which has no parts/ folder; run "
        "`ldraw-mcp-setup` to install the library there, or point it at an "
        "LDraw library"
    )
    assert (
        _report()
        == f"blender: {blender}\n{library_gone}\n{ADDON_LINE}\navailable: False"
    )

    # Positive control, same test: both overrides valid, the stack is available.
    monkeypatch.setenv("LDRAW_LIBRARY_PATH", str(no_library))
    assert _report() == (
        f"blender: {blender}\nldraw library: {no_library}\n{ADDON_LINE}\navailable: True"
    )
