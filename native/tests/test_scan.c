/* test_scan.c - the scanner end to end: stats, queries, long lines, chunk boundaries, files,
 * API misuse, result budgets, allocation-failure injection and a fuzz test against a naive oracle. */
#include <errno.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

#include "ll_internal.h"
#include "ll_test.h"

/* ------------------------------------------------------------------ helpers */

static int64_t base_us(void) /* 2026-01-01T00:00:00Z */
{
    return ll_days_from_civil(2026, 1, 1) * 86400LL * 1000000LL;
}

static ll_stats stats_of(const ll_result *r)
{
    ll_stats st;
    memset(&st, 0, sizeof st);
    CHECK_EQ(ll_result_get_stats(r, &st), LL_OK);
    return st;
}

static ll_result *scan_ok(const char *s, const ll_options *o, const ll_query *q)
{
    ll_result *r = NULL;
    const ll_status st = ll_scan_buffer(s, strlen(s), o, q, &r);
    CHECK_EQ(st, LL_OK);
    CHECK(r != NULL);
    return r;
}

static bool get_record(const ll_result *r, size_t i, ll_record *out)
{
    uint64_t w = 0;
    const ll_status st = ll_result_get_records(r, i, 1, out, &w);
    return st == LL_OK && w == 1;
}

static bool results_equal(const ll_result *a, const ll_result *b)
{
    ll_stats sa = stats_of(a), sb = stats_of(b);
    sa.elapsed_ns = 0;
    sb.elapsed_ns = 0;
    if (memcmp(&sa, &sb, sizeof sa) != 0) {
        return false;
    }
    const size_t na = ll_result_record_count(a);
    if (na != ll_result_record_count(b)) {
        return false;
    }
    for (size_t i = 0; i < na; i++) {
        ll_record ra, rb;
        if (!get_record(a, i, &ra) || !get_record(b, i, &rb)) {
            return false;
        }
        if (ra.timestamp_us != rb.timestamp_us || ra.line_number != rb.line_number ||
            ra.level != rb.level || ra.message_len != rb.message_len ||
            memcmp(ra.message, rb.message, (size_t)ra.message_len) != 0) {
            return false;
        }
    }
    const size_t ns = ll_result_summary_count(a);
    if (ns != ll_result_summary_count(b)) {
        return false;
    }
    for (size_t i = 0; i < ns; i++) {
        ll_summary_entry ea, eb;
        uint64_t w;
        if (ll_result_get_summary(a, i, 1, &ea, &w) != LL_OK || ll_result_get_summary(b, i, 1, &eb, &w) != LL_OK) {
            return false;
        }
        if (ea.count != eb.count || ea.level != eb.level || ea.pattern_len != eb.pattern_len ||
            memcmp(ea.pattern, eb.pattern, (size_t)ea.pattern_len) != 0) {
            return false;
        }
    }
    return true;
}

static const char FX[] =
    "2026-01-01T00:00:00Z INFO  started\n"
    "2026-01-01T00:00:01.500Z DEBUG cache warm\n"
    "2026-01-01T00:00:02Z WARN  slow request took 1200ms\n"
    "2026-01-01T00:00:03Z ERROR Connection TIMEOUT to 10.0.0.1\n"
    "garbage line\n"
    "\n"
    "2026-01-01T00:00:04Z info lowercase level\n"
    "2026-01-01T00:00:05Z ERROR disk full\n"
    "2026-13-01T00:00:00Z INFO bad month\n"
    "2026-01-01T00:00:06Z INFO done\n";

/* ------------------------------------------------------------------- stats */

TEST(scan_fixture_stats)
{
    ll_result *r = scan_ok(FX, NULL, NULL);
    const ll_stats s = stats_of(r);
    CHECK_EQ(s.bytes_scanned, strlen(FX));
    CHECK_EQ(s.total_lines, 10);
    CHECK_EQ(s.parsed_records, 6);
    CHECK_EQ(s.malformed_lines, 3);
    CHECK_EQ(s.blank_lines, 1);
    CHECK_EQ(s.matched_records, 6);
    CHECK_EQ(s.level_counts[LL_LEVEL_DEBUG], 1);
    CHECK_EQ(s.level_counts[LL_LEVEL_INFO], 2);
    CHECK_EQ(s.level_counts[LL_LEVEL_WARN], 1);
    CHECK_EQ(s.level_counts[LL_LEVEL_ERROR], 2);
    CHECK_EQ(s.malformed_by_reason[LL_MAL_TOO_LONG], 0);
    CHECK_EQ(s.malformed_by_reason[LL_MAL_BAD_TIMESTAMP], 2);
    CHECK_EQ(s.malformed_by_reason[LL_MAL_BAD_LEVEL], 1);
    CHECK_EQ(s.min_timestamp_us, base_us());
    CHECK_EQ(s.max_timestamp_us, base_us() + 6000000);
    CHECK_EQ(ll_result_record_count(r), 0); /* count-only by default */
    ll_result_free(r);
}

TEST(scan_empty_and_degenerate_inputs)
{
    ll_result *r = NULL;
    CHECK_EQ(ll_scan_buffer(NULL, 0, NULL, NULL, &r), LL_OK);
    ll_stats s = stats_of(r);
    CHECK_EQ(s.total_lines, 0);
    CHECK_EQ(s.parsed_records, 0);
    ll_result_free(r);

    r = scan_ok("\n", NULL, NULL);
    s = stats_of(r);
    CHECK_EQ(s.total_lines, 1);
    CHECK_EQ(s.blank_lines, 1);
    ll_result_free(r);

    r = scan_ok("no newline at all", NULL, NULL);
    s = stats_of(r);
    CHECK_EQ(s.total_lines, 1);
    CHECK_EQ(s.malformed_lines, 1);
    ll_result_free(r);

    r = scan_ok("\n\n\n", NULL, NULL);
    CHECK_EQ(stats_of(r).blank_lines, 3);
    ll_result_free(r);
}

TEST(scan_crlf_cr_only_and_missing_final_newline)
{
    const char *data =
        "2026-01-01T00:00:00Z INFO one\r\n"
        "\r\n"
        "2026-01-01T00:00:01Z WARN two\r\n"
        "2026-01-01T00:00:02Z ERROR three"; /* no terminator */
    ll_query q = {0};
    q.max_results = 10;
    ll_result *r = scan_ok(data, NULL, &q);
    const ll_stats s = stats_of(r);
    CHECK_EQ(s.total_lines, 4);
    CHECK_EQ(s.parsed_records, 3);
    CHECK_EQ(s.blank_lines, 1);
    CHECK_EQ(s.malformed_lines, 0);
    ll_record rec;
    CHECK(get_record(r, 0, &rec));
    CHECK_BYTES(rec.message, rec.message_len, "one"); /* '\r' stripped */
    CHECK_EQ(rec.line_number, 1);
    CHECK(get_record(r, 2, &rec));
    CHECK_BYTES(rec.message, rec.message_len, "three");
    CHECK_EQ(rec.line_number, 4);
    ll_result_free(r);

    /* only ONE trailing '\r' is stripped; a second makes the message end in '\r' */
    r = scan_ok("2026-01-01T00:00:00Z INFO x\r\r\n", NULL, &q);
    CHECK(get_record(r, 0, &rec));
    CHECK_BYTES(rec.message, rec.message_len, "x\r");
    ll_result_free(r);

    /* whitespace-only line is malformed, not blank */
    r = scan_ok("   \n", NULL, NULL);
    CHECK_EQ(stats_of(r).blank_lines, 0);
    CHECK_EQ(stats_of(r).malformed_by_reason[LL_MAL_BAD_TIMESTAMP], 1);
    ll_result_free(r);
}

