"""`blender_script.framing_distance`: how far the camera stands so the model fits.

No in-process test called it, so all 26 of its mutants had no test in the
nightly run (#40). `tests/test_render_framing.py` measures the result in real
renders, but only where Blender is installed, and a Blender subprocess is
invisible to mutmut either way.

Each case is chosen so the answer is exact by hand: a field of view whose half
has sine 1/2 stands a sphere of radius r at 2r, times the 1.1 margin; a wide
frame narrows the other axis by its aspect ratio, so tan(half) = 2 across
becomes tan(half) = 1 (45 degrees) at 2:1.
"""

import math
import types

import blender_fake
import pytest


@pytest.fixture
def script(monkeypatch):
    return blender_fake.load(monkeypatch)


def _cam(angle):
    return types.SimpleNamespace(angle=angle)


def test_a_square_frame_stands_the_bounding_sphere_inside_the_field_of_view(script):
    assert script.FRAME_MARGIN == 1.1
    # A 2 x 2 x 1 box from the origin: diagonal 3, sphere radius 1.5.
    # Field of view 60 degrees: half is 30, sin 30 = 1/2, so 1.1 x 1.5 x 2.
    lo, hi = (0.0, 0.0, 0.0), (2.0, 2.0, 1.0)
    distance = script.framing_distance(lo, hi, _cam(math.radians(60)), 640, 640)
    assert distance == pytest.approx(3.3, rel=1e-12)


def test_the_box_is_measured_between_its_corners_wherever_it_sits(script):
    # The same box moved off the origin: the radius is half the diagonal
    # between lo and hi, not anything measured from the origin.
    lo, hi = (-5.0, 10.0, 3.0), (-3.0, 12.0, 4.0)
    distance = script.framing_distance(lo, hi, _cam(math.radians(60)), 640, 640)
    assert distance == pytest.approx(3.3, rel=1e-12)


@pytest.mark.parametrize(("res_x", "res_y"), [(800, 400), (400, 800)])
def test_a_wide_or_tall_frame_fits_the_sphere_to_its_narrower_side(
    script, res_x, res_y
):
    # Across the wider side tan(half) = 2; at 2:1 the narrower half is
    # atan(2 x 400 / 800) = 45 degrees, sin = 1/sqrt(2).
    cam = _cam(2 * math.atan(2.0))
    lo, hi = (0.0, 0.0, 0.0), (2.0, 2.0, 1.0)
    distance = script.framing_distance(lo, hi, cam, res_x, res_y)
    assert distance == pytest.approx(1.1 * 1.5 * math.sqrt(2), rel=1e-12)

    # Control, same camera: a square frame uses the full half-angle,
    # sin(atan 2) = 2/sqrt(5), so it stands closer.
    square = script.framing_distance(lo, hi, cam, 400, 400)
    assert square == pytest.approx(1.1 * 1.5 * math.sqrt(5) / 2, rel=1e-12)
    assert square < distance
