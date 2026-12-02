/* test_search.c - substring search, checked against a naive reference on random input. */
#include <stdlib.h>
#include <string.h>

#include "ll_internal.h"
#include "ll_test.h"

static bool naive(const char *h, size_t hn, const char *n, size_t nn)
{
    if (nn == 0) {
        return true;
    }
    for (size_t i = 0; i + nn <= hn; i++) {
        if (memcmp(h + i, n, nn) == 0) {
            return true;
        }
    }
    return false;
}

static bool naive_ci(const char *h, size_t hn, const char *n, size_t nn)
{
    if (nn == 0) {
        return true;
    }
    for (size_t i = 0; i + nn <= hn; i++) {
        size_t j = 0;
        while (j < nn && ll_ascii_lower(h[i + j]) == ll_ascii_lower(n[j])) {
            j++;
        }
        if (j == nn) {
            return true;
        }
    }
    return false;
}

static bool cs(const char *h, const char *n) { return ll_contains(h, strlen(h), n, strlen(n)); }
static bool ci(const char *h, const char *n)
{
    char low[64];
    size_t nn = strlen(n);
    for (size_t i = 0; i < nn; i++) {
        low[i] = ll_ascii_lower(n[i]);
    }
    return ll_contains_ci(h, strlen(h), low, nn);
}

TEST(search_basic_cases)
{
    CHECK(cs("hello world", "hello"));
    CHECK(cs("hello world", "world"));
    CHECK(cs("hello world", "o w"));
    CHECK(cs("hello world", "hello world"));
    CHECK(!cs("hello world", "hello world!"));
    CHECK(!cs("hello world", "World"));
    CHECK(cs("hello", ""));
    CHECK(cs("", ""));
    CHECK(!cs("", "a"));
    CHECK(cs("aaaaab", "aab"));
    CHECK(cs("aaaaab", "ab"));
    CHECK(!cs("aaaaa", "aab"));
    CHECK(cs("abcabcabd", "abcabd"));
    CHECK(cs("x", "x"));
    CHECK(!cs("x", "xx"));
}

TEST(search_case_insensitive)
{
    CHECK(ci("Connection TIMEOUT after 30s", "timeout"));
    CHECK(ci("Connection TIMEOUT after 30s", "TimeOut"));
    CHECK(ci("ABC", "abc"));
    CHECK(!ci("ABC", "abd"));
    CHECK(ci("abc", ""));
    CHECK(!ci("", "a"));
    CHECK(!ci("ab", "abc"));
    /* only ASCII is folded: bytes >= 0x80 compare exactly */
    CHECK(!ll_contains_ci("\xc3\x89", 2, "\xc3\xa9", 2));
}

TEST(search_binary_safe)
{
    const char hay[] = {'a', '\0', 'b', '\0', 'c'};
    const char n1[] = {'\0', 'b'};
    const char n2[] = {'b', '\0', 'c'};
    const char n3[] = {'b', 'c'};
    CHECK(ll_contains(hay, sizeof hay, n1, sizeof n1));
    CHECK(ll_contains(hay, sizeof hay, n2, sizeof n2));
    CHECK(!ll_contains(hay, sizeof hay, n3, sizeof n3));
}

TEST(search_matches_naive_reference_random)
{
    ll_rng rng = {0x9E3779B97F4A7C15ULL};
    const int iters = ll_t_quick ? 3000 : 40000;
    const char alphabet[] = "abAB\0 ";
    for (int it = 0; it < iters; it++) {
        char hay[48], needle[8];
        const size_t hn = ll_rng_below(&rng, sizeof hay + 1);
        const size_t nn = ll_rng_below(&rng, sizeof needle + 1);
        const unsigned alpha = 2u + ll_rng_below(&rng, 5); /* alphabet size varies: more/less collisions */
        for (size_t i = 0; i < hn; i++) {
            hay[i] = alphabet[ll_rng_below(&rng, alpha)];
        }
        for (size_t i = 0; i < nn; i++) {
            needle[i] = alphabet[ll_rng_below(&rng, alpha)];
        }
        /* exact-size heap copies so ASan would catch an over-read */
        char *h = malloc(hn ? hn : 1);
        char *n = malloc(nn ? nn : 1);
        char *nl = malloc(nn ? nn : 1);
        memcpy(h, hay, hn);
        memcpy(n, needle, nn);
        for (size_t i = 0; i < nn; i++) {
            nl[i] = ll_ascii_lower(n[i]);
        }
        if (ll_contains(h, hn, n, nn) != naive(h, hn, n, nn)) {
            FAIL("ll_contains differs from naive");
        }
        if (ll_contains_ci(h, hn, nl, nn) != naive_ci(h, hn, n, nn)) {
            FAIL("ll_contains_ci differs from naive");
        }
        free(h);
        free(n);
        free(nl);
    }
    CHECK(1);
}
