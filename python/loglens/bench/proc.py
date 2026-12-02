"""Run a command in a fresh process and report wall time and CPU time.

Peak memory is deliberately NOT taken from ``ru_maxrss``: a child forked from a big parent inherits the
parent's RSS high-water mark across exec(), so the number is floored at the parent's size (we measured exactly
that: every child "used" the pytest process's 38 MiB). Measured processes report their own VmHWM instead; see
``loglens.bench.memory``. stdout/stderr go to temp files so ``os.wait4`` can reap the child and give its rusage.
"""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Measured:
    returncode: int
    stdout: bytes
    stderr: bytes
    wall_s: float
    user_s: float
    sys_s: float


def run_measured(argv: list[str], *, env: dict[str, str] | None = None, timeout: float | None = 600) -> Measured:
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        t0 = time.perf_counter()
        proc = subprocess.Popen(argv, stdout=out, stderr=err, env=env, stdin=subprocess.DEVNULL)
        timer = None
        if timeout is not None:
            timer = threading.Timer(timeout, proc.kill)
            timer.start()
        try:
            _, status, ru = os.wait4(proc.pid, 0)
        finally:
            if timer is not None:
                timer.cancel()
        wall = time.perf_counter() - t0
        proc.returncode = os.waitstatus_to_exitcode(status)  # we reaped it ourselves
        out.seek(0)
        err.seek(0)
        return Measured(
            returncode=proc.returncode,
            stdout=out.read(),
            stderr=err.read(),
            wall_s=wall,
            user_s=ru.ru_utime,
            sys_s=ru.ru_stime,
        )