TEST(scan_records_may_be_out_of_order_min_max_still_correct)
{
    const char *data =
        "2026-01-01T00:00:10Z INFO b\n"
        "2026-01-01T00:00:05Z INFO a\n"
        "2026-01-01T00:00:30Z INFO c\n"
        "2026-01-01T00:00:20Z INFO d\n";
    ll_result *r = scan_ok(data, NULL, NULL);
    const ll_stats s = stats_of(r);
    CHECK_EQ(s.min_timestamp_us, base_us() + 5000000);
    CHECK_EQ(s.max_timestamp_us, base_us() + 30000000);
    ll_result_free(r);
}

/* ------------------------------------------------------------------ queries */

TEST(scan_filter_by_level_with_pagination)
{
    ll_query q = {0};
    q.level_mask = LL_MASK_ERROR;
    q.max_results = 10;
    ll_result *r = scan_ok(FX, NULL, &q);
    ll_stats s = stats_of(r);
    CHECK_EQ(s.matched_records, 2);
    CHECK_EQ(s.parsed_records, 6); /* level counts are query-independent */
    CHECK_EQ(ll_result_record_count(r), 2);
    ll_record rec;
    CHECK(get_record(r, 0, &rec));
    CHECK_EQ(rec.line_number, 4);
    CHECK_EQ(rec.level, LL_LEVEL_ERROR);
    CHECK_EQ(rec.timestamp_us, base_us() + 3000000);
    CHECK_BYTES(rec.message, rec.message_len, "Connection TIMEOUT to 10.0.0.1");
    CHECK(rec.message[rec.message_len] == '\0');
    CHECK(get_record(r, 1, &rec));
    CHECK_EQ(rec.line_number, 8);
    CHECK_BYTES(rec.message, rec.message_len, "disk full");
    ll_result_free(r);

    q.offset = 1;
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 2);
    CHECK_EQ(ll_result_record_count(r), 1);
    CHECK(get_record(r, 0, &rec));
    CHECK_EQ(rec.line_number, 8);
    ll_result_free(r);

    q.offset = 0;
    q.max_results = 1;
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 2); /* count is exact even when truncated */
    CHECK_EQ(ll_result_record_count(r), 1);
    ll_result_free(r);

    q.offset = 5;
    q.max_results = 10;
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 2);
    CHECK_EQ(ll_result_record_count(r), 0);
    ll_result_free(r);

    q.offset = 0;
    q.level_mask = LL_MASK_WARN | LL_MASK_ERROR;
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 3);
    ll_result_free(r);

    q.level_mask = 0; /* zero means "all levels" */
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 6);
    ll_result_free(r);
}

static uint64_t matches(const char *data, const char *kw, uint32_t flags, uint32_t mask)
{
    ll_query q = {0};
    q.keyword = kw;
    q.keyword_len = kw ? strlen(kw) : 0;
    q.flags = flags;
    q.level_mask = mask;
    ll_result *r = scan_ok(data, NULL, &q);
    const uint64_t m = stats_of(r).matched_records;
    ll_result_free(r);
    return m;
}

TEST(scan_keyword_search)
{
    CHECK_EQ(matches(FX, "TIMEOUT", 0, 0), 1);
    CHECK_EQ(matches(FX, "timeout", 0, 0), 0);                          /* case-sensitive by default */
    CHECK_EQ(matches(FX, "timeout", LL_QF_CASE_INSENSITIVE, 0), 1);
    CHECK_EQ(matches(FX, "TiMeOuT", LL_QF_CASE_INSENSITIVE, 0), 1);
    CHECK_EQ(matches(FX, "started", 0, 0), 1);
    CHECK_EQ(matches(FX, "10.0.0.1", 0, 0), 1);
    CHECK_EQ(matches(FX, "", 0, 0), 6);                                 /* empty keyword = no filter */
    CHECK_EQ(matches(FX, NULL, 0, 0), 6);
    CHECK_EQ(matches(FX, "nothing like this", 0, 0), 0);
    /* keyword is matched against the message only, never the timestamp or level token */
    CHECK_EQ(matches(FX, "INFO", 0, 0), 0);
    CHECK_EQ(matches(FX, "ERROR", 0, 0), 0);
    CHECK_EQ(matches(FX, "2026", 0, 0), 0);
    CHECK_EQ(matches(FX, "00:00:0", 0, 0), 0);
    /* malformed lines never match, even though their text contains the keyword */
    CHECK_EQ(matches(FX, "lowercase", 0, 0), 0);
    CHECK_EQ(matches(FX, "garbage", 0, 0), 0);
    /* keyword combined with a level filter */
    CHECK_EQ(matches(FX, "o", LL_QF_CASE_INSENSITIVE, LL_MASK_ERROR), 1);   /* only "Connection TIMEOUT.." */
    CHECK_EQ(matches(FX, "request", 0, LL_MASK_ERROR), 0);
    CHECK_EQ(matches(FX, "request", 0, LL_MASK_WARN), 1);
}

TEST(scan_keyword_with_embedded_nul)
{
    const char data[] = "2026-01-01T00:00:00Z INFO ab\0cd\n2026-01-01T00:00:01Z INFO abcd\n";
    ll_query q = {0};
    q.keyword = "b\0c";
    q.keyword_len = 3;
    ll_result *r = NULL;
    CHECK_EQ(ll_scan_buffer(data, sizeof data - 1, NULL, &q, &r), LL_OK);
    CHECK_EQ(stats_of(r).matched_records, 1);
    ll_result_free(r);
}

TEST(scan_time_range_is_inclusive)
{
    ll_query q = {0};
    q.flags = LL_QF_TIME_RANGE;
    q.from_ts_us = base_us() + 2000000;
    q.to_ts_us = base_us() + 4000000;
    ll_result *r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 2); /* lines at :02 and :03; the :04 line is malformed */
    ll_result_free(r);

    q.to_ts_us = q.from_ts_us; /* single instant */
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 1);
    ll_result_free(r);

    q.from_ts_us = q.to_ts_us = base_us() + 1500000; /* fractional timestamp */
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 1);
    ll_result_free(r);

    q.from_ts_us = q.to_ts_us = base_us() + 1500001;
    r = scan_ok(FX, NULL, &q);
    CHECK_EQ(stats_of(r).matched_records, 0);
    ll_result_free(r);
}

