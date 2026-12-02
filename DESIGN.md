# LogLens — Design

Status: design frozen before implementation. Deviations discovered during the build are recorded in
the "Changelog vs. original design" section at the bottom.

## 1. Goals and non-goals

**Goals**

* A C11 engine that scans log files in a single streaming pass with bounded memory.
* A C ABI that is safe to call through `ctypes` (opaque handles, POD structs, fixed-width integers,
  no callbacks, no varargs, no struct-by-value).
* A Python wrapper that never leaks native memory and never exposes raw pointers.
* A FastAPI service on top of the wrapper.
* Honest, reproducible benchmarks. Results are only ever produced by running the harness.

**Non-goals (explicitly out of scope)**

* No index: every query is a full scan. Pagination re-scans (stateless, O(file) per page).
* No regex search, no Unicode case folding (ASCII-only case-insensitivity).
* No multi-line records (stack-trace continuation lines are counted as malformed).
* No Windows support. Targets: Linux with GCC/Clang. (macOS should work but is untested.)
* No authentication on the HTTP API. It is a portfolio service, not a hardened product.

## 2. Architecture

```
            HTTP clients
                 │
        ┌────────▼─────────┐
        │  FastAPI service │  python/loglens/api   (validation, storage, error envelope)
        └────────┬─────────┘
                 │ Python calls
        ┌────────▼─────────┐
        │  Python wrapper  │  python/loglens/engine.py, _native.py, errors.py
        │  (ctypes)        │  typed argtypes/restype, copy-out-then-free, error mapping
        └────────┬─────────┘
                 │ C ABI  (include/loglens.h)
        ┌────────▼─────────┐
        │  libloglens.so   │  native/src   (scanner, parser, search, summary)
        └──────────────────┘
        loglens (CLI)       native/cli     (same library; used by the benchmark harness)

   Benchmarks: python/loglens/bench  → runs 3 implementations, each in a fresh process:
     (1) pure Python  (2) native C via CLI  (3) Python + ctypes
```

### Native modules

| File | Responsibility |
|---|---|
| `ll_alloc.[ch]` | Allocation wrappers. In `-DLL_TESTING` builds: live-allocation counter and fail-the-Nth-allocation injection. |
| `ll_error.c` | `ll_status_string`, thread-local error detail (`ll_last_error`). |
| `ll_parse.c` | Parse one line → timestamp/level/message or a malformed reason. |
| `ll_search.c` | Substring search (case-sensitive and ASCII case-insensitive), length-based, NUL-safe. |
| `ll_summary.c` | Bounded hash table of normalized message patterns; deterministic top-K. |
| `ll_scan.c` | Streaming scanner state machine (feed chunks → lines), query evaluation, result building, public API for file/buffer scans. |
| `cli/loglens_cli.c` | `analyze / filter / search / summary / bench` subcommands, JSON output. |

## 3. Folder structure

```
loglens/
├── DESIGN.md  README.md  Makefile  pyproject.toml
├── native/
│   ├── include/loglens.h          # the only public header
│   ├── src/                       # library sources (+ private ll_internal.h)
│   ├── cli/loglens_cli.c
│   └── tests/                     # C unit tests (self-contained mini framework)
├── python/loglens/
│   ├── __init__.py  errors.py  _native.py  engine.py  pure.py
│   ├── api/       app.py  schemas.py  storage.py  settings.py
│   └── bench/     datagen.py  worker.py  harness.py  report.py
├── tests/                         # pytest: wrapper, differential, API, large-file
├── fixtures/                      # small hand-written sample logs
├── bench/results/                 # JSON + Markdown produced by the harness
└── build/                         # generated (libloglens.so, test binaries)
```

## 4. Log data format

One record per line, UTF-8-ish bytes (the engine is byte-oriented and never validates UTF-8):

```
<timestamp> <SP>+ <LEVEL> [<SP>+ <message>]
2026-03-14T09:26:53.589Z INFO  request completed id=4812 took=35ms
```

### Grammar

```
line      = timestamp SP+ level [ SP+ message ]
timestamp = YYYY "-" MM "-" DD "T" hh ":" mm ":" ss [ "." 1*9DIGIT ] "Z"
level     = "DEBUG" / "INFO" / "WARN" / "ERROR"        ; uppercase only
message   = *OCTET                                     ; rest of the line, may be empty
```

### Rules

