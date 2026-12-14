
import re
import secrets
import string
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from .config import settings

PERSONAL_DOMAINS = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"}


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, hashed: str) -> bool:
    return bcrypt.checkpw(password.encode(), hashed.encode())


def generate_temp_password() -> str:
    alphabet = string.ascii_letters + string.digits
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(12))
        if any(c.isupper() for c in pwd) and any(c.islower() for c in pwd) and any(c.isdigit() for c in pwd):
            return f"{pwd[:3]}!-{pwd[3:7]}-{pwd[7:11]}-{pwd[11:]}"


def password_problems(password: str, name: str, email: str) -> list[str]:
    problems = []
    if len(password) < 12:
        problems.append("At least 12 characters")
    if not (re.search(r"[a-z]", password) and re.search(r"[A-Z]", password)):
        problems.append("Upper and lower case letters")
    if not re.search(r"\d", password):
        problems.append("At least one number")
    if not re.search(r"[^A-Za-z0-9]", password):
        problems.append("At least one symbol")
    lowered = password.lower()
    parts = [p for p in re.split(r"\s+", name.lower()) if len(p) >= 3]
    local = email.split("@")[0].lower()
    if local in lowered or any(p in lowered for p in parts):
        problems.append("Must not contain your name or email")
    return problems


def create_token(
    user_id: int,
    token_type: str = "access",
    minutes: int = settings.token_minutes,
    jti: str | None = None,
) -> str:
    exp = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    payload = {"sub": str(user_id), "type": token_type, "exp": exp}
    if jti is not None:
        payload["jti"] = jti
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def _decode_payload(token: str, token_type: str = "access") -> dict | None:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.jwt_algorithm])
        if payload.get("type") != token_type:
            return None
        int(payload["sub"])
        return payload
    except (jwt.PyJWTError, KeyError, ValueError):
        return None


def decode_token(token: str, token_type: str = "access") -> int | None:
    payload = _decode_payload(token, token_type)
    return int(payload["sub"]) if payload else None


def decode_session_token(token: str) -> tuple[int, str] | None:
    payload = _decode_payload(token, "access")
    jti = payload.get("jti") if payload else None
    if not isinstance(jti, str) or not jti:
        return None
    return int(payload["sub"]), jti
