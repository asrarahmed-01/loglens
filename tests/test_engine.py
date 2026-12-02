"""The Python wrapper: results, validation, error mapping, text handling, ownership and leaks."""

from __future__ import annotations

import calendar
import os
import threading
from pathlib import Path

import pytest

from loglens import engine, models
from loglens.errors import (
    InternalError,
    InvalidArgumentError,
    LogFileNotFoundError,
    LogLensError,
    LogPermissionError,
)
from loglens.models import Level

BASE = calendar.timegm((2026, 3, 14, 9, 0, 0)) * 1_000_000  # 2026-03-14T09:00:00Z in microseconds


# ---- hand-derived expectations for fixtures/sample_app.log (33 lines) ----------------------------


def test_sample_app_stats(fixtures_dir):
    r = engine.scan_file(fixtures_dir / "sample_app.log")
    s = r.stats
    assert s.total_lines == 33
    assert s.parsed_records == 27
    assert s.malformed_lines == 5
    assert s.blank_lines == 1
    assert s.level_counts == {"DEBUG": 4, "INFO": 13, "WARN": 5, "ERROR": 5}
    assert s.malformed_by_reason == {"too_long": 0, "bad_timestamp": 4, "bad_level": 1}
    assert s.min_timestamp_us == BASE
    assert s.max_timestamp_us == BASE + 29_500_000
    assert s.bytes_scanned == (fixtures_dir / "sample_app.log").stat().st_size
    assert s.matched_records == 27 and r.records == ()  # count-only unless a limit is given
    assert s.elapsed_ns > 0 and r.wall_ns >= s.elapsed_ns


def test_sample_app_filter_and_search(fixtures_dir):
    path = fixtures_dir / "sample_app.log"
    errors = engine.scan_file(path, levels=["ERROR"], limit=100)
    assert errors.stats.matched_records == 5
    assert [r.line_number for r in errors.records] == [10, 15, 22, 25, 31]
    assert all(r.level is Level.ERROR for r in errors.records)
    assert errors.records[0].message.startswith("[db] query failed: Connection TIMEOUT")

    assert engine.scan_file(path, keyword="TIMEOUT").stats.matched_records == 2
    assert engine.scan_file(path, keyword="timeout").stats.matched_records == 0
    assert engine.scan_file(path, keyword="timeout", case_insensitive=True).stats.matched_records == 2
    # the keyword never matches level tokens, timestamps, or malformed lines
    assert engine.scan_file(path, keyword="ERROR").stats.matched_records == 0
    assert engine.scan_file(path, keyword="2026-03-14").stats.matched_records == 0
    assert engine.scan_file(path, keyword="SQLTransient").stats.matched_records == 0


def test_sample_app_summary_top_patterns(fixtures_dir):
    r = engine.scan_file(fixtures_dir / "sample_app.log", levels=["WARN", "ERROR"], summary_top=4)
    got = [(p.level, p.count, p.pattern) for p in r.summary]
    assert got == [
        (Level.ERROR, 2, "[db] query failed: Connection TIMEOUT after #ms host=#.#.#.#"),
        (Level.WARN, 2, "[cache] redis latency #ms above threshold #ms"),
        (Level.ERROR, 1, "[db] query failed: deadlock detected, retrying (attempt #)"),
        (Level.ERROR, 1, "[http] unhandled exception: NullPointerException at RefundService:#"),
    ]
    assert r.stats.summary_distinct == 8 and r.stats.summary_untracked == 0


def test_malformed_mix_fixture(fixtures_dir):
    s = engine.scan_file(fixtures_dir / "malformed_mix.log").stats
    assert (s.total_lines, s.parsed_records, s.malformed_lines, s.blank_lines) == (17, 4, 12, 1)
    assert s.malformed_by_reason == {"too_long": 0, "bad_timestamp": 8, "bad_level": 4}
    assert s.level_counts == {"DEBUG": 1, "INFO": 1, "WARN": 1, "ERROR": 1}


def test_crlf_fixture_strips_carriage_returns(fixtures_dir):
    r = engine.scan_file(fixtures_dir / "crlf.log", limit=10)
    assert [x.message for x in r.records] == ["first", "second", "third (no terminator)"]
    assert (r.stats.total_lines, r.stats.blank_lines) == (4, 1)


