"""
ldraw-mcp server — render and query LDraw models over MCP.

Tools:
  render_ldraw_file(path, ...)  -> PNG image of the model
  render_ldraw_text(ldr, ...)   -> PNG image of inline LDraw content
  check_renderer()              -> availability diagnostics
  bill_of_materials(path | ldr) -> part x colour x quantity rows
  lookup_color(query)           -> colour code <-> name / RGB (LDConfig.ldr)
  search_parts(query, limit)    -> parts by description substring

Run (stdio):
  ldraw-mcp
  python -m ldraw_mcp.server

Register with Claude Code:
  claude mcp add ldraw -- ldraw-mcp

Requirements (see README.md):
  - Blender on PATH (or LDRAW_MCP_BLENDER)
  - ImportLDraw addon installed in Blender
  - LDraw parts library at ~/.ldraw (or LDRAW_LIBRARY_PATH)
  Run `ldraw-mcp-setup` to install the library + addon.
"""

import argparse
import tempfile
import threading
from functools import wraps
from pathlib import Path
from typing import Any

import anyio

# mcp 2.x renamed FastMCP to MCPServer and removed mcp.server.fastmcp entirely.
# Same class, same decorator, same kwargs — a rename, not a rewrite. Image moved
# with it.
from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import __version__
from . import bom as ldraw_bom
from . import render as ldraw_render

# Without `version` MCPServer answers initialize with serverInfo.version = "".
# __version__ is read from the installed package metadata, so it cannot drift.
mcp = MCPServer("ldraw", version=__version__)

#: The exceptions a caller can do something about. Every one of them carries an
#: instruction rather than a diagnosis - install Blender, run the setup, fix the
#: path, fix the azimuth - which is why they have to arrive intact.
#: `LDrawRenderError` is the render stack refusing; `ValueError` is an argument
#: out of range or `float()` on an azimuth that is not a number.
#: `LDrawModelError` is the query tools refusing a model or a library: a
#: reference cycle, a malformed line, a library that is not installed.
#:
#: `OSError` is the whole family, not `FileNotFoundError` alone. Every OSError
#: these tools can raise is the filesystem answering about a path the caller
#: or the caller's configuration named: a model that is not there, is not
#: readable, is a directory, has a name the filesystem rejects; a
#: `LDRAW_MCP_BLENDER` that cannot be executed (#41). Listing members one at a
#: time is how PermissionError and IsADirectoryError stayed masked after
#: FileNotFoundError was added. A bug is a TypeError, an AttributeError, a
#: KeyError - none of them here, so they stay masked, which is what masking is
#: for.
_REFUSALS = (
    ldraw_render.LDrawRenderError,
    ldraw_bom.LDrawModelError,
    OSError,
    ValueError,
)


def _surfaces_refusals(tool):
    """Re-raise an anticipated refusal as ToolError so its text reaches the model.

    mcp 2.1 treats any exception out of a tool that is not a ToolError as a
    crash: it answers `Error executing tool <name>` and leaves the message in
    the server log, where the model that called the tool cannot read it. Under
    2.0 the text went through whatever the type was, which is why these tools
    could raise ordinary exceptions and nothing here had to say so. The pin is
    `mcp>=2,<3` with no lockfile, so a fresh install has been resolving 2.1
    and masking all of it.

    `render` keeps raising `LDrawRenderError` - it is usable without MCP, and
    `ldraw-mcp-setup` imports it - so the conversion happens here, once, at the
    boundary where MCP starts.
    """

    @wraps(tool)
    def surfaced(*args, **kwargs):
        try:
            return tool(*args, **kwargs)
        except _REFUSALS as exc:
            raise ToolError(str(exc)) from exc

    return surfaced


def _stops_on_cancel(tool):
    """Register `tool` as an MCP tool whose render stops when the client
    cancels the call; return `tool` itself, unchanged, for direct callers.

    MCPServer runs a sync tool in a worker thread that cancellation cannot
    reach: a cancelled render kept Blender running until it finished, up to
    the 600 s timeout. The registered tool is async. It still runs `tool` in a
    worker thread, with `render.STOP` set to an event that a sibling task sets
    when the call is cancelled, and waits for the worker, which then stops
    Blender and cleans up, before the cancellation goes on.
    """

    @wraps(tool)
    async def cancellable(**kwargs):
        stop = threading.Event()

        async def stop_when_cancelled():
            try:
                await anyio.sleep_forever()
            finally:
                stop.set()

        def outcome():
            # Raised here, an exception would leave the task group below
            # wrapped in an ExceptionGroup, which no refusal handler matches.
            try:
                return tool(**kwargs), None
            except Exception as exc:  # noqa: BLE001 - re-raised as is below
                return None, exc

        token = ldraw_render.STOP.set(stop)
        try:
            async with anyio.create_task_group() as tasks:
                tasks.start_soon(stop_when_cancelled)
                # Not abandoned on cancel: the worker is waited for.
                result, error = await anyio.to_thread.run_sync(outcome)
                tasks.cancel_scope.cancel()
        finally:
            ldraw_render.STOP.reset(token)
        if error is not None:
            raise error
        return result

    mcp.tool()(cancellable)
    return tool


