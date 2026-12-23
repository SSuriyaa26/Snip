import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urlencode

import jwt
import requests
from fastapi import HTTPException
from sqlalchemy.orm import Session

from .config import settings
from .models import OAuthState

DISCOVERY_URL = "https://accounts.google.com/.well-known/openid-configuration"
VALID_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}


@lru_cache(maxsize=1)
def oidc_config() -> tuple[dict, jwt.PyJWKClient]:
    discovery_response = requests.get(DISCOVERY_URL, timeout=10)
    discovery_response.raise_for_status()
    config = discovery_response.json()
    return config, jwt.PyJWKClient(config["jwks_uri"])


def start_login(db: Session) -> str:
    oidc, _ = oidc_config()
    state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()

    db.add(OAuthState(
        provider="google",
        state_hash=hashlib.sha256(state.encode()).hexdigest(),
        nonce=nonce,
        code_verifier=verifier,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    ))
    db.commit()

    params = {
        "response_type": "code",
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"{oidc['authorization_endpoint']}?{urlencode(params)}"


def verify_callback(db: Session, code: str, state: str) -> dict:
    oidc, jwks_client = oidc_config()
    now = datetime.now(timezone.utc)
    state_hash = hashlib.sha256(state.encode()).hexdigest()
    row = db.query(OAuthState).filter(
        OAuthState.provider == "google",
        OAuthState.state_hash == state_hash,
        OAuthState.used_at.is_(None),
    ).first()
    if row is None or row.expires_at < now:
        raise HTTPException(400, "Invalid or expired state")
    row.used_at = now
    db.commit()
    resp = requests.post(oidc["token_endpoint"], data={
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.google_redirect_uri,
        "client_id": settings.google_client_id,
        "client_secret": settings.google_client_secret,
        "code_verifier": row.code_verifier,
    }, timeout=10)
    if resp.status_code != 200:
        raise HTTPException(400, "Google token exchange failed")

    id_token = resp.json()["id_token"]
    key = jwks_client.get_signing_key_from_jwt(id_token).key
    try:
        claims = jwt.decode(
            id_token, key, algorithms=["RS256"], audience=settings.google_client_id,
            options={"require": ["iss", "sub", "aud", "exp", "iat"]}, leeway=60,
        )
    except jwt.PyJWTError as exc:
        raise HTTPException(400, f"Invalid ID token: {exc}") from exc

    if claims["iss"] not in VALID_ISSUERS or claims.get("nonce") != row.nonce:
        raise HTTPException(400, "Invalid token claims")
    if not claims.get("email_verified"):
        raise HTTPException(403, "Google email is not verified")

    return claims
