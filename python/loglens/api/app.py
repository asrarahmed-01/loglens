"""FastAPI application. All endpoints are plain ``def`` functions so Starlette runs them in its thread pool;
the ctypes calls release the GIL, so scans on different requests genuinely run in parallel."""

import logging
import threading
from datetime import datetime
from typing import Annotated, Any

from fastapi import FastAPI, File, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..engine import Engine
from ..bench.harness import BenchmarkError, EquivalenceError
from ..errors import LogLensError
from ..models import Level, ScanResult, datetime_to_us, us_to_datetime
from .schemas import (
    AnalysisResponse,
    BenchmarkRequest,
    BenchmarkResponse,
    ErrorResponse,
    LevelParam,
    LogInfo,
    PatternModel,
    ProcessingInfo,
    RecordModel,
    RecordsResponse,
    StatsModel,
    SummaryResponse,
    UploadResponse,
)
from .settings import Settings
from .storage import EmptyUpload, InvalidLogId, LogMeta, LogNotFound, LogStore, StorageError, UploadTooLarge

logger = logging.getLogger("loglens.api")

_I64_MIN = -(1 << 63)
_I64_MAX = (1 << 63) - 1

_HTTP_STATUS_BY_CODE = {
    "invalid_argument": 400,
    "not_found": 404,
    "permission_denied": 500,
    "io_error": 500,
    "out_of_memory": 503,
    "limit_exceeded": 400,
    "internal_error": 500,
    "native_library_error": 503,
}
# 5xx responses never echo native detail text (it contains server-side paths).
_GENERIC_5XX = {
    "permission_denied": "the server could not read the stored log",
    "io_error": "the server hit an I/O error while reading the stored log",
    "out_of_memory": "the server ran out of memory processing this request",
    "internal_error": "internal error in the log engine",
    "native_library_error": "the native log engine is unavailable",
}

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Invalid argument"},
    404: {"model": ErrorResponse, "description": "Unknown log id"},
    422: {"model": ErrorResponse, "description": "Request validation failed"},
}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: Any = None) -> None:
        super().__init__(message)
        self.status, self.code, self.message, self.details = status, code, message, details


def _envelope(status: int, code: str, message: str, details: Any = None) -> JSONResponse:
    body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        body["details"] = details
    return JSONResponse(status_code=status, content={"error": body})


class AppState:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = LogStore(settings.data_dir)
        self.engine = Engine()
        self.bench_lock = threading.Lock()


def _state(request: Request) -> AppState:
    return request.app.state.loglens


# ---- request helpers ----------------------------------------------------------------------------------


def _levels(level: list[LevelParam] | None, min_level: LevelParam | None, default: list[Level] | None = None) -> list[Level] | None:
    if level and min_level:
        raise ApiError(422, "conflicting_parameters", "use either 'level' or 'min_level', not both")
    if level:
        return sorted({lv.to_level() for lv in level})
    if min_level:
        floor = min_level.to_level()
        return [lv for lv in Level if lv >= floor]
    return default


def _time_range(time_from: datetime | None, time_to: datetime | None) -> dict[str, int]:
    if time_from is None and time_to is None:
        return {}
    lo = datetime_to_us(time_from) if time_from is not None else _I64_MIN
    hi = datetime_to_us(time_to) if time_to is not None else _I64_MAX
    if lo > hi:
        raise ApiError(422, "invalid_time_range", "'from' must not be after 'to'")
    return {"time_from_us": lo, "time_to_us": hi}


def _check_page(st: AppState, limit: int) -> None:
    if limit > st.settings.max_page_size:
        raise ApiError(422, "limit_too_large", f"limit must be at most {st.settings.max_page_size}")


def _path_for(st: AppState, log_id: str):
    try:
        return st.store.path(log_id)
    except InvalidLogId as exc:
        raise ApiError(400, "invalid_log_id", str(exc)) from None
    except LogNotFound as exc:
        raise ApiError(404, "log_not_found", str(exc)) from None


def _record_model(r) -> RecordModel:
    return RecordModel(
        line_number=r.line_number,
        timestamp=us_to_datetime(r.timestamp_us).isoformat(),
        timestamp_us=r.timestamp_us,
        level=r.level.name,
        message=r.message,
    )


def _analysis(log_id: str, r: ScanResult) -> dict[str, Any]:
    return {"log_id": log_id, "stats": StatsModel.from_stats(r.stats), "processing": ProcessingInfo.from_result(r)}


def _log_info(meta: LogMeta) -> LogInfo:
    return LogInfo(**meta.__dict__)