TEST(scan_summary_top_patterns)
{
    ll_options o = {0};
    o.summary_top_k = 3;
    ll_query q = {0};
    q.level_mask = LL_MASK_WARN | LL_MASK_ERROR;
    ll_result *r = scan_ok(FX, &o, &q);
    CHECK_EQ(ll_result_summary_count(r), 3);
    ll_summary_entry e[3];
    uint64_t w = 0;
    CHECK_EQ(ll_result_get_summary(r, 0, 3, e, &w), LL_OK);
    CHECK_EQ(w, 3);
    if (w == 3) {
        /* all counts are 1: ERROR before WARN, then pattern bytes ascending ('C' < 'd') */
        CHECK_EQ(e[0].level, LL_LEVEL_ERROR);
        CHECK_BYTES(e[0].pattern, e[0].pattern_len, "Connection TIMEOUT to #.#.#.#");
        CHECK_EQ(e[1].level, LL_LEVEL_ERROR);
        CHECK_BYTES(e[1].pattern, e[1].pattern_len, "disk full");
        CHECK_EQ(e[2].level, LL_LEVEL_WARN);
        CHECK_BYTES(e[2].pattern, e[2].pattern_len, "slow request took #ms");
    }
    CHECK_EQ(stats_of(r).summary_distinct, 3);
    CHECK_EQ(stats_of(r).summary_untracked, 0);
    ll_result_free(r);
}

TEST(scan_summary_key_cap)
{
    ll_options o = {0};
    o.summary_top_k = 10;
    o.summary_max_keys = 2;
    const char *data =
        "2026-01-01T00:00:00Z ERROR aaa\n2026-01-01T00:00:00Z ERROR bbb\n"
        "2026-01-01T00:00:00Z ERROR ccc\n2026-01-01T00:00:00Z ERROR aaa\n";
    ll_result *r = scan_ok(data, &o, NULL);
    const ll_stats s = stats_of(r);
    CHECK_EQ(s.summary_distinct, 2);
    CHECK_EQ(s.summary_untracked, 1);
    CHECK_EQ(ll_result_summary_count(r), 2);
    ll_result_free(r);
}

/* -------------------------------------------------------------- long lines */

static void fill_line(char *dst, size_t total_len, char fill)
{
    static const char prefix[] = "2026-01-01T00:00:00Z INFO "; /* 26 chars */
    const size_t pl = sizeof prefix - 1;
    memcpy(dst, prefix, pl);
    memset(dst + pl, fill, total_len - pl);
}

TEST(scan_long_lines_are_skipped_without_buffering)
{
    ll_options o = {0};
    o.max_line_len = 50;
    ll_query q = {0};
    q.max_results = 100;

    char l50[51], l51[52], huge[5001];
    fill_line(l50, 50, 'm');
    l50[50] = '\0';
    fill_line(l51, 51, 'n');
    l51[51] = '\0';
    fill_line(huge, 5000, 'h');
    huge[5000] = '\0';

    char data[8192];
    const int n = snprintf(data, sizeof data, "%s\n%s\n%s\n%s\n%s\n%s", l50, l51, l50, huge, l50, l51);
    CHECK(n > 0 && (size_t)n < sizeof data);

    ll_result *r = NULL;
    CHECK_EQ(ll_scan_buffer(data, (size_t)n, &o, &q, &r), LL_OK);
    const ll_stats s = stats_of(r);
    CHECK_EQ(s.total_lines, 6);
    CHECK_EQ(s.parsed_records, 3);
    CHECK_EQ(s.malformed_by_reason[LL_MAL_TOO_LONG], 3); /* l51, huge, final unterminated l51 */
    CHECK_EQ(s.malformed_lines, 3);
    ll_record rec;
    CHECK_EQ(ll_result_record_count(r), 3);
    CHECK(get_record(r, 0, &rec));
    CHECK_EQ(rec.line_number, 1);
    CHECK(get_record(r, 1, &rec));
    CHECK_EQ(rec.line_number, 3);
    CHECK(get_record(r, 2, &rec));
    CHECK_EQ(rec.line_number, 5);
    CHECK_EQ(rec.message_len, 24);
    ll_result_free(r);
}

TEST(scan_line_length_limit_counts_the_carriage_return)
{
    ll_options o = {0};
    o.max_line_len = 50;
    char l49[50], l50[51];
    fill_line(l49, 49, 'a');
    l49[49] = '\0';
    fill_line(l50, 50, 'b');
    l50[50] = '\0';
    char data[256];
    const int n = snprintf(data, sizeof data, "%s\r\n%s\r\n", l49, l50); /* 49+CR = 50 ok; 50+CR = 51 too long */
    ll_result *r = NULL;
    CHECK_EQ(ll_scan_buffer(data, (size_t)n, &o, NULL, &r), LL_OK);
    CHECK_EQ(stats_of(r).parsed_records, 1);
    CHECK_EQ(stats_of(r).malformed_by_reason[LL_MAL_TOO_LONG], 1);
    ll_result_free(r);
}

/* ----------------------------------------- chunk-boundary invariance property */

static char *build_mixed_data(size_t *out_len, uint32_t seed, size_t max_line)
{
    ll_rng rng = {0x1234567ULL + seed * 7919ULL};
    size_t cap = 64 * 1024, n = 0;
    char *buf = malloc(cap);
    char line[600];
    for (int i = 0; i < 400; i++) {
        size_t ln = 0;
        const unsigned kind = ll_rng_below(&rng, 12);
        static const char *lv[] = {"DEBUG", "INFO", "WARN", "ERROR"};
        if (kind < 7) {
            /* Draw in a fixed order: C leaves the evaluation order of function arguments unspecified, and GCC and
             * Clang differ, which would make the generated input (and this test) compiler-dependent. */
            const unsigned day = 1 + ll_rng_below(&rng, 28);
            const unsigned minute = ll_rng_below(&rng, 60);
            const unsigned second = ll_rng_below(&rng, 60);
            const unsigned millis = ll_rng_below(&rng, 1000);
            const char *level = lv[ll_rng_below(&rng, 4)];
            const unsigned msg_id = ll_rng_below(&rng, 10000);
            const unsigned number = ll_rng_below(&rng, 99);
            ln = (size_t)snprintf(line, sizeof line, "2026-01-%02uT00:%02u:%02u.%03uZ %s  msg %u number %u", day, minute,
                                  second, millis, level, msg_id, number);
        } else if (kind == 7) {
            ln = max_line; /* exactly at the limit: still valid */
            fill_line(line, ln, 'q');
        } else if (kind == 8) {
            ln = max_line + 1; /* one over: TOO_LONG */
            fill_line(line, ln, 'q');
        } else if (kind == 9) {
            ln = (size_t)snprintf(line, sizeof line, "garbage %u", ll_rng_below(&rng, 1000));
        } else if (kind == 10) {
            ln = 0; /* blank */
        } else {
            ln = (size_t)snprintf(line, sizeof line, "2026-01-01T00:00:00Z info bad level");
        }
        if (n + ln + 3 > cap) {
            cap *= 2;
            buf = realloc(buf, cap);
        }
        memcpy(buf + n, line, ln);
        n += ln;
        if (ll_rng_below(&rng, 4) == 0) {
            buf[n++] = '\r';
        }
        buf[n++] = '\n';
    }
    n--; /* drop the final '\n': the last line is unterminated */
    *out_len = n;
    return buf;
}

