/* ll_parse.c - parse one log line.
 *
 *   YYYY-MM-DDTHH:MM:SS[.f{1,9}]Z SP+ LEVEL [SP+ message]
 *
 * See DESIGN.md section 4 for the full grammar and the malformed taxonomy.
 * The function is length-based (no NUL termination assumed) and never reads
 * outside line[0 .. len).
 */
#include <string.h>

#include "ll_internal.h"

/* Howard Hinnant's days_from_civil: days since 1970-01-01, proleptic Gregorian. */
int64_t ll_days_from_civil(int64_t y, unsigned m, unsigned d)
{
    y -= (m <= 2u) ? 1 : 0;
    const int64_t era = (y >= 0 ? y : y - 399) / 400;
    const unsigned yoe = (unsigned)(y - era * 400);                      /* [0, 399]   */
    const unsigned mp = (m > 2u) ? m - 3u : m + 9u;                      /* Mar=0..Feb=11 */
    const unsigned doy = (153u * mp + 2u) / 5u + d - 1u;                 /* [0, 365]   */
    const unsigned doe = yoe * 365u + yoe / 4u - yoe / 100u + doy;       /* [0, 146096] */
    return era * 146097 + (int64_t)doe - 719468;
}

static bool is_leap(unsigned y)
{
    return (y % 4u == 0u && y % 100u != 0u) || (y % 400u == 0u);
}

static unsigned days_in_month(unsigned y, unsigned m)
{
    static const unsigned char dim[12] = {31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31};
    if (m == 2u && is_leap(y)) {
        return 29u;
    }
    return dim[m - 1u];
}

/* Value of the ASCII digit at s[i], or 10 if it is not a digit. */
static inline unsigned dv(const unsigned char *s, size_t i)
{
    unsigned v = (unsigned)s[i] - (unsigned)'0';
    return v <= 9u ? v : 10u;
}

int ll_parse_line(const char *line, size_t len, ll_parsed *out)
{
    const unsigned char *s = (const unsigned char *)line;

    /* Shortest valid timestamp is "YYYY-MM-DDTHH:MM:SSZ" = 20 bytes. */
    if (len < 20) {
        return (int)LL_MAL_BAD_TIMESTAMP;
    }

    const unsigned d0 = dv(s, 0), d1 = dv(s, 1), d2 = dv(s, 2), d3 = dv(s, 3);
    const unsigned m0 = dv(s, 5), m1 = dv(s, 6);
    const unsigned e0 = dv(s, 8), e1 = dv(s, 9);
    const unsigned h0 = dv(s, 11), h1 = dv(s, 12);
    const unsigned n0 = dv(s, 14), n1 = dv(s, 15);
    const unsigned c0 = dv(s, 17), c1 = dv(s, 18);

    if (d0 > 9u || d1 > 9u || d2 > 9u || d3 > 9u || m0 > 9u || m1 > 9u || e0 > 9u || e1 > 9u ||
        h0 > 9u || h1 > 9u || n0 > 9u || n1 > 9u || c0 > 9u || c1 > 9u) {
        return (int)LL_MAL_BAD_TIMESTAMP;
    }
    if (s[4] != '-' || s[7] != '-' || s[10] != 'T' || s[13] != ':' || s[16] != ':') {
        return (int)LL_MAL_BAD_TIMESTAMP;
    }

    size_t pos = 19;
    uint32_t frac_us = 0;
    if (s[pos] == '.') {
        pos++;
        uint32_t scale = 100000u;
        size_t ndigits = 0;
        while (pos < len && dv(s, pos) <= 9u) {
            if (ndigits < 6) {
                frac_us += dv(s, pos) * scale;
                scale /= 10u;
            }
            ndigits++;
            pos++;
            if (ndigits > 9) {
                return (int)LL_MAL_BAD_TIMESTAMP;
            }
        }
        if (ndigits == 0) {
            return (int)LL_MAL_BAD_TIMESTAMP;
        }
    }
    if (pos >= len || s[pos] != 'Z') {
        return (int)LL_MAL_BAD_TIMESTAMP;
    }
    pos++;

    const unsigned year = d0 * 1000u + d1 * 100u + d2 * 10u + d3;
    const unsigned month = m0 * 10u + m1;
    const unsigned day = e0 * 10u + e1;
    const unsigned hour = h0 * 10u + h1;
    const unsigned minute = n0 * 10u + n1;
    const unsigned second = c0 * 10u + c1;

    if (year < 1970u || month < 1u || month > 12u || day < 1u || day > days_in_month(year, month) ||
        hour > 23u || minute > 59u || second > 59u) {
        return (int)LL_MAL_BAD_TIMESTAMP;
    }

    /* Separator: at least one space, then the level token. */
    if (pos == len) {
        return (int)LL_MAL_BAD_LEVEL;
    }
    if (s[pos] != ' ') {
        return (int)LL_MAL_BAD_TIMESTAMP;
    }
    while (pos < len && s[pos] == ' ') {
        pos++;
    }
    if (pos == len) {
        return (int)LL_MAL_BAD_LEVEL;
    }

    const size_t rem = len - pos;
    uint32_t level;
    size_t tok;
    if (rem >= 5 && memcmp(s + pos, "ERROR", 5) == 0) {
        level = LL_LEVEL_ERROR;
        tok = 5;
    } else if (rem >= 5 && memcmp(s + pos, "DEBUG", 5) == 0) {
        level = LL_LEVEL_DEBUG;
        tok = 5;
    } else if (rem >= 4 && memcmp(s + pos, "INFO", 4) == 0) {
        level = LL_LEVEL_INFO;
        tok = 4;
    } else if (rem >= 4 && memcmp(s + pos, "WARN", 4) == 0) {
        level = LL_LEVEL_WARN;
        tok = 4;
    } else {
        return (int)LL_MAL_BAD_LEVEL;
    }
    pos += tok;
    if (pos < len && s[pos] != ' ') {
        return (int)LL_MAL_BAD_LEVEL;
    }
    while (pos < len && s[pos] == ' ') {
        pos++;
    }

    const int64_t days = ll_days_from_civil((int64_t)year, month, day);
    const int64_t secs = days * 86400 + (int64_t)hour * 3600 + (int64_t)minute * 60 + (int64_t)second;
    out->ts_us = secs * 1000000 + (int64_t)frac_us;
    out->level = level;
    out->msg = line + pos;
    out->msg_len = len - pos;
    return LL_PARSE_OK;
}
