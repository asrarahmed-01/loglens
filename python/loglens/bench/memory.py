"""Per-process memory readings from /proc (Linux).

Why not ``ru_maxrss`` from ``os.wait4``/``getrusage``? A child forked from a large parent inherits the
parent's resident-set high-water mark across exec(), so ``ru_maxrss`` is floored at the parent's RSS at fork
time and hides anything smaller. ``VmHWM`` in /proc/self/status belongs to the *current* address space
(reset by exec) and is what we report. Each measured process reads its own values.
"""

from __future__ import annotations


def read_status_kb(field: str) -> int:
    """Value of e.g. ``VmRSS`` / ``VmHWM`` in KiB, or -1 if unavailable."""
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith(field + ":"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return -1


def snapshot() -> dict[str, int]:
    return {"rss_kb": read_status_kb("VmRSS"), "hwm_kb": read_status_kb("VmHWM")}
