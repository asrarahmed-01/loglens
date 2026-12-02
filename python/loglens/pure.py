"""Pure-Python implementation of the LogLens specification (DESIGN.md section 4).

Two jobs:
  1. the *baseline* in the benchmarks, so it is written the way a competent Python programmer would
     write a fast log scanner: bulk reads, ``bytes.split``, a compiled regex fast path, cached date
     conversions. It is not a strawman;
  2. the *oracle* for differential tests: ``parse_line`` is a literal step-by-step port of the C parser
     (independent calendar arithmetic via ``datetime``), and ``scan_file``/``scan_bytes`` return the same
     dataclasses as the native wrapper so results can be compared with ``==``.

Memory is bounded the same way as the C engine: the file is read in chunks, only the partial last line is
carried over, and over-long lines are discarded without buffering.
"""

from __future__ import annotations

import datetime as _dt
import heapq
import os
import re
import time
from typing import Iterator

from .errors import InvalidArgumentError, LogFileNotFoundError, LogIOError, LogPermissionError
from .models import (
    MALFORMED_REASONS,
    PATTERN_MAX_LEN,
    Level,
    PatternCount,
    Record,
    ScanParams,
    ScanResult,
    Stats,
    build_params,
)

REASON_TOO_LONG = 0
REASON_BAD_TIMESTAMP = 1
REASON_BAD_LEVEL = 2

_UNIX_EPOCH_ORDINAL = _dt.date(1970, 1, 1).toordinal()
_LEVEL_TOKENS = ((b"ERROR", 3), (b"DEBUG", 0), (b"INFO", 1), (b"WARN", 2))
_LEVEL_BY_TOKEN = {b"DEBUG": 0, b"INFO": 1, b"WARN": 2, b"ERROR": 3}
_DIGITS = re.compile(rb"[0-9]+")
_CACHE_CAP = 4096  # max entries per timestamp-component cache (a few hundred KiB each)

# Fast path. Anything that does not match is re-parsed by the literal parser below, which also decides
# the malformed reason, so the regex only has to be right about what it *accepts*.
_LINE_RE = re.compile(
    rb"(\d{4}-\d\d-\d\d)T(\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z +(DEBUG|INFO|WARN|ERROR)(?: +(.*))?",
    re.DOTALL,
)


def _is_digit(b: int) -> bool:
    return 48 <= b <= 57


def parse_line(line: bytes) -> tuple[int, int, bytes] | int:
    """Literal port of ``ll_parse_line``. Returns ``(ts_us, level, message)`` or a malformed reason code."""
    n = len(line)
    if n < 20:
        return REASON_BAD_TIMESTAMP
    for i in (0, 1, 2, 3, 5, 6, 8, 9, 11, 12, 14, 15, 17, 18):
        if not _is_digit(line[i]):
            return REASON_BAD_TIMESTAMP
    if line[4] != 45 or line[7] != 45 or line[10] != 84 or line[13] != 58 or line[16] != 58:  # - - T : :
        return REASON_BAD_TIMESTAMP

    pos = 19
    frac_us = 0
    if line[pos] == 46:  # '.'
        pos += 1
        scale = 100000
        ndigits = 0
        while pos < n and _is_digit(line[pos]):
            if ndigits < 6:
                frac_us += (line[pos] - 48) * scale
                scale //= 10
            ndigits += 1
            pos += 1
            if ndigits > 9:
                return REASON_BAD_TIMESTAMP
        if ndigits == 0:
            return REASON_BAD_TIMESTAMP
    if pos >= n or line[pos] != 90:  # 'Z'
        return REASON_BAD_TIMESTAMP
    pos += 1

    year, month, day = int(line[0:4]), int(line[5:7]), int(line[8:10])
    hour, minute, second = int(line[11:13]), int(line[14:16]), int(line[17:19])
    if year < 1970 or hour > 23 or minute > 59 or second > 59:
        return REASON_BAD_TIMESTAMP
    try:
        days = _dt.date(year, month, day).toordinal() - _UNIX_EPOCH_ORDINAL
    except ValueError:
        return REASON_BAD_TIMESTAMP

    if pos == n:
        return REASON_BAD_LEVEL
    if line[pos] != 32:
        return REASON_BAD_TIMESTAMP
    while pos < n and line[pos] == 32:
        pos += 1
    if pos == n:
        return REASON_BAD_LEVEL
    for token, level in _LEVEL_TOKENS:
        if line.startswith(token, pos):
            pos += len(token)
            break
    else:
        return REASON_BAD_LEVEL
    if pos < n and line[pos] != 32:
        return REASON_BAD_LEVEL
    while pos < n and line[pos] == 32:
        pos += 1
    ts_us = (days * 86400 + hour * 3600 + minute * 60 + second) * 1_000_000 + frac_us
    return ts_us, level, line[pos:]