TEST(scan_is_invariant_to_chunk_boundaries)
{
    const size_t max_line = 80;
    ll_options o = {0};
    o.max_line_len = max_line;
    o.summary_top_k = 5;
    ll_query q = {0};
    q.level_mask = LL_MASK_WARN | LL_MASK_ERROR | LL_MASK_INFO;
    q.keyword = "NUM";
    q.keyword_len = 3;
    q.flags = LL_QF_CASE_INSENSITIVE;
    q.max_results = 1000;

    static const size_t pieces[] = {1, 2, 3, 5, 7, 13, 64, 79, 80, 81, 82, 100, 1000};
    for (uint32_t seed = 0; seed < 3; seed++) {
        size_t len;
        char *data = build_mixed_data(&len, seed, max_line);
        ll_result *whole = NULL;
        CHECK_EQ(ll_scan_buffer(data, len, &o, &q, &whole), LL_OK);
        CHECK(stats_of(whole).matched_records > 10); /* the dataset is meaningful */
        CHECK(stats_of(whole).malformed_by_reason[LL_MAL_TOO_LONG] > 5);
        for (size_t i = 0; i < sizeof pieces / sizeof pieces[0]; i++) {
            ll_result *chunked = NULL;
            CHECK_EQ(ll_test_scan_chunked(data, len, pieces[i], &o, &q, &chunked), LL_OK);
            if (!results_equal(whole, chunked)) {
                fprintf(stderr, "  chunked scan differs: seed=%u piece=%zu\n", seed, pieces[i]);
                FAIL("chunked != whole");
            }
            ll_result_free(chunked);
        }
        ll_result_free(whole);
        free(data);
    }
}

/* ------------------------------------------------- fuzz against a naive oracle */

typedef struct oracle {
    uint64_t total, parsed, malformed, blank, matched;
    uint64_t levels[4], mal[3];
    int64_t min_ts, max_ts;
    uint64_t *match_line; /* line numbers of matches, in order */
    size_t nmatch, cap;
} oracle;

static void oracle_run(const char *d, size_t n, uint64_t max_line, const ll_query *q, oracle *o)
{
    memset(o, 0, sizeof *o);
    char lowkw[64];
    const size_t kl = (size_t)q->keyword_len;
    for (size_t i = 0; i < kl; i++) {
        lowkw[i] = ll_ascii_lower(q->keyword[i]);
    }
    const uint32_t mask = q->level_mask ? q->level_mask : LL_MASK_ALL;
    size_t start = 0;
    while (start < n) {
        size_t end = start;
        while (end < n && d[end] != '\n') {
            end++;
        }
        size_t len = end - start;
        const char *line = d + start;
        start = end + 1;
        o->total++;
        if (len > max_line) {
            o->malformed++;
            o->mal[LL_MAL_TOO_LONG]++;
            continue;
        }
        if (len > 0 && line[len - 1] == '\r') {
            len--;
        }
        if (len == 0) {
            o->blank++;
            continue;
        }
        ll_parsed p;
        const int rc = ll_parse_line(line, len, &p);
        if (rc != LL_PARSE_OK) {
            o->malformed++;
            o->mal[rc]++;
            continue;
        }
        o->parsed++;
        o->levels[p.level]++;
        if (o->parsed == 1 || p.ts_us < o->min_ts) {
            o->min_ts = p.ts_us;
        }
        if (o->parsed == 1 || p.ts_us > o->max_ts) {
            o->max_ts = p.ts_us;
        }
        if ((mask & (1u << p.level)) == 0) {
            continue;
        }
        if ((q->flags & LL_QF_TIME_RANGE) && (p.ts_us < q->from_ts_us || p.ts_us > q->to_ts_us)) {
            continue;
        }
        if (kl > 0) {
            const bool hit = (q->flags & LL_QF_CASE_INSENSITIVE) ? ll_contains_ci(p.msg, p.msg_len, lowkw, kl)
                                                                : ll_contains(p.msg, p.msg_len, q->keyword, kl);
            if (!hit) {
                continue;
            }
        }
        o->matched++;
        if (o->nmatch == o->cap) {
            o->cap = o->cap ? o->cap * 2 : 64;
            o->match_line = realloc(o->match_line, o->cap * sizeof *o->match_line);
        }
        o->match_line[o->nmatch++] = o->total;
    }
}

static size_t gen_line(ll_rng *r, char *out)
{
    static const char *lv[] = {"DEBUG", "INFO", "WARN", "ERROR"};
    static const char msgchars[] = "abcXYZ 0123456789-._=:";
    char tmp[700];
    size_t n = 0;
    const unsigned kind = ll_rng_below(r, 12);
    if (kind < 8 || kind == 9) { /* valid, or valid-then-mutated */
        /* fixed draw order: argument evaluation order is unspecified in C (see the note in the 400-line generator) */
        const unsigned mon = 1 + ll_rng_below(r, 12);
        const unsigned day = 1 + ll_rng_below(r, 28);
        const unsigned hour = ll_rng_below(r, 24);
        const unsigned min = ll_rng_below(r, 60);
        const unsigned sec = ll_rng_below(r, 60);
        n = (size_t)snprintf(tmp, sizeof tmp, "2026-%02u-%02uT%02u:%02u:%02u", mon, day, hour, min, sec);
        if (ll_rng_below(r, 3) == 0) {
            tmp[n++] = '.';
            const unsigned nd = 1 + ll_rng_below(r, 9);
            for (unsigned i = 0; i < nd; i++) {
                tmp[n++] = (char)('0' + ll_rng_below(r, 10));
            }
        }
        tmp[n++] = 'Z';
        for (unsigned i = 0, k = 1 + ll_rng_below(r, 3); i < k; i++) {
            tmp[n++] = ' ';
        }
        const char *l = lv[ll_rng_below(r, 4)];
        memcpy(tmp + n, l, strlen(l));
        n += strlen(l);
        if (ll_rng_below(r, 5) != 0) {
            for (unsigned i = 0, k = 1 + ll_rng_below(r, 2); i < k; i++) {
                tmp[n++] = ' ';
            }
            const unsigned ml = ll_rng_below(r, 40);
            for (unsigned i = 0; i < ml; i++) {
                const unsigned c = ll_rng_below(r, 40);
                tmp[n++] = c == 0 ? '\0' : c == 1 ? (char)0xff : msgchars[c % (sizeof msgchars - 1)];
            }
        }
        if (kind == 9 && n > 0) { /* mutate */
            switch (ll_rng_below(r, 4)) {
            case 0: {
                const size_t at = ll_rng_below(r, (uint32_t)n); /* index first, then value: unsequenced otherwise */
                tmp[at] = (char)ll_rng_below(r, 256);
                break;
            }
            case 1: n = ll_rng_below(r, (uint32_t)n + 1); break;                       /* truncate */
            case 2: {                                                                   /* delete a byte */
                const size_t at = ll_rng_below(r, (uint32_t)n);
                memmove(tmp + at, tmp + at + 1, n - at - 1);
                n--;
                break;
            }
            default: {                                                                  /* insert a byte */
                const size_t at = ll_rng_below(r, (uint32_t)n + 1);
                memmove(tmp + at + 1, tmp + at, n - at);
                tmp[at] = (char)ll_rng_below(r, 256);
                n++;
            }
            }
        }
    } else if (kind == 8) { /* garbage; may contain stray CR or even LF (it just splits the line) */
        n = ll_rng_below(r, 60);
        for (size_t i = 0; i < n; i++) {
            tmp[i] = (char)ll_rng_below(r, 256);
        }
    } else if (kind == 10) { /* long */
        n = 100 + ll_rng_below(r, 400);
        fill_line(tmp, n, 'L');
    } else { /* empty */
        n = 0;
    }
    memcpy(out, tmp, n);
    return n;
}

