# Changelog

## Unreleased

- **`check_renderer` reports the ImportLDraw addon.** The README said it
  diagnoses Blender, the addon and the parts library, but it never looked for
  the addon and said `available: True` without it. The report has a new third
  line, `importldraw addon: <folder>` or `NOT FOUND ...`, and `available` is
  `False` when the addon is not found. Renders are not refused for it.
- **`bill_of_materials` no longer repeats a bad colour value from a model
  file.** SECURITY.md says a line it cannot parse is reported by number, not
  echoed; a colour field that is not a colour was quoted back. For a `path`,
  and the sibling files it names, the refusal now gives the line number only.
  A bad colour in the `ldr` text is still quoted.
- **`bill_of_materials` counts the first line of inline text that starts
  with a byte order mark.** A model file's text read as plain UTF-8 keeps
  its U+FEFF, and the `ldr` argument passed it on, so the first line's `1`
  read as `\ufeff1` and its part was left out of the count with no error.
  The same file given by `path` counted it. One leading mark is now dropped
  from inline text, as reading the file by path drops it.
- **`bill_of_materials` finds library parts and sibling models stored in
  any case.** A library whose files are upper case (`3001.DAT`, as older and
  Windows-made libraries are) listed every such part under
  `parts_not_in_library`, though `search_parts` found it and the renderer
  drew it. A part is now looked up as `parts/<name>` in lower case, then
  case-insensitively, folder by folder. Where a model's folder holds two
  files whose names differ only in case (`Sub.ldr` beside `sub.ldr`), the one
  in lower case is counted, not whichever the folder happened to list first.
  A sub-model file with a non-ASCII name was counted as a part under a
  non-UTF-8 locale. It is now found in any locale.
- **`bill_of_materials` reads each part's header once.** A part in 40
  colours had its library file looked up and opened 40 times. It is now
  looked up once per part.
- **`check_renderer` says when `LDRAW_MCP_DISABLE=1` is why rendering is
  off.** With the switch set it reported `available: False` beside a found
  Blender and a found library and gave no reason. The verdict line now reads
  `available: False (rendering is disabled by LDRAW_MCP_DISABLE=1; unset it
  to render)` whenever the switch is on; the report keeps its three lines.
- **`ldraw-mcp --help` prints usage, and an unknown flag exits 2.** The
  server read no arguments: `--help` printed nothing and started the stdio
  server, which waits on a terminal for JSON-RPC, and a mistyped flag was
  ignored. The server still takes no options.
- **The MCP registry manifest declares `LDRAW_MCP_DISABLE`.** `server.json`
  listed `LDRAW_MCP_BLENDER` and `LDRAW_LIBRARY_PATH` but not the switch that
  turns rendering off, so a client configured from the registry entry had no
  way to discover it. It is now declared, optional, beside the other two.
- **A colour's MATERIAL clause no longer stands in for the colour's own
  VALUE or ALPHA.** `LDConfig.ldr` describes glitter and speckle with
  `MATERIAL GLITTER VALUE v ALPHA a ...`, and the colour table looked for
  VALUE and ALPHA anywhere on the line, so an opaque colour with translucent
  glitter was listed with the glitter's alpha, and a `!COLOUR` with no VALUE
  of its own took the glitter's instead of being refused. Only the fields
  before `MATERIAL` are the colour's now.
- **An `LDConfig.ldr` that is not UTF-8 is refused naming the file.** A
  corrupt or truncated download made `lookup_colour` and `bill_of_materials`
  fail with a bare `UnicodeDecodeError` that named neither the file nor the
  library; they now raise `LDrawLibraryError` with the file's path and the
  decode error, as a model file that is not UTF-8 already did.
- **A render that leaves a view or its report unreadable fails as a render
  error.** `render_ldraw_report` let three failures out as raw Python or
  Pillow exceptions instead of the `LDrawRenderError` its callers catch: a
  report line nested deeper than `json` can parse escaped as
  `RecursionError` (the MCP tools masked it as an internal error), and a view
  PNG Blender left truncated or undecodable after exiting 0 escaped as
  Pillow's `OSError`. Each is now refused as `LDrawRenderError` with the
  reason. `render._stitch` also closes every view it opened, including when
  a later view cannot be opened; it left them all open.
- **`ldraw-mcp-setup` keeps every download on https, redirects included.**
  The library, the release query and the addon download each checked only
  the URL they started from; urllib followed a redirect from it to plain
  `http://`, so the archive was fetched in the clear and installed. A request
  that leaves https is now refused (`refusing non-https URL '...'`) before it
  is sent, and the step ends with its manual instructions. Redirects from
  https to https, which GitHub's asset downloads use, are followed as before.
- **`ldraw-mcp-setup --ldraw-dir ''` is refused instead of unpacking the
  library into the current directory.** An empty value (`--ldraw-dir
  "$UNSET"`) read as `.`; it now exits 2 with
  `argument --ldraw-dir: an empty value names no folder`. An empty
  `LDRAW_LIBRARY_PATH` still means unset.
- **`ldraw-mcp-setup --ldraw-dir DIR` runs with no home folder.** The
  `~/.ldraw` default was worked out before the options were read, so with no
  home folder the command died in a `RuntimeError` traceback even when it was
  told where to install. With no home folder and no `--ldraw-dir`, it now
  exits 2 saying `~/.ldraw` names no home folder.
- **`ldraw-mcp-setup --help` names the default it uses:**
  `$LDRAW_LIBRARY_PATH if set, else ~/.ldraw`. It said `~/.ldraw` even when
  the variable was set and was the folder installed into.
