"""`render._stitch`, called directly, compared pixel for pixel.

Its only test (`test_render.py::test_stitch_combines_views_horizontally`)
asserted the stitched image's size. A size cannot show where a view was pasted,
what fills the space around a shorter view, or a third view written over the
second, and 12 of the function's 30 mutants survived the nightly run (#40) for
that reason. These tests read the saved PNG back and compare all of it.
"""

from pathlib import Path

from PIL import Image, ImageChops, ImageOps

from ldraw_mcp import render

DATA = Path(__file__).parent / "data"

# One letter per colour, so an expected picture can be written out as text.
LETTER = {
    (255, 255, 255): ".",
    (0, 0, 0): "#",  # what Pillow fills with when it is given no colour
    (255, 0, 0): "r",
    (0, 255, 0): "g",
    (0, 0, 255): "b",
}


def _view(path, size, rgb):
    """A view as Blender writes one here: RGBA, every pixel opaque."""
    Image.new("RGBA", size, (*rgb, 255)).save(path)
    return path


def _rows(png):
    """The saved picture as rows of LETTER, '?' for any other colour."""
    with Image.open(png) as im:
        assert im.mode == "RGB"
        width, height = im.size
        return [
            "".join(LETTER.get(im.getpixel((x, y)), "?") for x in range(width))
            for y in range(height)
        ]


def test_views_sit_left_to_right_in_order_each_centred_on_white(tmp_path):
    views = [
        _view(tmp_path / "a.png", (2, 4), (255, 0, 0)),  # the tallest: no margin
        _view(tmp_path / "b.png", (3, 2), (0, 255, 0)),  # 2 short: 1 row above, 1 below
        _view(
            tmp_path / "c.png", (1, 3), (0, 0, 255)
        ),  # 1 short: the odd row goes below
    ]
    out = tmp_path / "out.png"

    render._stitch(views, str(out))

    assert _rows(out) == [
        "rr...b",
        "rrgggb",
        "rrgggb",
        "rr....",
    ]


def test_real_views_are_copied_side_by_side_pixel_for_pixel(tmp_path):
    """The renderer's case: same-size RGBA views as Blender wrote them (#14's
    fixtures), the good one also mirrored so that all three differ."""
    mirrored = tmp_path / "mirrored.png"
    with Image.open(DATA / "good_render.png") as good:
        ImageOps.mirror(good).save(mirrored)
    views = [DATA / "good_render.png", DATA / "blank_render_issue14.png", mirrored]
    wanted = []
    for view in views:
        with Image.open(view) as im:
            assert (im.mode, im.size) == ("RGBA", (200, 200))
            wanted.append(im.convert("RGB"))
    # Three different pictures, so a slot can match only its own view.
    assert len({w.tobytes() for w in wanted}) == 3
    out = tmp_path / "out.png"

    render._stitch(views, str(out))

    with Image.open(out) as got:
        assert (got.mode, got.size) == ("RGB", (600, 200))
        for i, want in enumerate(wanted):
            slot = got.crop((200 * i, 0, 200 * (i + 1), 200))
            # The box around every pixel that differs: None when none does.
            # Not `slot.tobytes() == want.tobytes()`: where CI is set, pytest
            # explains a failed bytes comparison with a line diff (232 s for a
            # view against a white slot), and mutmut under CI=true recorded the
            # two mutants that leave a slot white as timeouts, not kills.
            assert ImageChops.difference(slot, want).getbbox() is None, views[i].name
