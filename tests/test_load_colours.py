"""`bom.load_colours` and the `_colours_cached` behind it, on real files.

Two of `load_colours`' mutants survived the nightly run (#40): its refusal's
message could become `None`, since no test read it, and the cache key could
lose the file's mtime, since no test changed an LDConfig.ldr between two
loads. `_colours_cached` is decorated (`lru_cache`), so mutmut generates no
mutants for it at all (LESSONS.md, 2026-12-12); its body and its capacity
were mutated by hand, and the tests here are the ones that kill those:
the encoding (a byte order mark before the first `!COLOUR` line), the path,
and `maxsize=4`, which is seen only by counting the files parsed.

Every test clears the cache first: a mutmut child process inherits the
parent's warm cache (LESSONS.md, 2026-12-08), and the paths here are under
tmp_path, so a key can only meet a value this test put there.
"""

import os

import pytest

from ldraw_mcp import bom

BLUE = "0 !COLOUR Blue CODE 1 VALUE #1E5AA8 EDGE #333333\n"
RED = "0 !COLOUR Red CODE 4 VALUE #B40000 EDGE #333333\n"


def _entry(code, name, rgb):
    return {
        "code": code,
        "name": name,
        "rgb": rgb,
        "edge": "#333333",
        "alpha": None,
        "finish": None,
    }


def _library(folder, text, *, bom_mark=False):
    folder.mkdir(parents=True, exist_ok=True)
    data = text.encode("utf-8")
    (folder / "LDConfig.ldr").write_bytes(b"\xef\xbb\xbf" + data if bom_mark else data)
    return folder


@pytest.fixture(autouse=True)
def _cold_cache():
    bom._colours_cached.cache_clear()
    yield
    bom._colours_cached.cache_clear()


def test_a_library_without_ldconfig_is_refused_by_name_and_one_with_it_loads(
    tmp_path,
):
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(bom.LDrawLibraryError) as caught:
        bom.load_colours(empty)
    assert str(caught.value) == (
        f"no LDConfig.ldr in the LDraw library at {empty}; run `ldraw-mcp-setup`"
    )

    # a folder named LDConfig.ldr is not the file
    (tmp_path / "dir" / "LDConfig.ldr").mkdir(parents=True)
    with pytest.raises(bom.LDrawLibraryError) as caught:
        bom.load_colours(tmp_path / "dir")
    assert str(caught.value).startswith(
        f"no LDConfig.ldr in the LDraw library at {tmp_path / 'dir'};"
    )

    assert bom.load_colours(_library(tmp_path / "lib", RED)) == {
        4: _entry(4, "Red", "#B40000")
    }


def test_an_ldconfig_rewritten_in_place_is_read_again(tmp_path):
    library = _library(tmp_path / "lib", RED)
    config = library / "LDConfig.ldr"
    os.utime(config, ns=(1_000_000_000, 1_000_000_000))
    assert bom.load_colours(library) == {4: _entry(4, "Red", "#B40000")}

    # what `ldraw-mcp-setup --force` does: the same name, new content
    config.write_text(BLUE + RED, encoding="utf-8")
    os.utime(config, ns=(2_000_000_000, 2_000_000_000))
    assert bom.load_colours(library) == {
        1: _entry(1, "Blue", "#1E5AA8"),
        4: _entry(4, "Red", "#B40000"),
    }


def test_a_byte_order_mark_does_not_hide_the_first_colour(tmp_path):
    marked = _library(tmp_path / "marked", BLUE + RED, bom_mark=True)
    plain = _library(tmp_path / "plain", BLUE + RED)
    both = {1: _entry(1, "Blue", "#1E5AA8"), 4: _entry(4, "Red", "#B40000")}
    assert bom.load_colours(marked) == both
    assert bom.load_colours(plain) == both


def test_four_libraries_stay_parsed_and_a_fifth_evicts_the_least_recent(
    tmp_path, monkeypatch
):
    parsed = []
    real = bom.parse_ldconfig

    def counting(text):
        parsed.append(text.split()[2])  # the first colour's name
        return real(text)

    monkeypatch.setattr(bom, "parse_ldconfig", counting)
    names = ["A", "B", "C", "D", "E"]
    libs = {
        n: _library(tmp_path / n, f"0 !COLOUR {n} CODE 1 VALUE #000000\n")
        for n in names
    }

    def load(n):
        assert bom.load_colours(libs[n])[1]["name"] == n

    for n in ["A", "B", "C", "D"]:
        load(n)
    assert parsed == ["A", "B", "C", "D"]

    load("A")  # held: A is now the most recent, B the least
    assert parsed == ["A", "B", "C", "D"]

    load("E")  # a fifth: B goes
    load("A")
    load("C")
    assert parsed == ["A", "B", "C", "D", "E"]
    load("B")
    assert parsed == ["A", "B", "C", "D", "E", "B"]
