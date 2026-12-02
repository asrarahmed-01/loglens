/* ll_scan.c - streaming scanner, query evaluation, results and the public scan API.
 *
 * The scanner is a small state machine fed with arbitrary chunks of bytes.
 * Complete lines inside a chunk are parsed in place (zero copy). Only the partial
 * line at the end of a chunk is copied into a carry buffer, which never grows
 * beyond max_line_len. A line that exceeds max_line_len switches the scanner to
 * "discard until newline" mode so over-long lines cost no memory.
 */
#include <errno.h>
#include <stdio.h>
#include <string.h>
#include <sys/stat.h>

#include "ll_internal.h"

struct ll_result {
    ll_stats stats;
    ll_arena arena;           /* owns collected message bytes (stable addresses) */
    ll_record *records;
    size_t rec_count;
    size_t rec_cap;
    ll_summary_entry *summary;
    size_t summary_n;
    char *summary_strs;
};

typedef struct scanner {
    ll_result *res;
    ll_summary *summary; /* NULL when summary_top_k == 0 */
    uint32_t summary_top_k;

    uint64_t max_line_len;
    uint32_t level_mask;
    bool time_range;
    int64_t from_ts, to_ts;
    bool ci;
    const char *kw; /* borrowed (case-sensitive) or == kw_buf (case-insensitive) */
    size_t kw_len;
    char *kw_buf;
    uint64_t offset, max_results;
    uint64_t max_result_bytes, result_bytes;

    char *carry;
    size_t carry_len, carry_cap;
    bool discarding;
    ll_status err;
} scanner;

/* ------------------------------------------------------------------ results */

void ll_result_free(ll_result *r)
{
    if (r == NULL) {
        return;
    }
    ll_arena_destroy(&r->arena);
    ll_free(r->records);
    ll_free(r->summary);
    ll_free(r->summary_strs);
    ll_free(r);
}

static ll_result *result_create(void)
{
    ll_result *r = ll_malloc(sizeof *r);
    if (r == NULL) {
        return NULL;
    }
    memset(r, 0, sizeof *r);
    ll_arena_init(&r->arena, 64u * 1024u);
    return r;
}

/* ------------------------------------------------------------- setup/teardown */

static void scanner_cleanup(scanner *sc)
{
    ll_free(sc->carry);
    ll_free(sc->kw_buf);
    ll_summary_free(sc->summary);
    sc->carry = NULL;
    sc->kw_buf = NULL;
    sc->summary = NULL;
}