TEST(scan_matches_naive_oracle_on_random_input)
{
    ll_rng rng = {0xC0FFEE1234ULL};
    const int iters = ll_t_quick ? 150 : 2500;
    for (int it = 0; it < iters; it++) {
        char *data = malloc(120 * 700);
        size_t n = 0;
        const unsigned lines = ll_rng_below(&rng, 120);
        for (unsigned i = 0; i < lines; i++) {
            n += gen_line(&rng, data + n);
            if (ll_rng_below(&rng, 4) == 0) {
                data[n++] = '\r';
            }
            if (i + 1 < lines || ll_rng_below(&rng, 2) == 0) {
                data[n++] = '\n';
            }
        }

        ll_options o = {0};
        o.max_line_len = 40 + ll_rng_below(&rng, 260);
        o.summary_top_k = ll_rng_below(&rng, 4) == 0 ? 3 : 0;
        ll_query q = {0};
        q.level_mask = ll_rng_below(&rng, 16);
        char kw[4] = {0};
        q.keyword_len = ll_rng_below(&rng, 4);
        for (size_t i = 0; i < q.keyword_len; i++) {
            kw[i] = "abE1 "[ll_rng_below(&rng, 5)];
        }
        q.keyword = q.keyword_len ? kw : NULL;
        if (ll_rng_below(&rng, 2) == 0) {
            q.flags |= LL_QF_CASE_INSENSITIVE;
        }
        if (ll_rng_below(&rng, 4) == 0) {
            q.flags |= LL_QF_TIME_RANGE;
            const int64_t a = base_us() + (int64_t)ll_rng_below(&rng, 90) * 86400LL * 1000000LL;
            q.from_ts_us = a;
            q.to_ts_us = a + (int64_t)ll_rng_below(&rng, 60) * 86400LL * 1000000LL;
        }
        q.offset = ll_rng_below(&rng, 3) == 0 ? ll_rng_below(&rng, 6) : 0;
        q.max_results = ll_rng_below(&rng, 4) == 0 ? ll_rng_below(&rng, 5) : 1000;

        oracle o_;
        oracle_run(data, n, o.max_line_len, &q, &o_);

        ll_result *r = NULL;
        const size_t piece = 1 + ll_rng_below(&rng, 200);
        const ll_status st = ll_test_scan_chunked(data, n, piece, &o, &q, &r);
        CHECK_EQ(st, LL_OK);
        if (st == LL_OK) {
            const ll_stats s = stats_of(r);
            CHECK_EQ(s.total_lines, o_.total);
            CHECK_EQ(s.parsed_records, o_.parsed);
            CHECK_EQ(s.malformed_lines, o_.malformed);
            CHECK_EQ(s.blank_lines, o_.blank);
            CHECK_EQ(s.matched_records, o_.matched);
            CHECK_EQ(s.total_lines, s.parsed_records + s.malformed_lines + s.blank_lines);
            uint64_t lvsum = 0, mlsum = 0;
            for (unsigned i = 0; i < 4; i++) {
                CHECK_EQ(s.level_counts[i], o_.levels[i]);
                lvsum += s.level_counts[i];
            }
            for (unsigned i = 0; i < 3; i++) {
                CHECK_EQ(s.malformed_by_reason[i], o_.mal[i]);
                mlsum += s.malformed_by_reason[i];
            }
            CHECK_EQ(lvsum, s.parsed_records);
            CHECK_EQ(mlsum, s.malformed_lines);
            if (o_.parsed > 0) {
                CHECK_EQ(s.min_timestamp_us, o_.min_ts);
                CHECK_EQ(s.max_timestamp_us, o_.max_ts);
            }
            /* collected records are exactly the window [offset, offset+max_results) of the matches */
            size_t expect = 0;
            if (o_.nmatch > q.offset) {
                expect = o_.nmatch - (size_t)q.offset;
            }
            if (expect > q.max_results) {
                expect = (size_t)q.max_results;
            }
            CHECK_EQ(ll_result_record_count(r), expect);
            uint64_t prev = 0;
            for (size_t i = 0; i < expect && i < ll_result_record_count(r); i++) {
                ll_record rec;
                CHECK(get_record(r, i, &rec));
                CHECK_EQ(rec.line_number, o_.match_line[q.offset + i]);
                CHECK(rec.line_number > prev);
                prev = rec.line_number;
                CHECK(rec.message[rec.message_len] == '\0');
                CHECK(rec.level < 4);
            }
            /* and a one-shot scan agrees with the chunked one */
            ll_result *whole = NULL;
            CHECK_EQ(ll_scan_buffer(data, n, &o, &q, &whole), LL_OK);
            CHECK(results_equal(whole, r));
            ll_result_free(whole);
        }
        ll_result_free(r);
        free(o_.match_line);
        free(data);
    }
}

/* ------------------------------------------------------------------- files */

static char *write_temp(const char *content, size_t len)
{
    char *path = strdup("/tmp/loglens_test_XXXXXX");
    const int fd = mkstemp(path);
    if (fd < 0) {
        free(path);
        return NULL;
    }
    size_t off = 0;
    while (off < len) {
        const ssize_t w = write(fd, content + off, len - off);
        if (w <= 0) {
            break;
        }
        off += (size_t)w;
    }
    close(fd);
    return path;
}

