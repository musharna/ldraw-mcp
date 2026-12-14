"""`bom._Model._sibling`, called directly and through `bill_of_materials`.

The nightly run (#40) left 6 of `_sibling`'s 33 mutants alive. Every sibling a
test followed sat directly beside the model, under a name with no space, so
the split of the name into folder segments could change freely; no test
referenced a sibling through a segment that is a file, nor a missing sibling
twice, nor a `.ldr` from a model given as text, nor read the refusal's text
past its fragment. So `or` could become `and`, the `is_dir` guard could go,
the remembered miss could be `""` instead of `None`, and the refusal could
name `None` instead of the reference.

Each test compares whole values: the returned key, the sections loaded, the
misses remembered, the whole parts list, the refusal's exact text.
"""

from pathlib import Path

import pytest

from ldraw_mcp import bom


def _line(colour, name: str) -> str:
    return f"1 {colour} 0 0 0 1 0 0 0 1 0 0 0 1 {name}"


def _rows(result: dict) -> dict:
    return {(r["part"], r["color_code"]): r["quantity"] for r in result["rows"]}


def _write(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines))
    return path


def test_only_a_model_on_disk_follows_only_ldr_and_mpd_siblings(tmp_path):
    # A model given as text has no folder: a `.ldr` it names is a part.
    inline = bom._Model(_line(4, "sub.ldr"), "inline.ldr", None)
    assert inline._sibling("sub.ldr") is None
    assert inline._loaded_siblings == {}
    assert _rows(bom.bill_of_materials(text=_line(4, "sub.ldr"))) == {("sub.ldr", 4): 1}

    # On disk, a `.dat` beside the model is a part even when such a file is
    # there to be read; a `.ldr` and an `.mpd` beside it are followed.
    _write(tmp_path / "3001.dat", _line(16, "3003.dat"))
    _write(tmp_path / "sub.ldr", _line(16, "3002.dat"))
    _write(tmp_path / "set.mpd", "0 FILE top.ldr", _line(16, "3004.dat"))
    model = bom._Model("", "main.ldr", tmp_path)
    assert model._sibling("3001.dat") is None
    assert model._loaded_siblings == {}
    assert model._sibling("sub.ldr") == "file:sub.ldr"
    assert model._sibling("set.mpd") == "file:set.mpd"
    assert model._loaded_siblings == {
        "sub.ldr": "file:sub.ldr",
        "set.mpd": "file:set.mpd",
    }

    main = _write(
        tmp_path / "main.ldr",
        _line(4, "3001.dat"),
        _line(1, "sub.ldr"),
        _line(2, "set.mpd"),
    )
    assert _rows(bom.bill_of_materials(path=main)) == {
        ("3001.dat", 4): 1,
        ("3002.dat", 1): 1,
        ("3004.dat", 2): 1,
    }


def test_a_sibling_in_a_sub_folder_is_found_one_segment_at_a_time(tmp_path):
    # The folder and file names differ in case from the reference, and the
    # file name holds a space: the name is split at `/` and nowhere else.
    _write(tmp_path / "Wheels" / "Front Wheel.LDR", _line(16, "3002.dat"))
    model = bom._Model("", "car.ldr", tmp_path)

    assert model._sibling("wheels/front wheel.ldr") == "file:wheels/front wheel.ldr"
    assert model.sections == {
        "car.ldr": [],
        "file:wheels/front wheel.ldr#wheels/front wheel.ldr": [
            bom._Ref(16, "3002.dat", 1)
        ],
    }
    assert model._scopes == {
        "file:wheels/front wheel.ldr": (
            "file:wheels/front wheel.ldr#",
            "wheels/front wheel.ldr",
        )
    }

    car = _write(tmp_path / "car.ldr", _line(4, "Wheels\\Front Wheel.ldr"))
    assert _rows(bom.bill_of_materials(path=car)) == {("3002.dat", 4): 1}


def test_a_name_through_a_file_is_a_part_not_an_error(tmp_path):
    # `a.ldr/b.ldr` where `a.ldr` is a file: there is no folder to list, so
    # the reference is a part, as for any name with no file behind it.
    _write(tmp_path / "a.ldr", _line(16, "3001.dat"))
    model = bom._Model("", "main.ldr", tmp_path)
    assert model._sibling("a.ldr/b.ldr") is None
    assert model._loaded_siblings == {"a.ldr/b.ldr": None}
    assert model._sibling("a.ldr") == "file:a.ldr"

    main = _write(tmp_path / "main.ldr", _line(4, "a.ldr/b.ldr"), _line(1, "a.ldr"))
    assert _rows(bom.bill_of_materials(path=main)) == {
        ("a.ldr/b.ldr", 4): 1,
        ("3001.dat", 1): 1,
    }


