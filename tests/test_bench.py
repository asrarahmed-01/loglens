"""Tests for the benchmark tooling: if these are wrong, every reported number is suspect."""

from __future__ import annotations

import json
import statistics

import pytest

from loglens import engine
from loglens.bench import datagen, harness, report
from loglens.bench.worker import OPERATIONS, op_kwargs

# SHA-256 of generate(1000 lines, default seed). Pinned so any change to the generator (which would silently make
# new results incomparable with old ones) fails loudly.
PINNED_1000 = "79e9e296b9368117c7539a974ef6a26eaa48d2a58b769ec955159568c60a4ff0"


def test_datagen_is_deterministic_and_pinned(tmp_path):
    a = datagen.generate(tmp_path / "a.log", 1000)
    b = datagen.generate(tmp_path / "b.log", 1000)
    assert a.sha256 == b.sha256 == PINNED_1000
    assert (tmp_path / "a.log").read_bytes() == (tmp_path / "b.log").read_bytes()
    assert a.bytes == (tmp_path / "a.log").stat().st_size
    c = datagen.generate(tmp_path / "c.log", 1000, seed=7)
    assert c.sha256 != a.sha256


def test_datagen_prefix_property_and_atomic_write(tmp_path):
    small = list(datagen.iter_lines(100))
    big = list(datagen.iter_lines(200))
    assert big[:100] == small  # line i never depends on the total count
    datagen.generate(tmp_path / "x.log", 10)
    assert not (tmp_path / "x.log.part").exists()
    with pytest.raises(ValueError):
        datagen.generate(tmp_path / "y.log", 0)


def test_datagen_content_mix_is_as_documented(tmp_path):
    n = 50_000
    p = tmp_path / "m.log"
    datagen.generate(p, n)
    s = engine.scan_file(p).stats
    assert s.total_lines == n
    assert 0.003 < s.blank_lines / n < 0.008  # ~0.5 %
    assert 0.005 < s.malformed_lines / n < 0.015  # ~1 %
    parsed = s.parsed_records
    frac = {k: v / parsed for k, v in s.level_counts.items()}
    assert frac["INFO"] == pytest.approx(0.70, abs=0.02)
    assert frac["DEBUG"] == pytest.approx(0.15, abs=0.02)
    assert frac["WARN"] == pytest.approx(0.10, abs=0.02)
    assert frac["ERROR"] == pytest.approx(0.05, abs=0.02)
    assert s.malformed_by_reason["too_long"] == 0
    kw = engine.scan_file(p, keyword="timeout").stats.matched_records
    assert 0.01 < kw / parsed < 0.03  # ~2 %
    assert s.min_timestamp_us is not None and s.max_timestamp_us > s.min_timestamp_us  # time moves forward


def test_summarise_matches_statistics_module():
    t = [0.5, 0.1, 0.9, 0.3, 0.3]
    s = harness.summarise(t)
    assert s["n"] == 5 and s["min_s"] == 0.1 and s["max_s"] == 0.9
    assert s["median_s"] == statistics.median(t) == 0.3
    assert s["mean_s"] == pytest.approx(sum(t) / 5)
    assert s["stdev_s"] == pytest.approx(statistics.stdev(t))
    assert harness.summarise([2.0])["stdev_s"] == 0.0


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    d = tmp_path_factory.mktemp("bench")
    return harness.prepare_synthetic(d, 2000)


def test_prepare_synthetic_reuses_only_verified_files(tmp_path):
    ds = harness.prepare_synthetic(tmp_path, 1000)
    assert ds["sha256"] == PINNED_1000 and ds["kind"] == "synthetic"
    path = tmp_path / "synthetic_1000_20240101.log"
    mtime = path.stat().st_mtime_ns
    assert harness.prepare_synthetic(tmp_path, 1000)["sha256"] == PINNED_1000
    assert path.stat().st_mtime_ns == mtime  # reused, not rewritten
    path.write_bytes(path.read_bytes() + b"tampered\n")  # corrupt the cache
    ds2 = harness.prepare_synthetic(tmp_path, 1000)
    assert ds2["sha256"] == PINNED_1000 and harness.sha256_file(path) == PINNED_1000  # regenerated


def test_describe_existing_counts_lines_and_hashes(tmp_path):
    p = tmp_path / "e.log"
    p.write_bytes(b"a\nb\nc\n")
    d = harness.describe_existing(p)
    assert d["lines"] == 3 and d["bytes"] == 6 and d["sha256"] == harness.sha256_file(p)


@pytest.mark.parametrize("op", OPERATIONS)
def test_all_three_implementations_agree_on_every_operation(tiny, op):
    cells = [
        harness.run_cell(impl, op, tiny["path"], repeat=2, warmup=1, keyword="timeout", timeout_s=120) for impl in harness.IMPLEMENTATIONS
    ]
    harness.check_equivalence(op, cells)  # raises on any disagreement
    for c in cells:
        assert len(c["times_s"]) == 2 and all(t > 0 for t in c["times_s"])
        assert c["stats"]["total_lines"] == 2000
        assert c["hwm_end_kb"] >= c["rss_start_kb"] > 0
    if op == "summary":
        assert len(cells[0]["top_patterns"]) == 10
    # the operation really did what its name says
    ref = cells[0]["stats"]
    if op == "analyze":
        assert ref["matched_records"] == ref["parsed_records"]
    elif op == "filter":
        assert ref["matched_records"] == ref["level_counts"]["WARN"] + ref["level_counts"]["ERROR"]
    elif op == "search":
        assert 0 < ref["matched_records"] < ref["parsed_records"]


