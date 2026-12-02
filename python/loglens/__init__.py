"""LogLens: a native C11 log engine with a ctypes wrapper and a FastAPI service."""

from .engine import Engine, native_version, scan_bytes, scan_file
from .errors import (
    InternalError,
    InvalidArgumentError,
    LimitError,
    LogFileNotFoundError,
    LogIOError,
    LogLensError,
    LogPermissionError,
    NativeLibraryError,
    OutOfMemoryError,
)
from .models import Level, PatternCount, Record, ScanResult, Stats

__all__ = [
    "Engine",
    "Level",
    "PatternCount",
    "Record",
    "ScanResult",
    "Stats",
    "scan_bytes",
    "scan_file",
    "native_version",
    "LogLensError",
    "InvalidArgumentError",
    "OutOfMemoryError",
    "LogIOError",
    "LogFileNotFoundError",
    "LogPermissionError",
    "LimitError",
    "InternalError",
    "NativeLibraryError",
]
__version__ = "1.0.0"
