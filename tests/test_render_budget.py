"""`render.check_render_request`'s work budget: resolution² x samples x views.

Two mutants survived the nightly run (#40): `* len(azimuths)` became
`/ len(azimuths)`, and `work > budget` became `work >= budget`. The one
over-budget request a test made was over it with one view (where `*` and `/`
by 1 agree), and no request landed exactly on the budget.

2048² x 16 x 2 views is 2**27, the budget itself, so it is allowed; the same
request with a third view, or twice the samples, is over it.
"""

import pytest

from ldraw_mcp import render

BUDGET = render.MAX_PIXEL_SAMPLES


def test_the_budget_itself_is_allowed_and_one_more_view_over_it_is_refused():
    assert 2048 * 2048 * 16 * 2 == BUDGET == 2**27
    assert render.check_render_request([0.0, 180.0], 16, 2048) is None

    with pytest.raises(ValueError) as info:
        render.check_render_request([0.0, 120.0, 240.0], 16, 2048)
    assert str(info.value) == (
        "resolution^2 x samples x views = 201326592 is over the render budget of "
        "134217728; lower one of them"
    )


def test_the_view_count_multiplies_the_work():
    # One view of this is within the budget; two are twice it.
    assert render.check_render_request([0.0], 32, 2048) is None
    with pytest.raises(ValueError) as info:
        render.check_render_request([0.0, 180.0], 32, 2048)
    assert str(info.value) == (
        "resolution^2 x samples x views = 268435456 is over the render budget of "
        "134217728; lower one of them"
    )
