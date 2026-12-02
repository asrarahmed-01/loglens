/* ll_alloc.c - checked allocation wrappers, overflow helpers and a bump arena. */
#include <stdlib.h>
#include <string.h>

#include "ll_internal.h"

#ifdef LL_TESTING
long ll_test_live_allocs = 0;
long ll_test_total_allocs = 0;
long ll_test_fail_countdown = -1;
int ll_test_fail_sticky = 1;

void ll_test_reset_alloc_counters(void)
{
    ll_test_live_allocs = 0;
    ll_test_total_allocs = 0;
    ll_test_fail_countdown = -1;
    ll_test_fail_sticky = 1;
}

/* ll_test_fail_countdown = N lets N attempts succeed, then fails. In sticky mode every later
 * attempt fails too (a process that stays out of memory); otherwise only that single attempt
 * fails, which exposes code that swallows an error and carries on. */
static bool inject_failure(void)
{
    ll_test_total_allocs++;
    if (ll_test_fail_countdown < 0) {
        return false;
    }
    if (ll_test_fail_countdown == 0) {
        if (!ll_test_fail_sticky) {
            ll_test_fail_countdown = -1;
        }
        return true;
    }
    ll_test_fail_countdown--;
    return false;
}
#endif

void *ll_malloc(size_t n)
{
#ifdef LL_TESTING
    if (inject_failure()) {
        return NULL;
    }
#endif
    void *p = malloc(n > 0 ? n : 1);
#ifdef LL_TESTING
    if (p != NULL) {
        ll_test_live_allocs++;
    }
#endif
    return p;
}

void *ll_realloc(void *p, size_t n)
{
#ifdef LL_TESTING
    if (inject_failure()) {
        return NULL;
    }
#endif
    void *q = realloc(p, n > 0 ? n : 1);
#ifdef LL_TESTING
    if (q != NULL && p == NULL) {
        ll_test_live_allocs++;
    }
#endif
    return q;
}

void ll_free(void *p)
{
    if (p == NULL) {
        return;
    }
#ifdef LL_TESTING
    ll_test_live_allocs--;
#endif
    free(p);
}

bool ll_mul_size(size_t a, size_t b, size_t *out)
{
    if (a != 0 && b > SIZE_MAX / a) {
        return false;
    }
    *out = a * b;
    return true;
}

bool ll_add_size(size_t a, size_t b, size_t *out)
{
    if (b > SIZE_MAX - a) {
        return false;
    }
    *out = a + b;
    return true;
}

/* ---- arena ------------------------------------------------------------ */

struct ll_arena_block {
    ll_arena_block *next;
    size_t used;
    size_t cap;
    char data[]; /* C11 flexible array member */
};

void ll_arena_init(ll_arena *a, size_t block_size)
{
    a->head = NULL;
    a->block_size = block_size;
}

void *ll_arena_alloc(ll_arena *a, size_t n)
{
    ll_arena_block *b = a->head;
    if (b != NULL && b->cap - b->used >= n) {
        void *p = b->data + b->used;
        b->used += n;
        return p;
    }
    size_t cap = a->block_size > n ? a->block_size : n;
    size_t total;
    if (!ll_add_size(sizeof(ll_arena_block), cap, &total)) {
        return NULL;
    }
    ll_arena_block *nb = ll_malloc(total);
    if (nb == NULL) {
        return NULL;
    }
    nb->cap = cap;
    nb->used = n;
    /* Keep the roomier block at the head so small allocations keep bumping. */
    if (b != NULL && b->cap - b->used > cap - n) {
        nb->next = b->next;
        b->next = nb;
    } else {
        nb->next = b;
        a->head = nb;
    }
    return nb->data;
}

void ll_arena_destroy(ll_arena *a)
{
    ll_arena_block *b = a->head;
    while (b != NULL) {
        ll_arena_block *next = b->next;
        ll_free(b);
        b = next;
    }
    a->head = NULL;
}
