"""A model file, and a file found beside it, is read only when it is a regular
file within the model size limit.

Security review: `bill_of_materials` refused a caller's path that was not a
file or was past `MAX_MODEL_BYTES`, but `render_ldraw_file` handed any path
that exists to Blender, whose importer reads a model whole with
`readlines()`: `/dev/zero` grew Blender's memory until the timeout, and a
FIFO held it there. `bill_of_materials` itself read a sibling `.ldr` that is
a FIFO, and blocked forever (it has no timeout). Each refusal below sits
beside a model that is still read, in the same test.
"""

import asyncio
import os
import subprocess
import threading
from pathlib import Path

import pytest
from mcp.client import Client

from ldraw_mcp import bom, server
from ldraw_mcp import render as ldraw_render

GOOD = Path(__file__).parent / "data" / "good_render.png"
LIMIT = bom.MAX_MODEL_BYTES
BRICK = "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n"


def _call(name, args):
    async def go():
        async with Client(server.mcp) as client:
            return await client.call_tool(name, args)

    return asyncio.run(go())


def _text(result):
    return "".join(b.text for b in result.content if hasattr(b, "text"))


def _sparse(path: Path, size: int) -> Path:
    with open(path, "wb") as fh:
        fh.truncate(size)
    return path


@pytest.fixture
def blender(monkeypatch, tmp_path):
    """A blender that renders a real picture and records each model it is given."""
    lib = tmp_path / "lib"
    (lib / "parts").mkdir(parents=True)
    monkeypatch.setattr(ldraw_render, "find_blender", lambda: "/fake/blender")
    monkeypatch.setattr(ldraw_render, "ldraw_library_dir", lambda: lib)
    started = []

    def fake_run(cmd, **kwargs):
        started.append(cmd[cmd.index("--ldr") + 1])
        prefix = cmd[cmd.index("--out") + 1]
        views = cmd[[c.startswith("--azimuths=") for c in cmd].index(True)]
        for i in range(len(views.split(","))):
            Path(f"{prefix}_{i}.png").write_bytes(GOOD.read_bytes())
        report = ldraw_render.REPORT_PREFIX + '{"missing": [], "refused": []}\n'
        return subprocess.CompletedProcess(cmd, 0, report, "")

    monkeypatch.setattr(ldraw_render.subprocess, "run", fake_run)
    return started


def test_render_ldraw_file_refuses_what_is_not_a_bounded_regular_file_before_blender(
    blender, tmp_path
):
    fifo = tmp_path / "pipe.ldr"
    os.mkfifo(fifo)
    folder = tmp_path / "folder.ldr"
    folder.mkdir()
    over = _sparse(tmp_path / "over.ldr", LIMIT + 1)

    for path, why in [
        ("/dev/zero", "/dev/zero is not a regular file; refusing to read it"),
        (str(fifo), f"{fifo} is not a regular file; refusing to read it"),
        (str(folder), f"{folder} is not a regular file; refusing to read it"),
        (
            str(over),
            f"{over} is {LIMIT + 1} bytes; the limit for a model is {LIMIT}",
        ),
    ]:
        result = _call("render_ldraw_file", {"path": path})
        assert result.is_error, path
        assert _text(result) == f"Error executing tool render_ldraw_file: {why}"
    assert blender == []  # blender never started for any of them

    # Positive control: a model, and one of exactly the limit, still render.
    model = tmp_path / "model.ldr"
    model.write_text(BRICK)
    at_limit = _sparse(tmp_path / "at_limit.ldr", LIMIT)
    for path in (model, at_limit):
        result = _call("render_ldraw_file", {"path": str(path)})
        assert not result.is_error, _text(result)
        assert [b.type for b in result.content] == ["image"]
    assert blender == [str(model), str(at_limit)]


def test_render_ldraw_text_refuses_text_past_the_model_limit_before_blender(
    blender,
):
    result = _call("render_ldraw_text", {"ldr": "0" * (LIMIT + 1)})
    assert result.is_error
    assert _text(result).startswith("Error executing tool render_ldraw_text: ")
    assert _text(result).endswith(
        f"model.ldr is {LIMIT + 1} bytes; the limit for a model is {LIMIT}"
    )
    assert blender == []

    # Positive control: ordinary inline text renders.
    result = _call("render_ldraw_text", {"ldr": BRICK})
    assert not result.is_error, _text(result)
    assert [b.type for b in result.content] == ["image"]
    assert len(blender) == 1 and blender[0].endswith("model.ldr")


def _bom_within(path: Path, seconds: float):
    """bill_of_materials through a real client, or "blocked" past `seconds`."""
    answer = {}
    worker = threading.Thread(
        target=lambda: answer.setdefault(
            "result", _call("bill_of_materials", {"path": str(path)})
        ),
        daemon=True,
    )
    worker.start()
    worker.join(seconds)
    return answer.get("result", "blocked")


def test_bill_of_materials_refuses_a_fifo_sibling_instead_of_blocking(tmp_path):
    fifo = tmp_path / "sub.ldr"
    os.mkfifo(fifo)
    model = tmp_path / "model.ldr"
    model.write_text("1 4 0 0 0 1 0 0 0 1 0 0 0 1 sub.ldr\n")
    try:
        result = _bom_within(model, 20)
    finally:
        # Releases a reader the old code left blocked in open().
        try:
            os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
    assert result != "blocked", "bill_of_materials blocked reading a FIFO sibling"
    assert result.is_error
    assert _text(result) == (
        "Error executing tool bill_of_materials: "
        f"{fifo} is not a regular file; refusing to read it"
    )

    # Positive control: the same reference to a regular sibling is counted.
    fifo.unlink()
    fifo.write_text(BRICK)
    result = _bom_within(model, 20)
    assert not result.is_error, _text(result)
    assert result.structured_content["total_parts"] == 1
    assert [r["part"] for r in result.structured_content["rows"]] == ["3001.dat"]