/* Validate arguments and build the scanner + result. On failure nothing is left allocated. */
static ll_status scanner_init(scanner *sc, const ll_options *opts, const ll_query *q, size_t *chunk)
{
    memset(sc, 0, sizeof *sc);

    uint64_t max_line = LL_DEFAULT_MAX_LINE_LEN;
    uint64_t chunk_size = LL_DEFAULT_CHUNK_SIZE;
    uint64_t budget = LL_DEFAULT_MAX_RESULT_BYTES;
    uint32_t top_k = 0;
    uint32_t max_keys = LL_DEFAULT_SUMMARY_MAX_KEYS;

    if (opts != NULL) {
        if (opts->max_line_len != 0) {
            max_line = opts->max_line_len;
        }
        if (opts->read_chunk_size != 0) {
            chunk_size = opts->read_chunk_size;
        }
        if (opts->max_result_bytes != 0) {
            budget = opts->max_result_bytes;
        }
        top_k = opts->summary_top_k;
        if (opts->summary_max_keys != 0) {
            max_keys = opts->summary_max_keys;
        }
        if (max_line > LL_MAX_LINE_LEN_LIMIT) {
            return ll_fail(LL_ERR_INVALID_ARG, "max_line_len %llu exceeds limit %u",
                           (unsigned long long)max_line, LL_MAX_LINE_LEN_LIMIT);
        }
        if (chunk_size < LL_MIN_CHUNK_SIZE || chunk_size > LL_MAX_CHUNK_SIZE) {
            return ll_fail(LL_ERR_INVALID_ARG, "read_chunk_size must be in [%u, %u]",
                           LL_MIN_CHUNK_SIZE, LL_MAX_CHUNK_SIZE);
        }
        if (budget > LL_MAX_RESULT_BYTES_LIMIT) {
            return ll_fail(LL_ERR_INVALID_ARG, "max_result_bytes exceeds limit %u",
                           LL_MAX_RESULT_BYTES_LIMIT);
        }
        if (top_k > LL_MAX_SUMMARY_TOP_K) {
            return ll_fail(LL_ERR_INVALID_ARG, "summary_top_k exceeds limit %u", LL_MAX_SUMMARY_TOP_K);
        }
        if (max_keys > LL_MAX_SUMMARY_MAX_KEYS) {
            return ll_fail(LL_ERR_INVALID_ARG, "summary_max_keys exceeds limit %u",
                           LL_MAX_SUMMARY_MAX_KEYS);
        }
    }

    sc->level_mask = LL_MASK_ALL;
    if (q != NULL) {
        if ((q->flags & ~LL_QF_KNOWN_MASK) != 0) {
            return ll_fail(LL_ERR_INVALID_ARG, "unknown query flags 0x%x", q->flags);
        }
        if ((q->level_mask & ~LL_MASK_ALL) != 0) {
            return ll_fail(LL_ERR_INVALID_ARG, "level_mask 0x%x has unknown bits", q->level_mask);
        }
        if (q->level_mask != 0) {
            sc->level_mask = q->level_mask;
        }
        if (q->keyword_len > LL_MAX_KEYWORD_LEN) {
            return ll_fail(LL_ERR_INVALID_ARG, "keyword longer than %u bytes", LL_MAX_KEYWORD_LEN);
        }
        if (q->keyword_len > 0 && q->keyword == NULL) {
            return ll_fail(LL_ERR_INVALID_ARG, "keyword is NULL but keyword_len is %llu",
                           (unsigned long long)q->keyword_len);
        }
        if (q->max_results > LL_MAX_RESULTS) {
            return ll_fail(LL_ERR_INVALID_ARG, "max_results exceeds limit %u", LL_MAX_RESULTS);
        }
        if ((q->flags & LL_QF_TIME_RANGE) != 0) {
            if (q->from_ts_us > q->to_ts_us) {
                return ll_fail(LL_ERR_INVALID_ARG, "from_ts_us is greater than to_ts_us");
            }
            sc->time_range = true;
            sc->from_ts = q->from_ts_us;
            sc->to_ts = q->to_ts_us;
        }
        sc->ci = (q->flags & LL_QF_CASE_INSENSITIVE) != 0;
        sc->kw = q->keyword;
        sc->kw_len = (size_t)q->keyword_len;
        sc->offset = q->offset;
        sc->max_results = q->max_results;
    }

    sc->max_line_len = max_line;
    sc->max_result_bytes = budget;
    sc->summary_top_k = top_k;
    *chunk = (size_t)chunk_size;

    if (sc->ci && sc->kw_len > 0) {
        sc->kw_buf = ll_malloc(sc->kw_len);
        if (sc->kw_buf == NULL) {
            return ll_fail(LL_ERR_NOMEM, "out of memory (keyword copy)");
        }
        for (size_t i = 0; i < sc->kw_len; i++) {
            sc->kw_buf[i] = ll_ascii_lower(sc->kw[i]);
        }
        sc->kw = sc->kw_buf;
    }
    if (top_k > 0) {
        sc->summary = ll_summary_create(max_keys);
        if (sc->summary == NULL) {
            scanner_cleanup(sc);
            return ll_fail(LL_ERR_NOMEM, "out of memory (summary table)");
        }
    }
    sc->res = result_create();
    if (sc->res == NULL) {
        scanner_cleanup(sc);
        return ll_fail(LL_ERR_NOMEM, "out of memory (result)");
    }
    return LL_OK;
}