def test_operation_definitions_match_between_python_and_c(tiny):
    # The native CLI hard-codes its own operation definitions; compare against the Python definitions via the engine.
    for op in OPERATIONS:
        py = engine.scan_file(tiny["path"], **op_kwargs(op, "timeout")).stats.matched_records
        c = harness.run_cell("native_c", op, tiny["path"], repeat=1, warmup=0, keyword="timeout", timeout_s=60)["stats"]["matched_records"]
        assert py == c, op


def test_equivalence_gate_detects_disagreement(tiny):
    cells = [harness.run_cell(i, "analyze", tiny["path"], repeat=1, warmup=0, keyword="timeout", timeout_s=60) for i in harness.IMPLEMENTATIONS]
    cells[1]["stats"]["level_counts"]["ERROR"] += 1
    with pytest.raises(harness.EquivalenceError, match="disagree"):
        harness.check_equivalence("analyze", cells)
    cells[1]["stats"]["level_counts"]["ERROR"] -= 1
    cells[2]["top_patterns"] = [{"level": "WARN", "count": 1, "pattern": "x"}]
    with pytest.raises(harness.EquivalenceError):
        harness.check_equivalence("analyze", cells)


def test_run_cell_reports_failures_instead_of_numbers(tmp_path):
    for impl in harness.IMPLEMENTATIONS:
        with pytest.raises(harness.BenchmarkError):
            harness.run_cell(impl, "analyze", str(tmp_path / "missing.log"), repeat=1, warmup=0, keyword="timeout", timeout_s=60)


def test_run_matrix_and_reports_round_trip(tmp_path):
    ds = [harness.prepare_synthetic(tmp_path / "d", n) for n in (1000, 2000)]
    data = harness.run_matrix(ds, operations=["analyze", "summary"], repeat=2, warmup=1, rounds=3, timeout_s=120)
    assert data["equivalence_verified"] is True
    assert len(data["results"]) == 2 * 2 * 3
    for r in data["results"]:
        t = r["timing"]
        assert t["rounds"] == 3 and len(t["round_medians_s"]) == 3 and t["n"] == 6 == len(r["all_times_s"])
        assert t["min_s"] <= t["median_s"] <= t["max_s"]
    data["environment"] = harness.environment()
    data["methodology"] = harness.METHODOLOGY
    jp, mp = report.write_reports(data, tmp_path / "out", "t")
    loaded = json.loads(jp.read_text())
    assert loaded["results"][0]["timing"]["median_s"] == data["results"][0]["timing"]["median_s"]
    md = mp.read_text()
    for needle in ("## Environment", "## Datasets", "## Methodology", "## Operation: analyze", "## Operation: summary", PINNED_1000, "vs pure Python"):
        assert needle in md
    assert md.count("Python + ctypes") >= 4


def test_speedup_is_ratio_of_medians():
    def cell(impl, med):
        return {"dataset_lines": 10, "operation": "analyze", "implementation": impl, "timing": {"median_s": med}}

    sp = report.speedups([cell("pure_python", 2.0), cell("native_c", 0.1), cell("python_ctypes", 0.5)])
    assert sp[(10, "analyze", "native_c")] == pytest.approx(20.0)
    assert sp[(10, "analyze", "python_ctypes")] == pytest.approx(4.0)
    assert sp[(10, "analyze", "pure_python")] == pytest.approx(1.0)


def test_formatting_helpers():
    assert report._fmt_s(2.5) == "2.500 s"
    assert report._fmt_s(0.0123) == "12.30 ms"
    assert report._fmt_s(0.000045) == "45 µs"
    assert report._num(None) == "n/a" and report._num(1234.567, 1) == "1,234.6"


def test_rounds_rotate_implementation_order(tmp_path, monkeypatch):
    ds = [harness.prepare_synthetic(tmp_path, 1000)]
    order = []
    real = harness.run_cell

    def spy(impl, op, path, **kw):
        order.append(impl)
        return real(impl, op, path, **kw)

    monkeypatch.setattr(harness, "run_cell", spy)
    harness.run_matrix(ds, operations=["analyze"], repeat=1, warmup=0, rounds=3, timeout_s=60)
    n = len(harness.IMPLEMENTATIONS)
    rounds = [order[i * n : (i + 1) * n] for i in range(3)]
    assert all(sorted(r) == sorted(harness.IMPLEMENTATIONS) for r in rounds)
    assert len({r[0] for r in rounds}) == 3  # a different implementation goes first in each round


def test_matrix_aborts_if_an_implementation_is_not_reproducible_across_rounds(tmp_path, monkeypatch):
    ds = [harness.prepare_synthetic(tmp_path, 1000)]
    real = harness.run_cell
    calls = {"n": 0}

    def flaky(impl, op, path, **kw):
        cell = real(impl, op, path, **kw)
        if impl == "pure_python":
            calls["n"] += 1
            if calls["n"] == 2:  # second round only, and ONLY this implementation -> within-round gate cannot see it
                cell["stats"]["total_lines"] += 1
                cell = {**cell}
        return cell

    monkeypatch.setattr(harness, "run_cell", flaky)
    with pytest.raises(harness.EquivalenceError):
        harness.run_matrix(ds, operations=["analyze"], repeat=1, warmup=0, rounds=2, timeout_s=60)


def test_rounds_must_be_positive(tmp_path):
    with pytest.raises(ValueError):
        harness.run_matrix([], rounds=0)
