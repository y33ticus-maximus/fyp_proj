"""Private Neon S3-compatible evidence storage with a local read-through cache.

A valid evidence image always has a generated UUID filename, and the database
stores the original /api/evidence/... URL so existing React components work.
If Neon S3 env vars are absent, the original local demo mode is preserved.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
from functools import lru_cache

_FILENAME = re.compile(r"^[a-f0-9]{32}\.jpg$")
_URL = re.compile(r"^/api/evidence/([a-f0-9]{32}\.jpg)$")
_active_store = None


class EvidenceStore:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.bucket = os.getenv("PPE_EVIDENCE_BUCKET", "uploads").strip()
        self.endpoint = os.getenv("AWS_ENDPOINT_URL_S3", "").strip()
        self.enabled = all((
            self.bucket, self.endpoint, os.getenv("AWS_ACCESS_KEY_ID"),
            os.getenv("AWS_SECRET_ACCESS_KEY"),
        ))
        self._client = None
        global _active_store
        _active_store = self

    def _s3(self):
        if not self.enabled:
            return None
        if self._client is None:
            import boto3
            from botocore.config import Config
            self._client = boto3.client(
                "s3", endpoint_url=self.endpoint,
                region_name=os.getenv("AWS_REGION", "ap-southeast-1"),
                config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
            )
        return self._client

    @staticmethod
    def name_from_url(url):
        match = _URL.fullmatch(url or "")
        return match[1] if match else None

    def local_path(self, filename):
        if not _FILENAME.fullmatch(filename or ""):
            raise ValueError("Invalid evidence filename")
        return self.folder / filename

    def save(self, filename: str, data: bytes):
        path = self.local_path(filename)
        # Remote first avoids a DB record pointing at only a transient local file.
        if self.enabled:
            self._s3().put_object(Bucket=self.bucket, Key=f"evidence/{filename}",
                                  Body=data, ContentType="image/jpeg")
        path.write_bytes(data)
        return f"/api/evidence/{filename}"

    def ensure_local(self, filename: str) -> Path | None:
        path = self.local_path(filename)
        if path.is_file():
            return path
        if not self.enabled:
            return None
        from botocore.exceptions import ClientError
        try:
            result = self._s3().get_object(Bucket=self.bucket, Key=f"evidence/{filename}")
        except ClientError as exc:
            status = exc.response.get("Error", {}).get("Code", "")
            if status in ("NoSuchKey", "404", "NotFound"):
                return None
            raise
        path.write_bytes(result["Body"].read())
        return path

    def exists(self, filename: str) -> bool:
        path = self.local_path(filename)
        if path.is_file():
            return True
        if not self.enabled:
            return False
        from botocore.exceptions import ClientError
        try:
            self._s3().head_object(Bucket=self.bucket, Key=f"evidence/{filename}")
            return True
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            if code in ("404", "NoSuchKey", "NotFound"):
                return False
            raise

    def delete(self, filename: str):
        self.local_path(filename).unlink(missing_ok=True)
        if self.enabled:
            self._s3().delete_object(Bucket=self.bucket, Key=f"evidence/{filename}")


def active_store():
    return _active_store


def available_evidence(url, folder):
    filename = EvidenceStore.name_from_url(url)
    if filename is None:
        return False
    store = active_store()
    if store is not None and store.folder == Path(folder):
        return store.exists(filename)
    return (Path(folder) / filename).is_file()


def cached_evidence_path(url, folder):
    filename = EvidenceStore.name_from_url(url)
    if filename is None:
        return None
    store = active_store()
    if store is not None and store.folder == Path(folder):
        return store.ensure_local(filename)
    path = Path(folder) / filename
    return path if path.is_file() else None
