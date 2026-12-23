"""Shared MinIO client and bucket helpers for QR images and generated reports."""

import io

from minio import Minio
from minio.error import S3Error

from .config import settings

minio = Minio(
    settings.minio_endpoint,
    access_key=settings.minio_access_key,
    secret_key=settings.minio_secret_key,
    secure=settings.minio_secure,
)

_ready_buckets: set[str] = set()


def ensure_bucket(bucket: str) -> None:
    """Create the MinIO bucket once if it does not already exist."""
    if bucket in _ready_buckets:
        return
    if not minio.bucket_exists(bucket):
        minio.make_bucket(bucket)
    _ready_buckets.add(bucket)


def put_bytes(bucket: str, key: str, data: bytes, *, content_type: str = "application/octet-stream") -> None:
    """Upload raw bytes to MinIO under bucket/key."""
    ensure_bucket(bucket)
    minio.put_object(
        bucket,
        key,
        io.BytesIO(data),
        len(data),
        content_type=content_type,
    )


def get_bytes(bucket: str, key: str) -> bytes | None:
    """Download object bytes from MinIO, returning None if the object or bucket is missing."""
    try:
        res = minio.get_object(bucket, key)
    except S3Error as err:
        if err.code in ("NoSuchKey", "NoSuchBucket"):
            return None
        raise
    try:
        return res.read()
    finally:
        res.close()
        res.release_conn()