/* --------------------------------------------------------------- line handling */

static void count_malformed(scanner *sc, unsigned reason)
{
    ll_stats *st = &sc->res->stats;
    st->total_lines++;
    st->malformed_lines++;
    st->malformed_by_reason[reason]++;
}

static ll_status collect(scanner *sc, const ll_parsed *p, uint64_t line_no)
{
    ll_result *r = sc->res;
    if (r->stats.result_budget_exhausted != 0) {
        return LL_OK; /* collection stopped for good so results stay a contiguous run */
    }
    if (sc->result_bytes + (uint64_t)p->msg_len + 1u > sc->max_result_bytes) {
        r->stats.result_budget_exhausted = 1;
        return LL_OK;
    }
    if (r->rec_count == r->rec_cap) {
        size_t new_cap = r->rec_cap == 0 ? 64u : r->rec_cap * 2u;
        if (new_cap > sc->max_results) {
            new_cap = (size_t)sc->max_results;
        }
        size_t bytes;
        if (!ll_mul_size(new_cap, sizeof(ll_record), &bytes)) {
            return LL_ERR_NOMEM;
        }
        ll_record *nr = ll_realloc(r->records, bytes);
        if (nr == NULL) {
            return LL_ERR_NOMEM;
        }
        r->records = nr;
        r->rec_cap = new_cap;
    }
    char *m = ll_arena_alloc(&r->arena, p->msg_len + 1u);
    if (m == NULL) {
        return LL_ERR_NOMEM;
    }
    memcpy(m, p->msg, p->msg_len);
    m[p->msg_len] = '\0';
    ll_record *rec = &r->records[r->rec_count++];
    rec->timestamp_us = p->ts_us;
    rec->line_number = line_no;
    rec->message = m;
    rec->message_len = p->msg_len;
    rec->level = p->level;
    rec->reserved = 0;
    sc->result_bytes += (uint64_t)p->msg_len + 1u;
    return LL_OK;
}

/* `line` excludes the '\n' terminator. */
static void process_line(scanner *sc, const char *line, size_t len)
{
    ll_stats *st = &sc->res->stats;

    if (LL_UNLIKELY((uint64_t)len > sc->max_line_len)) {
        count_malformed(sc, LL_MAL_TOO_LONG);
        return;
    }
    const uint64_t line_no = ++st->total_lines;
    if (len > 0 && line[len - 1] == '\r') {
        len--;
    }
    if (len == 0) {
        st->blank_lines++;
        return;
    }

    ll_parsed p;
    const int reason = ll_parse_line(line, len, &p);
    if (LL_UNLIKELY(reason != LL_PARSE_OK)) {
        st->malformed_lines++;
        st->malformed_by_reason[reason]++;
        return;
    }

    st->parsed_records++;
    st->level_counts[p.level]++;
    if (st->parsed_records == 1) {
        st->min_timestamp_us = p.ts_us;
        st->max_timestamp_us = p.ts_us;
    } else {
        if (p.ts_us < st->min_timestamp_us) {
            st->min_timestamp_us = p.ts_us;
        }
        if (p.ts_us > st->max_timestamp_us) {
            st->max_timestamp_us = p.ts_us;
        }
    }

    if ((sc->level_mask & (1u << p.level)) == 0) {
        return;
    }
    if (sc->time_range && (p.ts_us < sc->from_ts || p.ts_us > sc->to_ts)) {
        return;
    }
    if (sc->kw_len > 0) {
        const bool hit = sc->ci ? ll_contains_ci(p.msg, p.msg_len, sc->kw, sc->kw_len)
                                : ll_contains(p.msg, p.msg_len, sc->kw, sc->kw_len);
        if (!hit) {
            return;
        }
    }

    const uint64_t idx = st->matched_records++;
    if (sc->summary != NULL) {
        const ll_status s = ll_summary_add(sc->summary, p.level, p.msg, p.msg_len);
        if (s != LL_OK) {
            sc->err = s;
            return;
        }
    }
    if (idx >= sc->offset && (uint64_t)sc->res->rec_count < sc->max_results) {
        const ll_status s = collect(sc, &p, line_no);
        if (s != LL_OK) {
            sc->err = s;
        }
    }
}

