"""Shared plumbing for the per-tool adapters.

Each adapter runs inside its own tool's virtualenv (the tools install
conflicting top-level `ldraw` packages and need different Pythons), reads the
job bench/run.py wrote, calls the tool's own public API on every input, and
writes what the tool returned as JSON. Adapters translate only the SHAPE of
the answer (a CSV, a dataclass, a text block) into rows; they never repair a
count, so a wrong answer stays wrong.

Python 3.9 compatible: pyldraw 0.8.2 only runs there.
"""

import json
import os
import statistics
import sys
import time
import traceback


def load_job():
    if len(sys.argv) != 3:
        sys.exit("usage: adapter.py JOB.json OUT.json")
    with open(sys.argv[1]) as fh:
        return json.load(fh)


def guard_active():
    mod = sys.modules.get("sitecustomize")
    return bool(getattr(mod, "GUARD_ACTIVE", False))


def part_key(name):
    """`S\\3001.DAT` -> `s/3001`: case, separator and the .dat suffix are not data."""
    key = name.strip().replace("\\", "/").lower()
    return key.removesuffix(".dat")


def failure(exc):
    """One line naming the exception, for a result cell."""
    first = str(exc).splitlines()[0][:200] if str(exc) else ""
    return f"{type(exc).__name__}: {first}"


def attempt(fn):
    """fn()'s result, or {"error": ...} when the tool raised.

    Whatever a benchmarked tool raises on an input IS its answer for that
    input, so this is the one place that catches every exception; run.py
    scores the recorded error as a failure.
    """
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - a benchmarked tool's exception is its result for that input; recorded, then scored as a failure
        return {"error": failure(exc)}


def timed(fn, budget=2.0, max_runs=15, min_runs=3):
    """(first-call seconds, median of the warm calls, warm call count).

    The first call is reported separately because it carries one-off work
    (an index built, a file cache filled); the median of the calls after it is
    the steady-state cost. Runs stop at `max_runs`, or after `min_runs` once
    `budget` seconds are spent, so a slow tool still finishes.
    """
    t0 = time.perf_counter()
    fn()
    first = time.perf_counter() - t0
    warm = []
    spent = first
    while len(warm) < max_runs and (len(warm) < min_runs or spent < budget):
        t0 = time.perf_counter()
        fn()
        dt = time.perf_counter() - t0
        warm.append(dt)
        spent += dt
    return {"first": first, "median": statistics.median(warm), "n": len(warm)}


def run(tool, version, work):
    """Call work(job, out) and write `out`, whatever happens inside it."""
    job = load_job()
    out = {
        "tool": tool,
        "version": version,
        "python": sys.version.split()[0],
        "guard_active": guard_active(),
        "bom": {},
        "colour": {},
        "search": {},
        "speed": {},
        "notes": [],
    }
    try:
        work(job, out)
    except Exception:  # noqa: BLE001 - the adapter itself broke; run.py stops with this traceback (exit 2)
        out["adapter_error"] = traceback.format_exc()
    net_log = os.environ.get("BENCH_NET_LOG")
    out["network_attempts"] = []
    if net_log and os.path.exists(net_log):
        with open(net_log) as fh:
            out["network_attempts"] = fh.read().splitlines()
    with open(sys.argv[2], "w") as fh:
        json.dump(out, fh, indent=1, sort_keys=True)
