#!/usr/bin/env python3
"""Head-to-head benchmark: ldraw-mcp against the LDraw tools it overlaps with.

    python3 bench/run.py            # set up (first run), run, print the tables
    python3 bench/run.py --write    # ... and write them into docs/BENCHMARK.md
    python3 bench/run.py --check    # ... and exit 1 if the correctness and
                                    #     coverage tables differ from the doc

Needs `uv` on PATH (it creates one virtualenv per tool under bench/.work/,
including a Python 3.9 one for pyldraw), network access for that first setup
only, and `dpkg-deb` (or Python 3.14+, or the `zstandard` module) to unpack
the LDraw library from Ubuntu's ldraw-parts package.

The tools themselves run offline: every tool process starts with
bench/netguard/sitecustomize.py, which refuses and logs every outbound
connection, and with HOME, XDG_* and the tools' own data directories pointed
at a temporary directory, so nothing reads or writes the real home folder and
nothing is installed into a real Blender (no tool here is asked to render).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
WORK = HERE / ".work"
DOC = REPO / "docs" / "BENCHMARK.md"
GUARD_DIR = HERE / "netguard"

# The LDraw parts library as Ubuntu 24.04 ships it (LDraw.org update 2023-03,
# CC BY 4.0). library.ldraw.org itself is the canonical source, but a pinned
# distro package keeps every run on byte-identical parts and models.
LIB_DEB_URL = "https://archive.ubuntu.com/ubuntu/pool/multiverse/l/ldraw-parts/ldraw-parts_2303+ds-1_all.deb"
LIB_DEB_SHA256 = "28a96c6bd943d2acdb85d7b4f837c42898d634def1d8ce3b022dcdb8065950d5"

TOOLS = {
    "ldraw-mcp": {"python": "3.13", "install": ["-e", str(REPO)], "mcp": "ldraw-mcp"},
    "pyldraw3": {
        "python": "3.13",
        "install": ["-r", str(HERE / "requirements-pyldraw3.txt")],
    },
    "brickscape": {
        "python": "3.13",
        "install": ["-r", str(HERE / "requirements-brickscape.txt")],
        "mcp": "brickscape-mcp",
    },
    # pyldraw 0.8.2 imports `imp` (gone in 3.12) and attrdict (broken on 3.10+),
    # and its setup.py takes its version from TAG_NAME.
    "pyldraw": {
        "python": "3.9",
        "install": ["-r", str(HERE / "requirements-pyldraw.txt")],
        "env": {"TAG_NAME": "0.8.2"},
    },
}

BEGIN, END = "<!-- bench:results:begin -->", "<!-- bench:results:end -->"
SBEGIN, SEND = "<!-- bench:speed:begin -->", "<!-- bench:speed:end -->"


def sh(cmd, env=None, **kw):
    return subprocess.run(cmd, check=True, env=env, **kw)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def collapse(text):
    return " ".join(text.split()) if isinstance(text, str) else text


# --------------------------------------------------------------------------
# setup
# --------------------------------------------------------------------------


def venv_python(tool: str) -> Path:
    return WORK / "venvs" / tool / "bin" / "python"


def setup_venvs(force: bool) -> dict[str, str]:
    if not shutil.which("uv"):
        sys.exit("bench needs `uv` on PATH (https://docs.astral.sh/uv/)")
    freeze = {}
    for tool, spec in TOOLS.items():
        target = WORK / "venvs" / tool
        stamp = target / ".bench-installed"
        if force and target.exists():
            shutil.rmtree(target)
        if not stamp.exists():
            print(f"[setup] {tool}: Python {spec['python']} virtualenv", flush=True)
            sh(["uv", "venv", "-q", "--python", spec["python"], str(target)])
            env = {**os.environ, **spec.get("env", {})}
            sh(
                [
                    "uv",
                    "pip",
                    "install",
                    "-q",
                    "--python",
                    str(target / "bin" / "python"),
                    *spec["install"],
                ],
                env=env,
            )
            stamp.write_text("ok\n")
        out = subprocess.run(
            ["uv", "pip", "freeze", "--python", str(target / "bin" / "python")],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        freeze[tool] = out
    return freeze


def _extract_deb(deb: Path, dest: Path) -> None:
    """Unpack a .deb's data member into dest: dpkg-deb, else zstd in Python."""
    if shutil.which("dpkg-deb"):
        sh(["dpkg-deb", "-x", str(deb), str(dest)])
        return
    data = deb.read_bytes()
    if not data.startswith(b"!<arch>\n"):
        sys.exit(f"{deb} is not a .deb (ar) archive")
    pos = 8
    while pos < len(data):
        name = data[pos : pos + 16].decode().strip().rstrip("/")
        size = int(data[pos + 48 : pos + 58].decode().strip())
        body = data[pos + 60 : pos + 60 + size]
        pos += 60 + size + (size % 2)
        if not name.startswith("data.tar"):
            continue
        if name.endswith(".zst"):
            try:
                from compression import zstd  # Python 3.14+

                raw = zstd.decompress(body)
            except ImportError:
                try:
                    import zstandard
                except ImportError:
                    sys.exit(
                        "unpacking ldraw-parts needs dpkg-deb, Python 3.14+, or `pip install zstandard`"
                    )
                raw = zstandard.ZstdDecompressor().decompressobj().decompress(body)
            body, mode = raw, "r:"
        else:
            mode = "r:*"
        import io

        with tarfile.open(fileobj=io.BytesIO(body), mode=mode) as tar:
            tar.extractall(dest, filter="data")
        return
    sys.exit(f"no data.tar member in {deb}")


