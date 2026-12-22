"""
Read-only queries over LDraw models and the LDraw library: bill of materials,
colour lookup, part search. No Blender involved; only the parts library, and
only for names - a BOM is still counted correctly without one.

The LDraw rules this module leans on (https://www.ldraw.org/article/218.html,
https://www.ldraw.org/article/47.html):

  - a type-1 line is `1 <colour> x y z a b c d e f g h i <file>`; the file
    name is everything after the 14th token and may contain spaces;
  - file names are case-insensitive and may use `\\` as the separator;
  - an MPD holds several files, each opened by `0 FILE <name>`; the first is
    the main model;
  - a META keyword is case-sensitive: "The keyword must be in all caps"
    (218.html, Line Type 0), so `0 File created by MLCad` is a comment;
  - colour 16 means "the colour of the line that referenced me"; 24 is the
    matching edge colour and is left as 24 in the rows, since it names no
    colour of its own.

A reference is a sub-model when an MPD section (or, for a model read from disk,
a sibling .ldr/.mpd file) carries that name; anything else is a part and is a
leaf - part files are never descended into.
"""

from __future__ import annotations

import errno
import io
import numbers
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

MAIN_COLOUR = 16
EDGE_COLOUR = 24

# The size limit is shared with the renderer: check_model_file applies it to
# the model, and to each file the importer finds beside it, before Blender
# reads any of them. Quantities are summed per sub-model and
# multiplied up, never expanded instance by instance, so nesting depth is the
# only thing that can grow without bound: 64 is far above any real model (the
# deepest OMR sets nest under 10) and far below Python's recursion limit.
MAX_MODEL_BYTES = 32 * 1024 * 1024
MAX_SUBMODEL_DEPTH = 64
MAX_SEARCH_RESULTS = 200

_MODEL_SUFFIXES = (".ldr", ".mpd")


class LDrawModelError(Exception):
    """The model (or the library) cannot be read as asked."""


class LDrawReferenceCycleError(LDrawModelError):
    """A sub-model references itself, directly or through other sub-models."""


class LDrawLibraryError(LDrawModelError):
    """The LDraw library, or the file needed from it, is not there."""


_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def _lines(text: str) -> list[str]:
    """The lines of `text` as a file opened in text mode reads them: ended by
    `\\n`, `\\r\\n` or `\\r` and nothing else. `str.splitlines()` also breaks
    at U+2028, form feed, `\\x1c` and five more, which the importer in Blender
    reads as characters inside a line.

    TypeError for bytes, by name: a file's `read_bytes()` handed over by
    mistake would otherwise match no line and read as a file with nothing in
    it (an LDConfig.ldr with no colours)."""
    return list(_iter_lines(text))


def _iter_lines(text: str) -> Iterator[str]:
    """`_lines(text)` one line at a time (the TypeError still at the call): a
    model is parsed line by line, so it never holds a copy of every line of a
    model at once, which for short lines cost many times the model's size."""
    if not isinstance(text, str):
        raise TypeError(
            f"LDraw text must be str, not {type(text).__name__}; decode the bytes first"
        )
    return _each_line(text)


def _each_line(text: str) -> Iterator[str]:
    start = 0
    for brk in _LINE_BREAK.finditer(text):
        yield text[start : brk.start()]
        start = brk.end()
    yield text[start:]


# How much of a token from the model a refusal quotes. A token is data from
# the model, and a refusal reaches the calling model as the tool's text: a
# megabyte-long name was a megabyte-long error. server.py cuts a caller's path
# to the same length.
_SHOWN = 200


def _clip(text: str) -> str:
    """`text`, cut to _SHOWN characters for a refusal."""
    return text if len(text) <= _SHOWN else text[:_SHOWN] + "..."


def _quote(text: str) -> str:
    """`repr(text)`, cut to _SHOWN characters for a refusal."""
    return repr(text) if len(text) <= _SHOWN else repr(text[:_SHOWN]) + "..."


def normalise_name(name: str) -> str:
    """LDraw file names compare case-insensitively, with either separator."""
    return name.strip().replace("\\", "/").lower()


# --------------------------------------------------------------------------
# the reference rule, shared with the renderer
# --------------------------------------------------------------------------
#
# A reference is data from the model, and the importer in Blender joins it onto
# each folder it searches, so `..`, an absolute path or `~` would reach any
# file the server can read. These two functions are the whole rule. The parts
# list calls them while it walks a model; blender_script.py imports this file
# and calls them on every file the importer looks up, so the two tools cannot
# follow different references. No real LDraw name needs any of the refused
# forms: library names are relative (`s\3001s01.dat`, `48\4-4cyli.dat`).