* Lines end at `\n`. One trailing `\r` is stripped (CRLF tolerated). A final line without `\n` is processed.
* **Blank line** = zero bytes after stripping the optional `\r`. Counted in `blank_lines`, not malformed.
  Whitespace-only lines are *not* blank: they are malformed (`BAD_TIMESTAMP`).
* Timestamps are UTC with a mandatory `Z`. Valid range: year 1970–9999, real calendar dates (leap years
  handled), hour 0–23, minute 0–59, second 0–59 (no leap second `:60`). Stored as `int64` microseconds
  since the Unix epoch. Fractions of 1–9 digits are accepted; digits beyond the 6th are truncated.
* After the timestamp: at least one space (`0x20`; tabs are not separators), then the level token, then
  end-of-line or at least one space. Extra spaces before the message are skipped, the message is otherwise verbatim
  (trailing whitespace preserved).
* **Line length limit** `max_line_len` (default 64 KiB, max 16 MiB) counts bytes before the `\n`,
  including a `\r`. Longer lines are malformed (`TOO_LONG`), skipped without buffering them.
* Keyword search and summaries look at the **message only**, never the timestamp or level.

### Malformed taxonomy (each malformed line gets exactly one reason, checked in this order)

| Reason | Condition |
|---|---|
| `TOO_LONG` | line longer than `max_line_len` |
| `BAD_TIMESTAMP` | does not start with a valid timestamp (wrong shape, impossible date, missing `Z`, >9 fraction digits, non-space right after `Z`, whitespace-only line, garbage) |
| `BAD_LEVEL` | valid timestamp but no level token, or a token that is not exactly `DEBUG/INFO/WARN/ERROR` followed by space/EOL (`info`, `WARNING`, `INFOX`) |

### Statistics (all computed over the whole file, independent of the query)

`total_lines = parsed_records + malformed_lines + blank_lines`.
`sum(level_counts) = parsed_records`. `sum(malformed_by_reason) = malformed_lines`.
`min/max_timestamp_us` are valid only when `parsed_records > 0` (records need not be in order).
`matched_records` counts parsed records that satisfy the query.

### Message-pattern normalization (summary)

Each maximal run of ASCII digits in the message becomes a single `#`; the result is truncated to
256 bytes. Patterns are keyed by `(level, pattern)`. `summary_max_keys` (default 100 000) bounds the table;
once full, new keys are not tracked (`summary_untracked` counts those records) while existing keys keep
counting. Top-K order: count desc, level desc, pattern bytes asc (deterministic).

## 5. C API

Full declarations live in `native/include/loglens.h`. Shape:

```c
typedef enum { LL_OK = 0, LL_ERR_INVALID_ARG = -1, LL_ERR_NOMEM = -2, LL_ERR_IO = -3,
               LL_ERR_NOT_FOUND = -4, LL_ERR_PERMISSION = -5, LL_ERR_LIMIT = -6, LL_ERR_INTERNAL = -7 } ll_status;

typedef struct ll_options { uint64_t max_line_len, read_chunk_size;
                            uint32_t summary_top_k, summary_max_keys; } ll_options;   /* zero = defaults */
typedef struct ll_query   { uint32_t level_mask, flags; const char *keyword; uint64_t keyword_len;
                            int64_t from_ts_us, to_ts_us; uint64_t offset, max_results; } ll_query;

typedef struct ll_result ll_result;                     /* opaque, owned by the library */

ll_status ll_scan_file  (const char *path, const ll_options*, const ll_query*, ll_result **out);
ll_status ll_scan_buffer(const void *data, size_t len, const ll_options*, const ll_query*, ll_result **out);
void      ll_result_free(ll_result*);                   /* NULL-safe */
ll_status ll_result_get_stats  (const ll_result*, ll_stats *out);
size_t    ll_result_record_count(const ll_result*);
ll_status ll_result_get_records(const ll_result*, uint64_t start, uint64_t count, ll_record *out, uint64_t *written);
size_t    ll_result_summary_count(const ll_result*);
ll_status ll_result_get_summary(const ll_result*, uint64_t start, uint64_t count, ll_summary_entry *out, uint64_t *written);

const char *ll_status_string(ll_status);                /* static string */
const char *ll_last_error(void);                        /* thread-local detail, valid until next call on this thread */
uint32_t    ll_abi_version(void);  const char *ll_version_string(void);
size_t      ll_sizeof_{options,query,stats,record,summary_entry}(void);   /* layout self-check for ctypes */
```

### Error-handling convention

