/* test_summary.c - pattern normalisation and the bounded frequency table. */
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "ll_internal.h"
#include "ll_test.h"

static void norm_is(const char *in, const char *expect)
{
    char out[LL_PATTERN_MAX_LEN];
    const size_t n = ll_summary_normalize(in, strlen(in), out);
    CHECK_BYTES(out, n, expect);
}

TEST(summary_normalize_digit_runs)
{
    norm_is("took 35ms id=4812", "took #ms id=#");
    norm_is("", "");
    norm_is("12345", "#");
    norm_is("a1b22c333", "a#b#c#");
    norm_is("no digits here", "no digits here");
    norm_is("7 items", "# items");
    norm_is("10.0.0.1:8080", "#.#.#.#:#");
    norm_is("-5 and +6", "-# and +#");
}

TEST(summary_normalize_caps_at_256_bytes_after_normalising)
{
    char in[600];
    char out[LL_PATTERN_MAX_LEN];
    memset(in, 'a', sizeof in);

    size_t n = ll_summary_normalize(in, sizeof in, out);
    CHECK_EQ(n, LL_PATTERN_MAX_LEN);

    /* a digit run that starts exactly at the cap boundary collapses to one '#' that still fits */
    memset(in, 'a', 255);
    memcpy(in + 255, "123456", 6);
    n = ll_summary_normalize(in, 261, out);
    CHECK_EQ(n, 256);
    CHECK(out[254] == 'a' && out[255] == '#');

    /* digits after the cap are never reached */
    memset(in, 'a', 256);
    memcpy(in + 256, "123", 3);
    n = ll_summary_normalize(in, 259, out);
    CHECK_EQ(n, 256);
    CHECK(out[255] == 'a');

    /* long digit runs shrink the pattern, so more text fits before the cap */
    memset(in, '9', 300); /* 300 digits -> one '#' */
    memcpy(in + 300, "tail", 4);
    n = ll_summary_normalize(in, 304, out);
    CHECK_BYTES(out, n, "#tail");
}

TEST(summary_normalize_keeps_binary_bytes)
{
    const char in[] = {'a', '\0', '1', '\xff', '2'};
    char out[LL_PATTERN_MAX_LEN];
    const size_t n = ll_summary_normalize(in, sizeof in, out);
    const char expect[] = {'a', '\0', '#', '\xff', '#'};
    CHECK_EQ(n, sizeof expect);
    CHECK(memcmp(out, expect, sizeof expect) == 0);
}

static void add_n(ll_summary *s, uint32_t level, const char *msg, int n)
{
    for (int i = 0; i < n; i++) {
        CHECK_EQ(ll_summary_add(s, level, msg, strlen(msg)), LL_OK);
    }
}

TEST(summary_counts_and_deterministic_order)
{
    ll_summary *s = ll_summary_create(1000);
    CHECK(s != NULL);
    if (s == NULL) {
        return;
    }
    add_n(s, LL_LEVEL_ERROR, "timeout after 30ms", 3);
    add_n(s, LL_LEVEL_ERROR, "timeout after 4500ms", 2); /* same pattern: 5 total */
    add_n(s, LL_LEVEL_WARN, "timeout after 12ms", 7);    /* same text, other level: separate key */
    add_n(s, LL_LEVEL_ERROR, "disk full", 5);
    add_n(s, LL_LEVEL_INFO, "hello", 1);
    CHECK_EQ(ll_summary_distinct(s), 4);
    CHECK_EQ(ll_summary_untracked(s), 0);

    ll_summary_entry *e = NULL;
    size_t n = 0;
    char *strs = NULL;
    CHECK_EQ(ll_summary_top(s, 3, &e, &n, &strs), LL_OK);
    CHECK_EQ(n, 3);
    if (n == 3) {
        CHECK_BYTES(e[0].pattern, e[0].pattern_len, "timeout after #ms");
        CHECK_EQ(e[0].level, LL_LEVEL_WARN);
        CHECK_EQ(e[0].count, 7);
        /* tie at 5: same level, pattern ascending => "disk full" before "timeout after #ms" */
        CHECK_BYTES(e[1].pattern, e[1].pattern_len, "disk full");
        CHECK_EQ(e[1].count, 5);
        CHECK_BYTES(e[2].pattern, e[2].pattern_len, "timeout after #ms");
        CHECK_EQ(e[2].level, LL_LEVEL_ERROR);
        CHECK_EQ(e[2].count, 5);
        CHECK(e[0].pattern[e[0].pattern_len] == '\0');
    }
    ll_free(e);
    ll_free(strs);

    /* k larger than the number of distinct keys returns them all */
    CHECK_EQ(ll_summary_top(s, 50, &e, &n, &strs), LL_OK);
    CHECK_EQ(n, 4);
    ll_free(e);
    ll_free(strs);

    /* k == 0 returns nothing and allocates nothing */
    CHECK_EQ(ll_summary_top(s, 0, &e, &n, &strs), LL_OK);
    CHECK_EQ(n, 0);
    CHECK(e == NULL && strs == NULL);

    ll_summary_free(s);
}

