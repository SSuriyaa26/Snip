"""AC12 test: QR PNG encodes https://snip.to/<code>, not the destination URL."""

from fastapi.testclient import TestClient

import app.qr_storage as qr_storage_mod
from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import Link, Tenant, User, Workspace
from app.security import create_token


def test_ac12_qr_png_encodes_short_url_not_destination(monkeypatch):
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with SessionLocal() as db:
        tenant = Tenant(name="QrCo", domain="qr.example")
        db.add(tenant)
        db.flush()
        user = User(tenant_id=tenant.id, name="Admin", email="admin@qr.example", role="admin", status="active")
        db.add(user)
        db.flush()
        ws = Workspace(tenant_id=tenant.id, name="WS", created_by=user.id)
        db.add(ws)
        db.flush()
        link = Link(
            workspace_id=ws.id,
            created_by=user.id,
            code="diwali-mix",
            destination_url="https://destination.example/secret-campaign",
        )
        db.add(link)
        db.commit()
        token = create_token(user.id)
        link_id = link.id

    encoded_values: list[str] = []
    real_make = qr_storage_mod.qrcode.make

    def _capture_make(data, *args, **kwargs):
        encoded_values.append(str(data))
        return real_make(data, *args, **kwargs)

    stored: dict[tuple[str, str], bytes] = {}
    monkeypatch.setattr(settings, "short_base_url", "https://snip.to")
    monkeypatch.setattr(qr_storage_mod.qrcode, "make", _capture_make)
    monkeypatch.setattr(qr_storage_mod, "put_bytes", lambda b, k, d, **_kw: stored.__setitem__((b, k), d))
    monkeypatch.setattr(qr_storage_mod, "get_bytes", lambda b, k: stored.get((b, k)))

    client = TestClient(app)
    resp = client.get(f"/links/{link_id}/qr.png", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "image/png"
    assert resp.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert encoded_values == ["https://snip.to/diwali-mix"]