def setup_library() -> Path:
    """bench/.work/library: the LDraw library plus a parts.lst.

    parts.lst (the index pyldraw and pyldraw3 read) is not in the LDraw
    distribution; LDraw's own `mklist` makes it. pymklist, the Python port
    pyldraw depends on, makes it here, from the same part headers every tool
    reads.
    """
    lib = WORK / "library"
    if (lib / "parts.lst").exists():
        return lib
    deb = WORK / "ldraw-parts_2303+ds-1_all.deb"
    if not deb.exists() or sha256(deb) != LIB_DEB_SHA256:
        print(
            "[setup] downloading the LDraw library (ldraw-parts 2303, 53 MB)",
            flush=True,
        )
        tmp = deb.with_suffix(".part")
        with (
            urllib.request.urlopen(LIB_DEB_URL, timeout=300) as r,  # nosec B310 - LIB_DEB_URL is a module constant, https://, and the bytes are checked against LIB_DEB_SHA256 below
            open(tmp, "wb") as w,
        ):
            shutil.copyfileobj(r, w)
        got = sha256(tmp)
        if got != LIB_DEB_SHA256:
            tmp.unlink()
            sys.exit(f"ldraw-parts download sha256 {got} != pinned {LIB_DEB_SHA256}")
        tmp.rename(deb)
    unpacked = WORK / "ldraw-parts"
    if unpacked.exists():
        shutil.rmtree(unpacked)
    _extract_deb(deb, unpacked)
    shutil.rmtree(lib, ignore_errors=True)
    shutil.move(str(unpacked / "usr" / "share" / "ldraw"), str(lib))
    shutil.rmtree(unpacked)
    sh(
        [
            str(venv_python("pyldraw")),
            "-c",
            "import sys; from mklist.generate import generate_parts_lst as g; g('description', sys.argv[1], sys.argv[2])",
            str(lib / "parts"),
            str(lib / "parts.lst"),
        ]
    )
    return lib


# --------------------------------------------------------------------------
# inputs
# --------------------------------------------------------------------------

LARGE_PARTS = ("3001", "3002", "3003", "3004", "3005")
LARGE_COLOURS = (1, 2, 4, 14, 0)


def make_large_mpd(path: Path, subs=100, lines=50):
    """100 sub-models, each placed 5 times (once per LARGE_COLOURS), each
    holding 50 parts: even lines colour 16 (inherits), odd lines colour 15.
    Returns the answer by construction."""
    ident = "1 0 0 0 1 0 0 0 1"
    out = ["0 FILE main.ldr", "0 s01: generated, 25,000 parts"]
    for i in range(subs):
        for k, c in enumerate(LARGE_COLOURS):
            out.append(f"1 {c} {i * 20} 0 {k * 20} {ident} sub_{i:03d}.ldr")
    out.append("0 NOFILE")
    for i in range(subs):
        out.append(f"0 FILE sub_{i:03d}.ldr")
        for j in range(lines):
            colour = 16 if j % 2 == 0 else 15
            out.append(f"1 {colour} 0 {-8 * j} 0 {ident} {LARGE_PARTS[j % 5]}.dat")
        out.append("0 NOFILE")
    path.write_text("\n".join(out) + "\n")
    expect = Counter()
    for _ in range(subs):
        for c in LARGE_COLOURS:
            for j in range(lines):
                expect[(LARGE_PARTS[j % 5], c if j % 2 == 0 else 15)] += 1
    return [[p, c, n] for (p, c), n in sorted(expect.items(), key=str)]


