"""Plain-Python data model shared by the native wrapper, the pure-Python implementation and the API.

Nothing here touches ctypes: results are ordinary immutable objects with no native lifetime.
"""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Iterable, Mapping, Sequence

from .errors import InvalidArgumentError

# --- limits: mirrored from native/include/loglens.h (a test asserts they match) -----------------
DEFAULT_MAX_LINE_LEN = 64 * 1024
MAX_LINE_LEN_LIMIT = 16 * 1024 * 1024
DEFAULT_CHUNK_SIZE = 1 << 20
MIN_CHUNK_SIZE = 4096
MAX_CHUNK_SIZE = 64 * 1024 * 1024
MAX_KEYWORD_LEN = 1 << 20
MAX_RESULTS = 1048576
DEFAULT_MAX_RESULT_BYTES = 64 * 1024 * 1024
MAX_RESULT_BYTES_LIMIT = 1024 * 1024 * 1024
MAX_SUMMARY_TOP_K = 100
DEFAULT_SUMMARY_MAX_KEYS = 100_000
MAX_SUMMARY_MAX_KEYS = 4_000_000
PATTERN_MAX_LEN = 256

QF_CASE_INSENSITIVE = 0x1
QF_TIME_RANGE = 0x2

_U64_MAX = (1 << 64) - 1
_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1


class Level(IntEnum):
    DEBUG = 0
    INFO = 1
    WARN = 2
    ERROR = 3

    @classmethod
    def parse(cls, value: "Level | str | int") -> "Level":
        if isinstance(value, Level):
            return value
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                raise InvalidArgumentError(f"unknown level {value!r}; expected one of DEBUG, INFO, WARN, ERROR") from None
        if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= 3:
            return cls(value)
        raise InvalidArgumentError(f"invalid level {value!r}")


ALL_LEVELS_MASK = 0xF
MALFORMED_REASONS = ("too_long", "bad_timestamp", "bad_level")
EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)


def levels_to_mask(levels: Iterable["Level | str | int"] | None) -> int:
    """None -> all levels. An empty iterable is an error (it would match nothing)."""
    if levels is None:
        return ALL_LEVELS_MASK
    mask = 0
    for lv in levels:
        mask |= 1 << int(Level.parse(lv))
    if mask == 0:
        raise InvalidArgumentError("levels must not be empty")
    return mask


def us_to_datetime(us: int) -> _dt.datetime:
    return EPOCH + _dt.timedelta(microseconds=us)


