"""pyldraw 0.8.2: its `ldr2inv` inventory tool and its LDConfig colour tables.

ldr2inv writes `<description> <count>` lines: no part number, no colour. The
rows below therefore carry only a description and a quantity, and run.py
scores pyldraw on part counts by description, never on colours.
pyldraw has no part search.

Python 3.9: pyldraw only runs there.
"""

import os
import sys
import tempfile
import time
from importlib.metadata import version

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import attempt, run, timed
from ldraw.parts import Parts
from ldraw.tools.ldr2inv import ldr2inv


def inventory(path):
    fd, inv = tempfile.mkstemp(suffix=".inv")
    os.close(fd)
    ldr2inv(path, inv)
    rows = []
    with open(inv, encoding="utf-8") as fh:
        for line in fh:
            name, _, qty = line.rstrip("\n").rpartition(" ")
            rows.append([None, None, int(qty), name.strip(), None])
    return rows


def bom_result(path):
    try:
        rows = inventory(path)
    except SystemExit as exc:  # ldr2inv exits on a file it cannot read
        return {"error": f"SystemExit({exc.code})"}
    return {"rows": rows, "missing": None, "unknown_colours": None, "cycle": False}


def colour_lookup(q, parts):
    """By code, or by the exact LDConfig name: the lookups its API offers."""
    try:
        hit = parts.colours_by_code.get(int(q, 0))
    except ValueError:
        hit = parts.colours_by_name.get(q)
    return {"matches": [] if hit is None else [[hit.code, hit.name, hit.rgb]]}


def work(job, out):
    t0 = time.perf_counter()
    parts = Parts(job["parts_lst"])
    out["setup_seconds"] = time.perf_counter() - t0
    for case in job["bom"]:
        out["bom"][case["id"]] = attempt(lambda c=case: bom_result(c["path"]))

    out["notes"].append(
        "colour lookup: by code or exact LDConfig name (colours_by_code / colours_by_name)"
    )
    for q in job["colour"]:
        out["colour"][q] = attempt(lambda q=q: colour_lookup(q, parts))

    for q in job["search"]:
        out["search"][q] = {"unsupported": "no part search in pyldraw 0.8.2"}

    for cid in job["speed"]["bom"]:
        path = next(c["path"] for c in job["bom"] if c["id"] == cid)
        out["speed"]["bom:" + cid] = timed(lambda p=path: inventory(p))
    out["speed"]["colour"] = timed(lambda: parts.colours_by_name.get("Dark_Blue"))


if __name__ == "__main__":
    run("pyldraw", version("pyldraw"), work)