def prepare_inputs(cases, lib: Path, dest: Path):
    """Copy every input into dest; the same bytes go to every tool."""
    shutil.copytree(HERE / "cases", dest / "cases")
    (dest / "generated").mkdir()
    jobs = []
    for case in cases["bom"]:
        f = case["file"]
        if f.startswith("@library/"):
            src = lib / f[len("@library/") :]
            if sha256(src) != case["sha256"]:
                sys.exit(f"{src} does not match its pinned sha256")
            path = dest / "public" / src.name
            path.parent.mkdir(exist_ok=True)
            shutil.copy(src, path)
        elif f.startswith("@generated/"):
            path = dest / "generated" / f[len("@generated/") :]
            case["expect"] = {"rows": make_large_mpd(path)}
        else:
            path = dest / f
        jobs.append({"id": case["id"], "path": str(path)})
    return jobs


# --------------------------------------------------------------------------
# running the tools
# --------------------------------------------------------------------------


def mock_brickscape_data(data: Path):
    """What `brickscape setup` would download, with headers and no rows."""
    rb = data / "rebrickable"
    rb.mkdir(parents=True)
    for name, header in (
        ("parts", "part_num,name,part_cat_id,part_material"),
        ("colors", "id,name,rgb,is_trans"),
        ("elements", "element_id,part_num,color_id,design_id"),
    ):
        with gzip.open(rb / f"{name}.csv.gz", "wt") as fh:
            fh.write(header + "\n")
    (data / "ldcad" / "bench-mock" / "parts").mkdir(parents=True)


def tool_env(tmp: Path, lib: Path, guard=True) -> dict:
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TMPDIR": str(tmp),
        "LANG": "C.UTF-8",
        "LDRAW_LIBRARY_PATH": str(lib),
        "LDRAW_PARTS_LST": str(lib / "parts.lst"),
        "BRICKSCAPE_DATA": str(tmp / "brickscape-data"),
        "BRICKSCAPE_OUT": str(tmp / "brickscape-out"),
        "BRICKSCAPE_NO_AUTO_SETUP": "1",
        "BENCH_NET_LOG": str(tmp / "network.log"),
    }
    if guard:
        env["PYTHONPATH"] = str(GUARD_DIR)
    return env


def run_adapter(tool: str, job: dict, lib: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"bench-{tool}-") as td:
        tmp = Path(td)
        mock_brickscape_data(tmp / "brickscape-data")
        job_path, out_path = tmp / "job.json", tmp / "out.json"
        job_path.write_text(json.dumps(job))
        adapter = HERE / "adapters" / f"{tool.replace('-', '_')}_adapter.py"
        print(f"[run] {tool}", flush=True)
        proc = subprocess.run(
            [str(venv_python(tool)), str(adapter), str(job_path), str(out_path)],
            env=tool_env(tmp, lib),
            cwd=tmp,
            capture_output=True,
            text=True,
            check=False,  # a crashed adapter is reported below, with its stderr
        )
        if not out_path.exists():
            return {
                "tool": tool,
                "adapter_error": f"exit {proc.returncode}\n{proc.stderr[-3000:]}",
            }
        return json.loads(out_path.read_text())