def check_reference(name: str) -> str:
    """The normalised name, or LDrawModelError when it could name a path
    outside the folder it is looked up in."""
    normal = normalise_name(name)
    segments = normal.split("/")
    if (
        any(seg in ("", ".", "..") for seg in segments)
        or segments[0].startswith("~")  # expanded to a home folder
        or ":" in segments[0]  # a drive, `c:`
    ):
        raise LDrawModelError(
            f"reference {_quote(normal)} leaves the model's directory; refusing to follow it"
        )
    return normal


def check_inside(found: Path, directory: Path, name: str) -> None:
    """LDrawModelError when `found`, a file in the model's `directory` (already
    resolved), is a link to somewhere outside it."""
    # realpath, not Path.resolve(): before Python 3.13 resolve() raises
    # RuntimeError on a symlink loop, which the server masks as a bug. A loop
    # left inside the folder is refused by the read that follows (ELOOP).
    if not Path(os.path.realpath(found)).is_relative_to(directory):
        raise LDrawModelError(
            f"reference {_quote(name)} resolves outside the model's directory; refusing to follow it"
        )


def check_model_file(path: Path) -> None:
    """LDrawModelError unless `path` is a regular file of at most
    MAX_MODEL_BYTES; OSError when it cannot be looked at.

    Every reader of a model, and of a file the importer finds in a model's
    folder, calls this before it opens the file: a device (`/dev/zero`) or a
    file past the limit was read whole, without bound, and a FIFO blocked the
    read forever. The renderer calls it before Blender starts, and
    blender_script.py on each file the importer finds beside the model.
    """
    _check_model_stat(os.stat(path), path)


def _check_model_stat(info: os.stat_result, path: Path) -> None:
    if not stat.S_ISREG(info.st_mode):
        raise LDrawModelError(f"{path} is not a regular file; refusing to read it")
    if info.st_size > MAX_MODEL_BYTES:
        raise LDrawModelError(
            f"{path} is {info.st_size} bytes; the limit for a model is {MAX_MODEL_BYTES}"
        )


# ASCII digits only: int() also reads `_` digit groups and every Unicode
# digit, so `1_6` and Arabic-Indic `١٦` were read as colour 16.
_DECIMAL_CODE = re.compile(r"[+-]?[0-9]+")
_HEX_CODE = re.compile(r"0x[0-9a-f]+")


def parse_colour_code(token: str) -> int:
    """A colour token: decimal code, or a direct colour `0x2RRGGBB`;
    ValueError for anything else."""
    text = token.strip().lower()
    if _HEX_CODE.fullmatch(text):
        return int(text, 16)
    if _DECIMAL_CODE.fullmatch(text):
        return int(text)
    raise ValueError("not a decimal colour code or 0x2RRGGBB")


def direct_colour_rgb(code: int) -> str | None:
    """`#RRGGBB` for a direct colour (0x2RRGGBB), else None."""
    if 0x2000000 <= code <= 0x2FFFFFF:
        return f"#{code & 0xFFFFFF:06X}"
    return None


# --------------------------------------------------------------------------
# model parsing
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Ref:
    colour: int
    name: str  # normalised
    line: int