1. Every fallible function returns `ll_status`: `0` = success, negative = error. No `errno` reliance by callers, no `exit`/`abort` in the library.
2. Detail text for the *calling thread's* most recent failure is in `ll_last_error()` (thread-local; safe under FastAPI's thread pool because ctypes calls run on the calling thread).
3. On any failure, out-parameters are set to `NULL`/zero. Nothing is leaked.
4. `NULL` where a pointer is required, bad flags, `max_results` above `LL_MAX_RESULTS` (1 048 576), `summary_top_k` above 100, or a `level_mask` with bits outside `0xF` → `LL_ERR_INVALID_ARG`.
5. A file that cannot be opened → `LL_ERR_NOT_FOUND` / `LL_ERR_PERMISSION` / `LL_ERR_IO` (by `errno`). Read errors mid-scan → `LL_ERR_IO` and no partial result is returned.
6. Allocation failure anywhere → `LL_ERR_NOMEM`; every allocation size computation is overflow-checked.

### Memory-ownership rules

1. The library never frees caller memory; the caller never `free()`s library memory. Each opaque object has one release function.
2. `ll_scan_*` returns a result the caller owns; release with `ll_result_free` exactly once. `ll_result_free(NULL)` is a no-op.
3. Inputs (`path`, `data`, `keyword`, option/query structs) are borrowed for the duration of the call only; the library copies what it keeps.
4. Strings inside `ll_record` / `ll_summary_entry` are **borrowed** from the result: valid until `ll_result_free`, always NUL-terminated *and* length-prefixed (embedded NULs are possible, trust the length).
5. A result is immutable after creation: concurrent reads are safe. Different scans are fully independent (no global mutable state besides the thread-local error buffer).

### Streaming and memory bounds

The scanner is a state machine fed with chunks (default 1 MiB read with `fread`, unbuffered stdio). Complete lines are parsed in place (zero copy);
only the partial line at a chunk boundary is copied to a carry buffer bounded by `max_line_len`. A line exceeding the limit flips the scanner
into "discard until newline" mode, so memory is O(chunk + max_line_len + collected results + summary table), independent of file size.

## 6. Python layer

* `_native.py`: locates and loads the shared library (`LOGLENS_LIB` env → `build/libloglens.so` → package dir), declares *every* `argtypes`/`restype`, mirrors structs with `ctypes.Structure`, verifies ABI version and `sizeof` of every struct against the C side at import time.
* `engine.py`: `scan_file`, `scan_bytes` → frozen dataclasses (`ScanResult`, `Stats`, `Record`, `PatternCount`). The native result is released in a `finally` block immediately after copying out. No pointer ever escapes.
* `errors.py`: `LogLensError` hierarchy mapped from `ll_status` (+ `ll_last_error` text).
* `pure.py`: a pure-Python implementation of the same spec (benchmark baseline *and* differential-test oracle).

## 7. HTTP API (FastAPI)

| Method & path | Purpose |
|---|---|
| `GET /health` | liveness, native library version |
| `POST /logs` (multipart `file`) | stream upload to disk (size-capped), returns `log_id`, sha256, and analysis stats |
| `GET /logs` / `GET /logs/{id}` / `DELETE /logs/{id}` | list / metadata / remove |
| `GET /logs/{id}/analysis` | full statistics |
| `GET /logs/{id}/filter?level=…&min_level=…&from=…&to=…&limit&offset` | records by severity/time |
| `GET /logs/{id}/search?keyword=…&case_insensitive&level=…&limit&offset` | keyword search |
| `GET /logs/{id}/summary?top=10&level=…` | stats + top message patterns (default WARN+ERROR) |
| `POST /benchmark` | bounded benchmark of the three implementations (one at a time) |

Every response carries a `processing` block (bytes scanned, native elapsed ms, lines/s, MB/s). Errors use one envelope:
`{"error": {"code": "...", "message": "...", "details": ...}}`. Log ids are validated (`^[0-9a-f]{32}$`); client-supplied paths never reach C.

## 8. Benchmark methodology

* **Implementations**, each in a **fresh process**: (1) pure Python (`pure.py`), (2) native C via `loglens bench`, (3) Python + ctypes.
* **Operations** (identical semantics, count-only unless noted): `analyze`, `filter` (WARN+ERROR), `search` (`timeout`), `summary` (top-10 WARN/ERROR patterns).
* **Datasets**: deterministic generator (seeded), several sizes, SHA-256 recorded; same file for all implementations.
* **Equivalence gate**: the harness compares every implementation's result against the others for every (size, op); any mismatch aborts the run — a faster-but-wrong implementation is not benchmarked.
* **Timing**: warm-up run discarded; N timed repeats; report min / median / mean / stdev. Native time is measured inside the process (monotonic clock) around the operation only; Python time uses `perf_counter_ns` around the call.
* **Memory**: peak RSS of the whole process via `os.wait4` rusage, plus an idle-process baseline (interpreter + imports) so the delta is visible.
* **Caveats reported with results**: warm page cache (CPU-bound, not disk-bound), shared container CPU, CPU model, compiler flags, versions.

