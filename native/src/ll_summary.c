/* ll_summary.c - bounded frequency table of normalised message patterns.
 *
 * Open-addressing hash table (linear probing, power-of-two capacity) keyed by
 * (level, pattern). The number of distinct keys is capped (max_keys) so memory
 * stays bounded on adversarial input; once the cap is reached, unseen keys are
 * not tracked (counted in `untracked`) while tracked keys keep counting.
 */
#include <string.h>

#include "ll_internal.h"

typedef struct sum_slot {
    uint64_t hash;
    char *pat; /* NULL => empty slot; points into the arena otherwise */
    uint64_t count;
    uint32_t len;
    uint32_t level;
} sum_slot;

struct ll_summary {
    sum_slot *slots;
    size_t cap; /* power of two */
    size_t used;
    uint32_t max_keys;
    uint64_t untracked;
    ll_arena arena;
};

#define SUM_INITIAL_CAP 1024u

size_t ll_summary_normalize(const char *msg, size_t msg_len, char *out)
{
    size_t o = 0;
    size_t i = 0;
    while (i < msg_len && o < LL_PATTERN_MAX_LEN) {
        const unsigned char c = (unsigned char)msg[i];
        if (c >= '0' && c <= '9') {
            out[o++] = '#';
            do {
                i++;
            } while (i < msg_len && (unsigned char)msg[i] >= '0' && (unsigned char)msg[i] <= '9');
        } else {
            out[o++] = (char)c;
            i++;
        }
    }
    return o;
}

static uint64_t hash_key(uint32_t level, const char *p, size_t n)
{
    uint64_t h = 1469598103934665603ULL ^ (uint64_t)level; /* FNV-1a, level mixed in */
    h *= 1099511628211ULL;
    for (size_t i = 0; i < n; i++) {
        h ^= (unsigned char)p[i];
        h *= 1099511628211ULL;
    }
    return h;
}

ll_summary *ll_summary_create(uint32_t max_keys)
{
    ll_summary *s = ll_malloc(sizeof *s);
    if (s == NULL) {
        return NULL;
    }
    s->cap = SUM_INITIAL_CAP;
    s->slots = ll_malloc(s->cap * sizeof(sum_slot));
    if (s->slots == NULL) {
        ll_free(s);
        return NULL;
    }
    memset(s->slots, 0, s->cap * sizeof(sum_slot));
    s->used = 0;
    s->max_keys = max_keys;
    s->untracked = 0;
    ll_arena_init(&s->arena, 64u * 1024u);
    return s;
}

void ll_summary_free(ll_summary *s)
{
    if (s == NULL) {
        return;
    }
    ll_arena_destroy(&s->arena);
    ll_free(s->slots);
    ll_free(s);
}

/* Double the table. On failure the old table stays valid. */
static bool grow(ll_summary *s)
{
    size_t new_cap, bytes;
    if (!ll_mul_size(s->cap, 2, &new_cap) || !ll_mul_size(new_cap, sizeof(sum_slot), &bytes)) {
        return false;
    }
    sum_slot *ns = ll_malloc(bytes);
    if (ns == NULL) {
        return false;
    }
    memset(ns, 0, bytes);
    const size_t mask = new_cap - 1;
    for (size_t i = 0; i < s->cap; i++) {
        if (s->slots[i].pat == NULL) {
            continue;
        }
        size_t j = (size_t)s->slots[i].hash & mask;
        while (ns[j].pat != NULL) {
            j = (j + 1) & mask;
        }
        ns[j] = s->slots[i];
    }
    ll_free(s->slots);
    s->slots = ns;
    s->cap = new_cap;
    return true;
}

