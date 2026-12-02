"""Regenerate the small hand-designed fixture logs (deterministic). Run: python3 fixtures/make_fixtures.py"""

from pathlib import Path

HERE = Path(__file__).resolve().parent


def write(name: str, data: bytes) -> None:
    (HERE / name).write_bytes(data)
    print(f"{name}: {len(data)} bytes")


# --- sample_app.log: a realistic service log with the kinds of noise real logs contain -----------
sample = """\
2026-03-14T09:00:00.000Z INFO  [boot] payments-api 4.2.1 starting (pid 4120)
2026-03-14T09:00:00.412Z DEBUG [config] loaded 37 settings from /etc/payments/app.yaml
2026-03-14T09:00:01.003Z INFO  [db] connection pool ready size=20
2026-03-14T09:00:01.250Z WARN  [cache] redis latency 182ms above threshold 100ms
2026-03-14T09:00:02.100Z INFO  [http] listening on 0.0.0.0:8443
2026-03-14T09:00:05.771Z INFO  [http] POST /v1/charges 201 took=35ms id=4812
2026-03-14T09:00:06.020Z INFO  [http] POST /v1/charges 201 took=41ms id=4813
2026-03-14T09:00:06.514Z DEBUG [http] headers: x-request-id=9f31c2 content-length=512
2026-03-14T09:00:07.331Z WARN  [http] slow request GET /v1/charges/4790 took=1210ms
2026-03-14T09:00:08.002Z ERROR [db] query failed: Connection TIMEOUT after 5000ms host=10.0.3.17
java.sql.SQLTransientConnectionException: payments-pool - Connection is not available
    at com.zaxxer.hikari.pool.HikariPool.createTimeoutException(HikariPool.java:696)
    at com.zaxxer.hikari.pool.HikariPool.getConnection(HikariPool.java:197)
2026-03-14T09:00:08.120Z INFO  [retry] attempt 1 of 3 for charge id=4814
2026-03-14T09:00:09.340Z ERROR [db] query failed: Connection TIMEOUT after 5000ms host=10.0.3.17
2026-03-14T09:00:09.341Z WARN  [retry] attempt 2 of 3 for charge id=4814
2026-03-14T09:00:10.882Z INFO  [http] POST /v1/charges 201 took=2760ms id=4814
2026-03-14T09:00:12.000Z INFO  [http] GET /health 200 took=1ms

2026-03-14T09:00:15.640Z WARN  [auth] token for user=8812 expires in 30s
2026-03-14T09:00:16.003Z info  [auth] lowercase level should be rejected
2026-03-14T09:00:17.909Z ERROR [payments] card declined: code=51 user=8812
2026-03-14T09:00:18.100Z DEBUG [metrics] flushed 128 samples in 4ms
2026-03-14T09:00:20.500Z INFO  [http] POST /v1/refunds 200 took=88ms id=311
2026-03-14T09:00:21.700Z ERROR [http] unhandled exception: NullPointerException at RefundService:77
2026-03-14T09:00:22.001Z WARN  [cache] redis latency 205ms above threshold 100ms
2026-03-32T09:00:23.000Z INFO  [boot] impossible date (day 32) must be rejected
2026-03-14T09:00:24.250Z INFO  [http] GET /v1/charges 200 took=19ms
2026-03-14T09:00:25.800Z DEBUG [gc] pause 12ms heap=612MB
2026-03-14T09:00:26.120Z INFO  [http] POST /v1/charges 201 took=33ms id=4815
2026-03-14T09:00:27.330Z ERROR [db] query failed: deadlock detected, retrying (attempt 1)
2026-03-14T09:00:28.001Z INFO  [shutdown] draining 3 connections
2026-03-14T09:00:29.500Z INFO  [shutdown] payments-api stopped
"""
write("sample_app.log", sample.encode())

# --- malformed_mix.log: every malformed class, plus lines that look suspicious but are valid -----
mal = b"".join(
    [
        b"2026-01-01T00:00:00Z INFO  ok-first\n",
        b"not a log line at all\n",                      # BAD_TIMESTAMP
        b"2026-01-01 00:00:01Z INFO  space instead of T\n",  # BAD_TIMESTAMP
        b"2026-01-01T00:00:02 INFO  missing Z\n",        # BAD_TIMESTAMP
        b"2026-02-30T00:00:03Z INFO  feb 30\n",          # BAD_TIMESTAMP
        b"2026-01-01T25:00:04Z INFO  hour 25\n",         # BAD_TIMESTAMP
        b"1969-12-31T23:59:59Z INFO  before epoch\n",    # BAD_TIMESTAMP
        b"2026-01-01T00:00:05.1234567890Z INFO  ten fraction digits\n",  # BAD_TIMESTAMP
        b"2026-01-01T00:00:06Z\n",                       # BAD_LEVEL (nothing after the timestamp)
        b"2026-01-01T00:00:07Z info  lowercase\n",       # BAD_LEVEL
        b"2026-01-01T00:00:08Z WARNING  long level name\n",  # BAD_LEVEL
        b"2026-01-01T00:00:09Z INFOX  glued suffix\n",   # BAD_LEVEL
        b"   \n",                                        # whitespace only: BAD_TIMESTAMP (not blank)
        b"\n",                                           # blank
        b"2026-01-01T00:00:10Z ERROR valid-after-garbage\n",
        b"2026-01-01T00:00:11.5Z DEBUG fraction ok\n",
        b"2026-01-01T00:00:12Z WARN\n",                  # valid, empty message
    ]
)
write("malformed_mix.log", mal)

# --- crlf.log: Windows line endings, final line unterminated ---------------------------------------
crlf = (
    b"2026-05-01T10:00:00Z INFO  first\r\n"
    b"\r\n"
    b"2026-05-01T10:00:01Z WARN  second\r\n"
    b"2026-05-01T10:00:02Z ERROR third (no terminator)"
)
write("crlf.log", crlf)

# --- unicode.log: multi-byte UTF-8, invalid bytes, embedded NUL -------------------------------------
uni = (
    "2026-06-01T08:00:00Z INFO  café ☕ résumé 日本語 🚀\n".encode()
    + b"2026-06-01T08:00:01Z ERROR bad bytes: \xff\xfe\xc3\x28 end\n"
    + b"2026-06-01T08:00:02Z WARN  nul:\x00:inside\n"
    + "2026-06-01T08:00:03Z INFO  Ünïcödé CASE test ÉCOLE\n".encode()
)
write("unicode.log", uni)

write("empty.log", b"")
write("blank_lines.log", b"\n\r\n\n\r\n")

# --- boundary_timestamps.log -------------------------------------------------------------------------
bounds = b"".join(
    [
        b"1970-01-01T00:00:00Z INFO  epoch\n",
        b"1999-12-31T23:59:59.999999Z INFO  y2k eve\n",
        b"2000-02-29T12:00:00Z INFO  leap day 2000 (divisible by 400)\n",
        b"2024-02-29T00:00:00Z INFO  leap day 2024\n",
        b"2100-02-29T00:00:00Z INFO  not a leap year (divisible by 100 only)\n",
        b"2038-01-19T03:14:07Z INFO  int32 rollover\n",
        b"9999-12-31T23:59:59.999999999Z INFO  last representable instant\n",
    ]
)
write("boundary_timestamps.log", bounds)
