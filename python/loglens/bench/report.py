"""Write benchmark results as JSON (machine-readable) and Markdown (human-readable)."""

from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path

_IMPL_LABEL = {"pure_python": "pure Python", "native_c": "native C (CLI)", "python_ctypes": "Python + ctypes"}


def _fmt_s(x: float) -> str:
    if x >= 1:
        return f"{x:.3f} s"
    if x >= 1e-3:
        return f"{x * 1e3:.2f} ms"
    return f"{x * 1e6:.0f} µs"


def _num(x: float | None, nd: int = 1) -> str:
    return "n/a" if x is None else f"{x:,.{nd}f}"


def speedups(results: list[dict]) -> dict[tuple[int, str, str], float]:
    """Median-time speedup of each implementation relative to pure Python on the same (dataset, operation)."""
    base = {(r["dataset_lines"], r["operation"]): r["timing"]["median_s"] for r in results if r["implementation"] == "pure_python"}
    out = {}
    for r in results:
        b = base.get((r["dataset_lines"], r["operation"]))
        if b is not None and r["timing"]["median_s"] > 0:
            out[(r["dataset_lines"], r["operation"], r["implementation"])] = b / r["timing"]["median_s"]
    return out


def to_markdown(data: dict) -> str:
    env = data["environment"]
    res = data["results"]
    sp = speedups(res)
    L: list[str] = []
    L.append("# LogLens benchmark results\n")
    L.append(f"Generated {data.get('generated_at', '')} by `python -m loglens.bench.harness`. "
             "Every number below was measured by this run on the machine described here.\n")
    L.append("## Environment\n")
    L.append(f"- CPU: {env.get('cpu_model')} ({env.get('cpu_count')} logical CPUs), RAM {env.get('mem_total_mb')} MB")
    L.append(f"- OS: {env.get('platform')}")
    L.append(f"- Python: {env.get('python_implementation')} {env.get('python')}")
    L.append(f"- C compiler: {env.get('cc')}")
    L.append(f"- Library build flags: `{env.get('lib_cflags')}`")
    L.append(f"- CLI build flags: `{env.get('cli_cflags')}`")
    L.append(f"- Native library version: {env.get('native_library_version')}")
    L.append(f"- Load average at start: {env.get('loadavg_at_start')}\n")
    L.append("## Datasets\n")
    L.append("| lines | size | seed | SHA-256 |")
    L.append("|---:|---:|---:|---|")
    for d in data["datasets"]:
        L.append(f"| {d['lines']:,} | {d['bytes'] / 1e6:,.1f} MB | {d.get('seed', '—')} | `{d['sha256']}` |")
    L.append("")
    L.append("## Methodology\n")
    for m in data["methodology"]:
        L.append(f"- {m}")
    s = data["settings"]
    L.append(f"- Settings: warm-up {s['warmup']} untimed scan(s) per process, {s['repeat']} timed scans per process (fewer on the largest datasets), "
             f"{s.get('rounds', 1)} fresh process(es) per cell; `n` = pooled timed scans. Keyword `{s['keyword']}`.")
    L.append(f"- Equivalence gate: {'passed for every (dataset, operation)' if data['equivalence_verified'] else 'not applicable (single implementation)'}.\n")

    for op in s["operations"]:
        L.append(f"## Operation: {op}\n")
        L.append("| lines | implementation | n | median | min | stdev | round medians | MB/s (median) | lines/s (median) | peak RSS | growth | vs pure Python |")
        L.append("|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|")
        for r in sorted((x for x in res if x["operation"] == op), key=lambda x: (x["dataset_lines"], s["implementations"].index(x["implementation"]))):
            t = r["timing"]
            x = sp.get((r["dataset_lines"], op, r["implementation"]))
            rel = "—" if r["implementation"] == "pure_python" or x is None else f"{x:.1f}×"
            L.append(
                f"| {r['dataset_lines']:,} | {_IMPL_LABEL[r['implementation']]} | {t['n']} | {_fmt_s(t['median_s'])} | {_fmt_s(t['min_s'])} | "
                f"{_fmt_s(t['stdev_s'])} | {' / '.join(_fmt_s(x) for x in t.get('round_medians_s', []))} | {_num(r['throughput']['median_mb_per_s'])} | {_num(r['throughput']['median_lines_per_s'], 0)} | "
                f"{_num(r['memory']['peak_rss_mb'])} MB | {_num(r['memory']['growth_mb'])} MB | {rel} |"
            )
        L.append("")
    noisy = [r for r in res if r["timing"]["n"] > 1 and r["timing"]["median_s"] > 0 and r["timing"]["stdev_s"] / r["timing"]["median_s"] > 0.10]
    if noisy:
        L.append("## Noisy cells (stdev > 10 % of median)\n")
        for r in noisy:
            L.append(f"- {r['dataset_lines']:,} lines, {r['operation']}, {_IMPL_LABEL[r['implementation']]}: "
                     f"stdev {r['timing']['stdev_s'] / r['timing']['median_s']:.0%} of median")
        L.append("")
    L.append("## Reading these numbers\n")
    L.append("- *vs pure Python* is the ratio of median times on the same dataset and operation; it describes this "
             "machine and these datasets only.")
    L.append("- *peak RSS* is the process's peak resident set (VmHWM) including the interpreter for the Python "
             "implementations; *growth* is the peak minus the RSS before the first scan.")
    L.append("- Timings are for a warm page cache. Cold-disk performance was not measured.")
    L.append("- Native C and Python + ctypes run the same C scan code; their difference is the Python call path (ctypes call, "
             "result conversion) plus measurement noise. Compare it with the spread between round medians: where the "
             "two overlap, the data do not support a difference.\n")
    return "\n".join(L) + "\n"


def write_reports(data: dict, out_dir: Path, name: str) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    data = dict(data)
    data["generated_at"] = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    jp = out_dir / f"{name}.json"
    mp = out_dir / f"{name}.md"
    jp.write_text(json.dumps(data, indent=2) + "\n")
    mp.write_text(to_markdown(data))
    return [jp, mp]
