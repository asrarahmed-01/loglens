/* ll_error.c - status strings, thread-local error detail, version info, clock. */
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <time.h>

#include "ll_internal.h"

#define LL_ERR_BUF 256

static _Thread_local char g_last_error[LL_ERR_BUF];

ll_status ll_fail(ll_status status, const char *fmt, ...)
{
    va_list ap;
    va_start(ap, fmt);
    (void)vsnprintf(g_last_error, sizeof g_last_error, fmt, ap);
    va_end(ap);
    return status;
}

const char *ll_last_error(void)
{
    return g_last_error;
}

const char *ll_status_string(ll_status status)
{
    switch (status) {
    case LL_OK: return "LL_OK";
    case LL_ERR_INVALID_ARG: return "LL_ERR_INVALID_ARG";
    case LL_ERR_NOMEM: return "LL_ERR_NOMEM";
    case LL_ERR_IO: return "LL_ERR_IO";
    case LL_ERR_NOT_FOUND: return "LL_ERR_NOT_FOUND";
    case LL_ERR_PERMISSION: return "LL_ERR_PERMISSION";
    case LL_ERR_LIMIT: return "LL_ERR_LIMIT";
    case LL_ERR_INTERNAL: return "LL_ERR_INTERNAL";
    default: return "LL_ERR_UNKNOWN";
    }
}

uint32_t ll_abi_version(void)
{
    return LL_ABI_VERSION;
}

const char *ll_version_string(void)
{
    return LL_VERSION_STRING;
}

size_t ll_sizeof_options(void) { return sizeof(ll_options); }
size_t ll_sizeof_query(void) { return sizeof(ll_query); }
size_t ll_sizeof_stats(void) { return sizeof(ll_stats); }
size_t ll_sizeof_record(void) { return sizeof(ll_record); }
size_t ll_sizeof_summary_entry(void) { return sizeof(ll_summary_entry); }

uint64_t ll_now_ns(void)
{
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) {
        return 0;
    }
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}
