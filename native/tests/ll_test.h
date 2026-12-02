/* ll_test.h - tiny self-contained unit-test framework (no external dependencies). */
#ifndef LL_TEST_H
#define LL_TEST_H

#include <stdint.h>
#include <stdio.h>
#include <string.h>

extern int ll_t_checks;
extern int ll_t_failed;
extern int ll_t_quick; /* --quick: fewer fuzz/injection iterations (used under valgrind) */

void ll_t_register(const char *name, void (*fn)(void));

/* Define a test: TEST(name) { ... }  Registered automatically before main(). */
#define TEST(name)                                         \
    static void name(void);                                \
    __attribute__((constructor)) static void reg_##name(void) { ll_t_register(#name, name); } \
    static void name(void)

#define CHECK(cond)                                                              \
    do {                                                                         \
        ll_t_checks++;                                                           \
        if (!(cond)) {                                                           \
            ll_t_failed++;                                                       \
            fprintf(stderr, "  FAIL %s:%d: %s\n", __FILE__, __LINE__, #cond);    \
        }                                                                        \
    } while (0)

/* Unconditional failure with a message. */
#define FAIL(msg)                                                                \
    do {                                                                         \
        ll_t_checks++;                                                           \
        ll_t_failed++;                                                           \
        fprintf(stderr, "  FAIL %s:%d: %s\n", __FILE__, __LINE__, msg);          \
    } while (0)

#define CHECK_EQ(a, b)                                                           \
    do {                                                                         \
        const long long ll_a_ = (long long)(a), ll_b_ = (long long)(b);          \
        ll_t_checks++;                                                           \
        if (ll_a_ != ll_b_) {                                                    \
            ll_t_failed++;                                                       \
            fprintf(stderr, "  FAIL %s:%d: %s == %s  (%lld vs %lld)\n", __FILE__, __LINE__, #a, #b, \
                    ll_a_, ll_b_);                                               \
        }                                                                        \
    } while (0)

/* Compare a (ptr,len) byte string with a C string literal. */
#define CHECK_BYTES(ptr, len, lit)                                               \
    do {                                                                         \
        ll_t_checks++;                                                           \
        if ((size_t)(len) != strlen(lit) || memcmp((ptr), (lit), (size_t)(len)) != 0) { \
            ll_t_failed++;                                                       \
            fprintf(stderr, "  FAIL %s:%d: bytes(%.*s) != \"%s\"\n", __FILE__, __LINE__, \
                    (int)(len), (const char *)(ptr), lit);                       \
        }                                                                        \
    } while (0)

/* Deterministic PRNG for property/fuzz tests. */
typedef struct ll_rng { uint64_t s; } ll_rng;
static inline uint64_t ll_rng_next(ll_rng *r)
{
    uint64_t x = r->s;
    x ^= x << 13;
    x ^= x >> 7;
    x ^= x << 17;
    r->s = x;
    return x;
}
static inline uint32_t ll_rng_below(ll_rng *r, uint32_t n) { return (uint32_t)(ll_rng_next(r) % n); }

#endif /* LL_TEST_H */
