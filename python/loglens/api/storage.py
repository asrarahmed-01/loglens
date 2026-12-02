"""On-disk storage for uploaded logs.

Security notes:
  * log ids are server-generated 128-bit hex strings and validated against a strict regex on every access, so a
    client can never influence a filesystem path;
  * the client-supplied filename is stored as display metadata only (never used to build a path);
  * uploads are streamed to a temp file in the same directory and published with an atomic ``os.replace``.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import BinaryIO

ID_RE = re.compile(r"^[0-9a-f]{32}$")
CHUNK = 1 << 20


class StorageError(Exception):
    """Base for storage-level errors; the API layer maps them to HTTP responses."""


class InvalidLogId(StorageError):
    pass


class LogNotFound(StorageError):
    pass


class UploadTooLarge(StorageError):
    pass


class EmptyUpload(StorageError):
    pass


@dataclass(frozen=True)
class LogMeta:
    log_id: str
    filename: str
    size_bytes: int
    sha256: str
    uploaded_at: str


def sanitize_filename(name: str | None) -> str:
    if not name:
        return "upload.log"
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    base = "".join(ch for ch in base if ch.isprintable())[:255].strip()
    return base or "upload.log"


class LogStore:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._tmp = self.root / ".tmp"
        self._tmp.mkdir(exist_ok=True)

    # -- paths ----------------------------------------------------------------------------------
    @staticmethod
    def validate_id(log_id: str) -> str:
        if not isinstance(log_id, str) or not ID_RE.fullmatch(log_id):
            raise InvalidLogId("log id must be 32 lowercase hex characters")
        return log_id

    def path(self, log_id: str) -> Path:
        self.validate_id(log_id)
        p = self.root / f"{log_id}.log"
        if not p.is_file():
            raise LogNotFound(f"no log with id {log_id}")
        return p

    def _meta_path(self, log_id: str) -> Path:
        return self.root / f"{log_id}.json"

    # -- operations -----------------------------------------------------------------------------
    def save(self, stream: BinaryIO, filename: str | None, max_bytes: int) -> LogMeta:
        log_id = uuid.uuid4().hex
        tmp = self._tmp / f"{log_id}.part"
        digest = hashlib.sha256()
        size = 0
        try:
            with open(tmp, "wb") as out:
                while True:
                    chunk = stream.read(CHUNK)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_bytes:
                        raise UploadTooLarge(f"upload exceeds the limit of {max_bytes} bytes")
                    digest.update(chunk)
                    out.write(chunk)
            if size == 0:
                raise EmptyUpload("the uploaded file is empty")
            os.replace(tmp, self.root / f"{log_id}.log")
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        meta = LogMeta(
            log_id=log_id,
            filename=sanitize_filename(filename),
            size_bytes=size,
            sha256=digest.hexdigest(),
            uploaded_at=_dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
        )
        mtmp = self._tmp / f"{log_id}.json.part"
        mtmp.write_text(json.dumps(asdict(meta)))
        os.replace(mtmp, self._meta_path(log_id))
        return meta

    def get(self, log_id: str) -> LogMeta:
        path = self.path(log_id)  # validates id and existence
        try:
            return LogMeta(**json.loads(self._meta_path(log_id).read_text()))
        except (OSError, ValueError, TypeError):
            # metadata lost or corrupted: fall back to what the file itself tells us
            st = path.stat()
            return LogMeta(log_id, "upload.log", st.st_size, "", _dt.datetime.fromtimestamp(st.st_mtime, _dt.timezone.utc).isoformat(timespec="seconds"))

    def delete(self, log_id: str) -> None:
        path = self.path(log_id)
        path.unlink(missing_ok=True)
        self._meta_path(log_id).unlink(missing_ok=True)

    def list(self) -> list[LogMeta]:
        out = []
        for p in sorted(self.root.glob("*.log")):
            if ID_RE.fullmatch(p.stem):
                try:
                    out.append(self.get(p.stem))
                except StorageError:
                    continue
        return out
