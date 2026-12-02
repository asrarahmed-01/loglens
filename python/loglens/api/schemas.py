"""Pydantic request/response models for the HTTP API."""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from ..models import Level, ScanResult, Stats, us_to_datetime


class LevelParam(str, Enum):
    """Severity names; matching is case-insensitive (``error`` == ``ERROR``)."""

    DEBUG = "DEBUG"
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"

    @classmethod
    def _missing_(cls, value: object):  # type: ignore[override]
        if isinstance(value, str):
            try:
                return cls[value.strip().upper()]
            except KeyError:
                return None
        return None

    def to_level(self) -> Level:
        return Level[self.value]


# ---- errors ---------------------------------------------------------------------------------------


class ErrorBody(BaseModel):
    code: str
    message: str
    details: Any | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody


# ---- logs and statistics ----------------------------------------------------------------------------


class LogInfo(BaseModel):
    log_id: str
    filename: str
    size_bytes: int
    sha256: str
    uploaded_at: str


class StatsModel(BaseModel):
    bytes_scanned: int
    total_lines: int
    parsed_records: int
    malformed_lines: int
    blank_lines: int
    matched_records: int
    level_counts: dict[str, int]
    malformed_by_reason: dict[str, int]
    first_timestamp: str | None = Field(None, description="Earliest record timestamp (UTC, ISO 8601)")
    last_timestamp: str | None = Field(None, description="Latest record timestamp (UTC, ISO 8601)")
    min_timestamp_us: int | None = None
    max_timestamp_us: int | None = None
    malformed_ratio: float = Field(0.0, description="malformed_lines / (parsed_records + malformed_lines)")

    @classmethod
    def from_stats(cls, s: Stats) -> "StatsModel":
        denom = s.parsed_records + s.malformed_lines
        return cls(
            bytes_scanned=s.bytes_scanned,
            total_lines=s.total_lines,
            parsed_records=s.parsed_records,
            malformed_lines=s.malformed_lines,
            blank_lines=s.blank_lines,
            matched_records=s.matched_records,
            level_counts=dict(s.level_counts),
            malformed_by_reason=dict(s.malformed_by_reason),
            first_timestamp=us_to_datetime(s.min_timestamp_us).isoformat() if s.min_timestamp_us is not None else None,
            last_timestamp=us_to_datetime(s.max_timestamp_us).isoformat() if s.max_timestamp_us is not None else None,
            min_timestamp_us=s.min_timestamp_us,
            max_timestamp_us=s.max_timestamp_us,
            malformed_ratio=(s.malformed_lines / denom) if denom else 0.0,
        )


class ProcessingInfo(BaseModel):
    """What the scan cost. ``native_elapsed_ms`` is measured inside the C library."""

    bytes_scanned: int
    lines_scanned: int
    native_elapsed_ms: float
    wall_elapsed_ms: float = Field(description="Total time in the Python call, including result conversion")
    lines_per_second: float | None
    megabytes_per_second: float | None

    @classmethod
    def from_result(cls, r: ScanResult) -> "ProcessingInfo":
        s = r.stats
        secs = s.elapsed_ns / 1e9
        return cls(
            bytes_scanned=s.bytes_scanned,
            lines_scanned=s.total_lines,
            native_elapsed_ms=round(s.elapsed_ns / 1e6, 3),
            wall_elapsed_ms=round(r.wall_ns / 1e6, 3),
            lines_per_second=round(s.total_lines / secs, 1) if secs > 0 else None,
            megabytes_per_second=round(s.bytes_scanned / 1e6 / secs, 2) if secs > 0 else None,
        )


class AnalysisResponse(BaseModel):
    log_id: str
    stats: StatsModel
    processing: ProcessingInfo


class UploadResponse(AnalysisResponse):
    log: LogInfo


class RecordModel(BaseModel):
    line_number: int
    timestamp: str
    timestamp_us: int
    level: str
    message: str


class RecordsResponse(AnalysisResponse):
    matched: int = Field(description="Total records matching the query (not just this page)")
    offset: int
    limit: int
    returned: int
    has_more: bool
    truncated_by_budget: bool = Field(False, description="True if the server's result-size budget cut the page short")
    records: list[RecordModel]


class PatternModel(BaseModel):
    level: str
    count: int
    pattern: str = Field(description="Message with each digit run replaced by '#'")


class SummaryResponse(AnalysisResponse):
    levels_considered: list[str]
    distinct_patterns: int
    summary_complete: bool = Field(description="False if the distinct-pattern cap was hit and some patterns were not tracked")
    untracked_records: int
    top_patterns: list[PatternModel]


# ---- benchmark ----------------------------------------------------------------------------------------


class BenchmarkRequest(BaseModel):
    log_id: str | None = Field(None, description="Benchmark an uploaded log, or ...")
    synthetic_lines: int | None = Field(None, ge=1_000, description="... generate a deterministic synthetic dataset of this many lines")
    repeats: int = Field(3, ge=1)
    operations: list[Literal["analyze", "filter", "search", "summary"]] = Field(default_factory=lambda: ["analyze", "filter", "search", "summary"])
    implementations: list[Literal["pure_python", "native_c", "python_ctypes"]] = Field(
        default_factory=lambda: ["pure_python", "native_c", "python_ctypes"]
    )
    keyword: str = Field("timeout", min_length=1, max_length=256, description="Keyword for the search operation (case-sensitive)")

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "BenchmarkRequest":
        if (self.log_id is None) == (self.synthetic_lines is None):
            raise ValueError("provide exactly one of log_id or synthetic_lines")
        if not self.operations or not self.implementations:
            raise ValueError("operations and implementations must not be empty")
        return self


class BenchmarkResponse(BaseModel):
    dataset: dict[str, Any]
    methodology: list[str]
    environment: dict[str, Any]
    equivalence_verified: bool
    results: list[dict[str, Any]]