def normalize_pattern(msg: bytes) -> bytes:
    """Digit runs -> '#', then truncate to PATTERN_MAX_LEN bytes (same order as the C code)."""
    return _DIGITS.sub(b"#", msg)[:PATTERN_MAX_LEN]


def _chunks_from_file(f, size: int) -> Iterator[bytes]:
    while True:
        chunk = f.read(size)
        if not chunk:
            return
        yield chunk


def _chunks_from_bytes(data: bytes, size: int) -> Iterator[bytes]:
    for off in range(0, len(data), size):
        yield data[off : off + size]


def _run(chunks: Iterator[bytes], p: ScanParams) -> ScanResult:
    t0 = time.perf_counter_ns()

    max_len = p.max_line_len
    mask = p.level_mask
    limit = p.limit
    offset = p.offset
    budget = p.max_result_bytes
    has_range = p.time_from_us is not None
    t_from = p.time_from_us if has_range else 0
    t_to = p.time_to_us if has_range else 0
    kw = p.keyword.lower() if p.case_insensitive else p.keyword
    ci = p.case_insensitive
    top = p.summary_top
    max_keys = p.summary_max_keys

    total = parsed = malformed = blank = matched = 0
    nbytes = 0
    level_counts = [0, 0, 0, 0]
    mal = [0, 0, 0]
    min_ts = max_ts = 0
    records: list[Record] = []
    result_bytes = 0
    exhausted = False
    table: dict[tuple[int, bytes], int] = {}
    untracked = 0

    # Per-distinct-value caches. Every one is capped: with microsecond timestamps the number of distinct fractions
    # grows with the file, and an uncapped dict made memory proportional to the input (measured: 81 MiB on a 42 MiB
    # file, see tests/test_large_file.py). Past the cap, values are simply recomputed.
    day_cache: dict[bytes, int] = {}  # b"2026-01-15" -> days since epoch, or -1 if invalid
    tod_cache: dict[bytes, int] = {}  # b"10:23:45"   -> seconds, or -1 if invalid
    frac_cache: dict[bytes, int] = {}  # b"123456"    -> microseconds
    match_line = _LINE_RE.fullmatch
    levels = list(Level)

    def process(lines: list[bytes]) -> None:
        nonlocal total, parsed, malformed, blank, matched, min_ts, max_ts, result_bytes, exhausted, untracked
        for line in lines:
            total += 1
            n = len(line)
            if n > max_len:
                malformed += 1
                mal[0] += 1
                continue
            if n and line[-1] == 13:  # one trailing '\r'
                line = line[:-1]
                n -= 1
            if n == 0:
                blank += 1
                continue

            m = match_line(line)
            parsed_line: tuple[int, int, bytes] | None = None
            if m is not None:
                date, tod, frac, lvtok, msg = m.groups()
                days = day_cache.get(date)
                if days is None:
                    days = _days_or_minus1(date)
                    if len(day_cache) < _CACHE_CAP:
                        day_cache[date] = days
                secs = tod_cache.get(tod)
                if secs is None:
                    secs = _tod_or_minus1(tod)
                    if len(tod_cache) < _CACHE_CAP:
                        tod_cache[tod] = secs
                if days >= 0 and secs >= 0:
                    if frac is None:
                        f_us = 0
                    else:
                        f_us = frac_cache.get(frac)
                        if f_us is None:
                            f_us = int(frac[:6].ljust(6, b"0"))
                            if len(frac_cache) < _CACHE_CAP:
                                frac_cache[frac] = f_us
                    parsed_line = ((days * 86400 + secs) * 1_000_000 + f_us, _LEVEL_BY_TOKEN[lvtok], msg if msg is not None else b"")
            if parsed_line is None:
                r = parse_line(line)  # authoritative classification of everything the fast path rejects
                if isinstance(r, int):
                    malformed += 1
                    mal[r] += 1
                    continue
                parsed_line = r

            ts, level, msg = parsed_line
            parsed += 1
            level_counts[level] += 1
            if parsed == 1:
                min_ts = max_ts = ts
            elif ts < min_ts:
                min_ts = ts
            elif ts > max_ts:
                max_ts = ts

            if not (mask >> level) & 1:
                continue
            if has_range and not t_from <= ts <= t_to:
                continue
            if kw and kw not in (msg.lower() if ci else msg):
                continue

            idx = matched
            matched += 1
            if top:
                key = (level, normalize_pattern(msg))
                cnt = table.get(key)
                if cnt is not None:
                    table[key] = cnt + 1
                elif len(table) >= max_keys:
                    untracked += 1
                else:
                    table[key] = 1
            if idx >= offset and len(records) < limit and not exhausted:
                cost = len(msg) + 1
                if result_bytes + cost > budget:
                    exhausted = True
                else:
                    result_bytes += cost
                    records.append(Record(total, ts, levels[level], msg.decode("utf-8", "replace")))

    carry = b""
    discarding = False
    for chunk in chunks:
        nbytes += len(chunk)
        if discarding:
            i = chunk.find(b"\n")
            if i < 0:
                continue
            chunk = chunk[i + 1 :]
            discarding = False
        data = carry + chunk if carry else chunk
        lines = data.split(b"\n")
        carry = lines.pop()
        process(lines)
        if len(carry) > max_len:  # the unfinished line is already too long: count it now, skip the rest of it
            total += 1
            malformed += 1
            mal[0] += 1
            carry = b""
            discarding = True
    if carry and not discarding:
        process([carry])

    summary: list[PatternCount] = []
    if top and table:
        best = heapq.nsmallest(top, table.items(), key=lambda kv: (-kv[1], -kv[0][0], kv[0][1]))
        summary = [PatternCount(levels[k[0]], count, k[1].decode("utf-8", "replace")) for k, count in best]

    elapsed = time.perf_counter_ns() - t0
    stats = Stats(
        bytes_scanned=nbytes,
        total_lines=total,
        parsed_records=parsed,
        malformed_lines=malformed,
        blank_lines=blank,
        matched_records=matched,
        level_counts={lv.name: level_counts[int(lv)] for lv in Level},
        malformed_by_reason=dict(zip(MALFORMED_REASONS, mal)),
        min_timestamp_us=min_ts if parsed else None,
        max_timestamp_us=max_ts if parsed else None,
        summary_distinct=len(table),
        summary_untracked=untracked,
        result_budget_exhausted=exhausted,
        elapsed_ns=elapsed,
    )
    return ScanResult(stats=stats, records=tuple(records), summary=tuple(summary), wall_ns=elapsed)