def test_a_missing_sibling_is_remembered_as_none(tmp_path):
    _write(tmp_path / "there.ldr", _line(16, "3001.dat"))
    model = bom._Model("", "main.ldr", tmp_path)

    assert model._sibling("missing.ldr") is None
    assert model._loaded_siblings == {"missing.ldr": None}
    # The second lookup is answered from what was remembered, with the same
    # answer: the file is not looked for again, and the miss is still a miss.
    (tmp_path / "missing.ldr").write_text(_line(16, "3002.dat") + "\n")
    assert model._sibling("missing.ldr") is None
    assert model._sibling("there.ldr") == "file:there.ldr"
    assert model._loaded_siblings == {
        "missing.ldr": None,
        "there.ldr": "file:there.ldr",
    }

    (tmp_path / "missing.ldr").unlink()
    main = _write(
        tmp_path / "main.ldr",
        _line(4, "missing.ldr"),
        _line(1, "missing.ldr"),
        _line(4, "missing.ldr"),
        _line(2, "there.ldr"),
    )
    assert _rows(bom.bill_of_materials(path=main)) == {
        ("missing.ldr", 4): 2,
        ("missing.ldr", 1): 1,
        ("3001.dat", 2): 1,
    }


def test_a_link_out_of_the_folder_is_refused_by_its_reference_name(tmp_path):
    models = tmp_path / "models"
    _write(tmp_path / "secret.ldr", _line(16, "3001.dat"))
    _write(models / "sub" / "inside.ldr", _line(16, "3002.dat"))
    (models / "sub" / "link.ldr").symlink_to(tmp_path / "secret.ldr")

    model = bom._Model("", "main.ldr", models)
    with pytest.raises(bom.LDrawModelError) as refused:
        model._sibling("sub/link.ldr")
    assert str(refused.value) == (
        "reference 'sub/link.ldr' resolves outside the model's directory;"
        " refusing to follow it"
    )
    assert model._sibling("sub/inside.ldr") == "file:sub/inside.ldr"

    main = _write(models / "main.ldr", _line(4, "sub/link.ldr"))
    with pytest.raises(bom.LDrawModelError) as refused:
        bom.bill_of_materials(path=main)
    assert str(refused.value) == (
        "reference 'sub/link.ldr' resolves outside the model's directory;"
        " refusing to follow it"
    )
    _write(main, _line(4, "sub/inside.ldr"))
    assert _rows(bom.bill_of_materials(path=main)) == {("3002.dat", 4): 1}


def test_each_folder_is_listed_once_however_many_sibling_names_a_model_has(
    monkeypatch, tmp_path
):
    """Security review: each distinct sibling name listed the model's folder
    again, so a model of many missing `.ldr` names in a folder of many files
    cost names x files (8,000 names beside 300 files took 7 s; a 32 MiB model
    holds ~700,000 names, and the parts list has no timeout). The work saved
    is counted, not timed: the folders listed, in order."""
    for i in range(50):
        _write(tmp_path / f"f{i}.dat", "0 filler")
    _write(tmp_path / "Wheel Set" / "Hub.LDR", _line(16, "3002.dat"))
    names = [f"s{i}.ldr" for i in range(200)]
    main = _write(
        tmp_path / "main.ldr",
        *(_line(4, n) for n in names),
        _line(1, "wheel set/hub.ldr"),
        _line(2, "wheel set/hub.ldr"),
        *(_line(4, f"wheel set/none{i}.ldr") for i in range(20)),
    )

    listed = []
    real_iterdir = Path.iterdir

    def counting_iterdir(self):
        listed.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", counting_iterdir)
    result = bom.bill_of_materials(path=main)

    assert listed == [tmp_path, tmp_path / "Wheel Set"]
    # Positive control, same model: the sub-folder sibling is still found
    # case-insensitively and counted once per reference, in each colour, and
    # every name that is not there is a part.
    assert _rows(result) == {
        ("3002.dat", 1): 1,
        ("3002.dat", 2): 1,
        **{(n, 4): 1 for n in names},
        **{(f"wheel set/none{i}.ldr", 4): 1 for i in range(20)},
    }
