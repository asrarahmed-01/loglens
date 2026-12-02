"""Service configuration (environment variables, with safe defaults)."""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None
    if not lo <= value <= hi:
        raise ValueError(f"{name} must be in [{lo}, {hi}], got {value}")
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    max_upload_bytes: int = 512 * 1024 * 1024
    max_page_size: int = 10_000
    benchmark_max_lines: int = 1_000_000
    benchmark_max_repeats: int = 10
    benchmark_timeout_s: int = 600

    @classmethod
    def from_env(cls) -> "Settings":
        data_dir = Path(os.environ.get("LOGLENS_DATA_DIR") or Path(tempfile.gettempdir()) / "loglens-data")
        return cls(
            data_dir=data_dir,
            max_upload_bytes=_int_env("LOGLENS_MAX_UPLOAD_MB", 512, 1, 16 * 1024) * 1024 * 1024,
            max_page_size=_int_env("LOGLENS_MAX_PAGE_SIZE", 10_000, 1, 1_000_000),
            benchmark_max_lines=_int_env("LOGLENS_BENCH_MAX_LINES", 1_000_000, 1000, 20_000_000),
            benchmark_max_repeats=_int_env("LOGLENS_BENCH_MAX_REPEATS", 10, 1, 50),
            benchmark_timeout_s=_int_env("LOGLENS_BENCH_TIMEOUT_S", 600, 10, 7200),
        )
