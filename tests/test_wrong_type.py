"""`render._wrong_type`: the azimuths must be both Sized and Iterable.

One mutant survived the nightly run (#40): `Sized and Iterable` became
`Sized or Iterable`. Every container a test passed was both or neither (a
list, a tuple, a string, None), so the two could not differ.

A generator is Iterable but has no `len()`: under `or` it passed the type
check, and `check_render_request` then raised a raw TypeError from `len()`,
the leak #95 closed. An object with `len()` that cannot be iterated is the
other half.
"""

import numpy as np
import pytest

from ldraw_mcp import render


class _SizedOnly:
    def __len__(self):
        return 2

    def __repr__(self):
        return "<sized only>"


def test_a_container_without_len_or_without_iteration_is_named_and_a_list_is_not():
    gen = (a for a in (-60.0, 120.0))
    assert render._wrong_type(gen, 32, 640) == (
        f"azimuths {gen!r} is not a sequence of numbers of degrees"
    )
    assert render._wrong_type(_SizedOnly(), 32, 640) == (
        "azimuths <sized only> is not a sequence of numbers of degrees"
    )
    # Positive control: containers that are both pass, a numpy array included.
    for ok in ([-60.0, 120.0], (0, 90), np.array([-60.0, 120.0])):
        assert render._wrong_type(ok, 32, 640) is None


def test_through_the_validator_a_generator_is_a_value_error_not_a_type_error():
    with pytest.raises(ValueError) as info:
        render.check_render_request((a for a in (-60.0,)), 32, 640)
    assert str(info.value).startswith("azimuths <generator object ")
    assert str(info.value).endswith(" is not a sequence of numbers of degrees")
    # Control: the same azimuths in a tuple are accepted.
    assert render.check_render_request((-60.0,), 32, 640) is None
