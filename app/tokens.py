import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone

from .config import settings
from .models import AuthToken

MAX_OTP_ATTEMPTS = 5
MAX_CODES_PER_HOUR = 3
MAX_LINKS_PER_DAY = 5
INVITE_LINK_MINUTES = 7 * 24 * 60


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _otp_hash(user_id: int, code: str) -> str:
    return hmac.new(settings.secret_key.encode(), f"{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _link_hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def revoke_live(db, user, type: str | None = None) -> None:
    query = db.query(AuthToken).filter(
        AuthToken.user_id == user.id,
        AuthToken.used_at.is_(None),
        AuthToken.revoked_at.is_(None),
    )
    if type is not None:
        query = query.filter(AuthToken.type == type)
    now = _now()
    for t in query.all():
        t.revoked_at = now


def count_recent(db, user, type: str, minutes: int, revoked_only: bool = False) -> int:
    since = _now() - timedelta(minutes=minutes)
    ts = AuthToken.revoked_at if revoked_only else AuthToken.created_at
    return db.query(AuthToken).filter(
        AuthToken.user_id == user.id,
        AuthToken.type == type,
        ts >= since,
    ).count()


def create_otp(db, user, type: str, minutes: int = 10) -> str:
    revoke_live(db, user, type)
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.add(AuthToken(
        user_id=user.id,
        type=type,
        token_hash=_otp_hash(user.id, code),
        expires_at=_now() + timedelta(minutes=minutes),
    ))
    return code


def verify_otp(db, user, type: str, code: str) -> bool:
    row = db.query(AuthToken).filter(
        AuthToken.user_id == user.id,
        AuthToken.type == type,
        AuthToken.used_at.is_(None),
        AuthToken.revoked_at.is_(None),
    ).order_by(AuthToken.id.desc()).first()

    if row is None or _as_utc(row.expires_at) < _now():
        return False

    if not hmac.compare_digest(row.token_hash, _otp_hash(user.id, code)):
        row.attempts += 1
        if row.attempts >= MAX_OTP_ATTEMPTS:
            row.revoked_at = _now()
        return False

    row.used_at = _now()
    return True


def otp_exhausted(db, user, type: str) -> bool:
    latest = db.query(AuthToken).filter(
        AuthToken.user_id == user.id,
        AuthToken.type == type,
    ).order_by(AuthToken.id.desc()).first()
    return bool(latest and latest.revoked_at is not None and latest.attempts >= MAX_OTP_ATTEMPTS)


def create_link(db, user, type: str, minutes: int = 15, revoke_existing: bool = True) -> str:
    if revoke_existing:
        revoke_live(db, user, type)
    raw = secrets.token_urlsafe(32)
    db.add(AuthToken(
        user_id=user.id,
        type=type,
        token_hash=_link_hash(raw),
        expires_at=_now() + timedelta(minutes=minutes),
    ))
    return raw


def inspect_link(db, type: str, raw: str) -> tuple[AuthToken | None, str | None]:
    row = db.query(AuthToken).filter(
        AuthToken.token_hash == _link_hash(raw),
        AuthToken.type == type,
    ).first()
    if row is None:
        return None, "invalid"
    if row.used_at is not None:
        return row, "used"
    if row.revoked_at is not None:
        return row, "revoked"
    if _as_utc(row.expires_at) < _now():
        return row, "expired"
    return row, None


def consume_link(row: AuthToken) -> None:
    row.used_at = _now()


def create_session(db, user, minutes: int = settings.token_minutes) -> str:
    return create_link(db, user, "session", minutes=minutes, revoke_existing=False)


def is_session_active(db, user_id: int, jti: str) -> bool:
    row, reason = inspect_link(db, "session", jti)
    return reason is None and row is not None and row.user_id == user_id