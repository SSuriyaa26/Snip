import io

import qrcode
from minio import Minio
from minio.error import S3Error

from .config import settings

minio = Minio(
    settings.minio_endpoint,
    access_key=settings.minio_access_key,
    secret_key=settings.minio_secret_key,
    secure=settings.minio_secure,
)

_bucket_ready = False


def ensure_bucket() -> None:
    global _bucket_ready
    if _bucket_ready:
        return
    if not minio.bucket_exists(settings.minio_bucket):
        minio.make_bucket(settings.minio_bucket)
    _bucket_ready = True


def create_qr(code: str) -> bytes:
    ensure_bucket()

    short_url = f"{settings.short_base_url.rstrip('/')}/{code}"
    buf = io.BytesIO()
    qrcode.make(short_url).save(buf)
    data = buf.getvalue()

    minio.put_object(
        settings.minio_bucket,
        f"{code}.png",
        io.BytesIO(data),
        len(data),
        content_type="image/png",
    )
    return data


def get_qr(code: str) -> bytes:
    try:
        res = minio.get_object(settings.minio_bucket, f"{code}.png")
    except S3Error as err:
        if err.code in ("NoSuchKey", "NoSuchBucket"):
            return create_qr(code)
        raise
    try:
        return res.read()
    finally:
        res.close()
        res.release_conn()
