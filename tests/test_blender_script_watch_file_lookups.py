"""`blender_script.watch_file_lookups`: what the importer could not find, and what it may not follow.

No in-process test called it, so all 60 of its mutants had no test in the
nightly run (#40): it runs only inside Blender, where it replaces ImportLDraw's
`FileSystem.locate`. The Blender tests (`test_missing_parts_reported.py`,
`test_reference_rule_is_shared.py`) drive it for real where Blender is
installed; these drive the same hook against a fake importer module, with
real files and a real symlink under `tmp_path`.

The fake `locate` records each call and answers from a table: a path for a
file it "finds", None for one it does not.
"""

import sys
import types

import blender_fake
import pytest

ADDON = "io_scene_importldraw"
LOADER = ADDON + ".loadldraw.loadldraw"
UNKNOWN_VERSION = (
    "ImportLDraw has no {}.FileSystem.locate to watch; this add-on version is "
    "not one ldraw-mcp knows how to check for missing parts"
)


@pytest.fixture
def script(monkeypatch):
    return blender_fake.load(monkeypatch)


class _Importer:
    """ImportLDraw's loader module, as far as the hook touches it."""

    def __init__(self, monkeypatch, found, addon=ADDON):
        self.calls, self.found = [], found
        importer = self

        class FileSystem:
            @staticmethod
            def locate(filename, rootPath=None):
                importer.calls.append((filename, rootPath))
                return importer.found.get(filename)

        self.FileSystem, self.original = FileSystem, FileSystem.locate
        loader = types.ModuleType(addon + ".loadldraw.loadldraw")
        loader.FileSystem = FileSystem
        monkeypatch.setitem(sys.modules, addon + ".loadldraw.loadldraw", loader)
        self.addon = types.ModuleType(addon)

    def locate(self, filename, rootPath=None):
        # How the importer calls it: through the class attribute.
        return self.FileSystem.locate(filename, rootPath)


LINK_REFUSED = (
    "reference 'link.ldr' resolves outside the model's directory; refusing to follow it"
)


def _library(model_dir):
    """The library the fixture lays out beside the model's folder."""
    return str(model_dir.parent / "ldraw")


@pytest.fixture
def model_dir(tmp_path):
    d = tmp_path / "model"
    d.mkdir()
    (d / "sub.ldr").write_text("0 sub\n")
    (tmp_path / "secret.ldr").write_text("0 secret\n")
    (d / "link.ldr").symlink_to(tmp_path / "secret.ldr")
    lib = tmp_path / "ldraw" / "parts"
    lib.mkdir(parents=True)
    (lib / "3001.dat").write_text("0 brick\n")
    # A library file may be a link anywhere: only the model's folder is checked.
    (lib / "3003.dat").symlink_to(tmp_path / "secret.ldr")
    return d


def test_found_files_come_back_and_each_missing_one_is_listed_once_in_order(
    monkeypatch, script, model_dir
):
    lib = model_dir.parent / "ldraw" / "parts"
    imp = _Importer(
        monkeypatch,
        {
            "3001.dat": str(lib / "3001.dat"),
            "3003.dat": str(lib / "3003.dat"),
            "sub.ldr": str(model_dir / "sub.ldr"),
        },
    )
    missing, refused = script.watch_file_lookups(
        imp.addon, str(model_dir), _library(model_dir)
    )
    assert imp.FileSystem.locate is not imp.original

    assert imp.locate("3001.dat", "/lib/") == str(lib / "3001.dat")
    assert imp.locate("9999.dat", "/lib/") is None
    assert imp.locate("sub.ldr") == str(model_dir / "sub.ldr")
    assert imp.locate("3003.dat") == str(lib / "3003.dat")
    assert imp.locate("8888.dat") is None
    assert imp.locate("9999.dat") is None

    # The lists returned are the ones the hook fills in as the import runs.
    assert missing == ["9999.dat", "8888.dat"]
    assert refused == []
    # Each lookup reached the importer's own, with both of its arguments.
    assert imp.calls == [
        ("3001.dat", "/lib/"),
        ("9999.dat", "/lib/"),
        ("sub.ldr", None),
        ("3003.dat", None),
        ("8888.dat", None),
        ("9999.dat", None),
    ]