def run_mcp_probes(lib: Path, inputs: Path) -> dict:
    pyramid = str(inputs / "public" / "pyramid.ldr")
    calls = {
        "ldraw-mcp": [
            ("bill_of_materials", {"path": pyramid}, "with the LDraw library")
        ],
        "brickscape": [
            (
                "study_reference",
                {"path": pyramid},
                "without brickscape's downloaded data",
            ),
            (
                "study_reference",
                {"path": pyramid},
                "with header-only stand-ins for that data",
            ),
        ],
    }
    results = {}
    for tool, todo in calls.items():
        results[tool] = []
        for i, (name, args, label) in enumerate(todo):
            with tempfile.TemporaryDirectory(prefix=f"bench-mcp-{tool}-") as td:
                tmp = Path(td)
                if "header-only" in label:
                    mock_brickscape_data(tmp / "brickscape-data")
                out = tmp / "probe.json"
                server = WORK / "venvs" / tool / "bin" / TOOLS[tool]["mcp"]
                print(f"[mcp] {tool}: {name} ({label})", flush=True)
                subprocess.run(
                    [
                        str(venv_python(tool)),
                        str(HERE / "mcp_probe.py"),
                        str(out),
                        str(server),
                        name,
                        json.dumps(args),
                    ],
                    env=tool_env(tmp, lib),
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    check=False,  # the probe's JSON (or its absence) is the result
                    timeout=300,
                )
                res = (
                    json.loads(out.read_text())
                    if out.exists()
                    else {"probe_error": "probe wrote nothing"}
                )
                log = tmp / "network.log"
                res["network_attempts"] = (
                    log.read_text().splitlines() if log.exists() else []
                )
                res["label"] = label
                results[tool].append(res)
    return results


# --------------------------------------------------------------------------
# scoring
# --------------------------------------------------------------------------

PASS, PARTIAL, FAIL, NA = "pass", "partial", "FAIL", "n/a"


def _fmt_key(k):
    return f"{k[0]}/{k[1]}"


def _diff(expected: Counter, got: Counter) -> str:
    bits = []
    for k in sorted(set(expected) | set(got), key=str):
        e, g = expected.get(k, 0), got.get(k, 0)
        if e != g:
            bits.append(f"{_fmt_key(k)} {g} (want {e})")
    more = f" +{len(bits) - 3} more" if len(bits) > 3 else ""
    return "; ".join(bits[:3]) + more


def describe(lib: Path, part: str):
    f = lib / "parts" / f"{part}.dat"
    if not f.exists():
        return None
    first = f.read_text(encoding="utf-8", errors="replace").splitlines()[0]
    return collapse(first.removeprefix("0"))


def score_bom(case: dict, res: dict, lib: Path) -> tuple[str, str]:
    """(verdict, note) for one tool on one BOM case."""
    exp = case["expect"]
    if res is None:
        return NA, "not run"
    if exp.get("cycle"):
        if res.get("cycle"):
            extra = "; also returns partial counts" if res.get("rows") else ""
            return PASS, "reports the cycle" + extra
        if res.get("error"):
            return FAIL, "error, cycle not named: " + res["error"]
        n = sum(r[2] for r in res.get("rows", []))
        return FAIL, f"no cycle reported; returned {n} part{'s' if n != 1 else ''}"
    if res.get("error"):
        return FAIL, res["error"]
    rows = res.get("rows") or []
    # The row's key in the shape the tool reports: pyldraw gives description and
    # quantity only, the others part and colour. Every check below runs on the
    # key, so neither shape can skip one.
    if rows and rows[0][0] is None:  # pyldraw: description + quantity only

        def key_of(part, colour, description):
            return (collapse(description), "*")

        prefix = "by description: "
        verdict, note = (
            PARTIAL,
            "counts right; no part numbers or colours in its output",
        )
        want_keys = [key_of(None, None, describe(lib, p)) for p, _c, _n in exp["rows"]]
    else:

        def key_of(part, colour, description):
            return (part, colour)

        prefix = ""
        verdict, note = PASS, ""
        want_keys = [key_of(p, c, None) for p, c, _n in exp["rows"]]
    keys = [key_of(r[0], r[1], r[3]) for r in rows]
    dup = [k for k, n in Counter(keys).items() if n > 1]
    if dup:
        return FAIL, f"{prefix}one row split over several: {_fmt_key(dup[0])}"
    got, want = Counter(), Counter()
    for k, r in zip(keys, rows, strict=True):
        got[k] += r[2]
    for k, (_p, _c, n) in zip(want_keys, exp["rows"], strict=True):
        want[k] += n
    if got != want:
        return FAIL, prefix + _diff(want, got)
    for field, label in (
        ("missing", "missing part"),
        ("unknown_colours", "unknown colour"),
    ):
        if field in exp:
            if res.get(field) is None:
                return (
                    PARTIAL if verdict == PASS else verdict,
                    f"counted; {label} not named",
                )
            if sorted(res[field]) != sorted(exp[field]):
                return FAIL, f"named {res[field]}, want {exp[field]}"
            note = f"counted and named the {label}"
    return verdict, note