TEST(scan_file_equals_scan_buffer_for_any_read_chunk_size)
{
    /* ~350 KB so that lines straddle many 4 KiB read boundaries */
    size_t len = 0;
    char *data = malloc(512 * 1024);
    for (int i = 0; i < 1000; i++) {
        memcpy(data + len, FX, strlen(FX));
        len += strlen(FX);
    }
    char *path = write_temp(data, len);
    CHECK(path != NULL);
    if (path == NULL) {
        free(data);
        return;
    }
    ll_options o = {0};
    o.summary_top_k = 4;
    o.max_result_bytes = 0;
    ll_query q = {0};
    q.level_mask = LL_MASK_ERROR | LL_MASK_WARN;
    q.max_results = 50;
    q.offset = 7;

    ll_result *ref = NULL;
    CHECK_EQ(ll_scan_buffer(data, len, &o, &q, &ref), LL_OK);
    CHECK_EQ(stats_of(ref).parsed_records, 6000);
    CHECK_EQ(stats_of(ref).matched_records, 3000);

    static const uint64_t chunks[] = {0, 4096, 4097, 5000, 65536, 1u << 20};
    for (size_t i = 0; i < sizeof chunks / sizeof chunks[0]; i++) {
        o.read_chunk_size = chunks[i];
        ll_result *f = NULL;
        CHECK_EQ(ll_scan_file(path, &o, &q, &f), LL_OK);
        CHECK(f != NULL && results_equal(ref, f));
        CHECK_EQ(stats_of(f).bytes_scanned, len);
        ll_result_free(f);
    }
    ll_result_free(ref);
    unlink(path);
    free(path);
    free(data);
}

TEST(scan_file_error_paths)
{
    ll_result *r = (ll_result *)0x1; /* must be reset to NULL on failure */
    CHECK_EQ(ll_scan_file("/nonexistent/dir/nope.log", NULL, NULL, &r), LL_ERR_NOT_FOUND);
    CHECK(r == NULL);
    CHECK(strstr(ll_last_error(), "cannot open") != NULL);

    r = (ll_result *)0x1;
    CHECK_EQ(ll_scan_file("", NULL, NULL, &r), LL_ERR_NOT_FOUND);
    CHECK(r == NULL);

    r = (ll_result *)0x1;
    CHECK_EQ(ll_scan_file("/tmp", NULL, NULL, &r), LL_ERR_INVALID_ARG); /* a directory */
    CHECK(r == NULL);
    CHECK(strstr(ll_last_error(), "directory") != NULL);

    r = (ll_result *)0x1;
    CHECK_EQ(ll_scan_file(NULL, NULL, NULL, &r), LL_ERR_INVALID_ARG);
    CHECK(r == NULL);

    CHECK_EQ(ll_scan_file("/tmp/x", NULL, NULL, NULL), LL_ERR_INVALID_ARG);

    char *path = write_temp("2026-01-01T00:00:00Z INFO x\n", 28);
    CHECK(path != NULL);
    if (path != NULL) {
        if (geteuid() != 0) { /* root ignores file modes */
            CHECK_EQ(chmod(path, 0), 0);
            r = (ll_result *)0x1;
            CHECK_EQ(ll_scan_file(path, NULL, NULL, &r), LL_ERR_PERMISSION);
            CHECK(r == NULL);
        }
        unlink(path);
        free(path);
    }
}

TEST(scan_file_empty_and_without_trailing_newline)
{
    char *path = write_temp("", 0);
    CHECK(path != NULL);
    ll_result *r = NULL;
    CHECK_EQ(ll_scan_file(path, NULL, NULL, &r), LL_OK);
    CHECK_EQ(stats_of(r).total_lines, 0);
    CHECK_EQ(stats_of(r).bytes_scanned, 0);
    ll_result_free(r);
    unlink(path);
    free(path);

    const char *d = "2026-01-01T00:00:00Z INFO last";
    path = write_temp(d, strlen(d));
    CHECK_EQ(ll_scan_file(path, NULL, NULL, &r), LL_OK);
    CHECK_EQ(stats_of(r).parsed_records, 1);
    ll_result_free(r);
    unlink(path);
    free(path);
}

/* ------------------------------------------------------------------ API misuse */

TEST(api_rejects_invalid_arguments)
{
    ll_result *r = (ll_result *)0x1;
    CHECK_EQ(ll_scan_buffer("x", 1, NULL, NULL, NULL), LL_ERR_INVALID_ARG);
    CHECK_EQ(ll_scan_buffer(NULL, 5, NULL, NULL, &r), LL_ERR_INVALID_ARG);
    CHECK(r == NULL);

    ll_query q = {0};
    q.flags = 0x80;
    CHECK_EQ(ll_scan_buffer("", 0, NULL, &q, &r), LL_ERR_INVALID_ARG);
    CHECK(r == NULL);
    q = (ll_query){0};
    q.level_mask = 0x10;
    CHECK_EQ(ll_scan_buffer("", 0, NULL, &q, &r), LL_ERR_INVALID_ARG);
    q = (ll_query){0};
    q.keyword = NULL;
    q.keyword_len = 3;
    CHECK_EQ(ll_scan_buffer("", 0, NULL, &q, &r), LL_ERR_INVALID_ARG);
    q = (ll_query){0};
    q.keyword = "x";
    q.keyword_len = (uint64_t)LL_MAX_KEYWORD_LEN + 1;
    CHECK_EQ(ll_scan_buffer("", 0, NULL, &q, &r), LL_ERR_INVALID_ARG);
    q = (ll_query){0};
    q.max_results = (uint64_t)LL_MAX_RESULTS + 1;
    CHECK_EQ(ll_scan_buffer("", 0, NULL, &q, &r), LL_ERR_INVALID_ARG);
    q = (ll_query){0};
    q.flags = LL_QF_TIME_RANGE;
    q.from_ts_us = 10;
    q.to_ts_us = 9;
    CHECK_EQ(ll_scan_buffer("", 0, NULL, &q, &r), LL_ERR_INVALID_ARG);
    CHECK(strstr(ll_last_error(), "from_ts_us") != NULL);

    ll_options o = {0};
    o.max_line_len = (uint64_t)LL_MAX_LINE_LEN_LIMIT + 1;
    CHECK_EQ(ll_scan_buffer("", 0, &o, NULL, &r), LL_ERR_INVALID_ARG);
    o = (ll_options){0};
    o.read_chunk_size = 100;
    CHECK_EQ(ll_scan_buffer("", 0, &o, NULL, &r), LL_ERR_INVALID_ARG);
    o = (ll_options){0};
    o.read_chunk_size = (uint64_t)LL_MAX_CHUNK_SIZE + 1;
    CHECK_EQ(ll_scan_buffer("", 0, &o, NULL, &r), LL_ERR_INVALID_ARG);
    o = (ll_options){0};
    o.summary_top_k = LL_MAX_SUMMARY_TOP_K + 1;
    CHECK_EQ(ll_scan_buffer("", 0, &o, NULL, &r), LL_ERR_INVALID_ARG);
    o = (ll_options){0};
    o.summary_max_keys = LL_MAX_SUMMARY_MAX_KEYS + 1;
    CHECK_EQ(ll_scan_buffer("", 0, &o, NULL, &r), LL_ERR_INVALID_ARG);
    o = (ll_options){0};
    o.max_result_bytes = (uint64_t)LL_MAX_RESULT_BYTES_LIMIT + 1;
    CHECK_EQ(ll_scan_buffer("", 0, &o, NULL, &r), LL_ERR_INVALID_ARG);
    CHECK(r == NULL);
}

