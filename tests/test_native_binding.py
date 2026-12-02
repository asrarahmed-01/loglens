"""The ctypes layer itself: layouts, prototypes, ABI checks, loader failure modes."""

from __future__ import annotations

import ctypes
import re
from pathlib import Path

import pytest

from loglens import _native, models
from loglens.errors import NativeLibraryError

ROOT = Path(__file__).resolve().parents[1]


def test_struct_layouts_match_the_c_static_asserts():
    """The numbers below are the ones asserted with _Static_assert/offsetof in native/tests/test_scan.c."""
    n = _native
    assert ctypes.sizeof(n.LLOptions) == 32
    assert [getattr(n.LLOptions, f).offset for f, _ in n.LLOptions._fields_] == [0, 8, 16, 24, 28]
    assert ctypes.sizeof(n.LLQuery) == 56
    assert [getattr(n.LLQuery, f).offset for f, _ in n.LLQuery._fields_] == [0, 4, 8, 16, 24, 32, 40, 48]
    assert ctypes.sizeof(n.LLStats) == 152
    offs = {f: getattr(n.LLStats, f).offset for f, _ in n.LLStats._fields_}
    assert offs["level_counts"] == 48 and offs["malformed_by_reason"] == 80
    assert offs["min_timestamp_us"] == 104 and offs["max_timestamp_us"] == 112
    assert offs["summary_distinct"] == 120 and offs["summary_untracked"] == 128
    assert offs["result_budget_exhausted"] == 136 and offs["elapsed_ns"] == 144
    assert ctypes.sizeof(n.LLRecord) == 40
    assert [getattr(n.LLRecord, f).offset for f, _ in n.LLRecord._fields_] == [0, 8, 16, 24, 32, 36]
    assert ctypes.sizeof(n.LLSummaryEntry) == 32
    assert [getattr(n.LLSummaryEntry, f).offset for f, _ in n.LLSummaryEntry._fields_] == [0, 8, 16, 24, 28]


def test_python_limits_mirror_the_header():
    """models.py duplicates the C limits; this test fails if the header changes without it."""
    header = (ROOT / "native/include/loglens.h").read_text()
    defs = {m.group(1): m.group(2) for m in re.finditer(r"#define\s+(LL_\w+)\s+\(?([^\n/]*?)\)?\s*(?:/\*.*)?$", header, re.M)}

    def val(name: str) -> int:
        expr = defs[name].strip().replace("u", "").replace("U", "")
        return int(eval(expr, {"__builtins__": {}}, {}))  # noqa: S307 - constants from our own header

    assert val("LL_DEFAULT_MAX_LINE_LEN") == models.DEFAULT_MAX_LINE_LEN
    assert val("LL_MAX_LINE_LEN_LIMIT") == models.MAX_LINE_LEN_LIMIT
    assert val("LL_DEFAULT_CHUNK_SIZE") == models.DEFAULT_CHUNK_SIZE
    assert val("LL_MIN_CHUNK_SIZE") == models.MIN_CHUNK_SIZE
    assert val("LL_MAX_CHUNK_SIZE") == models.MAX_CHUNK_SIZE
    assert val("LL_MAX_KEYWORD_LEN") == models.MAX_KEYWORD_LEN
    assert val("LL_MAX_RESULTS") == models.MAX_RESULTS
    assert val("LL_DEFAULT_MAX_RESULT_BYTES") == models.DEFAULT_MAX_RESULT_BYTES
    assert val("LL_MAX_RESULT_BYTES_LIMIT") == models.MAX_RESULT_BYTES_LIMIT
    assert val("LL_MAX_SUMMARY_TOP_K") == models.MAX_SUMMARY_TOP_K
    assert val("LL_DEFAULT_SUMMARY_MAX_KEYS") == models.DEFAULT_SUMMARY_MAX_KEYS
    assert val("LL_MAX_SUMMARY_MAX_KEYS") == models.MAX_SUMMARY_MAX_KEYS
    assert val("LL_PATTERN_MAX_LEN") == models.PATTERN_MAX_LEN
    assert val("LL_QF_CASE_INSENSITIVE") == models.QF_CASE_INSENSITIVE
    assert val("LL_QF_TIME_RANGE") == models.QF_TIME_RANGE
    assert val("LL_ABI_VERSION") == _native.EXPECTED_ABI_VERSION


def test_every_function_has_explicit_prototypes():
    lib = _native.load_library()
    names = [
        "ll_scan_file", "ll_scan_buffer", "ll_result_free", "ll_result_get_stats", "ll_result_record_count",
        "ll_result_get_records", "ll_result_summary_count", "ll_result_get_summary", "ll_status_string",
        "ll_last_error", "ll_abi_version", "ll_version_string",
        "ll_sizeof_options", "ll_sizeof_query", "ll_sizeof_stats", "ll_sizeof_record", "ll_sizeof_summary_entry",
    ]
    for name in names:
        fn = getattr(lib.cdll, name)
        assert fn.argtypes is not None, f"{name} has no argtypes"
    # pointer-returning / size-returning functions must not be left at the default 32-bit int
    assert lib.cdll.ll_result_record_count.restype is ctypes.c_size_t
    assert lib.cdll.ll_last_error.restype is ctypes.c_char_p
    assert lib.cdll.ll_scan_file.restype is ctypes.c_int32


def test_loads_default_library_and_reports_version():
    lib = _native.load_library()
    assert lib.version == "1.0.0"
    assert lib.status_name(0) == "LL_OK"
    assert lib.status_name(-2) == "LL_ERR_NOMEM"


def test_missing_library_gives_actionable_error(tmp_path):
    with pytest.raises(NativeLibraryError) as ei:
        _native.load_library(tmp_path / "nope.so")
    assert "make lib" in str(ei.value) or "not found" in str(ei.value)


def test_non_library_file_is_rejected(tmp_path):
    bad = tmp_path / "libfake.so"
    bad.write_bytes(b"this is not an ELF file")
    with pytest.raises(NativeLibraryError):
        _native.load_library(bad)


def test_library_without_our_symbols_is_rejected():
    import glob

    candidates = glob.glob("/lib/*/libm.so.6") + glob.glob("/usr/lib/*/libm.so.6") + glob.glob("/usr/lib64/libm.so.6")
    if not candidates:
        pytest.skip("no libm.so.6 found to use as a loadable-but-wrong library")
    # libm loads fine but has none of our functions
    with pytest.raises(NativeLibraryError):
        _native.load_library(Path(candidates[0]))


def test_abi_version_mismatch_is_detected(monkeypatch):
    monkeypatch.setattr(_native, "EXPECTED_ABI_VERSION", 999)
    with pytest.raises(NativeLibraryError, match="ABI version"):
        _native.load_library(_native.load_library().path)


def test_struct_size_drift_is_detected(monkeypatch):
    class TooSmall(ctypes.Structure):
        _fields_ = [("only", ctypes.c_uint64)]

    monkeypatch.setitem(_native._STRUCT_SIZES, "stats", TooSmall)
    with pytest.raises(NativeLibraryError, match="ll_stats"):
        _native.load_library(_native.load_library().path)


def test_env_override_is_not_silently_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("LOGLENS_LIB", str(tmp_path / "missing.so"))
    with pytest.raises(NativeLibraryError):
        _native._load(None)