def score_names(cases: dict, res: dict) -> tuple[str, str]:
    spec = cases["names"]
    got = (res.get("bom") or {}).get(spec["case"]) or {}
    rows = got.get("rows")
    if not rows:
        return FAIL, got.get("error", "no rows")
    if rows[0][0] is None:
        descs = sorted(str(collapse(r[3])) for r in rows)
        want = sorted(spec["description"].values())
        return (
            (PARTIAL, "descriptions only, no colour names")
            if descs == want
            else (FAIL, f"descriptions {descs}")
        )
    bad = []
    for part, _colour, _qty, desc, cname in rows:
        if collapse(desc) != spec["description"].get(part):
            bad.append(f"{part} description {desc!r}")
    for part, colour, _qty, desc, cname in rows:
        want = spec["colour_name"].get(str(colour))  # None: a colour c01 does not hold
        if want is None or cname is None or collapse(cname).lower() != want.lower():
            bad.append(f"colour {colour} name {cname!r}")
    return (FAIL, "; ".join(bad)) if bad else (PASS, "")


def score_colour(case: dict, res: dict) -> tuple[str, str]:
    if res is None or "unsupported" in res:
        return NA, (res or {}).get("unsupported", "not run")
    if "error" in res:
        return FAIL, res["error"]
    m = res["matches"]
    e = case["expect"]
    codes = [x[0] for x in m]
    if e.get("empty"):
        return (PASS, "no match") if not m else (FAIL, f"matched {codes[:3]}")
    if not m:
        return FAIL, "no match"
    if "codes_first" in e and codes[0] != e["codes_first"][0]:
        return FAIL, f"first match {codes[0]}"
    if "codes_include" in e and not set(e["codes_include"]) <= set(codes):
        return FAIL, f"matched {codes[:5]}"
    if "rgb_first" in e and (m[0][2] or "").upper() != e["rgb_first"]:
        return FAIL, f"rgb {m[0][2]}"
    if "rgb" in e:
        for code, rgb in e["rgb"].items():
            hit = next((x for x in m if str(x[0]) == code), None)
            if hit is None or hit[2] is None:
                return PARTIAL, "code right, no RGB"
            if hit[2].upper() != rgb:
                return FAIL, f"rgb {hit[2]}"
    note = f"{len(m)} matches" if len(m) > 1 else ""
    return PASS, note


def score_search(case: dict, res: dict, limit: int) -> tuple[str, str]:
    if res is None or "unsupported" in res:
        return NA, (res or {}).get("unsupported", "not run")
    if "error" in res:
        return FAIL, res["error"]
    parts, total = res["parts"], res["total"]
    if case["target"] in parts:
        return PASS, f"#{parts.index(case['target']) + 1} of {total}"
    if total > limit:
        return FAIL, f"not in the first {limit} of {total}"
    return FAIL, f"not found ({total} matches)"


# --------------------------------------------------------------------------
# self-test: the scorer and the guard must be able to fail
# --------------------------------------------------------------------------


def _keyed_rows(exp):
    """The known answer as the part/colour-keyed rows three adapters emit."""
    return [[p, c, n, None, None] for p, c, n in exp["rows"]]


def _described_rows(exp, lib):
    """The known answer as pyldraw's rows: one per description, no part or colour."""
    by_desc = Counter()
    for part, _colour, qty in exp["rows"]:
        by_desc[describe(lib, part)] += qty
    return [[None, None, n, d, None] for d, n in by_desc.items()]


def _result(exp, rows):
    """An adapter result carrying `rows` and every field the case asks to be named."""
    return {
        "rows": json.loads(json.dumps(rows)),
        "missing": exp.get("missing"),
        "unknown_colours": exp.get("unknown_colours"),
        "cycle": False,
    }


