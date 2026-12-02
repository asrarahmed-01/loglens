"""High-level wrapper over the native engine.

Native memory safety rules implemented here:
  * a native ``ll_result`` is owned by a ``_NativeResult`` guard that frees it exactly once
    (explicitly in ``finally``; ``__del__`` is only a safety net);
  * every record/pattern is copied out into ordinary Python objects *before* the guard is closed, so no
    borrowed native pointer ever escapes this module;
  * all numeric arguments are range-checked in ``models.build_params`` because ctypes silently wraps
    out-of-range integers.
"""

from __future__ import annotations

import ctypes
import os
import time
from ctypes import byref, c_char_p, c_uint64, string_at
from typing import Iterable

from ._native import (
    LLOptions,
    LLQuery,
    LLRecord,
    LLResultPtr,
    LLStats,
    LLSummaryEntry,
    NativeLib,
    load_library,
)
from .errors import STATUS_TO_ERROR, InternalError, InvalidArgumentError, LogLensError
from .models import (
    MALFORMED_REASONS,
    QF_CASE_INSENSITIVE,
    QF_TIME_RANGE,
    Level,
    PatternCount,
    Record,
    ScanParams,
    ScanResult,
    Stats,
    build_params,
)

__all__ = ["scan_file", "scan_bytes", "native_version", "Engine"]

_LEVEL_NAMES = tuple(lv.name for lv in Level)


class _NativeResult:
    """Owns one ``ll_result*``. Closing is idempotent, so a double free is impossible from Python."""

    __slots__ = ("_lib", "_ptr")

    def __init__(self, lib: NativeLib, ptr: object) -> None:
        self._lib = lib
        self._ptr = ptr

    @property
    def ptr(self):
        if self._ptr is None:
            raise InternalError("native result used after it was freed")
        return self._ptr

    def close(self) -> None:
        ptr, self._ptr = self._ptr, None
        if ptr:
            self._lib.cdll.ll_result_free(ptr)

    def __enter__(self) -> "_NativeResult":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:  # safety net only; normal paths close() in a finally block
        try:
            self.close()
        except Exception:  # never raise from a finaliser
            pass


