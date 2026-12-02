/* loglens_cli.c - command line front end for the LogLens engine.
 *
 *   loglens analyze FILE
 *   loglens filter  FILE --level ERROR[,WARN] | --min-level WARN [--limit N] [--offset N] [--from-us T] [--to-us T]
 *   loglens search  FILE KEYWORD [-i] [--level L,...] [--limit N] [--offset N]
 *   loglens summary FILE [--top K] [--level L,...]
 *   loglens bench   FILE --op analyze|filter|search|summary [--repeat N] [--warmup N] [--keyword K]
 *
 * All output is JSON on stdout. Errors go to stderr; exit codes: 0 ok, 1 runtime error, 2 usage.
 * `bench` is used by the benchmark harness: it runs the operation repeatedly inside one process and
 * reports per-iteration monotonic timings (scan + result release), so no process start-up is included.
 */
#include <errno.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>

#include "loglens.h"

static const char *const LEVEL_NAMES[LL_LEVEL_COUNT] = {"DEBUG", "INFO", "WARN", "ERROR"};
static const char *const REASON_NAMES[LL_MAL_REASON_COUNT] = {"too_long", "bad_timestamp", "bad_level"};

static int usage(void)
{
    fputs("usage:\n"
          "  loglens analyze FILE\n"
          "  loglens filter  FILE (--level L[,L..] | --min-level L) [--limit N] [--offset N] [--from-us T] [--to-us T]\n"
          "  loglens search  FILE KEYWORD [-i] [--level L[,L..]] [--limit N] [--offset N]\n"
          "  loglens summary FILE [--top K] [--level L[,L..]]\n"
          "  loglens bench   FILE --op analyze|filter|search|summary [--repeat N] [--warmup N] [--keyword K]\n",
          stderr);
    return 2;
}

