"""Shared fixtures. Builds the native library and CLI if they are missing or stale."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
sys.path.insert(0, str(ROOT / "python"))


def pytest_sessionstart(session: pytest.Session) -> None:
    # Respect an explicit library override (e.g. the ASan build used by `make test-py-asan`).
    import os

    if os.environ.get("LOGLENS_LIB"):
        return
    proc = subprocess.run(["make", "-s", "lib", "cli"], cwd=ROOT, capture_output=True, text=True)
    if proc.returncode != 0:
        pytest.exit(f"cannot build the native library:\n{proc.stdout}\n{proc.stderr}", returncode=2)


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES


@pytest.fixture(scope="session")
def native():
    from loglens import engine

    return engine


@pytest.fixture(scope="session")
def pure():
    from loglens import pure as pure_mod

    return pure_mod


@pytest.fixture()
def write_log(tmp_path):
    """Write bytes to a temp .log file and return its path."""

    def _write(data: bytes | str, name: str = "t.log") -> Path:
        p = tmp_path / name
        p.write_bytes(data.encode() if isinstance(data, str) else data)
        return p

    return _write