- **A refused addon URL is not also reported as a release with no zip.** A
  release whose zip URL was not https logged the refusal and then
  `no downloadable zip asset found in the latest release`, pointing at the
  wrong problem. Only the refusal is logged now.

- **`LDRAW_MCP_BLENDER` reads a leading `~` as your home folder**, as
  `LDRAW_LIBRARY_PATH` already did. An MCP client's `env` is not run through
  a shell, so `~/blender/blender` was looked up under the server's working
  folder and refused as not existing.
- **`check_renderer` no longer reports a Blender it cannot run as available.**
  With `LDRAW_MCP_BLENDER` naming a directory or a file without an execute
  bit, it said `available: True` and every render then failed with
  `cannot execute blender`. It now says `available: False`.
- **The render tools and queries work without a home folder.** With no
  `HOME` and no passwd entry for the user (a container run under an
  arbitrary uid), every lookup raised from `Path.home()` and the client saw
  only `Error executing tool`. The places under home are now skipped, and
  `LDRAW_MCP_BLENDER`, `PATH`, `LDRAW_LIBRARY_PATH` and `/usr/share/ldraw`
  are still searched.
- **An over-budget render in numpy `int32` or `int16` is refused before
  Blender starts.** `check_render_request` multiplied resolution² × samples
  in the caller's integer type, which wrapped to 0, so a request 32× over the
  render budget passed and ran.
- **A `resolution`, `samples` or `limit` past 4300 digits is refused by
  name.** The refusal formatted the value with `str()`, which raises past
  Python's int-to-str limit, so the caller got that limit error instead of
  `resolution ... is outside 32..2048`.

- **A render that is cancelled or times out stops Blender, launcher and all.**
  A render the MCP client cancelled kept Blender running until it finished,
  up to the 600 s timeout, because the tool ran in a thread cancellation
  could not reach; the render tools now stop Blender when the call is
  cancelled. A timeout killed only the process the render started, so a
  Blender run through a wrapper script kept rendering, orphaned. Each render
  now runs Blender in a process group of its own and kills the whole group
  when it ends, however it ends. Library callers can stop a render from
  another thread by setting `render.STOP` to a `threading.Event` and setting
  the event.
- **`render.render_ldraw` refuses a `timeout` that cannot bound a render
  before Blender starts.** A string, zero, a negative number, `nan`, `inf` or
  a value past what subprocess can wait for started Blender and then failed
  with a raw `TypeError`, `ValueError` or `OverflowError`, or killed it at
  once. A timeout must be a number of seconds with
  `0 < timeout <= render.MAX_TIMEOUT` (a day); anything else is a
  `ValueError` naming `timeout`. The MCP tools do not take a timeout.
- **A failed render's message shows what Blender printed, as printed.**
  Blender's output was decoded in the locale's encoding, so under an ASCII
  locale a non-ASCII path in a traceback came back garbled, and every render
  raised `EncodingWarning` under `-X warn_default_encoding`; it is now read
  as UTF-8. The last lines of stdout and stderr were joined with no line
  break between them, so a status line cut off by a crash ran into the first
  line of the crash; each pipe now keeps its own lines.
- **`ldraw-mcp-setup` repairs a library that has `parts/` but no
  `LDConfig.ldr`.** Colour lookups and `bill_of_materials` refuse such a
  library with "run `ldraw-mcp-setup`", but setup called it already present
  and skipped it, so the advice never worked. A library now counts as present
  only with both. A `--ldraw-dir` whose name is too long for the filesystem is
  refused with "cannot create the library folder" on Python before 3.14
  instead of ending in a traceback before the add-on step.
- **`ldraw-mcp-setup` refuses an archive whose members cannot be read.** An
  encrypted member, a compression method Python cannot read, or a deflate
  stream that does not decode ended the setup in a traceback; each is now
  refused with the manual step, like a bad CRC, and the setup exits 1.
- **`ldraw-mcp-setup` streams each archive member to disk**, so its memory no
  longer grows with the largest decompressed member, and **`--force` keeps an
  existing file until its replacement has read back whole**: a damaged
  download used to truncate a working library's part to 0 bytes.
- **`bill_of_materials` counts a large model in time and memory that grow
  with its size.** A sub-model placed R times was merged into its parent once
  per placement, so R placements of a K-part sub-model cost R x K (a 290 KiB
  model ran for seconds, a 32 MiB one for hours); it is now merged once per
  colour it is placed in. Parsing kept every line, and every word of each
  line, in memory at once, peaking near 18x the model's size; it now reads
  one line at a time.
- **Refusals from `bill_of_materials` quote at most 200 characters of the
  model.** A colour, a reference, or a sub-model name of any length came back
  whole in the error, so one megabyte-long token was a megabyte-long tool
  error. Longer tokens are cut and end in `...`; shorter ones read as before.
- **A colour field is read only as ASCII digits or `0x` and hex digits.** A
  colour written `1_6` or in Arabic-Indic digits was read as colour 16; it is
  now refused as `neither a code nor 0x2RRGGBB`, and `lookup_color` searches
  for such a query by name.
- **Sub-models of sibling files are kept apart from the model's own, and named
  by their files.** A model section named `file:sub.ldr#sub.ldr` was
  overwritten by the sibling file `sub.ldr`, or answered for it, and a cycle
  through sibling files was reported in internal keys
  (`file:b.ldr#b.ldr -> file:a.ldr#a.ldr`); it now reads `b.ldr -> a.ldr`.
- **The 64-level nesting limit no longer depends on the order of a model's
  lines.** A sub-model already counted at a shallow placement was not checked
  again when placed deeper, so the same model was refused or counted
  depending on which placement came first. It is refused either way.

