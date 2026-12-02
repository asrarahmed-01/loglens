"""Large-file behaviour: exact counts on ~200 MB and bounded peak memory (measured in child processes).

Size is configurable: LOGLENS_LARGE_MB=50 pytest -m large. The memory thresholds are *regression guards*
chosen from measured values (see the printed numbers with -s), not theoretical bounds.
"""

from __future__ import annotations

import json
import math
import os
import random
import sys
from pathlib import Path

import pytest

from loglens import engine, pure
from loglens.bench.proc import run_measured
from loggen import realistic_line

pytestmark = pytest.mark.large

LARGE_MB = int(os.environ.get("LOGLENS_LARGE_MB", "200"))
ROOT = Path(__file__).resolve().parents[1]

_CHILD = r"""
import json, sys
sys.path.insert(0, {pkg!r})
from loglens import {impl} as impl
from loglens.bench.memory import snapshot
before = snapshot()
r = impl.scan_file(sys.argv[1], levels=["WARN", "ERROR"], limit=10, summary_top=5)
s = r.stats
after = snapshot()
print(json.dumps({{"rss_start_kb": before["rss_kb"], "hwm_end_kb": after["hwm_kb"], "total": s.total_lines, "parsed": s.parsed_records, "matched": s.matched_records,
                  "too_long": s.malformed_by_reason["too_long"], "levels": s.level_counts,
                  "records": len(r.records), "top": [(p.level.name, p.count, p.pattern) for p in r.summary]}}))
"""


def _child(impl: str, path: Path):
    code = _CHILD.format(pkg=str(ROOT / "python"), impl=impl)
    m = run_measured([sys.executable, "-I", "-c", code, str(path)], timeout=900)
    assert m.returncode == 0, m.stderr.decode()
    return json.loads(m.stdout), m


@pytest.fixture(scope="module")
def big(tmp_path_factory):
    rng = random.Random(42)
    lines = [realistic_line(rng, i) for i in range(2500)]
    lines[100:100] = [b"garbage not a log line", b"", b"2026-13-45T00:00:00Z INFO impossible date"]  # malformed + blank
    lines.append(b"2026-03-14T00:00:00Z info lowercase level")
    block = b"\n".join(lines) + b"\n"
    reps = math.ceil(LARGE_MB * 1024 * 1024 / len(block))
    path = tmp_path_factory.mktemp("big") / "big.log"
    with open(path, "wb") as f:
        for _ in range(reps):
            f.write(block)
    expect = pure.scan_bytes(block, levels=["WARN", "ERROR"], limit=10, summary_top=5)  # independent oracle on ONE block
    small = tmp_path_factory.mktemp("small") / "small.log"
    small.write_bytes(block)
    return {"path": path, "block": block, "reps": reps, "expect": expect, "small": small, "size": path.stat().st_size}


