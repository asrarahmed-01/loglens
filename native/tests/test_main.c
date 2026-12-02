/* test_main.c - registry and runner. Every test also asserts that it freed everything it allocated. */
#include <stdlib.h>
#include <string.h>

#include "ll_internal.h"
#include "ll_test.h"

int ll_t_checks = 0;
int ll_t_failed = 0;
int ll_t_quick = 0;

#define MAX_TESTS 256
static struct {
    const char *name;
    void (*fn)(void);
} g_tests[MAX_TESTS];
static int g_ntests = 0;

void ll_t_register(const char *name, void (*fn)(void))
{
    if (g_ntests < MAX_TESTS) {
        g_tests[g_ntests].name = name;
        g_tests[g_ntests].fn = fn;
        g_ntests++;
    } else {
        fprintf(stderr, "too many tests registered\n");
        abort();
    }
}

int main(int argc, char **argv)
{
    const char *filter = NULL;
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--quick") == 0) {
            ll_t_quick = 1;
        } else if (strcmp(argv[i], "--filter") == 0 && i + 1 < argc) {
            filter = argv[++i];
        } else {
            fprintf(stderr, "usage: %s [--quick] [--filter SUBSTR]\n", argv[0]);
            return 2;
        }
    }

    int ran = 0, failed_tests = 0;
    for (int i = 0; i < g_ntests; i++) {
        if (filter != NULL && strstr(g_tests[i].name, filter) == NULL) {
            continue;
        }
        const int before = ll_t_failed;
        ll_test_reset_alloc_counters();
        g_tests[i].fn();
        /* Leak check: nothing allocated by the library may survive a test. */
        ll_t_checks++;
        if (ll_test_live_allocs != 0) {
            ll_t_failed++;
            fprintf(stderr, "  FAIL %s: %ld library allocation(s) leaked\n", g_tests[i].name,
                    ll_test_live_allocs);
        }
        ran++;
        const int ok = (ll_t_failed == before);
        if (!ok) {
            failed_tests++;
        }
        printf("[%s] %s\n", ok ? " ok " : "FAIL", g_tests[i].name);
    }
    printf("\n%d tests, %d failed; %d checks, %d failed checks%s\n", ran, failed_tests, ll_t_checks,
           ll_t_failed, ll_t_quick ? " (quick mode)" : "");
    return (failed_tests == 0 && ll_t_failed == 0) ? 0 : 1;
}