static bool carry_append(scanner *sc, const char *data, size_t n)
{
    size_t need;
    if (!ll_add_size(sc->carry_len, n, &need)) {
        return false;
    }
    if (need > sc->carry_cap) {
        size_t cap = sc->carry_cap == 0 ? 4096u : sc->carry_cap;
        while (cap < need) {
            if (!ll_mul_size(cap, 2, &cap)) {
                return false;
            }
        }
        if (cap > sc->max_line_len) {
            cap = (size_t)sc->max_line_len; /* need <= max_line_len is guaranteed by callers */
        }
        char *nb = ll_realloc(sc->carry, cap);
        if (nb == NULL) {
            return false;
        }
        sc->carry = nb;
        sc->carry_cap = cap;
    }
    memcpy(sc->carry + sc->carry_len, data, n);
    sc->carry_len += n;
    return true;
}

/* Feed the next chunk of the input stream. Sets sc->err on allocation failure. */
static void scanner_feed(scanner *sc, const char *data, size_t len)
{
    size_t pos = 0;
    if (sc->err != LL_OK) {
        return;
    }

    if (sc->discarding) {
        const char *nl = memchr(data, '\n', len);
        if (nl == NULL) {
            return;
        }
        pos = (size_t)(nl - data) + 1u;
        sc->discarding = false;
    } else if (sc->carry_len > 0) {
        const char *nl = memchr(data, '\n', len);
        const size_t seg = nl != NULL ? (size_t)(nl - data) : len;
        if ((uint64_t)sc->carry_len + (uint64_t)seg > sc->max_line_len) {
            count_malformed(sc, LL_MAL_TOO_LONG);
            sc->carry_len = 0;
            if (nl == NULL) {
                sc->discarding = true;
                return;
            }
            pos = seg + 1u;
        } else {
            if (!carry_append(sc, data, seg)) {
                sc->err = LL_ERR_NOMEM;
                return;
            }
            if (nl == NULL) {
                return; /* line continues in the next chunk */
            }
            process_line(sc, sc->carry, sc->carry_len);
            sc->carry_len = 0;
            pos = seg + 1u;
        }
    }

    while (pos < len) {
        if (sc->err != LL_OK) {
            return;
        }
        const char *base = data + pos;
        const char *nl = memchr(base, '\n', len - pos);
        if (nl == NULL) {
            const size_t tail = len - pos;
            if ((uint64_t)tail > sc->max_line_len) {
                count_malformed(sc, LL_MAL_TOO_LONG);
                sc->discarding = true;
            } else if (!carry_append(sc, base, tail)) {
                sc->err = LL_ERR_NOMEM;
            }
            return;
        }
        process_line(sc, base, (size_t)(nl - base));
        pos = (size_t)(nl - data) + 1u;
    }
}

/* Flush the final unterminated line, build the summary, fill in the stats. */
static ll_status scanner_finish(scanner *sc)
{
    ll_result *r = sc->res;
    if (sc->err == LL_OK && !sc->discarding && sc->carry_len > 0) {
        process_line(sc, sc->carry, sc->carry_len);
        sc->carry_len = 0;
    }
    if (sc->err != LL_OK) {
        return ll_fail(sc->err, "out of memory while scanning");
    }
    if (sc->summary != NULL) {
        const ll_status s =
            ll_summary_top(sc->summary, sc->summary_top_k, &r->summary, &r->summary_n, &r->summary_strs);
        if (s != LL_OK) {
            return ll_fail(s, "out of memory (summary top-k)");
        }
        r->stats.summary_distinct = ll_summary_distinct(sc->summary);
        r->stats.summary_untracked = ll_summary_untracked(sc->summary);
    }
    return LL_OK;
}