TEST(summary_level_breaks_count_ties)
{
    ll_summary *s = ll_summary_create(100);
    add_n(s, LL_LEVEL_INFO, "zzz", 2);
    add_n(s, LL_LEVEL_ERROR, "zzz", 2);
    add_n(s, LL_LEVEL_WARN, "aaa", 2);
    ll_summary_entry *e;
    size_t n;
    char *strs;
    CHECK_EQ(ll_summary_top(s, 3, &e, &n, &strs), LL_OK);
    CHECK_EQ(n, 3);
    if (n == 3) {
        CHECK_EQ(e[0].level, LL_LEVEL_ERROR);
        CHECK_EQ(e[1].level, LL_LEVEL_WARN);
        CHECK_EQ(e[2].level, LL_LEVEL_INFO);
    }
    ll_free(e);
    ll_free(strs);
    ll_summary_free(s);
}

TEST(summary_key_cap_bounds_memory_and_counts_untracked)
{
    ll_summary *s = ll_summary_create(3);
    add_n(s, LL_LEVEL_ERROR, "a", 1);
    add_n(s, LL_LEVEL_ERROR, "b", 1);
    add_n(s, LL_LEVEL_ERROR, "c", 1);
    add_n(s, LL_LEVEL_ERROR, "d", 1); /* over the cap */
    add_n(s, LL_LEVEL_ERROR, "e", 2); /* over the cap */
    add_n(s, LL_LEVEL_ERROR, "a", 4); /* tracked keys keep counting */
    CHECK_EQ(ll_summary_distinct(s), 3);
    CHECK_EQ(ll_summary_untracked(s), 3);
    ll_summary_entry *e;
    size_t n;
    char *strs;
    CHECK_EQ(ll_summary_top(s, 1, &e, &n, &strs), LL_OK);
    CHECK_EQ(n, 1);
    if (n == 1) {
        CHECK_BYTES(e[0].pattern, e[0].pattern_len, "a");
        CHECK_EQ(e[0].count, 5);
    }
    ll_free(e);
    ll_free(strs);
    ll_summary_free(s);
}

static void letters(int i, char out[5])
{
    for (int k = 3; k >= 0; k--) {
        out[k] = (char)('a' + i % 26);
        i /= 26;
    }
    out[4] = '\0';
}

TEST(summary_table_grows_and_stays_correct)
{
    ll_summary *s = ll_summary_create(100000);
    const int distinct = 5000; /* far beyond the initial 1024 slots */
    char key[5];
    for (int rep = 0; rep < 2; rep++) {
        for (int i = 0; i < distinct; i++) {
            letters(i, key);
            CHECK_EQ(ll_summary_add(s, LL_LEVEL_ERROR, key, 4), LL_OK);
        }
    }
    CHECK_EQ(ll_summary_distinct(s), distinct);
    ll_summary_entry *e;
    size_t n;
    char *strs;
    CHECK_EQ(ll_summary_top(s, 5, &e, &n, &strs), LL_OK);
    CHECK_EQ(n, 5);
    for (size_t i = 0; i < n && i < 5; i++) {
        letters((int)i, key);
        CHECK_BYTES(e[i].pattern, e[i].pattern_len, key);
        CHECK_EQ(e[i].count, 2);
    }
    ll_free(e);
    ll_free(strs);
    ll_summary_free(s);
}

TEST(summary_truncated_patterns_collide_on_prefix)
{
    /* Two messages identical in their first 256 normalised bytes are one pattern. */
    char a[400], b[400];
    memset(a, 'x', sizeof a);
    memset(b, 'x', sizeof b);
    a[300] = 'A';
    b[300] = 'B';
    ll_summary *s = ll_summary_create(10);
    CHECK_EQ(ll_summary_add(s, LL_LEVEL_WARN, a, sizeof a), LL_OK);
    CHECK_EQ(ll_summary_add(s, LL_LEVEL_WARN, b, sizeof b), LL_OK);
    CHECK_EQ(ll_summary_distinct(s), 1);
    ll_summary_free(s);
}

TEST(summary_free_null_is_noop)
{
    ll_summary_free(NULL);
    CHECK(1);
}
