"""`bom.load_colours` / `bom.lookup_colour`: the parsed LDConfig.ldr is cached
per process, and what a caller gets back is a copy of it, not the cache.

`load_colours` returned the `lru_cache`'d dict itself and `lookup_colour`
returned its entries, so a caller that edited a result (renamed a colour,
popped a code) changed every later lookup in the process, the bill of
materials' colour names included, until LDConfig.ldr's mtime changed.
"""

import pytest

from ldraw_mcp import bom

LDCONFIG = (
    "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"
    "0 !COLOUR Dark_Blue CODE 272 VALUE #0A3463 EDGE #333333\n"
)
RED = {
    "code": 4,
    "name": "Red",
    "rgb": "#C91A09",
    "edge": "#333333",
    "alpha": None,
    "finish": None,
}


@pytest.fixture
def library(tmp_path):
    (tmp_path / "LDConfig.ldr").write_text(LDCONFIG)
    bom._colours_cached.cache_clear()
    yield tmp_path
    bom._colours_cached.cache_clear()


def test_editing_a_code_lookup_result_does_not_change_the_next_lookup(library):
    first = bom.lookup_colour("4", library)
    assert first["matches"] == [RED]  # positive control

    first["matches"][0]["name"] = "Edited"
    first["matches"][0].clear()

    assert bom.lookup_colour("4", library)["matches"] == [RED]


def test_editing_a_name_lookup_result_does_not_change_the_bill_of_materials(library):
    found = bom.lookup_colour("red", library)
    assert found["matches"] == [RED]
    found["matches"][0]["name"] = "Edited"
    found["matches"][0]["rgb"] = "#000000"

    rows = bom.bill_of_materials(
        text="1 4 0 0 0 1 0 0 0 1 0 0 0 1 3001.dat\n", library=library
    )["rows"]

    assert (rows[0]["color_name"], rows[0]["color_rgb"]) == ("Red", "#C91A09")


def test_editing_the_loaded_table_does_not_change_the_next_load(library):
    table = bom.load_colours(library)
    assert sorted(table) == [4, 272]
    del table[4]
    table[272]["name"] = "Edited"

    again = bom.load_colours(library)
    assert sorted(again) == [4, 272]
    assert again[4] == RED
    assert again[272]["name"] == "Dark_Blue"
    # still served from the cache, not parsed again
    assert bom._colours_cached.cache_info().misses == 1