/* -------------------------------------------------------------------- public */

/* Shared by ll_scan_buffer (piece == 0: one feed) and the test-only chunked variant. */
static ll_status scan_buffer_impl(const void *data, size_t len, size_t piece, const ll_options *opts,
                                  const ll_query *query, ll_result **out)
{
    if (out == NULL) {
        return ll_fail(LL_ERR_INVALID_ARG, "out is NULL");
    }
    *out = NULL;
    if (data == NULL && len > 0) {
        return ll_fail(LL_ERR_INVALID_ARG, "data is NULL but len is %zu", len);
    }
    const uint64_t t0 = ll_now_ns();

    scanner sc;
    size_t chunk;
    ll_status st = scanner_init(&sc, opts, query, &chunk);
    if (st != LL_OK) {
        return st;
    }
    if (piece == 0) {
        piece = len;
    }
    for (size_t off = 0; off < len && sc.err == LL_OK;) {
        const size_t n = (len - off < piece) ? (len - off) : piece;
        scanner_feed(&sc, (const char *)data + off, n);
        off += n;
    }
    sc.res->stats.bytes_scanned = len;
    st = scanner_finish(&sc);
    if (st != LL_OK) {
        ll_result_free(sc.res);
        scanner_cleanup(&sc);
        return st;
    }
    sc.res->stats.elapsed_ns = ll_now_ns() - t0;
    *out = sc.res;
    scanner_cleanup(&sc);
    return LL_OK;
}

ll_status ll_scan_buffer(const void *data, size_t len, const ll_options *opts, const ll_query *query,
                         ll_result **out)
{
    return scan_buffer_impl(data, len, 0, opts, query, out);
}

#ifdef LL_TESTING
ll_status ll_test_scan_chunked(const void *data, size_t len, size_t piece, const ll_options *opts,
                               const ll_query *query, ll_result **out)
{
    return scan_buffer_impl(data, len, piece, opts, query, out);
}
#endif

static ll_status status_from_errno(int e)
{
    switch (e) {
    case ENOENT:
    case ENOTDIR: return LL_ERR_NOT_FOUND;
    case EACCES:
    case EPERM: return LL_ERR_PERMISSION;
    case ENOMEM: return LL_ERR_NOMEM;
    case ENAMETOOLONG:
    case EINVAL: return LL_ERR_INVALID_ARG;
    default: return LL_ERR_IO;
    }
}

static void errno_text(int e, char *buf, size_t n)
{
    if (strerror_r(e, buf, n) != 0) {
        (void)snprintf(buf, n, "errno %d", e);
    }
}

