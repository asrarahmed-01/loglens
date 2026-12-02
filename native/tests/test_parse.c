/* test_parse.c - line parser: valid forms, every malformed reason, boundaries, no over-read. */
#include <stdlib.h>
#include <string.h>

#include "ll_internal.h"
#include "ll_test.h"

static int parse(const char *s, ll_parsed *p)
{
    return ll_parse_line(s, strlen(s), p);
}

TEST(parse_days_from_civil_known_values)
{
    CHECK_EQ(ll_days_from_civil(1970, 1, 1), 0);
    CHECK_EQ(ll_days_from_civil(1970, 1, 2), 1);
    CHECK_EQ(ll_days_from_civil(1969, 12, 31), -1);
    CHECK_EQ(ll_days_from_civil(2000, 1, 1), 10957);
    CHECK_EQ(ll_days_from_civil(2000, 3, 1), 11017);  /* 2000 is a leap year */
    CHECK_EQ(ll_days_from_civil(2024, 3, 1), 19783);
    CHECK_EQ(ll_days_from_civil(9999, 12, 31), 2932896);
}

TEST(parse_valid_basic)
{
    ll_parsed p;
    CHECK_EQ(parse("2026-01-15T10:23:45Z INFO hello world", &p), LL_PARSE_OK);
    CHECK_EQ(p.level, LL_LEVEL_INFO);
    CHECK_BYTES(p.msg, p.msg_len, "hello world");
    /* 2026-01-15 = day 20468; 10:23:45 = 37425 s */
    CHECK_EQ(p.ts_us, (20468LL * 86400 + 37425) * 1000000LL);
}

