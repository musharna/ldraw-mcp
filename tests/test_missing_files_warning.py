"""server._missing_files_warning: the text block that follows a partial picture.

Mutation sweep of ``ldraw_mcp.server`` (issue #40): 5 of 7 mutants survived.
The warning is the tool's output to the model that called it, and its only
tests read its first words (``startswith("WARNING: 2 file(s)")``), the list of
names, or a fragment (``"missing from this picture" in``), so the middle of
the sentence could change case or gain ``XX`` and the closing instruction could
change entirely. It is compared whole here, directly and as the second block
``_render`` returns, beside a render that names no file and returns no block.
"""

from pathlib import Path

from ldraw_mcp import render as ldraw_render
from ldraw_mcp import server

PNG = b"\x89PNG\r\n\x1a\nfake"


def _expected(names: str, count: int) -> str:
    return (
        f"WARNING: {count} file(s) the model references could not be found in "
        "the LDraw library and are missing from this picture: "
        f"{names}. Check the names; search_parts finds a part number by its "
        "description."
    )


def test_the_warning_is_the_whole_sentence_for_one_and_for_several_files():
    assert server._missing_files_warning(("3001x_nope.dat",)) == _expected(
        "3001x_nope.dat", 1
    )
    assert server._missing_files_warning(
        ("3001x_nope.dat", "s\\gone.dat", "a b.dat")
    ) == _expected("3001x_nope.dat, s\\gone.dat, a b.dat", 3)


def test_render_appends_the_warning_only_when_a_file_is_missing(monkeypatch):
    missing: tuple[str, ...] = ()

    def fake_report(ldr_path, out, **kwargs):
        Path(out).write_bytes(PNG)
        return ldraw_render.RenderResult(out, missing)

    monkeypatch.setattr(ldraw_render, "render_ldraw_report", fake_report)

    # Whole model: the image alone.
    (image,) = server._render("model.ldr", "0", 64, 1)
    assert image.data == PNG

    missing = ("3001x_nope.dat", "s\\gone.dat")
    image, warning = server._render("model.ldr", "0", 64, 1)
    assert image.data == PNG
    assert warning == _expected("3001x_nope.dat, s\\gone.dat", 2)
