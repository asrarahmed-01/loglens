# LogLens benchmark results

Generated 2026-11-29T14:18:06+00:00 by `python -m loglens.bench.harness`. Every number below was measured by this run on the machine described here.

## Environment

- CPU: Intel(R) Xeon(R) Processor @ 2.10GHz (2 logical CPUs), RAM 8023 MB
- OS: Linux-6.18.44-fc-v880-x86_64-with-glibc2.39
- Python: CPython 3.13.18
- C compiler: gcc (Ubuntu 13.3.0-6ubuntu2~24.04.1) 13.3.0
- Library build flags: `-std=c11 -D_POSIX_C_SOURCE=200809L -Wall -Wextra -Wpedantic -Wconversion -Wshadow -Wstrict-prototypes -Wmissing-prototypes -Werror -O2 -fPIC -fvisibility=hidden -Inative/include -Inative/src`
- CLI build flags: `-std=c11 -D_POSIX_C_SOURCE=200809L -Wall -Wextra -Wpedantic -Wconversion -Wshadow -Wstrict-prototypes -Wmissing-prototypes -Werror -O2 -Inative/include -Inative/src`
- Native library version: 1.0.0
- Load average at start: [0.36, 0.26, 0.14]

## Datasets

| lines | size | seed | SHA-256 |
|---:|---:|---:|---|
| 10,000 | 0.7 MB | 20240101 | `3c0fd7d833cb18778ba4b6c11f17419a33720ac6559683b7a8fd2720b66775c8` |
| 100,000 | 7.4 MB | 20240101 | `ba4aa5a258d6baf44bc61d318a227108cc48402b79ccbdc538e6ca180b0beabf` |
| 1,000,000 | 74.0 MB | 20240101 | `e0a7ef30eb1af3582324a23d481e749df8b446296be8017b598a9e12438e174e` |
| 5,000,000 | 370.3 MB | 20240101 | `939ed8decaf9edae68b9e16132a53adfab48e55a543220c9d1bdf1d0bffaea71` |

## Methodology

- Each (dataset, operation, implementation) runs in a fresh process; peak memory is that process's own VmHWM.
- Per process: `warmup` untimed full scans, then `repeat` timed full scans; wall time around each whole call.
- Each cell is run in `rounds` separate fresh processes, interleaved with the other implementations and with the order rotated per round; timings of all rounds are pooled and each round's median is kept (process-to-process spread).
- native_c = the C CLI `loglens bench` (no Python); python_ctypes = Python calling libloglens.so through ctypes (timings include marshalling and result conversion); pure_python = loglens.pure (regex fast path, chunked reads).
- Operations (all stream the whole file, count only): analyze = parse+count; filter = WARN+ERROR; search = keyword 'timeout' (case-sensitive); summary = WARN+ERROR message-pattern top-10.
- Same file for all implementations (SHA-256 recorded). The three implementations' statistics and top patterns must agree exactly or the run aborts (equivalence gate).
- Page cache is warm (file read once before measuring); results are not cold-disk numbers.
- Memory = peak RSS (VmHWM) of the process and growth over its RSS before the first scan; Python interpreter baseline is included in the peak for the Python implementations, which is why growth is also reported.
- All numbers were measured by this run; none are estimated or extrapolated.
- Settings: warm-up 1 untimed scan(s) per process, 5 timed scans per process (fewer on the largest datasets), 3 fresh process(es) per cell; `n` = pooled timed scans. Keyword `timeout`.
- Equivalence gate: passed for every (dataset, operation).

## Operation: analyze