TEST(api_result_accessors_validate_their_arguments)
{
    ll_result_free(NULL); /* no-op */
    CHECK_EQ(ll_result_record_count(NULL), 0);
    CHECK_EQ(ll_result_summary_count(NULL), 0);

    ll_stats st;
    CHECK_EQ(ll_result_get_stats(NULL, &st), LL_ERR_INVALID_ARG);

    ll_query q = {0};
    q.max_results = 10;
    ll_result *r = scan_ok(FX, NULL, &q);
    CHECK_EQ(ll_result_get_stats(r, NULL), LL_ERR_INVALID_ARG);
    CHECK_EQ(ll_result_record_count(r), 6);

    ll_record recs[8];
    uint64_t w = 99;
    CHECK_EQ(ll_result_get_records(r, 0, 100, recs, &w), LL_OK); /* count is clamped */
    CHECK_EQ(w, 6);
    CHECK_EQ(ll_result_get_records(r, 4, 100, recs, &w), LL_OK);
    CHECK_EQ(w, 2);
    CHECK_EQ(ll_result_get_records(r, 6, 5, recs, &w), LL_OK); /* start == count is valid, yields 0 */
    CHECK_EQ(w, 0);
    CHECK_EQ(ll_result_get_records(r, 7, 1, recs, &w), LL_ERR_INVALID_ARG);
    CHECK_EQ(w, 0);
    CHECK_EQ(ll_result_get_records(r, 0, 1, NULL, &w), LL_ERR_INVALID_ARG);
    CHECK_EQ(ll_result_get_records(r, 0, 0, NULL, &w), LL_OK); /* nothing to copy: out may be NULL */
    CHECK_EQ(ll_result_get_records(r, 0, 1, recs, NULL), LL_ERR_INVALID_ARG);
    CHECK_EQ(ll_result_get_records(NULL, 0, 1, recs, &w), LL_ERR_INVALID_ARG);

    ll_summary_entry se[2];
    CHECK_EQ(ll_result_get_summary(r, 0, 2, se, &w), LL_OK); /* summary not requested: empty */
    CHECK_EQ(w, 0);
    CHECK_EQ(ll_result_get_summary(r, 1, 2, se, &w), LL_ERR_INVALID_ARG);
    ll_result_free(r);
}

TEST(api_status_strings_and_version)
{
    CHECK(strcmp(ll_status_string(LL_OK), "LL_OK") == 0);
    CHECK(strcmp(ll_status_string(LL_ERR_NOMEM), "LL_ERR_NOMEM") == 0);
    CHECK(strcmp(ll_status_string(LL_ERR_INVALID_ARG), "LL_ERR_INVALID_ARG") == 0);
    CHECK(strcmp(ll_status_string(-12345), "LL_ERR_UNKNOWN") == 0);
    CHECK_EQ(ll_abi_version(), LL_ABI_VERSION);
    CHECK(strlen(ll_version_string()) > 0);
}

/* ---------------------------------------------------------- struct layout (ABI) */

_Static_assert(sizeof(ll_options) == 32, "ll_options ABI");
_Static_assert(offsetof(ll_options, max_line_len) == 0 && offsetof(ll_options, read_chunk_size) == 8 &&
                   offsetof(ll_options, max_result_bytes) == 16 && offsetof(ll_options, summary_top_k) == 24 &&
                   offsetof(ll_options, summary_max_keys) == 28,
               "ll_options offsets");
_Static_assert(sizeof(ll_query) == 56, "ll_query ABI");
_Static_assert(offsetof(ll_query, level_mask) == 0 && offsetof(ll_query, flags) == 4 &&
                   offsetof(ll_query, keyword) == 8 && offsetof(ll_query, keyword_len) == 16 &&
                   offsetof(ll_query, from_ts_us) == 24 && offsetof(ll_query, to_ts_us) == 32 &&
                   offsetof(ll_query, offset) == 40 && offsetof(ll_query, max_results) == 48,
               "ll_query offsets");
_Static_assert(sizeof(ll_stats) == 152, "ll_stats ABI");
_Static_assert(offsetof(ll_stats, level_counts) == 48 && offsetof(ll_stats, malformed_by_reason) == 80 &&
                   offsetof(ll_stats, min_timestamp_us) == 104 && offsetof(ll_stats, max_timestamp_us) == 112 &&
                   offsetof(ll_stats, summary_distinct) == 120 && offsetof(ll_stats, summary_untracked) == 128 &&
                   offsetof(ll_stats, result_budget_exhausted) == 136 && offsetof(ll_stats, elapsed_ns) == 144,
               "ll_stats offsets");
_Static_assert(sizeof(ll_record) == 40, "ll_record ABI");
_Static_assert(offsetof(ll_record, line_number) == 8 && offsetof(ll_record, message) == 16 &&
                   offsetof(ll_record, message_len) == 24 && offsetof(ll_record, level) == 32,
               "ll_record offsets");
_Static_assert(sizeof(ll_summary_entry) == 32, "ll_summary_entry ABI");
_Static_assert(offsetof(ll_summary_entry, pattern_len) == 8 && offsetof(ll_summary_entry, count) == 16 &&
                   offsetof(ll_summary_entry, level) == 24,
               "ll_summary_entry offsets");

TEST(abi_sizeof_functions_match_compiler)
{
    CHECK_EQ(ll_sizeof_options(), sizeof(ll_options));
    CHECK_EQ(ll_sizeof_query(), sizeof(ll_query));
    CHECK_EQ(ll_sizeof_stats(), sizeof(ll_stats));
    CHECK_EQ(ll_sizeof_record(), sizeof(ll_record));
    CHECK_EQ(ll_sizeof_summary_entry(), sizeof(ll_summary_entry));
}

/* -------------------------------------------------------------- result budget */

TEST(scan_result_budget_keeps_collection_contiguous)
{
    /* Budget of 50 bytes; each 20-char message costs 21. Two fit (42). A later *short* message
     * (2 bytes) would still fit, but must not be collected: results stay a contiguous prefix. */
    char data[512];
    char a20[21], b20[21], c20[21];
    memset(a20, 'a', 20);
    memset(b20, 'b', 20);
    memset(c20, 'c', 20);
    a20[20] = b20[20] = c20[20] = '\0';
    (void)snprintf(data, sizeof data,
                   "2026-01-01T00:00:00Z INFO %s\n2026-01-01T00:00:01Z INFO %s\n"
                   "2026-01-01T00:00:02Z INFO %s\n2026-01-01T00:00:03Z INFO d\n",
                   a20, b20, c20);
    ll_options o = {0};
    o.max_result_bytes = 50;
    ll_query q = {0};
    q.max_results = 10;
    ll_result *r = scan_ok(data, &o, &q);
    const ll_stats s = stats_of(r);
    CHECK_EQ(s.matched_records, 4);
    CHECK_EQ(s.result_budget_exhausted, 1);
    CHECK_EQ(ll_result_record_count(r), 2);
    ll_record rec;
    CHECK(get_record(r, 1, &rec));
    CHECK_EQ(rec.line_number, 2);
    ll_result_free(r);

    r = scan_ok(data, NULL, &q); /* default budget is ample */
    CHECK_EQ(stats_of(r).result_budget_exhausted, 0);
    CHECK_EQ(ll_result_record_count(r), 4);
    ll_result_free(r);
}