def test_empty_and_blank_fixtures(fixtures_dir):
    e = engine.scan_file(fixtures_dir / "empty.log").stats
    assert (e.total_lines, e.parsed_records, e.bytes_scanned) == (0, 0, 0)
    assert e.min_timestamp_us is None and e.max_timestamp_us is None
    b = engine.scan_file(fixtures_dir / "blank_lines.log").stats
    assert (b.total_lines, b.blank_lines, b.parsed_records, b.malformed_lines) == (4, 4, 0, 0)


def test_boundary_timestamps_use_independent_calendar_math(fixtures_dir):
    r = engine.scan_file(fixtures_dir / "boundary_timestamps.log", limit=10)
    assert r.stats.parsed_records == 6 and r.stats.malformed_lines == 1  # 2100-02-29 does not exist
    expect = [
        0,
        calendar.timegm((1999, 12, 31, 23, 59, 59)) * 1_000_000 + 999_999,
        calendar.timegm((2000, 2, 29, 12, 0, 0)) * 1_000_000,
        calendar.timegm((2024, 2, 29, 0, 0, 0)) * 1_000_000,
        calendar.timegm((2038, 1, 19, 3, 14, 7)) * 1_000_000,
        calendar.timegm((9999, 12, 31, 23, 59, 59)) * 1_000_000 + 999_999,  # 9 digits truncated to 6
    ]
    assert [x.timestamp_us for x in r.records] == expect
    assert r.records[0].timestamp.isoformat() == "1970-01-01T00:00:00+00:00"


# ---- text handling -----------------------------------------------------------------------------------


def test_unicode_invalid_utf8_and_nul(fixtures_dir):
    raw = (fixtures_dir / "unicode.log").read_bytes()
    r = engine.scan_file(fixtures_dir / "unicode.log", limit=10)
    assert r.stats.parsed_records == 4 and r.stats.malformed_lines == 0
    assert r.records[0].message == "café ☕ résumé 日本語 🚀"
    # invalid UTF-8 becomes U+FFFD exactly as bytes.decode(errors="replace") would
    line2 = raw.split(b"\n")[1]
    assert r.records[1].message == line2.split(b" ERROR ", 1)[1].decode("utf-8", "replace")
    assert "�" in r.records[1].message
    assert r.records[2].message == "nul:\x00:inside"  # embedded NUL survives


def test_keyword_search_is_bytewise_and_ci_is_ascii_only(fixtures_dir):
    path = fixtures_dir / "unicode.log"
    assert engine.scan_file(path, keyword="日本語").stats.matched_records == 1
    assert engine.scan_file(path, keyword="ÉCOLE").stats.matched_records == 1
    assert engine.scan_file(path, keyword="école", case_insensitive=True).stats.matched_records == 0  # no Unicode folding
    assert engine.scan_file(path, keyword="case", case_insensitive=True).stats.matched_records == 1
    assert engine.scan_file(path, keyword=b"nul:\x00:in").stats.matched_records == 1  # NUL inside the keyword
    assert engine.scan_file(path, keyword=b"\xff\xfe").stats.matched_records == 1  # raw bytes


# ---- inputs ------------------------------------------------------------------------------------------


def test_accepts_str_bytes_and_pathlike_paths(fixtures_dir):
    p = fixtures_dir / "crlf.log"
    a = engine.scan_file(p).stats.comparable()
    assert engine.scan_file(str(p)).stats.comparable() == a
    assert engine.scan_file(os.fsencode(p)).stats.comparable() == a


def test_scan_bytes_accepts_bytes_like_objects():
    data = b"2026-01-01T00:00:00Z INFO x\n"
    ref = engine.scan_bytes(data).stats.comparable()
    assert engine.scan_bytes(bytearray(data)).stats.comparable() == ref
    assert engine.scan_bytes(memoryview(data)).stats.comparable() == ref
    with pytest.raises(InvalidArgumentError):
        engine.scan_bytes("a str is not bytes")  # type: ignore[arg-type]
    assert engine.scan_bytes(b"").stats.total_lines == 0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"offset": -1},
        {"limit": -1},
        {"limit": models.MAX_RESULTS + 1},
        {"offset": 1 << 64},
        {"offset": True},
        {"offset": 1.5},
        {"summary_top": -1},
        {"summary_top": models.MAX_SUMMARY_TOP_K + 1},
        {"levels": []},
        {"levels": ["FATAL"]},
        {"levels": [7]},
        {"levels": [True]},
        {"keyword": 123},
        {"keyword": "x" * (models.MAX_KEYWORD_LEN + 1)},
        {"case_insensitive": 1},
        {"time_from_us": 1},
        {"time_to_us": 1},
        {"time_from_us": 5, "time_to_us": 4},
        {"time_from_us": 1 << 63, "time_to_us": 1 << 63},
        {"max_line_len": 0},
        {"max_line_len": models.MAX_LINE_LEN_LIMIT + 1},
        {"read_chunk_size": 100},
        {"read_chunk_size": models.MAX_CHUNK_SIZE + 1},
        {"max_result_bytes": 0},
        {"summary_max_keys": 0},
    ],
)
def test_invalid_arguments_raise_before_reaching_native_code(kwargs):
    """ctypes would silently wrap -1 to 2**64-1; every one of these must be rejected in Python."""
    with pytest.raises(InvalidArgumentError) as ei:
        engine.scan_bytes(b"2026-01-01T00:00:00Z INFO x\n", **kwargs)
    assert isinstance(ei.value, ValueError)
    assert ei.value.code == "invalid_argument"