static uint64_t now_ns(void)
{
    struct timespec ts;
    (void)clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

static int level_from_name(const char *s, size_t n)
{
    for (unsigned i = 0; i < LL_LEVEL_COUNT; i++) {
        if (strlen(LEVEL_NAMES[i]) == n) {
            size_t k = 0;
            while (k < n && (s[k] & ~0x20) == LEVEL_NAMES[i][k]) { /* ASCII case-insensitive */
                k++;
            }
            if (k == n) {
                return (int)i;
            }
        }
    }
    return -1;
}

/* "ERROR,warn" -> mask. Returns false on an unknown name. */
static bool parse_level_list(const char *s, uint32_t *mask)
{
    *mask = 0;
    while (*s != '\0') {
        const char *comma = strchr(s, ',');
        const size_t n = comma != NULL ? (size_t)(comma - s) : strlen(s);
        const int lv = level_from_name(s, n);
        if (lv < 0) {
            return false;
        }
        *mask |= 1u << (unsigned)lv;
        s += n;
        if (*s == ',') {
            s++;
        }
    }
    return *mask != 0;
}

static bool parse_u64(const char *s, uint64_t *out)
{
    if (*s == '\0' || *s == '-') {
        return false;
    }
    char *end = NULL;
    errno = 0;
    const unsigned long long v = strtoull(s, &end, 10);
    if (errno != 0 || *end != '\0') {
        return false;
    }
    *out = (uint64_t)v;
    return true;
}

static bool parse_i64(const char *s, int64_t *out)
{
    char *end = NULL;
    errno = 0;
    const long long v = strtoll(s, &end, 10);
    if (*s == '\0' || errno != 0 || *end != '\0') {
        return false;
    }
    *out = (int64_t)v;
    return true;
}

/* VmRSS / VmHWM (KiB) of this process from /proc/self/status; -1 if unavailable. */
static long proc_status_kb(const char *key)
{
    FILE *f = fopen("/proc/self/status", "r");
    if (f == NULL) {
        return -1;
    }
    char line[256];
    const size_t klen = strlen(key);
    long value = -1;
    while (fgets(line, sizeof line, f) != NULL) {
        if (strncmp(line, key, klen) == 0 && line[klen] == ':') {
            value = strtol(line + klen + 1, NULL, 10);
            break;
        }
    }
    (void)fclose(f);
    return value;
}

/* ---- JSON helpers ------------------------------------------------------ */

static size_t utf8_seq_len(const unsigned char *s, size_t n)
{
    const unsigned char c = s[0];
    size_t need;
    if (c >= 0xC2 && c <= 0xDF) {
        need = 2;
    } else if (c >= 0xE0 && c <= 0xEF) {
        need = 3;
    } else if (c >= 0xF0 && c <= 0xF4) {
        need = 4;
    } else {
        return 0;
    }
    if (n < need) {
        return 0;
    }
    for (size_t i = 1; i < need; i++) {
        if ((s[i] & 0xC0) != 0x80) {
            return 0;
        }
    }
    if ((c == 0xE0 && s[1] < 0xA0) || (c == 0xED && s[1] > 0x9F) || (c == 0xF0 && s[1] < 0x90) ||
        (c == 0xF4 && s[1] > 0x8F)) {
        return 0; /* overlong, surrogate or out of range */
    }
    return need;
}

static void json_string(FILE *f, const char *p, size_t n)
{
    const unsigned char *s = (const unsigned char *)p;
    fputc('"', f);
    for (size_t i = 0; i < n;) {
        const unsigned char c = s[i];
        if (c == '"') {
            fputs("\\\"", f);
        } else if (c == '\\') {
            fputs("\\\\", f);
        } else if (c == '\n') {
            fputs("\\n", f);
        } else if (c == '\r') {
            fputs("\\r", f);
        } else if (c == '\t') {
            fputs("\\t", f);
        } else if (c < 0x20 || c == 0x7F) {
            (void)fprintf(f, "\\u%04x", c);
        } else if (c < 0x80) {
            fputc(c, f);
        } else {
            const size_t k = utf8_seq_len(s + i, n - i);
            if (k == 0) {
                fputs("\\ufffd", f); /* invalid UTF-8 byte */
            } else {
                fwrite(s + i, 1, k, f);
                i += k;
                continue;
            }
        }
        i++;
    }
    fputc('"', f);
}

static void print_stats(FILE *f, const ll_stats *s)
{
    fprintf(f,
            "{\"bytes_scanned\":%llu,\"total_lines\":%llu,\"parsed_records\":%llu,\"malformed_lines\":%llu,"
            "\"blank_lines\":%llu,\"matched_records\":%llu,\"level_counts\":{",
            (unsigned long long)s->bytes_scanned, (unsigned long long)s->total_lines,
            (unsigned long long)s->parsed_records, (unsigned long long)s->malformed_lines,
            (unsigned long long)s->blank_lines, (unsigned long long)s->matched_records);
    for (unsigned i = 0; i < LL_LEVEL_COUNT; i++) {
        fprintf(f, "%s\"%s\":%llu", i ? "," : "", LEVEL_NAMES[i], (unsigned long long)s->level_counts[i]);
    }
    fputs("},\"malformed_by_reason\":{", f);
    for (unsigned i = 0; i < LL_MAL_REASON_COUNT; i++) {
        fprintf(f, "%s\"%s\":%llu", i ? "," : "", REASON_NAMES[i], (unsigned long long)s->malformed_by_reason[i]);
    }
    fputs("}", f);
    if (s->parsed_records > 0) {
        fprintf(f, ",\"min_timestamp_us\":%lld,\"max_timestamp_us\":%lld", (long long)s->min_timestamp_us,
                (long long)s->max_timestamp_us);
    }
    fprintf(f,
            ",\"summary_distinct\":%llu,\"summary_untracked\":%llu,\"result_budget_exhausted\":%llu,"
            "\"elapsed_ns\":%llu}",
            (unsigned long long)s->summary_distinct, (unsigned long long)s->summary_untracked,
            (unsigned long long)s->result_budget_exhausted, (unsigned long long)s->elapsed_ns);
}

static void print_records(FILE *f, const ll_result *r)
{
    const size_t n = ll_result_record_count(r);
    fputs("[", f);
    for (size_t i = 0; i < n; i++) {
        ll_record rec;
        uint64_t w = 0;
        if (ll_result_get_records(r, i, 1, &rec, &w) != LL_OK || w != 1) {
            break;
        }
        fprintf(f, "%s{\"line\":%llu,\"timestamp_us\":%lld,\"level\":\"%s\",\"message\":", i ? "," : "",
                (unsigned long long)rec.line_number, (long long)rec.timestamp_us, LEVEL_NAMES[rec.level & 3u]);
        json_string(f, rec.message, (size_t)rec.message_len);
        fputc('}', f);
    }
    fputs("]", f);
}

static void print_summary(FILE *f, const ll_result *r)
{
    const size_t n = ll_result_summary_count(r);
    fputs("[", f);
    for (size_t i = 0; i < n; i++) {
        ll_summary_entry e;
        uint64_t w = 0;
        if (ll_result_get_summary(r, i, 1, &e, &w) != LL_OK || w != 1) {
            break;
        }
        fprintf(f, "%s{\"level\":\"%s\",\"count\":%llu,\"pattern\":", i ? "," : "", LEVEL_NAMES[e.level & 3u],
                (unsigned long long)e.count);
        json_string(f, e.pattern, (size_t)e.pattern_len);
        fputc('}', f);
    }
    fputs("]", f);
}

static int fail(ll_status st)
{
    fprintf(stderr, "error: %s: %s\n", ll_status_string(st), ll_last_error());
    return 1;
}

/* ---- commands ---------------------------------------------------------- */

typedef struct cli_args {
    const char *file;
    const char *keyword;
    const char *op;
    uint32_t mask;
    bool have_mask;
    bool ci;
    uint64_t limit, offset, top, repeat, warmup;
    bool have_from, have_to;
    int64_t from_us, to_us;
} cli_args;

static bool parse_args(int argc, char **argv, int first, bool positional_keyword, cli_args *a)
{
    memset(a, 0, sizeof *a);
    a->limit = 100;
    a->top = 10;
    a->repeat = 5;
    a->warmup = 1;
    int i = first;
    if (i >= argc) {
        return false;
    }
    a->file = argv[i++];
    if (positional_keyword) {
        if (i >= argc) {
            return false;
        }
        a->keyword = argv[i++];
    }
    for (; i < argc; i++) {
        const char *k = argv[i];
        const bool has_val = i + 1 < argc;
        if (strcmp(k, "-i") == 0) {
            a->ci = true;
        } else if (strcmp(k, "--level") == 0 && has_val) {
            if (!parse_level_list(argv[++i], &a->mask)) {
                fprintf(stderr, "error: bad --level value\n");
                return false;
            }
            a->have_mask = true;
        } else if (strcmp(k, "--min-level") == 0 && has_val) {
            const char *v = argv[++i];
            const int lv = level_from_name(v, strlen(v));
            if (lv < 0) {
                fprintf(stderr, "error: bad --min-level value\n");
                return false;
            }
            a->mask = LL_MASK_ALL & ~((1u << (unsigned)lv) - 1u);
            a->have_mask = true;
        } else if (strcmp(k, "--limit") == 0 && has_val) {
            if (!parse_u64(argv[++i], &a->limit)) {
                return false;
            }
        } else if (strcmp(k, "--offset") == 0 && has_val) {
            if (!parse_u64(argv[++i], &a->offset)) {
                return false;
            }
        } else if (strcmp(k, "--top") == 0 && has_val) {
            if (!parse_u64(argv[++i], &a->top)) {
                return false;
            }
        } else if (strcmp(k, "--repeat") == 0 && has_val) {
            if (!parse_u64(argv[++i], &a->repeat) || a->repeat == 0) {
                return false;
            }
        } else if (strcmp(k, "--warmup") == 0 && has_val) {
            if (!parse_u64(argv[++i], &a->warmup)) {
                return false;
            }
        } else if (strcmp(k, "--from-us") == 0 && has_val) {
            if (!parse_i64(argv[++i], &a->from_us)) {
                return false;
            }
            a->have_from = true;
        } else if (strcmp(k, "--to-us") == 0 && has_val) {
            if (!parse_i64(argv[++i], &a->to_us)) {
                return false;
            }
            a->have_to = true;
        } else if (strcmp(k, "--op") == 0 && has_val) {
            a->op = argv[++i];
        } else if (strcmp(k, "--keyword") == 0 && has_val) {
            a->keyword = argv[++i];
        } else {
            fprintf(stderr, "error: unknown or incomplete option '%s'\n", k);
            return false;
        }
    }
    return true;
}

static void fill_query(const cli_args *a, ll_query *q)
{
    memset(q, 0, sizeof *q);
    if (a->have_mask) {
        q->level_mask = a->mask;
    }
    if (a->keyword != NULL) {
        q->keyword = a->keyword;
        q->keyword_len = strlen(a->keyword);
    }
    if (a->ci) {
        q->flags |= LL_QF_CASE_INSENSITIVE;
    }
    if (a->have_from || a->have_to) {
        q->flags |= LL_QF_TIME_RANGE;
        q->from_ts_us = a->have_from ? a->from_us : INT64_MIN;
        q->to_ts_us = a->have_to ? a->to_us : INT64_MAX;
    }
    q->offset = a->offset;
}

static int run_scan_command(const char *cmd, const cli_args *a)
{
    ll_query q;
    ll_options o;
    memset(&o, 0, sizeof o);
    fill_query(a, &q);
    const bool want_records = strcmp(cmd, "filter") == 0 || strcmp(cmd, "search") == 0;
    if (want_records) {
        q.max_results = a->limit;
    }
    if (strcmp(cmd, "summary") == 0) {
        o.summary_top_k = (uint32_t)(a->top > LL_MAX_SUMMARY_TOP_K ? LL_MAX_SUMMARY_TOP_K : a->top);
        if (!a->have_mask) {
            q.level_mask = LL_MASK_WARN | LL_MASK_ERROR;
        }
    }
    ll_result *r = NULL;
    const ll_status st = ll_scan_file(a->file, &o, &q, &r);
    if (st != LL_OK) {
        return fail(st);
    }
    ll_stats s;
    (void)ll_result_get_stats(r, &s);
    fputs("{\"stats\":", stdout);
    print_stats(stdout, &s);
    if (want_records) {
        fputs(",\"records\":", stdout);
        print_records(stdout, r);
    }
    if (strcmp(cmd, "summary") == 0) {
        fputs(",\"top_patterns\":", stdout);
        print_summary(stdout, r);
    }
    fputs("}\n", stdout);
    ll_result_free(r);
    return 0;
}

static int run_bench(const cli_args *a)
{
    ll_query q;
    ll_options o;
    memset(&o, 0, sizeof o);
    memset(&q, 0, sizeof q);
    const char *op = a->op;
    if (op == NULL) {
        return usage();
    }
    if (strcmp(op, "analyze") == 0) {
        /* defaults: parse everything, count only */
    } else if (strcmp(op, "filter") == 0) {
        q.level_mask = LL_MASK_WARN | LL_MASK_ERROR;
    } else if (strcmp(op, "search") == 0) {
        const char *kw = a->keyword != NULL ? a->keyword : "timeout";
        q.keyword = kw;
        q.keyword_len = strlen(kw);
    } else if (strcmp(op, "summary") == 0) {
        q.level_mask = LL_MASK_WARN | LL_MASK_ERROR;
        o.summary_top_k = 10;
    } else {
        fprintf(stderr, "error: unknown --op '%s'\n", op);
        return 2;
    }

    uint64_t *times = malloc((size_t)a->repeat * sizeof *times);
    uint64_t *scans = malloc((size_t)a->repeat * sizeof *scans);
    if (times == NULL || scans == NULL) {
        free(times);
        free(scans);
        fputs("error: out of memory\n", stderr);
        return 1;
    }
    ll_stats last;
    memset(&last, 0, sizeof last);
    char *top_json = NULL;
    size_t top_size = 0;
    const long rss_start_kb = proc_status_kb("VmRSS");
    for (uint64_t i = 0; i < a->warmup + a->repeat; i++) {
        const uint64_t t0 = now_ns();
        ll_result *r = NULL;
        const ll_status st = ll_scan_file(a->file, &o, &q, &r);
        if (st != LL_OK) {
            free(times);
            free(scans);
            free(top_json);
            return fail(st);
        }
        (void)ll_result_get_stats(r, &last);
        if (i + 1 == a->warmup + a->repeat && o.summary_top_k > 0) {
            /* patterns are borrowed from r: serialise them before the result is released */
            FILE *mf = open_memstream(&top_json, &top_size);
            if (mf != NULL) {
                print_summary(mf, r);
                (void)fclose(mf);
            }
        }
        ll_result_free(r);
        const uint64_t t1 = now_ns();
        if (i >= a->warmup) {
            times[i - a->warmup] = t1 - t0;
            scans[i - a->warmup] = last.elapsed_ns;
        }
    }
    fprintf(stdout, "{\"op\":\"%s\",\"repeat\":%llu,\"times_ns\":[", op, (unsigned long long)a->repeat);
    for (uint64_t i = 0; i < a->repeat; i++) {
        fprintf(stdout, "%s%llu", i ? "," : "", (unsigned long long)times[i]);
    }
    fputs("],\"scan_ns\":[", stdout);
    for (uint64_t i = 0; i < a->repeat; i++) {
        fprintf(stdout, "%s%llu", i ? "," : "", (unsigned long long)scans[i]);
    }
    fprintf(stdout, "],\"rss_start_kb\":%ld,\"hwm_end_kb\":%ld,\"stats\":", rss_start_kb, proc_status_kb("VmHWM"));
    print_stats(stdout, &last);
    if (top_json != NULL) {
        fputs(",\"top_patterns\":", stdout);
        fputs(top_json, stdout);
    }
    fputs("}\n", stdout);
    free(times);
    free(scans);
    free(top_json);
    return 0;
}

int main(int argc, char **argv)
{
    if (argc < 3) {
        return usage();
    }
    const char *cmd = argv[1];
    cli_args a;
    if (strcmp(cmd, "analyze") == 0 || strcmp(cmd, "filter") == 0 || strcmp(cmd, "summary") == 0 ||
        strcmp(cmd, "search") == 0 || strcmp(cmd, "bench") == 0) {
        if (!parse_args(argc, argv, 2, strcmp(cmd, "search") == 0, &a)) {
            return usage();
        }
        if (strcmp(cmd, "filter") == 0 && !a.have_mask) {
            fputs("error: filter needs --level or --min-level\n", stderr);
            return 2;
        }
        if (strcmp(cmd, "bench") == 0) {
            return run_bench(&a);
        }
        return run_scan_command(cmd, &a);
    }
    return usage();
}
