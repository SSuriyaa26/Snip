
import re
import secrets
import string
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt

from .config import settings

PERSONAL_DOMAINS = {"gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"}
ALLOWED_PERSONAL_EMAILS = {"ssuriyaa26@gmail.com"}


def tenant_domain_for_email(email: str) -> str | None:
    cleaned = email.lower()
    domain = cleaned.split("@")[1]
    if domain in PERSONAL_DOMAINS:
        return cleaned if cleaned in ALLOWED_PERSONAL_EMAILS else None
    return domain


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

    has_lower = any(c.islower() for c in password)
    has_upper = any(c.isupper() for c in password)
    has_digit = any(c.isdigit() for c in password)
    has_symbol = any(not c.isalnum() for c in password)

    if not (has_lower and has_upper):
        problems.append("Upper and lower case letters")
    if not has_digit:
        problems.append("At least one number")
    if not has_symbol:
        problems.append("At least one symbol")

    lowered = password.lower()
    personal = name.lower().split() + [email.split("@")[0].lower()]

    if any(len(p) >= 3 and p in lowered for p in personal):
        problems.append("Must not contain your name or email")

    return problems


def create_token(
    user_id: int,
    token_type: str = "access",
    minutes: int = settings.token_minutes,
) -> str:
    exp = datetime.now(timezone.utc) + timedelta(minutes=minutes)
    payload = {"sub": str(user_id), "type": token_type, "exp": exp}
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def decode_token(token: str, token_type: str = "access") -> int | None:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.jwt_algorithm])
        if payload.get("type") != token_type:
            return None
        return int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        return None
