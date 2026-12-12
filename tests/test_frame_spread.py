"""`render._frame_spread`: the largest per-channel range of a frame's colour.

Two mutants survived the nightly run (#40):
- the running maximum started at 1 instead of 0, so a perfectly uniform frame
  read 1. Every frame a test measured had noise or a model in it, and the
  threshold tests compared against 24, so 0 and 1 were never told apart;
- `convert("RGB")` became `convert(None)`, which keeps an RGBA frame's alpha as
  a fourth band. No frame a test measured had an alpha channel; Blender's PNG
  output does (RGBA by default). Alpha is not drawn geometry: a frame of one
  colour whose alpha varies is still blank.
"""

from PIL import Image

from ldraw_mcp import render


def _save(tmp_path, im, name):
    path = tmp_path / name
    im.save(path)
    return path


def test_a_uniform_frame_has_no_spread_and_one_dark_pixel_gives_its_depth(tmp_path):
    flat = Image.new("RGB", (8, 8), (200, 200, 200))
    assert render._frame_spread(_save(tmp_path, flat, "flat.png")) == 0

    # Control: one pixel 50 darker in one channel is a spread of exactly 50.
    dot = flat.copy()
    dot.putpixel((3, 4), (200, 150, 200))
    assert render._frame_spread(_save(tmp_path, dot, "dot.png")) == 50


def test_alpha_is_not_colour_a_uniform_rgba_frame_is_blank(tmp_path):
    im = Image.new("RGBA", (8, 8), (255, 255, 255, 255))
    for x in range(4):
        for y in range(8):
            im.putpixel((x, y), (255, 255, 255, 0))
    assert render._frame_spread(_save(tmp_path, im, "alpha.png")) == 0

    # Control: the same RGBA frame with one coloured pixel is measured by colour.
    im.putpixel((6, 6), (255, 235, 255, 255))
    assert render._frame_spread(_save(tmp_path, im, "alpha_dot.png")) == 20


def test_a_greyscale_frame_is_measured_like_its_rgb(tmp_path):
    im = Image.new("L", (4, 4), 100)
    im.putpixel((0, 0), 130)
    assert render._frame_spread(_save(tmp_path, im, "grey.png")) == 30