ll_status ll_summary_add(ll_summary *s, uint32_t level, const char *msg, size_t msg_len)
{
    char pat[LL_PATTERN_MAX_LEN];
    const size_t n = ll_summary_normalize(msg, msg_len, pat);
    const uint64_t h = hash_key(level, pat, n);

    size_t mask = s->cap - 1;
    size_t i = (size_t)h & mask;
    while (s->slots[i].pat != NULL) {
        sum_slot *e = &s->slots[i];
        if (e->hash == h && e->level == level && e->len == n && memcmp(e->pat, pat, n) == 0) {
            e->count++;
            return LL_OK;
        }
        i = (i + 1) & mask;
    }

    /* Not present: insert unless the key cap is reached. */
    if (s->used >= s->max_keys) {
        s->untracked++;
        return LL_OK;
    }
    if ((s->used + 1) * 10u > s->cap * 7u) { /* load factor > 0.7 */
        if (!grow(s)) {
            return LL_ERR_NOMEM;
        }
        mask = s->cap - 1;
        i = (size_t)h & mask;
        while (s->slots[i].pat != NULL) {
            i = (i + 1) & mask;
        }
    }
    char *copy = ll_arena_alloc(&s->arena, n + 1);
    if (copy == NULL) {
        return LL_ERR_NOMEM;
    }
    memcpy(copy, pat, n);
    copy[n] = '\0';
    s->slots[i].hash = h;
    s->slots[i].pat = copy;
    s->slots[i].len = (uint32_t)n;
    s->slots[i].level = level;
    s->slots[i].count = 1;
    s->used++;
    return LL_OK;
}

uint64_t ll_summary_distinct(const ll_summary *s)
{
    return (uint64_t)s->used;
}

uint64_t ll_summary_untracked(const ll_summary *s)
{
    return s->untracked;
}

/* true if a ranks strictly before b: count desc, level desc, pattern asc. */
static bool ranks_before(const sum_slot *a, const sum_slot *b)
{
    if (a->count != b->count) {
        return a->count > b->count;
    }
    if (a->level != b->level) {
        return a->level > b->level;
    }
    const size_t m = a->len < b->len ? a->len : b->len;
    const int c = memcmp(a->pat, b->pat, m);
    if (c != 0) {
        return c < 0;
    }
    return a->len < b->len;
}

ll_status ll_summary_top(const ll_summary *s, uint32_t k, ll_summary_entry **entries,
                         size_t *n_entries, char **strings)
{
    *entries = NULL;
    *n_entries = 0;
    *strings = NULL;
    if (k == 0 || s->used == 0) {
        return LL_OK;
    }

    /* Keep a sorted array of the best k slots: O(n + inserts * k). */
    const sum_slot **best = ll_malloc((size_t)k * sizeof *best);
    if (best == NULL) {
        return LL_ERR_NOMEM;
    }
    size_t nb = 0;
    for (size_t i = 0; i < s->cap; i++) {
        const sum_slot *e = &s->slots[i];
        if (e->pat == NULL) {
            continue;
        }
        if (nb == k && !ranks_before(e, best[nb - 1])) {
            continue;
        }
        size_t pos = (nb < k) ? nb : nb - 1; /* slot to fill; drops the worst when full */
        while (pos > 0 && ranks_before(e, best[pos - 1])) {
            if (pos < k) {
                best[pos] = best[pos - 1];
            }
            pos--;
        }
        best[pos] = e;
        if (nb < k) {
            nb++;
        }
    }

    size_t str_bytes = 0;
    for (size_t i = 0; i < nb; i++) {
        str_bytes += (size_t)best[i]->len + 1u; /* each <= 257, nb <= 100: cannot overflow */
    }
    ll_summary_entry *out = ll_malloc(nb * sizeof *out);
    char *strs = ll_malloc(str_bytes);
    if (out == NULL || strs == NULL) {
        ll_free(out);
        ll_free(strs);
        ll_free(best);
        return LL_ERR_NOMEM;
    }
    char *w = strs;
    for (size_t i = 0; i < nb; i++) {
        memcpy(w, best[i]->pat, (size_t)best[i]->len + 1u);
        out[i].pattern = w;
        out[i].pattern_len = best[i]->len;
        out[i].count = best[i]->count;
        out[i].level = best[i]->level;
        out[i].reserved = 0;
        w += (size_t)best[i]->len + 1u;
    }
    ll_free(best);
    *entries = out;
    *n_entries = nb;
    *strings = strs;
    return LL_OK;
}
