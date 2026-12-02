/*
 * loglens.h - public C API of the LogLens log processing engine.
 *
 * Designed to be called from C and through Python ctypes:
 *   - opaque handle for results, plain-old-data structs, fixed-width integers
 *   - no callbacks, no varargs, no structs passed or returned by value
 *   - every fallible call returns an ll_status (0 = success, negative = error)
 *
 * ERROR-HANDLING CONVENTION
 *   1. Fallible functions return ll_status. LL_OK (0) is success; every error is negative.
 *   2. On failure all output parameters are set to NULL / zero and nothing is leaked.
 *   3. ll_last_error() returns a human readable detail string for the most recent
 *      failure *on the calling thread*. It is valid until the next LogLens call on
 *      that thread and must not be freed. ll_status_string() returns a static
 *      name for a status code.
 *   4. The library never calls exit()/abort() and never writes to stdout/stderr.
 *
 * MEMORY-OWNERSHIP RULES
 *   1. The library never frees caller memory. The caller never free()s library
 *      memory. Every opaque object has exactly one release function.
 *   2. ll_scan_file()/ll_scan_buffer() return an ll_result owned by the caller.
 *      Release it with ll_result_free() exactly once (NULL is accepted).
 *   3. Input pointers (path, data, keyword, option and query structs) are only
 *      borrowed for the duration of the call; the library copies what it keeps.
 *   4. `message` / `pattern` pointers inside ll_record / ll_summary_entry are
 *      BORROWED from the result: valid until ll_result_free(). They are always
 *      NUL-terminated and also length-prefixed; embedded NUL bytes are possible,
 *      so trust the length.
 *   5. A result is immutable after creation, so concurrent reads are safe.
 *      Separate scans share no mutable state (the only thread-local state is
 *      the error-detail buffer).
 */
#ifndef LOGLENS_H
#define LOGLENS_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

#if defined(__GNUC__) || defined(__clang__)
#define LL_API __attribute__((visibility("default")))
#else
#define LL_API
#endif

#define LL_ABI_VERSION 1u
#define LL_VERSION_STRING "1.0.0"

/* ---- status codes ---------------------------------------------------- */
typedef int32_t ll_status;
enum {
    LL_OK = 0,
    LL_ERR_INVALID_ARG = -1, /* NULL pointer, bad flag/limit, malformed argument      */
    LL_ERR_NOMEM = -2,       /* an allocation failed or a size computation overflowed */
    LL_ERR_IO = -3,          /* read error or unsupported file type                   */
    LL_ERR_NOT_FOUND = -4,   /* file does not exist                                   */
    LL_ERR_PERMISSION = -5,  /* file cannot be opened for reading                     */
    LL_ERR_LIMIT = -6,       /* reserved: a documented hard limit was exceeded        */
    LL_ERR_INTERNAL = -7     /* bug in the library; please report                     */
};

/* ---- severity levels ------------------------------------------------- */
#define LL_LEVEL_DEBUG 0u
#define LL_LEVEL_INFO 1u
#define LL_LEVEL_WARN 2u
#define LL_LEVEL_ERROR 3u
#define LL_LEVEL_COUNT 4u

#define LL_MASK_DEBUG (1u << LL_LEVEL_DEBUG)
#define LL_MASK_INFO (1u << LL_LEVEL_INFO)
#define LL_MASK_WARN (1u << LL_LEVEL_WARN)
#define LL_MASK_ERROR (1u << LL_LEVEL_ERROR)
#define LL_MASK_ALL 0xFu

/* ---- malformed-line reasons (index into ll_stats.malformed_by_reason) -- */
#define LL_MAL_TOO_LONG 0u
#define LL_MAL_BAD_TIMESTAMP 1u
#define LL_MAL_BAD_LEVEL 2u
#define LL_MAL_REASON_COUNT 3u

/* ---- query flags ----------------------------------------------------- */
#define LL_QF_CASE_INSENSITIVE 0x1u /* ASCII-only case folding for the keyword        */
#define LL_QF_TIME_RANGE 0x2u       /* honour from_ts_us / to_ts_us (inclusive)       */
#define LL_QF_KNOWN_MASK 0x3u

/* ---- limits and defaults (a zero in ll_options selects the default) --- */
#define LL_DEFAULT_MAX_LINE_LEN (64u * 1024u)
#define LL_MAX_LINE_LEN_LIMIT (16u * 1024u * 1024u)
#define LL_DEFAULT_CHUNK_SIZE (1u << 20)
#define LL_MIN_CHUNK_SIZE 4096u
#define LL_MAX_CHUNK_SIZE (64u * 1024u * 1024u)
#define LL_MAX_KEYWORD_LEN (1u << 20)
#define LL_MAX_RESULTS 1048576u
#define LL_DEFAULT_MAX_RESULT_BYTES (64u * 1024u * 1024u)
#define LL_MAX_RESULT_BYTES_LIMIT (1024u * 1024u * 1024u)
#define LL_MAX_SUMMARY_TOP_K 100u
#define LL_DEFAULT_SUMMARY_MAX_KEYS 100000u
#define LL_MAX_SUMMARY_MAX_KEYS 4000000u
#define LL_PATTERN_MAX_LEN 256u

/* ---- data structures (layout is part of the ABI; verified from Python) - */