def datetime_to_us(dt: _dt.datetime) -> int:
    """Naive datetimes are interpreted as UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_dt.timezone.utc)
    delta = dt - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


@dataclass(frozen=True, slots=True)
class Record:
    line_number: int
    timestamp_us: int
    level: Level
    message: str

    @property
    def timestamp(self) -> _dt.datetime:
        return us_to_datetime(self.timestamp_us)


@dataclass(frozen=True, slots=True)
class PatternCount:
    level: Level
    count: int
    pattern: str


@dataclass(frozen=True, slots=True)
class Stats:
    bytes_scanned: int
    total_lines: int
    parsed_records: int
    malformed_lines: int
    blank_lines: int
    matched_records: int
    level_counts: Mapping[str, int]
    malformed_by_reason: Mapping[str, int]
    min_timestamp_us: int | None
    max_timestamp_us: int | None
    summary_distinct: int = 0
    summary_untracked: int = 0
    result_budget_exhausted: bool = False
    elapsed_ns: int = 0

    def comparable(self) -> "Stats":
        """Copy with the timing field zeroed (for equality checks between implementations)."""
        from dataclasses import replace

        return replace(self, elapsed_ns=0)


@dataclass(frozen=True, slots=True)
class ScanResult:
    stats: Stats
    records: Sequence[Record] = field(default_factory=tuple)
    summary: Sequence[PatternCount] = field(default_factory=tuple)
    wall_ns: int = 0  # total time inside the Python call, including conversion of results

    def comparable(self) -> "ScanResult":
        from dataclasses import replace

        return replace(self, stats=self.stats.comparable(), wall_ns=0)


# --- parameter validation shared by both implementations -----------------------------------------


def _check_int(name: str, value: object, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidArgumentError(f"{name} must be an integer, got {type(value).__name__}")
    if not lo <= value <= hi:
        raise InvalidArgumentError(f"{name} must be in [{lo}, {hi}], got {value}")
    return value


@dataclass(frozen=True, slots=True)
class ScanParams:
    """Validated, normalised scan parameters (what is actually handed to either implementation)."""

    level_mask: int
    keyword: bytes
    case_insensitive: bool
    time_from_us: int | None
    time_to_us: int | None
    offset: int
    limit: int
    summary_top: int
    max_line_len: int
    read_chunk_size: int
    max_result_bytes: int
    summary_max_keys: int


def build_params(
    *,
    levels: Iterable["Level | str | int"] | None = None,
    keyword: str | bytes | None = None,
    case_insensitive: bool = False,
    time_from_us: int | None = None,
    time_to_us: int | None = None,
    offset: int = 0,
    limit: int = 0,
    summary_top: int = 0,
    max_line_len: int | None = None,
    read_chunk_size: int | None = None,
    max_result_bytes: int | None = None,
    summary_max_keys: int | None = None,
) -> ScanParams:
    """Validate everything up front. ctypes silently wraps out-of-range integers, so this is not optional."""
    if keyword is None:
        kw = b""
    elif isinstance(keyword, str):
        kw = keyword.encode("utf-8")
    elif isinstance(keyword, (bytes, bytearray)):
        kw = bytes(keyword)
    else:
        raise InvalidArgumentError(f"keyword must be str or bytes, got {type(keyword).__name__}")
    if len(kw) > MAX_KEYWORD_LEN:
        raise InvalidArgumentError(f"keyword longer than {MAX_KEYWORD_LEN} bytes")
    if not isinstance(case_insensitive, bool):
        raise InvalidArgumentError("case_insensitive must be a bool")

    if (time_from_us is None) != (time_to_us is None):
        # A half-open range is expressed by the caller with explicit sentinels; keep the native contract simple.
        raise InvalidArgumentError("time_from_us and time_to_us must be given together")
    if time_from_us is not None:
        _check_int("time_from_us", time_from_us, _I64_MIN, _I64_MAX)
        _check_int("time_to_us", time_to_us, _I64_MIN, _I64_MAX)
        if time_from_us > time_to_us:  # type: ignore[operator]
            raise InvalidArgumentError("time_from_us is greater than time_to_us")

    return ScanParams(
        level_mask=levels_to_mask(levels),
        keyword=kw,
        case_insensitive=case_insensitive,
        time_from_us=time_from_us,
        time_to_us=time_to_us,
        offset=_check_int("offset", offset, 0, _U64_MAX),
        limit=_check_int("limit", limit, 0, MAX_RESULTS),
        summary_top=_check_int("summary_top", summary_top, 0, MAX_SUMMARY_TOP_K),
        max_line_len=_check_int("max_line_len", DEFAULT_MAX_LINE_LEN if max_line_len is None else max_line_len, 1, MAX_LINE_LEN_LIMIT),
        read_chunk_size=_check_int(
            "read_chunk_size", DEFAULT_CHUNK_SIZE if read_chunk_size is None else read_chunk_size, MIN_CHUNK_SIZE, MAX_CHUNK_SIZE
        ),
        max_result_bytes=_check_int(
            "max_result_bytes", DEFAULT_MAX_RESULT_BYTES if max_result_bytes is None else max_result_bytes, 1, MAX_RESULT_BYTES_LIMIT
        ),
        summary_max_keys=_check_int(
            "summary_max_keys", DEFAULT_SUMMARY_MAX_KEYS if summary_max_keys is None else summary_max_keys, 1, MAX_SUMMARY_MAX_KEYS
        ),
    )