- **`ldraw-mcp-setup` installs the ImportLDraw addon into each Blender
  version that lacks it.** One addons folder with the addon made the setup
  skip every folder: after installing a new Blender version (or after a run
  that failed on, or was stopped before, one version) setup printed "already
  installed in: <the old version> — skipping", reported success, and the new
  Blender failed every render with "ImportLDraw addon not found". The folders
  that have it are still skipped and listed, the others are installed into,
  and a run where every folder has it still fetches nothing. Addon folders
  passed to `install_importldraw_addon` as an iterator are now read once, so a
  generator is installed into and an empty one is refused like `[]`.
- **`ldraw-mcp-setup` escapes control characters in the addon download URL it
  prints.** The URL comes from GitHub's release API; a newline in it printed a
  line the setup never wrote, and an escape sequence reached the terminal.
  An ordinary URL is printed as before.
- **The render script's documented command runs as documented.** Its usage
  line, `--azimuths -60,120`, exited 2 with `--azimuths: expected one
  argument` on the Python Blender bundles (3.11 in Blender 4.x): argparse
  before 3.14 takes `-60,120` for an unknown option. The script now reads a
  word that starts with a dash and a digit as a value, as 3.14 does.
  `render_ldraw` always sent `--azimuths=...` and is unaffected.
- **A model that names many distinct missing or refused files no longer
  stalls the render.** The script remembered each missing (and refused) name
  in a list and scanned it on every lookup, so the work grew with the square
  of the names: a 32 MiB model's ~600,000 names would spend the whole 600 s
  render timeout there. Each name is now checked against a set; the report
  lists the same names in the same order.
- **The render tools follow a library that lies inside the model's folder.**
  A model in your home folder with the library at `~/.ldraw` had every part
  the importer found in the library checked as if it were a file beside the
  model. Where `~/.ldraw` is a link to the library's real folder, every part
  "resolved outside the model's directory" and the model was refused; with
  unofficial parts read from a zipped `ldrawunf.zip`, the render failed with
  a Blender traceback (`Not a directory`). Library files are not checked,
  wherever the library is. A file beside the model that links out of its
  folder is still refused, and a model saved inside the library is checked
  as before. `bill_of_materials` already listed these models.
- **`render.render_ldraw` renders the azimuths it accepts, and the render
  script reads them before it imports anything.** Any real number of degrees
  passes `check_render_request`, and each is written to Blender as `str()`,
  so `Fraction(1, 3)` arrived as `1/3`, which the script could not read: the
  model was imported and every earlier view rendered before the call failed
  with a Blender traceback. The script now reads a fraction too, and checks
  the whole `--azimuths` list (and `--elevation`) as an option, so an entry
  that is not a finite number of degrees is refused with
  `'<list>' is not a comma-separated list of finite numbers of degrees`
  before the import. The MCP tools, which take JSON numbers, are unaffected.
- **`bill_of_materials` ends a model's lines where the renderer does.** It
  split a model with `str.splitlines()`, which also breaks a line at U+2028,
  U+2029, U+0085, form feed, vertical tab and `\x1c`-`\x1e`. The importer in
  Blender reads the model as a text file, where those are characters inside a
  line, so a part line after one of them in a comment was counted but never
  drawn, and each refusal after it named the wrong line. A line now ends only
  at `\n`, `\r\n` or `\r`. LDConfig.ldr is read the same way.
- **`bill_of_materials` checks the file it reads, not the one it looked at.**
  A model or sibling file was checked by name (a regular file, at most 32 MiB)
  and then opened by name again and read to the end. A file that grew in
  between was read whole, and a FIFO or a link to `/dev/zero` put in its place
  blocked the call forever or read until memory ran out. The file is now
  opened without waiting, checked again as opened, and read no further than
  the limit.