| lines | implementation | n | median | min | stdev | round medians | MB/s (median) | lines/s (median) | peak RSS | growth | vs pure Python |
|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| 10,000 | pure Python | 15 | 14.33 ms | 12.73 ms | 1.30 ms | 14.33 ms / 13.29 ms / 14.48 ms | 51.5 | 697,891 | 20.3 MB | 2.4 MB | — |
| 10,000 | native C (CLI) | 15 | 477 µs | 437 µs | 69 µs | 456 µs / 464 µs / 518 µs | 1,549.2 | 20,983,100 | 2.5 MB | 0.9 MB | 30.1× |
| 10,000 | Python + ctypes | 15 | 503 µs | 460 µs | 60 µs | 499 µs / 506 µs / 503 µs | 1,467.5 | 19,877,594 | 18.6 MB | 0.8 MB | 28.5× |
| 100,000 | pure Python | 15 | 148.35 ms | 129.82 ms | 19.62 ms | 174.06 ms / 148.35 ms / 138.21 ms | 49.9 | 674,097 | 26.1 MB | 8.1 MB | — |
| 100,000 | native C (CLI) | 15 | 4.95 ms | 4.43 ms | 332 µs | 5.28 ms / 4.96 ms / 4.43 ms | 1,495.3 | 20,209,822 | 2.8 MB | 1.2 MB | 30.0× |
| 100,000 | Python + ctypes | 15 | 5.40 ms | 4.88 ms | 1.24 ms | 5.27 ms / 7.68 ms / 4.97 ms | 1,370.3 | 18,519,983 | 18.9 MB | 1.1 MB | 27.5× |
| 1,000,000 | pure Python | 15 | 1.842 s | 1.712 s | 68.81 ms | 1.777 s / 1.842 s / 1.829 s | 40.2 | 542,892 | 26.3 MB | 8.3 MB | — |
| 1,000,000 | native C (CLI) | 15 | 51.58 ms | 46.75 ms | 11.97 ms | 48.38 ms / 52.04 ms / 53.11 ms | 1,435.5 | 19,386,506 | 2.8 MB | 1.2 MB | 35.7× |
| 1,000,000 | Python + ctypes | 15 | 52.91 ms | 46.98 ms | 5.12 ms | 47.90 ms / 53.27 ms / 53.52 ms | 1,399.6 | 18,901,311 | 18.9 MB | 1.1 MB | 34.8× |
| 5,000,000 | pure Python | 9 | 10.109 s | 9.857 s | 206.55 ms | 10.109 s / 9.964 s / 10.214 s | 36.6 | 494,617 | 26.2 MB | 8.3 MB | — |
| 5,000,000 | native C (CLI) | 9 | 270.95 ms | 246.07 ms | 25.26 ms | 296.23 ms / 277.76 ms / 257.17 ms | 1,366.7 | 18,453,400 | 2.8 MB | 1.2 MB | 37.3× |
| 5,000,000 | Python + ctypes | 9 | 331.38 ms | 277.99 ms | 47.94 ms | 281.53 ms / 367.25 ms / 283.21 ms | 1,117.5 | 15,088,375 | 18.9 MB | 1.1 MB | 30.5× |

## Operation: filter

| lines | implementation | n | median | min | stdev | round medians | MB/s (median) | lines/s (median) | peak RSS | growth | vs pure Python |
|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| 10,000 | pure Python | 15 | 13.80 ms | 12.78 ms | 1.85 ms | 14.26 ms / 13.35 ms / 13.80 ms | 53.5 | 724,594 | 20.3 MB | 2.4 MB | — |
| 10,000 | native C (CLI) | 15 | 453 µs | 405 µs | 51 µs | 466 µs / 483 µs / 428 µs | 1,630.1 | 22,079,783 | 2.5 MB | 0.9 MB | 30.5× |
| 10,000 | Python + ctypes | 15 | 492 µs | 432 µs | 64 µs | 563 µs / 490 µs / 468 µs | 1,500.2 | 20,319,669 | 18.6 MB | 0.8 MB | 28.0× |
| 100,000 | pure Python | 15 | 134.56 ms | 131.01 ms | 8.32 ms | 135.60 ms / 134.56 ms / 133.47 ms | 55.0 | 743,166 | 26.1 MB | 8.1 MB | — |
| 100,000 | native C (CLI) | 15 | 4.55 ms | 4.35 ms | 275 µs | 4.38 ms / 4.57 ms / 4.64 ms | 1,625.6 | 21,971,184 | 2.8 MB | 1.2 MB | 29.6× |
| 100,000 | Python + ctypes | 15 | 5.11 ms | 4.32 ms | 620 µs | 4.35 ms / 5.31 ms / 5.18 ms | 1,448.7 | 19,579,227 | 18.9 MB | 1.1 MB | 26.3× |
| 1,000,000 | pure Python | 15 | 1.804 s | 1.657 s | 150.51 ms | 1.744 s / 1.704 s / 1.829 s | 41.1 | 554,452 | 26.3 MB | 8.3 MB | — |
| 1,000,000 | native C (CLI) | 15 | 51.38 ms | 48.91 ms | 6.97 ms | 54.29 ms / 51.38 ms / 49.42 ms | 1,441.3 | 19,463,600 | 2.8 MB | 1.2 MB | 35.1× |
| 1,000,000 | Python + ctypes | 15 | 52.08 ms | 51.17 ms | 11.16 ms | 74.72 ms / 51.85 ms / 51.66 ms | 1,421.9 | 19,202,365 | 18.9 MB | 1.1 MB | 34.6× |
| 5,000,000 | pure Python | 9 | 9.431 s | 8.750 s | 389.08 ms | 9.438 s / 8.805 s / 9.431 s | 39.3 | 530,145 | 26.2 MB | 8.2 MB | — |
| 5,000,000 | native C (CLI) | 9 | 263.81 ms | 240.35 ms | 27.91 ms | 263.33 ms / 258.21 ms / 307.12 ms | 1,403.7 | 18,953,193 | 2.8 MB | 1.2 MB | 35.8× |
| 5,000,000 | Python + ctypes | 9 | 282.99 ms | 242.05 ms | 36.72 ms | 295.04 ms / 258.11 ms / 245.47 ms | 1,308.5 | 17,668,543 | 18.9 MB | 1.1 MB | 33.3× |

