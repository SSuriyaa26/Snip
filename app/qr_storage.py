import io

import qrcode

from .config import settings
from .minio_storage import get_bytes, put_bytes


def create_qr(code: str) -> bytes:
    short_url = f"{settings.short_base_url.rstrip('/')}/{code}"
    buf = io.BytesIO()
    qrcode.make(short_url).save(buf)
    data = buf.getvalue()
    put_bytes(settings.minio_bucket, f"{code}.png", data, content_type="image/png")
    return data


def get_qr(code: str) -> bytes:
    data = get_bytes(settings.minio_bucket, f"{code}.png")
    if data is not None:
        return data
    return create_qr(code)