def test_a_refused_name_is_not_looked_up_and_each_refusal_is_listed_once(
    monkeypatch, script, model_dir
):
    imp = _Importer(monkeypatch, {"sub.ldr": str(model_dir / "sub.ldr")})
    missing, refused = script.watch_file_lookups(
        imp.addon, str(model_dir), _library(model_dir)
    )

    assert imp.locate("..\\secret.ldr") is None
    assert imp.locate("..\\secret.ldr") is None
    assert imp.locate("/etc/passwd") is None
    # Positive control: an allowed name in the same run is looked up and found.
    assert imp.locate("sub.ldr") == str(model_dir / "sub.ldr")

    assert refused == [
        "reference '../secret.ldr' leaves the model's directory; refusing to follow it",
        "reference '/etc/passwd' leaves the model's directory; refusing to follow it",
    ]
    assert missing == []  # refused is not "missing"
    assert imp.calls == [("sub.ldr", None)]


def test_a_link_in_the_models_folder_to_outside_it_is_refused_by_its_name(
    monkeypatch, script, model_dir
):
    imp = _Importer(
        monkeypatch,
        {
            "LINK.LDR": str(model_dir / "link.ldr"),
            "sub.ldr": str(model_dir / "sub.ldr"),
        },
    )
    missing, refused = script.watch_file_lookups(
        imp.addon, str(model_dir), _library(model_dir)
    )

    assert imp.locate("LINK.LDR") is None
    assert refused == [
        "reference 'link.ldr' resolves outside the model's directory; refusing to follow it"
    ]
    # Control: a plain file beside it is followed.
    assert imp.locate("sub.ldr") == str(model_dir / "sub.ldr")
    assert missing == []
    assert len(refused) == 1


def test_a_relative_model_folder_is_the_same_folder(monkeypatch, script, model_dir):
    monkeypatch.chdir(model_dir.parent)
    imp = _Importer(
        monkeypatch,
        {
            "link.ldr": str(model_dir / "link.ldr"),
            "sub.ldr": str(model_dir / "sub.ldr"),
        },
    )
    _, refused = script.watch_file_lookups(imp.addon, "model", "ldraw")
    assert imp.locate("link.ldr") is None
    assert imp.locate("sub.ldr") == str(model_dir / "sub.ldr")
    assert refused == [
        "reference 'link.ldr' resolves outside the model's directory; refusing to follow it"
    ]


def test_the_other_addon_name_is_watched_through_its_own_loader(
    monkeypatch, script, model_dir
):
    imp = _Importer(monkeypatch, {}, addon="importldraw")
    missing, _ = script.watch_file_lookups(
        imp.addon, str(model_dir), _library(model_dir)
    )
    assert imp.locate("9999.dat") is None
    assert missing == ["9999.dat"]


@pytest.mark.parametrize("shape", ["no loader", "no FileSystem", "no locate"])
def test_an_importer_without_locate_is_refused_and_one_with_it_is_watched(
    monkeypatch, script, model_dir, shape
):
    loader = types.ModuleType(LOADER)
    if shape == "no FileSystem":
        monkeypatch.setitem(sys.modules, LOADER, loader)
    elif shape == "no locate":
        loader.FileSystem = type("FileSystem", (), {})
        monkeypatch.setitem(sys.modules, LOADER, loader)
    else:
        monkeypatch.delitem(sys.modules, LOADER, raising=False)

    with pytest.raises(RuntimeError) as info:
        script.watch_file_lookups(
            types.ModuleType(ADDON), str(model_dir), _library(model_dir)
        )
    assert str(info.value) == UNKNOWN_VERSION.format(LOADER)

    # Positive control, same test: the version the hook knows is watched.
    imp = _Importer(monkeypatch, {})
    missing, refused = script.watch_file_lookups(
        imp.addon, str(model_dir), _library(model_dir)
    )
    assert imp.locate("9999.dat") is None
    assert (missing, refused) == (["9999.dat"], [])


