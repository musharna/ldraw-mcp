"""server.render_ldraw_text writes the model it renders as UTF-8.

Correctness review 2026-12-15. The temporary model was written in the
locale's encoding, while every reader of a model in this package
(``bom._read_model``, which Blender's reference rule runs too) reads UTF-8.
Under a non-UTF-8 locale a model with any non-ASCII character was refused
before Blender started, though ``bill_of_materials`` counted the same text.
The locale case runs a real interpreter started under the C locale; it was
seen to fail on the code before the fix.
"""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

from mcp.client import Client

from ldraw_mcp import server


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result) -> str:
    return "".join(b.text for b in result.content if hasattr(b, "text"))


_LOCALE_SCRIPT = textwrap.dedent(
    """
    import json, locale, sys
    from pathlib import Path
    from ldraw_mcp import bom, server
    from ldraw_mcp import render as ldraw_render

    seen = []

    def fake_report(ldr_path, out, azimuths, resolution, samples):
        raw = Path(ldr_path).read_bytes()
        seen.append({"hex": raw.hex(), "read": bom._read_model(Path(ldr_path))})
        Path(out).write_bytes(b"\\x89PNG fake")
        return ldraw_render.RenderResult(out, ())

    ldraw_render.render_ldraw_report = fake_report
    answers = []
    for text in json.loads(sys.argv[1]):
        try:
            content = server.render_ldraw_text(text)
            answers.append({"ok": content[0].data.decode("latin-1")})
        except Exception as exc:
            answers.append({"refused": f"{type(exc).__name__}: {exc}"})
    print(json.dumps({
        "encoding": locale.getencoding(),
        "utf8_mode": sys.flags.utf8_mode,
        "answers": answers,
        "seen": seen,
    }))
    """
)


def test_inline_text_reaches_the_renderer_as_utf8_whatever_the_locale(tmp_path):
    """A real interpreter under the C locale with UTF-8 mode and locale
    coercion off, as on a host whose locale is not UTF-8 (and as on Windows,
    where the default is the ANSI code page). Blender is faked: the fake reads
    the model the way the package's reader does."""
    ascii_model = "0 Name: plain\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
    named_model = "0 Name: café 日本\n1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"
    script = tmp_path / "probe.py"
    script.write_text(_LOCALE_SCRIPT, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG"))}
    env.update(LC_ALL="C", PYTHONCOERCECLOCALE="0", PYTHONUTF8="0")
    proc = subprocess.run(
        [
            sys.executable,
            "-X",
            "utf8=0",
            str(script),
            json.dumps([ascii_model, named_model]),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        cwd=tmp_path,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    # The probe really ran under a locale that cannot encode the name.
    assert out["utf8_mode"] == 0
    assert out["encoding"] in {"ANSI_X3.4-1968", "US-ASCII", "ascii"}

    assert out["answers"] == [{"ok": "\x89PNG fake"}, {"ok": "\x89PNG fake"}]
    assert out["seen"] == [
        {"hex": ascii_model.encode("utf-8").hex(), "read": ascii_model},
        {"hex": named_model.encode("utf-8").hex(), "read": named_model},
    ]


def test_inline_text_that_utf8_cannot_hold_is_still_refused(monkeypatch):
    """A lone surrogate cannot be written in any encoding a model may use; the
    refusal reaches the caller and the renderer never runs. Beside it, the
    same text without the surrogate renders."""
    calls = []

    def fake_render(ldr_path, azimuths, resolution, samples):
        calls.append(Path(ldr_path).read_bytes())
        return ["rendered"]

    monkeypatch.setattr(server, "_render", fake_render)
    result = _call("render_ldraw_text", {"ldr": "0 \ud800\n"})
    assert result.is_error
    assert _text(result) == (
        "Error executing tool render_ldraw_text: 'utf-8' codec can't encode "
        "character '\\ud800' in position 2: surrogates not allowed"
    )
    assert calls == []

    assert not _call("render_ldraw_text", {"ldr": "0 é\n"}).is_error
    assert calls == ["0 é\n".encode()]