/* Scan tuning. A zero-initialised struct (or a NULL pointer) selects defaults. */
typedef struct ll_options {
    uint64_t max_line_len;     /* longer lines are malformed (TOO_LONG); default 64 KiB     */
    uint64_t read_chunk_size;  /* bytes per read(); default 1 MiB                           */
    uint64_t max_result_bytes; /* budget for collected message bytes; default 64 MiB        */
    uint32_t summary_top_k;    /* >0: compute top-K message patterns of matched records     */
    uint32_t summary_max_keys; /* distinct-pattern cap for the summary; default 100000      */
} ll_options;

/* What to match. A zero-initialised struct (or NULL) matches every record and
 * collects nothing (count-only).  level_mask == 0 is treated as LL_MASK_ALL. */
typedef struct ll_query {
    uint32_t level_mask;   /* bit i set => records of level i match                       */
    uint32_t flags;        /* LL_QF_*                                                     */
    const char *keyword;   /* substring to look for in the message; NULL or empty = any    */
    uint64_t keyword_len;  /* length of keyword in bytes (NUL-safe)                       */
    int64_t from_ts_us;    /* inclusive lower bound, microseconds since epoch (TIME_RANGE) */
    int64_t to_ts_us;      /* inclusive upper bound (TIME_RANGE); must be >= from_ts_us    */
    uint64_t offset;       /* skip this many matching records before collecting           */
    uint64_t max_results;  /* collect at most this many matches (<= LL_MAX_RESULTS); 0 = count only */
} ll_query;

/* Statistics for one scan. Level counts / malformed counts cover the whole input
 * regardless of the query; matched_records reflects the query. */
typedef struct ll_stats {
    uint64_t bytes_scanned;
    uint64_t total_lines;      /* = parsed_records + malformed_lines + blank_lines          */
    uint64_t parsed_records;   /* = sum(level_counts)                                       */
    uint64_t malformed_lines;  /* = sum(malformed_by_reason)                                */
    uint64_t blank_lines;
    uint64_t matched_records;  /* parsed records satisfying the query                       */
    uint64_t level_counts[LL_LEVEL_COUNT];
    uint64_t malformed_by_reason[LL_MAL_REASON_COUNT];
    int64_t min_timestamp_us;  /* valid only if parsed_records > 0                          */
    int64_t max_timestamp_us;  /* valid only if parsed_records > 0                          */
    uint64_t summary_distinct; /* distinct (level, pattern) keys tracked                    */
    uint64_t summary_untracked;/* matched records whose key was not tracked (cap reached)   */
    uint64_t result_budget_exhausted; /* 1 if max_result_bytes stopped record collection    */
    uint64_t elapsed_ns;       /* monotonic time spent inside the scan                      */
} ll_stats;

/* One collected record. `message` is borrowed from the result (see rule 4). */
typedef struct ll_record {
    int64_t timestamp_us;
    uint64_t line_number; /* 1-based, counts every line including blank/malformed */
    const char *message;
    uint64_t message_len;
    uint32_t level;       /* LL_LEVEL_* */
    uint32_t reserved;
} ll_record;

/* One summary row: a normalised message pattern (digit runs -> '#') and its count. */
typedef struct ll_summary_entry {
    const char *pattern;  /* borrowed from the result */
    uint64_t pattern_len;
    uint64_t count;
    uint32_t level;
    uint32_t reserved;
} ll_summary_entry;

typedef struct ll_result ll_result; /* opaque */

/* ---- scanning -------------------------------------------------------- */

/* Stream-scan the file at `path` (NUL-terminated). Memory use is independent of
 * the file size: O(read_chunk_size + max_line_len + collected results + summary).
 * `opts` and `query` may be NULL. On success *out is a new result owned by the caller. */
LL_API ll_status ll_scan_file(const char *path, const ll_options *opts, const ll_query *query,
                              ll_result **out);

/* Same, over an in-memory buffer (`data` may be NULL only when len == 0). */
LL_API ll_status ll_scan_buffer(const void *data, size_t len, const ll_options *opts,
                                const ll_query *query, ll_result **out);

/* Release a result and everything borrowed from it. NULL is a no-op. */
LL_API void ll_result_free(ll_result *res);

/* ---- reading results ------------------------------------------------- */

LL_API ll_status ll_result_get_stats(const ll_result *res, ll_stats *out);
LL_API size_t ll_result_record_count(const ll_result *res);
/* Copy up to `count` records starting at `start` into out[]; *written receives
 * the number copied. start == record_count with count == 0 is valid. */
LL_API ll_status ll_result_get_records(const ll_result *res, uint64_t start, uint64_t count,
                                       ll_record *out, uint64_t *written);
LL_API size_t ll_result_summary_count(const ll_result *res);
LL_API ll_status ll_result_get_summary(const ll_result *res, uint64_t start, uint64_t count,
                                       ll_summary_entry *out, uint64_t *written);

/* ---- diagnostics ----------------------------------------------------- */

LL_API const char *ll_status_string(ll_status status);
LL_API const char *ll_last_error(void);
LL_API uint32_t ll_abi_version(void);
LL_API const char *ll_version_string(void);

/* Struct sizes as seen by the C compiler; the Python wrapper compares them with
 * its ctypes mirrors at import time to catch layout drift. */
LL_API size_t ll_sizeof_options(void);
LL_API size_t ll_sizeof_query(void);
LL_API size_t ll_sizeof_stats(void);
LL_API size_t ll_sizeof_record(void);
LL_API size_t ll_sizeof_summary_entry(void);

#ifdef __cplusplus
}
#endif

#endif /* LOGLENS_H */