def _split_sections(
    text: str, origin: str, *, from_file: bool = False
) -> tuple[str, dict[str, list[_Ref]]]:
    """Return (main section name, {section name: its type-1 references}).

    `from_file`: `text` was read from disk, so a refusal gives the line number
    and not what is on the line (SECURITY.md: no file content is returned)."""
    sections: dict[str, list[_Ref]] = {}
    main = normalise_name(origin)
    current: list[_Ref] | None = None
    in_data = False

    for lineno, raw in enumerate(_iter_lines(text), start=1):
        # The line type, its META keyword and the rest: never a token per
        # word, which for a long comment line cost many times the line.
        tokens = raw.split(None, 2)
        if not tokens:
            continue
        if tokens[0] == "0":
            # Exact case, not .upper(): the spec requires META keywords in
            # all caps, and `0 File ...` / `0 nofile ...` are comments that a
            # case-folding match turned into section boundaries.
            meta = tokens[1] if len(tokens) > 1 else ""
            if meta == "FILE" or meta == "!DATA":
                name = normalise_name(tokens[2]) if len(tokens) > 2 else ""
                if not name:
                    raise LDrawModelError(
                        f"{origin}:{lineno}: `0 {meta}` without a file name"
                    )
                in_data = meta == "!DATA"
                if in_data:
                    current = None
                    continue
                if name in sections:
                    raise LDrawModelError(
                        f"{origin}:{lineno}: sub-model {_quote(name)} is defined twice"
                    )
                if not sections:
                    main = name
                current = sections.setdefault(name, [])
            elif meta == "NOFILE":
                current, in_data = None, False
            continue
        if tokens[0] != "1" or in_data:
            continue
        parts = raw.split(None, 14)
        if len(parts) < 15:
            raise LDrawModelError(
                f"{origin}:{lineno}: type-1 line has {len(parts)} fields, needs 15"
            )
        try:
            colour = parse_colour_code(parts[1])
        except ValueError:
            shown = "colour" if from_file else f"colour {_quote(parts[1])}"
            raise LDrawModelError(
                f"{origin}:{lineno}: {shown} is neither a code nor 0x2RRGGBB"
            ) from None
        if current is None:
            if sections:
                # after `0 NOFILE`: belongs to no file
                raise LDrawModelError(
                    f"{origin}:{lineno}: part reference outside any `0 FILE` section"
                )
            current = sections.setdefault(main, [])
        current.append(_Ref(colour, normalise_name(parts[14]), lineno))

    if not sections:
        sections[main] = []
    return main, sections


def _read_model(path: Path) -> str:
    # The check by name gives the refusals their usual order (a missing file
    # is FileNotFoundError before anything is opened). It does not decide what
    # is read: the path can be swapped or grown between a stat and an open, so
    # the file is opened without waiting (a FIFO's open blocks until a writer
    # comes), checked again by its own fstat, and read to the limit and no
    # further.
    check_model_file(path)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with open(fd, "rb") as fh:
        _check_model_stat(os.fstat(fh.fileno()), path)
        data = fh.read(MAX_MODEL_BYTES + 1)
    if len(data) > MAX_MODEL_BYTES:  # grew between the fstat and the read
        raise LDrawModelError(
            f"{path} is over {MAX_MODEL_BYTES} bytes; the limit for a model is {MAX_MODEL_BYTES}"
        )
    # A text wrapper over the bytes, not bytes.decode(): the same newline
    # translation and the same decode error text as reading the file in text
    # mode, which is what this did before.
    try:
        return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig").read()
    except UnicodeDecodeError as exc:
        raise LDrawModelError(f"{path} is not UTF-8 text: {exc}") from exc


def _folder_listing(folder: Path) -> dict[str, Path]:
    """{lower-case name: entry} for one folder, the case-insensitive lookup
    ImportLDraw falls back to when a name is not there as written.

    A name is keyed on its bytes read as UTF-8, the encoding of the model text
    it is matched against, not as the locale decoded it: under an ASCII
    locale `łódź.ldr` was listed as surrogate escapes and never matched.

    Where names differ only in case (`Sub.ldr` beside `sub.ldr`), the one
    already in lower case wins, as the importer finds it first; else the
    lowest name, so the choice never follows the order the folder lists in."""
    listing: dict[str, Path] = {}
    if folder.is_dir():
        named = [
            (os.fsencode(child.name).decode("utf-8", "surrogateescape"), child)
            for child in folder.iterdir()
        ]
        named.sort(key=lambda entry: (entry[0] != entry[0].lower(), entry[0]))
        for name, child in named:
            listing.setdefault(name.lower(), child)
    return listing


def _cached_listing(
    cache: dict[Path, dict[str, Path]], folder: Path
) -> dict[str, Path]:
    listing = cache.get(folder)
    if listing is None:
        listing = cache[folder] = _folder_listing(folder)
    return listing


# A section's key: (the sibling file it is in, or None for the model's own
# sections; its name). A tuple, not one string: no `0 FILE` name can spell
# another file's key, as `file:sub.ldr#sub.ldr` did when the two were joined.
_Key = tuple[str | None, str]


def _section_name(key: _Key) -> str:
    """How a refusal names a section: its name, and the sibling file that
    holds it when that is not the file's own name."""
    file, name = key
    shown = name if file is None or file == name else f"{name} in {file}"
    return _clip(shown)