ll_status ll_scan_file(const char *path, const ll_options *opts, const ll_query *query,
                       ll_result **out)
{
    if (out == NULL) {
        return ll_fail(LL_ERR_INVALID_ARG, "out is NULL");
    }
    *out = NULL;
    if (path == NULL) {
        return ll_fail(LL_ERR_INVALID_ARG, "path is NULL");
    }
    const uint64_t t0 = ll_now_ns();

    scanner sc;
    size_t chunk;
    ll_status st = scanner_init(&sc, opts, query, &chunk);
    if (st != LL_OK) {
        return st;
    }

    char msg[128];
    FILE *fp = fopen(path, "rb");
    if (fp == NULL) {
        const int e = errno;
        errno_text(e, msg, sizeof msg);
        st = ll_fail(status_from_errno(e), "cannot open '%.150s': %s", path, msg);
        goto fail_result;
    }
    struct stat sb;
    if (fstat(fileno(fp), &sb) == 0 && S_ISDIR(sb.st_mode)) {
        st = ll_fail(LL_ERR_INVALID_ARG, "'%.150s' is a directory", path);
        goto fail_file;
    }
    (void)setvbuf(fp, NULL, _IONBF, 0); /* we read big blocks ourselves; skip double buffering */

    char *buf = ll_malloc(chunk);
    if (buf == NULL) {
        st = ll_fail(LL_ERR_NOMEM, "out of memory (read buffer of %zu bytes)", chunk);
        goto fail_file;
    }
    uint64_t total = 0;
    for (;;) {
        const size_t n = fread(buf, 1, chunk, fp);
        if (n > 0) {
            total += n;
            scanner_feed(&sc, buf, n);
            if (sc.err != LL_OK) {
                break;
            }
        }
        if (n < chunk) {
            if (ferror(fp)) {
                const int e = errno;
                errno_text(e, msg, sizeof msg);
                ll_free(buf);
                st = ll_fail(LL_ERR_IO, "read error on '%.150s': %s", path, msg);
                goto fail_file;
            }
            break; /* EOF */
        }
    }
    ll_free(buf);
    (void)fclose(fp);
    sc.res->stats.bytes_scanned = total;
    st = scanner_finish(&sc);
    if (st != LL_OK) {
        goto fail_result;
    }
    sc.res->stats.elapsed_ns = ll_now_ns() - t0;
    *out = sc.res;
    scanner_cleanup(&sc);
    return LL_OK;

fail_file:
    (void)fclose(fp);
fail_result:
    ll_result_free(sc.res);
    scanner_cleanup(&sc);
    return st;
}

ll_status ll_result_get_stats(const ll_result *res, ll_stats *out)
{
    if (res == NULL || out == NULL) {
        return ll_fail(LL_ERR_INVALID_ARG, "result or out is NULL");
    }
    *out = res->stats;
    return LL_OK;
}

size_t ll_result_record_count(const ll_result *res)
{
    return res != NULL ? res->rec_count : 0;
}

ll_status ll_result_get_records(const ll_result *res, uint64_t start, uint64_t count,
                                ll_record *out, uint64_t *written)
{
    if (written != NULL) {
        *written = 0;
    }
    if (res == NULL || written == NULL) {
        return ll_fail(LL_ERR_INVALID_ARG, "result or written is NULL");
    }
    if (start > res->rec_count) {
        return ll_fail(LL_ERR_INVALID_ARG, "start %llu is past the %zu collected records",
                       (unsigned long long)start, res->rec_count);
    }
    const uint64_t avail = (uint64_t)res->rec_count - start;
    const uint64_t n = count < avail ? count : avail;
    if (n > 0) {
        if (out == NULL) {
            return ll_fail(LL_ERR_INVALID_ARG, "out is NULL");
        }
        memcpy(out, res->records + start, (size_t)n * sizeof(ll_record));
    }
    *written = n;
    return LL_OK;
}

size_t ll_result_summary_count(const ll_result *res)
{
    return res != NULL ? res->summary_n : 0;
}

ll_status ll_result_get_summary(const ll_result *res, uint64_t start, uint64_t count,
                                ll_summary_entry *out, uint64_t *written)
{
    if (written != NULL) {
        *written = 0;
    }
    if (res == NULL || written == NULL) {
        return ll_fail(LL_ERR_INVALID_ARG, "result or written is NULL");
    }
    if (start > res->summary_n) {
        return ll_fail(LL_ERR_INVALID_ARG, "start %llu is past the %zu summary entries",
                       (unsigned long long)start, res->summary_n);
    }
    const uint64_t avail = (uint64_t)res->summary_n - start;
    const uint64_t n = count < avail ? count : avail;
    if (n > 0) {
        if (out == NULL) {
            return ll_fail(LL_ERR_INVALID_ARG, "out is NULL");
        }
        memcpy(out, res->summary + start, (size_t)n * sizeof(ll_summary_entry));
    }
    *written = n;
    return LL_OK;
}