def test_levels_accept_names_ints_and_enums_case_insensitively():
    data = b"2026-01-01T00:00:00Z WARN a\n2026-01-01T00:00:00Z ERROR b\n2026-01-01T00:00:00Z INFO c\n"
    for levels in (["warn", "Error"], [2, 3], [Level.WARN, Level.ERROR], ("WARN", Level.ERROR)):
        assert engine.scan_bytes(data, levels=levels).stats.matched_records == 2


def test_nul_in_path_is_rejected_not_truncated(tmp_path):
    (tmp_path / "a.log").write_bytes(b"2026-01-01T00:00:00Z INFO x\n")
    with pytest.raises(InvalidArgumentError, match="NUL"):
        engine.scan_file(str(tmp_path / "a.log") + "\x00ignored")
    with pytest.raises(InvalidArgumentError):
        engine.scan_file(12345)  # type: ignore[arg-type]


# ---- error mapping ---------------------------------------------------------------------------------


def test_missing_file(tmp_path):
    with pytest.raises(LogFileNotFoundError) as ei:
        engine.scan_file(tmp_path / "missing.log")
    exc = ei.value
    assert isinstance(exc, FileNotFoundError) and isinstance(exc, LogLensError)
    assert exc.status == -4 and exc.code == "not_found"
    assert "missing.log" in str(exc)


def test_directory_is_invalid_argument(tmp_path):
    with pytest.raises(InvalidArgumentError, match="directory"):
        engine.scan_file(tmp_path)


def test_unreadable_file_maps_to_permission_error(tmp_path):
    """Run the scan as an unprivileged user in a child process (root bypasses file modes)."""
    import subprocess
    import sys

    p = tmp_path / "secret.log"
    p.write_bytes(b"2026-01-01T00:00:00Z INFO x\n")
    p.chmod(0)
    tmp_path.chmod(0o755)
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from loglens import engine\n"
        "from loglens.errors import LogPermissionError\n"
        "try:\n    engine.scan_file(%r)\nexcept LogPermissionError as e:\n"
        "    print('OK', isinstance(e, PermissionError), e.status, e.code)\n"
    ) % (str(Path(engine.__file__).resolve().parents[1]), str(p))

    def demote() -> None:
        os.setgid(65534)
        os.setuid(65534)

    try:
        proc = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True,
                              preexec_fn=demote if os.geteuid() == 0 else None)
    except (PermissionError, OSError) as exc:  # cannot drop privileges in this sandbox
        pytest.skip(f"cannot demote to an unprivileged user: {exc}")
    assert proc.stdout.strip() == "OK True -5 permission_denied", proc.stderr


def test_errors_are_thread_local_details(tmp_path):
    """ll_last_error() is per thread: concurrent failures must each report their own path."""
    errors: list[str] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        for _ in range(50):
            try:
                engine.scan_file(tmp_path / f"missing_{i}.log")
            except LogFileNotFoundError as e:
                with lock:
                    errors.append(f"{i}:{e}")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(errors) == 300
    assert all(e.split(":", 1)[0] in e.split("missing_")[1].split(".log")[0] for e in errors)


# ---- query semantics through the wrapper --------------------------------------------------------------


def test_pagination_covers_every_match_exactly_once(fixtures_dir):
    path = fixtures_dir / "sample_app.log"
    everything = engine.scan_file(path, levels=["INFO"], limit=1000)
    assert everything.stats.matched_records == 13
    seen: list[int] = []
    for off in range(0, 20, 5):
        page = engine.scan_file(path, levels=["INFO"], offset=off, limit=5)
        assert page.stats.matched_records == 13  # total is reported on every page
        seen += [r.line_number for r in page.records]
    assert seen == [r.line_number for r in everything.records]