/* ------------------------------------------------ allocation-failure injection */

static char *build_injection_data(size_t *len)
{
    char *buf = malloc(400 * 1024);
    size_t n = 0;
    static const char *lv[] = {"DEBUG", "INFO", "WARN", "ERROR"};
    for (int i = 0; i < 900; i++) {
        char key[5];
        int v = i;
        for (int k = 3; k >= 0; k--) {
            key[k] = (char)('a' + v % 26);
            v /= 26;
        }
        key[4] = '\0';
        if (i % 50 == 49) {
            n += (size_t)sprintf(buf + n, "not a log line %d\n", i);
        }
        n += (size_t)sprintf(buf + n, "2026-01-01T00:%02d:%02d.%03dZ %s request id=%d failed on host-%s with error code %d\n",
                             (i / 60) % 60, i % 60, i % 1000, lv[i % 4], i, key, i * 7);
    }
    n += (size_t)sprintf(buf + n, "2026-01-01T01:00:00Z ERROR unterminated final line");
    *len = n;
    return buf;
}

TEST(alloc_failure_injection_never_leaks_and_always_reports_nomem)
{
    size_t len;
    char *data = build_injection_data(&len);

    ll_options o = {0};
    o.summary_top_k = 5;
    ll_query q = {0};
    q.keyword = "ERROR";
    q.keyword_len = 5;
    q.flags = LL_QF_CASE_INSENSITIVE;
    q.max_results = 1000;

    ll_result *baseline = NULL;
    ll_test_fail_countdown = -1;
    CHECK_EQ(ll_test_scan_chunked(data, len, 4099, &o, &q, &baseline), LL_OK);
    CHECK(stats_of(baseline).summary_distinct > 700); /* forces the hash table to grow */
    CHECK(ll_result_record_count(baseline) > 100);    /* forces the record array to grow */
    const long baseline_live = ll_test_live_allocs;
    CHECK(baseline_live > 0);

    for (int sticky = 1; sticky >= 0; sticky--) {
        ll_test_fail_sticky = sticky;
        int failures = 0;
        bool completed = false;
        for (long n = 0; n < 5000 && !completed; n++) {
            const long before = ll_test_live_allocs;
            ll_test_fail_countdown = n;
            ll_result *r = (ll_result *)0x1;
            const ll_status st = ll_test_scan_chunked(data, len, 4099, &o, &q, &r);
            ll_test_fail_countdown = -1;
            if (st == LL_OK) {
                if (sticky) {
                    CHECK(r != NULL && results_equal(baseline, r));
                    completed = true;
                } else if (r != NULL && results_equal(baseline, r)) {
                    completed = true; /* countdown passed the last allocation */
                } else {
                    FAIL("OK returned but the result differs: an allocation failure was swallowed");
                    completed = true;
                }
                ll_result_free(r);
            } else {
                failures++;
                CHECK_EQ(st, LL_ERR_NOMEM);
                CHECK(r == NULL);
                CHECK(strlen(ll_last_error()) > 0);
            }
            CHECK_EQ(ll_test_live_allocs, before); /* nothing leaked on this path */
        }
        CHECK(completed);
        CHECK(failures >= 15); /* the scan really does many allocations; every one was failed in turn */
        fprintf(stderr, "  (%s mode: injected %d distinct allocation failures)\n", sticky ? "sticky" : "single", failures);
    }
    ll_test_fail_sticky = 1;

    ll_result_free(baseline);
    free(data);
}

TEST(alloc_failure_injection_file_scan)
{
    size_t len;
    char *data = build_injection_data(&len);
    char *path = write_temp(data, len);
    CHECK(path != NULL);
    if (path == NULL) {
        free(data);
        return;
    }
    ll_options o = {0};
    o.summary_top_k = 3;
    o.read_chunk_size = 4096;
    ll_query q = {0};
    q.max_results = 300;

    ll_result *baseline = NULL;
    CHECK_EQ(ll_scan_file(path, &o, &q, &baseline), LL_OK);
    for (int sticky = 1; sticky >= 0; sticky--) {
        ll_test_fail_sticky = sticky;
        int failures = 0;
        bool completed = false;
        for (long n = 0; n < 5000 && !completed; n++) {
            const long before = ll_test_live_allocs;
            ll_test_fail_countdown = n;
            ll_result *r = (ll_result *)0x1;
            const ll_status st = ll_scan_file(path, &o, &q, &r);
            ll_test_fail_countdown = -1;
            if (st == LL_OK) {
                CHECK(r != NULL && results_equal(baseline, r));
                ll_result_free(r);
                completed = true;
            } else {
                failures++;
                CHECK_EQ(st, LL_ERR_NOMEM);
                CHECK(r == NULL);
            }
            CHECK_EQ(ll_test_live_allocs, before);
        }
        CHECK(completed);
        CHECK(failures >= 8);
    }
    ll_test_fail_sticky = 1;
    ll_result_free(baseline);
    unlink(path);
    free(path);
    free(data);
}

TEST(alloc_failure_in_summary_primitives)
{
    ll_test_fail_countdown = 0;
    CHECK(ll_summary_create(10) == NULL);
    ll_test_fail_countdown = -1;
    CHECK_EQ(ll_test_live_allocs, 0);

    ll_summary *s = ll_summary_create(10);
    CHECK(s != NULL);
    ll_test_fail_countdown = 0; /* the pattern copy cannot be allocated */
    CHECK_EQ(ll_summary_add(s, LL_LEVEL_INFO, "abc", 3), LL_ERR_NOMEM);
    ll_test_fail_countdown = -1;
    CHECK_EQ(ll_summary_distinct(s), 0);
    CHECK_EQ(ll_summary_add(s, LL_LEVEL_INFO, "abc", 3), LL_OK);

    ll_summary_entry *e = (ll_summary_entry *)0x1;
    size_t n = 7;
    char *strs = (char *)0x1;
    for (long k = 0; k < 3; k++) { /* each of the 3 allocations in top-k fails in turn */
        ll_test_fail_countdown = k;
        CHECK_EQ(ll_summary_top(s, 5, &e, &n, &strs), LL_ERR_NOMEM);
        ll_test_fail_countdown = -1;
        CHECK(e == NULL && strs == NULL && n == 0);
    }
    ll_summary_free(s);
}