_NO_ADDON = (
    "NOT FOUND in Blender's usual folders (run ldraw-mcp-setup; a render still "
    "works if Blender loads it from somewhere else)"
)


@mcp.tool()
@_surfaces_refusals
def check_renderer() -> str:
    """Report whether the LDraw rendering stack is available and why not."""

    # A lookup refuses an override that names nothing (LDrawRenderError), and
    # on Python 3.11-3.13 the filesystem refuses one it cannot look at
    # (OSError: a name past NAME_MAX, a folder it may not enter). Here that
    # refusal IS the diagnosis, so it is reported on its piece's line rather
    # than raised: raising showed only the first broken piece, and hid whether
    # the other was found.
    def look(lookup, *args):
        try:
            return lookup(*args), None
        except (ldraw_render.LDrawRenderError, OSError) as exc:
            return None, f"REFUSED: {exc}"

    blender, no_blender = look(ldraw_render.find_blender)
    library, no_library = look(ldraw_render.ldraw_library_dir)
    addon, no_addon = look(ldraw_render.find_addon, blender)
    refused = no_blender or no_library or no_addon
    # is_available() repeats the first two lookups, so it would raise the
    # refusal. It does not ask about the add-on (see find_addon).
    available = not refused and ldraw_render.is_available() and addon is not None
    verdict = f"available: {available}"
    # The switch turns rendering off whatever the lines above say, and is on
    # none of them: without it named here, every piece found sat beside
    # `available: False` with no reason given.
    if ldraw_render._disabled():
        verdict += " (rendering is disabled by LDRAW_MCP_DISABLE=1; unset it to render)"
    lines = [
        f"blender: {no_blender or blender or 'NOT FOUND (install Blender or set LDRAW_MCP_BLENDER)'}",
        f"ldraw library: {no_library or library or 'NOT FOUND (run ldraw-mcp-setup or set LDRAW_LIBRARY_PATH)'}",
        f"importldraw addon: {no_addon or addon or _NO_ADDON}",
        verdict,
    ]
    return "\n".join(lines)


def _existing_path(path: str) -> Path:
    """The caller's model path, expanded, or a refusal that names it."""
    # expanduser raises RuntimeError for an unknown ~user, and exists() raises
    # OSError for a name the filesystem rejects (e.g. ENAMETOOLONG). Both are the
    # caller's path being unusable, so they refuse like a missing file does.
    try:
        p = Path(path).expanduser()
        exists = p.exists()
    except (RuntimeError, OSError) as exc:
        raise ValueError(
            f"unusable LDraw path {path[:200]!r}: {getattr(exc, 'strerror', None) or exc}"
        ) from exc
    if not exists:
        raise FileNotFoundError(f"no such LDraw file: {p}")
    return p


#: The picture, plus a text block when part of the model is not in it.
Rendered = list[Image | str]


def _missing_files_warning(missing: tuple[str, ...]) -> str:
    return (
        f"WARNING: {len(missing)} file(s) the model references could not be found "
        "in the LDraw library and are missing from this picture: "
        f"{', '.join(missing)}. Check the names; search_parts finds a part "
        "number by its description."
    )


def _parse_azimuths(azimuths: str) -> list[float]:
    """Each comma-separated azimuth as a float, or a ValueError naming the one
    that is not a number. float()'s own message (`could not convert string to
    float: ''`) named neither the argument nor what it should hold."""
    parsed = []
    for text in azimuths.split(","):
        try:
            parsed.append(float(text))
        except ValueError:
            raise ValueError(
                f"azimuth {text[:200]!r} is not a number of degrees; give "
                "azimuths as comma-separated degrees, e.g. '-60,120'"
            ) from None
    return parsed


def _render(ldr_path: str, azimuths: str, resolution: int, samples: int) -> Rendered:
    """The image alone when every referenced file was found; otherwise the
    image and a warning naming the files the importer dropped. A partial
    picture is still returned: it is the model as far as the library has it."""
    azims = _parse_azimuths(azimuths)
    with tempfile.TemporaryDirectory() as td:
        out = str(Path(td) / "render.png")
        result = ldraw_render.render_ldraw_report(
            ldr_path, out, azimuths=azims, resolution=resolution, samples=samples
        )
        content: Rendered = [Image(data=Path(out).read_bytes(), format="png")]
    if result.missing_files:
        content.append(_missing_files_warning(result.missing_files))
    return content


