"""server._render refuses an azimuth that is not a number by naming it.

Correctness review 2026-12-15. ``float()``'s own message reached the caller
(``could not convert string to float: ''``), naming neither the argument nor
what it should hold, though the refusals this server surfaces are meant to
say what to fix. Seen to fail on the code before the fix.
"""

import asyncio
from pathlib import Path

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


def test_an_azimuth_that_is_not_a_number_is_refused_by_name(monkeypatch, tmp_path):
    calls = []

    def fake_report(ldr_path, out, azimuths, resolution, samples):
        calls.append(azimuths)
        Path(out).write_bytes(b"\x89PNG fake")
        return ldraw_render.RenderResult(out, ())

    monkeypatch.setattr(ldraw_render, "render_ldraw_report", fake_report)
    model = tmp_path / "model.ldr"
    model.write_text("0 model\n")

    for azimuths, bad in (
        ("", ""),
        ("-60,,120", ""),
        ("-60,120,", ""),
        ("-60,east", "east"),
        ("−60", "−60"),  # U+2212 MINUS SIGN, which float() does not read
        ("x" * 300, "x" * 200),
    ):
        result = _call("render_ldraw_file", {"path": str(model), "azimuths": azimuths})
        assert result.is_error, azimuths
        assert _text(result) == (
            f"Error executing tool render_ldraw_file: azimuth {bad!r} is not a "
            "number of degrees; give azimuths as comma-separated degrees, "
            "e.g. '-60,120'"
        ), azimuths
    assert calls == []

    # Positive control: spaces around a number and float()'s own spellings
    # are read as before.
    for azimuths, parsed in (
        ("-60, 120", [-60.0, 120.0]),
        (" 0 ", [0.0]),
        ("1e1,1_0", [10.0, 10.0]),
    ):
        result = _call("render_ldraw_file", {"path": str(model), "azimuths": azimuths})
        assert not result.is_error, _text(result)
        assert calls.pop() == parsed