class _Model:
    """Sections of one model plus, for a model on disk, its sibling files."""

    def __init__(self, text: str, origin: str, directory: Path | None):
        if len(text.encode("utf-8")) > MAX_MODEL_BYTES:
            raise LDrawModelError(
                f"model text exceeds the {MAX_MODEL_BYTES}-byte limit for a model"
            )
        self.directory = directory.resolve() if directory else None
        self.main, own = _split_sections(text, origin, from_file=directory is not None)
        self.sections: dict[_Key, list[_Ref]] = {
            (None, name): refs for name, refs in own.items()
        }
        # {section: (its counts, its height, the child on its deepest path)}.
        # A section's height is how many sub-models nest below it (0 for one
        # that places only parts); where it is placed decides only how deep
        # that ends, so a memoised section is checked against the cap again.
        self._memo: dict[_Key, tuple[Counter, int, _Key | None]] = {}
        # {sibling name: its main section's key, or None if no such file}
        self._loaded_siblings: dict[str, _Key | None] = {}
        self._listings: dict[Path, dict[str, Path]] = {}

    def _listing(self, folder: Path) -> dict[str, Path]:
        """_folder_listing(folder), listed once per model. A model of N
        distinct sibling names listed the folder N times, so its cost grew
        with names x folder size."""
        return _cached_listing(self._listings, folder)

    def _sibling(self, name: str) -> _Key | None:
        """Section key for a sibling model file named `name`, loading it once.

        Only files inside the model's own directory tree are read: `name` has
        passed check_reference, and the file found must pass check_inside.
        """
        if self.directory is None or not name.endswith(_MODEL_SUFFIXES):
            return None
        if name in self._loaded_siblings:
            return self._loaded_siblings[name]
        found = self.directory
        for segment in name.split("/"):
            match = self._listing(found).get(segment)
            if match is None:
                self._loaded_siblings[name] = None
                return None
            found = match
        check_inside(found, self.directory, name)
        sub_main, sub_sections = _split_sections(
            _read_model(found), name, from_file=True
        )
        # The sibling's own MPD sections are keyed by its name, so they cannot
        # shadow (or be shadowed by) the referencing model's.
        for sec_name, refs in sub_sections.items():
            self.sections[(name, sec_name)] = refs
        key = (name, sub_main)
        self._loaded_siblings[name] = key
        return key

    def count(self) -> Counter:
        return self._count((None, self.main), [])

    def _resolve(self, name: str, scope: str | None) -> _Key | None:
        """The section `name` names from inside the file `scope` (None for
        the model's own), or None = part."""
        if (scope, name) in self.sections:
            return scope, name
        # Not a section of this file: the importer would look it up on disk.
        check_reference(name)
        return self._sibling(name)

    def _too_deep(self, path: list[_Key]) -> LDrawModelError:
        shown = " -> ".join(_section_name(key) for key in path[:4])
        return LDrawModelError(
            f"sub-models nest deeper than {MAX_SUBMODEL_DEPTH}: {shown} ..."
        )

    def _count(self, section: _Key, stack: list[_Key]) -> Counter:
        """{(part, colour): quantity} for one section, colour 16 left symbolic."""
        if section in stack:
            chain = " -> ".join(
                _section_name(key) for key in [*stack[stack.index(section) :], section]
            )
            raise LDrawReferenceCycleError(f"sub-model reference cycle: {chain}")
        if section in self._memo:
            counts, height, _ = self._memo[section]
            if len(stack) + height >= MAX_SUBMODEL_DEPTH:
                path = [*stack, section]
                while len(path) < 4 and self._memo[path[-1]][2] is not None:
                    path.append(self._memo[path[-1]][2])
                raise self._too_deep(path)
            return counts
        if len(stack) >= MAX_SUBMODEL_DEPTH:
            raise self._too_deep(stack)
        # Parts are tallied per line; a sub-model is counted once, at its first
        # placement, and its counts merged once per colour it is placed in. A
        # merge per placement made R placements of a K-part sub-model R x K.
        total: Counter = Counter()
        placed: dict[tuple[_Key, int], int] = {}
        children: dict[_Key, Counter] = {}
        height, deepest = 0, None
        for ref in self.sections[section]:
            target = self._resolve(ref.name, section[0])
            if target is None:
                total[(ref.name, ref.colour)] += 1
                continue
            if target not in children:
                children[target] = self._count(target, [*stack, section])
                below = self._memo[target][1] + 1
                if below > height:
                    height, deepest = below, target
            placed[(target, ref.colour)] = placed.get((target, ref.colour), 0) + 1
        for (target, placed_colour), times in placed.items():
            for (part, colour), qty in children[target].items():
                inherited = placed_colour if colour == MAIN_COLOUR else colour
                total[(part, inherited)] += qty * times
        self._memo[section] = (total, height, deepest)
        return total