## Operation: search

| lines | implementation | n | median | min | stdev | round medians | MB/s (median) | lines/s (median) | peak RSS | growth | vs pure Python |
|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| 10,000 | pure Python | 15 | 19.75 ms | 15.03 ms | 2.37 ms | 15.34 ms / 19.89 ms / 20.25 ms | 37.4 | 506,289 | 20.3 MB | 2.4 MB | — |
| 10,000 | native C (CLI) | 15 | 709 µs | 625 µs | 120 µs | 709 µs / 706 µs / 923 µs | 1,040.7 | 14,096,618 | 2.5 MB | 0.9 MB | 27.8× |
| 10,000 | Python + ctypes | 15 | 977 µs | 620 µs | 219 µs | 696 µs / 1.16 ms / 977 µs | 755.3 | 10,230,629 | 18.7 MB | 0.8 MB | 20.2× |
| 100,000 | pure Python | 15 | 153.94 ms | 149.02 ms | 2.39 ms | 155.96 ms / 153.94 ms / 151.73 ms | 48.1 | 649,608 | 26.1 MB | 8.1 MB | — |
| 100,000 | native C (CLI) | 15 | 6.74 ms | 6.38 ms | 918 µs | 6.74 ms / 6.59 ms / 7.90 ms | 1,098.5 | 14,846,157 | 2.8 MB | 1.2 MB | 22.9× |
| 100,000 | Python + ctypes | 15 | 6.46 ms | 6.21 ms | 157 µs | 6.53 ms / 6.28 ms / 6.33 ms | 1,145.6 | 15,482,934 | 18.9 MB | 1.1 MB | 23.8× |
| 1,000,000 | pure Python | 15 | 2.165 s | 1.953 s | 173.80 ms | 2.086 s / 2.154 s / 2.321 s | 34.2 | 461,986 | 26.3 MB | 8.3 MB | — |
| 1,000,000 | native C (CLI) | 15 | 72.03 ms | 68.78 ms | 8.02 ms | 71.90 ms / 71.37 ms / 73.84 ms | 1,028.1 | 13,883,584 | 2.8 MB | 1.2 MB | 30.1× |
| 1,000,000 | Python + ctypes | 15 | 72.34 ms | 66.66 ms | 5.56 ms | 76.44 ms / 69.62 ms / 72.34 ms | 1,023.7 | 13,824,297 | 18.9 MB | 1.1 MB | 29.9× |
| 5,000,000 | pure Python | 9 | 11.083 s | 10.417 s | 636.40 ms | 10.934 s / 11.554 s / 11.083 s | 33.4 | 451,129 | 26.3 MB | 8.3 MB | — |
| 5,000,000 | native C (CLI) | 9 | 386.58 ms | 338.98 ms | 40.15 ms | 354.49 ms / 387.87 ms / 386.58 ms | 957.9 | 12,934,069 | 2.8 MB | 1.2 MB | 28.7× |
| 5,000,000 | Python + ctypes | 9 | 357.16 ms | 342.91 ms | 27.13 ms | 347.93 ms / 392.05 ms / 357.16 ms | 1,036.8 | 13,999,488 | 18.9 MB | 1.1 MB | 31.0× |

## Operation: summary

