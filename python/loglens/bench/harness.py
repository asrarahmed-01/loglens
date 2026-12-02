"""Benchmark harness: pure Python vs native C vs Python-calling-C (ctypes).

Methodology (also written into every report):
  * Every (dataset, operation, implementation) cell runs in its OWN fresh process, so memory peaks and warmed-up state
    never leak between cells. The native C cell runs the C CLI (``build/loglens bench``); the other two run
    ``python -m loglens.bench.worker``.
  * Inside a process: ``warmup`` untimed iterations, then ``repeat`` timed iterations; each iteration is one complete
    scan of the file. Wall time is taken around the whole call (for ``python_ctypes`` that includes ctypes marshalling
    and conversion of the result; for ``native_c`` it includes the scan and freeing the result).
  * Identical inputs: all three read the same file (SHA-256 recorded). Identical work: the four operations are defined
    once (worker.op_kwargs / loglens_cli.c) and all of them stream the whole file and return counts, not records.
  * Equivalence gate: before any number is reported, the statistics and top patterns returned by the three
    implementations for the same (dataset, operation) must be identical; otherwise the run aborts.
  * Memory: each process reports its own ``VmRSS`` before its first scan and ``VmHWM`` (peak RSS) at the end. We report
    the peak and the growth over the pre-scan baseline. ``ru_maxrss`` of a forked child is not used (it is floored at
    the parent's RSS).
  * Page cache: the file is read once before measuring so every implementation sees a warm cache; results are NOT
    cold-disk numbers.
  * Nothing is estimated or extrapolated: every number in a report was produced by the run that wrote it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, Iterable

from . import datagen
from .proc import run_measured
from .worker import OPERATIONS

IMPLEMENTATIONS = ("pure_python", "native_c", "python_ctypes")
REPO_ROOT = Path(__file__).resolve().parents[3]
PY_DIR = REPO_ROOT / "python"

METHODOLOGY = [
    "Each (dataset, operation, implementation) runs in a fresh process; peak memory is that process's own VmHWM.",
    "Per process: `warmup` untimed full scans, then `repeat` timed full scans; wall time around each whole call.",
    "Each cell is run in `rounds` separate fresh processes, interleaved with the other implementations and with the "
    "order rotated per round; timings of all rounds are pooled and each round's median is kept (process-to-process spread).",
    "native_c = the C CLI `loglens bench` (no Python); python_ctypes = Python calling libloglens.so through ctypes "
    "(timings include marshalling and result conversion); pure_python = loglens.pure (regex fast path, chunked reads).",
    "Operations (all stream the whole file, count only): analyze = parse+count; filter = WARN+ERROR; "
    "search = keyword 'timeout' (case-sensitive); summary = WARN+ERROR message-pattern top-10.",
    "Same file for all implementations (SHA-256 recorded). The three implementations' statistics and top patterns "
    "must agree exactly or the run aborts (equivalence gate).",
    "Page cache is warm (file read once before measuring); results are not cold-disk numbers.",
    "Memory = peak RSS (VmHWM) of the process and growth over its RSS before the first scan; Python interpreter "
    "baseline is included in the peak for the Python implementations, which is why growth is also reported.",
    "All numbers were measured by this run; none are estimated or extrapolated.",
]


class BenchmarkError(Exception):
    pass


class EquivalenceError(BenchmarkError):
    def __init__(self, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.details = details or {}


# ---- environment ------------------------------------------------------------------------------------------------


def _cpu_model() -> str:
    try:
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "unknown"


def _mem_total_mb() -> int | None:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError):
        pass
    return None


def cli_path() -> Path:
    return Path(os.environ.get("LOGLENS_CLI") or REPO_ROOT / "build" / "loglens")


def environment() -> dict:
    env: dict = {
        "cpu_model": _cpu_model(),
        "cpu_count": os.cpu_count(),
        "mem_total_mb": _mem_total_mb(),
        "kernel": platform.release(),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "loadavg_at_start": [round(x, 2) for x in os.getloadavg()],
    }
    try:
        from ..engine import native_version

        env["native_library_version"] = native_version()
    except Exception as exc:  # report, do not fail the benchmark environment capture
        env["native_library_version"] = f"unavailable: {type(exc).__name__}"
    try:
        out = subprocess.run(["make", "-s", "print-config"], cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return env


# ---- datasets ---------------------------------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def prepare_synthetic(work_dir: Path, lines: int, seed: int = datagen.DEFAULT_SEED) -> dict:
    """Generate (or reuse, after re-hashing) the deterministic dataset and return its description."""
    work_dir.mkdir(parents=True, exist_ok=True)
    path = work_dir / f"synthetic_{lines}_{seed}.log"
    meta_path = path.with_suffix(".meta.json")
    if path.is_file() and meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text())
            if meta.get("sha256") == sha256_file(path) and meta.get("lines") == lines and meta.get("seed") == seed:
                return meta
        except (OSError, ValueError):
            pass
    info = datagen.generate(path, lines, seed)
    meta = {"path": str(path), "lines": info.lines, "seed": info.seed, "bytes": info.bytes, "sha256": info.sha256, "kind": "synthetic"}
    meta_path.write_text(json.dumps(meta))
    return meta


def describe_existing(path: Path) -> dict:
    with open(path, "rb") as f:
        lines = 0
        for chunk in iter(lambda: f.read(1 << 20), b""):
            lines += chunk.count(b"\n")
    return {"path": str(path), "lines": lines, "bytes": path.stat().st_size, "sha256": sha256_file(path), "kind": "uploaded"}


def warm_cache(path: str) -> None:
    with open(path, "rb", buffering=0) as f:
        while f.read(1 << 22):
            pass


# ---- one cell -----------------------------------------------------------------------------------------------------


def _normalise_stats(d: dict) -> dict:
    d = dict(d)
    d.pop("elapsed_ns", None)
    d.setdefault("min_timestamp_us", None)
    d.setdefault("max_timestamp_us", None)
    d["result_budget_exhausted"] = bool(d.get("result_budget_exhausted", False))
    return d


def run_cell(impl: str, op: str, path: str, *, repeat: int, warmup: int, keyword: str, timeout_s: float) -> dict:
    if impl == "native_c":
        cli = cli_path()
        if not cli.is_file():
            raise BenchmarkError(f"native CLI not built: {cli} (run `make cli`)")
        argv = [str(cli), "bench", path, "--op", op, "--repeat", str(repeat), "--warmup", str(warmup), "--keyword", keyword]
        env = None
    else:
        argv = [sys.executable, "-m", "loglens.bench.worker", "--impl", impl, "--op", op, "--file", path,
                "--repeat", str(repeat), "--warmup", str(warmup), "--keyword", keyword]
        env = {**os.environ, "PYTHONPATH": str(PY_DIR) + os.pathsep + os.environ.get("PYTHONPATH", "")}
    m = run_measured(argv, env=env, timeout=timeout_s)
    if m.returncode != 0:
        tail = m.stderr.decode("utf-8", "replace")[-500:]
        raise BenchmarkError(f"{impl}/{op} failed with exit code {m.returncode}: {tail.strip()}")
    try:
        raw = json.loads(m.stdout)
    except ValueError as exc:
        raise BenchmarkError(f"{impl}/{op} produced invalid JSON: {exc}") from None
    times = [t / 1e9 for t in raw["times_ns"]]
    return {
        "implementation": impl,
        "operation": op,
        "times_s": times,
        "process_wall_s": m.wall_s,
        "process_cpu_user_s": m.user_s,
        "process_cpu_sys_s": m.sys_s,
        "rss_start_kb": raw["rss_start_kb"],
        "hwm_end_kb": raw["hwm_end_kb"],
        "stats": _normalise_stats(raw["stats"]),
        "top_patterns": raw.get("top_patterns", []),
    }


def summarise(times: list[float]) -> dict:
    return {
        "n": len(times),
        "min_s": min(times),
        "median_s": statistics.median(times),
        "mean_s": statistics.fmean(times),
        "stdev_s": statistics.stdev(times) if len(times) > 1 else 0.0,
        "max_s": max(times),
    }


def finish_cell(cells: list[dict], dataset: dict) -> dict:
    """Combine the per-round process results of one (dataset, operation, implementation) cell.

    Timings of all rounds are pooled (each round is a separate fresh process); the median of each round is kept so
    process-to-process variation is visible. Peak memory is the largest peak seen in any round.
    """
    times = [t for c in cells for t in c["times_s"]]
    round_medians = [statistics.median(c["times_s"]) for c in cells]
    t = summarise(times)
    t["round_medians_s"] = round_medians
    t["rounds"] = len(cells)
    med = t["median_s"]
    worst = max(cells, key=lambda c: c["hwm_end_kb"])
    first = cells[0]
    return {
        "implementation": first["implementation"],
        "operation": first["operation"],
        "timing": t,
        "throughput": {
            "median_mb_per_s": dataset["bytes"] / 1e6 / med if med > 0 else None,
            "median_lines_per_s": dataset["lines"] / med if med > 0 else None,
            "best_mb_per_s": dataset["bytes"] / 1e6 / t["min_s"] if t["min_s"] > 0 else None,
        },
        "memory": {
            "peak_rss_mb": worst["hwm_end_kb"] / 1024 if worst["hwm_end_kb"] >= 0 else None,
            "baseline_rss_mb": worst["rss_start_kb"] / 1024 if worst["rss_start_kb"] >= 0 else None,
            "growth_mb": (worst["hwm_end_kb"] - worst["rss_start_kb"]) / 1024
            if worst["hwm_end_kb"] >= 0 and worst["rss_start_kb"] >= 0
            else None,
        },
        "cpu": {
            "process_user_s": statistics.median(c["process_cpu_user_s"] for c in cells),
            "process_sys_s": statistics.median(c["process_cpu_sys_s"] for c in cells),
        },
        "matched_records": first["stats"]["matched_records"],
        "all_times_s": times,
    }


def check_equivalence(op: str, cells: list[dict]) -> None:
    ref = cells[0]
    for other in cells[1:]:
        for what in ("stats", "top_patterns"):
            if ref[what] != other[what]:
                raise EquivalenceError(
                    f"implementations disagree on '{what}' for operation '{op}': "
                    f"{ref['implementation']} vs {other['implementation']}",
                    {"operation": op, what: {ref["implementation"]: ref[what], other["implementation"]: other[what]}},
                )


# ---- matrix -------------------------------------------------------------------------------------------------------


def run_matrix(
    datasets: Iterable[dict],
    *,
    operations: Iterable[str] = OPERATIONS,
    implementations: Iterable[str] = IMPLEMENTATIONS,
    repeat: int = 5,
    warmup: int = 1,
    rounds: int = 1,
    keyword: str = "timeout",
    timeout_s: float = 600,
    progress: Callable[[str], None] | None = None,
    repeat_for: Callable[[dict], int] | None = None,
) -> dict:
    """Run every (dataset, operation, implementation) cell ``rounds`` times, each time in a fresh process.

    Within a round the implementations run back to back and the order is rotated from round to round, so slow drift of
    the machine (noisy neighbours, thermal or frequency changes) does not systematically favour one implementation.
    """
    ops = list(operations)
    impls = list(implementations)
    if rounds < 1:
        raise ValueError("rounds must be >= 1")
    results: list[dict] = []
    ds_out: list[dict] = []
    t_start = time.time()
    for ds in datasets:
        warm_cache(ds["path"])
        ds_out.append({k: v for k, v in ds.items() if k != "path"} | {"file": os.path.basename(ds["path"])})
        rep = repeat_for(ds) if repeat_for else repeat
        for op in ops:
            per_impl: dict[str, list[dict]] = {i: [] for i in impls}
            for rnd in range(rounds):
                order = impls[rnd % len(impls):] + impls[: rnd % len(impls)]
                round_cells = []
                for impl in order:
                    if progress:
                        progress(f"{ds['lines']:>9} lines  {op:<8} {impl:<14} round {rnd + 1}/{rounds}")
                    cell = run_cell(impl, op, ds["path"], repeat=rep, warmup=warmup, keyword=keyword, timeout_s=timeout_s)
                    per_impl[impl].append(cell)
                    round_cells.append(cell)
                if len(round_cells) > 1:
                    check_equivalence(op, round_cells)
            if rounds > 1:  # every round must also reproduce round 0 exactly (determinism of each implementation)
                for impl in impls:
                    for later in per_impl[impl][1:]:
                        check_equivalence(op, [per_impl[impl][0], later])
            for impl in impls:
                r = finish_cell(per_impl[impl], ds)
                r["dataset_lines"] = ds["lines"]
                r["dataset_bytes"] = ds["bytes"]
                r["repeat"] = rep
                results.append(r)
    return {
        "datasets": ds_out,
        "results": results,
        "equivalence_verified": len(impls) > 1,
        "elapsed_total_s": time.time() - t_start,
        "settings": {"repeat": repeat, "warmup": warmup, "rounds": rounds, "keyword": keyword, "operations": ops, "implementations": impls},
    }


def main(argv: list[str] | None = None) -> int:
    from .report import write_reports

    ap = argparse.ArgumentParser(prog="loglens.bench.harness", description=__doc__.split("\n")[0])
    ap.add_argument("--sizes", default="10000,100000,1000000,5000000", help="comma-separated synthetic line counts")
    ap.add_argument("--repeat", type=int, default=5, help="timed iterations per cell for datasets up to --big-lines")
    ap.add_argument("--big-repeat", type=int, default=3, help="timed iterations for datasets above --big-lines")
    ap.add_argument("--big-lines", type=int, default=1_000_000)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--rounds", type=int, default=3, help="fresh processes per cell (interleaved, order rotated); timings are pooled")
    ap.add_argument("--keyword", default="timeout")
    ap.add_argument("--ops", default=",".join(OPERATIONS))
    ap.add_argument("--impls", default=",".join(IMPLEMENTATIONS))
    ap.add_argument("--data-dir", default=str(REPO_ROOT / "bench" / "data"))
    ap.add_argument("--out", default=str(REPO_ROOT / "bench" / "results"))
    ap.add_argument("--name", default="benchmark")
    ap.add_argument("--timeout", type=float, default=1800, help="per-cell timeout in seconds")
    a = ap.parse_args(argv)

    sizes = [int(s) for s in a.sizes.split(",") if s]
    ops = [o for o in a.ops.split(",") if o]
    impls = [i for i in a.impls.split(",") if i]
    for o in ops:
        if o not in OPERATIONS:
            ap.error(f"unknown operation {o!r}")
    for i in impls:
        if i not in IMPLEMENTATIONS:
            ap.error(f"unknown implementation {i!r}")

    env = environment()
    print(f"cpu: {env['cpu_model']} x{env['cpu_count']}, python {env['python']}, {env.get('cc', '?')}", file=sys.stderr)
    datasets = []
    for n in sizes:
        t0 = time.time()
        ds = prepare_synthetic(Path(a.data_dir), n)
        print(f"dataset {n} lines: {ds['bytes'] / 1e6:.1f} MB sha256={ds['sha256'][:16]}… ({time.time() - t0:.1f}s)", file=sys.stderr)
        datasets.append(ds)

    data = run_matrix(
        datasets,
        operations=ops,
        implementations=impls,
        repeat=a.repeat,
        warmup=a.warmup,
        rounds=a.rounds,
        keyword=a.keyword,
        timeout_s=a.timeout,
        progress=lambda s: print("  running " + s, file=sys.stderr),
        repeat_for=lambda ds: a.big_repeat if ds["lines"] > a.big_lines else a.repeat,
    )
    data["environment"] = env
    data["methodology"] = METHODOLOGY
    paths = write_reports(data, Path(a.out), a.name)
    for p in paths:
        print(p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
