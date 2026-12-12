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
        f"blender: {blender}\nldraw library: {library}\navailable: True"
    )
    assert server.check_renderer() == _report()

    monkeypatch.setattr(ldraw_render, "find_blender", lambda: None)
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    monkeypatch.setattr(ldraw_render, "is_available", lambda: False)

    assert _report() == (
        "blender: NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)\n"
        "ldraw library: NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)\n"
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
        "available: False"
    )

    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/opt/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: None)
    assert _report() == (
        "blender: /opt/blender\n"
        "ldraw library: NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)\n"
        "available: False"
    )
