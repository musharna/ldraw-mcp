"""brickscape: its parts-list writer (what the `parts_list` MCP tool runs), its
`search_parts` MCP tool function, and its colour-name table.

`parts_list` and the MCP tools read brickscape's catalog tables (Rebrickable
CSVs that `brickscape setup` downloads). bench/run.py puts header-only copies
of those files in this run's temporary BRICKSCAPE_DATA, so nothing is
downloaded; they carry no part or price data, which the BOM does not use.
"""

import csv
import os
import sys
import tempfile
from importlib.metadata import version

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import attempt, part_key, run, timed
from brickscape import server
from brickscape.catalog import rgb
from brickscape.io.export import parts_list
from brickscape.plan import colours


def bom_result(path):
    out_dir = tempfile.mkdtemp(prefix="brickscape-bom-")
    parts_list(path, out_dir)
    with open(os.path.join(out_dir, "parts.csv"), newline="") as fh:
        rows = list(csv.DictReader(fh))
    return {
        "rows": [
            [
                part_key(r["part"]),
                int(r["ldraw_colour"]),
                int(r["quantity"]),
                r["description"],
                r["colour"],
            ]
            for r in rows
            if "ldraw_colour" in r
        ],
        # parts_list reports neither: a missing part is left out of the CSV
        "missing": None,
        "unknown_colours": None,
        "cycle": False,
    }


def _hex(code):
    found = rgb(code)
    return None if found is None else "#{:02X}{:02X}{:02X}".format(*found[:3])


def colour_lookup(q):
    """Its table maps a colour name (lower case, spaces) to a code;
    brickscape.catalog.rgb gives the code's RGB."""
    table = colours()
    if q.strip().lstrip("-").isdigit():
        code = int(q)
        hits = [[code, name, _hex(code)] for name, c in table.items() if c == code]
        return {"matches": hits[:1]}
    code = table.get(q.lower().replace("_", " "))
    return {"matches": [] if code is None else [[code, q, _hex(code)]]}


def search(q, limit):
    text = server.search_parts(query=q, limit=limit)
    lines = text.splitlines()
    total = int(lines[0].split()[0])
    hits = [ln[2:].split(":", 1)[0] for ln in lines[1:] if ln.startswith("- ")]
    return {"parts": [part_key(h) for h in hits], "total": total}


def work(job, out):
    out["setup_seconds"] = None  # nothing is loaded ahead of a call
    for case in job["bom"]:
        out["bom"][case["id"]] = attempt(lambda c=case: bom_result(c["path"]))

    out["notes"].append(
        "colour lookup: exact name or code in brickscape.plan.colours(), RGB from brickscape.catalog.rgb"
    )
    for q in job["colour"]:
        out["colour"][q] = attempt(lambda q=q: colour_lookup(q))

    limit = job["search_limit"]
    for q in job["search"]:
        out["search"][q] = attempt(lambda q=q: search(q, limit))

    for cid in job["speed"]["bom"]:
        path = next(c["path"] for c in job["bom"] if c["id"] == cid)
        out["speed"]["bom:" + cid] = timed(
            lambda p=path: parts_list(p, tempfile.mkdtemp())
        )
    q = job["speed"]["search"]
    server._INDEX.clear()  # its in-process index; the on-disk one is in BRICKSCAPE_DATA
    cache = os.path.join(os.environ["BRICKSCAPE_DATA"], "part_index.json")
    if os.path.exists(cache):
        os.remove(cache)
    out["speed"]["search"] = timed(lambda: search(q, limit))
    out["speed"]["colour"] = timed(lambda: colour_lookup("dark blue"))


if __name__ == "__main__":
    run("brickscape", version("brickscape"), work)
