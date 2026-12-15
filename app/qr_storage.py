import io

import qrcode
from minio import Minio

from .config import settings

minio = Minio(
    settings.minio_endpoint,
    access_key=settings.minio_access_key,
    secret_key=settings.minio_secret_key,
    secure=settings.minio_secure,
)


def create_qr(code: str) -> bytes:
    if not minio.bucket_exists(settings.minio_bucket):
        minio.make_bucket(settings.minio_bucket)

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
        return res.read()
    except Exception:
        return create_qr(code)
