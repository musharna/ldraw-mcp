"""ldraw-mcp (this repo): the functions behind its MCP tools, called directly.

The MCP layer around them is exercised separately by bench/mcp_probe.py.
"""

import os
import sys
from importlib.metadata import version
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import attempt, failure, part_key, run, timed

from ldraw_mcp import bom


def colour_of(row):
    code = row["color_code"]
    return row["color_rgb"] if 0x2000000 <= code <= 0x2FFFFFF else code


def bom_result(path, library):
    try:
        res = bom.bill_of_materials(path=Path(path), library=library)
    except bom.LDrawReferenceCycleError as exc:
        return {"error": failure(exc), "cycle": True}
    return {
        "rows": [
            [
                part_key(r["part"]),
                colour_of(r),
                r["quantity"],
                r["description"],
                r["color_name"],
            ]
            for r in res["rows"]
        ],
        "missing": [part_key(p) for p in res["parts_not_in_library"]],
        "unknown_colours": res["unknown_color_codes"],
        "cycle": False,
    }


def colour_result(q, library):
    res = bom.lookup_colour(q, library)
    return {"matches": [[m["code"], m["name"], m["rgb"]] for m in res["matches"]]}


def search_result(q, library, limit):
    res = bom.search_parts(q, library, limit)
    return {
        "parts": [part_key(p["part"]) for p in res["parts"]],
        "total": res["total_matches"],
    }


def work(job, out):
    library = Path(job["library"])
    limit = job["search_limit"]
    out["setup_seconds"] = None  # nothing is loaded ahead of a call
    for case in job["bom"]:
        out["bom"][case["id"]] = attempt(lambda c=case: bom_result(c["path"], library))
    for q in job["colour"]:
        out["colour"][q] = attempt(lambda q=q: colour_result(q, library))
    for q in job["search"]:
        out["search"][q] = attempt(lambda q=q: search_result(q, library, limit))

    # The part-header cache is module state: clear it so the first timed
    # search builds the index from cold, as a first search in a new process does.
    bom._HEADER_CACHE.clear()
    for cid in job["speed"]["bom"]:
        path = Path(next(c["path"] for c in job["bom"] if c["id"] == cid))
        out["speed"]["bom:" + cid] = timed(
            lambda p=path: bom.bill_of_materials(path=p, library=library)
        )
    q = job["speed"]["search"]
    out["speed"]["search"] = timed(lambda: bom.search_parts(q, library, limit))
    out["speed"]["colour"] = timed(lambda: bom.lookup_colour("dark blue", library))


if __name__ == "__main__":
    run("ldraw-mcp", version("ldraw-mcp"), work)