LevelQuery = Annotated[list[LevelParam] | None, Query(description="Severity to include; repeat for several (case-insensitive)")]
MinLevelQuery = Annotated[LevelParam | None, Query(description="Include this severity and above")]
FromQuery = Annotated[datetime | None, Query(alias="from", description="Inclusive start (ISO 8601; naive = UTC)")]
ToQuery = Annotated[datetime | None, Query(alias="to", description="Inclusive end (ISO 8601; naive = UTC)")]
LimitQuery = Annotated[int, Query(ge=1, description="Page size")]
OffsetQuery = Annotated[int, Query(ge=0, description="Number of matching records to skip")]


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    app = FastAPI(
        title="LogLens",
        version=__version__,
        description="Log processing and analysis backed by a native C11 engine (ctypes). "
        "Every query is a streaming full scan of the stored log; memory use does not depend on the file size.",
    )
    app.state.loglens = AppState(settings)

    # ---- error handling -----------------------------------------------------------------------------
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError):
        return _envelope(exc.status, exc.code, exc.message, exc.details)

    @app.exception_handler(LogLensError)
    async def _engine_error(_: Request, exc: LogLensError):
        status = _HTTP_STATUS_BY_CODE.get(exc.code, 500)
        if status >= 500:
            logger.error("native engine error %s: %s", exc.code, exc)
            return _envelope(status, exc.code, _GENERIC_5XX.get(exc.code, "internal error"))
        return _envelope(status, exc.code, str(exc))

    @app.exception_handler(EquivalenceError)
    async def _equivalence_error(_: Request, exc: EquivalenceError):
        logger.error("benchmark equivalence failure: %s", exc)
        return _envelope(500, "benchmark_equivalence_failure", str(exc), exc.details)

    @app.exception_handler(BenchmarkError)
    async def _benchmark_error(_: Request, exc: BenchmarkError):
        logger.error("benchmark failure: %s", exc)
        return _envelope(500, "benchmark_failed", "the benchmark could not be completed; see server logs")

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError):
        details = [{"loc": [str(x) for x in e.get("loc", ())], "message": e.get("msg", ""), "type": e.get("type", "")} for e in exc.errors()]
        return _envelope(422, "validation_error", "request validation failed", details)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(_: Request, exc: StarletteHTTPException):
        return _envelope(exc.status_code, f"http_{exc.status_code}", str(exc.detail))

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception):
        logger.exception("unhandled error")
        return _envelope(500, "internal_error", "unexpected server error")

    @app.middleware("http")
    async def _reject_oversized_uploads(request: Request, call_next):
        # Runs before the multipart body is parsed/spooled. Chunked uploads without Content-Length are
        # still stopped by the streaming size check in LogStore.save (after spooling): see README.
        if request.method == "POST" and request.url.path == "/logs":
            declared = request.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > settings.max_upload_bytes + (1 << 20):
                return _envelope(413, "upload_too_large", f"upload exceeds the limit of {settings.max_upload_bytes} bytes")
        return await call_next(request)

    # ---- endpoints ----------------------------------------------------------------------------------
    @app.get("/health", tags=["service"])
    def health(request: Request):
        st = _state(request)
        return {"status": "ok", "api_version": __version__, "native_library_version": st.engine.version}

    @app.post("/logs", status_code=201, response_model=UploadResponse, responses={**_ERROR_RESPONSES, 413: {"model": ErrorResponse}}, tags=["logs"])
    def upload_log(request: Request, file: Annotated[UploadFile, File(description="The log file (multipart field 'file')")]):
        """Store a log file and return its id together with a full analysis of it."""
        st = _state(request)
        try:
            meta = st.store.save(file.file, file.filename, st.settings.max_upload_bytes)
        except UploadTooLarge as exc:
            raise ApiError(413, "upload_too_large", str(exc)) from None
        except EmptyUpload as exc:
            raise ApiError(400, "empty_upload", str(exc)) from None
        try:
            result = st.engine.scan_file(st.store.path(meta.log_id))
        except BaseException:
            st.store.delete(meta.log_id)  # never keep a log we could not analyse
            raise
        return UploadResponse(log=_log_info(meta), **_analysis(meta.log_id, result))

    @app.get("/logs", response_model=list[LogInfo], tags=["logs"])
    def list_logs(request: Request):
        return [_log_info(m) for m in _state(request).store.list()]

    @app.get("/logs/{log_id}", response_model=LogInfo, responses=_ERROR_RESPONSES, tags=["logs"])
    def get_log(request: Request, log_id: str):
        st = _state(request)
        _path_for(st, log_id)
        return _log_info(st.store.get(log_id))

    @app.delete("/logs/{log_id}", status_code=204, responses=_ERROR_RESPONSES, tags=["logs"])
    def delete_log(request: Request, log_id: str):
        st = _state(request)
        _path_for(st, log_id)
        st.store.delete(log_id)

    @app.get("/logs/{log_id}/analysis", response_model=AnalysisResponse, responses=_ERROR_RESPONSES, tags=["analysis"])
    def analysis(request: Request, log_id: str):
        """Level counts, malformed-line breakdown, time span and processing statistics."""
        st = _state(request)
        return _analysis(log_id, st.engine.scan_file(_path_for(st, log_id)))

    @app.get("/logs/{log_id}/filter", response_model=RecordsResponse, responses=_ERROR_RESPONSES, tags=["analysis"])
    def filter_records(
        request: Request,
        log_id: str,
        level: LevelQuery = None,
        min_level: MinLevelQuery = None,
        time_from: FromQuery = None,
        time_to: ToQuery = None,
        limit: LimitQuery = 100,
        offset: OffsetQuery = 0,
    ):
        """Records of the given severities (and optional time window), paginated."""
        st = _state(request)
        levels = _levels(level, min_level)
        window = _time_range(time_from, time_to)
        if levels is None and not window:
            raise ApiError(422, "missing_filter", "give at least one of: level, min_level, from, to")
        _check_page(st, limit)
        r = st.engine.scan_file(_path_for(st, log_id), levels=levels, limit=limit, offset=offset, **window)
        return _records_response(log_id, r, limit, offset)

    @app.get("/logs/{log_id}/search", response_model=RecordsResponse, responses=_ERROR_RESPONSES, tags=["analysis"])
    def search(
        request: Request,
        log_id: str,
        keyword: Annotated[str, Query(min_length=1, max_length=4096, description="Substring to look for in the message text")],
        case_insensitive: bool = False,
        level: LevelQuery = None,
        min_level: MinLevelQuery = None,
        time_from: FromQuery = None,
        time_to: ToQuery = None,
        limit: LimitQuery = 100,
        offset: OffsetQuery = 0,
    ):
        """Records whose message contains the keyword (byte-wise; case-insensitivity is ASCII-only)."""
        st = _state(request)
        levels = _levels(level, min_level)
        window = _time_range(time_from, time_to)
        _check_page(st, limit)
        r = st.engine.scan_file(
            _path_for(st, log_id), levels=levels, keyword=keyword, case_insensitive=case_insensitive, limit=limit, offset=offset, **window
        )
        return _records_response(log_id, r, limit, offset)

    @app.get("/logs/{log_id}/summary", response_model=SummaryResponse, responses=_ERROR_RESPONSES, tags=["analysis"])
    def summary(
        request: Request,
        log_id: str,
        top: Annotated[int, Query(ge=1, le=100, description="Number of message patterns to return")] = 10,
        level: LevelQuery = None,
        min_level: MinLevelQuery = None,
    ):
        """Statistics plus the most frequent message patterns (digit runs collapsed), WARN and ERROR by default."""
        st = _state(request)
        levels = _levels(level, min_level, default=[Level.WARN, Level.ERROR])
        r = st.engine.scan_file(_path_for(st, log_id), levels=levels, summary_top=top)
        return SummaryResponse(
            **_analysis(log_id, r),
            levels_considered=[lv.name for lv in (levels or [])],
            distinct_patterns=r.stats.summary_distinct,
            summary_complete=r.stats.summary_untracked == 0,
            untracked_records=r.stats.summary_untracked,
            top_patterns=[PatternModel(level=p.level.name, count=p.count, pattern=p.pattern) for p in r.summary],
        )

    @app.post("/benchmark", response_model=BenchmarkResponse, responses={**_ERROR_RESPONSES, 409: {"model": ErrorResponse}}, tags=["benchmark"])
    def benchmark(request: Request, body: BenchmarkRequest):
        """Run the three implementations on one dataset, each in its own process, and report measured results.

        This is a *blocking, CPU-heavy* call (seconds to minutes) and only one benchmark runs at a time.
        Memory numbers are per-process peaks; all numbers come from this run on this machine.
        """
        from ..bench import service  # imported lazily: the harness is only needed for this endpoint

        st = _state(request)
        if body.repeats > st.settings.benchmark_max_repeats:
            raise ApiError(422, "repeats_too_large", f"repeats must be at most {st.settings.benchmark_max_repeats}")
        if body.synthetic_lines is not None and body.synthetic_lines > st.settings.benchmark_max_lines:
            raise ApiError(422, "dataset_too_large", f"synthetic_lines must be at most {st.settings.benchmark_max_lines}")
        path = _path_for(st, body.log_id) if body.log_id is not None else None
        if not st.bench_lock.acquire(blocking=False):
            raise ApiError(409, "benchmark_busy", "another benchmark is already running; retry when it finishes")
        try:
            return service.run_api_benchmark(
                work_dir=st.settings.data_dir / ".bench",
                existing_log=path,
                synthetic_lines=body.synthetic_lines,
                repeats=body.repeats,
                operations=body.operations,
                implementations=body.implementations,
                keyword=body.keyword,
                timeout_s=st.settings.benchmark_timeout_s,
            )
        finally:
            st.bench_lock.release()

    return app


def _records_response(log_id: str, r: ScanResult, limit: int, offset: int) -> RecordsResponse:
    returned = len(r.records)
    return RecordsResponse(
        **_analysis(log_id, r),
        matched=r.stats.matched_records,
        offset=offset,
        limit=limit,
        returned=returned,
        has_more=offset + returned < r.stats.matched_records,
        truncated_by_budget=r.stats.result_budget_exhausted,
        records=[_record_model(x) for x in r.records],
    )
