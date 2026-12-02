/* ll_search.c - length-based substring search (NUL-safe, no GNU memmem). */
#include <string.h>

#include "ll_internal.h"

char ll_ascii_lower(char c)
{
    return (c >= 'A' && c <= 'Z') ? (char)(c + ('a' - 'A')) : c;
}

bool ll_contains(const char *hay, size_t hay_len, const char *needle, size_t needle_len)
{
    if (needle_len == 0) {
        return true;
    }
    if (needle_len > hay_len) {
        return false;
    }
    /* Candidate start positions are hay[0 .. hay_len - needle_len]. memchr is
     * vectorised in libc, so use it to jump between occurrences of needle[0]. */
    const char *p = hay;
    const char *last = hay + (hay_len - needle_len);
    while (p <= last) {
        p = memchr(p, needle[0], (size_t)(last - p) + 1);
        if (p == NULL) {
            return false;
        }
        if (memcmp(p + 1, needle + 1, needle_len - 1) == 0) {
            return true;
        }
        p++;
    }
    return false;
}

bool ll_contains_ci(const char *hay, size_t hay_len, const char *needle_lower, size_t needle_len)
{
    if (needle_len == 0) {
        return true;
    }
    if (needle_len > hay_len) {
        return false;
    }
    const char first = needle_lower[0];
    const size_t last = hay_len - needle_len;
    for (size_t i = 0; i <= last; i++) {
        if (ll_ascii_lower(hay[i]) != first) {
            continue;
        }
        size_t j = 1;
        while (j < needle_len && ll_ascii_lower(hay[i + j]) == needle_lower[j]) {
            j++;
        }
        if (j == needle_len) {
            return true;
        }
    }
    return false;
}
