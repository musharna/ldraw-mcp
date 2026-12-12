# Benchmark: ldraw-mcp and the tools it overlaps with

ldraw-mcp does two jobs: it renders LDraw models with Blender, and it answers
three read-only queries without Blender (a bill of materials, a colour lookup,
a part search). This page compares the second job against the closest tools
that can be installed and run offline. Rendering was not compared; see
[Not run](#not-run) for why.

Reproduce every table below with one command (first run: under a minute,
mostly the 53 MB library download):

```bash
python3 bench/run.py            # print the tables
python3 bench/run.py --check    # exit 1 if the correctness tables below differ from a fresh run
python3 bench/run.py --write    # rewrite the tables in this file
```

It needs `uv` and network access for the first setup only. The scripts are in
[`bench/`](../bench); the known answers are in
[`bench/cases.json`](../bench/cases.json).

## What was compared

| tool | version | what it is | how it was called |
|---|---|---|---|
| [ldraw-mcp](https://pypi.org/project/ldraw-mcp/) (this repo) | 0.4.0, working tree | MCP server: render, BOM, colour, part search | `ldraw_mcp.bom` functions behind the MCP tools; the server itself over stdio for one call |
| [pyldraw3](https://pypi.org/project/pyldraw3/) | 1.7.0 (Aug 2026) | Python library + CLI: parse, validate, BOM, part catalog, instructions; renders through LDView or LeoCAD | `load_model` + `Model.bill_of_materials`, `Parts.catalog.search`, `colour_from_str` / `resolve_colour` / `colours_by_name` |
| [brickscape](https://pypi.org/project/brickscape/) | 0.1.4 (Dec 2026) | MCP server for designing LEGO builds from a JSON plan; reads .ldr/.mpd/.io; depends on ldraw-mcp for rendering | `io.export.parts_list` (what its `parts_list` tool runs), its `search_parts` tool function, `plan.colours` + `catalog.rgb`; the server itself over stdio |
| [pyldraw](https://pypi.org/project/pyldraw/) | 0.8.2 (2019) | the original Python LDraw package | `ldr2inv` (its inventory tool), `Parts.colours_by_code` / `colours_by_name` |

Each tool runs in its own virtualenv: pyldraw and pyldraw3 both install a
top-level `ldraw` package, and pyldraw only runs on Python 3.9.

**Inputs.** Nine small models written for this benchmark (`c01`–`c09`), each
testing one rule of the [LDraw file format](https://www.ldraw.org/article/218.html)
or the [MPD spec](https://www.ldraw.org/article/47.html); the two sample models
LDraw ships in its own library (`car.ldr`, `pyramid.ldr`); and one generated
25,000-part MPD whose answer follows from how it is built. The LDraw library
is Ubuntu's `ldraw-parts` 2303 package (LDraw.org update 2023-03, 16,882
parts), pinned by SHA-256. pyldraw and pyldraw3 also need a `parts.lst` index,
which the LDraw library does not include; pyldraw's `mklist` port builds it
from the part headers every tool reads.

**Known answers.** A row is part × colour × quantity. The answer for each
spec case is stated next to it, with the rule it follows. The public models'
answer is their own type-1 lines; `car.ldr`'s per-part counts also match the
inventory pyldraw ships with its tests (61 parts, 26 lines), which was written
independently of this repo.

**Scoring.** ✓ the output matches the known answer. ◐ the counts are right but
something the case asks for is missing: pyldraw's `ldr2inv` prints only
description and count, so it can never show colours; a tool that counts an
unknown colour but does not say it is unknown also gets ◐. ✗ wrong or crashed.
– the tool has no such feature. The adapters only change the shape of an
answer (a CSV, a dataclass, a text block) into rows. They never correct a
count, and a part listed on two rows counts as wrong.

**Offline and sandboxed.** Every tool process starts with a guard
([`bench/netguard/sitecustomize.py`](../bench/netguard/sitecustomize.py)) that
refuses and logs every outbound connection. HOME, the XDG folders and each
tool's data folder point at a fresh temporary directory. brickscape's MCP
tools refuse to run until `brickscape setup` has downloaded Rebrickable and
LDCad data (about 150 MB); the benchmark gives it header-only stand-ins for
those files instead. The counts don't use them, but brickscape's part-search
order and its availability and price columns do, so brickscape's search ranks
below show its order with no catalog data. Before each run, a self-test checks
that the scorer fails a wrong answer and that the guard refuses a connection
which goes out when the guard is off.

## Results

<!-- bench:results:begin -->
#### Bill of materials: correctness against the known answer

| case | ldraw-mcp | pyldraw3 | brickscape | pyldraw |
|---|---|---|---|---|
| `c01_flat` one line, one part | ✓ | ✓ | ✓ | ◐ counts right; no part numbers or colours in its output |
| `c02_mpd_multiplicity` MPD: a sub-model placed twice counts twice; colour 16 takes the placing line's colour | ✓ | ✓ | ✓ | ✗ by description: Brick 1 x 2/* 1 (want 2); Brick 2 x 4/* 2 (want 3) |
| `c03_mpd_nested` multiplicity multiplies through nesting (2 x 3); 16 inherits through two levels | ✓ | ✓ | ✓ | ✗ by description: Brick 1 x 2/* 1 (want 2); Brick 2 x 4/* 1 (want 6) |
| `c04_direct_colour` 0x2RRGGBB is a colour in its own right, and colour 16 inherits it | ✓ | ✓ | ✗ 3001/#FF8800 0 (want 2); 3001/16 2 (want 0) | ◐ counts right; no part numbers or colours in its output |
| `c05_names` file names are case-insensitive; a sub-model name may contain spaces | ✓ | ✓ | ✓ | ✗ AttributeError: 'PartError' object has no attribute 'message' |
| `c06_sibling` a referenced .ldr in the model's folder is a sub-model, as LDraw editors resolve it | ✓ | ✗ 3001/1 0 (want 1); 3001/4 0 (want 1); 3004/15 0 (want 2) +2 more | ✗ 3001/1 0 (want 1); 3001/4 0 (want 1); 3004/15 0 (want 2) | ✗ 3001/1 0 (want 1); 3001/4 0 (want 1); 3004/15 0 (want 2) |
| `c07_cycle` a reference cycle has no finite parts list: the tool must say so (error or diagnostic), not return counts silently | ✓ reports the cycle | ✓ reports the cycle; also returns partial counts | ✗ no cycle reported; returned 16 parts | ✗ no cycle reported; returned 1 part |
| `c08_missing_part` a part the library lacks is still a part of the model: count it and name it | ✓ counted and named the missing part | ✓ counted and named the missing part | ✗ 99999zz/4 0 (want 1) | ✗ by description: None/* 0 (want 1) |
| `c09_unknown_colour` a colour LDConfig.ldr does not define is still that colour: count it and name it | ✓ counted and named the unknown colour | ✓ counted and named the unknown colour | ◐ counted; unknown colour not named | ◐ counted; unknown colour not named |
| `p01_car` LDraw's own sample model (flat, 61 parts) | ✓ | ✓ | ✓ | ◐ counts right; no part numbers or colours in its output |
| `p02_pyramid` LDraw's own sample model (flat, 13 parts) | ✓ | ✓ | ✓ | ◐ counts right; no part numbers or colours in its output |
| `s01_large_mpd` generated: 100 sub-models x 5 placements x 50 parts = 25,000 parts; answer by construction (bench/run.py, make_large_mpd) | ✓ | ✓ | ✓ | ✗ by description: Brick 1 x 1/* 1000 (want 5000); Brick 1 x 2/* 1000 (want 5000); Brick 2 x 2/* 1000 (want 5000) +2 more |
| **pass / partial / fail** | **12 / 0 / 0** | **11 / 0 / 1** | **7 / 1 / 4** | **0 / 5 / 7** |

#### Names on the rows (c01, library present)

| check | ldraw-mcp | pyldraw3 | brickscape | pyldraw |
|---|---|---|---|---|
| part description and colour name | ✓ | ✓ | ✓ | ◐ descriptions only, no colour names |

#### Colour lookup

| query | ldraw-mcp | pyldraw3 | brickscape | pyldraw |
|---|---|---|---|---|
| `4` by code | ✓ | ✓ | ✓ | ✓ |
| `Dark_Blue` by exact LDConfig name | ✓ 5 matches | ✓ | ✓ | ✓ |
| `dark blue` by name as a person types it | ✓ 5 matches | ✗ no match | ✓ | ✗ no match |
| `blue` by part of a name: must include Blue and Dark_Blue | ✓ 26 matches | ✗ no match | ✗ matched [1] | ✗ no match |
| `0x2FF8800` a direct colour | ✓ | ✓ | ✗ no match | ✗ no match |
| `9999` a code LDConfig.ldr does not define: no match, no crash | ✓ no match | ✓ no match | ✓ no match | ✓ no match |

#### Part search (target in the first 50 results)

| query | ldraw-mcp | pyldraw3 | brickscape | pyldraw |
|---|---|---|---|---|
| `brick 2 x 4` → 3001 (description words in order) | ✓ #29 of 208 | ✓ #1 of 1958 | ✓ #44 of 456 | – no part search in pyldraw 0.8.2 |
| `Brick  2 x  4` → 3001 (description exactly as the header pads it) | ✓ #29 of 208 | ✓ #1 of 1958 | ✓ #44 of 456 | – no part search in pyldraw 0.8.2 |
| `2 x 4 brick` → 3001 (same words, different order) | ✗ not found (0 matches) | ✗ not in the first 50 of 1958 | ✓ #44 of 456 | – no part search in pyldraw 0.8.2 |
| `3001` → 3001 (by part number) | ✓ #1 of 32 | ✓ #1 of 40 | ✗ not found (0 matches) | – no part search in pyldraw 0.8.2 |
| `headlight` → 4070 (one word) | ✓ #20 of 29 | ✓ #20 of 33 | ✓ #20 of 27 | – no part search in pyldraw 0.8.2 |
| `brick 1 x 1 headlight` → 4070 (words that are not adjacent in the description) | ✗ not found (0 matches) | ✓ #11 of 16 | ✓ #4 of 5 | – no part search in pyldraw 0.8.2 |

#### MCP server, driven over stdio (pyramid.ldr)

| server | condition | `bill_of_materials` / `study_reference` result | tools listed |
|---|---|---|---|
| ldraw-mcp | with the LDraw library | ✓ total_parts = 13 | 6: bill_of_materials, check_renderer, lookup_color, render_ldraw_file, render_ldraw_text, search_parts |
| pyldraw3 | – | not an MCP server (Python library / CLI) | – |
| brickscape | without brickscape's downloaded data | ✗ error: The part data is not installed (LDraw library looked for in $LDRAW_LIBRARY_PATH). Run `brickscape setup` once, or set LDRAW_LIBRARY_PATH. | 11: build, check, compare, export, guide, instructions, part_info, parts_list, render, search_parts, study_reference |
| brickscape | with header-only stand-ins for that data | ✓ 13 parts (2 different), footprint 8 x 8 studs, 12 plates (4.0 bricks) tall | 11: build, check, compare, export, guide, instructions, part_info, parts_list, render, search_parts, study_reference |
| pyldraw | – | not an MCP server (Python library / CLI) | – |

#### Offline check

| tool | network guard active | connection attempts refused |
|---|---|---|
| ldraw-mcp | yes | 0 |
| pyldraw3 | yes | 0 |
| brickscape | yes | 0 |
| pyldraw | yes | 0 |
<!-- bench:results:end -->

### Speed

These numbers change from run to run and from machine to machine, so
`--check` does not compare them. Read them as orders of magnitude.

<!-- bench:speed:begin -->
Measured on x86_64 Linux, 4 CPUs, one process per tool, wall-clock `perf_counter` inside the process (interpreter start-up excluded). Versions: ldraw-mcp 0.4.0 (Python 3.13.18); pyldraw3 1.7.0 (Python 3.13.18); brickscape 0.1.4 (Python 3.13.18); pyldraw 0.8.2 (Python 3.9.25).

| operation | ldraw-mcp | pyldraw3 | brickscape | pyldraw |
|---|---|---|---|---|
| load a library index before the first call (one-off) | none: reads files per call | 69.22 ms | none: reads files per call | 85.58 ms |
| BOM `p01_car` (61 parts), median | 647.6 µs | 3.98 ms | 756.4 µs | 119.04 ms |
| BOM `s01_large_mpd` (25,000 parts), first call | 9.84 ms | 471.73 ms | 244.27 ms | 305.70 ms |
| BOM `s01_large_mpd`, median | 9.71 ms | 472.01 ms | 202.50 ms | 312.96 ms |
| part search, first call in a fresh process state | 273.95 ms | 2.75 s | 247.18 ms | – |
| part search, median after that | 55.32 ms | 9.67 ms | 4.26 ms | – |
| colour lookup by name, median | 38.4 µs | 0.1 µs | 0.7 µs | 0.1 µs |
<!-- bench:speed:end -->

## Summary

**Bill of materials.** ldraw-mcp got every case right. pyldraw3 got every case
right except a sub-model kept as a separate file next to the model (`c06`),
which it counts as an unknown part. It reports a reference cycle as an error
diagnostic and still returns the counts it reached; ldraw-mcp refuses to count
at all. brickscape gets the plain and MPD cases right, but loses direct
colours (it counts `0x2FF8800` as colour 16), leaves a part the library lacks
out of its list without saying so, and on a reference cycle recurses 30 levels
deep and returns a number. pyldraw's `ldr2inv` counts only the top level of a
model, so every MPD case is wrong. It rejects a file name containing a space
and then crashes in its own error handler, and its output has no part numbers
or colours.

**Colour lookup.** ldraw-mcp is the only tool here that matches part of a
name (`blue`) or a name written with a space (`dark blue`). pyldraw3 also
resolves a direct colour. brickscape matches `dark blue` but not `blue`.

**Part search: competitors do better.** ldraw-mcp treats the query as one
substring, so `2 x 4 brick` and `brick 1 x 1 headlight` find nothing.
brickscape and pyldraw3 match each word separately. ldraw-mcp lists hits in
file-name order, so `3001` (Brick 2 x 4) is hit 29 of 208. pyldraw3 ranks it
first. ldraw-mcp and pyldraw3 find a part by its number (`3001`); brickscape
searches descriptions only. Every tool found `headlight` at the same position.

**Speed.** On the 25,000-part MPD, ldraw-mcp's BOM takes about 10 ms against
0.2–0.5 s for the others. It counts each sub-model once and multiplies, where
the others walk every placed instance. pyldraw3 also computes each instance's
position and step, which ldraw-mcp does not. On the 61-part car, ldraw-mcp
and brickscape are within a few tenths of a millisecond of each other. **Part
search is slower in ldraw-mcp.** A repeated search takes about 50 ms, against
about 4 ms in brickscape and 9 ms in pyldraw3. ldraw-mcp stats all 16,882 part
files on every search, so a part rewritten in place is picked up. On the first
search brickscape was also faster in every run (170–250 ms against about
275 ms). pyldraw3's
first search takes about 3 s, because it opens every part file to categorise
it. ldraw-mcp's colour lookup by name (about 40 µs) is slower than the
dictionary lookups the others do (under 1 µs). That makes no practical
difference, but it is a loss.

**Over MCP.** Both servers answered over stdio. brickscape's tools refuse to
run until its downloaded data exists. Its refusal names the LDraw library path
even when the library is there and only its Rebrickable files are missing.

## Findings for ldraw-mcp

These came out of the comparison. They are recorded here, not fixed in this
change.

- `search_parts` matches the whole query as one substring. Reordered or
  non-adjacent words find nothing (`2 x 4 brick`, `brick 1 x 1 headlight`).
  pyldraw3 and brickscape match each word separately.
- `search_parts` orders hits by file name, not relevance. The exact
  description match `3001` is hit 29 for `brick 2 x 4`, so any `limit` below
  29 cuts it off. pyldraw3 ranks code and exact-description matches first.
- `search_parts` is slower than both competitors on a repeated search: about
  6× pyldraw3 and 12–14× brickscape, across three runs here. It stats every
  part file per call. brickscape's first search is also faster.
- Not measured, so not counted for or against anyone above: pyldraw3
  validates more than ldraw-mcp reports (singular or non-orthonormal
  matrices, content after `0 NOFILE`, unknown META commands, per its
  `DiagnosticCode` list). brickscape reads BrickLink Studio `.io` files.
  ldraw-mcp reads neither.

## Not run

| what | why |
|---|---|
| Rendering, every tool | ldraw-mcp renders with Blender and the ImportLDraw addon. Running it means installing that addon into a real Blender, which this benchmark does not do. Without an ldraw-mcp render there is nothing to compare against. brickscape renders through ldraw-mcp's own Blender script. pyldraw3 needs LDView or LeoCAD. pyldraw's `ldr2png` / `ldr2pov` were not tried. |
| The installers (`ldraw-mcp-setup`, `brickscape setup`, pyldraw3 `download`) | They download from ldraw.org, Rebrickable and GitHub, and the benchmark runs every tool offline. |
| brickscape's catalog features (availability, prices, `check`, `part_info`) | They need the Rebrickable and LDCad data `brickscape setup` downloads. Here those files are empty stand-ins. |
| [lego-mcp](https://glama.ai/mcp/servers/Axel-Jalonen/lego-mcp) (Axel-Jalonen) | Only on GitHub (installed with `uvx` from the repository). This session's GitHub access does not reach repositories outside this project, so it was not installed. Its listing describes a model builder that exports LDraw, not a reader of existing files. |
| brickbuilder-mcp, bricklink-studio-mcp | Found only as directory listings (glama.ai, lobehub). No package on PyPI or npm under those names. |
| python-ldraw | Its only PyPI release (0.26) is yanked ("use sources directly"). |
| `ldraw` 0.11 (PyPI, 2008), `ldraw` 0.1.1 (npm, 2015) | The first writes LDraw files and does not read them. The second is a parser with no documented BOM, search or colour API. |
