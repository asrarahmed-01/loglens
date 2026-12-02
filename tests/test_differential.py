"""Differential tests: the native engine must agree with the independent pure-Python implementation.

The two share only the *specification*. Calendar arithmetic differs (C: Hinnant's algorithm, Python:
``datetime.date``), line splitting differs (C: streaming state machine, Python: ``bytes.split`` + carry),
so agreement over thousands of random inputs is meaningful evidence for both.
"""

from __future__ import annotations

import calendar
import datetime as dt
import os
import random

import pytest

from loglens import engine, pure
from loglens.models import Level
from loggen import any_line, build_data, valid_line

ITERS = int(os.environ.get("LOGLENS_FUZZ_ITERS", "400"))


# ---- single-line parser ------------------------------------------------------------------------------


def _native_parse(line: bytes):
    """Run one line through the C engine, return (reason_name | (ts, level, msg))."""
    r = engine.scan_bytes(line, limit=1)
    s = r.stats
    if s.parsed_records == 1:
        rec = r.records[0]
        return rec.timestamp_us, int(rec.level), rec.message
    assert s.malformed_lines == 1, (line, s)
    return [name for name, n in s.malformed_by_reason.items() if n][0]


def _oracle_parse(line: bytes):
    out = pure.parse_line(line)
    if isinstance(out, int):
        return ("too_long", "bad_timestamp", "bad_level")[out]
    ts, level, msg = out
    return ts, level, msg.decode("utf-8", "replace")


def test_parse_agrees_on_random_and_mutated_lines():
    rng = random.Random(1234)
    checked = 0
    for _ in range(ITERS * 25):
        line = any_line(rng, long_len=100)
        if b"\n" in line or line.endswith(b"\r") or not line or len(line) > 60_000:
            continue
        assert _native_parse(line) == _oracle_parse(line), line
        checked += 1
    assert checked > ITERS * 15


def test_calendar_dates_agree_with_independent_calendar_math():
    years = [1970, 1971, 1999, 2000, 2023, 2024, 2100, 2400, 9999]
    lines: list[bytes] = []
    expected: list[int | None] = []
    for y in years:
        for m in range(0, 14):
            for d in range(0, 33):
                lines.append(b"%04d-%02d-%02dT12:34:56.789Z INFO x" % (y, m, d))
                try:
                    dt.date(y, m, d)
                    expected.append(calendar.timegm((y, m, d, 12, 34, 56)) * 1_000_000 + 789_000)
                except ValueError:
                    expected.append(None)
    r = engine.scan_bytes(b"\n".join(lines) + b"\n", limit=len(lines))
    valid = [(i + 1, e) for i, e in enumerate(expected) if e is not None]
    assert [(x.line_number, x.timestamp_us) for x in r.records] == valid
    assert r.stats.malformed_by_reason["bad_timestamp"] == len(lines) - len(valid)
    assert len(valid) > 3000  # the table really covers many valid dates


def test_time_of_day_bounds():
    lines, expected = [], []
    for h in (0, 1, 12, 23, 24, 25, 99):
        for mi in (0, 1, 59, 60, 61, 99):
            for s in (0, 1, 59, 60, 61, 99):
                lines.append(b"2026-01-01T%02d:%02d:%02dZ INFO x" % (h, mi, s))
                expected.append(h <= 23 and mi <= 59 and s <= 59)
    r = engine.scan_bytes(b"\n".join(lines), limit=len(lines))
    assert [x.line_number - 1 for x in r.records] == [i for i, ok in enumerate(expected) if ok]


# ---- whole-scan differential fuzz ---------------------------------------------------------------------


def _random_params(rng: random.Random, n_bytes: int) -> dict:
    p: dict = {}
    if rng.random() < 0.6:
        p["levels"] = rng.sample(list(Level), rng.randint(1, 4))
    if rng.random() < 0.5:
        p["keyword"] = "".join(rng.choice("abE1 -=") for _ in range(rng.randint(1, 3)))
        p["case_insensitive"] = rng.random() < 0.5
    if rng.random() < 0.25:
        base = int(dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc).timestamp() * 1e6)
        a = base + rng.randint(0, 200) * 86_400_000_000
        p["time_from_us"], p["time_to_us"] = a, a + rng.randint(0, 120) * 86_400_000_000
    if rng.random() < 0.4:
        p["offset"] = rng.randint(0, 8)
    p["limit"] = rng.choice([0, 1, 5, 50, 1000])
    if rng.random() < 0.4:
        p["summary_top"] = rng.randint(1, 8)
        if rng.random() < 0.5:
            p["summary_max_keys"] = rng.randint(1, 6)
    p["max_line_len"] = rng.choice([30, 64, 100, 200, 65536])
    if rng.random() < 0.15:
        p["max_result_bytes"] = rng.randint(1, 400)
    return p