- **`search_parts` skips a parts-folder link that leads to no file.** One
  symlink loop, or one link through a regular file, among the library's parts
  made every search fail ("Too many levels of symbolic links", "Not a
  directory"). Such an entry is now not a part, as `bill_of_materials` already
  treated it, and the search returns the rest. An entry the filesystem will
  not let the server look at (permission denied) still refuses the search, as
  it refuses a bill of materials.
- **`bom.load_colours` and `bom.lookup_colour` return copies.** They returned
  the process-wide cache of LDConfig.ldr itself, so a Python caller that edited
  a result changed every later colour lookup and bill of materials in the
  process. The MCP tools were not affected (their results are serialised and
  never edited).
- **A rewritten LDConfig.ldr is read again even if its mtime did not move.**
  The parsed colour table was cached on the file's mtime alone, so on a
  filesystem that keeps mtimes to the second, an LDConfig.ldr rewritten within
  that second kept its old colours until the server restarted or the file was
  touched again. The cache now keys on mtime and size, as the part-header
  cache already did.
- **`lookup_color` refuses a query of nothing but separators.** A blank query
  was refused, but `_`, `-` or ` - ` squashed to an empty name and matched
  every colour in LDConfig.ldr. It is now refused with the same message.
- **`bill_of_materials` finds a primitive the model names directly.** A model
  line naming a primitive such as `stud.dat` or `48/4-4cyli.dat` is drawn from
  the library's `p/` folder, but the parts list looked only in `parts/`, so it
  reported the primitive under `parts_not_in_library` with no description. It
  now looks in `parts/` and then `p/`.
- **A failed `ldraw-mcp-setup` no longer passes as installed on the next
  run.** Both installers skip when their folder exists (`parts/` for the
  library, `io_scene_importldraw/` for the addon). An extraction that stopped
  partway (a full disk, a member name the filesystem refused, Ctrl-C) left
  the files written before it, that folder among them, so the next run
  printed "already present — skipping" and reported success over a broken
  install. A failed extraction now removes every file and folder that run
  created before it reports the failure; files that were already there are
  left in place. An addon install that ends without `__init__.py` is removed
  the same way, and so is an addons folder (`scripts/addons`) the failed run
  made.
- **One addons folder that cannot be written no longer stops the others.**
  `ldraw-mcp-setup` installs the addon into every Blender version's addons
  folder, but the first one the filesystem refused ended the loop, so later
  Blender versions never got the addon. Each folder now fails on its own with
  `[addon] could not install into <folder>: <reason>`. The rest are still
  installed, and the run still exits 1 with the manual step.
- **A malformed record in the GitHub release no longer fails the addon
  download.** An asset whose `name` was not a string, or that was not an
  object, failed the whole query with `could not query GitHub release:
  'NoneType' object has no attribute 'endswith'`. A zip asset with no URL
  ended the search, though a later asset or the source zip could be
  downloaded. A bad record is now passed over. A release that is not an
  object reads as one with nothing to download.
- **Only a file named exactly `__init__.py` marks the addon package.** A
  file such as `docs/my__init__.py` in the archive, shallower than the real
  package, was taken as the package root. Nothing of the addon was installed
  and the run failed with `__init__.py missing after install`.
- **`ldraw-mcp-setup` no longer crashes on a character the terminal cannot
  print.** A library folder whose name is not UTF-8, under a UTF-8 locale, or
  the em dash in its messages on an ASCII stream ended the setup with
  `UnicodeEncodeError`. Such a character is now printed as a backslash
  escape (`\udcff`, `\u2014`).
- **An `LDRAW_MCP_BLENDER` or `LDRAW_LIBRARY_PATH` the filesystem cannot look
  up is refused naming the variable.** On Python 3.11-3.13 such an override (a
  name longer than the filesystem allows, a folder it may not enter) reached
  every tool that looks up Blender or the library as the bare `[Errno 13]
  Permission denied: '...'`, and `check_renderer` showed that on the piece's
  line, naming neither the variable nor what to do. It now reads
  `LDRAW_LIBRARY_PATH is set to '...', which cannot be looked up (Permission
  denied); point it at a path this user can read, or unset it`, as Python 3.14
  already refused it naming the variable. Overrides that exist, or name
  nothing, are treated as before.
- **That refusal is the same on every Python, and covers a symlink loop.**
  On Python 3.14 (whose `Path.exists`/`is_dir` answer False for every
  error), and on every Python for a symlink loop, such an override was
  refused as "does not exist" / "has no parts/ folder", naming the wrong
  problem. The lookup now asks the filesystem directly, so a name past the
  filesystem's limit, a folder it may not enter and a symlink loop all get
  `... which cannot be looked up (<reason>); point it at a path this user
  can read, or unset it` on 3.11-3.14. A path that is not there, or runs
  through a file, is still "does not exist" / "has no parts/ folder".
- **`LDRAW_LIBRARY_PATH=~/lib` finds the library `ldraw-mcp-setup`
  installed there.** The setup command expands a leading `~` in this
  variable and installs into `$HOME/lib`, but the tools read it literally
  and refused with "has no parts/ folder; run `ldraw-mcp-setup` to install
  the library there". The tools now expand `~` the same way. A `~name` for
  no such user is refused with `... which cannot be looked up (its ~ names
  no home folder)`. `LDRAW_MCP_BLENDER` is still read literally.
- **`render_ldraw_file` renders a model whose relative path starts with
  `-`.** The render script's argument parser read `-model.ldr` as an option
  and Blender exited 2. The model and library are now passed to Blender as
  absolute paths.
- **A render is no longer lost to one undecodable byte in Blender's log.**
  Output Blender printed outside the locale's encoding raised
  `UnicodeDecodeError` after the views had rendered. Such bytes now read as
  the replacement character U+FFFD (`�`) in an error's log tail.
- **`check_renderer` reports an override the filesystem rejects on its own
  line.** On Python 3.11-3.13 an `LDRAW_MCP_BLENDER` or `LDRAW_LIBRARY_PATH`
  that the filesystem cannot look at (a name longer than it allows, a folder
  it may not enter) made the whole report fail with `[Errno 36] File name too
  long` or `[Errno 13] Permission denied`, so it named one piece and hid
  whether the other was found. That piece's line now reads `REFUSED: <the
  error>`, the other piece is still looked up and shown, and `available` is
  `False`.
- **`render_ldraw_text` renders a model with non-ASCII text on a host whose
  locale is not UTF-8.** The inline model was written to its temporary file
  in the locale's encoding, so under such a locale (and on Windows, whose
  default is the ANSI code page) a name such as `0 Name: café` was refused
  with `'ascii' codec can't encode character` before Blender started, or
  written in bytes the package's UTF-8 model reader could not read, while
  `bill_of_materials` counted the same text. It is now written as UTF-8.
- **The render tools name an azimuth that is not a number.** An empty
  `azimuths`, a doubled or trailing comma, or a word in the list was refused
  with Python's own `could not convert string to float: ''`, which named
  neither the argument nor what it should hold. The refusal now reads
  `azimuth '' is not a number of degrees; give azimuths as comma-separated
  degrees, e.g. '-60,120'`. What is accepted is unchanged.
- **`bom.bill_of_materials` names its own keywords when it refuses a call.**
  Called from Python with neither or both of `path` and `text`, it said "give
  exactly one of `path` and `ldr`", but `ldr` is the MCP tool's argument and
  this function rejects it with a `TypeError`. The message now reads "give
  exactly one of `path` and `text`". The MCP tool is unchanged: it checks its
  own `path`/`ldr` pair, with its own message, before it calls this. Found
  while killing the surviving mutants of `bom.bill_of_materials` (#40).
- **`bill_of_materials` lists each folder of a model's tree once.** Every
  distinct sibling `.ldr`/`.mpd` name a model referenced listed the model's
  folder again, so a model with many such names beside many files took time
  that grew with both (8,000 names beside 300 files: 7 s), with no timeout to
  stop it. Each folder is now listed once per call; the parts list is
  unchanged.
- **The render tools refuse a model that is not a regular file or is past the
  32 MiB model limit, and the parts list no longer blocks on one.**
  `render_ldraw_file` handed any existing path to Blender, so a device such
  as `/dev/zero` grew Blender's memory until the render timed out;
  `render_ldraw_text` had no size limit; and `bill_of_materials` blocked
  forever on a sibling `.ldr` that is a named pipe. The model, inline text
  and every file found in the model's folder now get the same check before
  anything reads them: `<path> is not a regular file; refusing to read it`,
  or `<path> is <n> bytes; the limit for a model is 33554432`. Library files
  are not checked. Called from Python, `render.render_ldraw` and
  `render_ldraw_report` given a path that does not exist now raise
  `FileNotFoundError` before Blender starts, where they raised
  `LDrawRenderError` after Blender failed.
- **An `LDRAW_MCP_BLENDER` or `LDRAW_LIBRARY_PATH` that names nothing is
  refused, not skipped.** An `LDRAW_MCP_BLENDER` naming a path that does not
  exist was passed over, and renders ran whichever Blender was on `PATH`.
  An `LDRAW_LIBRARY_PATH` without a `parts/` folder was passed over too, and
  renders, `bill_of_materials`, `lookup_color` and `search_parts` answered
  from `~/.ldraw` instead. With neither fallback present, `check_renderer`
  said NOT FOUND and told you to set the variable you had set. Every tool now
  refuses with `LDRAW_MCP_BLENDER is set to '<path>', which does not exist`
  or `LDRAW_LIBRARY_PATH is set to '<path>', which has no parts/ folder`.
  `render.find_blender`, `render.ldraw_library_dir` and
  `render.is_available` raise `LDrawRenderError` with the same text. An
  empty value still means unset. **If one of these variables is set wrong
  where things work today, the tools will now refuse until you fix or unset
  it.**
- **`check_renderer` reports a wrong override on its own line.** Each piece
  whose variable names nothing now reads `REFUSED: <the reason above>`, the
  other piece is still looked up and shown, and `available` is `False`.
  Earlier it showed the fallback as found.
- **A malformed report from the render script is refused by name.** The
  renderer read the script's report line loosely. A report without its
  `refused` list counted as "nothing refused", and a `missing` value that
  was a string came out in the warning one character at a time. Other shapes
  reached the caller as a bare `Expecting value: line 1 column 29` or as
  `Error executing tool render_ldraw_text`, with no reason. Any line but
  `{"missing": [...], "refused": [...]}` (lists of strings) now fails the
  render with `blender's report is not ...`, quoting the line. This
  happens only when the render script and the package are out of step.
- **A part name too long for the filesystem is listed as not in the
  library.** With a library installed, `bill_of_materials` refused a whole
  model with `[Errno 36] File name too long` when one reference was longer
  than the filesystem allows (255 bytes on most): looking the part up raised
  instead of answering "not there". That part is now a row with
  `in_library: false` and is named in `parts_not_in_library`, like any other
  part the library lacks.
- **`bom.search_parts` refuses a non-integer `limit` by name.** Called from
  Python, a `limit` of `2.5` passed the range check and crashed with a
  `TypeError` slicing the results, and a string or `None` crashed comparing
  it. It now raises `ValueError: limit must be an integer, got ...`; `True`
  is refused the same way. The MCP tool is unchanged: its `limit` is typed
  before it reaches this check.
- **An LDConfig.ldr with a non-integer `CODE` or `ALPHA` is named with its
  line.** `lookup_color` and `bill_of_materials` reported such a library as
  `invalid literal for int() with base 10: 'x'`, naming neither the file nor
  the line. They now refuse with `LDConfig.ldr:<line>: CODE 'x' is not an
  integer`, like every other malformed `!COLOUR` line.
- **An integer azimuth too large for a float is refused by name.**
  `render.check_render_request` (and so `render_ldraw`, `render_ldraw_report`)
  raised `OverflowError` for an azimuth such as `10**400`, because its
  finiteness check converts to float. It now raises the promised
  `ValueError`: `azimuth too large to be a finite number of degrees`. The MCP
  tools are unchanged: they parse azimuths with `float()`, which gives `inf`,
  already refused.
- **`ldraw-mcp-setup` with a library folder it cannot create fails with a
  message, not a traceback.** A `--ldraw-dir` (or `LDRAW_LIBRARY_PATH`) that
  is a file, is under a file, or is not writable crashed with
  `FileExistsError`, `NotADirectoryError` or `PermissionError`. It now prints
  `[ldraw] cannot create the library folder <dir>: <reason>` and a manual
  step, and the setup exits 1 like any other failed step.
- **`ldraw-mcp-setup` refuses a `~user` library folder for an unknown user
  as an argument error.** `--ldraw-dir ~nosuchuser/lib` (a shell leaves it
  unexpanded) or the same in `LDRAW_LIBRARY_PATH` crashed with `RuntimeError:
  Could not determine home directory`. It now prints the usage and
  `error: library folder '~nosuchuser/lib' starts with a ~ that names no home
  folder` and exits 2, before downloading anything.
- **A referenced model file that is a symlink loop is refused on Python 3.11
  and 3.12 too.** There `bill_of_materials` answered only `Error executing
  tool bill_of_materials`, because `Path.resolve()` raises `RuntimeError` on
  a loop before 3.13. Every supported Python now gives the reason:
  `Too many levels of symbolic links: '<file>'`.
- **`ldraw-mcp-setup` into a folder holding a symlink loop fails with a
  message on Python 3.11 and 3.12 too.** A library or addons folder holding a
  looping symlink crashed both installers there with `RuntimeError: Symlink
  loop from ...`. They now log the filesystem's refusal and the manual step,
  as on 3.13.
- **A wrong-typed render argument is refused by name, not with a raw
  `TypeError`.** `render.check_render_request` (and so `render_ldraw`,
  `render_ldraw_report`) raised `TypeError` for a string `resolution`,
  `samples` or azimuth (#95). It now raises the `ValueError` its docstring
  promises, naming the argument. `resolution` and `samples` must be integers:
  `640.0` or `True` used to pass the check and then fail inside Blender, whose
  command line parses them with `int()`. The MCP tools are unchanged; their
  arguments are typed before they reach this check.
- **Every failed addon install now prints the manual step.**
  `ldraw-mcp-setup` ends a failed run with "see messages above for manual
  steps", but when the addon download failed, the latest release had no zip,
  or the zip held no addon package, no step was printed. Those failures now
  print the step the other addon failures already printed: download the
  addon zip from the ImportLDraw releases page and install it with Blender >
  Preferences > Add-ons > Install. Found while killing the surviving
  mutants of `setup_cli.install_importldraw_addon` (#40).

## 0.4.0

- **Python 3.11+** (`requires-python = ">=3.11"`). Pillow 13, the release that
  fixes the open Pillow advisories, needs 3.11, so on 3.10 the resolver picked
  pillow 12.3.0 (59 OSV advisories; dependency-audit issue #86). CI drops its
  3.10 job and the tests drop the `tomli` fallback. On 3.10, pip keeps
  resolving to 0.3.1.
- **Renders no longer crop near-cubic models.** The camera stood 2.2 times the
  model's longest side away, which does not cover a box's diagonal: a
  3-brick-high 4x4 cube came back cut off at the left and bottom edges in both
  default views, as a normal image. The camera now stands where the model's
  bounding sphere fits the narrower half of the field of view, with a 10%
  margin, so the model is whole from any azimuth. A single brick comes out
  about the same size as before; towers and long plates come out larger.
- **The render tools name parts that are missing from the picture.** A part
  the LDraw library lacks (a misspelled `3001x_nope.dat`, say) was left out of
  the render with no warning, while `bill_of_materials` listed it under
  `parts_not_in_library`. The render now returns the image followed by a text
  block naming each file the importer could not find. The list comes from the
  importer's own file lookup inside Blender, so it names exactly what was
  dropped. A model with every part present returns the image alone. Library
  callers get the list from the new `render.render_ldraw_report()`;
  `render_ldraw()` still returns the PNG path.
- **The render tools refuse the references the parts list refuses.**
  `bill_of_materials` refused `..\outside\secret.ldr`, but `render_ldraw_file`
  followed it and drew the outside model, and `render_ldraw_text` followed an
  absolute path to any existing file. One rule now lives in
  `bom.check_reference` and `bom.check_inside`: no `..`, `.` or empty segment,
  no absolute path, drive or `~`, and no file in the model's folder that links
  outside it. The renderer applies the same two functions inside Blender to
  every file the importer looks up, and refuses with the parts list's message.
  Sibling files and library parts are followed as before. Behavior change:
  `bill_of_materials` now also refuses such names where it used to count them
  as parts not in the library (an absolute path in inline text, `..\x.dat`).
- **`LDRAW_MCP_DISABLE=1` now stops renders.** It made `check_renderer` report
  `available: False`, but the render tools still started Blender and returned
  a picture. They now refuse with a message naming the variable, before
  Blender starts.

## 0.3.1

- **Every OSError is a refusal (#41).** `_REFUSALS` named `FileNotFoundError`
  alone from the OSError family, so an unreadable model, a sibling reference
  that is a directory, and an `LDRAW_MCP_BLENDER` that cannot be executed all
  reached the caller as the bare `Error executing tool <name>`. The whole
  family now surfaces its message; a `TypeError` is still masked. A Blender
  exec failure is an `LDrawRenderError` naming the path, and both
  `ldraw-mcp-setup` installers refuse an archive whose member the filesystem
  rejects (e.g. a name past NAME_MAX) instead of crashing.
- **Render arguments are bounded before Blender starts.** Blender clamps
  rather than refuses, so a resolution of 3 returned a 4x4 image as a
  success, and nothing capped the top end, so a resolution of 10**6 ran into
  the 600 s timeout. Now: resolution 32..2048 per view, samples 1..1024,
  1..8 finite azimuths, and resolution² × samples × views ≤ 2**27 (measured:
  ~76 s on 16 CPU cores). Out of range is a refusal naming the argument.
- **`render_ldraw_text` no longer leaks its temp model** when writing it
  fails (e.g. a lone surrogate in the text).
- **`serverInfo.version`** reports the installed package version instead of
  `""`.
- **`bill_of_materials`: META keywords are case-sensitive**, as the LDraw
  File Format Specification requires ("The keyword must be in all caps").
  The MLCad comment `0 File created by MLCad` no longer opens a new MPD
  section and drops every part after it from the count.

## 0.3.0

- **Three read-only query tools: `bill_of_materials`, `lookup_color`,
  `search_parts`.** The server could show a model but not say what was in it.
  `bill_of_materials(path | ldr)` returns part × colour × quantity rows: MPD
  sub-models (and sibling `.ldr`/`.mpd` files, confined to the model's own
  directory) are expanded with their multiplicity, colour 16 inherits the
  colour of the referencing line, file names compare case-insensitively with
  either separator. Quantities are summed per sub-model and multiplied up
  rather than expanded per instance, so a model that doubles at each of 30
  levels is 60 additions. A reference cycle raises `LDrawReferenceCycleError`
  naming the cycle; nesting past 64 and models past 32 MiB are refused.
  Descriptions come from part-file headers and colour names from
  `LDConfig.ldr` when the library is installed; without it the counts are
  identical and those fields are `null`. An undefined colour code or a part
  the library lacks is listed, never dropped. `lookup_color` maps code ↔ name
  / RGB; `search_parts` searches `parts/` headers by substring. No edit tools.

  `tests/data/ldraw/` is a verbatim slice of the real library (`LDConfig.ldr`
  and three part files, CC BY 4.0), because CI has no library and a
  hand-written LDConfig would only have tested what its author believed. It
  paid for itself in the first run: the test expected Red to be `#C91A09`,
  which is Trans_Red; the real file says `#B40000`.

- **Every refusal reaches the caller again.** mcp 2.1 treats an exception out
  of a tool that is not a `ToolError` as a crash: it answers `Error executing
tool <name>` and leaves the message in the server log. This package pins
  `mcp>=2,<3` and has no lockfile, so a fresh install has been resolving 2.1
  and masking all of it — the path that did not exist, the azimuth that would
  not parse, and "run `ldraw-mcp-setup`", which is the only thing that makes an
  unconfigured server recoverable. `_surfaces_refusals` converts at the
  boundary; `render` keeps raising `LDrawRenderError`, since `ldraw-mcp-setup`
  imports it and it is usable without MCP. A `TypeError` is still masked.

  Nothing failed while this was broken, which is the more useful half of the
  entry. `test_server.py` drives a real client, but only along the happy path,
  and a masked refusal is still an error — so `is_error` reads the same either
  way. The new `test_refusals_reach_the_caller.py` calls three failing tools
  through the client and asserts on the TEXT that comes back, which is the only
  assertion the masking can change, plus a scan that fails if a tool is ever
  added without the wrapper.

## 0.2.3

- **Community-health files, bringing this repo to the standard the sibling MCP
  servers now hold.** Adds `CONTRIBUTING.md`, `SECURITY.md`, issue forms (bug
  report + feature request, plus a config routing security reports to private
  advisories), a pull-request template, `.editorconfig` and a CodeQL workflow.
  `.mcp.json`, `glama.json` and `dependabot.yml` were already here — this repo
  led on those and lagged on the rest.

  **The Dependabot config stays on the `pip` ecosystem.** The three sibling
  servers were moved to `uv` in the same sweep, but that is correct _there_ and
  would be wrong here: this is a pip/hatchling project with no lockfile, and CI
  installs with `pip install -e ".[test]"`.

  `SECURITY.md` describes the trust boundary that is specific to this server —
  it launches **Blender as a subprocess** and feeds it caller-designated model
  files. Read out of the source rather than assumed: the command is an argv list
  run without a shell, the Blender script is bundled rather than caller-supplied,
  `--factory-startup` keeps the operator's own add-ons out, and which Blender
  binary runs is an operator decision (`LDRAW_MCP_BLENDER` or `PATH`), not a
  caller one. The realistic exposure is that a hostile `.ldr` is parsed by
  Blender and ImportLDraw, which is stated plainly along with what is in and out
  of scope for a report.

  `CONTRIBUTING.md` records the two rules this repo learned the hard way: a
  module-level skip can hide a control that never runs in CI (which is what
  happened to the blank-frame detector's control), and a render needs an output
  postcondition because a subprocess exiting 0 is not evidence that a frame was
  produced.

- **`project.urls` gained `Repository`, `Issues` and `Changelog`** — it exposed
  only `Homepage`, so PyPI offered no link to the issue tracker.

- **The licence badge is derived rather than asserted.** It read
  `badge/License-MIT-green`, a literal that would keep claiming MIT if the
  licence ever changed; it now reads `pypi/l/ldraw-mcp`. A Glama badge was added
  alongside it, matching the sibling repos.

## 0.2.2

- **A blank render is now an error instead of a success.** Issue #14 reached
  users because nothing in the render path ever checked that the rendered image
  contained anything: the import succeeded, Blender exited 0, and a well-formed
  PNG landed on disk. Fixing the clip planes in 0.2.1 removed one _cause_ of an
  empty scene without making an empty scene _detectable_ — hidden geometry, a
  misaimed camera, an import that yields nothing, or dead lights would all have
  reached a user the same silent way.

  `render_ldraw` now rejects any view whose largest per-channel value range
  falls at or below `BLANK_FRAME_MAX_SPREAD` (24). The check runs **per view,
  before stitching**: one blank view beside one good one stitches into an image
  full of contrast, so a check on the combined result would miss half the
  failure. Measured separation on real renders is ~34x — a blank frame scores 6
  (cycles sampling noise only), while the sparsest legitimate render measured,
  with the model covering just 1% of the frame, scores 207. Extrema rather than
  a count of differing pixels, so a small part rendered at high resolution does
  not read as blank.

  Verified by reverting the 0.2.1 clip fix and rendering through real Blender:
  the guard fires with "2 of 2 view(s) rendered blank". No new dependency —
  Pillow was already required.

  **Behaviour change:** `render_ldraw` can now raise `LDrawRenderError` where it
  previously returned a path to a blank image. A caller that assumed it always
  got a file back has a new error path to handle. This is a patch release
  anyway, because a blank image was never a correct result.

- **Corrected a claim in the 0.2.1 entry below.** It said the bug hit "every
  input". It did not: the defect was size-dependent, and the correction is
  recorded in that entry rather than only here. The published 0.2.1 **GitHub
  release notes** carried the same wording and have been corrected too, since a
  retraction that reaches only one of the places a claim was made is not one.

## 0.2.1

- **Fixed: renders of small models were blank.** 0.2.0 produced a uniform grey
  frame with no model in it. The camera _distance_ was derived from the scene
  bounds but the camera _clip planes_ were left at Blender's defaults.
  ImportLDraw imports at real-world metre scale — two 2x4 bricks genuinely span
  0.032 m — so `distance = span * 2.2` placed the camera 0.07 m away, **inside
  the default `clip_start` of 0.1 m**. Every mesh was clipped away before
  shading and the frame rendered as the bare white world, which AgX maps to a
  plausible grey.

  Nothing failed on the way there: the import succeeded (472 vertices per brick,
  nothing hidden from rendering), Blender exited 0, and the PNG was well-formed.
  The fault was a parameter that was never set, so no line of code read wrong.

  Both clip planes are now derived from the same `distance` the camera position
  already uses, which fixes it at any model scale rather than special-casing
  small models with a fixed tiny near plane. Measured on an otherwise identical
  scene, max per-pixel deviation from the background goes from **6** (0 of 40000
  pixels differing) to **195** (13010 of 40000). (#14, #16)

  **Correction (added after release):** this entry originally said the bug
  affected "every input". It did not. The failure is size-dependent — a model is
  clipped only when `span * 2.2` falls below the 0.1 m near plane, i.e. below
  roughly 4.5 cm, about 11 studs across. Measured on 0.2.0's code: a single 2x4
  brick (32 mm) renders blank, while the same bricks spread to 56 mm and 192 mm
  render correctly. Small models — the single part, the demo, the test case —
  were broken; large builds were always fine. This also bounds who the
  superseded releases actually affect: **0.1.0 through 0.2.0 all carry the
  defect** (none of them set the clip planes), for models under that threshold.

- **The blank-frame eval's control had never run in CI.** It sat under a
  module-level `skipif(not is_available())`, and CI runners have no Blender — so
  the one check that proves the detector can tell a blank frame from a drawn one
  was skipped everywhere it mattered, while its own docstring claimed it ran
  without a renderer. The skip now applies only to the test that drives Blender.
  That control also imports `numpy`, which was in neither `dependencies` nor the
  `test` extra; it stayed green only by being skipped, so `numpy` joins the
  `test` extra. (#16)

- **`server.json`'s fourth version copy is now guarded.**
  `_meta.publisher-provided.version` was not covered by the version-sync test
  that exists precisely because unchecked version sources drift. It was correct
  through two releases only because it was bumped by hand each time.

## 0.2.0

- **Migrated to the `mcp` 2.x API** — the "separate work" 0.1.2 deferred below.
  `FastMCP` → `mcp.server.mcpserver.MCPServer`, `Image` moved with it. The
  dependency **moves** to `mcp>=2,<3` rather than widening to `<3`: this package
  imports `mcp.server.mcpserver`, absent in 1.x, so a range spanning both majors
  can resolve to a version that cannot import the server. That is precisely how
  dependabot's `mcp<3` proposal (#7) broke the build, and why it was closed
  rather than merged. mcp 2.x requires Python >=3.10, exactly this package's
  floor, so the support matrix is unchanged.

- **Rewrote the in-memory client test.** `create_connected_server_and_client_session`
  is genuinely gone from `mcp.shared.memory` — the one removal in this migration
  that needed new code rather than a rename, and the reason #7's CI failed for a
  _second_ reason beyond the server break.

  The replacement is `mcp.client.Client`, which accepts an `MCPServer` directly.
  It is better than what it replaces on two counts: no reaching through the
  private `_mcp_server` attribute, and the context manager initialises the
  session so the explicit `initialize()` call disappears. It remains a real
  client over in-memory transport rather than a direct call into the tool
  functions, which is the point of that file.

- **`__version__` now reads from installed metadata** instead of being a fourth
  hand-maintained copy. `test_packaging.py` already guarded all four sources —
  it exists because this repo shipped `__version__` 0.1.0 while everything else
  said 0.1.1 — so this removes a source of drift rather than replacing the check
  that catches it. `server.json` and `CITATION.cff` cannot be derived and are
  still asserted.

## 0.1.2

- **Fix broken installs against the `mcp` 2.0.0 SDK.** The dependency was an
  unbounded `"mcp"`. The MCP spec revision `2026-07-28` shipped alongside
  `mcp` 2.0.0 on the same day, so a clean `pip install ldraw-mcp` resolved the
  new major, in which `mcp.server.fastmcp` no longer exists (`FastMCP` is now
  `MCPServer`) — the server failed at import with
  `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. Now pinned
  `mcp<2`. Migrating to the 2.x API is separate work; the new spec's
  deprecations carry a twelve-month minimum window, and this server is stdio,
  which the stateless-transport changes do not touch.

## 0.1.1

- Publish to the official MCP registry (`server.json` + OIDC workflow) and MCP
  directories (Glama, Cursor via `.mcp.json`).
- `mcp-name` marker in README for PyPI-ownership verification.

## 0.1.0

- Initial release: `render_ldraw_file`, `render_ldraw_text`, `check_renderer`
  MCP tools; `ldraw-mcp-setup` installer for the LDraw library + ImportLDraw addon.