def selftest(lib: Path | None):
    """Controls for the bench's own checks (CLAUDE.md section 2).

    The scorer must pass the exact answer and fail a wrong one in the same
    breath, and the network guard must refuse a connection that goes through
    with the guard off. Runs before every benchmark; a broken control stops it.
    """
    cases = json.loads((HERE / "cases.json").read_text())
    lib = lib or Path("/nonexistent")  # no library: every description is None
    for case in cases["bom"]:
        exp = case["expect"]
        if exp == "@generated":
            continue
        if exp.get("cycle"):
            ok = {"cycle": True}
            bad = {"rows": [["3001", 4, 99, None, None]], "cycle": False}
            assert score_bom(case, ok, lib)[0] == PASS, case["id"]
            assert score_bom(case, bad, lib)[0] == FAIL, case["id"]
            continue
        # Both row shapes score_bom reads, each beside a wrong count: keyed by
        # part and colour (three tools), and by description only (pyldraw).
        for shape, rows, right in (
            ("keyed", _keyed_rows(exp), PASS),
            ("by description", _described_rows(exp, lib), PARTIAL),
        ):
            ok = _result(exp, rows)
            bad = _result(exp, rows)
            bad["rows"][0][2] += 1
            assert score_bom(case, ok, lib)[0] == right, (case["id"], shape)
            assert score_bom(case, bad, lib)[0] == FAIL, (case["id"], shape)
        # Every field a case asks a tool to name, left unnamed: counted, not named.
        for field in ("missing", "unknown_colours"):
            if field in exp:
                silent = dict(_result(exp, _keyed_rows(exp)), **{field: None})
                assert score_bom(case, silent, lib)[0] == PARTIAL, (case["id"], field)
    # c05's one row (3001, colour 4, 3) split 2 + 1: right total, wrong rows,
    # in each shape. The total alone cannot tell, so only the split check can.
    c05 = next(c for c in cases["bom"] if c["id"] == "c05_names")
    for shape, rows in (
        ("keyed", _keyed_rows(c05["expect"])),
        ("by description", _described_rows(c05["expect"], lib)),
    ):
        assert len(rows) == 1 and rows[0][2] == 3, shape
        split = _result(
            c05["expect"],
            [[*rows[0][:2], 2, *rows[0][3:]], [*rows[0][:2], 1, *rows[0][3:]]],
        )
        assert score_bom(c05, split, lib)[0] == FAIL, f"a split row must fail ({shape})"
    # Names: the right ones pass; a colour the answer does not map fails, not crashes.
    spec = cases["names"]
    named = [
        [p, c, n, spec["description"][p], spec["colour_name"][str(c)]]
        for p, c, n in next(c for c in cases["bom"] if c["id"] == spec["case"])[
            "expect"
        ]["rows"]
    ]
    assert score_names(cases, {"bom": {spec["case"]: {"rows": named}}})[0] == PASS
    stray = [*named, ["3001", 9999, 1, spec["description"]["3001"], "Unknown"]]
    assert score_names(cases, {"bom": {spec["case"]: {"rows": stray}}})[0] == FAIL

    probe = (
        "import socket, sys\n"
        "try:\n"
        "    socket.create_connection(('192.0.2.1', 9), timeout=0.01)\n"
        "except OSError as e:\n"
        "    print('refused' if 'bench network guard' in str(e) else 'other:' + type(e).__name__)\n"
        "else:\n"
        "    print('connected')\n"
        "print(getattr(sys.modules.get('sitecustomize'), 'GUARD_ACTIVE', False))\n"
    )
    with tempfile.TemporaryDirectory() as td:
        env = tool_env(Path(td), lib or Path(td))
        on = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        env.pop("PYTHONPATH")
        off = subprocess.run(
            [sys.executable, "-c", probe],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
        logged = (
            (Path(td) / "network.log").read_text()
            if (Path(td) / "network.log").exists()
            else ""
        )
    # 192.0.2.1 is TEST-NET-1: never routed, so with the guard off the attempt
    # times out or is refused by the OS, which is an OSError that is NOT ours.
    assert on == ["refused", "True"], f"guard on: {on}"
    assert off[0] != "refused" and off[1] == "False", f"guard off: {off}"
    assert "192.0.2.1" in logged, "the guard did not log the attempt"
    print("[selftest] scorer and network guard controls hold", flush=True)


# --------------------------------------------------------------------------
# report
# --------------------------------------------------------------------------

MARK = {PASS: "✓", PARTIAL: "◐", FAIL: "✗", NA: "–"}


def sanitise(text: str, lib: Path) -> str:
    """No machine-specific path reaches the doc: the tables must match on any host."""
    text = text.replace(str(lib), "$LDRAW_LIBRARY_PATH").replace(str(REPO), "<repo>")
    return re.sub(r"(/private)?/(tmp|var/folders)/\S*?bench-[\w-]+?/", "<tmp>/", text)


def cell(verdict, note):
    return f"{MARK[verdict]} {note}".strip()


def table(header, rows):
    out = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join("---" for _ in header) + "|",
    ]
    out += [
        "| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows
    ]
    return "\n".join(out)