@_stops_on_cancel
@_surfaces_refusals
def render_ldraw_file(
    path: str,
    azimuths: str = "-60,120",
    resolution: int = 640,
    samples: int = 24,
) -> Rendered:
    """Render an LDraw model file (.ldr/.mpd/.dat) to a PNG image.

    Views are rendered at each comma-separated azimuth (degrees) and
    stitched side by side. Higher samples = cleaner but slower.
    Bounds: resolution 32..2048 px per view, samples 1..1024, 1..8 azimuths,
    and resolution^2 x samples x views at most 2**27.
    A referenced file the LDraw library lacks is left out of the picture and
    named in a text block after the image.
    """
    return _render(str(_existing_path(path)), azimuths, resolution, samples)


@_stops_on_cancel
@_surfaces_refusals
def render_ldraw_text(
    ldr: str,
    azimuths: str = "-60,120",
    resolution: int = 640,
    samples: int = 24,
) -> Rendered:
    """Render inline LDraw content (the text of a .ldr file) to a PNG.

    Useful for quick experiments without writing a file first. Same bounds
    as render_ldraw_file.
    """
    # The directory owns the file from before it exists, so a write that
    # fails (a lone surrogate cannot be encoded) removes it too. A file made
    # first and cleaned up in a later `finally` leaked in exactly that case.
    # UTF-8, not the locale's encoding: every reader of a model here
    # (bom._read_model, run by Blender's reference rule too) reads UTF-8, and
    # a non-UTF-8 locale refused any model with a non-ASCII character.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "model.ldr"
        tmp.write_text(ldr, encoding="utf-8")
        return _render(str(tmp), azimuths, resolution, samples)


@mcp.tool()
@_surfaces_refusals
def bill_of_materials(path: str = "", ldr: str = "") -> dict[str, Any]:
    """Bill of materials for an LDraw model: part x colour x quantity rows.

    Give `path` (a .ldr/.mpd file) or `ldr` (inline LDraw text), not both. MPD
    sub-models are expanded with their multiplicity, and colour 16 inherits the
    colour of the line that referenced the sub-model. Part descriptions and
    colour names come from the LDraw library when one is installed; without it
    the counts are the same and those fields are null. A colour code that
    LDConfig.ldr does not define is listed in `unknown_color_codes`, and a part
    the library lacks in `parts_not_in_library`.
    """
    if bool(path) == bool(ldr):
        raise ValueError("give exactly one of `path` and `ldr`")
    library = ldraw_render.ldraw_library_dir()
    if path:
        p = _existing_path(path)
        if not p.is_file():
            raise ValueError(f"not a file: {p}")
        return ldraw_bom.bill_of_materials(path=p, library=library)
    return ldraw_bom.bill_of_materials(text=ldr, library=library)


@mcp.tool()
@_surfaces_refusals
def lookup_color(query: str) -> dict[str, Any]:
    """Look up LDraw colours in the library's LDConfig.ldr.

    `query` is a colour code (`4`, or a direct colour `0x2FF8800`) or part of a
    name (`dark blue`, `Trans_Red`). Returns code, name, RGB, edge colour, alpha
    and finish for each match; an unknown code returns no matches.
    """
    return ldraw_bom.lookup_colour(query, ldraw_render.ldraw_library_dir())


@mcp.tool()
@_surfaces_refusals
def search_parts(query: str, limit: int = 50) -> dict[str, Any]:
    """Search the LDraw library's parts by description or file-name substring.

    Case-insensitive, runs of spaces collapsed (`brick 2 x 4` matches the
    header `Brick  2 x  4`). Returns at most `limit` parts (max 200) plus the
    total number of matches.
    """
    return ldraw_bom.search_parts(query, ldraw_render.ldraw_library_dir(), limit)


def main() -> None:
    # Parsed before the server starts: unparsed, `--help` printed nothing and
    # started the stdio server (which waits on a terminal for JSON-RPC), and a
    # mistyped flag was ignored with exit 0.
    argparse.ArgumentParser(
        prog="ldraw-mcp",
        description="Run the ldraw MCP server over stdio. It takes no options; "
        "configure it with LDRAW_MCP_BLENDER, LDRAW_LIBRARY_PATH and "
        "LDRAW_MCP_DISABLE.",
    ).parse_args()
    mcp.run()


if __name__ == "__main__":
    main()
