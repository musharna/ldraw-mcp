"""render_ldraw_file / render_ldraw_text hand ``_render`` exactly what they were given.

Mutation sweep of ``ldraw_mcp.server`` (issue #40). mutmut generates no
mutants for a decorated function, so neither tool reached the nightly;
mutmut's own operators applied by hand left 2 of 13 and 4 of 18 alive. Every
render test either set ``resolution``/``samples`` itself or ran with the
renderer disabled, so a default of 641 or 25 passed, and nothing read the
name of the file ``render_ldraw_text`` writes, so ``model.ldr`` could become
``XXmodel.ldrXX`` (the importer picks its parser by that suffix). A spy in
``_render``'s place records each call, through a real MCP client, once with
every default and once with every argument set; the advertised schema's
defaults are compared too, since that is what a client reads.
"""

import asyncio
from pathlib import Path

from mcp.client import Client

from ldraw_mcp import server

DEFAULTS = {"azimuths": "-60,120", "resolution": 640, "samples": 24}


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _schema_defaults(name):
    async def go():
        async with Client(server.mcp) as client:
            return (await client.list_tools()).tools

    (tool,) = [t for t in asyncio.run(go()) if t.name == name]
    props = tool.input_schema["properties"]
    return {k: v["default"] for k, v in props.items() if "default" in v}


def _spy(monkeypatch):
    calls = []

    def fake_render(ldr_path, azimuths, resolution, samples):
        p = Path(ldr_path)
        calls.append(
            {
                "name": p.name,
                "text": p.read_text(),
                "azimuths": azimuths,
                "resolution": resolution,
                "samples": samples,
                "path": p,
            }
        )
        return ["rendered"]

    monkeypatch.setattr(server, "_render", fake_render)
    return calls


def test_render_ldraw_file_forwards_its_defaults_and_each_argument(
    monkeypatch, tmp_path
):
    calls = _spy(monkeypatch)
    model = tmp_path / "tower.mpd"
    model.write_text("0 tower\n")

    assert _schema_defaults("render_ldraw_file") == DEFAULTS

    result = _call("render_ldraw_file", {"path": str(model)})
    assert not result.is_error
    assert _text(result) == "rendered"
    assert calls == [
        {"name": "tower.mpd", "text": "0 tower\n", "path": model, **DEFAULTS}
    ]

    calls.clear()
    set_all = {"azimuths": "0", "resolution": 64, "samples": 1}
    assert not _call("render_ldraw_file", {"path": str(model), **set_all}).is_error
    assert calls == [
        {"name": "tower.mpd", "text": "0 tower\n", "path": model, **set_all}
    ]

    # A refusal never reaches the renderer.
    calls.clear()
    result = _call("render_ldraw_file", {"path": str(tmp_path / "gone.ldr")})
    assert result.is_error
    assert _text(result) == (
        f"Error executing tool render_ldraw_file: no such LDraw file: {tmp_path / 'gone.ldr'}"
    )
    assert calls == []


def test_render_ldraw_text_writes_model_ldr_and_forwards_each_argument(
    monkeypatch,
):
    calls = _spy(monkeypatch)
    ldr = "0 inline\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"

    assert _schema_defaults("render_ldraw_text") == DEFAULTS

    result = _call("render_ldraw_text", {"ldr": ldr})
    assert not result.is_error
    assert _text(result) == "rendered"
    (call,) = calls
    assert call.pop("path").parent.exists() is False  # the temp dir is gone
    assert call == {"name": "model.ldr", "text": ldr, **DEFAULTS}

    calls.clear()
    set_all = {"azimuths": "30,90,180", "resolution": 128, "samples": 3}
    assert not _call("render_ldraw_text", {"ldr": ldr, **set_all}).is_error
    (call,) = calls
    call.pop("path")
    assert call == {"name": "model.ldr", "text": ldr, **set_all}