def build_report(cases, results, probes, lib):
    tools = list(TOOLS)
    lines = []
    tally = {t: Counter() for t in tools}

    lines.append("#### Bill of materials: correctness against the known answer\n")
    rows = []
    for case in cases["bom"]:
        row = [f"`{case['id']}` {case['why']}"]
        for t in tools:
            v, n = score_bom(case, (results[t].get("bom") or {}).get(case["id"]), lib)
            tally[t][v] += 1
            row.append(cell(v, n))
        rows.append(row)
    rows.append(
        ["**pass / partial / fail**"]
        + [
            f"**{tally[t][PASS]} / {tally[t][PARTIAL]} / {tally[t][FAIL]}**"
            for t in tools
        ]
    )
    lines.append(table(["case"] + tools, rows))

    lines.append("\n#### Names on the rows (c01, library present)\n")
    lines.append(
        table(
            ["check"] + tools,
            [
                ["part description and colour name"]
                + [cell(*score_names(cases, results[t])) for t in tools]
            ],
        )
    )

    lines.append("\n#### Colour lookup\n")
    rows = []
    for case in cases["colour"]:
        rows.append(
            [f"`{case['query']}` {case['why']}"]
            + [
                cell(
                    *score_colour(
                        case, (results[t].get("colour") or {}).get(case["query"])
                    )
                )
                for t in tools
            ]
        )
    lines.append(table(["query"] + tools, rows))

    lines.append(
        f"\n#### Part search (target in the first {cases['search_limit']} results)\n"
    )
    rows = []
    for case in cases["search"]:
        rows.append(
            [f"`{case['query']}` → {case['target']} ({case['why']})"]
            + [
                cell(
                    *score_search(
                        case,
                        (results[t].get("search") or {}).get(case["query"]),
                        cases["search_limit"],
                    )
                )
                for t in tools
            ]
        )
    lines.append(table(["query"] + tools, rows))

    lines.append("\n#### MCP server, driven over stdio (pyramid.ldr)\n")
    rows = []
    for t in tools:
        if t not in probes:
            rows.append([t, "–", "not an MCP server (Python library / CLI)", "–"])
            continue
        for p in probes[t]:
            if "probe_error" in p:
                rows.append([t, p["label"], "✗ " + p["probe_error"], "–"])
                continue
            text = sanitise(" ".join(p["text"]), lib)
            text = re.sub(r"^Error executing tool \w+: ", "", text)
            summary = text.splitlines()[0][:160] if text else ""
            if t == "ldraw-mcp" and not p["is_error"]:
                summary = (
                    f"total_parts = {(p.get('structured') or {}).get('total_parts')}"
                )
            status = ("✗ error: " if p["is_error"] else "✓ ") + summary
            rows.append(
                [t, p["label"], status, f"{len(p['tools'])}: " + ", ".join(p["tools"])]
            )
    lines.append(
        table(
            [
                "server",
                "condition",
                f"`{'bill_of_materials'}` / `study_reference` result",
                "tools listed",
            ],
            rows,
        )
    )

    lines.append("\n#### Offline check\n")
    rows = []
    for t in tools:
        attempts = list(results[t].get("network_attempts", []))
        for p in probes.get(t, []):
            attempts += p.get("network_attempts", [])
        rows.append(
            [
                t,
                "yes" if results[t].get("guard_active") else "**NO**",
                str(len(attempts)) + (f" ({attempts[0]})" if attempts else ""),
            ]
        )
    lines.append(
        table(["tool", "network guard active", "connection attempts refused"], rows)
    )
    return sanitise("\n".join(lines) + "\n", lib)