# --------------------------------------------------------------------------
# library: colours and part headers
# --------------------------------------------------------------------------


def parse_ldconfig(text: str) -> dict[int, dict]:
    """`0 !COLOUR` lines of an LDConfig.ldr, keyed by code."""
    colours: dict[int, dict] = {}
    for lineno, raw in enumerate(_lines(text), start=1):
        tokens = raw.split()
        if len(tokens) < 3 or tokens[0] != "0" or tokens[1].upper() != "!COLOUR":
            continue
        # A colour's own fields end where its MATERIAL clause begins: the
        # clause has a VALUE, ALPHA and so on of its own, which describe the
        # glitter or speckle, not the colour.
        own = (
            tokens[: tokens.index("MATERIAL", 3)]
            if "MATERIAL" in tokens[3:]
            else tokens
        )
        fields = {}
        for key in ("CODE", "VALUE", "EDGE", "ALPHA", "LUMINANCE"):
            if key in own[3:]:
                idx = own.index(key, 3)
                if idx + 1 >= len(own):
                    raise LDrawLibraryError(
                        f"LDConfig.ldr:{lineno}: {key} has no value"
                    )
                fields[key] = own[idx + 1]
        if "CODE" not in fields or "VALUE" not in fields:
            raise LDrawLibraryError(
                f"LDConfig.ldr:{lineno}: !COLOUR without CODE and VALUE"
            )
        finish = next(
            (
                t
                for t in tokens[3:]
                if t
                in (
                    "CHROME",
                    "PEARLESCENT",
                    "RUBBER",
                    "MATTE_METALLIC",
                    "METAL",
                    "MATERIAL",
                )
            ),
            None,
        )
        numbers_in = {}
        for key in ("CODE", "ALPHA"):
            if key in fields:
                try:
                    numbers_in[key] = int(fields[key])
                except ValueError:
                    raise LDrawLibraryError(
                        f"LDConfig.ldr:{lineno}: {key} {fields[key]!r} is not an integer"
                    ) from None
        code = numbers_in["CODE"]
        colours[code] = {
            "code": code,
            "name": tokens[2],
            "rgb": fields["VALUE"].upper(),
            "edge": fields.get("EDGE", "").upper() or None,
            "alpha": numbers_in.get("ALPHA"),
            "finish": finish,
        }
    return colours


@lru_cache(maxsize=4)
def _colours_cached(config_path: str, mtime_ns: int, size: int) -> dict[int, dict]:
    try:
        text = Path(config_path).read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise LDrawLibraryError(f"{config_path} is not UTF-8 text: {exc}") from exc
    return parse_ldconfig(text)


def load_colours(library: Path) -> dict[int, dict]:
    config = library / "LDConfig.ldr"
    if not config.is_file():
        raise LDrawLibraryError(
            f"no LDConfig.ldr in the LDraw library at {library}; run `ldraw-mcp-setup`"
        )
    # (mtime, size), like the part-header cache below: a filesystem that keeps
    # mtimes to the second gives a file rewritten within that second its old
    # mtime, and on mtime alone the old table was served until the next tick.
    info = config.stat()
    cached = _colours_cached(str(config), info.st_mtime_ns, info.st_size)
    # A copy per call: the cached table is shared by every later call in the
    # process, and lookup_colour hands its entries to the caller. The values
    # are str, int or None, so copying each entry's dict copies all of it.
    return {code: dict(entry) for code, entry in cached.items()}


def _require_library(library: Path | None) -> Path:
    if library is None:
        raise LDrawLibraryError(
            "no LDraw library found (run `ldraw-mcp-setup` or set LDRAW_LIBRARY_PATH)"
        )
    return library


def _header_description(part_file: Path) -> str:
    """First line of a part file, without its leading `0`."""
    with part_file.open(encoding="utf-8-sig", errors="replace") as fh:
        first = fh.readline().strip()
    return first[1:].strip() if first.startswith("0") else first


