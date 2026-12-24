"""MinIO-backed storage for generated async reports."""

from pathlib import Path

from .config import settings
from .minio_storage import get_bytes, put_bytes

REPORT_MEDIA_TYPES = {
    "csv": "text/csv; charset=utf-8",
    "json": "application/json",
}
_CONTENT_TYPES = {f".{ext}": ctype for ext, ctype in REPORT_MEDIA_TYPES.items()}


def _safe_key(storage_key: str) -> str:
    safe_name = Path(storage_key).name
    if not safe_name or safe_name in (".", ".."):
        raise ValueError("Invalid report storage key")
    return safe_name


def save_report(storage_key: str, data: bytes, *, content_type: str | None = None) -> str:
    """Upload generated report bytes to MinIO and return the object key."""
    key = _safe_key(storage_key)
    ctype = content_type or _CONTENT_TYPES.get(Path(key).suffix.lower(), "application/octet-stream")
    put_bytes(settings.minio_reports_bucket, key, data, content_type=ctype)
    return key


def read_report(storage_key: str) -> bytes | None:
    """Read generated report bytes from MinIO, or None if missing."""
    return get_bytes(settings.minio_reports_bucket, _safe_key(storage_key))