class Engine:
    """A loaded native library plus the scan entry points. Cheap to create; thread-safe to share."""

    def __init__(self, lib: NativeLib | str | os.PathLike[str] | None = None) -> None:
        self.lib = lib if isinstance(lib, NativeLib) else load_library(lib)

    @property
    def version(self) -> str:
        return self.lib.version

    # ---- public scan API -----------------------------------------------------------------------
    def scan_file(self, path: str | os.PathLike[str] | bytes, **kwargs: object) -> ScanResult:
        params = build_params(**kwargs)  # type: ignore[arg-type]
        raw_path = self._encode_path(path)
        return self._scan(params, lambda opts, q, out: self.lib.cdll.ll_scan_file(raw_path, opts, q, out))

    def scan_bytes(self, data: bytes | bytearray | memoryview, **kwargs: object) -> ScanResult:
        params = build_params(**kwargs)  # type: ignore[arg-type]
        if not isinstance(data, bytes):
            if not isinstance(data, (bytearray, memoryview)):
                raise InvalidArgumentError(f"data must be bytes-like, got {type(data).__name__}")
            data = bytes(data)  # one copy; ctypes needs an immutable bytes object for c_char_p
        buf = data
        return self._scan(params, lambda opts, q, out: self.lib.cdll.ll_scan_buffer(buf, len(buf), opts, q, out))

    # ---- internals -----------------------------------------------------------------------------
    @staticmethod
    def _encode_path(path: str | os.PathLike[str] | bytes) -> bytes:
        try:
            raw = os.fsencode(path)
        except TypeError:
            raise InvalidArgumentError(f"path must be str, bytes or PathLike, got {type(path).__name__}") from None
        if b"\x00" in raw:
            raise InvalidArgumentError("path contains a NUL byte")  # c_char_p would silently truncate it
        return raw

    def _scan(self, p: ScanParams, call) -> ScanResult:
        opts = LLOptions(
            max_line_len=p.max_line_len,
            read_chunk_size=p.read_chunk_size,
            max_result_bytes=p.max_result_bytes,
            summary_top_k=p.summary_top,
            summary_max_keys=p.summary_max_keys,
        )
        flags = (QF_CASE_INSENSITIVE if p.case_insensitive else 0) | (QF_TIME_RANGE if p.time_from_us is not None else 0)
        keyword: bytes | None = p.keyword if p.keyword else None
        query = LLQuery(
            level_mask=p.level_mask,
            flags=flags,
            keyword=keyword,  # ctypes keeps `keyword` alive through the struct for the duration of the call
            keyword_len=len(p.keyword),
            from_ts_us=p.time_from_us or 0,
            to_ts_us=p.time_to_us or 0,
            offset=p.offset,
            max_results=p.limit,
        )
        out = LLResultPtr()
        t0 = time.perf_counter_ns()
        status = call(byref(opts), byref(query), byref(out))
        if status != 0:
            # The thread-local detail must be read on this thread, immediately after the failing call.
            self._raise(status)
        guard = _NativeResult(self.lib, out)
        try:
            stats = self._read_stats(guard)
            records = self._read_records(guard)
            summary = self._read_summary(guard)
        finally:
            guard.close()
        return ScanResult(stats=stats, records=records, summary=summary, wall_ns=time.perf_counter_ns() - t0)

    def _raise(self, status: int) -> None:
        detail = self.lib.last_error()
        cls = STATUS_TO_ERROR.get(status, LogLensError)
        raise cls(detail or self.lib.status_name(status), status=status, detail=detail)

    def _check(self, status: int) -> None:
        if status != 0:
            self._raise(status)

    def _read_stats(self, guard: _NativeResult) -> Stats:
        st = LLStats()
        self._check(self.lib.cdll.ll_result_get_stats(guard.ptr, byref(st)))
        parsed = st.parsed_records
        return Stats(
            bytes_scanned=st.bytes_scanned,
            total_lines=st.total_lines,
            parsed_records=parsed,
            malformed_lines=st.malformed_lines,
            blank_lines=st.blank_lines,
            matched_records=st.matched_records,
            level_counts={name: st.level_counts[i] for i, name in enumerate(_LEVEL_NAMES)},
            malformed_by_reason={name: st.malformed_by_reason[i] for i, name in enumerate(MALFORMED_REASONS)},
            min_timestamp_us=st.min_timestamp_us if parsed else None,
            max_timestamp_us=st.max_timestamp_us if parsed else None,
            summary_distinct=st.summary_distinct,
            summary_untracked=st.summary_untracked,
            result_budget_exhausted=bool(st.result_budget_exhausted),
            elapsed_ns=st.elapsed_ns,
        )

    def _read_records(self, guard: _NativeResult) -> tuple[Record, ...]:
        n = self.lib.cdll.ll_result_record_count(guard.ptr)
        if n == 0:
            return ()
        arr = (LLRecord * n)()
        written = c_uint64(0)
        self._check(self.lib.cdll.ll_result_get_records(guard.ptr, 0, n, arr, byref(written)))
        if written.value != n:
            raise InternalError(f"expected {n} records, native returned {written.value}")
        levels = list(Level)
        return tuple(
            Record(
                line_number=r.line_number,
                timestamp_us=r.timestamp_us,
                level=levels[r.level],
                message=string_at(r.message, r.message_len).decode("utf-8", "replace"),
            )
            for r in arr
        )

    def _read_summary(self, guard: _NativeResult) -> tuple[PatternCount, ...]:
        n = self.lib.cdll.ll_result_summary_count(guard.ptr)
        if n == 0:
            return ()
        arr = (LLSummaryEntry * n)()
        written = c_uint64(0)
        self._check(self.lib.cdll.ll_result_get_summary(guard.ptr, 0, n, arr, byref(written)))
        if written.value != n:
            raise InternalError(f"expected {n} summary entries, native returned {written.value}")
        levels = list(Level)
        return tuple(
            PatternCount(
                level=levels[e.level],
                count=e.count,
                pattern=string_at(e.pattern, e.pattern_len).decode("utf-8", "replace"),
            )
            for e in arr
        )


# ---- module-level convenience functions bound to the default library ---------------------------


def _engine() -> Engine:
    return Engine()


def scan_file(path: str | os.PathLike[str] | bytes, **kwargs: object) -> ScanResult:
    """Scan a log file. Keyword arguments: see ``models.build_params``."""
    return _engine().scan_file(path, **kwargs)


def scan_bytes(data: bytes | bytearray | memoryview, **kwargs: object) -> ScanResult:
    """Scan an in-memory buffer. Keyword arguments: see ``models.build_params``."""
    return _engine().scan_bytes(data, **kwargs)


def native_version() -> str:
    return _engine().version