def _cmp(label: str, a, b, params, data=None):
    if a.comparable() != b.comparable():
        raise AssertionError(f"{label}: native and pure differ\nparams={params}\nnative={a.comparable()}\npure  ={b.comparable()}\ndata[:300]={(data or b'')[:300]!r}")


def test_native_equals_pure_on_random_inputs():
    rng = random.Random(20260314)
    for it in range(ITERS):
        big = it % 5 == 0
        data = build_data(rng, rng.randint(150, 450) if big else rng.randint(0, 60))
        params = _random_params(rng, len(data))
        # tiny read chunks for the pure side and the file path: forces carry/boundary logic on both
        chunk = {"read_chunk_size": 4096} if big or rng.random() < 0.3 else {}
        _cmp("bytes", engine.scan_bytes(data, **params), pure.scan_bytes(data, **params, **chunk), params, data)


def test_native_equals_pure_for_files_with_small_read_chunks(tmp_path):
    rng = random.Random(77)
    for it in range(max(20, ITERS // 8)):
        data = build_data(rng, rng.randint(200, 700))
        params = _random_params(rng, len(data))
        path = tmp_path / f"f{it}.log"
        path.write_bytes(data)
        for chunk in (4096, 5000, 65536):
            _cmp(f"file chunk={chunk}", engine.scan_file(path, **params, read_chunk_size=chunk),
                 pure.scan_file(path, **params, read_chunk_size=chunk), params, data)
        # and the buffer API must agree with the file API
        assert engine.scan_bytes(data, **params).comparable() == engine.scan_file(path, **params, read_chunk_size=4096).comparable()


@pytest.mark.parametrize("pad", range(0, 130, 3))
def test_crlf_and_long_lines_split_across_4096_byte_chunk_boundaries(tmp_path, pad):
    """Slide a CRLF pair, a too-long line and a normal line across the 4096-byte read boundary."""
    filler = b"2026-01-01T00:00:00Z INFO " + b"f" * 40 + b"\r\n"
    head = b"".join(filler for _ in range(4096 // len(filler)))
    head += b"x" * 0
    for body in (
        b"2026-01-01T00:00:01Z WARN crlf split\r\n2026-01-01T00:00:02Z ERROR next\r\n",
        b"2026-01-01T00:00:01Z WARN " + b"L" * 150 + b"\n2026-01-01T00:00:02Z ERROR after long\n",
        b"\n\n\r\n2026-01-01T00:00:03Z INFO tail without newline",
    ):
        data = head + b"p" * pad + b"\n" + body
        path = tmp_path / "b.log"
        path.write_bytes(data)
        kw = dict(limit=1000, max_line_len=120, summary_top=3)
        n = engine.scan_file(path, **kw, read_chunk_size=4096)
        p = pure.scan_file(path, **kw, read_chunk_size=4096)
        _cmp(f"pad={pad}", n, p, kw, data)
        _cmp("bytes-vs-file", engine.scan_bytes(data, **kw), n, kw, data)


def test_summary_key_cap_semantics_match():
    # 30 distinct patterns appearing in an interleaved order; cap of 7 tracked keys
    rng = random.Random(5)
    msgs = [b"alpha%c beta" % (97 + i % 26) + b"x" * (i // 26) for i in range(30)]
    lines = []
    for i in range(400):
        m = msgs[rng.randrange(30)] if i > 20 else msgs[i % 30]
        lines.append(b"2026-01-01T00:00:00Z ERROR " + m + b" id=%d" % i)
    data = b"\n".join(lines) + b"\n"
    kw = dict(summary_top=10, summary_max_keys=7)
    n, p = engine.scan_bytes(data, **kw), pure.scan_bytes(data, **kw)
    _cmp("cap", n, p, kw)
    assert n.stats.summary_distinct == 7 and n.stats.summary_untracked > 0


def test_every_fixture_matches_across_parameter_sets(fixtures_dir):
    param_sets = [
        {},
        {"limit": 1000},
        {"levels": ["ERROR", "WARN"], "limit": 1000, "summary_top": 5},
        {"keyword": "timeout", "case_insensitive": True, "limit": 10},
        {"keyword": "é", "limit": 10},
        {"offset": 2, "limit": 3},
        {"max_line_len": 40, "limit": 100},
    ]
    files = sorted(p for p in fixtures_dir.iterdir() if p.suffix == ".log")
    assert len(files) >= 7
    for f in files:
        for params in param_sets:
            _cmp(f.name, engine.scan_file(f, **params), pure.scan_file(f, **params), params)


def test_errors_agree_between_implementations(tmp_path):
    from loglens.errors import InvalidArgumentError, LogFileNotFoundError

    for fn in (engine.scan_file, pure.scan_file):
        with pytest.raises(LogFileNotFoundError):
            fn(tmp_path / "nope.log")
        with pytest.raises(InvalidArgumentError):
            fn(tmp_path)
        with pytest.raises(InvalidArgumentError):
            fn(tmp_path / "x.log", offset=-1)
