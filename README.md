# LogLens

A log processing and analysis engine: a **C11 library** does the parsing, filtering, searching and aggregation in a
single bounded-memory streaming pass; a **Python ctypes wrapper** exposes it safely; a **FastAPI service** puts it
behind HTTP; and a **benchmark harness** compares it against an equivalent pure-Python implementation.

Everything stated below as measured or tested was measured or tested in this repository; numbers come from files in
`bench/results/` and from the test runs described in [Verification](#verification). Limits and untested areas are
listed explicitly in [Limitations](#limitations).

```
 HTTP client ──► FastAPI (python/loglens/api) ──► Engine (ctypes wrapper) ──► libloglens.so (C11)
                      │                                  ▲                          ▲
                      │                                  │                          │
                      └──────────► benchmark harness ────┴── pure Python reference ─┘   build/loglens (C CLI)
```

## Quick start

### With Docker (any OS, including macOS and Apple silicon)

```bash
docker build -t loglens .                                   # compiles the C library inside the image
docker run --rm -p 8000:8000 -v loglens-data:/data loglens   # API + docs at http://localhost:8000/docs

docker build --target build -t loglens-dev .                 # test image (compiler + pytest)
docker run --rm loglens-dev make test                        # C tests, ASan C tests, Python suite
```

The runtime image has no compiler, runs as a non-root user and stores uploads in the `/data` volume. A step-by-step
run of the commands inside a `python:3.12-bookworm` container (arm64) was verified, and the image's runtime layout and
health check were exercised outside Docker; `docker build` of this exact `Dockerfile` has **not** been run by the author
(no Docker daemon was available in the build environment), so the first build is its first real test.

### Without Docker

Requirements: Linux, GCC or Clang (C11), Python ≥ 3.11, `make`. (Valgrind is optional.) The native build uses
Linux-specific linker flags and does not build on macOS; use Docker there.

```bash
pip install fastapi uvicorn python-multipart pytest httpx   # runtime + test dependencies

make all                       # build/libloglens.so and build/loglens (the C CLI)
make test                      # C unit tests, ASan/UBSan C tests, then the Python suite
PYTHONPATH=python LOGLENS_DATA_DIR=./data uvicorn loglens.api.main:app --port 8000
# interactive docs: http://localhost:8000/docs
```

```bash
# upload a log, then query it
curl -F file=@fixtures/sample_app.log localhost:8000/logs                       # -> {"log_id": "...", "stats": {...}, ...}
curl "localhost:8000/logs/$ID/filter?min_level=WARN&limit=5"
curl "localhost:8000/logs/$ID/search?keyword=timeout&case_insensitive=true"
curl "localhost:8000/logs/$ID/summary?top=5"

# the C CLI works on files directly and prints JSON
build/loglens analyze fixtures/sample_app.log
build/loglens search  fixtures/sample_app.log TIMEOUT --level ERROR
```

```python
from loglens import Engine, Level
eng = Engine()                                              # loads build/libloglens.so
r = eng.scan_file("fixtures/sample_app.log", levels=[Level.WARN, Level.ERROR], limit=10, summary_top=5)
r.stats.level_counts        # counts of ALL parsed records per level (whatever the filter): DEBUG 4, INFO 13, WARN 5, ERROR 5
r.stats.matched_records     # 10 -- records that matched the query; r.records holds up to `limit` of them
r.records[0].message        # str
r.summary[0]                # PatternCount(level=..., count=..., pattern='... #ms ...')
```

Useful make targets: `lib cli test-c test-c-asan test-c-valgrind test-py test-py-asan test bench clean print-config`.

## Log format

```
YYYY-MM-DDTHH:MM:SS[.f{1,9}]Z  <SP+>  LEVEL  [<SP+>  message]
```

* Timestamps are UTC (`Z` required), years 1970–9999, real calendar dates, no leap-second `:60`. Stored as `int64`
  microseconds since the epoch; fractional digits beyond the 6th are truncated.
* `LEVEL` is exactly `DEBUG`, `INFO`, `WARN` or `ERROR` (uppercase only).
* One trailing `\r` is stripped (CRLF files work). A zero-length line is a *blank line* (counted separately);
  whitespace-only lines are malformed.
* A line longer than `max_line_len` (default 64 KiB, at most 16 MiB; measured in bytes before `\n`) is malformed
  (`too_long`) and discarded without being buffered.
* Malformed reasons, checked in this order: `too_long`, `bad_timestamp`, `bad_level`. Malformed lines never stop a scan;
  they are counted and, if you ask, skipped. Multi-line records (e.g. stack traces) therefore show up as malformed
  continuation lines. This is a documented property, not a parser feature.
* Keyword search looks at the **message only**, byte-wise and NUL-safe. Case-insensitivity is ASCII-only.
* The *summary* replaces every run of digits by `#` (truncating to 256 bytes), keys on (level, pattern) in a bounded hash
  table (default 100 000 keys; records beyond that are counted as `untracked`) and returns the top-K by count, ties broken
  by level (descending) then pattern bytes.

The full specification, API, ownership rules and the list of deviations from the original design are in
[`DESIGN.md`](DESIGN.md).

## Architecture

```
native/include/loglens.h     public C API (opaque result, POD structs, fixed-width ints, no callbacks, ABI version 1)
native/src/                  ll_parse.c  ll_search.c  ll_summary.c  ll_scan.c (streaming scanner)  ll_alloc.c  ll_error.c
native/cli/loglens_cli.c     JSON-printing CLI, also the `bench` runner for the native-C benchmark column
native/tests/                C unit tests with allocation tracking and fault injection (-DLL_TESTING)
python/loglens/_native.py    ctypes structures + prototypes, layout/ABI verification at load time
python/loglens/engine.py     Engine: validated parameters, copy-out-then-free result handling, error mapping
python/loglens/pure.py       pure-Python implementation of the same spec (benchmark baseline AND test oracle)
python/loglens/api/          FastAPI app, schemas, on-disk log store, settings
python/loglens/bench/        dataset generator, worker, harness, report writer
tests/                       pytest suite (wrapper, differential, large-file, API, benchmark tooling)
fixtures/                    small hand-made logs (CRLF, unicode, malformed mix, boundary timestamps, empty, ...)
bench/results/               benchmark.json / benchmark.md from the run described below
```

### C library: ownership and errors

* Every function returns `ll_status` (`int32`): `0` is success, negative values are errors (`INVALID_ARG`, `NOMEM`, `IO`,
  `NOT_FOUND`, `PERMISSION`, `LIMIT`, `INTERNAL`). `ll_status_string()` names a code and a thread-local `ll_last_error()`
  carries detail text.
* A scan produces one opaque `ll_result*`. The caller owns it and releases it with `ll_result_free()` (NULL-safe). All
  pointers handed out by the getters (record messages, summary patterns) are **borrowed** and valid until that call.
  On any error the output pointer is set to `NULL`, so there is never a partial result to free.
* Every allocation is checked; every size computation goes through overflow-checked helpers; inputs are validated up
  front (NULLs, flags, limits, reserved bits). Memory use is bounded by `max_line_len`, the 1 MiB read chunk, the result
  budget (`max_result_bytes`, default 64 MiB) and the summary key cap, independent of file size.
* Struct layouts are exported via `ll_sizeof_*()` and checked by the Python loader at startup (a mismatch raises
  `NativeLibraryError` instead of corrupting memory).

### Python wrapper

* `ctypes.CDLL` (so the GIL is released during scans), explicit `argtypes`/`restype` for every function.
* All parameters are range-checked in Python first, because ctypes silently wraps out-of-range integers.
* Results are copied into Python objects and the native result is freed in a `finally` block (`_NativeResult` guard).
* Native status codes map to a Python exception hierarchy (`InvalidArgumentError(ValueError)`, `OutOfMemoryError(MemoryError)`,
  `LogFileNotFoundError(FileNotFoundError)`, `LogPermissionError`, `LimitError`, ...), each with a stable `.code`.

## HTTP API

| Method & path | Purpose |
|---|---|
| `GET /health` | status and native library version |
| `POST /logs` | upload (multipart field `file`); returns `log_id`, SHA-256, and a full analysis |
| `GET /logs`, `GET /logs/{id}`, `DELETE /logs/{id}` | list, describe, delete stored logs |
| `GET /logs/{id}/analysis` | level counts, malformed breakdown, time span, processing stats |
| `GET /logs/{id}/filter` | records by `level` (repeatable) or `min_level`, optional `from`/`to`, `limit`/`offset` |
| `GET /logs/{id}/search` | records whose message contains `keyword` (`case_insensitive`, level and time filters, paging) |
| `GET /logs/{id}/summary` | statistics plus the top message patterns (default levels WARN, ERROR; `top` ≤ 100) |
| `POST /benchmark` | runs the benchmark harness on an uploaded log or a deterministic synthetic dataset |

* Every analysis response contains a `processing` block (bytes and lines scanned, native elapsed ms, wall ms, lines/s, MB/s).
* One error shape everywhere, including validation failures and unknown routes:
  `{"error": {"code": "...", "message": "...", "details": ...}}`. Examples: `invalid_log_id` (400), `log_not_found` (404),
  `upload_too_large` (413), `validation_error` / `conflicting_parameters` / `missing_filter` / `invalid_time_range` /
  `limit_too_large` (422), `benchmark_busy` (409). 5xx responses never echo native error text (it can contain server paths).
* Log ids are server-generated 128-bit hex strings validated against `^[0-9a-f]{32}$` on every request; client filenames are
  stored as metadata only and never used to build paths. Uploads are streamed to disk, hashed, and published atomically.
* Endpoints are plain `def` functions, so Starlette runs them in its thread pool and the GIL-releasing native scans can
  overlap. Every query is a streaming full scan of the stored file; there is no index.
* Configuration (environment): `LOGLENS_DATA_DIR`, `LOGLENS_MAX_UPLOAD_MB` (default 512), `LOGLENS_MAX_PAGE_SIZE` (10 000),
  `LOGLENS_BENCH_MAX_LINES` (1 000 000), `LOGLENS_BENCH_MAX_REPEATS` (10), `LOGLENS_BENCH_TIMEOUT_S` (600),
  `LOGLENS_LIB` (path of the shared library), `LOGLENS_CLI` (path of the CLI for benchmarks).

## Benchmarks

Run: `make bench` (full run, ≈12 minutes here) or `make bench BENCH_ARGS="--sizes 10000,100000 --rounds 1"`. Output goes to
`bench/results/benchmark.{json,md}`; the Markdown file has the complete tables for all four operations and four sizes.

**Method** (all of it is also written into the report):

* Three implementations of the same specification: *pure Python* (`loglens.pure`: chunked reads, `bytes.split`, compiled
  regex fast path, capped caches. Written to be a reasonable baseline, not a strawman), *native C* (the C CLI, no Python),
  and *Python + ctypes* (`Engine.scan_file`, timings include marshalling and result conversion).
* Four operations, each a full streaming pass that returns counts: `analyze`, `filter` (WARN+ERROR), `search`
  (`timeout`, case-sensitive), `summary` (WARN+ERROR top-10 patterns).
* The same files: a deterministic generator (seed `20240101`; levels 70/15/10/5 %, ≈1 % malformed, ≈0.5 % blank,
  ≈2 % of messages contain `timeout`) with SHA-256 recorded for every dataset: 10 k, 100 k, 1 M and 5 M lines (0.7 MB –
  370 MB).
* **Equivalence gate:** before any number is reported, the statistics and top patterns from the three implementations
  must be identical for every (dataset, operation); a mismatch aborts the run. It passed everywhere.
* Every cell runs in fresh processes (3 interleaved rounds, implementation order rotated each round) with 1 untimed
  warm-up and 5 timed scans per process (3 on the 5 M dataset); timings are pooled (n = 15, or 9). Min, median, mean and
  stdev are reported along with each round's median.
* Memory is each process's own `VmHWM` (peak) and growth over its `VmRSS` before the first scan, read from
  `/proc/self/status`. (`ru_maxrss` of a child is floored at the parent's RSS, which we measured and rejected.)
* Page cache is warm; cold-disk numbers were **not** measured.

**Environment:** Intel Xeon @ 2.10 GHz, **2 vCPUs**, 8 GB RAM, Linux 6.18, CPython 3.13, GCC 13.3, `-O2`.
A small shared virtual machine: run-to-run noise was often 10–25 % (see the "Noisy cells" list in the report).

**Headline results, 5 000 000 lines (370 MB), median of pooled timed scans:**

| operation | pure Python | native C | Python + ctypes | native vs pure | ctypes vs pure | MB/s (pure / native / ctypes) |
|---|---:|---:|---:|---:|---:|---:|
| analyze | 10.11 s | 271.0 ms | 331.4 ms | 37× | 31× | 37 / 1367 / 1117 |
| filter  |  9.43 s | 263.8 ms | 283.0 ms | 36× | 33× | 39 / 1404 / 1309 |
| search  | 11.08 s | 386.6 ms | 357.2 ms | 29× | 31× | 33 / 958 / 1037 |
| summary |  9.72 s | 316.9 ms | 317.5 ms | 31× | 31× | 38 / 1168 / 1166 |

What the data support (and what they don't):

* On 1 M and 5 M lines, the native code is **27×–37×** faster than the pure-Python implementation for both the CLI and
  the ctypes path, across all four operations. At 10 k lines the ratio is 15×–31×.
* Native C and Python + ctypes execute the *same* C scan code. At 1 M and 5 M lines their medians differ by between −8 %
  and +22 %, which is within the observed run-to-run spread: the three round medians of the two implementations overlap in
  7 of the 8 cells (the exception is `summary` at 1 M lines: native 60–63 ms vs ctypes 65–88 ms, whereas at 5 M lines the
  two are equal). The data do **not** show a stable ctypes overhead for large inputs. On the smallest dataset the ctypes median is 6 %–58 % higher
  (analyze +6 %, filter +9 %, search +38 %, summary +58 %), consistent with a fixed per-call cost, but those cells are the
  noisiest (stdev up to 25 % of the median), so the size of that overhead is not pinned down.
* **Memory is flat in the file size.** Peak growth during scans: native C 1.2 MB, Python + ctypes 1.1 MB, pure Python
  8.3 MB, and identical at 1 M and 5 M lines (74 MB vs 370 MB files). Peak RSS including the interpreter: 2.8 MB (native),
  18.9 MB (ctypes), 26.3 MB (pure Python).
* Throughput of the native scan at 1 M–5 M lines on this machine with a warm cache: 0.96–1.44 GB/s depending on the
  operation (pure Python: 33–41 MB/s).

Not measured, so not claimed: cold-cache I/O, multi-core scaling of the HTTP service, behaviour on other CPUs or
operating systems, comparisons with other tools (`grep`, `awk`, ripgrep, ...).

## Verification

| Layer | What | Result of the last full run |
|---|---|---|
| C unit tests | `make test-c`: parser, search, summary, scanner, 49 tests / 122 719 checks | 0 failures with GCC 13 **and** Clang, identical check counts |
| C sanitizers | `make test-c-asan` (AddressSanitizer + UBSan), GCC | 0 failures |
| C leaks | `make test-c-valgrind` (quick mode: 17 655 checks): "All heap blocks were freed", 0 errors; every test additionally asserts zero live allocations through the library's own accounting | clean |
| Python | `pytest tests`: **201 tests** (wrapper 10, engine 51, differential 52, large-file 9, API 60, benchmark tooling 19) | all pass |
| Python under ASan | `make test-py-asan` (library built with ASan/UBSan, preloaded into the interpreter) | 201 pass |
| Python versions | full suite in fresh virtualenvs on CPython 3.11, 3.12 and 3.13 | 201 pass on each |
| Apple silicon | `make all` + `make test` (49 C tests, 201 Python tests) inside `python:3.12-bookworm` on arm64 | all pass (run by the user on a Mac) |
| CI | `.github/workflows/ci.yml`: gcc/clang C tests, ASan, Valgrind, Python 3.11–3.13, ASan Python suite, Docker build + smoke test | workflow file validated as YAML; **not yet run** on GitHub |

What those tests cover:

* **Chunk-boundary invariance:** feeding the same bytes to the scanner in pieces of 1, 2, 3, 5, 7, 13, 64, 79–82, 100 and
  1000 bytes (a test-only hook) gives results identical to the single-buffer scan, and file scans give identical results for
  read-chunk sizes from 4 KiB to 1 MiB.
* **Fuzz against a naive oracle:** random lines (valid, mutated, truncated, binary) are scanned by the C engine and
  compared with an independent naive implementation inside the C tests; the Python differential suite compares the
  ctypes engine with `loglens.pure` (whose `parse_line` uses `datetime` for independent calendar maths) on random and
  fixture inputs.
* **Out-of-memory paths:** `-DLL_TESTING` builds fail the Nth allocation (both "from N on" and "only the Nth") for every N reached by a scan;
  each failure must return `LL_ERR_NOMEM`, leave no result and leak nothing.
* **Malformed input:** the fixtures and generators cover garbage, bad dates (month 13, day 32, Feb 30, leap years,
  year bounds), lowercase levels, over-long lines, NULs, invalid UTF-8, CRLF, a final line without newline.
* **Large files:** a ≈200 MB file produces exact expected counts, and each implementation's peak memory growth stays under
  fixed thresholds (native 8 MiB, pure Python 24 MiB) in separate child processes; a calibration test checks the memory
  probe sees a 64 MiB allocation. A dataset with distinct microsecond timestamps on every line is also checked.
* **HTTP:** every endpoint, validation errors, paging, size limits, path-traversal ids, native-error mapping without path
  leaks, cleanup after failed uploads, concurrent requests, and the benchmark endpoint including its equivalence abort.
* **Mutation spot-checks:** deliberately breaking the code (off-by-one in the size cap, `min_level`, `has_more`, id regex,
  leaking native error text, skipping cleanup) made the API tests fail in 7 of 7 trials; an earlier C mutation that
  *survived* led to the single-shot allocation-failure mode in the C tests.

Bugs that this process found in LogLens itself (all fixed, each with a regression test):

1. **Unbounded cache in the pure-Python scanner.** The first full benchmark trial showed ≈94 MB of growth on a 1 M line file.
   Cause: caches keyed by distinct timestamp fractions. The earlier large-file test used a repeating block and missed it.
   Reproduced as 81 MiB on a 42 MiB file, fixed by capping the caches (now ≈9 MiB, flat).
2. **Invalid memory measurement.** `ru_maxrss` of a forked child is floored at the parent's RSS, which made the first
   memory tests vacuous; replaced by self-reported `VmHWM`, with a calibration test.
3. **Compiler-dependent fuzz inputs.** Random draws inside one C expression (unspecified evaluation order) made the fuzz
   test generate different data under GCC and Clang. Fixed; check counts are now identical across compilers.
4. **ASan false alarm.** ASan's 256 MB quarantine made the RSS-growth leak test fail under `make test-py-asan`; verified it was
   the quarantine (passes with 1 MB) and configured the target accordingly.

## Limitations

* **Platform:** the native build is Linux-only (x86-64 and arm64 verified; on macOS and Windows use Docker). The loader looks
  for a `.so`, and the `/proc`-based memory probes are Linux-specific. Clang was tested for the C unit
  tests; Clang's AddressSanitizer was not available in this environment, so sanitizer runs are GCC only.
* **No authentication or rate limiting** on the HTTP API, and uploads are stored on local disk without quotas other than the
  per-upload size limit. Run it behind a gateway; do not expose it to untrusted networks as is.
* **Upload size limit:** requests that declare a `Content-Length` far above the limit are rejected before the body is read.
  Chunked uploads without `Content-Length` are only checked after the multipart parser has spooled them, so enforce a body
  size limit in the reverse proxy for untrusted clients (this path was not tested with an over-limit chunked body).
* **Every query is a full scan.** There is no index; query latency is proportional to file size (≈50–75 ms per 74 MB on the
  benchmark machine with a warm cache).
* **`/benchmark` is blocking and CPU-heavy** (one at a time, bounded by settings). Its numbers are only meaningful when the
  server is otherwise idle.
* **Format scope:** UTC `Z` timestamps and the four fixed levels only; multi-line records are not joined; non-UTF-8
  message bytes are decoded with replacement characters in the Python layer (the C layer is byte-exact).
* Concurrency of the HTTP service was tested for correctness (parallel requests return consistent results); parallel
  speed-up was **not** benchmarked.
* The benchmark numbers come from a single 2-vCPU virtual machine in one session; treat the ratios as indicative for that
  setup. Re-run `make bench` on your hardware.