| lines | implementation | n | median | min | stdev | round medians | MB/s (median) | lines/s (median) | peak RSS | growth | vs pure Python |
|---:|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|
| 10,000 | pure Python | 15 | 15.90 ms | 15.05 ms | 1.60 ms | 18.33 ms / 15.31 ms / 15.59 ms | 46.4 | 628,919 | 20.4 MB | 2.4 MB | — |
| 10,000 | native C (CLI) | 15 | 690 µs | 596 µs | 97 µs | 679 µs / 863 µs / 673 µs | 1,069.9 | 14,492,103 | 2.5 MB | 1.0 MB | 23.0× |
| 10,000 | Python + ctypes | 15 | 1.09 ms | 626 µs | 274 µs | 1.24 ms / 1.15 ms / 666 µs | 677.1 | 9,171,266 | 18.6 MB | 0.8 MB | 14.6× |
| 100,000 | pure Python | 15 | 155.27 ms | 141.03 ms | 17.02 ms | 156.99 ms / 180.74 ms / 151.77 ms | 47.7 | 644,043 | 26.1 MB | 8.1 MB | — |
| 100,000 | native C (CLI) | 15 | 5.98 ms | 5.60 ms | 270 µs | 5.68 ms / 5.85 ms / 6.09 ms | 1,236.3 | 16,708,586 | 2.8 MB | 1.3 MB | 25.9× |
| 100,000 | Python + ctypes | 15 | 5.93 ms | 5.50 ms | 990 µs | 7.77 ms / 5.70 ms / 5.78 ms | 1,248.0 | 16,867,172 | 18.9 MB | 1.1 MB | 26.2× |
| 1,000,000 | pure Python | 15 | 2.001 s | 1.769 s | 208.90 ms | 2.021 s / 1.869 s / 2.015 s | 37.0 | 499,745 | 26.3 MB | 8.3 MB | — |
| 1,000,000 | native C (CLI) | 15 | 62.38 ms | 58.79 ms | 3.25 ms | 61.97 ms / 59.79 ms / 62.60 ms | 1,187.1 | 16,030,950 | 2.8 MB | 1.3 MB | 32.1× |
| 1,000,000 | Python + ctypes | 15 | 74.07 ms | 63.35 ms | 16.59 ms | 88.23 ms / 81.46 ms / 65.07 ms | 999.7 | 13,501,144 | 19.0 MB | 1.1 MB | 27.0× |
| 5,000,000 | pure Python | 9 | 9.718 s | 9.367 s | 721.73 ms | 9.588 s / 9.655 s / 10.339 s | 38.1 | 514,497 | 26.3 MB | 8.3 MB | — |
| 5,000,000 | native C (CLI) | 9 | 316.93 ms | 298.89 ms | 35.45 ms | 355.20 ms / 313.48 ms / 316.93 ms | 1,168.4 | 15,776,220 | 2.8 MB | 1.3 MB | 30.7× |
| 5,000,000 | Python + ctypes | 9 | 317.46 ms | 303.96 ms | 28.58 ms | 318.91 ms / 307.21 ms / 313.69 ms | 1,166.5 | 15,750,016 | 19.0 MB | 1.1 MB | 30.6× |

## Noisy cells (stdev > 10 % of median)

- 10,000 lines, analyze, native C (CLI): stdev 15% of median
- 10,000 lines, analyze, Python + ctypes: stdev 12% of median
- 10,000 lines, filter, pure Python: stdev 13% of median
- 10,000 lines, filter, native C (CLI): stdev 11% of median
- 10,000 lines, filter, Python + ctypes: stdev 13% of median
- 10,000 lines, search, pure Python: stdev 12% of median
- 10,000 lines, search, native C (CLI): stdev 17% of median
- 10,000 lines, search, Python + ctypes: stdev 22% of median
- 10,000 lines, summary, pure Python: stdev 10% of median
- 10,000 lines, summary, native C (CLI): stdev 14% of median
- 10,000 lines, summary, Python + ctypes: stdev 25% of median
- 100,000 lines, analyze, pure Python: stdev 13% of median
- 100,000 lines, analyze, Python + ctypes: stdev 23% of median
- 100,000 lines, filter, Python + ctypes: stdev 12% of median
- 100,000 lines, search, native C (CLI): stdev 14% of median
- 100,000 lines, summary, pure Python: stdev 11% of median
- 100,000 lines, summary, Python + ctypes: stdev 17% of median
- 1,000,000 lines, analyze, native C (CLI): stdev 23% of median
- 1,000,000 lines, filter, native C (CLI): stdev 14% of median
- 1,000,000 lines, filter, Python + ctypes: stdev 21% of median
- 1,000,000 lines, search, native C (CLI): stdev 11% of median
- 1,000,000 lines, summary, pure Python: stdev 10% of median
- 1,000,000 lines, summary, Python + ctypes: stdev 22% of median
- 5,000,000 lines, analyze, Python + ctypes: stdev 14% of median
- 5,000,000 lines, filter, native C (CLI): stdev 11% of median
- 5,000,000 lines, filter, Python + ctypes: stdev 13% of median
- 5,000,000 lines, search, native C (CLI): stdev 10% of median
- 5,000,000 lines, summary, native C (CLI): stdev 11% of median

## Reading these numbers

- *vs pure Python* is the ratio of median times on the same dataset and operation; it describes this machine and these datasets only.
- *peak RSS* is the process's peak resident set (VmHWM) including the interpreter for the Python implementations; *growth* is the peak minus the RSS before the first scan.
- Timings are for a warm page cache. Cold-disk performance was not measured.
- Native C and Python + ctypes run the same C scan code; their difference is the Python call path (ctypes call, result conversion) plus measurement noise. Compare it with the spread between round medians: where the two overlap, the data do not support a difference.

