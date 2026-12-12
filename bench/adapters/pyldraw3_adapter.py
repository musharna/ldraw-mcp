"""pyldraw3: its documented load path (load_model -> diagnostics + Model) and
Model.bill_of_materials, its catalog search, and its LDConfig colour tables.

load_model is used rather than read_model because it is the path that reports
problems (unknown part, unknown colour, reference cycle) as diagnostics; the
BOM itself is the same function either way.
"""

import os
import sys
import time
from importlib.metadata import version

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _common import attempt, part_key, run, timed
from ldraw.errors import InvalidColourValueError
from ldraw.model import load_model
from ldraw.part import colour_from_str
from ldraw.parts import Parts


def colour_of(row):
    # pyldraw3 gives a direct colour code None and its #RRGGBB as the name
    if row.colour_code is None:
        return (row.colour_name or "").upper()
    return row.colour_code


def bom_result(path, parts):
    res = load_model(path, parts)
    codes = [str(d.code) for d in res.diagnostics]
    out = {
        "diagnostics": [f"{d.code}: {d.message}" for d in res.diagnostics],
        "missing": sorted(
            part_key(str(d.offending_value))
            for d in res.diagnostics
            if str(d.code) == "model.unknown_part"
        ),
        "unknown_colours": sorted(
            int(d.offending_value)
            for d in res.diagnostics
            if str(d.code) == "model.unknown_colour"
        ),
        "cycle": "mpd.cycle" in codes,
    }
    if res.model is None:
        out["error"] = "; ".join(out["diagnostics"]) or "no model"
        return out
    out["rows"] = [
        [part_key(r.part), colour_of(r), r.quantity, r.description, r.colour_name]
        for r in res.model.bill_of_materials(parts=parts)
    ]
    return out


def colour_lookup(q, parts):
    """A colour token (code or 0x2RRGGBB) through its own parser and
    Parts.resolve_colour; anything else by the exact LDConfig name. Those are
    the lookups its API offers."""
    try:
        token = colour_from_str(q)
    except InvalidColourValueError:
        hit = parts.colours_by_name.get(q)
    else:
        hit = parts.resolve_colour(token)
        if hit.code is not None and hit.code not in parts.colours_by_code:
            hit = None  # resolve_colour hands an unknown code back bare
    return {"matches": [] if hit is None else [[hit.code, hit.name, hit.rgb]]}


def search_result(catalog, q, limit):
    hits = catalog.search(q)
    return {"parts": [part_key(e.code) for e in hits[:limit]], "total": len(hits)}


def work(job, out):
    t0 = time.perf_counter()
    parts = Parts(job["parts_lst"])
    out["setup_seconds"] = time.perf_counter() - t0
    for case in job["bom"]:
        out["bom"][case["id"]] = attempt(lambda c=case: bom_result(c["path"], parts))

    out["notes"].append(
        "colour lookup: colour_from_str + resolve_colour for codes, colours_by_name for names"
    )
    for q in job["colour"]:
        out["colour"][q] = attempt(lambda q=q: colour_lookup(q, parts))

    limit = job["search_limit"]
    t0 = time.perf_counter()
    catalog = parts.catalog  # categorises every part on first use
    out["speed"]["catalog_build_seconds"] = time.perf_counter() - t0
    for q in job["search"]:
        out["search"][q] = attempt(lambda q=q: search_result(catalog, q, limit))

    for cid in job["speed"]["bom"]:
        path = next(c["path"] for c in job["bom"] if c["id"] == cid)
        out["speed"]["bom:" + cid] = timed(
            lambda p=path: load_model(p, parts).model.bill_of_materials(parts=parts)
        )
    q = job["speed"]["search"]
    # a fresh Parts so the first search pays for building the catalog, as a
    # first search in a new process would
    fresh = Parts(job["parts_lst"])
    # the same call the correctness table ran: the whole match list, then the cut
    out["speed"]["search"] = timed(lambda: search_result(fresh.catalog, q, limit))
    out["speed"]["colour"] = timed(lambda: parts.colours_by_name.get("Dark_Blue"))


if __name__ == "__main__":
    run("pyldraw3", version("pyldraw3"), work)
