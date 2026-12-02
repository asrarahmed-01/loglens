"""Exception hierarchy. Every native ``ll_status`` maps to exactly one subclass of ``LogLensError``.

Where a standard-library exception is a natural fit it is also a base class, so callers can write
``except FileNotFoundError`` or ``except ValueError`` without knowing about LogLens.
"""

from __future__ import annotations


class LogLensError(Exception):
    """Base class for all LogLens errors.

    ``status`` is the native ``ll_status`` code (0 for errors raised by pure-Python validation).
    ``detail`` is the native ``ll_last_error()`` text when there is one.
    """

    status: int = 0

    def __init__(self, message: str, *, status: int | None = None, detail: str | None = None) -> None:
        super().__init__(message)
        if status is not None:
            self.status = status
        self.detail = detail

    @property
    def code(self) -> str:
        """Stable machine-readable code (used by the HTTP error envelope)."""
        return _CODES.get(type(self), "loglens_error")


class InvalidArgumentError(LogLensError, ValueError):
    """An argument was rejected (bad type, out of range, NULL, unknown flag...)."""

    status = -1


class OutOfMemoryError(LogLensError, MemoryError):
    """The native library could not allocate memory."""

    status = -2


class LogIOError(LogLensError, OSError):
    """A read error or unsupported file type."""

    status = -3


class LogFileNotFoundError(LogLensError, FileNotFoundError):
    """The log file does not exist."""

    status = -4


class LogPermissionError(LogLensError, PermissionError):
    """The log file cannot be opened for reading."""

    status = -5


class LimitError(LogLensError):
    """A documented hard limit was exceeded."""

    status = -6


class InternalError(LogLensError):
    """Bug in the native library."""

    status = -7


class NativeLibraryError(LogLensError):
    """The shared library is missing, cannot be loaded, or does not match this wrapper's ABI."""


STATUS_TO_ERROR: dict[int, type[LogLensError]] = {
    -1: InvalidArgumentError,
    -2: OutOfMemoryError,
    -3: LogIOError,
    -4: LogFileNotFoundError,
    -5: LogPermissionError,
    -6: LimitError,
    -7: InternalError,
}

_CODES: dict[type[LogLensError], str] = {
    InvalidArgumentError: "invalid_argument",
    OutOfMemoryError: "out_of_memory",
    LogIOError: "io_error",
    LogFileNotFoundError: "not_found",
    LogPermissionError: "permission_denied",
    LimitError: "limit_exceeded",
    InternalError: "internal_error",
    NativeLibraryError: "native_library_error",
}