TEST(parse_known_epochs)
{
    ll_parsed p;
    CHECK_EQ(parse("1970-01-01T00:00:00Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, 0);
    CHECK_EQ(parse("2000-01-01T00:00:00Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, 946684800LL * 1000000);
    CHECK_EQ(parse("2024-02-29T12:00:00Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, 1709208000LL * 1000000);
    CHECK_EQ(parse("2038-01-19T03:14:07Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, 2147483647LL * 1000000);
    CHECK_EQ(parse("9999-12-31T23:59:59Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, 253402300799LL * 1000000);
}

TEST(parse_all_levels)
{
    ll_parsed p;
    CHECK_EQ(parse("2026-01-01T00:00:00Z DEBUG a", &p), LL_PARSE_OK);
    CHECK_EQ(p.level, LL_LEVEL_DEBUG);
    CHECK_EQ(parse("2026-01-01T00:00:00Z INFO a", &p), LL_PARSE_OK);
    CHECK_EQ(p.level, LL_LEVEL_INFO);
    CHECK_EQ(parse("2026-01-01T00:00:00Z WARN a", &p), LL_PARSE_OK);
    CHECK_EQ(p.level, LL_LEVEL_WARN);
    CHECK_EQ(parse("2026-01-01T00:00:00Z ERROR a", &p), LL_PARSE_OK);
    CHECK_EQ(p.level, LL_LEVEL_ERROR);
}

TEST(parse_fractional_seconds)
{
    ll_parsed p;
    const int64_t base = 1767225600LL * 1000000; /* 2026-01-01T00:00:00Z */
    CHECK_EQ(parse("2026-01-01T00:00:00.5Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, base + 500000);
    CHECK_EQ(parse("2026-01-01T00:00:00.123Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, base + 123000);
    CHECK_EQ(parse("2026-01-01T00:00:00.000001Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, base + 1);
    /* 9 digits accepted, digits after the 6th are truncated */
    CHECK_EQ(parse("2026-01-01T00:00:00.123456789Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, base + 123456);
    CHECK_EQ(parse("2026-01-01T00:00:00.999999999Z INFO x", &p), LL_PARSE_OK);
    CHECK_EQ(p.ts_us, base + 999999);
    /* 10 digits, empty fraction, missing Z */
    CHECK_EQ(parse("2026-01-01T00:00:00.1234567890Z INFO x", &p), (int)LL_MAL_BAD_TIMESTAMP);
    CHECK_EQ(parse("2026-01-01T00:00:00.Z INFO x", &p), (int)LL_MAL_BAD_TIMESTAMP);
    CHECK_EQ(parse("2026-01-01T00:00:00.5 INFO x", &p), (int)LL_MAL_BAD_TIMESTAMP);
}

TEST(parse_message_forms)
{
    ll_parsed p;
    CHECK_EQ(parse("2026-01-01T00:00:00Z INFO", &p), LL_PARSE_OK);
    CHECK_EQ(p.msg_len, 0);
    CHECK_EQ(parse("2026-01-01T00:00:00Z INFO   ", &p), LL_PARSE_OK);
    CHECK_EQ(p.msg_len, 0);
    CHECK_EQ(parse("2026-01-01T00:00:00Z   WARN    padded  msg  ", &p), LL_PARSE_OK);
    CHECK_BYTES(p.msg, p.msg_len, "padded  msg  "); /* inner/trailing spaces preserved */
    CHECK_EQ(p.level, LL_LEVEL_WARN);
    CHECK_EQ(parse("2026-01-01T00:00:00Z INFO \tleading tab kept", &p), LL_PARSE_OK);
    CHECK_BYTES(p.msg, p.msg_len, "\tleading tab kept");
}

TEST(parse_bad_level)
{
    ll_parsed p;
    CHECK_EQ(parse("2026-01-01T00:00:00Z info x", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z WARNING x", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z INFOX x", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z ERR x", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z FATAL x", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z INFO\tx", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z [INFO] x", &p), (int)LL_MAL_BAD_LEVEL);
    CHECK_EQ(parse("2026-01-01T00:00:00Z", &p), (int)LL_MAL_BAD_LEVEL);   /* nothing after Z */
    CHECK_EQ(parse("2026-01-01T00:00:00Z   ", &p), (int)LL_MAL_BAD_LEVEL); /* only spaces */
    CHECK_EQ(parse("2026-01-01T00:00:00Z \tINFO x", &p), (int)LL_MAL_BAD_LEVEL);
}

TEST(parse_bad_timestamp_shapes)
{
    ll_parsed p;
    const char *bad[] = {
        "",
        "x",
        "hello world",
        "    ",
        "2026-01-01T00:00:00 INFO x",     /* no Z */
        "2026-01-01 00:00:00Z INFO x",    /* space instead of T */
        "2026-01-01t00:00:00Z INFO x",    /* lowercase t */
        "2026-01-01T00:00:00z INFO x",    /* lowercase z */
        "2026/01/01T00:00:00Z INFO x",
        "2026-01-01T00-00-00Z INFO x",
        "26-01-01T00:00:00Z INFO x",
        "2026-1-1T00:00:00Z INFO x",
        "2026-01-01T00:00:00ZINFO x",     /* nothing separates Z from the level */
        "2026-01-01T00:00:00Zx INFO",
        "2026-01-01T00:00:00+00:00 INFO x",
        "202a-01-01T00:00:00Z INFO x",
        " 2026-01-01T00:00:00Z INFO x",   /* leading space */
        "2026-01-01T00:00:00Z\tINFO x",   /* tab after Z is not a separator */
    };
    for (size_t i = 0; i < sizeof bad / sizeof bad[0]; i++) {
        const int r = parse(bad[i], &p);
        if (r != (int)LL_MAL_BAD_TIMESTAMP) {
            fprintf(stderr, "  case %zu: \"%s\" -> %d\n", i, bad[i], r);
        }
        CHECK_EQ(r, (int)LL_MAL_BAD_TIMESTAMP);
    }
}

TEST(parse_calendar_validation)
{
    ll_parsed p;
    const char *bad[] = {
        "2026-00-10T00:00:00Z INFO x", "2026-13-10T00:00:00Z INFO x", "2026-01-00T00:00:00Z INFO x",
        "2026-01-32T00:00:00Z INFO x", "2026-04-31T00:00:00Z INFO x", "2026-02-29T00:00:00Z INFO x",
        "1900-02-29T00:00:00Z INFO x", "2100-02-29T00:00:00Z INFO x", "2026-01-01T24:00:00Z INFO x",
        "2026-01-01T00:60:00Z INFO x", "2026-01-01T00:00:60Z INFO x", "1969-12-31T23:59:59Z INFO x",
        "0001-01-01T00:00:00Z INFO x",
    };
    for (size_t i = 0; i < sizeof bad / sizeof bad[0]; i++) {
        const int r = parse(bad[i], &p);
        if (r != (int)LL_MAL_BAD_TIMESTAMP) {
            fprintf(stderr, "  case %zu: \"%s\" -> %d\n", i, bad[i], r);
        }
        CHECK_EQ(r, (int)LL_MAL_BAD_TIMESTAMP);
    }
    const char *good[] = {
        "2024-02-29T00:00:00Z INFO x", "2000-02-29T00:00:00Z INFO x", "2026-04-30T23:59:59Z INFO x",
        "2026-12-31T23:59:59Z INFO x", "1970-01-01T00:00:00Z INFO x",
    };
    for (size_t i = 0; i < sizeof good / sizeof good[0]; i++) {
        CHECK_EQ(parse(good[i], &p), LL_PARSE_OK);
    }
    /* Timestamp problems take precedence over level problems. */
    CHECK_EQ(parse("2026-13-01T00:00:00Z bogus", &p), (int)LL_MAL_BAD_TIMESTAMP);
}

TEST(parse_binary_bytes)
{
    ll_parsed p;
    const char with_nul[] = "2026-01-01T00:00:00Z INFO a\0b\xff\xfe";
    CHECK_EQ(ll_parse_line(with_nul, sizeof with_nul - 1, &p), LL_PARSE_OK);
    CHECK_EQ(p.msg_len, 5);
    CHECK(memcmp(p.msg, "a\0b\xff\xfe", 5) == 0);

    char nul_in_ts[] = "2026-01-01T00:00:00Z INFO x";
    nul_in_ts[5] = '\0';
    CHECK_EQ(ll_parse_line(nul_in_ts, strlen("2026-01-01T00:00:00Z INFO x"), &p), (int)LL_MAL_BAD_TIMESTAMP);

    char hi_in_ts[] = "2026-01-01T00:00:00Z INFO x";
    hi_in_ts[3] = (char)0xff;
    CHECK_EQ(ll_parse_line(hi_in_ts, strlen(hi_in_ts), &p), (int)LL_MAL_BAD_TIMESTAMP);
}

/* Parse every prefix of several lines from an exactly-sized heap block. Under ASan/Valgrind any
 * read past line[len) is reported; in plain builds this still verifies the prefix classification. */
TEST(parse_no_overread_on_prefixes)
{
    const char *lines[] = {
        "2026-01-15T10:23:45.123456Z ERROR connection reset by peer id=42",
        "2026-01-15T10:23:45Z   DEBUG  x",
        "2026-01-15T10:23:45.9Z WARN",
    };
    for (size_t li = 0; li < sizeof lines / sizeof lines[0]; li++) {
        const size_t full = strlen(lines[li]);
        for (size_t n = 0; n <= full; n++) {
            char *buf = malloc(n > 0 ? n : 1);
            CHECK(buf != NULL);
            if (buf == NULL) {
                return;
            }
            memcpy(buf, lines[li], n);
            ll_parsed p;
            const int r = ll_parse_line(buf, n, &p);
            if (r == LL_PARSE_OK) {
                CHECK(p.msg >= buf && p.msg + p.msg_len <= buf + n);
            } else {
                CHECK(r == (int)LL_MAL_BAD_TIMESTAMP || r == (int)LL_MAL_BAD_LEVEL);
            }
            free(buf);
        }
    }
}
