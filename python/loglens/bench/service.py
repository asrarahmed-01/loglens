"""Glue between the HTTP ``/benchmark`` endpoint and the benchmark harness."""

from __future__ import annotations

from pathlib import Path

from . import harness


def run_api_benchmark(
    *,
    work_dir: Path,
    existing_log: Path | None,
    synthetic_lines: int | None,
    repeats: int,
    operations: list[str],
    implementations: list[str],
    keyword: str,
    timeout_s: float,
) -> dict:
    """Run the harness on an uploaded log or a deterministic synthetic dataset. Blocking and CPU-heavy."""
    if existing_log is not None:
        ds = harness.describe_existing(existing_log)
    else:
        assert synthetic_lines is not None
        ds = harness.prepare_synthetic(work_dir, synthetic_lines)
    data = harness.run_matrix(
        [ds],
        operations=operations,
        implementations=implementations,
        repeat=repeats,
        warmup=1,
        keyword=keyword,
        timeout_s=timeout_s,
    )
    return {
        "dataset": data["datasets"][0],
        "methodology": harness.METHODOLOGY,
        "environment": harness.environment(),
        "equivalence_verified": data["equivalence_verified"],
        "results": data["results"],
    }
