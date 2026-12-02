"""One benchmark measurement in a fresh process: ``python -m loglens.bench.worker``.

Runs ``warmup + repeat`` iterations of one operation with one Python-side implementation and prints a single JSON
object: per-iteration wall times (``time.perf_counter_ns`` around the call, which for ``python_ctypes`` includes
ctypes marshalling and result conversion), the (timing-free) statistics and top patterns for the equivalence check,
and this process's own memory readings (``VmRSS`` before the first scan, ``VmHWM`` at the end).

The native C implementation is measured by ``build/loglens bench`` (the C CLI), which emits the same fields.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import time

from ..models import Level
from .memory import snapshot

# The four benchmark operations. They are defined once, here, and mirrored in native/cli/loglens_cli.c (`bench`):
# all are streaming full scans that count only (no record materialisation), so the work is equivalent.
OPERATIONS = ("analyze", "filter", "search", "summary")


def op_kwargs(op: str, keyword: str) -> dict[str, object]:
    if op == "analyze":
        return {}
    if op == "filter":
        return {"levels": [Level.WARN, Level.ERROR]}
    if op == "search":
        return {"keyword": keyword}
    if op == "summary":
        return {"levels": [Level.WARN, Level.ERROR], "summary_top": 10}
    raise ValueError(f"unknown operation {op!r}")


def stats_dict(stats) -> dict[str, object]:
    """Stats as a plain dict without the timing field (what the equivalence gate compares)."""
    d = dataclasses.asdict(stats)
    d.pop("elapsed_ns", None)
    d["level_counts"] = dict(d["level_counts"])
    d["malformed_by_reason"] = dict(d["malformed_by_reason"])
    return d


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="loglens.bench.worker")
    ap.add_argument("--impl", choices=("pure_python", "python_ctypes"), required=True)
    ap.add_argument("--op", choices=OPERATIONS, required=True)
    ap.add_argument("--file", required=True)
    ap.add_argument("--repeat", type=int, default=5)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--keyword", default="timeout")
    a = ap.parse_args(argv)

    if a.impl == "pure_python":
        from .. import pure

        scan = pure.scan_file
    else:
        from ..engine import Engine

        scan = Engine().scan_file  # library load happens here, before the baseline snapshot

    kwargs = op_kwargs(a.op, a.keyword)
    base = snapshot()
    times: list[int] = []
    result = None
    for i in range(a.warmup + a.repeat):
        t0 = time.perf_counter_ns()
        result = scan(a.file, **kwargs)
        t1 = time.perf_counter_ns()
        if i >= a.warmup:
            times.append(t1 - t0)
    end = snapshot()
    assert result is not None
    out = {
        "impl": a.impl,
        "op": a.op,
        "repeat": a.repeat,
        "times_ns": times,
        "rss_start_kb": base["rss_kb"],
        "hwm_end_kb": end["hwm_kb"],
        "stats": stats_dict(result.stats),
        "top_patterns": [{"level": p.level.name, "count": p.count, "pattern": p.pattern} for p in result.summary],
    }
    json.dump(out, sys.stdout)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