def test_counts_on_the_big_file_are_exact(big):
    r = engine.scan_file(big["path"], levels=["WARN", "ERROR"], limit=10, summary_top=5)
    e, reps = big["expect"].stats, big["reps"]
    s = r.stats
    assert s.bytes_scanned == big["size"] >= LARGE_MB * 1024 * 1024
    assert s.total_lines == e.total_lines * reps
    assert s.parsed_records == e.parsed_records * reps
    assert s.malformed_lines == e.malformed_lines * reps and s.blank_lines == e.blank_lines * reps
    assert s.matched_records == e.matched_records * reps
    assert s.level_counts == {k: v * reps for k, v in e.level_counts.items()}
    # the first 10 matches are the first 10 matches of the first block
    assert [(x.line_number, x.timestamp_us, x.message) for x in r.records] == \
           [(x.line_number, x.timestamp_us, x.message) for x in big["expect"].records]
    # patterns repeat identically in every block, so each count scales exactly
    assert [(p.level, p.count // reps, p.pattern) for p in r.summary] == \
           [(p.level, p.count, p.pattern) for p in big["expect"].summary]
    print(f"\n  {s.bytes_scanned / 2**20:.0f} MiB, {s.total_lines:,} lines scanned natively in {s.elapsed_ns / 1e9:.2f}s")


def _growth_mb(out: dict) -> float:
    """Peak RSS (VmHWM at exit) minus the RSS right before the scan began: an upper bound on what the scan added."""
    return (out["hwm_end_kb"] - out["rss_start_kb"]) / 1024


@pytest.mark.parametrize("impl,limit_mb", [("engine", 8), ("pure", 24)])
def test_peak_memory_is_independent_of_file_size(big, impl, limit_mb):
    out, m = _child(impl, big["path"])
    small_out, _ = _child(impl, big["small"])
    growth, small_growth = _growth_mb(out), _growth_mb(small_out)
    print(f"\n  {impl}: {big['size'] / 2**20:.0f} MiB file -> RSS {out['rss_start_kb'] / 1024:.1f} MiB before scan, "
          f"peak {out['hwm_end_kb'] / 1024:.1f} MiB, growth {growth:.1f} MiB "
          f"(200 KB file: growth {small_growth:.1f} MiB); wall {m.wall_s:.2f}s")
    assert out["total"] == small_out["total"] * big["reps"]
    assert growth < limit_mb, f"{impl}: peak RSS grew {growth:.1f} MiB scanning {big['size'] >> 20} MiB"
    assert growth < big["size"] / 2**20 / 8 or LARGE_MB < 60  # far below the file size


@pytest.mark.parametrize("impl,limit_mb", [("engine", 8), ("pure", 24)])
def test_one_huge_line_without_newline_is_discarded_in_bounded_memory(tmp_path, impl, limit_mb):
    path = tmp_path / "oneline.log"
    mb = min(LARGE_MB, 128)
    with open(path, "wb") as f:
        f.write(b"2026-01-01T00:00:00Z INFO ")
        chunk = b"x" * (1 << 20)
        for _ in range(mb):
            f.write(chunk)
    out, _ = _child(impl, path)
    assert (out["total"], out["parsed"], out["too_long"]) == (1, 0, 1)
    growth = _growth_mb(out)
    print(f"\n  {impl}: single {mb} MiB line -> RSS growth {growth:.1f} MiB")
    assert growth < limit_mb


def test_memory_probe_detects_real_growth(tmp_path):
    """Calibration: the probe must see memory when memory is actually used (guards against a vacuous pass)."""
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from loglens.bench.memory import snapshot\n"
        "import json\n"
        "a = snapshot(); keep = bytearray(64 * 1024 * 1024); keep[::4096] = b'x' * len(keep[::4096]); b = snapshot()\n"
        "print(json.dumps({'rss_start_kb': a['rss_kb'], 'hwm_end_kb': b['hwm_kb']}))\n"
    ) % str(ROOT / "python")
    m = run_measured([sys.executable, "-I", "-c", code])
    growth = _growth_mb(json.loads(m.stdout))
    assert 60 < growth < 80, growth


def test_many_tiny_lines_and_many_distinct_summary_keys_stay_bounded(tmp_path):
    """Adversarial: every line has a unique non-digit pattern. The key cap must hold memory down."""
    path = tmp_path / "unique.log"
    letters = "abcdefghijklmnopqrstuvwxyz"
    with open(path, "wb") as f:
        buf = []
        for i in range(300_000):
            word = "".join(letters[(i // 26**k) % 26] for k in range(5))
            buf.append(b"2026-01-01T00:00:00Z ERROR unique pattern " + word.encode() + b"\n")
            if len(buf) == 10_000:
                f.write(b"".join(buf))
                buf = []
    r = engine.scan_file(path, summary_top=3, summary_max_keys=1000)
    assert r.stats.summary_distinct == 1000
    assert r.stats.summary_untracked == 300_000 - 1000
    assert r.stats.parsed_records == 300_000


# ---- high-cardinality timestamps -------------------------------------------------------------------------------------
# The block-repeating fixture above has few distinct timestamps, which hid an unbounded timestamp-fraction cache in the
# pure-Python scanner (found while benchmarking: ~94 bytes of growth per distinct microsecond value). This dataset has
# a distinct microsecond value on nearly every line, so any per-distinct-value cache that is not capped shows up.


@pytest.fixture(scope="module")
def unique_ts_file(tmp_path_factory):
    from loglens.bench import datagen

    p = tmp_path_factory.mktemp("uniq") / "uniq.log"
    info = datagen.generate(p, 600_000)
    return p, info


@pytest.mark.parametrize("impl, limit_mib", [("engine", 8), ("pure", 24)])
def test_memory_stays_bounded_with_unique_timestamps(unique_ts_file, impl, limit_mib):
    path, info = unique_ts_file
    out, _ = _child(impl, path)
    growth_mib = (out["hwm_end_kb"] - out["rss_start_kb"]) / 1024
    print(f"{impl}: {info.bytes / 2**20:.0f} MiB file, unique timestamps, peak growth {growth_mib:.1f} MiB")
    assert out["total"] == 600_000
    assert growth_mib < limit_mib, f"{impl} grew {growth_mib:.1f} MiB on a {info.bytes / 2**20:.0f} MiB file"