def test_time_range_filter(fixtures_dir):
    path = fixtures_dir / "sample_app.log"
    r = engine.scan_file(path, time_from_us=BASE + 8_000_000, time_to_us=BASE + 9_000_000, limit=50)
    # 09:00:08.002 (line 10) and 09:00:08.120 (line 14) are inside [08.000, 09.000]; line 15 is at 09.340
    assert [x.line_number for x in r.records] == [10, 14]
    assert all(BASE + 8_000_000 <= x.timestamp_us <= BASE + 9_000_000 for x in r.records)


def test_result_byte_budget_flag():
    lines = b"".join(b"2026-01-01T00:00:%02dZ INFO %s\n" % (i, b"x" * 30) for i in range(10))
    r = engine.scan_bytes(lines, limit=100, max_result_bytes=100)
    assert r.stats.result_budget_exhausted is True
    assert len(r.records) == 3 and r.stats.matched_records == 10  # 31 bytes each -> three fit in 100


def test_long_lines_do_not_hit_the_python_object_layer():
    huge = b"2026-01-01T00:00:00Z INFO " + b"x" * 200_000 + b"\n"
    ok = b"2026-01-01T00:00:01Z INFO fine\n"
    r = engine.scan_bytes(huge + ok, limit=10)
    assert r.stats.malformed_by_reason["too_long"] == 1
    assert [x.message for x in r.records] == ["fine"] and r.records[0].line_number == 2


# ---- native memory ownership --------------------------------------------------------------------------


def test_native_result_is_freed_exactly_once_even_when_conversion_fails(monkeypatch):
    freed: list[int] = []
    original_close = engine._NativeResult.close

    def counting_close(self):
        if self._ptr:
            freed.append(1)
        original_close(self)

    monkeypatch.setattr(engine._NativeResult, "close", counting_close)

    def boom(self, guard):
        raise RuntimeError("conversion failed halfway")

    monkeypatch.setattr(engine.Engine, "_read_records", boom)
    with pytest.raises(RuntimeError):
        engine.scan_bytes(b"2026-01-01T00:00:00Z INFO x\n", limit=5)
    assert freed == [1]


def test_double_close_and_use_after_close_are_safe():
    eng = engine.Engine()
    from ctypes import byref

    from loglens._native import LLResultPtr

    out = LLResultPtr()
    assert eng.lib.cdll.ll_scan_buffer(b"2026-01-01T00:00:00Z INFO x\n", 28, None, None, byref(out)) == 0
    guard = engine._NativeResult(eng.lib, out)
    guard.close()
    guard.close()  # no double free
    with pytest.raises(InternalError):
        _ = guard.ptr


def _rss_kb() -> int:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * (os.sysconf("SC_PAGE_SIZE") // 1024)


def test_repeated_scans_do_not_leak_native_memory():
    """Heuristic guard (RSS is noisy): 4000 scans that each build records + summary must not grow memory."""
    data = b"".join(b"2026-01-01T00:00:%02dZ ERROR request %d failed host-%d\n" % (i % 60, i, i % 7) for i in range(300))

    def run(n: int) -> None:
        for _ in range(n):
            r = engine.scan_bytes(data, limit=300, summary_top=10)
            assert r.stats.parsed_records == 300

    run(300)  # warm up allocator pools
    before = _rss_kb()
    run(4000)
    growth_mb = (_rss_kb() - before) / 1024
    assert growth_mb < 8, f"RSS grew by {growth_mb:.1f} MB over 4000 scans"


def test_concurrent_scans_share_one_library_safely(fixtures_dir):
    path = fixtures_dir / "sample_app.log"
    ref = engine.scan_file(path, levels=["WARN", "ERROR"], limit=100, summary_top=5).comparable()
    results: list[object] = []
    lock = threading.Lock()

    def worker() -> None:
        for _ in range(100):
            r = engine.scan_file(path, levels=["WARN", "ERROR"], limit=100, summary_top=5).comparable()
            with lock:
                results.append(r == ref)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 800 and all(results)


def test_wrapper_error_from_scan_failure_includes_native_detail(tmp_path):
    with pytest.raises(LogFileNotFoundError) as ei:
        engine.scan_file(tmp_path / "nested" / "dir" / "x.log")
    assert ei.value.detail and "cannot open" in ei.value.detail