# The library folders a model's reference is drawn from, parts first. The
# importer also looks in `p/` (blender_script.watch_file_lookups), so a model
# that names a primitive (`stud.dat`, `48/4-4cyli.dat`) directly gets it drawn;
# looking in `parts/` alone listed it as not in the library.
_PART_FOLDERS = ("parts", "p")


def part_description(library: Path, name: str) -> str | None:
    """Description of `parts/<name>`, else of `p/<name>`, or None when the
    library has neither. Names match in any case, as the importer finds them:
    `3001.dat` is `parts/3001.DAT` in a library made on Windows."""
    return _part_description(library, name, {})


def _part_description(
    library: Path, name: str, listings: dict[Path, dict[str, Path]]
) -> str | None:
    """part_description, with the folder listings a case-insensitive lookup
    makes kept in `listings` for the next part of the same parts list."""
    rel = normalise_name(name)
    segments = rel.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        return None
    for folder in _PART_FOLDERS:
        candidate = library / folder / rel
        try:
            found = candidate.is_file()
        except OSError as exc:
            # is_file() answers False for a missing file but raises for a name
            # the filesystem cannot hold (past NAME_MAX), which names no part
            # in any folder. Any other error is the library being unreadable,
            # not the part absent.
            if exc.errno != errno.ENAMETOOLONG:
                raise
            return None
        if not found:
            # Not there in lower case: the name in the case the library
            # stores it, segment by segment.
            candidate = library / folder
            for segment in segments:
                match = _cached_listing(listings, candidate).get(segment)
                if match is None:
                    break
                candidate = match
            else:
                found = candidate.is_file()
        if found:
            return _header_description(candidate)
    return None


# --------------------------------------------------------------------------
# the three queries
# --------------------------------------------------------------------------


def _colour_fields(code: int, colours: dict[int, dict] | None) -> dict:
    direct = direct_colour_rgb(code)
    if direct:
        return {"color_name": None, "color_rgb": direct, "color_known": True}
    if colours is None:
        return {"color_name": None, "color_rgb": None, "color_known": None}
    entry = colours.get(code)
    if entry is None:
        return {"color_name": None, "color_rgb": None, "color_known": False}
    return {"color_name": entry["name"], "color_rgb": entry["rgb"], "color_known": True}


def bill_of_materials(
    *,
    path: Path | None = None,
    text: str | None = None,
    library: Path | None = None,
) -> dict:
    """Part x colour x quantity rows for a model file or inline model text."""
    if (path is None) == (text is None):
        raise ValueError("give exactly one of `path` and `text`")
    if path is not None:
        model = _Model(_read_model(path), path.name, path.parent)
    else:
        # The text of a file as a client read it, which may have kept the
        # file's byte order mark: dropped as the utf-8-sig read of the same
        # file by path drops it, or the first line's `1` reads as `\ufeff1`.
        model = _Model((text or "").removeprefix("\ufeff"), "inline.ldr", None)
    counts = model.count()

    colours = load_colours(library) if library is not None else None
    # A description belongs to the part, not to the (part, colour) row: one
    # lookup per part, however many colours it comes in.
    descriptions: dict[str, str | None] = {}
    listings: dict[Path, dict[str, Path]] = {}
    rows = []
    for (part, code), qty in sorted(counts.items()):
        if library is not None and part not in descriptions:
            descriptions[part] = _part_description(library, part, listings)
        description = descriptions.get(part)
        rows.append(
            {
                "part": part,
                "description": description,
                "in_library": (description is not None)
                if library is not None
                else None,
                "color_code": code,
                **_colour_fields(code, colours),
                "quantity": qty,
            }
        )
    return {
        "model": model.main,
        "library": str(library) if library is not None else None,
        "rows": rows,
        "total_parts": sum(counts.values()),
        "unknown_color_codes": sorted(
            {r["color_code"] for r in rows if r["color_known"] is False}
        ),
        "parts_not_in_library": sorted(
            {r["part"] for r in rows if r["in_library"] is False}
        ),
    }


def _squash(name: str) -> str:
    return name.lower().replace("_", "").replace(" ", "").replace("-", "")