## 9. Test strategy

| Layer | What |
|---|---|
| C unit | parser edge cases, search, chunk-boundary invariance (feed 1…N bytes at a time ≡ one shot), long lines, CRLF/no trailing newline, API misuse, alloc-failure injection with live-allocation accounting (no leaks on every failure path), PRNG fuzz with invariants |
| Sanitizers | whole C suite under ASan+UBSan; under Valgrind |
| Python wrapper | struct layout, every error path, str/bytes inputs, unicode & invalid UTF-8, differential testing vs `pure.py` on fixtures and random data, repeated-call leak guard |
| API | TestClient: every endpoint, validation errors, size limits, pagination, concurrency smoke |
| Large file | ~200 MB generated file: correct counts and bounded peak RSS (measured in a subprocess) |

Nothing in the README is allowed to claim "done/faster/safe" without a corresponding command and recorded output.

## 10. Build

`make` (GCC by default, `CC=clang make` supported): `-std=c11 -Wall -Wextra -Wpedantic -Wconversion -Wshadow -Werror -O2 -fPIC -fvisibility=hidden`. Targets: `lib`, `cli`, `test-c`, `test-c-asan`, `test-c-valgrind`, `test-py`, `bench`, `all`, `clean`.

## Changelog vs. original design

Deviations between the design above and what was built, with the reason for each. The design text above is left as
originally frozen so the differences stay visible.

1. **Result-size budget added.** Collecting records for large result sets needed an explicit byte budget
   (`ll_options.max_result_bytes`, default 64 MiB); when it is hit, collection stops contiguously and
   `ll_stats.result_budget_exhausted` is set. Struct sizes after the change: options 32, query 56, stats 152 bytes
   (`ll_sizeof_*`, checked by both the C tests and the Python loader).
2. **`LL_MAX_KEYWORD_LEN` was added** (1 MiB) so a keyword cannot force unbounded work or allocation. Longer keywords
   fail with `LL_ERR_INVALID_ARG`. (The HTTP API applies a much tighter 4096-character limit of its own.)
3. **`level_mask == 0` means "all levels"**, not "none". A query that can match nothing is never useful, and zero-init
   structs then behave as "no filter". The Python layer rejects an explicitly empty level list instead of passing 0.
4. **Memory measurement (section 8, "Memory").** The design said peak RSS would come from `os.wait4` rusage. That was
   measured and found invalid: a forked child's `ru_maxrss` is floored at the parent's RSS, so every child "used" the
   parent's size. Each measured process now reports its own `VmRSS` (before the first scan) and `VmHWM` (peak) from
   `/proc/self/status`; `loglens bench` in the C CLI does the same. `test_memory_probe_detects_real_growth` in
   `tests/test_large_file.py` checks that the probe actually sees real growth.
5. **The `bench` CLI subcommand reports `times_ns`/`scan_ns` and self-measured memory** instead of rusage (consequence of 4).
6. **Pure-Python reference reads in chunks** (`read(1 MiB)` + carry), like the C engine, rather than iterating the file
   object, so its memory is bounded the same way.
7. **Pure-Python timestamp caches are capped** (4096 entries each). They were originally unbounded; a high-cardinality
   dataset (distinct microsecond timestamps) made the reference's memory grow faster than the input (81 MiB on a 42 MiB
   file). Found by the first full benchmark trial; guarded by `test_memory_stays_bounded_with_unique_timestamps`.
8. **Benchmark harness runs each cell in several interleaved processes ("rounds")** and pools the timings, because a
   single process per cell showed ~10-15 % run-to-run differences on the 2-vCPU test machine.
9. **HTTP API details fixed during implementation:** the benchmark endpoint takes `log_id` *or* `synthetic_lines`,
   uses the same harness as the CLI, allows one run at a time (409 otherwise), and is bounded by server settings
   (`LOGLENS_BENCH_MAX_LINES`, `LOGLENS_BENCH_MAX_REPEATS`). Upload size is configured in MiB
   (`LOGLENS_MAX_UPLOAD_MB`). 5xx responses never include native error text (it can contain server paths).