def test_a_fifo_or_an_oversized_file_beside_the_model_is_refused_unread(
    monkeypatch, script, model_dir
):
    """The importer reads what `locate` finds whole: a FIFO in the model's
    folder blocked Blender until the timeout, and a file past the model limit
    was read without bound. Both are refused by the rule the parts list uses."""
    import os

    os.mkfifo(model_dir / "pipe.dat")
    limit = script.ldraw_bom.MAX_MODEL_BYTES
    with open(model_dir / "huge.dat", "wb") as fh:
        fh.truncate(limit + 1)
    with open(model_dir / "edge.dat", "wb") as fh:
        fh.truncate(limit)
    imp = _Importer(
        monkeypatch,
        {
            name: str(model_dir / name)
            for name in ("pipe.dat", "huge.dat", "edge.dat", "sub.ldr")
        },
    )
    missing, refused = script.watch_file_lookups(
        imp.addon, str(model_dir), _library(model_dir)
    )

    assert imp.locate("pipe.dat") is None
    assert imp.locate("huge.dat") is None
    assert refused == [
        f"{model_dir / 'pipe.dat'} is not a regular file; refusing to read it",
        f"{model_dir / 'huge.dat'} is {limit + 1} bytes; the limit for a model is {limit}",
    ]
    # Positive control: a file of exactly the limit and an ordinary sub-model
    # in the same folder are followed.
    assert imp.locate("edge.dat") == str(model_dir / "edge.dat")
    assert imp.locate("sub.ldr") == str(model_dir / "sub.ldr")
    assert missing == []
    assert len(refused) == 2


def test_a_library_inside_the_models_folder_is_the_library_not_the_folder(
    monkeypatch, script, tmp_path
):
    """A model in `~`, the library at `~/.ldraw` (a link to where it really
    is): a part found in the library is under the model's folder too, and was
    checked as a file beside the model, so it "resolved outside the model's
    directory", and a part read out of the zipped unofficial library raised
    NotADirectoryError out of the hook. Library files are not checked."""
    home = tmp_path / "home"
    store = tmp_path / "store"
    (store / "parts").mkdir(parents=True)
    (store / "parts" / "3001.dat").write_text("0 brick\n")
    (store / "ldrawunf.zip").write_bytes(b"PK\x05\x06" + bytes(18))
    home.mkdir()
    (home / ".ldraw").symlink_to(store)
    (home / "sub.ldr").write_text("0 sub\n")
    (tmp_path / "secret.ldr").write_text("0 secret\n")
    (home / "link.ldr").symlink_to(tmp_path / "secret.ldr")
    lib = home / ".ldraw"
    found = {
        "3001.dat": str(lib / "parts" / "3001.dat"),
        "u.dat": str(lib / "ldrawunf.zip" / "parts" / "u.dat"),
        "sub.ldr": str(home / "sub.ldr"),
        "link.ldr": str(home / "link.ldr"),
    }
    # The importer expands `~` in the library path it is given; so does the hook.
    monkeypatch.setenv("HOME", str(home))
    for library in (str(lib), "~/.ldraw"):
        imp = _Importer(monkeypatch, found)
        missing, refused = script.watch_file_lookups(imp.addon, str(home), library)

        assert imp.locate("3001.dat", "/lib/") == found["3001.dat"]
        assert imp.locate("u.dat", "/lib/") == found["u.dat"]
        # Control, same run: beside the model, outside the library, the rule
        # still holds.
        assert imp.locate("sub.ldr") == found["sub.ldr"]
        assert imp.locate("link.ldr") is None
        assert refused == [LINK_REFUSED]
        assert missing == []


@pytest.mark.parametrize("where", ["models", "."], ids=["in-models", "library-root"])
def test_a_model_inside_the_library_keeps_the_rule_for_its_own_folder(
    monkeypatch, script, tmp_path, where
):
    """The other way round, a model saved in the library (its `models/`
    folder, or the library itself), is its own folder first: a link beside it
    that leads out is refused as before, and an ordinary file is followed."""
    lib = tmp_path / "ldraw"
    folder = lib / where
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "sub.ldr").write_text("0 sub\n")
    (tmp_path / "secret.ldr").write_text("0 secret\n")
    (folder / "link.ldr").symlink_to(tmp_path / "secret.ldr")
    imp = _Importer(
        monkeypatch,
        {"sub.ldr": str(folder / "sub.ldr"), "link.ldr": str(folder / "link.ldr")},
    )
    missing, refused = script.watch_file_lookups(imp.addon, str(folder), str(lib))

    assert imp.locate("link.ldr") is None
    assert imp.locate("sub.ldr") == str(folder / "sub.ldr")
    assert refused == [LINK_REFUSED]
    assert missing == []