def lookup_colour(query: str, library: Path | None) -> dict:
    """Colours by code (`4`, `0x2FF8800`) or by name substring (`dark blue`)."""
    wanted = query.strip()
    if not wanted:
        raise ValueError("empty colour query; give a code or part of a name")
    colours = load_colours(_require_library(library))
    try:
        code = parse_colour_code(wanted)
    except ValueError:
        needle = _squash(wanted)
        if not needle:
            # Only `_`, `-` and spaces: "" is a substring of every name, so
            # this is the empty query, refused as one, not the whole table.
            raise ValueError(
                "empty colour query; give a code or part of a name"
            ) from None
        matches = [c for c in colours.values() if needle in _squash(c["name"])]
        matches.sort(key=lambda c: (_squash(c["name"]) != needle, c["code"]))
        return {"query": query, "by": "name", "matches": matches}
    direct = direct_colour_rgb(code)
    if direct:
        entry = {
            "code": code,
            "name": None,
            "rgb": direct,
            "edge": None,
            "alpha": None,
            "finish": None,
            "direct": True,
        }
        return {"query": query, "by": "code", "matches": [entry]}
    return {
        "query": query,
        "by": "code",
        "matches": [colours[code]] if code in colours else [],
    }


# {part file path: (mtime_ns, size, description)}. Keyed per FILE, not on the
# directory's mtime: a part rewritten in place under the same name (what
# `ldraw-mcp-setup --force` does) leaves the directory's mtime untouched, and
# this process outlives such an update. Every search stats every part (one
# scandir, ~24k entries) and re-reads only the headers that changed.
_HEADER_CACHE: dict[str, tuple[int, int, str]] = {}


# The errors `Path.is_file()` reads as "no file there" (pathlib's ignored
# errnos); part_description asks it about the same library.
_NO_FILE_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def _is_file(entry: os.DirEntry) -> bool:
    """`Path.is_file()` for a scandir entry, so the search and part_description
    agree on every entry. `DirEntry.is_file()` absorbs only a missing target,
    and raised for a symlink loop (ELOOP) or a link through a regular file
    (ENOTDIR), so one such entry among the parts made every search fail. Any
    other error (EACCES) is the library unreadable: raised, as
    part_description raises it, not an entry dropped from every result."""
    try:
        return entry.is_file()
    except OSError as exc:
        if exc.errno not in _NO_FILE_ERRNOS:
            raise
        return False


def _part_index(parts_dir: Path) -> list[tuple[str, str]]:
    entries = []
    with os.scandir(parts_dir) as listing:
        for entry in listing:
            if not entry.name.lower().endswith(".dat") or not _is_file(entry):
                continue
            stat = entry.stat()  # cached by is_file(): no second lookup
            cached = _HEADER_CACHE.get(entry.path)
            if cached is None or cached[:2] != (stat.st_mtime_ns, stat.st_size):
                cached = (
                    stat.st_mtime_ns,
                    stat.st_size,
                    _header_description(Path(entry.path)),
                )
                _HEADER_CACHE[entry.path] = cached
            entries.append((entry.name.lower(), cached[2]))
    return sorted(entries)


def shown_int(value: int) -> str:
    """An integer as a refusal shows it. str() of one past the interpreter's
    int-to-str limit (4300 digits by default) raises ValueError itself, and
    that error, naming neither the argument nor its bound, reached the caller
    in place of the refusal."""
    try:
        return str(value)
    except ValueError:
        return f"(an integer of over {sys.get_int_max_str_digits()} digits)"


def search_parts(query: str, library: Path | None, limit: int = 50) -> dict:
    """Parts whose header description (or file name) contains the query."""
    needle = " ".join(query.lower().split())
    if not needle:
        raise ValueError("empty part query; give one or more words from a description")
    # The type before the range: 2.5 is inside it and then cannot slice the
    # hits, and a string cannot be compared with it at all. ValueError, not
    # TypeError, like every refusal here: the server passes ValueError's text
    # to the caller and masks a TypeError as a bug.
    whole = isinstance(limit, numbers.Integral) and not isinstance(limit, bool)
    if not whole:
        raise ValueError(f"limit must be an integer, got {limit!r}")
    if not 1 <= limit <= MAX_SEARCH_RESULTS:
        raise ValueError(
            f"limit must be between 1 and {MAX_SEARCH_RESULTS}, got {shown_int(limit)}"
        )
    parts_dir = _require_library(library) / "parts"
    index = _part_index(parts_dir)
    hits = [
        {"part": name, "description": desc}
        for name, desc in index
        # descriptions pad numbers ("Brick  2 x  4"); compare on collapsed spaces
        if needle in name or needle in " ".join(desc.lower().split())
    ]
    return {
        "query": query,
        "total_matches": len(hits),
        "truncated": len(hits) > limit,
        "parts": hits[:limit],
    }
