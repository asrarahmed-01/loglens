/* ll_internal.h - private declarations shared by the LogLens sources. Not installed. */
#ifndef LL_INTERNAL_H
#define LL_INTERNAL_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#include "loglens.h"

#if defined(__GNUC__) || defined(__clang__)
#define LL_PRINTF(fmt_idx, arg_idx) __attribute__((format(printf, fmt_idx, arg_idx)))
#define LL_LIKELY(x) __builtin_expect(!!(x), 1)
#define LL_UNLIKELY(x) __builtin_expect(!!(x), 0)
#else
#define LL_PRINTF(fmt_idx, arg_idx)
#define LL_LIKELY(x) (x)
#define LL_UNLIKELY(x) (x)
#endif

/* ---- allocation wrappers (ll_alloc.c) --------------------------------- *
 * All library allocations go through these so that LL_TESTING builds can
 * count live allocations (leak check) and inject failures (OOM paths).   */
void *ll_malloc(size_t n);
void *ll_realloc(void *p, size_t n);
void ll_free(void *p);

/* Overflow-checked a*b and a+b. Return false on overflow (result unusable). */
bool ll_mul_size(size_t a, size_t b, size_t *out);
bool ll_add_size(size_t a, size_t b, size_t *out);

#ifdef LL_TESTING
extern long ll_test_live_allocs;     /* allocations not yet freed                     */
extern long ll_test_total_allocs;    /* allocation attempts since last reset          */
extern long ll_test_fail_countdown;  /* <0 disabled; the attempt that reaches 0 fails */
extern int ll_test_fail_sticky;      /* 1: all later attempts fail too; 0: only that one */
void ll_test_reset_alloc_counters(void);
/* Scan a buffer by feeding it to the scanner `piece` bytes at a time (chunk-boundary tests). */
ll_status ll_test_scan_chunked(const void *data, size_t len, size_t piece, const ll_options *opts,
                               const ll_query *query, ll_result **out);
#endif

/* ---- error detail (ll_error.c) ---------------------------------------- */
/* Records detail for ll_last_error() and returns `status` for tail-calls. */
ll_status ll_fail(ll_status status, const char *fmt, ...) LL_PRINTF(2, 3);

/* ---- arena (ll_alloc.c): stable-address bump allocator ---------------- */
typedef struct ll_arena_block ll_arena_block;
typedef struct ll_arena {
    ll_arena_block *head;
    size_t block_size;
} ll_arena;

void ll_arena_init(ll_arena *a, size_t block_size);
void *ll_arena_alloc(ll_arena *a, size_t n); /* NULL on failure; n == 0 allowed */
void ll_arena_destroy(ll_arena *a);

/* ---- monotonic clock (ll_error.c) ------------------------------------- */
uint64_t ll_now_ns(void);

/* ---- line parser (ll_parse.c) ------------------------------------------ */
typedef struct ll_parsed {
    int64_t ts_us;
    uint32_t level;
    const char *msg; /* points into the input line */
    size_t msg_len;
} ll_parsed;

#define LL_PARSE_OK (-1)
/* Parse one line (no trailing '\n'/'\r'). Returns LL_PARSE_OK, or the
 * LL_MAL_* reason the line is malformed. Never reads outside line[0..len). */
int ll_parse_line(const char *line, size_t len, ll_parsed *out);

/* Days since 1970-01-01 for a proleptic Gregorian date (exposed for tests). */
int64_t ll_days_from_civil(int64_t y, unsigned m, unsigned d);

/* ---- substring search (ll_search.c) ------------------------------------ */
/* needle_len == 0 always matches. */
bool ll_contains(const char *hay, size_t hay_len, const char *needle, size_t needle_len);
/* ASCII case-insensitive; `needle_lower` must already be ASCII-lowercased. */
bool ll_contains_ci(const char *hay, size_t hay_len, const char *needle_lower, size_t needle_len);
char ll_ascii_lower(char c);

/* ---- summary table (ll_summary.c) -------------------------------------- */
typedef struct ll_summary ll_summary;
ll_summary *ll_summary_create(uint32_t max_keys); /* NULL on OOM */
void ll_summary_free(ll_summary *s);
/* Normalise msg (digit runs -> '#', cap LL_PATTERN_MAX_LEN) and count it under `level`.
 * Returns LL_OK or LL_ERR_NOMEM. Untracked keys (table full) are counted, not an error. */
ll_status ll_summary_add(ll_summary *s, uint32_t level, const char *msg, size_t msg_len);
size_t ll_summary_normalize(const char *msg, size_t msg_len, char *out /* >= LL_PATTERN_MAX_LEN */);
uint64_t ll_summary_distinct(const ll_summary *s);
uint64_t ll_summary_untracked(const ll_summary *s);
/* Select the top `k` entries in deterministic order and copy them into freshly allocated
 * storage: *entries (array, k' <= k) and *strings (one block holding the NUL-terminated
 * patterns). Caller frees both with ll_free. */
ll_status ll_summary_top(const ll_summary *s, uint32_t k, ll_summary_entry **entries,
                         size_t *n_entries, char **strings);

#endif /* LL_INTERNAL_H */
