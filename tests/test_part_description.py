"""`bom.part_description`, called directly, on a library in tmp_path.

`bill_of_materials` is its only caller, and it runs every part name through
`check_reference` first. That refuses every name this function's own check
refuses (one with an empty, `.` or `..` segment), and more, so no model can
reach the check, and five of the function's 17 mutants survived the nightly
run (#40): each weakened the check, and nothing called the function with a
name it refuses. The second test calls it with such names directly, each
leading to a real file with a header, so a weakened check would answer with
that header where the function answers None. The first is the plain contract
beside it: a part's header, and None, not an error, for a name with no part
file behind it.
"""

from ldraw_mcp import bom


def _write(path, header):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"0 {header}\r\n0 Name: {path.name}\r\n".encode())


def _library(tmp_path):
    """A part, a part in the `s` sub-folder, a file beside `parts/` and a file
    outside the library altogether."""
    library = tmp_path / "library"
    _write(library / "parts" / "9001.dat", "Widget")
    _write(library / "parts" / "s" / "9001s01.dat", "~Widget Subpart")
    _write(library / "secret.dat", "Beside parts")
    _write(tmp_path / "outside.dat", "Outside the library")
    return library


def test_a_name_with_no_part_file_behind_it_is_none_and_a_part_is_its_header(
    tmp_path,
):
    library = _library(tmp_path)

    assert bom.part_description(library, "9001.dat") == "Widget"
    # No file of that name, and a folder that is not a file: None, not an error.
    assert bom.part_description(library, "9002.dat") is None
    assert bom.part_description(library, "s") is None


def test_a_name_that_would_leave_parts_is_no_part_though_a_file_is_at_its_end(
    tmp_path,
):
    library = _library(tmp_path)

    # A part, and a part in a sub-folder by either separator and in any case.
    assert bom.part_description(library, "9001.dat") == "Widget"
    assert bom.part_description(library, "s/9001s01.dat") == "~Widget Subpart"
    assert bom.part_description(library, "S\\9001S01.DAT") == "~Widget Subpart"

    for name, header in [
        ("../secret.dat", "Beside parts"),  # an up-level segment
        ("..\\SECRET.DAT", "Beside parts"),  # the same, other separator and case
        ("./9001.dat", "Widget"),  # a current-folder segment, back into parts/
        # absolute, so its first segment is empty; joined, it replaces the library
        (str(tmp_path / "outside.dat"), "Outside the library"),
    ]:
        # Joined as the function joins it, the name reaches a file with a header,
        reached = library / "parts" / bom.normalise_name(name)
        assert bom._header_description(reached) == header, name
        # and the function still answers that the library has no such part.
        assert bom.part_description(library, name) is None, name
