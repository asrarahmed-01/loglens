"""Random log-data generators for property/differential tests (deterministic given a random.Random)."""

from __future__ import annotations

import random

LEVELS = (b"DEBUG", b"INFO", b"WARN", b"ERROR")
_MSG_CHARS = b"abcXYZ 0123456789-._=:"


def message(rng: random.Random, max_len: int = 40) -> bytes:
    out = bytearray()
    for _ in range(rng.randint(0, max_len)):
        r = rng.random()
        if r < 0.02:
            out.append(0)
        elif r < 0.04:
            out.append(0xFF)
        elif r < 0.06:
            out += "é".encode()
        else:
            out.append(rng.choice(_MSG_CHARS))
    return bytes(out)


def valid_line(rng: random.Random) -> bytes:
    ts = "2026-%02d-%02dT%02d:%02d:%02d" % (
        rng.randint(1, 12), rng.randint(1, 28), rng.randint(0, 23), rng.randint(0, 59), rng.randint(0, 59))
    if rng.random() < 0.33:
        ts += "." + "".join(rng.choice("0123456789") for _ in range(rng.randint(1, 9)))
    line = ts.encode() + b"Z" + b" " * rng.randint(1, 3) + rng.choice(LEVELS)
    if rng.random() < 0.8:
        line += b" " * rng.randint(1, 2) + message(rng)
    return line


def mutate(rng: random.Random, line: bytes) -> bytes:
    b = bytearray(line)
    if not b:
        return bytes(b)
    op = rng.randrange(4)
    if op == 0:
        b[rng.randrange(len(b))] = rng.randrange(256)
    elif op == 1:
        del b[rng.randrange(len(b)) :]
    elif op == 2:
        del b[rng.randrange(len(b))]
    else:
        b.insert(rng.randrange(len(b) + 1), rng.randrange(256))
    return bytes(b)


def any_line(rng: random.Random, long_len: int = 400) -> bytes:
    r = rng.random()
    if r < 0.55:
        return valid_line(rng)
    if r < 0.75:
        return mutate(rng, valid_line(rng))
    if r < 0.85:
        return bytes(rng.randrange(256) for _ in range(rng.randint(0, 60)))
    if r < 0.92:
        return b"2026-01-01T00:00:00Z INFO " + b"L" * rng.randint(60, long_len)
    return b""


def build_data(rng: random.Random, n_lines: int, long_len: int = 400) -> bytes:
    out = bytearray()
    for i in range(n_lines):
        out += any_line(rng, long_len)
        if rng.random() < 0.25:
            out += b"\r"
        if i + 1 < n_lines or rng.random() < 0.5:
            out += b"\n"
    return bytes(out)


def realistic_line(rng: random.Random, i: int) -> bytes:
    """Application-style line used by large/benchmark-like tests."""
    lvl = rng.choices(LEVELS, weights=[15, 70, 9, 6])[0]
    return b"2026-03-14T%02d:%02d:%02d.%03dZ %-5s request id=%d took=%dms host-%d" % (
        (i // 3600) % 24, (i // 60) % 60, i % 60, i % 1000, lvl, i, rng.randint(1, 3000), rng.randint(1, 50))