def build_speed(results, freeze):
    tools = list(TOOLS)

    def ms(x):
        if x is None:
            return "–"
        if x < 1e-3:
            return f"{x * 1e6:.1f} µs"
        return f"{x * 1000:.2f} ms" if x < 1 else f"{x:.2f} s"

    def setup(t):
        s = results[t].get("setup_seconds")
        return "none: reads files per call" if s is None else ms(s)

    def get(t, key, field="median"):
        v = (results[t].get("speed") or {}).get(key)
        return None if v is None else v[field] if isinstance(v, dict) else v

    rows = [
        ["load a library index before the first call (one-off)"]
        + [setup(t) for t in tools],
        ["BOM `p01_car` (61 parts), median"]
        + [ms(get(t, "bom:p01_car")) for t in tools],
        ["BOM `s01_large_mpd` (25,000 parts), first call"]
        + [ms(get(t, "bom:s01_large_mpd", "first")) for t in tools],
        ["BOM `s01_large_mpd`, median"]
        + [ms(get(t, "bom:s01_large_mpd")) for t in tools],
        ["part search, first call in a fresh process state"]
        + [ms(get(t, "search", "first")) for t in tools],
        ["part search, median after that"] + [ms(get(t, "search")) for t in tools],
        ["colour lookup by name, median"] + [ms(get(t, "colour")) for t in tools],
    ]
    pins = []
    for t in tools:
        v = results[t].get("version", "?")
        py = results[t].get("python", "?")
        pins.append(f"{t} {v} (Python {py})")
    head = (
        f"Measured on {platform.machine()} Linux, {os.cpu_count()} CPUs, one process per tool, "
        f"wall-clock `perf_counter` inside the process (interpreter start-up excluded). "
        f"Versions: {'; '.join(pins)}.\n\n"
    )
    return head + table(["operation"] + tools, rows) + "\n"


def splice(text, begin, end, body):
    pat = re.compile(re.escape(begin) + r".*?" + re.escape(end), re.DOTALL)
    if not pat.search(text):
        sys.exit(f"{DOC} has no {begin} ... {end} block")
    return pat.sub(lambda _m: f"{begin}\n{body}{end}", text)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument(
        "--write", action="store_true", help="write the tables into docs/BENCHMARK.md"
    )
    ap.add_argument(
        "--check",
        action="store_true",
        help="exit 1 if the correctness tables differ from the doc",
    )
    ap.add_argument(
        "--reinstall", action="store_true", help="rebuild the tool virtualenvs"
    )
    args = ap.parse_args()

    selftest(None)
    WORK.mkdir(exist_ok=True)
    freeze = setup_venvs(args.reinstall)
    lib = setup_library()
    selftest(lib)

    cases = json.loads((HERE / "cases.json").read_text())
    with tempfile.TemporaryDirectory(prefix="bench-inputs-") as td:
        inputs = Path(td)
        jobs = prepare_inputs(cases, lib, inputs)
        job = {
            "library": str(lib),
            "parts_lst": str(lib / "parts.lst"),
            "bom": jobs,
            "colour": [c["query"] for c in cases["colour"]],
            "search": [c["query"] for c in cases["search"]],
            "search_limit": cases["search_limit"],
            "speed": {"bom": ["p01_car", "s01_large_mpd"], "search": "brick 2 x 4"},
        }
        results = {t: run_adapter(t, job, lib) for t in TOOLS}
        probes = run_mcp_probes(lib, inputs)

    broken = {
        t: r["adapter_error"] for t, r in results.items() if r.get("adapter_error")
    }
    out_dir = WORK / "results"
    out_dir.mkdir(exist_ok=True)
    (out_dir / "raw.json").write_text(
        json.dumps(
            {"results": results, "probes": probes, "freeze": freeze},
            indent=1,
            default=str,
        )
    )

    report = build_report(cases, results, probes, lib)
    speed = build_speed(results, freeze)
    print("\n" + report + "\n" + speed)
    print(f"raw results: {out_dir / 'raw.json'}")
    if broken:
        for t, e in broken.items():
            print(f"\n[adapter error] {t}:\n{e}", file=sys.stderr)
        sys.exit(2)
    if not all(r.get("guard_active") for r in results.values()):
        sys.exit("the network guard was not active in every tool process")

    doc = DOC.read_text()
    if args.check:
        current = re.search(
            re.escape(BEGIN) + r"\n(.*?)" + re.escape(END), doc, re.DOTALL
        )
        if current is None or current.group(1) != report:
            print(
                f"\n{DOC.relative_to(REPO)}: correctness tables differ from this run (rerun with --write)",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"{DOC.relative_to(REPO)}: correctness tables match this run")
    if args.write:
        doc = splice(doc, BEGIN, END, report)
        doc = splice(doc, SBEGIN, SEND, speed)
        DOC.write_text(doc)
        print(f"wrote {DOC.relative_to(REPO)}")


if __name__ == "__main__":
    main()
