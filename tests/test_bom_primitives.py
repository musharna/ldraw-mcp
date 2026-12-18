"""`bom.part_description` / `bill_of_materials`: a primitive the model
references directly is found in the library's `p/` folder.

The importer looks a reference up in the model's folder, `parts/`, `p/`,
`models/` and the unofficial folders (blender_script.watch_file_lookups), so a
model line naming `stud.dat` or `48/4-4cyli.dat` is drawn from `p/`. The parts
list looked only in `parts/` and so reported such a primitive under
`parts_not_in_library` with no description, though the render drew it.
"""

from ldraw_mcp import bom

PLACE = "0 0 0 1 0 0 0 1 0 0 0 1"


def _write(path, header):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"0 {header}\r\n0 Name: {path.name}\r\n".encode())


def _library(tmp_path):
    library = tmp_path / "library"
    _write(library / "parts" / "3001.dat", "Brick  2 x  4")
    _write(library / "p" / "stud.dat", "Stud")
    _write(library / "p" / "48" / "4-4cyli.dat", "Hi-Res Cylinder 1.0")
    # the same name in both: `parts/` answers, as it did before
    _write(library / "parts" / "both.dat", "From parts")
    _write(library / "p" / "both.dat", "From p")
    (library / "LDConfig.ldr").write_text(
        "0 !COLOUR Red CODE 4 VALUE #C91A09 EDGE #333333\n"
    )
    return library


def test_a_primitive_is_described_from_p_and_a_part_still_from_parts(tmp_path):
    library = _library(tmp_path)

    assert bom.part_description(library, "stud.dat") == "Stud"
    assert bom.part_description(library, "48\\4-4CYLI.DAT") == "Hi-Res Cylinder 1.0"
    assert bom.part_description(library, "3001.dat") == "Brick  2 x  4"
    assert bom.part_description(library, "both.dat") == "From parts"
    # nowhere in the library: still None
    assert bom.part_description(library, "9999.dat") is None
    # `p/` is reached by its own lookup, not by a name that climbs to it
    assert bom.part_description(library, "../p/stud.dat") is None


def test_a_model_that_names_a_primitive_does_not_list_it_as_missing(tmp_path):
    library = _library(tmp_path)
    text = "\n".join(
        [
            f"1 4 {PLACE} 3001.dat",
            f"1 4 {PLACE} stud.dat",
            f"1 4 {PLACE} 48/4-4cyli.dat",
            f"1 4 {PLACE} 9999.dat",
        ]
    )

    got = bom.bill_of_materials(text=text, library=library)

    assert [(r["part"], r["description"], r["in_library"]) for r in got["rows"]] == [
        ("3001.dat", "Brick  2 x  4", True),
        ("48/4-4cyli.dat", "Hi-Res Cylinder 1.0", True),
        ("9999.dat", None, False),
        ("stud.dat", "Stud", True),
    ]
    assert got["parts_not_in_library"] == ["9999.dat"]
