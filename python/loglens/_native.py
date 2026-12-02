"""Low-level ctypes bindings for libloglens. Nothing here is public API: use ``loglens.engine``.

Design rules:
  * every foreign function has explicit ``argtypes`` and ``restype`` (no implicit int/pointer truncation);
  * the opaque ``ll_result`` is a distinct pointer type, never a ``c_void_p``;
  * struct layouts are verified against the C compiler's ``sizeof`` at load time;
  * the library is opened with ``CDLL`` so the GIL is released during scans.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import POINTER, Structure, c_char, c_char_p, c_int32, c_int64, c_size_t, c_uint32, c_uint64
from pathlib import Path

from .errors import NativeLibraryError

EXPECTED_ABI_VERSION = 1


class LLOptions(Structure):
    _fields_ = [
        ("max_line_len", c_uint64),
        ("read_chunk_size", c_uint64),
        ("max_result_bytes", c_uint64),
        ("summary_top_k", c_uint32),
        ("summary_max_keys", c_uint32),
    ]


class LLQuery(Structure):
    _fields_ = [
        ("level_mask", c_uint32),
        ("flags", c_uint32),
        ("keyword", c_char_p),
        ("keyword_len", c_uint64),
        ("from_ts_us", c_int64),
        ("to_ts_us", c_int64),
        ("offset", c_uint64),
        ("max_results", c_uint64),
    ]


class LLStats(Structure):
    _fields_ = [
        ("bytes_scanned", c_uint64),
        ("total_lines", c_uint64),
        ("parsed_records", c_uint64),
        ("malformed_lines", c_uint64),
        ("blank_lines", c_uint64),
        ("matched_records", c_uint64),
        ("level_counts", c_uint64 * 4),
        ("malformed_by_reason", c_uint64 * 3),
        ("min_timestamp_us", c_int64),
        ("max_timestamp_us", c_int64),
        ("summary_distinct", c_uint64),
        ("summary_untracked", c_uint64),
        ("result_budget_exhausted", c_uint64),
        ("elapsed_ns", c_uint64),
    ]


class LLRecord(Structure):
    _fields_ = [
        ("timestamp_us", c_int64),
        ("line_number", c_uint64),
        ("message", POINTER(c_char)),  # not c_char_p: messages may contain NUL bytes
        ("message_len", c_uint64),
        ("level", c_uint32),
        ("reserved", c_uint32),
    ]


class LLSummaryEntry(Structure):
    _fields_ = [
        ("pattern", POINTER(c_char)),
        ("pattern_len", c_uint64),
        ("count", c_uint64),
        ("level", c_uint32),
        ("reserved", c_uint32),
    ]


class LLResult(Structure):
    """Opaque: only ever handled through ``POINTER(LLResult)``."""


LLResultPtr = POINTER(LLResult)

_STRUCT_SIZES = {
    "options": LLOptions,
    "query": LLQuery,
    "stats": LLStats,
    "record": LLRecord,
    "summary_entry": LLSummaryEntry,
}


def _candidate_paths(explicit: str | os.PathLike[str] | None) -> list[Path]:
    suffix = ".dylib" if sys.platform == "darwin" else ".so"
    name = "libloglens" + suffix
    out: list[Path] = []
    if explicit is not None:
        out.append(Path(explicit))
        return out
    env = os.environ.get("LOGLENS_LIB")
    if env:
        out.append(Path(env))
        return out  # an explicit environment override is never silently ignored
    here = Path(__file__).resolve().parent
    out.append(here.parents[1] / "build" / name)  # repo checkout: <repo>/build/libloglens.so
    out.append(here / name)  # bundled next to the package
    return out


class NativeLib:
    """A loaded libloglens with all prototypes declared."""

    def __init__(self, cdll: ctypes.CDLL, path: Path) -> None:
        self.cdll = cdll
        self.path = path
        self._declare()
        self._verify_abi()

    # -- prototypes ----------------------------------------------------------------------------
    def _declare(self) -> None:
        d = self.cdll

        def proto(name: str, restype: object, argtypes: list[object]) -> None:
            fn = getattr(d, name)
            fn.restype = restype
            fn.argtypes = argtypes

        proto("ll_scan_file", c_int32, [c_char_p, POINTER(LLOptions), POINTER(LLQuery), POINTER(LLResultPtr)])
        proto("ll_scan_buffer", c_int32, [c_char_p, c_size_t, POINTER(LLOptions), POINTER(LLQuery), POINTER(LLResultPtr)])
        proto("ll_result_free", None, [LLResultPtr])
        proto("ll_result_get_stats", c_int32, [LLResultPtr, POINTER(LLStats)])
        proto("ll_result_record_count", c_size_t, [LLResultPtr])
        proto("ll_result_get_records", c_int32, [LLResultPtr, c_uint64, c_uint64, POINTER(LLRecord), POINTER(c_uint64)])
        proto("ll_result_summary_count", c_size_t, [LLResultPtr])
        proto("ll_result_get_summary", c_int32, [LLResultPtr, c_uint64, c_uint64, POINTER(LLSummaryEntry), POINTER(c_uint64)])
        proto("ll_status_string", c_char_p, [c_int32])
        proto("ll_last_error", c_char_p, [])
        proto("ll_abi_version", c_uint32, [])
        proto("ll_version_string", c_char_p, [])
        for name in _STRUCT_SIZES:
            proto(f"ll_sizeof_{name}", c_size_t, [])

    def _verify_abi(self) -> None:
        abi = self.cdll.ll_abi_version()
        if abi != EXPECTED_ABI_VERSION:
            raise NativeLibraryError(f"{self.path}: ABI version {abi}, wrapper expects {EXPECTED_ABI_VERSION}")
        for name, struct in _STRUCT_SIZES.items():
            native = getattr(self.cdll, f"ll_sizeof_{name}")()
            if native != ctypes.sizeof(struct):
                raise NativeLibraryError(
                    f"{self.path}: struct ll_{name} is {native} bytes in C but {ctypes.sizeof(struct)} in the ctypes mirror"
                )

    # -- thin helpers --------------------------------------------------------------------------
    @property
    def version(self) -> str:
        return self.cdll.ll_version_string().decode("ascii")

    def status_name(self, status: int) -> str:
        return self.cdll.ll_status_string(status).decode("ascii")

    def last_error(self) -> str:
        """Detail for the most recent failure on THIS thread (call immediately after the failing call)."""
        raw = self.cdll.ll_last_error()
        return raw.decode("utf-8", "replace") if raw else ""

    def __getattr__(self, name: str):  # expose ll_* functions: lib.ll_scan_file(...)
        if name.startswith("ll_"):
            return getattr(self.cdll, name)
        raise AttributeError(name)


_lock = threading.Lock()
_default: NativeLib | None = None


def load_library(path: str | os.PathLike[str] | None = None) -> NativeLib:
    """Load (and ABI-check) a library. With no argument the process-wide default is loaded once and cached."""
    global _default
    if path is None:
        with _lock:
            if _default is None:
                _default = _load(None)
            return _default
    return _load(path)


def _load(path: str | os.PathLike[str] | None) -> NativeLib:
    tried: list[str] = []
    last_exc: Exception | None = None
    for cand in _candidate_paths(path):
        tried.append(str(cand))
        if not cand.exists():
            continue
        try:
            return NativeLib(ctypes.CDLL(str(cand)), cand)
        except NativeLibraryError:
            raise
        except (OSError, AttributeError) as exc:  # unloadable file, or a symbol missing
            last_exc = exc
    hint = "build it with `make lib` (or set LOGLENS_LIB to the shared library path)"
    detail = f" (last error: {last_exc})" if last_exc else ""
    raise NativeLibraryError(f"libloglens not found or not loadable; tried {tried}; {hint}{detail}")
