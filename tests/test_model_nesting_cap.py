"""`bom._Model._count`: the sub-model nesting cap, at its edge, by its message.

The main model is at depth 0, so a chain of 64 sections (depths 0 to 63) is
within `MAX_SUBMODEL_DEPTH` = 64 and a chain of 65 is not. The existing test
tried 64 sections and 66, two steps apart, and matched the refusal by the
fragment "nest deeper than 64", so `>=` read as `>` and a changed chain in the
message both survived the nightly run (#40). The chain here is tried at 64 and
65 sections, and the refusal is compared whole.
"""

import pytest

from ldraw_mcp import bom


def _chain(sections):
    """`sections` model sections, each referencing the next once; the last holds one part."""
    lines = []
    for i in range(sections - 1):
        lines += [f"0 FILE m{i}.ldr", f"1 16 0 0 0 1 0 0 0 1 0 0 0 1 m{i + 1}.ldr"]
    lines += [f"0 FILE m{sections - 1}.ldr", "1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat"]
    return "\n".join(lines)


def test_64_nested_sections_are_counted_and_65_are_refused_naming_the_first_four():
    assert bom.MAX_SUBMODEL_DEPTH == 64

    counted = bom.bill_of_materials(text=_chain(64))
    assert (counted["model"], counted["total_parts"]) == ("m0.ldr", 1)
    assert [(r["part"], r["color_code"], r["quantity"]) for r in counted["rows"]] == [
        ("3001.dat", 4, 1)
    ]

    with pytest.raises(bom.LDrawModelError) as caught:
        bom.bill_of_materials(text=_chain(65))
    assert str(caught.value) == (
        "sub-models nest deeper than 64: m0.ldr -> m1.ldr -> m2.ldr -> m3.ldr ..."
    )