def _days_or_minus1(date: bytes) -> int:
    year = int(date[0:4])
    if year < 1970:
        return -1
    try:
        return _dt.date(year, int(date[5:7]), int(date[8:10])).toordinal() - _UNIX_EPOCH_ORDINAL
    except ValueError:
        return -1


def _tod_or_minus1(tod: bytes) -> int:
    h, m, s = int(tod[0:2]), int(tod[3:5]), int(tod[6:8])
    if h > 23 or m > 59 or s > 59:
        return -1
    return h * 3600 + m * 60 + s


def scan_bytes(data: bytes | bytearray | memoryview, **kwargs: object) -> ScanResult:
    p = build_params(**kwargs)  # type: ignore[arg-type]
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise InvalidArgumentError(f"data must be bytes-like, got {type(data).__name__}")
    return _run(_chunks_from_bytes(bytes(data), p.read_chunk_size), p)


def scan_file(path: str | os.PathLike[str] | bytes, **kwargs: object) -> ScanResult:
    p = build_params(**kwargs)  # type: ignore[arg-type]
    try:
        raw = os.fsencode(path)
    except TypeError:
        raise InvalidArgumentError(f"path must be str, bytes or PathLike, got {type(path).__name__}") from None
    if b"\x00" in raw:
        raise InvalidArgumentError("path contains a NUL byte")
    try:
        with open(raw, "rb", buffering=0) as f:
            return _run(_chunks_from_file(f, p.read_chunk_size), p)
    except FileNotFoundError as exc:
        raise LogFileNotFoundError(f"cannot open {os.fsdecode(raw)!r}: {exc.strerror}") from exc
    except NotADirectoryError as exc:
        raise LogFileNotFoundError(f"cannot open {os.fsdecode(raw)!r}: {exc.strerror}") from exc
    except IsADirectoryError as exc:
        raise InvalidArgumentError(f"{os.fsdecode(raw)!r} is a directory") from exc
    except PermissionError as exc:
        raise LogPermissionError(f"cannot open {os.fsdecode(raw)!r}: {exc.strerror}") from exc
    except OSError as exc:
        raise LogIOError(f"read error on {os.fsdecode(raw)!r}: {exc.strerror}") from exc
