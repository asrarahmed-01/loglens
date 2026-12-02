"""Deterministic synthetic log generator for the benchmarks.

The same ``(lines, seed)`` always produces the same bytes (checked by SHA-256 in the tests and recorded in every
benchmark report), so all three implementations are measured on identical input.

Only ``random.Random.random()`` is used (its stream is specified and stable across CPython versions) and the
mapping from random numbers to choices is plain arithmetic.

Content mix (documented in the README, reported with each run):
  * level weights: INFO 70 %, DEBUG 15 %, WARN 10 %, ERROR 5 %
  * ~1 % malformed lines (bad timestamp, bad level, over-long text) and ~0.5 % blank lines
  * ~2 % of messages contain the word ``timeout`` (the benchmark search keyword)
  * messages come from a fixed template set with random numbers so the summary stage sees realistic repetition
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
import random
from dataclasses import dataclass

_INFO = [
    "request completed in {n}ms status={s} path=/api/v1/items/{id}",
    "user {id} logged in from 10.{a}.{b}.{c}",
    "cache hit ratio {n}% for shard {a}",
    "job {id} finished, processed {n} rows",
    "health check ok host=web-{a}",
]
_DEBUG = [
    "sql query took {n}us rows={a}",
    "entering handler GET /api/v1/items/{id}",
    "gc pause {a}ms heap={n}MB",
    "retry budget {a}/{b} for upstream-{c}",
]
_WARN = [
    "slow request {n}ms path=/api/v1/items/{id}",
    "disk usage at {a}% on /dev/vda{b}",
    "retrying connection to db-{a} attempt {b}",
    "queue depth {n} exceeds soft limit",
]
_ERROR = [
    "connection to db-{a} failed: connection refused",
    "unhandled exception in worker {a} code={n}",
    "payment {id} declined by gateway code {s}",
    "failed to write checkpoint {n} to /var/lib/app/ckpt-{a}",
]
_TIMEOUT = [
    "upstream timeout after {n}ms calling service-{a}",
    "read timeout on socket fd={a} after {n}ms",
]
_LEVELS = (("DEBUG", _DEBUG, 0.15), ("INFO", _INFO, 0.70), ("WARN", _WARN, 0.10), ("ERROR", _ERROR, 0.05))

DEFAULT_SEED = 20240101
START = _dt.datetime(2024, 1, 1, tzinfo=_dt.timezone.utc)


@dataclass(frozen=True)
class DatasetInfo:
    path: str
    lines: int
    seed: int
    bytes: int
    sha256: str


def _fmt(tpl: str, r: random.Random) -> str:
    return tpl.format(
        n=int(r.random() * 5000),
        id=int(r.random() * 1_000_000),
        s=(200, 201, 204, 400, 404, 500)[int(r.random() * 6)],
        a=int(r.random() * 250),
        b=int(r.random() * 250),
        c=int(r.random() * 250),
    )


def iter_lines(lines: int, seed: int = DEFAULT_SEED):
    """Yield ``lines`` lines (without newline) deterministically."""
    r = random.Random(seed)
    base = int(START.timestamp())
    t_us = 0
    for _ in range(lines):
        x = r.random()
        t_us += 1 + int(r.random() * 40_000)  # mean 20 ms between lines
        if x < 0.005:
            yield ""  # blank line
            continue
        sec, us = divmod(t_us, 1_000_000)
        ts = _dt.datetime.fromtimestamp(base + sec, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{us:06d}Z"
        lv = r.random()
        acc = 0.0
        name, tpls = "INFO", _INFO
        for n_, t_, w in _LEVELS:
            acc += w
            if lv < acc:
                name, tpls = n_, t_
                break
        if r.random() < 0.02:
            tpls = _TIMEOUT
        msg = _fmt(tpls[int(r.random() * len(tpls))], r)
        m = r.random()
        if m < 0.004:
            yield f"{ts[:10]} {ts[11:]} {name} {msg}"  # bad timestamp (space instead of 'T')
        elif m < 0.008:
            yield f"{ts} {name.lower()} {msg}"  # bad level (lowercase)
        elif m < 0.010:
            yield f"{ts} {name} {msg} " + "x" * 200  # long but valid (exercises longer scans)
        else:
            yield f"{ts} {name} {msg}"


def generate(path: str | os.PathLike[str], lines: int, seed: int = DEFAULT_SEED) -> DatasetInfo:
    """Write the dataset to ``path`` (atomically) and return its description including SHA-256."""
    if lines < 1:
        raise ValueError("lines must be >= 1")
    path = os.fspath(path)
    tmp = path + ".part"
    h = hashlib.sha256()
    size = 0
    buf: list[str] = []
    with open(tmp, "wb") as f:
        for ln in iter_lines(lines, seed):
            buf.append(ln)
            if len(buf) >= 50_000:
                blob = ("\n".join(buf) + "\n").encode()
                f.write(blob)
                h.update(blob)
                size += len(blob)
                buf.clear()
        if buf:
            blob = ("\n".join(buf) + "\n").encode()
            f.write(blob)
            h.update(blob)
            size += len(blob)
    os.replace(tmp, path)
    return DatasetInfo(path=path, lines=lines, seed=seed, bytes=size, sha256=h.hexdigest())
